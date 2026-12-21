import re
from time import monotonic
from urllib.parse import parse_qs, urlsplit

import httpx
import requests
from twitchdl import twitch
from twitchdl.commands.download import get_clip_authenticated_url
from twitchdl.exceptions import ConsoleError

from apps.bot.core.chat_action_sender import ChatActionSender
from apps.bot.core.chat_actions import ChatActionEnum
from apps.commands.media_command.service import MediaServiceResponse, MediaService
from apps.shared.exceptions import PSkip, PWarning
from apps.shared.utils.media_logging import InvalidMedia, log_media_fallback
from apps.shared.utils.video.yt_dlp_video_downloader import YtDlpVideoDownloader


class TwitchClipsService(MediaService):
    INVALID_LINK = "Пришлите ссылку на клип Twitch"
    UNAVAILABLE = "Не удалось скачать клип Twitch. Проверьте ссылку и доступ к клипу"

    @classmethod
    def _clip_slug(cls, url: str) -> str | None:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or parts.hostname not in cls.urls():
            return None
        if parts.hostname == "clips.twitch.tv":
            if parts.path.rstrip("/") == "/embed":
                slug = parse_qs(parts.query).get("clip", [""])[0]
                return slug if re.fullmatch(r"[a-zA-Z0-9_-]+", slug) else None
            pattern = r"/(?:[a-zA-Z0-9_]+/)?([a-zA-Z0-9_-]+)/?"
        else:
            pattern = r"/(?:[a-zA-Z0-9_]+/)?clip/([a-zA-Z0-9_-]+)/?"
        match = re.fullmatch(pattern, parts.path)
        return match[1] if match else None

    def check_valid_url(self, url: str) -> None:
        if not self._clip_slug(url):
            if not self.has_command_name:
                raise PSkip()
            raise PWarning(self.INVALID_LINK)

    def get_content_by_url(self, url: str) -> MediaServiceResponse:
        with ChatActionSender(self.bot, ChatActionEnum.UPLOAD_VIDEO, self.event.peer_id, self.event.message_thread_id):
            return self._get_content_by_url(url)

    def _get_content_by_url(self, url: str) -> MediaServiceResponse:
        slug = self._clip_slug(url)
        if not slug:
            raise PWarning(self.INVALID_LINK)
        started = monotonic()
        stage = "metadata"
        failure = None
        try:
            info = YtDlpVideoDownloader().extract_info(
                f"https://clips.twitch.tv/{slug}",
                {"format": "best[ext=mp4][protocol=https]", "socket_timeout": 7, "extractor_retries": 0},
            )
        except (PWarning, OSError, ValueError, KeyError, IndexError, TypeError) as error:
            reason, failure = "extractor_error", error
        else:
            if not isinstance(info, dict):
                reason = "missing_clip"
            elif info.get("display_id") != slug:
                reason = "clip_id_mismatch"
            elif not info.get("title"):
                reason = "missing_title"
            elif not info.get("url"):
                reason = "missing_video_url"
            else:
                stage = "download"
                started = monotonic()
                try:
                    return self._download_clip(info["title"], info["url"], info.get("duration"))
                except (requests.RequestException, PWarning) as error:
                    reason, failure = "download_failed", error

        log_media_fallback("twitch_clips", "yt_dlp", "twitch_dl", reason, stage=stage, error=failure, started=started)
        try:
            clip = twitch.get_clip(slug)
            if not clip or not clip.get("title"):
                raise PWarning(self.UNAVAILABLE)
            video_url = get_clip_authenticated_url(slug, "source")
        except ConsoleError, twitch.GQLError, httpx.HTTPError, KeyError, IndexError, TypeError, ValueError:
            raise PWarning(self.UNAVAILABLE) from None
        return self._download_clip(clip["title"], video_url, clip.get("durationSeconds"))

    def _download_clip(self, title: str, video_url: str, duration: int | None) -> MediaServiceResponse:
        # Both extractors return signed progressive MP4 URLs. Reuse the attachment's HTTP retries.
        if not isinstance(video_url, str) or not video_url.startswith("https://"):
            raise InvalidMedia("invalid_video_url", self.UNAVAILABLE)
        video = self.bot.get_video_attachment(
            url=video_url,
            peer_id=self.event.peer_id,
            message_thread_id=self.event.message_thread_id,
            duration=duration,
            send_chat_action=False,
        )
        content = video.download_content()
        video.public_download_url = None
        if content[4:8] != b"ftyp":
            raise InvalidMedia("invalid_mp4", self.UNAVAILABLE)
        return MediaServiceResponse(text=title, attachments=[video], video_title=title)

    @classmethod
    def urls(cls) -> list[str]:
        return ["clips.twitch.tv", "twitch.tv", "www.twitch.tv", "m.twitch.tv", "go.twitch.tv"]
