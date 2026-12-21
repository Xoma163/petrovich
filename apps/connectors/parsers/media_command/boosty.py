import json
import re
from time import monotonic
from urllib.parse import urlsplit

import requests
import yt_dlp
from bs4 import BeautifulSoup
from yt_dlp.extractor.boosty import BoostyIE

from apps.connectors.utils import get_default_headers
from apps.connectors.parsers.media_command.data import VideoData
from apps.shared.exceptions import PWarning
from apps.shared.utils.media_logging import InvalidMedia, log_media_fallback
from apps.shared.utils.video.yt_dlp_video_downloader import YtDlpVideoDownloader


class _BoostyPostIE(BoostyIE):
    post: dict | None = None

    def _download_json(self, url_or_request, video_id, *args, **kwargs):
        # The normalized id is not the OK video vid used by VideoCache. Preserve
        # the original post, including access, dimensions and the post title.
        post = super()._download_json(url_or_request, video_id, *args, **kwargs)
        if post.get("id") != video_id:
            raise InvalidMedia("post_id_mismatch", Boosty.UNAVAILABLE)
        if post.get("hasAccess") is not True:
            raise InvalidMedia("access_denied", Boosty.UNAVAILABLE)
        self.post = post
        # Only the first native video is sent. Don't fetch HLS/DASH manifests
        # or follow external embeds while handling the user's auth cookie.
        video = next((item for item in post["data"] if item.get("vid")), None)
        if not video or video.get("type") != "ok_video":
            raise InvalidMedia("missing_native_video", Boosty.NO_VIDEO)
        direct = [entry for entry in video.get("playerUrls") or [] if entry.get("type") in Boosty.QUALITIES]
        title = post.get("title") or video.get("title") or "Видео Boosty"
        return {**post, "title": title, "data": [{**video, "playerUrls": direct}]}


