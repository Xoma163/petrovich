import json
import logging
import re
from dataclasses import dataclass
from time import monotonic
from urllib.parse import urljoin, urlsplit

import requests
import yt_dlp
from bs4 import BeautifulSoup
from yt_dlp.extractor.tiktok import TikTokIE

from apps.connectors.parsers.media_command.data import VideoData
from apps.connectors.utils import get_default_headers
from apps.shared.exceptions import PWarning
from apps.shared.utils.media_logging import InvalidMedia, log_media_fallback
from apps.shared.utils.video.yt_dlp_video_downloader import YtDlpVideoDownloader


@dataclass
class TikTokPhotos:
    images: list[list[str]]
    audio_url: str | None
    title: str | None
    artist: str | None


class TikTok:
    HOSTS = ("www.tiktok.com", "tiktok.com", "m.tiktok.com", "vm.tiktok.com", "vt.tiktok.com")
    MEDIA_DOMAINS = (
        ".tiktok.com",
        ".tiktokv.com",
        ".tiktokcdn.com",
        ".tiktokcdn-eu.com",
        ".tiktokcdn-us.com",
        ".tiktokcdn-in.com",
    )
    POST = re.compile(r"/@([\w.-]*)/(video|photo)/([0-9]{1,20})/?")
    EMBED = re.compile(r"/(?:(?:h5/)?share/video|embed(?:/v2)?|v)/([0-9]{1,20})(?:\.html)?/?")
    INVALID_LINK = "Пришлите ссылку на видео или фотопубликацию TikTok"
    UNAVAILABLE = "Не удалось получить публикацию TikTok. Проверьте, открывается ли она без входа в аккаунт"
    LOGIN = "TikTok требует входа для просмотра этой публикации. Бот не может её скачать"
    LOGIN_MESSAGES = (
        "This post may not be comfortable for some audiences. Log in to make the most of your experience.",
        "This creator turned on audience controls. Log in to make the most of your TikTok experience.",
        "This post contains themes that some may find uncomfortable. Log in to make the most of your TikTok experience.",
    )

    @classmethod
    def _is_short(cls, host, path):
        if host in ("vm.tiktok.com", "vt.tiktok.com"):
            return bool(re.fullmatch(r"/[a-zA-Z0-9_-]+/?", path))
        return bool(re.fullmatch(r"/t/[a-zA-Z0-9_-]+/?", path))

    @classmethod
    def supports_url(cls, url: str) -> bool:
        parts = urlsplit(url)
        return parts.hostname in cls.HOSTS and bool(
            cls.POST.fullmatch(parts.path)
            or cls.EMBED.fullmatch(parts.path)
            or cls._is_short(parts.hostname, parts.path)
        )

    def _resolve(self, url: str) -> tuple[str, str, str]:
        for _ in range(4):
            parts = urlsplit(url)
            if parts.hostname not in self.HOSTS or parts.scheme not in ("http", "https"):
                break
            if parts.path.rstrip("/") == "/login":
                raise PWarning(self.LOGIN)
            if match := self.POST.fullmatch(parts.path):
                author, kind, post_id = match.groups()
                # The photo page can omit itemStruct. The video page for the same ID
                # includes imagePost.images and the optional music track.
                return f"https://www.tiktok.com/@{author or '_'}/video/{post_id}", post_id, kind
            if match := self.EMBED.fullmatch(parts.path):
                return f"https://www.tiktok.com/@_/video/{match[1]}", match[1], "video"
            if not self._is_short(parts.hostname, parts.path):
                break
            short_url = f"https://{parts.hostname}{parts.path}"
            response = self._request_page(short_url)
            if not response.is_redirect:
                break
            url = urljoin(short_url, response.headers["Location"])
        raise PWarning(self.INVALID_LINK)

    def get_post(self, url: str) -> VideoData | TikTokPhotos:
        target, post_id, kind = self._resolve(url)
        started = monotonic()
        try:
            item, status, cookies = self._extract(target, post_id)
            data = self._parse(item, status, cookies, post_id, kind)
        except yt_dlp.utils.YoutubeDLError as error:
            message = str(error).lower()
            if "log in for access" in message or "requiring login" in message:
                raise PWarning(self.LOGIN) from error
            log_media_fallback(
                "tiktok", "yt_dlp", "requests", "extractor_error", kind=kind, error=error, started=started
            )
        except (InvalidMedia, OSError, ValueError, KeyError, TypeError, IndexError, AttributeError) as error:
            log_media_fallback(
                "tiktok", "yt_dlp", "requests", "invalid_metadata", kind=kind, error=error, started=started
            )
        else:
            logging.getLogger("bot").info(
                "TikTok metadata route=yt_dlp kind=%s reason=ok yt_dlp_ms=%d",
                kind,
                round((monotonic() - started) * 1000),
            )
            return data

        response = self._request_page(target)
        if response.is_redirect:
            if urlsplit(response.headers["Location"]).path.rstrip("/") == "/login":
                raise PWarning(self.LOGIN)
            raise PWarning(self.UNAVAILABLE)
        soup = BeautifulSoup(response.content, "html.parser")
        if any(message in soup.get_text(" ", strip=True) for message in self.LOGIN_MESSAGES):
            raise PWarning(self.LOGIN)
        script = soup.find(id="__UNIVERSAL_DATA_FOR_REHYDRATION__")
        if not script:
            raise PWarning(self.UNAVAILABLE)
        try:
            detail = json.loads(script.text)["__DEFAULT_SCOPE__"]["webapp.video-detail"]
            item = (detail.get("itemInfo") or {}).get("itemStruct")
            data = self._parse(item, detail.get("statusCode", 0), response.cookies.get_dict(), post_id, kind)
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise PWarning(self.UNAVAILABLE) from error
        return data

    @staticmethod
    def _extract(url, post_id):
        # Standard extract_info() turns slideshows into audio-only results.
        params = YtDlpVideoDownloader._prepare_ydl_params(
            {"socket_timeout": 7, "extractor_retries": 0, "cachedir": False, "http_headers": get_default_headers()}
        )
        with yt_dlp.YoutubeDL(params) as ydl:
            extractor = TikTokIE(ydl)
            extractor.initialize()
            item, status = extractor._extract_web_data_and_status(url, post_id)
            cookies = {cookie.name: cookie.value for cookie in ydl.cookiejar.get_cookies_for_url(url)}
        return item, status, cookies

    @staticmethod
    def _request_page(url: str) -> requests.Response:
        for attempt in range(5):
            try:
                response = requests.get(url, headers=get_default_headers(), timeout=5, allow_redirects=False)
                response.raise_for_status()
                return response
            except requests.Timeout as error:
                if attempt == 4:
                    raise PWarning("Не удалось дождаться данных публикации TikTok. Попробуйте позже") from error
        raise PWarning(TikTok.UNAVAILABLE)

    @classmethod
    def _media_url(cls, url) -> str | None:
        if not isinstance(url, str):
            return None
        if url.startswith("//"):
            url = "https:" + url
        try:
            parts = urlsplit(url)
            if (
                parts.scheme == "https"
                and parts.hostname is not None
                and parts.hostname.endswith(cls.MEDIA_DOMAINS)
                and parts.username is None
                and parts.port in (None, 443)
            ):
                return url
        except ValueError:
            return None
        return None

    @classmethod
    def _video_url(cls, video) -> str | None:
        play = video.get("playAddr")
        for candidate in play if isinstance(play, list) else [play]:
            src = candidate.get("src") if isinstance(candidate, dict) else candidate
            if url := cls._media_url(src):
                return url
        for variant in video.get("bitrateInfo") or []:
            address = variant.get("PlayAddr") if isinstance(variant, dict) else None
            if not isinstance(address, dict):
                continue
            if "bytevc2" in str(address.get("UrlKey", "")).lower():
                continue
            for candidate in address.get("UrlList") or []:
                url = cls._media_url(candidate)
                if url and not urlsplit(url).path.endswith("/media-video-hvc1/"):
                    return url
        return None

    @classmethod
    def _parse(cls, item, status, cookies, post_id, kind) -> VideoData | TikTokPhotos:
        if status == 10231:
            raise PWarning("TikTok сообщает, что публикация недоступна в регионе сервера")
        if status in (10216, 10222):
            raise PWarning(cls.LOGIN)
        if status:
            code = str(status) if isinstance(status, int) and 0 < status <= 99999 else "unknown"
            raise InvalidMedia(f"tiktok_status_{code}", cls.UNAVAILABLE)
        if not isinstance(item, dict):
            raise InvalidMedia("missing_post", cls.UNAVAILABLE)
        if str(item.get("id")) != post_id:
            raise InvalidMedia("post_id_mismatch", cls.UNAVAILABLE)
        video = item.get("video") or {}
        if item.get("isContentClassified") and not video:
            raise PWarning(cls.LOGIN)
        if kind == "photo" or item.get("imagePost"):
            images = (item.get("imagePost") or {}).get("images")
            if not isinstance(images, list) or not images:
                raise InvalidMedia("missing_slides", cls.UNAVAILABLE)
            slides = []
            for image in images:
                urls = image["imageURL"]["urlList"]
                candidates = [url for u in urls if (url := cls._media_url(u))] if isinstance(urls, list) else []
                if not candidates:
                    raise InvalidMedia("missing_image_url", cls.UNAVAILABLE)
                slides.append(candidates)
            music = item.get("music")
            if not isinstance(music, dict):
                music = {}
            return TikTokPhotos(
                images=slides,
                audio_url=cls._media_url(music.get("playUrl")),
                title=music.get("title"),
                artist=music.get("authorName"),
            )

        video_url = cls._video_url(video)
        if not video_url:
            raise InvalidMedia("missing_video_url", cls.UNAVAILABLE)
        headers = {
            **get_default_headers(),
            "range": "bytes=0-",
            "accept-encoding": "identity;q=1, *;q=0",
            "referer": "https://www.tiktok.com/",
        }
        return VideoData(
            video_id=post_id,
            description=item.get("desc"),
            thumbnail_url=cls._media_url(video.get("originCover")),
            width=video.get("width"),
            height=video.get("height"),
            duration=video.get("duration"),
            video_download_url=video_url,
            extra_data={"cookies": cookies, "headers": headers},
        )
