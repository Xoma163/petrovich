import dataclasses
import logging
import os
import shutil
from collections.abc import Callable, Sequence
from copy import copy
from hashlib import sha256
from time import monotonic
from typing import TYPE_CHECKING
from urllib.parse import unquote
from uuid import uuid4

from django.core.files.base import ContentFile
from django.utils import timezone

from apps.bot.core.bot.bot import Bot
from apps.bot.core.bot_response import BotResponse
from apps.bot.core.chat_action_sender import ChatActionSender
from apps.bot.core.chat_actions import ChatActionEnum
from apps.bot.core.connectors.telegram.telegram import is_invalid_file_id
from apps.bot.core.event.event import Event
from apps.bot.core.messages.attachments.attachment import Attachment
from apps.bot.core.messages.attachments.photo import PhotoAttachment
from apps.bot.core.messages.attachments.video import VideoAttachment
from apps.bot.core.messages.response_message import ResponseMessageItem
from apps.commands.media_command.models import VideoCache
from apps.connectors.parsers.media_command.data import VideoData
from apps.shared.utils.media_logging import log_media_fallback
from apps.shared.utils.utils import prepare_filename
from apps.shared.utils.video.video_cache import (
    CACHE_ERRORS,
    VideoFiles,
    VideoKey,
    cached_download,
    log_video_cache,
    video_lock,
)
from petrovich.settings import PETROVICH_DOMAIN, env

if TYPE_CHECKING:
    from apps.bot.core.bot.telegram.tg_bot import TgBot


logger = logging.getLogger("bot")


@dataclasses.dataclass
class MediaServiceResponse:
    text: str | None = None
    attachments: Sequence[Attachment] | None = None
    cache: VideoCache | None = None
    cache_url: str | None = None
    video_title: str | None = None
    need_to_wrap_html_tags: bool = True
    summary_only: bool = False
    cacheable: bool = True
    private_cache: VideoCache | None = None


class MediaKeys:
    NO_MEDIA_KEYS = ["nomedia", "no-media", "n"]
    AUDIO_ONLY_KEYS = ["audio", "a"]
    SAVE_TO_DISK_KEYS = ["save", "disk", "s", "d"]
    HIGH_RESOLUTION_KEYS = ["high", "best", "h", "b"]
    FORCE_CACHE_KEYS = ["cache", "c"]
    FORCE_KEYS = ["force", "f"]
    SPOILER_KEYS = ["spoiler"]
    LANGUAGE_RU_KEYS = ["lang-ru"]
    LANGUAGE_EN_KEYS = ["lang-en"]

    def __init__(self, keys: list, short_keys: list):
        self.no_media: bool = self.check_key(keys, short_keys, self.NO_MEDIA_KEYS)
        self.audio_only: bool = self.check_key(keys, short_keys, self.AUDIO_ONLY_KEYS)
        self.save_to_disk: bool = self.check_key(keys, short_keys, self.SAVE_TO_DISK_KEYS)
        self.high_resolution: bool = self.check_key(keys, short_keys, self.HIGH_RESOLUTION_KEYS)
        self.force_cache: bool = self.check_key(keys, short_keys, self.FORCE_CACHE_KEYS)
        self.force: bool = self.check_key(keys, short_keys, self.FORCE_KEYS)
        self.spoiler: bool = self.check_key(keys, short_keys, self.SPOILER_KEYS)
        self.language_ru: bool = self.check_key(keys, short_keys, self.LANGUAGE_RU_KEYS)
        self.language_en: bool = self.check_key(keys, short_keys, self.LANGUAGE_EN_KEYS)

    @staticmethod
    def check_key(keys_event: list, short_keys_event: list, keys_values: list) -> bool:
        keys = any(x in keys_event for x in keys_values)
        short_keys = any(x == y for x in keys_values for y in short_keys_event)
        return keys or short_keys


