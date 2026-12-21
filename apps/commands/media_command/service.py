import dataclasses
import os
import shutil
from collections.abc import Callable, Sequence
from hashlib import sha256
from urllib.parse import unquote
from uuid import uuid4

from django.core.files.base import ContentFile
from django.utils import timezone

from apps.bot.core.bot.bot import Bot
from apps.bot.core.event.event import Event
from apps.bot.core.messages.attachments.attachment import Attachment
from apps.bot.core.messages.attachments.photo import PhotoAttachment
from apps.bot.core.messages.attachments.video import VideoAttachment
from apps.commands.media_command.models import VideoCache
from apps.connectors.parsers.media_command.data import VideoData
from apps.shared.utils.utils import prepare_filename
from apps.shared.utils.video.video_cache import VideoFiles, VideoKey, cached_download
from petrovich.settings import PETROVICH_DOMAIN, env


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

    def _cached_short(self, key: VideoKey | None, download: Callable[[], MediaServiceResponse]) -> MediaServiceResponse:
        if key is None:
            return download()
        previous_id = None

        def read() -> MediaServiceResponse | None:
            nonlocal previous_id
            entry = VideoCache.find_private(key)
            previous_id = entry.pk if entry else None
            if not entry or entry.expires_at <= timezone.now():
                return None
            return self._read_short(entry)

        return cached_download(key, read, download, lambda result: self._save_short(key, result, previous_id))

    @staticmethod
    def _read_short(entry: VideoCache) -> MediaServiceResponse:
        info = entry.metadata
        content, thumbnail = VideoFiles(entry.service, entry.filename).read(info["checksum"])
        video = VideoAttachment()
        video.content = content
        video.width, video.height, video.duration = info["width"], info["height"], info["duration"]
        if thumbnail:
            video.thumbnail = PhotoAttachment()
            video.thumbnail.content = thumbnail
        entry.register_hit()
        return MediaServiceResponse(text=info["text"], video_title=info["title"], attachments=[video])

    @staticmethod
    def _save_short(key: VideoKey, result: MediaServiceResponse, previous_id: int | None) -> None:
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
                VideoCache.store_private(key, files.filename, len(video.content), metadata, previous_id)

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
