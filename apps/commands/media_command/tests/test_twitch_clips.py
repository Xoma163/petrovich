from unittest.mock import Mock, patch

import requests
from django.test import SimpleTestCase
from twitchdl.exceptions import ConsoleError

from apps.bot.core.event.telegram.tg_event import TgEvent
from apps.commands.media_command.commands.media_command import Media
from apps.commands.media_command.service import MediaKeys
from apps.commands.media_command.services.twitch_clips import TwitchClipsService
from apps.shared.exceptions import PSkip, PWarning
from apps.shared.utils.video.yt_dlp_video_downloader import YtDlpVideoDownloader


class TwitchClipsTests(SimpleTestCase):
    slug = "ClipName-Ab_C9"
    url = f"https://clips.twitch.tv/{slug}"
    mp4 = b"\x00\x00\x00\x20ftypisom" + bytes(100)

    def setUp(self):
        super().setUp()
        self.bot = Mock()
        self.service = TwitchClipsService(self.bot, Mock(), MediaKeys([], []), has_command_name=True)
        self.extract = self.enterContext(patch.object(YtDlpVideoDownloader, "extract_info"))
        self.extract.return_value = {
            "display_id": self.slug,
            "title": "Title",
            "url": "https://cdn.example/clip.mp4?token=private",
            "duration": 32,
        }
        module = "apps.commands.media_command.services.twitch_clips"
        self.get_clip = self.enterContext(patch(f"{module}.twitch.get_clip"))
        self.get_clip.return_value = {"title": "Fallback", "durationSeconds": 31}
        self.get_url = self.enterContext(patch(f"{module}.get_clip_authenticated_url"))
        self.get_url.return_value = "https://cdn.example/other.mp4?sig=private"
        self.enterContext(patch(f"{module}.ChatActionSender"))
        self.bot.get_video_attachment.return_value.download_content.return_value = self.mp4

    def test_clip_links_normalize_to_one_case_sensitive_slug(self):
        for url in (
            self.url + "/?tt_content=channel_name",
            f"https://clips.twitch.tv/streamer/{self.slug}",
            f"https://clips.twitch.tv/embed?parent=example.org&clip={self.slug}",
            f"https://www.twitch.tv/streamer/clip/{self.slug}?share=1",
            f"https://twitch.tv/streamer/clip/{self.slug}/",
            f"https://m.twitch.tv/clip/{self.slug}#fragment",
            f"https://go.twitch.tv/streamer/clip/{self.slug}",
        ):
            with self.subTest(url=url):
                self.service.check_valid_url(url)
                response = self.service.get_content_by_url(url)
                self.assertEqual(self.extract.call_args.args[0], self.url)
                self.assertEqual((response.text, response.video_title), ("Title", "Title"))
                self.assertEqual(self.bot.get_video_attachment.call_args.kwargs["duration"], 32)
        self.get_clip.assert_not_called()
        self.get_url.assert_not_called()

    def test_non_clips_are_skipped_automatically_and_explained_when_explicit(self):
        for url in (
            "https://www.twitch.tv/streamer",
            "https://twitch.tv/videos/123",
            "https://www.twitch.tv/streamer/clips",
            "https://clips.twitch.tv/embed?parent=example.org",
            "https://clips.twitch.tv/embed?clip=a%22b",
            "https://clips.twitch.tv.example/SomeClip",
        ):
            with self.subTest(url=url):
                self.service.has_command_name = False
                with self.assertRaises(PSkip):
                    self.service.check_valid_url(url)
                self.service.has_command_name = True
                with self.assertRaisesMessage(PWarning, "ссылку на клип Twitch"):
                    self.service.check_valid_url(url)
        self.extract.assert_not_called()
        self.get_clip.assert_not_called()

    def test_extraction_failure_logs_before_fallback_even_if_unavailable(self):
        self.extract.side_effect = PWarning("private error")
        for error in (None, ConsoleError("private token")):
            with self.subTest(error=error), self.assertLogs("bot", "INFO") as logs:

                def unavailable(slug):
                    self.assertEqual(slug, self.slug)
                    self.assertEqual(len(logs.records), 1)
                    self.assertIn("ERROR:bot:media_fallback service=twitch_clips stage=metadata", logs.output[0])
                    self.assertIn("source=yt_dlp target=twitch_dl kind=video reason=extractor_error", logs.output[0])
                    self.assertNotIn("private", logs.output[0])
                    if error:
                        raise error
                    return None

                self.get_clip.side_effect = unavailable
                with self.assertRaisesMessage(PWarning, "Не удалось скачать клип Twitch"):
                    self.service.get_content_by_url(self.url + "?token=private")
        self.get_url.assert_not_called()
        self.bot.get_video_attachment.assert_not_called()

    def test_bad_metadata_uses_source_quality_and_fallback_title(self):
        original = self.extract.return_value
        for info, reason in (
            (None, "missing_clip"),
            ({**original, "display_id": "wrong"}, "clip_id_mismatch"),
            ({**original, "url": ""}, "missing_video_url"),
            ({**original, "title": None}, "missing_title"),
        ):
            with self.subTest(info=info), self.assertLogs("bot", "INFO") as logs:
                self.extract.return_value = info
                response = self.service.get_content_by_url(self.url)
                self.get_url.assert_called_with(self.slug, "source")
                self.assertEqual((response.text, response.video_title), ("Fallback", "Fallback"))
                self.assertIn(f"reason={reason}", logs.output[0])
                self.assertNotIn("private", str(logs.output))

    def test_unusable_download_refreshes_signed_url_once(self):
        for failure in (b"", b"<html>not a clip</html>", requests.HTTPError("private")):
            with self.subTest(failure=failure), self.assertLogs("bot", "INFO") as logs:
                self.bot.get_video_attachment.reset_mock()
                video = self.bot.get_video_attachment.return_value
                video.download_content.side_effect = [failure, self.mp4]
                response = self.service.get_content_by_url(self.url)
                self.assertEqual(response.video_title, "Fallback")
                self.assertEqual(self.bot.get_video_attachment.call_count, 2)
                self.assertEqual(self.bot.get_video_attachment.call_args.kwargs["url"], self.get_url.return_value)
                self.assertEqual(len(logs.records), 1)
                self.assertIn("stage=download source=yt_dlp target=twitch_dl", logs.output[0])
                reason = "download_failed" if isinstance(failure, requests.HTTPError) else "invalid_mp4"
                self.assertIn(f"reason={reason}", logs.output[0])
                self.assertNotIn("private", logs.output[0])

    def test_invalid_fallback_video_is_not_sent(self):
        self.bot.get_video_attachment.return_value.download_content.return_value = b"<html>access denied</html>"
        with self.assertRaisesMessage(PWarning, "Не удалось скачать клип Twitch"):
            self.service.get_content_by_url(self.url)
        self.get_clip.assert_called_once_with(self.slug)

    def test_media_reposts_clip_once_with_original_link_and_no_signed_url(self):
        url = f"https://www.twitch.tv/streamer/clip/{self.slug}?share=1"
        message = {
            "message_id": 45,
            "from": {"id": 1, "is_bot": False, "first_name": "User"},
            "chat": {"id": 17, "type": "private"},
            "text": url,
        }
        event = TgEvent({"message": message}, use_db=False)
        event.setup_event()
        event.sender = Mock()
        event.sender.check_role.return_value = True
        bot = Mock(wraps=event.bot)
        bot.send_response_message_item = Mock(return_value=Mock(success=True))
        bot.delete_messages = Mock()
        command = Media()
        self.assertTrue(command.accept_extra(event))
        with (
            patch("apps.bot.core.bot.bot.ChatActionSender"),
            patch("apps.shared.utils.downloader.Downloader.download_by_url", return_value=self.mp4) as download,
        ):
            response = command.check_and_start(bot, event)
        download.assert_called_once_with(self.extract.return_value["url"])
        self.assertFalse(response.send)
        item = response.messages[0]
        assert item.text
        self.assertIn("Title", item.text)
        self.assertIn(url, item.text)
        self.assertEqual(item.attachments[0].content, self.mp4)
        self.assertIsNone(item.attachments[0].public_download_url)
        bot.send_response_message_item.assert_called_once_with(item)
        bot.delete_messages.assert_called_once_with(17, 45)
