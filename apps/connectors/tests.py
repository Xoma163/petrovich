import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

import yt_dlp
from django.test import SimpleTestCase

from apps.commands.media_command.service import MediaKeys
from apps.commands.media_command.services.twitter import TwitterService
from apps.connectors.parsers.media_command.instagram import InstagramParser
from apps.connectors.parsers.media_command.twitter import Twitter, TwitterAPIResponse
from apps.shared.exceptions import PWarning


class TwitterServiceTestCase(SimpleTestCase):
    def test_get_content_by_url_uses_existing_service_instance(self):
        event = SimpleNamespace(
            log_filter={"peer_id": 1},
            peer_id=1,
            message_thread_id=None,
        )
        bot = Mock()
        service = TwitterService(bot, event, media_keys=MediaKeys([], []), has_command_name=False)

        response = TwitterAPIResponse()
        response.caption = "caption"
        service.service = Mock()
        service.service.get_post_data.return_value = response

        result = service._get_content_by_url("https://x.com/test/status/1")

        service.service.get_post_data.assert_called_once_with("https://x.com/test/status/1")
        self.assertEqual(result.text, "caption")
        self.assertEqual(result.attachments, [])


@patch("yt_dlp.extractor.twitter.TwitterIE._extract_status")
class TwitterParserTestCase(SimpleTestCase):
    url = "https://x.com/test/status/123"

    def test_text_post_preserves_lines_and_links(self, extract_status):
        text = "Текст\n\nhttps://example.com"
        extract_status.return_value = {"id_str": "123", "full_text": text}

        result = Twitter().get_post_data(self.url + "?s=20")

        extract_status.assert_called_once_with("123")
        self.assertEqual(result.caption, text)
        self.assertEqual(result.items, [])

    def test_invalid_post_id_does_not_start_a_request(self, extract_status):
        with self.assertRaises(PWarning):
            Twitter().get_post_data("https://x.com/test/status/invalid")
        extract_status.assert_not_called()

    def test_legacy_embeds_keep_the_post_id(self, extract_status):
        extract_status.return_value = {"id_str": "123", "full_text": "Текст"}
        for path in ("i/videos", "i/videos/tweet", "i/cards/tfw/v1", "i/web/status", "statuses"):
            with self.subTest(path=path):
                extract_status.reset_mock()
                Twitter().get_post_data(f"https://twitter.com/{path}/123")
                extract_status.assert_called_once_with("123")

    def test_error_and_unavailable_posts_are_not_parsed_as_tweets(self, extract_status):
        cases: list[object] = [
            {"error": "Forbidden."},
            {"__typename": "TweetTombstone"},
            {"id_str": "123", "full_text": None},
            {"id_str": "123", "full_text": "https://t.co/example", "display_text_range": [0, 0]},
            {"id_str": "456", "full_text": "Другой"},
            [],
        ]
        for data in cases:
            with self.subTest(data=data), self.assertRaises(PWarning):
                extract_status.return_value = data
                Twitter().get_post_data(self.url)

    def test_mixed_media_keeps_order_and_best_mp4(self, extract_status):
        variants = [
            {"content_type": "video/mp4", "bitrate": 100, "url": "https://example.com/low.mp4"},
            {"content_type": "application/x-mpegURL", "url": "https://example.com/list.m3u8"},
            {"content_type": "video/mp4", "bitrate": 1000, "url": "https://example.com/video.mp4"},
        ]
        media = [
            {"type": "photo", "media_url_https": "https://example.com/image.jpg"},
            {"type": "video", "video_info": {"variants": variants}},
        ]
        extract_status.return_value = {
            "id_str": "123",
            "full_text": "Текст https://t.co/example",
            "display_text_range": [0, 5],
            "extended_entities": {"media": media},
        }

        result = Twitter().get_post_data("https://twitter.com/test/status/123/photo/1")

        extract_status.assert_called_once_with("123")
        self.assertEqual(result.caption, "Текст")
        self.assertEqual(
            [item.download_url for item in result.items],
            ["https://example.com/image.jpg", "https://example.com/video.mp4"],
        )

    def test_syndication_fallback_keeps_only_the_posts_own_photos(self, extract_status):
        photo = {"type": "photo", "media_url_https": "https://example.com/image.jpg"}
        quoted = {"type": "photo", "media_url_https": "https://example.com/quoted.jpg"}
        extract_status.return_value = {
            "id_str": "123",
            "text": "https://t.co/example",
            "display_text_range": [0, 0],
            "mediaDetails": [photo],
            "extended_entities": {"media": [photo, quoted]},
        }
        result = Twitter().get_post_data(self.url)
        self.assertEqual(result.caption, "")
        self.assertEqual([item.download_url for item in result.items], [photo["media_url_https"]])

    def test_gif_only_post_keeps_the_mp4(self, extract_status):
        variant = {"content_type": "video/mp4", "bitrate": 0, "url": "https://example.com/animation.mp4"}
        gif = {"type": "animated_gif", "video_info": {"variants": [variant]}}
        extract_status.return_value = {
            "id_str": "123",
            "full_text": "https://t.co/example",
            "display_text_range": [0, 0],
            "extended_entities": {"media": [gif]},
        }
        result = Twitter().get_post_data(self.url)
        self.assertEqual(result.caption, "")
        self.assertEqual([item.download_url for item in result.items], [variant["url"]])

    def test_missing_media_url_produces_warning(self, extract_status):
        for kind in ("video", "photo"):
            extract_status.return_value = {
                "id_str": "123",
                "full_text": "Текст",
                "extended_entities": {"media": [{"type": kind}]},
            }
            with self.subTest(kind=kind), self.assertRaises(PWarning):
                Twitter().get_post_data(self.url)

    def test_extraction_failure_is_not_retried_by_service(self, extract_status):
        event = SimpleNamespace(log_filter={}, peer_id=1, message_thread_id=None)
        service = TwitterService(Mock(), event, media_keys=MediaKeys([], []), has_command_name=False)
        error = yt_dlp.utils.ExtractorError("Unavailable", expected=True)
        extract_status.side_effect = error
        with (
            patch("apps.commands.media_command.services.twitter.ChatActionSender"),
            self.assertRaises(PWarning) as caught,
        ):
            service.get_content_by_url(self.url)
        extract_status.assert_called_once_with("123")
        self.assertIs(caught.exception.__cause__, error)


