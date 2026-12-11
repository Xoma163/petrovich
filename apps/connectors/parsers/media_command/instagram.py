import json
import logging
import re
from time import monotonic
from urllib.parse import urlsplit

import requests
from bs4 import BeautifulSoup
from selenium.common import TimeoutException, WebDriverException
from selenium.webdriver.support.ui import WebDriverWait
from urllib3.exceptions import ReadTimeoutError

from apps.connectors.parsers.web_driver import get_web_driver
from apps.connectors.utils import get_default_headers
from apps.shared.exceptions import PWarning, PError


class InstagramParser:
    AGE_RESTRICTION_RE = r"You must be (\d+) years old or over to"
    AGE_RESTRICTION_2_RE = r"Людям младше (\d+) лет этот контент недоступен"
    AGE_RESTRICTION_3_RE = r"People under (\d+) can['’]t see this content"
    INAPPROPRIATE_CONTENT = "This content may be inappropriate"
    API_DATA_KEYS = ("xdt_api__v1__", "xig_polaris_media", "xig_logged_out_reels_feed")

    def get_data(self, url):
        # is_post = bool(re.search(r"p/([A-Za-z0-9_-]+)", url))
        is_story = bool(re.search(r"stories/.*/(\d+)", url))
        is_reel = bool(re.search(r"reels?/([A-Za-z0-9_-]+)/?", url))
        shortcode_match = re.search(r"/(?:p|reels?)/([A-Za-z0-9_-]+)", url)
        shortcode = shortcode_match.group(1) if shortcode_match else None

        if is_story:
            raise PWarning("Скачивание историй Instagram пока не поддерживается")

        logger = logging.getLogger("bot")
        if match := re.fullmatch(r"/(reels?|p|tv)/([A-Za-z0-9_-]+)/?", urlsplit(url).path):
            kind, code = match.groups()
            started = monotonic()
            data, reason = self._try_http_media(code, is_reel=kind in ("reel", "reels"))
            logger.info(
                "Instagram metadata route=%s kind=%s reason=%s http_ms=%d",
                "http" if data else "selenium_fallback",
                kind,
                reason,
                round((monotonic() - started) * 1000),
            )
            if data:
                return data
        else:
            logger.info("Instagram metadata route=selenium_direct reason=unsupported_path")

        try:
            page_source = self._get_instagram_request(url)
            if not page_source:
                raise RuntimeError
        except (TimeoutException, ReadTimeoutError) as error:
            raise PWarning("Не удалось дождаться данных Instagram. Попробуйте позже") from error
        except RuntimeError as error:
            raise PWarning(
                "Не удалось получить данные Instagram. Проверьте, открывается ли публикация без входа в аккаунт"
            ) from error
        bs4 = BeautifulSoup(page_source, "html.parser")
        spans = bs4.find_all("span")
        if self._has_age_restriction(page_source):
            raise PWarning("Instagram требует подтверждения возраста. Бот не может скачать эту публикацию")
        elif any(self.INAPPROPRIATE_CONTENT in x.text for x in spans):
            raise PWarning("Instagram ограничил просмотр этой публикации. Бот не может её скачать без входа")

        try:
            media = self._media_from_scripts(bs4, shortcode, processed=True)
        except (PError, PWarning):
            raise
        except Exception:
            media = self.get_media_by_parse_json(page_source, shortcode=shortcode)

        data = self._parse_media(media, skip_caption=is_reel)
        if not data.items:
            raise PWarning("Не удалось получить медиа из Instagram. Возможно, этот тип публикации не поддерживается")
        return data

    def _media_from_scripts(self, soup, shortcode, processed=False):
        # Raw HTML has no browser-added data-processed marker.
        selector = 'script[type="application/json"]'
        if processed:
            selector += '[data-content-len][data-processed]'
        scripts = soup.select(selector)
        api_scripts = (script for script in scripts if any(key in script.text for key in self.API_DATA_KEYS))
        return self._get_media(api_scripts, shortcode=shortcode)

    def _try_http_media(self, shortcode, is_reel):
        path = "reel" if is_reel else "p"
        headers = {
            **get_default_headers(),
            "Accept-Language": "en-US,en;q=0.9",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "none",
        }
        try:
            response = requests.get(
                f"https://www.instagram.com/{path}/{shortcode}/", headers=headers, timeout=2, allow_redirects=False
            )
            if response.status_code != 200:
                return None, f"http_{response.status_code}"
            page = response.content.decode("utf-8")
            if self._has_age_restriction(page) or self.INAPPROPRIATE_CONTENT in page:
                return None, "restricted"
            media = self._media_from_scripts(BeautifulSoup(page, "html.parser"), shortcode)
            if media.get("code") != shortcode:
                return None, "shortcode_mismatch"
            carousel = media.get("carousel_media")
            if is_reel and (not media.get("video_versions") or carousel):
                return None, "unexpected_reel"
            data = self._parse_media(media, skip_caption=is_reel)
            expected = len(carousel) if carousel is not None else 1
            declared = media.get("carousel_media_count")
            if not data.items or len(data.items) != expected or (declared and declared != expected):
                return None, "incomplete_media"
            if not all(item.download_url.startswith("https://") for item in data.items):
                return None, "invalid_url"
            return data, "ok"
        except requests.Timeout:
            return None, "timeout"
        except requests.RequestException:
            return None, "request_error"
        except (PWarning, PError, ValueError, KeyError, TypeError, IndexError, AttributeError):
            return None, "unusable_payload"

    def _get_instagram_request(self, url):
        for _ in range(3):
            try:
                return self._load_page(url)
            except (TimeoutException, ReadTimeoutError):
                continue
        return self._load_page(url, log_timeout=True)

    def _load_page(self, url, log_timeout=False):
        web_driver = get_web_driver()
        try:
            web_driver.get(url)

            # wait = WebDriverWait(web_driver, 2)
            # decline_btn = wait.until(
            #     EC.element_to_be_clickable(
            #         (By.XPATH, "//button[contains(text(), 'Decline optional cookies')]")
            #     )
            # )
            # decline_btn.click()

            wait = WebDriverWait(web_driver, 5)
            wait.until(self._has_media_data)
            return web_driver.page_source
        except TimeoutException:
            self.check_request_errors(web_driver.page_source)
            self._check_login_redirect(web_driver)
            if log_timeout:
                try:
                    path = urlsplit(web_driver.current_url).path
                    title = web_driver.title
                except (WebDriverException, ReadTimeoutError, ValueError):
                    path = title = '<unavailable>'
                logging.getLogger('bot').warning('Instagram page timed out: path=%r title=%r', path[:256], title[:160])
            raise
        finally:
            web_driver.quit()

    def _has_media_data(self, web_driver):
        self._check_login_redirect(web_driver)
        page_source = web_driver.page_source
        return any(key in page_source for key in self.API_DATA_KEYS)

    @staticmethod
    def _check_login_redirect(web_driver):
        try:
            path = urlsplit(web_driver.current_url).path
        except (WebDriverException, ReadTimeoutError, ValueError):
            return
        if path.rstrip("/") == "/accounts/login":
            logging.getLogger('bot').warning('Instagram redirected to login')
            raise PWarning("Instagram требует входа в аккаунт. Бот не может скачать публикацию. Попробуйте позже")

    def check_request_errors(self, page_source):
        if self.INAPPROPRIATE_CONTENT in BeautifulSoup(page_source, 'html.parser').get_text():
            raise PWarning("Instagram ограничил просмотр этой публикации. Бот не может её скачать без входа")
        if self._has_age_restriction(page_source):
            raise PWarning("Instagram требует подтверждения возраста. Бот не может скачать эту публикацию")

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
    def _get_media(cls, api_scripts, shortcode=None):
        has_api_error = False
        for script in api_scripts:
            json_data = json.loads(script.text)
            for data in cls._iter_dicts(json_data):
                if data.get("errors") and not data.get("data"):
                    has_api_error = True
                try:
                    if shortcode_web_info := data.get("xdt_api__v1__media__shortcode__web_info"):
                        return shortcode_web_info["items"][0]
                    if polaris_media := data.get("xig_polaris_media"):
                        return cls._get_polaris_media(polaris_media)
                    if reels_feed := data.get("xig_logged_out_reels_feed"):
                        if media := cls._get_reels_feed_media(reels_feed, shortcode):
                            return media
                    if clips_on_logged_out := data.get("xdt_api__v1__clips__clips_on_logged_out_connection_v2"):
                        node = clips_on_logged_out["edges"][0]["node"]
                        if "media_command" in node:
                            return node["media_command"]
                        if "media" in node:
                            return node["media"]
                except (KeyError, IndexError, AttributeError):
                    continue

        if has_api_error:
            raise PError("Instagram вернул ошибку при получении публикации. Попробуйте позже")

        raise PWarning("Не удалось получить медиа из Instagram. Возможно, этот тип публикации не поддерживается")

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

        try:
            json_data = self.extract_json(page_source, "xdt_api__v1__clips__clips_on_logged_out_connection_v2")
            return json_data["edges"][0]["node"]["media_command"]
        except Exception:
            pass

        try:
            json_data = self.extract_json(page_source, "xig_logged_out_reels_feed")
            if media := self._get_reels_feed_media(json_data, shortcode):
                return media
        except (ValueError, KeyError, TypeError, AttributeError):
            pass

        raise PWarning("Не удалось получить медиа из Instagram. Возможно, этот тип публикации не поддерживается")

    @staticmethod
    def _get_reels_feed_media(feed, shortcode):
        for edge in feed.get("edges", []):
            media = edge.get("node")
            if isinstance(media, dict) and shortcode and media.get("code") == shortcode:
                return media
        return None

    @staticmethod
    def _get_polaris_media(polaris_media):
        if media := polaris_media.get("if_not_gated_logged_out"):
            return media
        if polaris_media.get("gating_ruling"):
            raise PWarning("Instagram ограничил просмотр этой публикации. Бот не может её скачать без входа")
        return polaris_media

    @classmethod
    def _parse_media(cls, media, skip_caption=False):
        data = InstagramAPIData()
        caption = media.get("caption")
        if caption and not skip_caption and not cls._is_reels_media(media):
            data.caption = caption.get("text", None)

        if carousel_items := media.get("carousel_media"):
            for carousel_item in carousel_items:
                if video := carousel_item.get("video_versions"):
                    data.add_video(download_url=video[0]["url"], thumbnail_url=carousel_item.get("display_uri"))
                elif image := carousel_item.get("image_versions2"):
                    data.add_image(download_url=image["candidates"][0]["url"])
        elif video := media.get("video_versions"):
            data.add_video(download_url=video[0]["url"], thumbnail_url=media.get("display_uri"))
        elif image := media.get("image_versions2"):
            data.add_image(download_url=image["candidates"][0]["url"])
        return data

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

        stack = 0
        for i in range(brace_start, len(text)):
            if text[i] == "{":
                stack += 1
            elif text[i] == "}":
                stack -= 1
                if stack == 0:
                    end_idx = i + 1
                    break
        else:
            raise ValueError("Баланс скобок не найден")

        json_str = text[brace_start:end_idx]
        return json.loads(json_str)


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