class Boosty:
    DOWNLOAD_CHUNK_SIZE = 10 * 1024 * 1024  # 10mb
    QUALITIES = ("ultra_hd", "quad_hd", "full_hd", "high", "medium", "low")
    UNAVAILABLE = "Не удалось прочитать данные публикации Boosty. Попробуйте позже"
    NO_VIDEO = "В полученных данных публикации Boosty нет видео"
    INVALID_LINK = "Не удалось распознать ссылку Boosty. Пришлите ссылку на публикацию"

    @classmethod
    def normalize_url(cls, url: str) -> str:
        parts = urlsplit(url)
        if (
            parts.scheme not in ("https", "http")
            or parts.hostname not in ("boosty.to", "www.boosty.to")
            or not re.fullmatch(r"/[\w.-]+/posts/[\w-]+/?", parts.path)
            or parts.path.split("/")[1] in (".", "..")
        ):
            raise PWarning(cls.INVALID_LINK)
        return "https://boosty.to" + parts.path.rstrip("/")

    @classmethod
    def get_video_info(cls, post_url: str, auth_cookie: str | None = None) -> VideoData:
        post_url = cls.normalize_url(post_url)
        params = YtDlpVideoDownloader._prepare_ydl_params(
            {"socket_timeout": 7, "extractor_retries": 0, "cachedir": False, "http_headers": get_default_headers()}
        )
        started = monotonic()
        try:
            with yt_dlp.YoutubeDL(params) as ydl:
                extractor = _BoostyPostIE(ydl)
                if auth_cookie:
                    extractor._set_cookie("boosty.to", "auth", auth_cookie, secure=True)
                info = extractor.extract(post_url)
            urls = {fmt["format_id"]: fmt["url"] for fmt in info["formats"]}
            return cls._parse_post(extractor.post, post_url, urls)
        except (yt_dlp.utils.YoutubeDLError, OSError) as error:
            log_media_fallback("boosty", "yt_dlp", "requests", "extractor_error", error=error, started=started)
        except (PWarning, ValueError, KeyError, TypeError, IndexError, AttributeError) as error:
            log_media_fallback("boosty", "yt_dlp", "requests", "invalid_metadata", error=error, started=started)
        return cls.get_http_video_info(post_url, auth_cookie)

    @classmethod
    def get_http_video_info(cls, post_url: str, auth_cookie: str | None) -> VideoData:
        post_url = cls.normalize_url(post_url)
        cookies = {}
        if auth_cookie:
            cookies["auth"] = auth_cookie
        # Boosty signs OK CDN URLs for the User-Agent used to request the post.
        # Downloader uses the same project-wide headers, otherwise the CDN can
        # return an empty two-byte response instead of the video.
        response = requests.get(
            post_url, cookies=cookies, headers=get_default_headers(), timeout=30, allow_redirects=False
        )
        response.raise_for_status()
        if response.is_redirect:
            raise PWarning(cls.UNAVAILABLE)
        bs4 = BeautifulSoup(response.text, "html.parser")
        initial_state = bs4.select_one("#initial-state")
        if initial_state is None:
            raise PWarning("Boosty не вернул данные публикации. Проверьте ссылку и доступ к посту")
        try:
            data = json.loads(initial_state.text)
            posts = data["posts"]["postsList"]["data"]["posts"]
            post = next((item for item in posts if item.get("id") == post_url.rsplit("/", 1)[1]), None)
            return cls._parse_post(post, post_url)
        except ValueError, KeyError, IndexError, TypeError, AttributeError:
            raise PWarning(cls.UNAVAILABLE) from None

    @classmethod
    def _parse_post(cls, post, post_url, urls=None) -> VideoData:
        if not post or post.get("id") != post_url.rsplit("/", 1)[1]:
            raise PWarning(cls.UNAVAILABLE)
        post_data = post.get("data")
        if not post_data or post.get("hasAccess") is not True:
            raise PWarning(
                "Boosty не вернул содержимое публикации. Проверьте ссылку и доступ к посту. Если пост требует подписки, а у Вас есть доступ, можно передать данные входа:\n"
                "1. Откройте пост в любом браузере\n"
                "2. Нажмите F12 и перейдите во вкладку Application(Приложение)\n"
                "3. Слева во вкладке Storage(Хранилище) найдите вкладку Cookies, выберите там сайт boosty.to\n"
                "4. Скопируйте содержимое auth\n"
                "5. Пришлите мне снова ссылку на видео и на следующей строчке содержимое auth\n"
                "6. Cookies дают доступ к аккаунту. Не отправляйте их в групповой чат. Сообщение может попасть в логи бота; удаление из чата не удаляет логи\n"
                "\n"
                "Пример (вместо точек будет набор символов):\n"
                "https://boosty.to/amazinguser/posts/12345678-aabb-ccdd-eeff-123456789012\n"
                "...accessToken...refreshToken...expiresAt......"
            )
        video_info_list = [x for x in post_data if x.get("vid")]
        if not video_info_list:
            raise PWarning(cls.NO_VIDEO)
        video_info = video_info_list[0]

        author_id = post["user"]["id"]
        author_name = post["user"]["name"]
        post_title = post.get("title") or video_info.get("title") or "Видео Boosty"
        video_id = video_info["vid"]
        if not author_id:
            raise PWarning(cls.UNAVAILABLE)
        width = video_info.get("width")
        height = video_info.get("height")
        thumbnail = video_info.get("defaultPreview") or video_info.get("preview")

        try:
            description = "\n".join([json.loads(x["content"])[0] for x in post_data if x.get("content")])
        except Exception:
            description = None

        from_yt_dlp = urls is not None
        if urls is None:
            urls = {x["type"]: x["url"] for x in video_info.get("playerUrls") or [] if x.get("url")}

        return VideoData(
            title=post_title,
            description=description,
            channel_id=author_id,
            channel_title=author_name,
            video_id=video_id,
            duration=video_info.get("duration"),
            width=width,
            height=height,
            thumbnail_url=thumbnail,
            extra_data={"player_urls_dict": urls, "from_yt_dlp": from_yt_dlp},
        )

    @classmethod
    def set_download_url(cls, video_data: VideoData, high_res=False):
        if video_data.extra_data is None:
            raise PWarning(cls.UNAVAILABLE)
        player_urls_dict = video_data.extra_data["player_urls_dict"]
        qualities_order = cls.QUALITIES if high_res else cls.QUALITIES[2:]

        for quality in qualities_order:
            video_url = player_urls_dict.get(quality)
            if isinstance(video_url, str) and video_url.startswith("https://"):
                video_data.video_download_url = video_url
                break
        else:
            raise InvalidMedia(
                "no_eligible_format", "Не удалось получить доступный формат видео Boosty. Попробуйте позже"
            )
