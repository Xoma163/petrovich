import json
from unittest.mock import Mock, patch

import requests
from django.test import SimpleTestCase
from selenium.common import TimeoutException
from urllib3.exceptions import ReadTimeoutError

from apps.connectors.parsers.media_command.instagram import InstagramParser
from apps.shared.exceptions import PWarning


class InstagramParserTests(SimpleTestCase):
    def setUp(self):
        super().setUp()
        self.http = self.enterContext(patch("apps.connectors.parsers.media_command.instagram.requests.get"))
        self.http.return_value.status_code = 503

    @staticmethod
    def reels_feed_page(codes):
        feed = {
            "edges": [
                {
                    "node": {
                        "code": code,
                        "video_versions": [{"url": f"https://example.com/{code}.mp4"}],
                        "caption": {"text": "Reel caption"},
                    },
                }
                for code in codes
            ],
        }
        result = {"__bbox": {"result": {"data": {"xig_logged_out_reels_feed": feed}}}}
        cache = {"require": [["RelayPrefetchedStreamCache", "next", [], ["query", result]]]}
        payload = {"require": [["ScheduledServerJS", "handle", None, [{"__bbox": cache}]]]}
        return (
            '<script type="application/json" data-content-len="1000" data-processed="true">'
            + json.dumps(payload)
            + '</script>'
        )

    @patch.object(InstagramParser, "_get_instagram_request")
    def test_http_reel_skips_browser_and_drops_query(self, browser):
        page = self.reels_feed_page(["other", "wanted"]).replace(' data-processed="true"', "")
        self.http.return_value = Mock(status_code=200, content=page.encode())
        with self.assertLogs("bot", "INFO") as logs:
            data = InstagramParser().get_data("https://instagram.com/reels/wanted/?igsh=private")
        self.assertRegex(logs.output[0], r"route=http kind=reels reason=ok http_ms=\d+$")
        self.assertNotIn("private", str(logs.output))
        self.assertEqual(data.items[0].download_url, "https://example.com/wanted.mp4")
        self.assertEqual(data.caption, "")
        self.assertEqual(self.http.call_args.args, ("https://www.instagram.com/reel/wanted/",))
        self.assertFalse(self.http.call_args.kwargs["allow_redirects"])
        browser.assert_not_called()

    @staticmethod
    def post_page(**fields):
        media = {"code": "wanted", "caption": {"text": "Post caption"}, **fields}
        payload = {"xig_polaris_media": {"if_not_gated_logged_out": media}}
        return f'<script type="application/json">{json.dumps(payload)}</script>'.encode()

    @patch.object(InstagramParser, "_get_instagram_request")
    def test_http_posts_preserve_caption_and_order(self, browser):
        photo = {"image_versions2": {"candidates": [{"url": "https://example.com/photo.jpg"}]}}
        video = {"video_versions": [{"url": "https://example.com/video.mp4"}]}
        for path, fields, filenames in (
            ("p", photo, ["photo.jpg"]),
            ("p", video, ["video.mp4"]),
            ("tv", video, ["video.mp4"]),
            ("p", {"carousel_media": [video, photo], "carousel_media_count": 2}, ["video.mp4", "photo.jpg"]),
        ):
            with self.subTest(path=path, filenames=filenames):
                self.http.return_value = Mock(status_code=200, content=self.post_page(**fields))
                data = InstagramParser().get_data(f"https://instagram.com/{path}/wanted/?img_index=2")
                self.assertEqual(self.http.call_args.args, ("https://www.instagram.com/p/wanted/",))
                self.assertEqual(data.caption, "Post caption")
                self.assertEqual([x.download_url for x in data.items], [f"https://example.com/{f}" for f in filenames])
        browser.assert_not_called()

    @patch.object(InstagramParser, "_get_instagram_request")
    def test_http_invalid_posts_log_fallback_without_private_data(self, browser):
        browser.return_value = self.reels_feed_page(["wanted"])
        url = "https://instagram.com/p/wanted/?igsh=private"
        video = {"video_versions": [{"url": "https://example.com/video.mp4"}]}
        for fields, reason in (
            ({"carousel_media": [video, {}]}, "incomplete_media"),
            ({"carousel_media": [video], "carousel_media_count": 2}, "incomplete_media"),
            ({"code": "other", **video}, "shortcode_mismatch"),
            ({"video_versions": [{"url": "http://example.com/video.mp4"}]}, "invalid_url"),
        ):
            with self.subTest(reason=reason):
                browser.reset_mock()
                self.http.return_value = Mock(status_code=200, content=self.post_page(**fields))
                with self.assertLogs("bot", "INFO") as logs:
                    InstagramParser().get_data(url)
                browser.assert_called_once_with(url)
                self.assertIn(f"route=selenium_fallback kind=p reason={reason} http_ms=", logs.output[0])
                self.assertNotIn("private", str(logs.output))
                self.assertNotIn("wanted", str(logs.output))

    @patch.object(InstagramParser, "_get_instagram_request")
    def test_share_uses_browser_directly(self, browser):
        url = "https://instagram.com/share/private/"
        browser.return_value = self.post_page(video_versions=[{"url": "https://example.com/video.mp4"}]).decode().replace(
            '<script ', '<script data-content-len="1000" data-processed="true" '
        )
        with self.assertLogs("bot", "INFO") as logs:
            InstagramParser().get_data(url)
        self.http.assert_not_called()
        browser.assert_called_once_with(url)
        self.assertIn("route=selenium_direct", logs.output[0])
        self.assertNotIn("private", str(logs.output))

    @patch.object(InstagramParser, "_get_instagram_request")
    def test_http_misses_use_browser(self, browser):
        browser.return_value = self.reels_feed_page(["wanted"])
        url = "https://www.instagram.com/reel/wanted/"
        for result in (
            requests.Timeout(),
            Mock(status_code=302),
            Mock(status_code=200, content=self.reels_feed_page(["other"]).encode()),
            Mock(status_code=200, content=b'<script type="application/json">{"xig_polaris_media":</script>'),
        ):
            with self.subTest(result=result):
                self.http.side_effect = [result]
                browser.reset_mock()
                data = InstagramParser().get_data(url)
                self.assertEqual(data.items[0].download_url, "https://example.com/wanted.mp4")
                browser.assert_called_once_with(url)

    @patch.object(InstagramParser, "_get_instagram_request")
    def test_logged_out_feed_selects_requested_reel_not_recommendation(self, request):
        request.return_value = self.reels_feed_page(["recommended", "Dfe4_bAAFJN", "another"])

        for path in ("reel", "reels"):
            with self.subTest(path=path):
                data = InstagramParser().get_data(f"https://www.instagram.com/{path}/Dfe4_bAAFJN/")

                self.assertEqual(len(data.items), 1)
                self.assertEqual(data.items[0].download_url, "https://example.com/Dfe4_bAAFJN.mp4")
                self.assertEqual(data.caption, "")

    @patch.object(InstagramParser, "_get_instagram_request")
    def test_logged_out_feed_missing_requested_reel_does_not_return_recommendation(self, request):
        request.return_value = self.reels_feed_page(["recommended"])

        with self.assertRaises(PWarning):
            InstagramParser().get_data("https://www.instagram.com/reels/Dfe4_bAAFJN/")

    def test_logged_out_feed_json_fallback(self):
        page = self.reels_feed_page(["recommended", "Dfe4_bAAFJN"])

        media = InstagramParser().get_media_by_parse_json(page, shortcode="Dfe4_bAAFJN")

        self.assertEqual(media["code"], "Dfe4_bAAFJN")

    @patch("apps.connectors.parsers.media_command.instagram.WebDriverWait")
    @patch("apps.connectors.parsers.media_command.instagram.get_web_driver")
    def test_webdriver_wait_accepts_logged_out_reels_feed(self, get_web_driver, web_driver_wait):
        driver = Mock(page_source=self.reels_feed_page(["Dfe4_bAAFJN"]), current_url="https://www.instagram.com/reels/Dfe4_bAAFJN/")
        get_web_driver.return_value = driver
        web_driver_wait.return_value.until.side_effect = lambda predicate: self.assertTrue(predicate(driver))

        self.assertEqual(
            InstagramParser()._get_instagram_request("https://www.instagram.com/reels/Dfe4_bAAFJN/"),
            driver.page_source,
        )
        driver.quit.assert_called_once_with()

    @patch("apps.connectors.parsers.media_command.instagram.get_web_driver")
    def test_login_redirect_stops_wait_without_retry(self, get_driver):
        driver = get_driver.return_value
        driver.current_url = "https://www.instagram.com/accounts/login/?next=/reel/example/#private"

        with self.assertLogs("bot", "WARNING") as logs, self.assertRaisesMessage(PWarning, "Instagram требует входа"):
            InstagramParser().get_data("https://www.instagram.com/reel/example/")

        get_driver.assert_called_once_with()
        driver.quit.assert_called_once_with()
        self.assertEqual(logs.output, ["WARNING:bot:Instagram redirected to login"])

    @patch("apps.connectors.parsers.media_command.instagram.get_web_driver")
    def test_login_redirect_on_navigation_timeout(self, get_driver):
        driver = get_driver.return_value
        driver.get.side_effect = TimeoutException()
        driver.current_url = "https://www.instagram.com/accounts/login"
        driver.page_source = "<html></html>"

        with self.assertRaisesMessage(PWarning, "Instagram требует входа"):
            InstagramParser().get_data("https://www.instagram.com/reel/example/")

        get_driver.assert_called_once_with()
        driver.quit.assert_called_once_with()

    @patch("apps.shared.decorators.time.sleep")
    @patch("apps.connectors.parsers.media_command.instagram.WebDriverWait")
    @patch("apps.connectors.parsers.media_command.instagram.get_web_driver")
    def test_instagram_request_retries_webdriver_read_timeout(self, get_web_driver, web_driver_wait, sleep):
        timed_out_driver = Mock()
        timed_out_driver.get.side_effect = ReadTimeoutError(None, "/session", "timed out")
        successful_driver = Mock(page_source="instagram page")
        get_web_driver.side_effect = [timed_out_driver, successful_driver]

        result = InstagramParser()._get_instagram_request("https://www.instagram.com/reel/DdUMTjbNbzH/")

        self.assertEqual(result, "instagram page")
        self.assertEqual(get_web_driver.call_count, 2)
        timed_out_driver.quit.assert_called_once_with()
        successful_driver.quit.assert_called_once_with()
        web_driver_wait.assert_called_once_with(successful_driver, 5)
        sleep.assert_not_called()

    @patch("apps.connectors.parsers.media_command.instagram.WebDriverWait")
    @patch("apps.connectors.parsers.media_command.instagram.get_web_driver")
    def test_missing_data_retries_then_logs_only_page_context(self, get_driver, wait):
        driver = Mock(page_source='<html></html>', title='Instagram', current_url='https://instagram.com/login/?private#secret')
        get_driver.return_value = driver
        wait.return_value.until.side_effect = TimeoutException()
        with self.assertLogs('bot', 'WARNING') as logs, self.assertRaisesMessage(PWarning, 'Не удалось дождаться'):
            InstagramParser().get_data('https://instagram.com/reel/example/')
        self.assertEqual(driver.quit.call_count, 4)
        self.assertEqual(logs.output, ["WARNING:bot:Instagram page timed out: path='/login/' title='Instagram'"])

    @patch("apps.connectors.parsers.media_command.instagram.WebDriverWait")
    @patch("apps.connectors.parsers.media_command.instagram.get_web_driver")
    def test_known_age_gate_does_not_retry(self, get_driver, wait):
        get_driver.return_value.page_source = 'You must be 18 years old or over to view this post'
        wait.return_value.until.side_effect = TimeoutException()
        with self.assertRaisesMessage(PWarning, 'подтверждения возраста'):
            InstagramParser().get_data('https://instagram.com/reel/example/')
        get_driver.assert_called_once_with()

    @patch.object(
        InstagramParser,
        "_get_instagram_request",
        side_effect=ReadTimeoutError(None, "/session", "timed out"),
    )
    def test_get_data_converts_webdriver_read_timeout_to_warning(self, _get_instagram_request):
        with self.assertRaisesMessage(PWarning, "Не удалось дождаться данных Instagram"):
            InstagramParser().get_data("https://www.instagram.com/reel/DdUMTjbNbzH/")