class MediaService:
    cache_service = ""

    def __init__(self, bot: Bot, event: Event, media_keys: MediaKeys, has_command_name: bool):
        self.bot: Bot = bot
        self.event: Event = event
        self.media_keys: MediaKeys = media_keys
        self.has_command_name: bool = has_command_name

    def get_content_by_url(self, url: str) -> MediaServiceResponse:
        """
        Основной метод сервиса, который отдаёт содержимое и текст
        """
        raise NotImplementedError

    def check_valid_url(self, url: str) -> None:
        """
        Проверка на валидный урл
        """

    def check_sender_role(self) -> None:
        """
        Проверка на роль пользователя
        """

    @classmethod
    def urls(cls) -> list[str]:
        """
        Список всех урлов (hostnames) на которые должен откликаться сервис
        """
        raise NotImplementedError

    def _get_cached_video(
        self, key: VideoKey | None, download: Callable[[], MediaServiceResponse]
    ) -> MediaServiceResponse:
        if key is None:
            return download()
        previous_id = None

        def read() -> MediaServiceResponse | None:
            nonlocal previous_id
            entry = VideoCache.find_private(key)
            previous_id = entry.pk if entry else None
            if not entry or entry.expires_at <= timezone.now():
                return None
            return self._read_cached_video(entry)

        return cached_download(key, read, download, lambda result: self._save_cached_video(key, result, previous_id))

    def _read_cached_video(self, entry: VideoCache) -> MediaServiceResponse:
        info = entry.metadata
        video = VideoAttachment()
        video.size = entry.size_bytes
        video.width, video.height, video.duration = info["width"], info["height"], info["duration"]
        if not info.get("telegram_file_ids") or self.media_keys.audio_only or self.media_keys.save_to_disk:
            self._load_video_from_disk(entry, video)
        entry.register_hit()
        return MediaServiceResponse(
            text=info["text"], video_title=info["title"], attachments=[video], private_cache=entry
        )

    @staticmethod
    def _load_video_from_disk(entry: VideoCache, video: VideoAttachment) -> None:
        video.content, thumbnail = VideoFiles(entry.service, entry.filename).read(entry.metadata["checksum"])
        if thumbnail:
            video.thumbnail = PhotoAttachment()
            video.thumbnail.content = thumbnail

    @staticmethod
    def _save_cached_video(key: VideoKey, result: MediaServiceResponse, previous_id: int | None) -> None:
        if not result.cacheable or not result.attachments or len(result.attachments) != 1:
            return
        video = result.attachments[0]
        if not isinstance(video, VideoAttachment) or not video.content or video.content[4:8] != b"ftyp":
            return
        video.set_thumbnail()
        thumbnail = video.thumbnail.content if video.thumbnail else None
        metadata = {
            "text": result.text,
            "title": result.video_title,
            "width": video.width,
            "height": video.height,
            "duration": video.duration,
            "checksum": sha256(video.content).hexdigest(),
        }
        with VideoFiles.create(key.service, video.content, thumbnail) as files:
            if files:
                result.private_cache = VideoCache.store_private(
                    key, files.filename, len(video.content), metadata, previous_id
                )
                log_video_cache(key.service, "disk", "stored")

    @classmethod
    def send_cached_video(cls, bot: "TgBot", rmi: ResponseMessageItem, entry: VideoCache) -> BotResponse:
        video = rmi.attachments[0]
        if not isinstance(video, VideoAttachment):
            return bot.send_response_message_item(rmi)
        bot_id = bot.bot_id
        if not bot_id:
            if not video.content:
                cls._load_video_from_disk(entry, video)
            return bot.send_response_message_item(rmi)

        # Keep the Telegram ID out of the command's logged response.
        rmi = copy(rmi)
        video = copy(video)
        rmi.attachments = [video]
        video.file_id = entry.telegram_file_id(bot_id)
        if video.file_id:
            br = cls._send_by_file_id(bot, rmi, entry.service, allow_retry=True)
        else:
            log_video_cache(entry.service, "upload", "file_id_miss")
            br = cls._upload_video(bot, rmi, entry, bot_id)

        if not br.success and video.file_id and is_invalid_file_id(br.response):
            log_video_cache(entry.service, "upload", "file_id_rejected")
            log_media_fallback(entry.service, "telegram_file_id", "upload", "invalid_file_id", stage="send")
            return cls._upload_video(bot, rmi, entry, bot_id, rejected=video.file_id)
        return br

    @staticmethod
    def _send_by_file_id(bot: "TgBot", rmi: ResponseMessageItem, service: str, *, allow_retry: bool) -> BotResponse:
        started = monotonic()
        br = bot.send_response_message_item(rmi, return_file_id_error=allow_retry)
        log_video_cache(service, "upload", "telegram_hit" if br.success else "telegram_failed", started=started)
        return br

    @classmethod
    def _upload_video(
        cls, bot: "TgBot", rmi: ResponseMessageItem, entry: VideoCache, bot_id: str, rejected: str | None = None
    ) -> BotResponse:
        video = rmi.attachments[0]
        assert isinstance(video, VideoAttachment)
        key = VideoKey(entry.service, entry.filename, f"telegram:{bot_id}")
        with (
            ChatActionSender(bot, ChatActionEnum.UPLOAD_VIDEO, rmi.peer_id, rmi.message_thread_id),
            video_lock(key, stage="upload") as lock,
        ):
            try:
                video.file_id = entry.telegram_file_id(bot_id, refresh=True)
                if rejected and video.file_id == rejected:
                    video.file_id = None
                    if lock and lock.owned():
                        entry.replace_telegram_file_id(bot_id, rejected, None)
            except CACHE_ERRORS as error:
                log_media_fallback(entry.service, "cache", "upload", "refresh_failed", stage="send", error=error)
                video.file_id = None
                lock = None

            if not video.file_id:
                if not video.content:
                    cls._load_video_from_disk(entry, video)
                started = monotonic()
                log_video_cache(entry.service, "upload", "upload_start")
                br = bot.send_response_message_item(rmi)
                result = "upload_done" if br.success else "upload_failed"
                log_video_cache(entry.service, "upload", result, started=started)
                if br.success and lock:
                    cls._save_telegram_file_id(entry, bot_id, br, lock)
                elif br.success:
                    log_video_cache(entry.service, "upload", "file_id_not_saved")
                return br

        # Another chat uploaded the video. Release the lock before sending by ID.
        log_video_cache(entry.service, "upload", "hit_after_wait")
        return cls._send_by_file_id(bot, rmi, entry.service, allow_retry=rejected is None)

    @staticmethod
    def _save_telegram_file_id(entry: VideoCache, bot_id: str, br: BotResponse, lock) -> None:
        try:
            file_id = br.response["result"]["video"]["file_id"]
        except KeyError, TypeError:
            file_id = None
        if not isinstance(file_id, str) or not file_id:
            log_video_cache(entry.service, "upload", "file_id_missing")
            return
        try:
            saved = lock.owned() and entry.replace_telegram_file_id(bot_id, None, file_id)
            log_video_cache(entry.service, "upload", "file_id_saved" if saved else "file_id_not_saved")
        except CACHE_ERRORS as error:
            # The message was delivered. A cache failure must never replay it.
            log_video_cache(entry.service, "upload", "file_id_not_saved")
            logger.warning("video_cache result=telegram_write_failed error=%s", type(error).__name__)

    def _video_response(
        self,
        data: VideoData,
        url: str,
        download: Callable[[], VideoAttachment],
        video_id: str | int | None = None,
    ) -> MediaServiceResponse:
        identity = data.video_id if video_id is None else video_id
        if cached := self._get_cached(data.channel_id, identity, data.title):
            return cached
        video = download()
        if video.content and self._should_cache_attachment(video):
            return self._cache_video(str(data.channel_id), str(identity), data.title or "", url, video.content)
        return MediaServiceResponse(text=data.title, attachments=[video], video_title=data.title)

    def _get_cached(self, channel_id, video_id, title) -> MediaServiceResponse | None:
        """
        Получение кэшированного видео
        """
        try:
            cache = VideoCache.objects.get(kind=VideoCache.Kind.PUBLIC, channel_id=channel_id, video_id=video_id)
            cache.register_hit()
            text = self._get_download_cache_text(title, cache.video.url, cache.source_url)
            return MediaServiceResponse(
                text=text,
                attachments=None,
                cache=cache,
                cache_url=self._get_cached_url(cache.video.url),
                video_title=title,
            )
        except VideoCache.DoesNotExist:
            return None

    def _should_cache_attachment(self, attachment: Attachment) -> bool:
        if self.media_keys.force_cache:
            return True

        return attachment.get_size_mb() > self.bot.max_video_size_mb

    def _cache_video(
        self,
        channel_id: str,
        video_id: str,
        title: str,
        source_url: str,
        content: bytes,
    ) -> MediaServiceResponse:
        """
        Сохранение видео в кэш
        """

        filename = f"{title}.mp4"
        filename = prepare_filename(filename)

        cache = VideoCache(
            service=self.cache_service,
            size_bytes=len(content),
            channel_id=channel_id,
            video_id=video_id,
            filename=filename,
            source_url=source_url,
        )
        # A link that has expired must never serve another upload with the same title.
        cache.video.save(f"{uuid4().hex}.mp4", content=ContentFile(content, name=filename))
        text = self._get_download_cache_text(title, cache.video.url, cache.source_url)
        return MediaServiceResponse(
            text=text,
            attachments=None,
            cache=cache,
            cache_url=self._get_cached_url(cache.video.url),
            video_title=title,
        )

    def _get_download_cache_text(self, title, cache_video_url, cache_video_source_url):
        url = unquote(cache_video_url)
        formatted_original_video_url = self.bot.get_formatted_url(title, cache_video_source_url)
        formatted_cached_video_url = self.bot.get_formatted_url("здесь", self._get_cached_url(url))
        return f"{formatted_original_video_url}\nСкачать можно {formatted_cached_video_url}"

    @staticmethod
    def _get_cached_url(cache_video_url: str) -> str:
        return PETROVICH_DOMAIN + cache_video_url

    @classmethod
    def save_to_disk(cls, media_response: MediaServiceResponse, folder: str, filename: str):
        path = env.str("DISK_SAVE_PATH")

        show_name_correct = prepare_filename(str(folder))
        series_name_correct = prepare_filename(str(filename))

        show_folder = os.path.join(path, show_name_correct)
        if not os.path.exists(show_folder):
            os.makedirs(show_folder)
        full_path = os.path.join(show_folder, f"{series_name_correct}.mp4")

        if media_response.cache:
            shutil.copyfile(media_response.cache.video.path, full_path)
        else:
            if not media_response.attachments:
                raise ValueError("attachments are required")
            content = media_response.attachments[0].content
            if content is None:
                raise ValueError("attachment content is required")
            with open(full_path, "wb") as f:
                f.write(content)
