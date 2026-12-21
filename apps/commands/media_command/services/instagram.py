from hashlib import sha256
from urllib.parse import urlsplit

from apps.bot.consts import RoleEnum
from apps.commands.media_command.service import MediaServiceResponse, MediaService
from apps.connectors.parsers.media_command.instagram import InstagramAPIDataItem, InstagramAPIData
from apps.connectors.parsers.media_command.instagram import InstagramParser
from apps.shared.exceptions import PWarning
from apps.shared.utils.video.video_cache import VideoKey


class InstagramService(MediaService):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.service = InstagramParser()

    def get_content_by_url(self, url: str) -> MediaServiceResponse:
        return self._get_cached_video(self._cache_key(url), lambda: self._get_content_by_url(url))

    @staticmethod
    def _cache_key(url: str) -> VideoKey | None:
        path = urlsplit(url).path
        if match := InstagramParser.MEDIA_PATH.fullmatch(path):
            kind = "reel" if match[1] in ("reel", "reels") else "p"
            return VideoKey("instagram", match[2], kind)
        if InstagramParser.SHARE_PATH.fullmatch(path):
            return VideoKey("instagram", sha256(path.rstrip("/").encode()).hexdigest(), "share")
        return None

    def _get_content_by_url(self, url: str) -> MediaServiceResponse:
        data: InstagramAPIData = self.service.get_data(url)
        if data.is_highlight:
            photos = sum(item.content_type == InstagramAPIDataItem.CONTENT_TYPE_IMAGE for item in data.items)
            return MediaServiceResponse(
                text=f"В «Актуальном» {photos} фото и {len(data.items) - photos} видео.",
                summary_only=True,
            )

        attachments = []
        for item in data.items:
            if item.content_type == InstagramAPIDataItem.CONTENT_TYPE_IMAGE:
                attachment = self.bot.get_photo_attachment(url=item.download_url, send_chat_action=False)
            elif item.content_type == InstagramAPIDataItem.CONTENT_TYPE_VIDEO:
                attachment = self.bot.get_video_attachment(
                    url=item.download_url,
                    peer_id=self.event.peer_id,
                    message_thread_id=self.event.message_thread_id,
                    thumbnail_url=item.thumbnail_url,
                )
                attachment.download_content()
            else:
                continue
            attachments.append(attachment)

        return MediaServiceResponse(text=data.caption, attachments=attachments)

    @classmethod
    def urls(cls) -> list[str]:
        return ["www.instagram.com", "instagram.com"]


    def check_sender_role(self) -> None:
        if not self.event.sender.check_role(RoleEnum.TRUSTED):
            raise PWarning("Медиа инстаграмм доступен только для доверенных пользователей")
