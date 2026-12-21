import json
import logging
import re
from time import monotonic
from urllib.parse import urlsplit

import requests
import yt_dlp
from bs4 import BeautifulSoup
from yt_dlp.extractor.instagram import InstagramIE, InstagramStoryIE

from apps.connectors.utils import get_default_headers
from apps.shared.exceptions import PWarning, PError
from apps.shared.utils.media_logging import log_media_fallback
from apps.shared.utils.video.yt_dlp_video_downloader import YtDlpVideoDownloader


class _InstagramPostIE(InstagramIE):
    def _extract_product(self, product_info, *args, **kwargs):
        # The normalized result loses Reel markers, carousel counts and the distinction
        # between a photo and the cover of a video with no usable formats.
        info = super()._extract_product(product_info, *args, **kwargs)
        info["instagram_media"] = product_info
        return info


class _InstagramHighlightsIE(InstagramStoryIE):
    highlight: dict | None = None

    def _download_json(self, url_or_request, video_id, *args, **kwargs):
        # InstagramStoryIE drops photos from its playlist. Keep the requested collection
        # before that filtering so the summary counts both photos and videos.
        result = super()._download_json(url_or_request, video_id, *args, **kwargs)
        if isinstance(result, dict) and isinstance(result.get("reels"), dict):
            self.highlight = result["reels"].get(f"highlight:{video_id}")
        return result