class InstagramParserTestCase(SimpleTestCase):
    def test_iter_media_finds_polaris_payload_at_any_require_position(self):
        media = {"video_versions": [{"url": "https://example.com/video.mp4"}]}
        page_data = {
            "require": [
                ["unrelated", None, None, [{"__bbox": {"result": {"data": {"other": {}}}}}]],
                [
                    "PolarisLoggedOutReelsPage",
                    None,
                    None,
                    [{"__bbox": {"result": {"data": {"xig_polaris_media": {"if_not_gated_logged_out": media}}}}}],
                ],
            ]
        }

        result = list(InstagramParser._iter_media([SimpleNamespace(text=json.dumps(page_data))]))

        self.assertEqual(result, [media])

    def test_parse_media_keeps_caption_for_regular_media(self):
        data = InstagramParser._parse_media(
            {
                "caption": {"text": "caption"},
                "image_versions2": {"candidates": [{"url": "https://example.com/image.jpg"}]},
            }
        )

        self.assertEqual(data.caption, "caption")

    def test_parse_media_skips_caption_for_reels_media(self):
        data = InstagramParser._parse_media(
            {
                "caption": {"text": "caption"},
                "product_type": "clips",
                "video_versions": [{"url": "https://example.com/video.mp4"}],
            }
        )

        self.assertEqual(data.caption, "")

    def test_parse_media_can_skip_caption_by_url_type(self):
        data = InstagramParser._parse_media(
            {
                "caption": {"text": "caption"},
                "video_versions": [{"url": "https://example.com/video.mp4"}],
            },
            skip_caption=True,
        )

        self.assertEqual(data.caption, "")

    def test_get_polaris_media_rejects_api_age_gate(self):
        with self.assertRaisesMessage(PWarning, "Instagram ограничил просмотр"):
            InstagramParser._get_polaris_media(
                {
                    "__typename": "XIGPolarisVideoMedia",
                    "if_not_gated_logged_out": None,
                    "gating_ruling": {
                        "gating_type": 3,
                        "title": "Age-restricted content",
                    },
                }
            )

    def test_get_polaris_media_returns_ungated_payload(self):
        media = {"video_versions": [{"url": "https://example.com/video.mp4"}]}

        self.assertIs(
            InstagramParser._get_polaris_media({"if_not_gated_logged_out": media}),
            media,
        )
