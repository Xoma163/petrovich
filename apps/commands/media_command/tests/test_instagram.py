import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests
import yt_dlp
from django.test import SimpleTestCase

from apps.commands.media_command.service import MediaKeys
from apps.commands.media_command.services.instagram import InstagramService
from apps.connectors.parsers.media_command.instagram import InstagramParser, _InstagramPostIE
from apps.shared.exceptions import PWarning


class InstagramExtractorTests(SimpleTestCase):
    def test_real_extractor_keeps_photo_metadata_without_video_formats(self):
        caption = "Первая строка\nВторая строка"
        media = {
            "code": "wanted",
            "pk": "987654321",
            "caption": {"text": caption},
            "image_versions2": {"candidates": [{"url": "https://example.com/image.jpg"}]},
        }
        response = {"data": {"xig_polaris_media": {"if_not_gated_logged_out": media}}}
        with (
            patch.object(_InstagramPostIE, "_real_initialize"),
            patch.object(_InstagramPostIE, "_can_impersonate", True),
            patch.object(_InstagramPostIE, "_download_json", side_effect=[{}, response]),
            patch.object(yt_dlp.YoutubeDL, "urlopen", side_effect=AssertionError("Unexpected network request")),
            patch("apps.connectors.parsers.media_command.instagram.requests.get") as http,
        ):
            data = InstagramParser().get_data("https://instagram.com/p/wanted/")

        http.assert_not_called()
        self.assertEqual(data.caption, caption)
        self.assertEqual([item.download_url for item in data.items], ["https://example.com/image.jpg"])