class InstagramParser:
    BASE_URL = "https://www.instagram.com"
    HIGHLIGHT_PATH = re.compile(r"/stories/highlights/([1-9][0-9]{0,19})/?")
    SHARE_PATH = re.compile(r"/share/(?:[A-Za-z0-9_-]+/)?[A-Za-z0-9_-]+/?")
    MEDIA_PATH = re.compile(
        r"/(?:(?!share/)[A-Za-z0-9_.]+/)?(reels?|p|tv)/([A-Za-z0-9_-]+)(?:/embed(?:/captioned)?)?/?"
    )
    UNAVAILABLE = "Не удалось получить данные Instagram. Проверьте, открывается ли публикация без входа в аккаунт"
    NO_MEDIA = "Не удалось получить медиа из Instagram. Возможно, этот тип публикации не поддерживается"
    RESTRICTIONS = {
        "login_required": "Instagram требует входа в аккаунт. Бот не может скачать публикацию. Попробуйте позже",
        "age_restricted": "Instagram требует подтверждения возраста. Бот не может скачать эту публикацию",
        "restricted": "Instagram ограничил просмотр этой публикации. Бот не может её скачать без входа",
    }
    AGE_RESTRICTION_RE = r"You must be (\d+) years old or over to"
    AGE_RESTRICTION_2_RE = r"Людям младше (\d+) лет этот контент недоступен"
    AGE_RESTRICTION_3_RE = r"People under (\d+) can['’]t see this content"
    INAPPROPRIATE_CONTENT = "This content may be inappropriate"
    API_DATA_KEYS = ("xdt_api__v1__", "xig_polaris_media", "xig_logged_out_reels_feed")

    def get_data(self, url: str) -> InstagramAPIData:
        path = urlsplit(url).path
        logger = logging.getLogger("bot")

        # A share token is not a shortcode. Resolve it without following arbitrary redirects.
        if self.SHARE_PATH.fullmatch(path):
            for _ in range(2):
                response = self._request_page(path)
                if response.status_code == 200:
                    logger.info("Instagram metadata route=requests kind=share reason=share_page")
                    kind = "reel" if path.startswith(("/share/reel/", "/share/reels/")) else "share"
                    return self._parse_page(response.content, None, kind)
                redirect = self._redirect_path(response)
                if redirect.rstrip("/") != path.rstrip("/"):
                    path = redirect
                    break
                path = redirect

        if match := self.HIGHLIGHT_PATH.fullmatch(path):
            kind, shortcode = "highlights", match[1]
            path = f"/stories/highlights/{shortcode}/"
        elif path.startswith("/stories/"):
            raise PWarning("Скачивание историй Instagram пока не поддерживается")
        elif match := self.MEDIA_PATH.fullmatch(path):
            kind, shortcode = match.groups()
            path = f"/{'reel' if kind in ('reel', 'reels') else 'p'}/{shortcode}/"
        else:
            raise PWarning("Пришлите ссылку на публикацию, Reels или «Актуальное» в Instagram")

        started = monotonic()
        data, reason, error = self._try_yt_dlp(self.BASE_URL + path, shortcode, kind)
        if data:
            logger.info(
                "Instagram metadata route=yt_dlp kind=%s reason=ok yt_dlp_ms=%d",
                kind,
                round((monotonic() - started) * 1000),
            )
            return data
        log_media_fallback("instagram", "yt_dlp", "requests", reason, kind=kind, error=error, started=started)
        try:
            return self._get_http_media(path, shortcode, kind)
        except PWarning as error:
            if reason in self.RESTRICTIONS and error.msg in (self.UNAVAILABLE, self.NO_MEDIA):
                raise PWarning(self.RESTRICTIONS[reason]) from error
            raise

    def _try_yt_dlp(self, url, shortcode, kind) -> tuple[InstagramAPIData | None, str, Exception | None]:
        params = YtDlpVideoDownloader._prepare_ydl_params(
            {
                "ignore_no_formats_error": True,  # Photo-only posts have no video formats.
                "socket_timeout": 7,
                "extractor_retries": 0,
                "cachedir": False,
            }
        )
        try:
            with yt_dlp.YoutubeDL(params) as ydl:
                if kind == "highlights":
                    extractor = _InstagramHighlightsIE(ydl)
                    extractor.extract(url)
                    return self._checked_highlight(extractor.highlight, shortcode)
                info = _InstagramPostIE(ydl).extract(url)
            media = info.get("instagram_media") if isinstance(info, dict) else None
        except yt_dlp.utils.YoutubeDLError as error:
            message = str(error)
            if self._has_age_restriction(message) or "age-restricted" in message.lower():
                return None, "age_restricted", error
            if (
                "redirected to the login page" in message
                or "only available for registered users" in message
                or "You need to log in to access this content" in message
            ):
                return None, "login_required", error
            if "Restricted Video" in message or self.INAPPROPRIATE_CONTENT in message:
                return None, "restricted", error
            return None, "extractor_error", error
        except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError) as error:
            return None, "extraction_failed", error
        return self._checked_media(media, shortcode, kind in ("reel", "reels"))

    def _get_http_media(self, path: str, shortcode: str, kind: str) -> InstagramAPIData:
        for _ in range(2):
            response = self._request_page(path)
            if response.status_code == 200:
                return self._parse_page(response.content, shortcode, kind)
            redirect = self._redirect_path(response)
            if redirect == path:
                break
            if kind == "highlights":
                if redirect.rstrip("/") != path.rstrip("/"):
                    break
            else:
                target = self.MEDIA_PATH.fullmatch(redirect)
                if not target or target[2] != shortcode:
                    break
                if target[1] in ("reel", "reels"):
                    kind = "reel"
            path = redirect
        raise PWarning(self.UNAVAILABLE)

    def _request_page(self, path: str) -> requests.Response:
        headers = {
            **get_default_headers(),
            "Accept-Language": "en-US,en;q=0.9",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "none",
        }
        for attempt in range(4):
            try:
                response = requests.get(self.BASE_URL + path, headers=headers, timeout=5, allow_redirects=False)
                break
            except requests.Timeout as error:
                if attempt == 3:
                    raise PWarning("Не удалось дождаться данных Instagram. Попробуйте позже") from error
            except requests.RequestException as error:
                raise PWarning(self.UNAVAILABLE) from error
        if response.status_code == 429:
            raise PWarning("Instagram ограничил число запросов. Попробуйте позже")
        if response.status_code not in (200, 301, 302, 303, 307, 308):
            raise PWarning(self.UNAVAILABLE)
        return response

    def _redirect_path(self, response: requests.Response) -> str:
        try:
            target = urlsplit(response.headers.get("Location", ""))
        except ValueError as error:
            raise PWarning(self.UNAVAILABLE) from error
        if target.scheme not in ("", "https") or target.netloc not in ("", "instagram.com", "www.instagram.com"):
            raise PWarning(self.UNAVAILABLE)
        if target.path.rstrip("/") == "/accounts/login":
            logging.getLogger("bot").warning("Instagram redirected to login")
            raise PWarning(self.RESTRICTIONS["login_required"])
        return target.path

    def _parse_page(self, content: bytes, shortcode: str | None, kind: str) -> InstagramAPIData:
        if not content:
            raise PWarning(self.UNAVAILABLE)
        try:
            page = content.decode("utf-8")
            soup = BeautifulSoup(page, "html.parser")
            visible_text = soup.get_text(" ", strip=True)
            if self._has_age_restriction(visible_text):
                raise PWarning(self.RESTRICTIONS["age_restricted"])
            if self.INAPPROPRIATE_CONTENT in visible_text:
                raise PWarning(self.RESTRICTIONS["restricted"])
            # Raw HTML has no browser-added data-processed marker.
            if kind == "highlights":
                if not shortcode:
                    raise PWarning(self.NO_MEDIA)
                return self._parse_highlight_page(soup, shortcode)
            is_reel = kind in ("reel", "reels")
            scripts = [
                script
                for script in soup.select('script[type="application/json"]')
                if any(key in script.text for key in self.API_DATA_KEYS)
            ]
            if not shortcode:
                canonical = soup.select_one('link[rel="canonical"][href]')
                if canonical and (match := self.MEDIA_PATH.fullmatch(urlsplit(str(canonical["href"])).path)):
                    shortcode = match[2]
                    is_reel = is_reel or match[1] in ("reel", "reels")
            for media in self._iter_media(scripts, shortcode):
                data, _, _ = self._checked_media(media, shortcode, is_reel)
                if data:
                    return data
            media = self.get_media_by_parse_json(page, shortcode=shortcode)
        except (ValueError, KeyError, TypeError, IndexError, AttributeError) as error:
            raise PWarning(self.UNAVAILABLE) from error

        data, _, _ = self._checked_media(media, shortcode, is_reel)
        if not data:
            raise PWarning(self.NO_MEDIA)
        return data

    def _parse_highlight_page(self, soup, highlight_id: str) -> InstagramAPIData:
        groups = []
        for script in soup.select('script[type="application/json"]'):
            if f"highlight:{highlight_id}" not in script.text:
                continue
            try:
                payload = json.loads(script.text)
            except json.JSONDecodeError:
                continue
            for row in self._iter_dicts(payload):
                feed = row.get("xdt_api__v1__feed__reels_media__connection")
                if not isinstance(feed, dict):
                    continue
                for edge in feed.get("edges") or []:
                    group = edge.get("node") if isinstance(edge, dict) else None
                    if isinstance(group, dict) and group.get("id") == f"highlight:{highlight_id}":
                        groups.append(group)

        # HTML often omits media_count. Ignore shorter previews, but never guess
        # between conflicting story orders or fall back to a partial collection.
        total = max((len(group["items"]) for group in groups if isinstance(group.get("items"), list)), default=0)
        matches = {}
        for group in groups:
            if group.get("media_count", total) != total:
                raise PWarning(self.NO_MEDIA)
            data, _, _ = self._checked_highlight(group, highlight_id)
            if data and len(data.items) == total:
                matches[tuple(str(item["pk"]) for item in group["items"])] = data
        if len(matches) != 1:
            raise PWarning(self.NO_MEDIA)
        return next(iter(matches.values()))

    def _checked_highlight(self, group, highlight_id: str) -> tuple[InstagramAPIData | None, str, Exception | None]:
        if not isinstance(group, dict):
            return None, "missing_highlight", None
        if group.get("id") != f"highlight:{highlight_id}":
            return None, "highlight_mismatch", None
        items = group.get("items")
        if not isinstance(items, list) or not items:
            return None, "missing_items", None
        if group.get("media_count", len(items)) != len(items):
            return None, "item_count_mismatch", None
        try:
            ids = [str(item.get("pk") or "") for item in items]
            if not all(ids) or len(set(ids)) != len(items):
                return None, "invalid_item_ids", None
            if "media_ids" in group and ids != [str(pk) for pk in group["media_ids"]]:
                return None, "item_order_mismatch", None
            data = self._parse_items(items)
        except ValueError as error:
            return None, "invalid_url", error
        except (KeyError, TypeError, AttributeError) as error:
            return None, "invalid_media_fields", error
        if len(data.items) != len(items):
            return None, "incomplete_media", None
        data.is_highlight = True
        return data, "ok", None

    def _checked_media(self, media, shortcode, is_reel) -> tuple[InstagramAPIData | None, str, Exception | None]:
        if not isinstance(media, dict):
            return None, "missing_media", None
        try:
            if not media.get("code") or (shortcode and media["code"] != shortcode):
                return None, "shortcode_mismatch", None
            carousel = media.get("carousel_media")
            if (is_reel or self._is_reels_media(media)) and (not media.get("video_versions") or carousel):
                return None, "unexpected_reel", None
            if (media.get("media_type") == 8 or media.get("product_type") == "carousel_container") and not carousel:
                return None, "missing_carousel", None
            data = self._parse_media(media, skip_caption=is_reel)
            expected = len(carousel) if carousel else 1
            declared = media.get("carousel_media_count")
            if declared and declared != expected:
                return None, "item_count_mismatch", None
            if not data.items or len(data.items) != expected:
                return None, "incomplete_media", None
            return data, "ok", None
        except ValueError as error:
            return None, "invalid_url", error
        except (KeyError, TypeError, IndexError, AttributeError) as error:
            return None, "invalid_media_fields", error

    def _has_age_restriction(self, page_source):
        return any(
            re.search(pattern, page_source)
            for pattern in (
                self.AGE_RESTRICTION_RE,
                self.AGE_RESTRICTION_2_RE,
                self.AGE_RESTRICTION_3_RE,
            )
        )

    @classmethod
    def _iter_media(cls, api_scripts, shortcode=None):
        has_api_error = False
        for script in api_scripts:
            try:
                json_data = json.loads(script.text)
            except json.JSONDecodeError:
                continue
            for data in cls._iter_dicts(json_data):
                if data.get("errors") and not data.get("data"):
                    has_api_error = True
                try:
                    if shortcode_web_info := data.get("xdt_api__v1__media__shortcode__web_info"):
                        yield from shortcode_web_info["items"]
                    if polaris_media := data.get("xig_polaris_media"):
                        yield cls._get_polaris_media(polaris_media)
                    feed = data.get("xig_logged_out_reels_feed") or data.get(
                        "xdt_api__v1__clips__clips_on_logged_out_connection_v2"
                    )
                    if feed and (media := cls._get_reels_feed_media(feed, shortcode)):
                        yield media
                except KeyError, TypeError, AttributeError:
                    continue

        if has_api_error:
            raise PError("Instagram вернул ошибку при получении публикации. Попробуйте позже")

    @classmethod
    def _iter_dicts(cls, value):
        if isinstance(value, dict):
            yield value
            for child in value.values():
                yield from cls._iter_dicts(child)
        elif isinstance(value, list):
            for child in value:
                yield from cls._iter_dicts(child)

    def get_media_by_parse_json(self, page_source, shortcode=None):
        try:
            json_data = self.extract_json(page_source, "xdt_api__v1__media__shortcode__web_info")
            return json_data["items"][0]
        except Exception:
            pass

        try:
            json_data = self.extract_json(page_source, "xig_polaris_media")
            return self._get_polaris_media(json_data)
        except PWarning:
            raise
        except Exception:
            pass

        for key in ("xdt_api__v1__clips__clips_on_logged_out_connection_v2", "xig_logged_out_reels_feed"):
            try:
                json_data = self.extract_json(page_source, key)
                if media := self._get_reels_feed_media(json_data, shortcode):
                    return media
            except ValueError, KeyError, TypeError, AttributeError:
                continue

        raise PWarning(self.NO_MEDIA)

    @staticmethod
    def _get_reels_feed_media(feed, shortcode):
        for edge in feed.get("edges", []):
            node = edge.get("node") or {}
            media = node.get("media_command") or node.get("media") or node
            if isinstance(media, dict) and shortcode and media.get("code") == shortcode:
                return {**media, "product_type": "clips"}
        return None

    @classmethod
    def _get_polaris_media(cls, polaris_media):
        if media := polaris_media.get("if_not_gated_logged_out"):
            return media
        if polaris_media.get("gating_ruling"):
            raise PWarning(cls.RESTRICTIONS["restricted"])
        return polaris_media

    @classmethod
    def _parse_media(cls, media, skip_caption=False):
        data = cls._parse_items(media.get("carousel_media") or [media])
        caption = media.get("caption")
        if caption and not skip_caption and not cls._is_reels_media(media):
            data.caption = caption.get("text", None)
        return data

    @classmethod
    def _parse_items(cls, items):
        data = InstagramAPIData()
        for item in items:
            if video := item.get("video_versions"):
                thumbnail = item.get("display_uri")
                data.add_video(cls._first_url(video), thumbnail if cls._is_https(thumbnail) else None)
            elif (
                item.get("media_type") == 2 or item.get("video_duration") is not None or item.get("video_dash_manifest")
            ):
                # This is a video cover, not a standalone photo. Reject the incomplete post.
                continue
            elif image := item.get("image_versions2"):
                data.add_image(cls._first_url(image["candidates"]))
        return data

    @classmethod
    def _first_url(cls, candidates):
        for candidate in candidates:
            if isinstance(candidate, dict) and cls._is_https(candidate.get("url")):
                return candidate["url"]
        raise ValueError("No HTTPS Instagram media URL")

    @staticmethod
    def _is_https(url):
        try:
            return isinstance(url, str) and url.startswith("https://") and bool(urlsplit(url).hostname)
        except ValueError:
            return False

    @staticmethod
    def _is_reels_media(media):
        return (
            media.get("product_type") == "clips"
            or media.get("media_product_type") == "REELS"
            or bool(media.get("clips_metadata"))
        )

    @staticmethod
    def extract_json(text, key):
        start_idx = text.find(key)
        if start_idx == -1:
            raise ValueError("Ключ не найден")
        brace_start = text.find("{", start_idx)
        if brace_start == -1:
            raise ValueError("Не найдена открывающая скобка после фразы")

        # Captions may contain unmatched braces. Decode only the embedded JSON object.
        return json.JSONDecoder().raw_decode(text, brace_start)[0]


