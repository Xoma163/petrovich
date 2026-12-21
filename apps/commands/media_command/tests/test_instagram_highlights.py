import json
from unittest.mock import Mock, patch

import yt_dlp
from django.test import SimpleTestCase
from yt_dlp.extractor.instagram import InstagramStoryIE

from apps.bot.core.event.telegram.tg_event import TgEvent
from apps.commands.media_command.commands.media_command import Media
from apps.connectors.parsers.media_command.instagram import InstagramParser
from apps.shared.exceptions import PWarning


class InstagramHighlightsTests(SimpleTestCase):
    url = "https://www.instagram.com/stories/highlights/123456/"
    photo = {"pk": "101", "media_type": 1, "image_versions2": {"candidates": [{"url": "https://example.com/1.jpg"}]}}
    video = {
        "pk": "102",
        "media_type": 2,
        "video_versions": [{"url": "https://example.com/2.mp4"}],
        "display_uri": "https://example.com/cover.jpg",
    }

    def setUp(self):
        super().setUp()
        self.group = {"id": "highlight:123456", "items": [self.photo.copy(), self.video.copy()], "media_count": 2}
        self.page = self.enterContext(
            patch.object(InstagramStoryIE, "_download_webpage", return_value='{"user":{"pk":"9"}}')
        )
        self.api = self.enterContext(patch.object(InstagramStoryIE, "_download_json"))
        self.api.return_value = {"reels": {"highlight:123456": self.group}}
        self.enterContext(patch.object(yt_dlp.YoutubeDL, "urlopen", side_effect=AssertionError("Unexpected network")))
        self.http = self.enterContext(patch("apps.connectors.parsers.media_command.instagram.requests.get"))
        self.http.return_value.status_code = 503
        self.bot = Mock()

    def run_media(self, text, reply=False):
        message = {
            "message_id": 45,
            "from": {"id": 1, "is_bot": False, "first_name": "User"},
            "chat": {"id": 17, "type": "private"},
            "text": text,
        }
        if reply:
            message["reply_to_message"] = {**message, "message_id": 42, "text": self.url}
        event = TgEvent({"message": message}, use_db=False)
        event.setup_event()
        event.message_thread_id = 7
        event.sender = Mock()
        event.sender.check_role.return_value = True
        command = Media()
        self.assertTrue(command.accept(event) or command.accept_extra(event))
        return command.check_and_start(self.bot, event)

    def assert_no_repost(self):
        self.bot.get_photo_attachment.assert_not_called()
        self.bot.get_video_attachment.assert_not_called()
        self.bot.send_response_message_item.assert_not_called()
        self.bot.delete_messages.assert_not_called()

    def assert_summary(self, result, photos, videos, reply_to=45):
        self.assertTrue(result.send)
        self.assertEqual(len(result.messages), 1)
        summary = result.messages[0]
        self.assertEqual(summary.text, f"В «Актуальном» {photos} фото и {videos} видео.")
        self.assertEqual((summary.peer_id, summary.message_thread_id, summary.reply_to), (17, 7, reply_to))
        self.assertFalse(summary.attachments)
        self.assertFalse(summary.keyboard)
        self.assert_no_repost()

    def test_bare_link_returns_only_counts_and_preserves_original(self):
        with self.assertLogs("bot", "INFO") as logs:
            result = self.run_media(self.url + "?igsh=private")
        self.assert_summary(result, 1, 1)
        self.assertEqual(self.page.call_args.args[0], self.url)
        self.http.assert_not_called()
        self.assertIn("route=yt_dlp kind=highlights", logs.output[0])
        self.assertNotIn("private", str(logs.output))

    def test_summary_replies_to_the_message_that_supplied_the_link(self):
        self.assert_summary(self.run_media("/медиа", reply=True), 1, 1, reply_to=42)
        self.assert_summary(self.run_media(self.url + "?igsh=another", reply=True), 1, 1)

    def test_photo_only_collection_survives_empty_video_playlist(self):
        self.group.update(items=[self.photo.copy()], media_count=1)
        self.assert_summary(self.run_media(self.url), 1, 0)
        self.http.assert_not_called()

    def test_explicit_command_never_downloads_even_a_single_video(self):
        self.group.update(items=[self.video.copy()], media_count=1)
        self.assert_summary(self.run_media(f"/медиа {self.url}"), 0, 1)
        self.http.assert_not_called()

    @staticmethod
    def http_page(*groups):
        payload = {"xdt_api__v1__feed__reels_media__connection": {"edges": [{"node": group} for group in groups]}}
        return f'<script type="application/json">{json.dumps(payload)}</script>'.encode()

    def test_fallback_matches_collection_id_and_logs_without_private_data(self):
        self.api.side_effect = yt_dlp.utils.ExtractorError("private URL", expected=True)
        other = {"id": "highlight:999", "items": [self.video]}
        self.http.return_value = Mock(status_code=200, content=self.http_page(other, self.group))
        with self.assertLogs("bot", "INFO") as logs:
            result = self.run_media(f"/медиа {self.url}?igsh=private")
        self.assert_summary(result, 1, 1)
        self.http.assert_called_once()
        self.assertEqual(self.http.call_args.args, (self.url,))
        self.assertFalse(self.http.call_args.kwargs["allow_redirects"])
        self.assertEqual(len(logs.records), 1)
        self.assertIn("route=requests_fallback kind=highlights reason=extractor_error", logs.output[0])
        self.assertNotIn("123456", logs.output[0])
        self.assertNotIn("private", logs.output[0])

    def test_fallback_ignores_shorter_preview_before_full_feed_without_count(self):
        self.api.side_effect = yt_dlp.utils.ExtractorError("failed", expected=True)
        preview = {"id": self.group["id"], "items": [self.video]}
        full = {"id": self.group["id"], "items": [self.photo, self.video]}
        self.http.return_value = Mock(status_code=200, content=self.http_page(preview) + self.http_page(full))
        self.assert_summary(self.run_media("/медиа", reply=True), 1, 1, reply_to=42)

    def test_fallback_rejects_conflicting_orders_and_truncated_feeds(self):
        self.api.side_effect = yt_dlp.utils.ExtractorError("failed", expected=True)
        for other in ({"items": [self.video, self.photo]}, {"items": [self.video], "media_count": 3}):
            with self.subTest(other=other):
                page = self.http_page(self.group, {**self.group, **other})
                self.http.return_value = Mock(status_code=200, content=page)
                with self.assertRaises(PWarning):
                    self.run_media("/медиа", reply=True)
        self.assert_no_repost()

    def test_incomplete_or_wrong_collection_never_returns_partial_counts(self):
        for fields in (
            {"id": "highlight:999"},
            {"items": [], "media_count": 0},
            {"media_count": 3},
            {"media_ids": [102, 101]},
            {"items": [self.photo, self.photo]},
            {"items": [{}, self.video]},
            {"items": [{**self.photo, "media_type": 2}, self.video]},
        ):
            with self.subTest(fields=fields):
                group = {**self.group, **fields}
                self.api.return_value = {"reels": {"highlight:123456": group}}
                self.http.return_value = Mock(status_code=200, content=self.http_page(group))
                with self.assertRaises(PWarning):
                    self.run_media("/медиа", reply=True)
        self.assert_no_repost()

    def test_redirect_to_login_does_not_follow_or_retry(self):
        self.api.return_value = {"reels": {}}
        self.http.return_value = Mock(status_code=302, headers={"Location": "/accounts/login/?next=private"})
        with self.assertRaisesMessage(PWarning, "требует входа"):
            self.run_media(self.url)
        self.http.assert_called_once()
        self.assert_no_repost()

    def test_ordinary_stories_and_invalid_ids_do_not_use_the_highlight_extractor(self):
        for path in ("author/123", "highlights/", "highlights/private", "highlights/123/456"):
            with self.subTest(path=path), self.assertRaises(PWarning):
                InstagramParser().get_data(f"https://instagram.com/stories/{path}")
        self.page.assert_not_called()
        self.http.assert_not_called()
