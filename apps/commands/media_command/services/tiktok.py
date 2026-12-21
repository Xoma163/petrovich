import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from io import BytesIO

import requests
from PIL import Image
from requests import HTTPError

from apps.bot.core.chat_action_sender import ChatActionSender
from apps.bot.core.chat_actions import ChatActionEnum
from apps.bot.core.messages.attachments.audio import AudioAttachment
from apps.bot.core.messages.attachments.video import VideoAttachment
from apps.commands.media_command.service import MediaServiceResponse, MediaService
from apps.connectors.parsers.media_command.tiktok import TikTok, TikTokPhotos
from apps.connectors.utils import get_default_headers
from apps.shared.exceptions import PSkip, PWarning


@dataclass
class TikTokPhotoResponse(MediaServiceResponse):
    audio: AudioAttachment | None = None


class TikTokService(MediaService):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.service = TikTok()

    def get_content_by_url(self, url: str) -> MediaServiceResponse:
        with ChatActionSender(self.bot, ChatActionEnum.UPLOAD_VIDEO, self.event.peer_id, self.event.message_thread_id):
            return self._get_content_by_url(url)

    def _get_content_by_url(self, url: str) -> MediaServiceResponse:
        for attempt in range(3):
            video_data = self.service.get_post(url)
            if isinstance(video_data, TikTokPhotos):
                return self._get_photos(video_data)
            va = self.bot.get_video_attachment(
                url=video_data.video_download_url,
                peer_id=self.event.peer_id,
                message_thread_id=self.event.message_thread_id,
                thumbnail_url=video_data.thumbnail_url,
                width=video_data.width,
                height=video_data.height,
            )
            extra = video_data.extra_data or {}
            try:
                self._download_video(va, extra.get("cookies", {}), extra.get("headers", {}))
            except HTTPError as error:
                if error.response is None or error.response.status_code != 403 or attempt == 2:
                    raise
                logging.getLogger("bot").info("TikTok CDN route=refresh reason=http_403")
                continue

            content = va.content
            if not content or content.lstrip()[:32].lower().startswith((b"<!doctype html", b"<html")):
                raise PWarning("TikTok не отдал видео. Попробуйте позже")

            return MediaServiceResponse(text=None, attachments=[va], video_title="")
        raise PWarning(TikTok.UNAVAILABLE)

    @staticmethod
    def _download_video(attachment: VideoAttachment, cookies: dict, headers: dict) -> None:
        try:
            attachment.download_content(cookies=cookies, headers=headers)
        except HTTPError as error:
            if error.response is None or error.response.status_code != 403 or "tt_chain_token" not in cookies:
                raise
            logging.getLogger("bot").info("TikTok CDN route=cookie_fallback reason=http_403")
            attachment.download_content(
                cookies={key: value for key, value in cookies.items() if key != "tt_chain_token"}, headers=headers
            )

    def _get_photos(self, post: TikTokPhotos) -> TikTokPhotoResponse:
        with ThreadPoolExecutor(max_workers=4) as pool:
            photos = [
                self.bot.get_photo_attachment(_bytes=content, filename=f"photo_{i}.jpg", send_chat_action=False)
                for i, content in enumerate(pool.map(self._download_photo, post.images), 1)
            ]
        return TikTokPhotoResponse(attachments=photos, audio=self._get_music(post))

    @staticmethod
    def _download_file(url: str, limit: int) -> bytes:
        headers = {**get_default_headers(), "Referer": "https://www.tiktok.com/"}
        with requests.get(url, headers=headers, allow_redirects=False, timeout=7, stream=True) as response:
            response.raise_for_status()
            if response.status_code != 200:
                return b""
            body = bytearray()
            for block in response.iter_content(64 * 1024):
                body.extend(block)
                if len(body) > limit:
                    return b""
            return bytes(body)

    @classmethod
    def _download_photo(cls, urls: list[str]) -> bytes:
        for index, url in enumerate(urls):
            if index:
                logging.getLogger("bot").info("TikTok CDN route=photo_fallback reason=unusable_image")
            try:
                content = cls._download_file(url, 10 * 1024 * 1024)
                with Image.open(BytesIO(content)) as image:
                    if image.width * image.height > 25_000_000:
                        continue
                    image.load()
                    if image.format == "JPEG":
                        return content
                    output = BytesIO()
                    image.convert("RGB").save(output, format="JPEG", quality=95)
                    return output.getvalue()
            except OSError, EOFError, ValueError, Image.DecompressionBombError:
                continue
        raise PWarning("Не удалось скачать все фотографии TikTok. Попробуйте позже")

    def _get_music(self, post: TikTokPhotos) -> AudioAttachment | None:
        if not post.audio_url:
            return None
        try:
            content = self._download_file(post.audio_url, 20 * 1024 * 1024)
        except requests.RequestException:
            logging.getLogger("bot").info("TikTok audio skipped reason=download_failed")
            return None
        # TikTok also serves ID3-tagged MP3 files with a video/mp4 Content-Type.
        # Match MP4 handler types, not arbitrary occurrences of "vide" in audio data.
        handler = b"hdlr" + bytes(8)
        if content.startswith((b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2")):
            ext = "mp3"
        elif content[4:8] == b"ftyp" and handler + b"soun" in content and handler + b"vide" not in content:
            ext = "m4a"
        else:
            logging.getLogger("bot").info("TikTok audio skipped reason=invalid_content")
            return None
        return self.bot.get_audio_attachment(
            _bytes=content, filename=f"tiktok.{ext}", title=post.title, artist=post.artist, send_chat_action=False
        )

    def check_valid_url(self, url: str) -> None:
        if TikTok.supports_url(url):
            return
        if not self.has_command_name:
            raise PSkip()
        raise PWarning(TikTok.INVALID_LINK)

    @classmethod
    def urls(cls) -> list[str]:
        return list(TikTok.HOSTS)