class InstagramAPIDataItem:
    CONTENT_TYPE_IMAGE = "image"
    CONTENT_TYPE_VIDEO = "video"

    def __init__(self, content_type: str, download_url: str, thumbnail_url: str | None = None):
        if content_type not in (self.CONTENT_TYPE_IMAGE, self.CONTENT_TYPE_VIDEO):
            raise RuntimeError(f"content_type must be {self.CONTENT_TYPE_IMAGE} or {self.CONTENT_TYPE_VIDEO}")

        self.content_type = content_type
        self.download_url = download_url
        self.thumbnail_url = thumbnail_url


class InstagramAPIData:
    def __init__(self):
        self.items: list[InstagramAPIDataItem] = []
        self.caption: str = ""
        self.is_highlight = False

    def add_item(self, item: InstagramAPIDataItem):
        self.items.append(item)

    def add_video(self, download_url: str, thumbnail_url: str | None):
        item = InstagramAPIDataItem(
            content_type=InstagramAPIDataItem.CONTENT_TYPE_VIDEO, download_url=download_url, thumbnail_url=thumbnail_url
        )
        self.add_item(item)

    def add_image(self, download_url: str):
        item = InstagramAPIDataItem(content_type=InstagramAPIDataItem.CONTENT_TYPE_IMAGE, download_url=download_url)
        self.add_item(item)
