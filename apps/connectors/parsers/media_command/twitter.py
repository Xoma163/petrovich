import re
from urllib.parse import urlparse

import yt_dlp

from apps.shared.exceptions import PWarning
from apps.shared.utils.media_logging import log_media_fallback
from apps.shared.utils.video.yt_dlp_video_downloader import YtDlpVideoDownloader, _NothingLogger


class _TwitterLogger(_NothingLogger):
    def warning(self, msg):
        # TwitterIE catches HTTP 429 internally. Do not forward arbitrary yt-dlp diagnostics.
        if "Rate-limit exceeded; falling back to syndication endpoint" in msg:
            log_media_fallback("twitter", "yt_dlp", "syndication", "http_429", kind="post")


class TwitterAPIResponseItem:
    CONTENT_TYPE_IMAGE = "image"
    CONTENT_TYPE_VIDEO = "video"

    def __init__(self, content_type, download_url):
        if content_type not in (self.CONTENT_TYPE_IMAGE, self.CONTENT_TYPE_VIDEO):
            raise RuntimeError(f"content_type must be {self.CONTENT_TYPE_IMAGE} or {self.CONTENT_TYPE_VIDEO}")
        self.content_type = content_type
        self.download_url = download_url


class TwitterAPIResponse:
    def __init__(self):
        self.items: list[TwitterAPIResponseItem] = []
        self.caption: str = ""

    def add_item(self, item):
        self.items.append(item)


class Twitter:
    def get_post_data(self, url: str) -> TwitterAPIResponse:
        match = re.search(
            r"/(?:status(?:es)?|i/videos(?:/tweet)?|i/cards/tfw/v1)/([0-9]{1,20})(?:/|$)",
            urlparse(url).path,
        )
        if not match:
            raise PWarning("Пришлите ссылку на публикацию X/Twitter")
        tweet_id = match.group(1)
        try:
            post_data = self._get_status(tweet_id)
        except yt_dlp.utils.YoutubeDLError as exc:
            raise PWarning("Не удалось получить данные X/Twitter. Попробуйте позже") from exc

        if not isinstance(post_data, dict) or post_data.get("id_str") != tweet_id:
            raise PWarning(
                "Не удалось получить публикацию X/Twitter. Проверьте, открывается ли она без входа в аккаунт"
            )

        return self._get_text_and_attachments(post_data)

    @staticmethod
    def _get_status(tweet_id: str) -> dict:
        # extract_info() drops photos, flattens line breaks and can follow links in text-only posts.
        params = YtDlpVideoDownloader._prepare_ydl_params(
            {"socket_timeout": 20, "cachedir": False, "logger": _TwitterLogger()}
        )
        with yt_dlp.YoutubeDL(params) as ydl:
            extractor = ydl.get_info_extractor("Twitter")
            extractor.initialize()
            return extractor._extract_status(tweet_id)

    def _get_text_and_attachments(self, post_data: dict) -> TwitterAPIResponse:
        text = post_data.get("full_text", post_data.get("text"))
        if not isinstance(text, str):
            raise PWarning("Не удалось прочитать публикацию X/Twitter. Попробуйте позже")

        response = TwitterAPIResponse()
        response.caption = text[: self._get_finish_text_pos(post_data)]

        if "full_text" in post_data:
            media_data = (post_data.get("extended_entities") or {}).get("media")
        else:
            # The syndication fallback can include quoted media in extended_entities.
            media_data = post_data.get("mediaDetails")

        for entity in media_data or []:
            if entity.get("type") in ("video", "animated_gif"):
                video = self._get_video((entity.get("video_info") or {}).get("variants") or [])
                response.add_item(TwitterAPIResponseItem(TwitterAPIResponseItem.CONTENT_TYPE_VIDEO, video))
            elif entity.get("type") == "photo":
                photo = entity.get("media_url_https")
                if not photo:
                    raise PWarning("Не удалось получить ссылку на фото X/Twitter")
                response.add_item(TwitterAPIResponseItem(TwitterAPIResponseItem.CONTENT_TYPE_IMAGE, photo))

        if not response.caption.strip() and not response.items:
            raise PWarning("Не удалось получить текст или медиа публикации X/Twitter")
        return response

    @staticmethod
    def _get_finish_text_pos(post_data: dict) -> int | None:
        text_range = post_data.get("display_text_range")
        if isinstance(text_range, list) and len(text_range) == 2 and isinstance(text_range[1], int):
            return text_range[1]
        return None

    @staticmethod
    def _get_video(video_info: list) -> str:
        videos = (
            variant
            for variant in video_info
            if variant.get("content_type") == "video/mp4" and variant.get("url") and variant.get("bitrate") is not None
        )
        best_video = max(videos, key=lambda x: x["bitrate"], default=None)
        if not best_video:
            raise PWarning("Не удалось найти видео X/Twitter в формате MP4")
        return best_video["url"]