class InstagramParserTests(SimpleTestCase):
    video = {
        "video_versions": [{"url": "https://example.com/video.mp4"}],
        "display_uri": "https://example.com/cover.jpg",
    }
    photo = {"image_versions2": {"candidates": [{"url": "https://example.com/photo.jpg"}]}}

    def setUp(self):
        super().setUp()
        self.extract = self.enterContext(patch.object(_InstagramPostIE, "extract", return_value=None))
        self.http = self.enterContext(patch("apps.connectors.parsers.media_command.instagram.requests.get"))
        self.http.return_value.status_code = 503

    @staticmethod
    def post(**fields):
        return {"code": "wanted", "caption": {"text": "Post caption"}, **fields}

    @classmethod
    def post_page(cls, **fields):
        payload = {"xig_polaris_media": {"if_not_gated_logged_out": cls.post(**fields)}}
        return f'<script type="application/json">{json.dumps(payload)}</script>'.encode()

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
            + "</script>"
        )

    def test_yt_dlp_runs_first_with_canonical_url_and_no_tracking_parameters(self):
        self.extract.return_value = {"instagram_media": self.post(**self.video)}
        for path, target, caption in (
            ("reel", "reel", ""),
            ("reels", "reel", ""),
            ("some.user/reel", "reel", ""),
            ("p", "p", "Post caption"),
            ("tv", "p", "Post caption"),
        ):
            with self.subTest(path=path), self.assertLogs("bot", "INFO") as logs:
                self.extract.reset_mock()
                data = InstagramParser().get_data(f"https://instagram.com/{path}/wanted/?igsh=private#fragment")
                self.extract.assert_called_once_with(f"https://www.instagram.com/{target}/wanted/")
                self.assertEqual(data.caption, caption)
                self.assertEqual(data.items[0].thumbnail_url, "https://example.com/cover.jpg")
                self.assertEqual(len(logs.records), 1)
                self.assertIn("route=yt_dlp ", logs.output[0])
                self.assertNotIn("private", logs.output[0])
        self.http.assert_not_called()

    def test_reel_sent_as_post_still_has_no_caption(self):
        for marker in ({"product_type": "clips"}, {"media_product_type": "REELS"}, {"clips_metadata": {"id": 1}}):
            with self.subTest(marker=marker):
                self.extract.return_value = {"instagram_media": self.post(**self.video, **marker)}
                data = InstagramParser().get_data("https://instagram.com/p/wanted/")
                self.assertEqual(data.caption, "")
        self.http.assert_not_called()

    def test_single_photo_with_empty_carousel_uses_first_valid_candidate(self):
        image = {"candidates": [{}, {"url": "http://example.com/unsafe"}, {"url": "https://example.com/photo.jpg"}]}
        self.extract.return_value = {"instagram_media": self.post(carousel_media=[], image_versions2=image)}
        data = InstagramParser().get_data("https://instagram.com/p/wanted/")
        self.assertEqual([item.download_url for item in data.items], ["https://example.com/photo.jpg"])
        self.http.assert_not_called()

    def test_invalid_video_candidates_and_thumbnail_are_skipped(self):
        versions = [None, {"url": "https://"}, {"url": "https://example.com/video.mp4"}]
        self.http.return_value = Mock(
            status_code=200, content=self.post_page(video_versions=versions, display_uri="http://example.com/thumb")
        )
        data = InstagramParser().get_data("https://instagram.com/reel/wanted/")
        self.assertEqual(data.items[0].download_url, "https://example.com/video.mp4")
        self.assertIsNone(data.items[0].thumbnail_url)

    def test_service_preserves_mixed_carousel_order_and_video_thumbnail(self):
        self.enterContext(
            patch.object(InstagramService, "_get_cached_video", side_effect=lambda key, download: download())
        )
        media = self.post(carousel_media=[self.photo, self.video], carousel_media_count=2)
        self.extract.return_value = {"instagram_media": media}
        event = SimpleNamespace(peer_id=1, message_thread_id=2)
        bot = Mock()
        service = InstagramService(bot, event, media_keys=MediaKeys([], []), has_command_name=True)

        response = service.get_content_by_url("https://instagram.com/p/wanted/?img_index=2")

        self.http.assert_not_called()
        self.assertEqual(response.text, "Post caption")
        bot.get_photo_attachment.assert_called_once_with(url="https://example.com/photo.jpg", send_chat_action=False)
        bot.get_video_attachment.assert_called_once_with(
            url="https://example.com/video.mp4",
            peer_id=1,
            message_thread_id=2,
            thumbnail_url="https://example.com/cover.jpg",
        )
        video = bot.get_video_attachment.return_value
        video.download_content.assert_called_once_with()
        self.assertEqual(response.attachments, [bot.get_photo_attachment.return_value, video])

    def test_extractor_failure_logs_once_and_requests_only_the_requested_reel(self):
        self.extract.side_effect = yt_dlp.utils.ExtractorError("failed at /wanted/?igsh=private", expected=True)
        page = self.reels_feed_page(["other", "wanted"]).replace(' data-processed="true"', "")
        self.http.return_value = Mock(status_code=200, content=page.encode())
        with self.assertLogs("bot", "INFO") as logs:
            data = InstagramParser().get_data("https://instagram.com/reels/wanted/?igsh=private")
        self.assertEqual(len(logs.records), 1)
        self.assertIn("ERROR:bot:media_fallback service=instagram stage=metadata source=yt_dlp", logs.output[0])
        self.assertIn("target=requests kind=reels reason=extractor_error error=ExtractorError", logs.output[0])
        self.assertRegex(logs.output[0], r"elapsed_ms=\d+$")
        self.assertNotIn("private", str(logs.output))
        self.assertNotIn("wanted", str(logs.output))
        self.assertEqual(data.items[0].download_url, "https://example.com/wanted.mp4")
        self.assertEqual(data.caption, "")
        self.extract.assert_called_once_with("https://www.instagram.com/reel/wanted/")
        self.http.assert_called_once()
        self.assertEqual(self.http.call_args.args, ("https://www.instagram.com/reel/wanted/",))
        self.assertFalse(self.http.call_args.kwargs["allow_redirects"])

    def test_http_posts_preserve_caption_and_order(self):
        for path, fields, filenames in (
            ("p", self.photo, ["photo.jpg"]),
            ("p", self.video, ["video.mp4"]),
            ("tv", self.video, ["video.mp4"]),
            ("p", {"carousel_media": [self.video, self.photo], "carousel_media_count": 2}, ["video.mp4", "photo.jpg"]),
        ):
            with self.subTest(path=path, filenames=filenames):
                self.http.return_value = Mock(status_code=200, content=self.post_page(**fields))
                data = InstagramParser().get_data(f"https://instagram.com/{path}/wanted/?img_index=2")
                self.assertEqual(self.http.call_args.args, ("https://www.instagram.com/p/wanted/",))
                self.assertEqual(data.caption, "Post caption")
                self.assertEqual([x.download_url for x in data.items], [f"https://example.com/{f}" for f in filenames])

    def test_invalid_yt_dlp_data_falls_back_without_accepting_partial_media(self):
        url = "https://instagram.com/p/wanted/?igsh=private"
        self.http.return_value = Mock(status_code=200, content=self.post_page(**self.photo))
        for fields, reason in (
            ({"carousel_media": [self.video, {}]}, "incomplete_media"),
            ({"carousel_media": [self.video], "carousel_media_count": 2}, "item_count_mismatch"),
            ({"carousel_media": [self.video, {"video_duration": 3, **self.photo}]}, "incomplete_media"),
            ({"media_type": 2, **self.photo}, "incomplete_media"),
            ({"media_type": 8, **self.photo}, "missing_carousel"),
            ({"code": "other", **self.video}, "shortcode_mismatch"),
            ({"video_versions": [{"url": "http://example.com/video.mp4"}]}, "invalid_url"),
            ({"video_versions": [{}]}, "invalid_url"),
            ({"video_versions": 1}, "invalid_media_fields"),
        ):
            with self.subTest(reason=reason):
                self.http.reset_mock()
                self.extract.return_value = {"instagram_media": self.post(**fields)}
                with self.assertLogs("bot", "INFO") as logs:
                    result = InstagramParser().get_data(url)
                self.http.assert_called_once()
                self.assertEqual([item.content_type for item in result.items], ["image"])
                self.assertIn(f"target=requests kind=p reason={reason} ", logs.output[0])
                self.assertNotIn("private", str(logs.output))
                self.assertNotIn("wanted", str(logs.output))

    def test_share_redirect_resolves_shortcode_before_extraction(self):
        self.http.return_value = Mock(
            status_code=302, headers={"Location": "https://www.instagram.com/some.user/reel/wanted/?igsh=secret"}
        )
        self.extract.return_value = {"instagram_media": self.post(**self.video)}
        data = InstagramParser().get_data("https://instagram.com/share/reel/token/?igsh=private")
        self.http.assert_called_once()
        self.assertEqual(self.http.call_args.args, ("https://www.instagram.com/share/reel/token/",))
        self.extract.assert_called_once_with("https://www.instagram.com/reel/wanted/")
        self.assertEqual(data.caption, "")

    def test_share_redirect_can_add_trailing_slash(self):
        self.http.side_effect = [
            Mock(status_code=301, headers={"Location": "/share/token/"}),
            Mock(status_code=302, headers={"Location": "/p/wanted/"}),
        ]
        self.extract.return_value = {"instagram_media": self.post(**self.photo)}
        data = InstagramParser().get_data("https://instagram.com/share/token")
        self.assertEqual(self.http.call_count, 2)
        self.extract.assert_called_once_with("https://www.instagram.com/p/wanted/")
        self.assertEqual(data.items[0].content_type, "image")

    def test_share_direct_page_logs_requests_without_token(self):
        self.http.return_value = Mock(status_code=200, content=self.post_page(**self.photo))
        with self.assertLogs("bot", "INFO") as logs:
            data = InstagramParser().get_data("https://instagram.com/share/private/")
        self.extract.assert_not_called()
        self.http.assert_called_once()
        self.assertEqual(data.items[0].download_url, "https://example.com/photo.jpg")
        self.assertIn("INFO:bot:Instagram metadata route=requests kind=share", logs.output[0])
        self.assertNotIn("private", str(logs.output))

    def test_share_page_uses_canonical_code_to_select_reel(self):
        canonical = '<link rel="canonical" href="https://www.instagram.com/reel/wanted/">'
        page = canonical + self.reels_feed_page(["other", "wanted"])
        self.http.return_value = Mock(status_code=200, content=page.encode())
        data = InstagramParser().get_data("https://instagram.com/share/token/")
        self.assertEqual(data.items[0].download_url, "https://example.com/wanted.mp4")
        self.assertEqual(data.caption, "")

    def test_http_follows_only_same_shortcode_and_drops_query(self):
        self.http.side_effect = [
            Mock(status_code=302, headers={"Location": "/reel/wanted/?igsh=private"}),
            Mock(status_code=200, content=self.post_page(**self.video)),
        ]
        data = InstagramParser().get_data("https://instagram.com/p/wanted/")
        self.extract.assert_called_once()
        self.assertEqual(self.http.call_count, 2)
        self.assertEqual(self.http.call_args.args, ("https://www.instagram.com/reel/wanted/",))
        self.assertEqual(data.caption, "")

    def test_redirect_to_another_site_or_post_is_not_followed(self):
        for path, location in (
            ("share/token", "https://other.example/reel/wanted/"),
            ("share/token", "//instagram.com.example/p/wanted/"),
            ("p/wanted", "/reel/other/"),
        ):
            with self.subTest(location=location):
                self.http.reset_mock()
                self.http.return_value = Mock(status_code=302, headers={"Location": location})
                with self.assertRaises(PWarning):
                    InstagramParser().get_data(f"https://instagram.com/{path}/")
                self.http.assert_called_once()
                self.assertFalse(self.http.call_args.kwargs["allow_redirects"])

    def test_http_fallback_rejects_bad_payloads_and_logs_even_on_failure(self):
        for page in (
            self.reels_feed_page(["recommended"]).encode(),
            self.post_page(code="other", **self.video),
            self.post_page(carousel_media=[self.video, {}]),
            self.post_page(carousel_media=[self.video], carousel_media_count=2),
            self.post_page(video_versions=[{"url": "http://example.com/video.mp4"}]),
            b'<script type="application/json">{"xig_polaris_media":</script>',
        ):
            with self.subTest(page=page):
                self.http.return_value = Mock(status_code=200, content=page)
                with self.assertLogs("bot", "INFO") as logs, self.assertRaises(PWarning):
                    InstagramParser().get_data("https://instagram.com/p/wanted/")
                self.assertIn("target=requests", logs.output[0])

    def test_logged_out_feed_selects_requested_reel_not_recommendation(self):
        page = self.reels_feed_page(["recommended", "Dfe4_bAAFJN", "another"])
        self.http.return_value = Mock(status_code=200, content=page.encode())

        for path in ("reel", "reels", "p"):
            with self.subTest(path=path):
                data = InstagramParser().get_data(f"https://www.instagram.com/{path}/Dfe4_bAAFJN/")

                self.assertEqual(len(data.items), 1)
                self.assertEqual(data.items[0].download_url, "https://example.com/Dfe4_bAAFJN.mp4")
                self.assertEqual(data.caption, "")

    def test_incomplete_polaris_data_does_not_hide_a_complete_reel(self):
        page = self.post_page(media_type=2, **self.photo) + self.reels_feed_page(["wanted"]).encode()
        self.http.return_value = Mock(status_code=200, content=page)
        data = InstagramParser().get_data("https://instagram.com/p/wanted/")
        self.assertEqual([item.download_url for item in data.items], ["https://example.com/wanted.mp4"])
        self.assertEqual(data.caption, "")

    def test_logged_out_feed_missing_requested_reel_does_not_return_recommendation(self):
        self.http.return_value = Mock(status_code=200, content=self.reels_feed_page(["recommended"]).encode())

        with self.assertRaises(PWarning):
            InstagramParser().get_data("https://www.instagram.com/reels/Dfe4_bAAFJN/")

    def test_logged_out_feed_json_fallback(self):
        page = self.reels_feed_page(["recommended", "Dfe4_bAAFJN"])

        media = InstagramParser().get_media_by_parse_json(page, shortcode="Dfe4_bAAFJN")

        self.assertEqual(media["code"], "Dfe4_bAAFJN")

    def test_legacy_feed_selects_matching_media_instead_of_first_item(self):
        for key in ("media", "media_command"):
            with self.subTest(key=key):
                feed = {"edges": [{"node": {key: self.post(code=code, **self.video)}} for code in ("other", "wanted")]}
                payload = {"xdt_api__v1__clips__clips_on_logged_out_connection_v2": feed}
                page = f'<script type="application/json">{json.dumps(payload)}</script>'
                self.http.return_value = Mock(status_code=200, content=page.encode())
                data = InstagramParser().get_data("https://instagram.com/reel/wanted/")
                self.assertEqual(data.items[0].content_type, "video")

    def test_raw_legacy_post_preserves_braces_in_caption(self):
        media = self.post(caption={"text": "Текст } ещё текст"}, **self.photo)
        payload = {"xdt_api__v1__media__shortcode__web_info": {"items": [media]}}
        page = f"<script>load({json.dumps(payload)});</script>"
        self.http.return_value = Mock(status_code=200, content=page.encode())
        data = InstagramParser().get_data("https://instagram.com/p/wanted/")
        self.assertEqual(data.caption, "Текст } ещё текст")

    def test_login_redirect_stops_without_retry(self):
        self.http.return_value = Mock(
            status_code=302,
            headers={"Location": "https://www.instagram.com/accounts/login/?next=/reel/example/#private"},
        )
        with self.assertLogs("bot", "WARNING") as logs, self.assertRaisesMessage(PWarning, "Instagram требует входа"):
            InstagramParser().get_data("https://www.instagram.com/reel/example/")
        self.http.assert_called_once()
        self.assertEqual(len(logs.records), 2)
        self.assertIn("target=requests kind=reel reason=missing_media", logs.output[0])
        self.assertEqual(logs.output[1], "WARNING:bot:Instagram redirected to login")

    def test_known_gates_do_not_retry(self):
        for page, message in (
            ("You must be 18 years old or over to view this post", "подтверждения возраста"),
            ("Людям младше 18 лет этот контент недоступен", "подтверждения возраста"),
            ("People under 18 can’t see this content", "подтверждения возраста"),
            ("People under 18 can&#39;t see this content", "подтверждения возраста"),
            ("<span>This content may be inappropriate</span>", "ограничил просмотр"),
            (
                '<script type="application/json">{"xig_polaris_media":{"gating_ruling":{"id":1}}}</script>',
                "ограничил просмотр",
            ),
        ):
            with self.subTest(message=message):
                self.http.reset_mock()
                self.http.return_value = Mock(status_code=200, content=page.encode())
                with self.assertRaisesMessage(PWarning, message):
                    InstagramParser().get_data("https://instagram.com/reel/example/")
                self.http.assert_called_once()

    def test_gate_text_in_post_caption_is_not_a_restriction(self):
        caption = "You must be 18 years old or over to view this post"
        self.http.return_value = Mock(status_code=200, content=self.post_page(caption={"text": caption}, **self.photo))
        data = InstagramParser().get_data("https://instagram.com/p/wanted/")
        self.assertEqual(data.caption, caption)

    def test_extractor_restriction_survives_uninformative_fallback(self):
        self.http.return_value = Mock(status_code=200, content=b"<html></html>")
        for error, expected in (
            ("The webpage request was redirected to the login page", "требует входа"),
            ("Restricted Video", "ограничил просмотр"),
            ("You must be 18 years old or over to view this post", "подтверждения возраста"),
        ):
            with self.subTest(error=error):
                self.extract.side_effect = yt_dlp.utils.ExtractorError(f"{error}: private", expected=True)
                with self.assertLogs("bot", "INFO") as logs, self.assertRaisesMessage(PWarning, expected):
                    InstagramParser().get_data("https://instagram.com/p/wanted/")
                self.assertNotIn("private", str(logs.output))

    def test_http_timeout_retries_only_requests(self):
        self.http.side_effect = [requests.Timeout(), Mock(status_code=200, content=self.post_page(**self.photo))]
        with self.assertLogs("bot", "INFO") as logs:
            data = InstagramParser().get_data("https://instagram.com/p/wanted/")
        self.assertEqual(data.items[0].content_type, "image")
        self.assertEqual(len(logs.records), 1)
        self.assertEqual(self.http.call_count, 2)
        self.extract.assert_called_once()

    def test_exhausted_http_timeouts_produce_warning(self):
        self.http.side_effect = requests.Timeout()
        with self.assertRaisesMessage(PWarning, "Не удалось дождаться данных Instagram"):
            InstagramParser().get_data("https://www.instagram.com/reel/DdUMTjbNbzH/")
        self.assertEqual(self.http.call_count, 4)
        self.extract.assert_called_once()

    def test_rate_limit_stops_without_retrying(self):
        self.http.return_value = Mock(status_code=429)
        with self.assertRaisesMessage(PWarning, "ограничил число запросов"):
            InstagramParser().get_data("https://instagram.com/p/wanted/")
        self.http.assert_called_once()
        self.extract.assert_called_once()

    def test_unsupported_links_do_not_start_extraction(self):
        for path, message in (("stories/user/123", "историй"), ("user", "Пришлите"), ("reels/audio/123", "Пришлите")):
            with self.subTest(path=path), self.assertRaisesMessage(PWarning, message):
                InstagramParser().get_data(f"https://instagram.com/{path}/")
        self.extract.assert_not_called()
        self.http.assert_not_called()
