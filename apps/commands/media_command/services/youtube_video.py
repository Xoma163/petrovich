import re
from contextlib import nullcontext
from urllib.parse import parse_qs, urlsplit

from apps.bot.core.chat_action_sender import ChatActionSender
from apps.bot.core.chat_actions import ChatActionEnum
from apps.commands.media_command.service import MediaService, MediaServiceResponse
from apps.connectors.parsers.media_command.data import VideoData
from apps.connectors.parsers.media_command.youtube.video import YoutubeVideo
from apps.shared.decorators import retry
from apps.shared.exceptions import PSkip, PWarning
from apps.shared.utils.video.video_cache import VideoKey


class YoutubeVideoService(MediaService):
    cache_service = "youtube"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.service = YoutubeVideo(log_filter=self.event.log_filter)

    @retry(3, Exception, sleep_time=2, except_exceptions=(PWarning, PSkip))
    def get_content_by_url(self, url: str) -> MediaServiceResponse:
        # Shorts can wait for another chat without ever entering _download().
        # Regular links must stay silent until the group duration check passes.
        with self._video_action() if urlsplit(url).path.startswith("/shorts/") else nullcontext():
            return self._get_video_with_cache(url, self._audio_language())

    def _video_action(self) -> ChatActionSender:
        return ChatActionSender(self.bot, ChatActionEnum.UPLOAD_VIDEO, self.event.peer_id, self.event.message_thread_id)

    def _audio_language(self) -> str | None:
        if self.media_keys.language_ru:
            return "ru"
        if self.media_keys.language_en:
            return "en"
        return None

    def _get_video_with_cache(self, url: str, audio_language: str | None) -> MediaServiceResponse:
        video_id = self._video_id(url)
        if not video_id or self.media_keys.force_cache:
            return self._download(url, audio_language)
        quality = "best" if self.media_keys.high_resolution else "default"
        key = VideoKey(self.cache_service, video_id, f"{quality}:{audio_language or 'original'}")
        return self._get_cached_video(key, lambda: self._download(url, audio_language))

    @staticmethod
    def _video_id(url: str) -> str | None:
        parts = urlsplit(url)
        if parts.hostname in ("youtu.be", "www.youtu.be"):
            candidate = parts.path.removeprefix("/")
        elif parts.path == "/watch":
            ids = parse_qs(parts.query, keep_blank_values=True).get("v", [])
            candidate = ids[0] if len(ids) == 1 else ""
        elif parts.path.startswith("/shorts/"):
            candidate = parts.path.removeprefix("/shorts/")
        else:
            return None
        match = re.fullmatch(r"([a-zA-Z0-9_-]{11})/?", candidate)
        return match[1] if match else None

    def _download(self, url: str, audio_language: str | None) -> MediaServiceResponse:
        # Если нет форс флага, сообщение из чата, длительность видео более 2-х минут, не было вызова команды, видео - не шортс тогда скип
        limit_duration = not self.media_keys.force and self.event.is_from_chat and not self.has_command_name
        video_data = self.service.get_video_info(
            url,
            high_res=self.media_keys.high_resolution,
            audio_language=audio_language,
            check_duration=self._check_duration if limit_duration else None,
        )

        # Early metadata may not include the duration or video type.
        if limit_duration and not video_data.is_short_video:
            self._check_duration(video_data.duration)

        with self._video_action():
            result = self._get_content_by_url(video_data, url)
            result.cacheable = self._can_cache_short(video_data, url)
            return result

    @staticmethod
    def _check_duration(duration: int | None) -> None:
        if duration is not None and duration > 120:
            raise PSkip()

    def _can_cache_short(self, data: VideoData, url: str) -> bool:
        # A /shorts/ URL can also point to a regular video. Never let a forged
        # path bypass the implicit group-chat duration check via /watch.
        return bool(
            data.video_id == self._video_id(url)
            and data.is_short_video
            and ((data.extra_data or {}).get("is_short") or (data.duration or 0) <= 120)
        )

    def _get_content_by_url(self, data: VideoData, url: str) -> MediaServiceResponse:
        return self._video_response(data, url, lambda: self.service.download_video(data), self._public_cache_id(data))

    @staticmethod
    def _public_cache_id(data: VideoData) -> str | int | None:
        selected_audio_language = (data.extra_data or {}).get("audio_language")
        if selected_audio_language:
            return f"{data.video_id}:{selected_audio_language}"
        return data.video_id

    def check_valid_url(self, url: str) -> None:
        self.service.check_url_is_video(url)

    @classmethod
    def urls(cls) -> list[str]:
        return ["www.youtube.com", "youtube.com", "www.youtu.be", "youtu.be", "m.youtube.com"]
