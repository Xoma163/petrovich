from time import monotonic

import requests

from apps.bot.core.chat_action_sender import ChatActionSender
from apps.bot.core.chat_actions import ChatActionEnum
from apps.bot.core.messages.attachments.video import VideoAttachment
from apps.bot.core.messages.telegram.message import TgMessage
from apps.commands.media_command.service import MediaService, MediaServiceResponse
from apps.connectors.parsers.media_command.boosty import Boosty
from apps.connectors.parsers.media_command.data import VideoData
from apps.shared.decorators import retry
from apps.shared.exceptions import PWarning
from apps.shared.utils.media_logging import InvalidMedia, log_media_fallback


class _InvalidContentLength(requests.RequestException):
    pass


class BoostyService(MediaService):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.service = Boosty()

    def get_content_by_url(self, url: str) -> MediaServiceResponse:
        message = self.event.message
        auth_cookie = None
        if isinstance(message, TgMessage):
            auth_cookie = message.boosty_auth
            message.boosty_auth = None
        with ChatActionSender(self.bot, ChatActionEnum.UPLOAD_VIDEO, self.event.peer_id, self.event.message_thread_id):
            return self._get_content_by_url(url, auth_cookie)

    @retry(3, requests.RequestException, sleep_time=2)
    def _get_content_by_url(self, url: str, auth_cookie: str | None) -> MediaServiceResponse:
        video_data = self.service.get_video_info(url, auth_cookie)
        if not video_data.channel_id or not video_data.video_id or not video_data.title:
            raise PWarning(Boosty.UNAVAILABLE)
        if cached := self._get_cached(video_data.channel_id, video_data.video_id, video_data.title):
            return cached

        started = monotonic()
        try:
            va = self._download_video(video_data)
        except (requests.RequestException, PWarning) as error:
            if not (video_data.extra_data or {}).get("from_yt_dlp"):
                raise
            stage = "download" if video_data.video_download_url else "format"
            reason = "invalid_content_length" if isinstance(error, _InvalidContentLength) else "download_failed"
            log_media_fallback("boosty", "yt_dlp", "requests", reason, stage=stage, error=error, started=started)
            va = None
        if va is None:
            fallback = self.service.get_http_video_info(url, auth_cookie)
            if (fallback.channel_id, fallback.video_id) != (video_data.channel_id, video_data.video_id):
                raise PWarning(Boosty.UNAVAILABLE)
            va = self._download_video(fallback)

        if va.content and self._should_cache_attachment(va):
            return self._cache_video(
                str(video_data.channel_id),
                str(video_data.video_id),
                video_data.title,
                self.service.normalize_url(url),
                va.content,
            )
        return MediaServiceResponse(text=video_data.title, attachments=[va], video_title=video_data.title)

    def _download_video(self, video_data: VideoData) -> VideoAttachment:
        self.service.set_download_url(video_data, high_res=self.media_keys.high_resolution)
        va = self.bot.get_video_attachment(
            url=video_data.video_download_url,
            peer_id=self.event.peer_id,
            message_thread_id=self.event.message_thread_id,
            thumbnail_url=video_data.thumbnail_url,
            duration=video_data.duration,
            width=video_data.width,
            height=video_data.height,
        )
        try:
            content = va.download_content(chunk_size=self.service.DOWNLOAD_CHUNK_SIZE)
        except KeyError, ValueError:
            # Parallel downloads need a valid Content-Length on the CDN's HEAD response.
            raise _InvalidContentLength("Invalid Boosty video response") from None
        except requests.RequestException as error:
            # Keep the error type/status for media_request_errors, not the signed CDN URL.
            raise type(error)("Boosty video download failed", response=error.response) from None
        va.public_download_url = None
        if content[4:8] != b"ftyp":
            raise InvalidMedia("invalid_mp4", "Не удалось скачать видео Boosty. Попробуйте позже")
        return va

    @classmethod
    def urls(cls) -> list[str]:
        return ["boosty.to", "www.boosty.to"]
