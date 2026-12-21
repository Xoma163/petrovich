import json
from urllib.parse import quote
from unittest.mock import Mock, patch

import requests
import yt_dlp
from django.test import SimpleTestCase
from yt_dlp.extractor.boosty import BoostyIE

from apps.bot.core.event.telegram.tg_event import TgEvent
from apps.commands.media_command.commands.media_command import Media
from apps.commands.media_command.service import MediaServiceResponse
from apps.commands.media_command.services.boosty import BoostyService
from apps.connectors.parsers.media_command.boosty import Boosty
from apps.connectors.utils import get_default_headers
from apps.shared.exceptions import PWarning


class BoostyTests(SimpleTestCase):
    @patch("apps.connectors.parsers.media_command.boosty.requests.get")
    def test_get_video_info_uses_downloader_user_agent_and_parses_duration(self, requests_get):
        initial_state = {
            "posts": {
                "postsList": {
                    "data": {
                        "posts": [
                            {
                                "id": "post-id",
                                "hasAccess": True,
                                "data": [
                                    {
                                        "vid": "video-id",
                                        "duration": 125,
                                        "width": 1920,
                                        "height": 1080,
                                        "defaultPreview": "https://example.com/preview.jpg",
                                        "playerUrls": [
                                            {
                                                "type": "full_hd",
                                                "url": "https://example.com/video.mp4",
                                            },
                                        ],
                                    },
                                ],
                                "title": "Post title",
                                "user": {"id": "channel-id", "name": "Channel"},
                            },
                        ],
                    },
                },
            },
        }
        response = Mock(is_redirect=False)
        response.text = f'<script id="initial-state">{json.dumps(initial_state)}</script>'
        requests_get.return_value = response

        with patch.object(BoostyIE, "extract", side_effect=yt_dlp.utils.ExtractorError("Unavailable")):
            video_data = Boosty.get_video_info("https://boosty.to/channel/posts/post-id", "auth-cookie")

        requests_get.assert_called_once_with(
            "https://boosty.to/channel/posts/post-id",
            cookies={"auth": "auth-cookie"},
            headers=get_default_headers(),
            timeout=30,
            allow_redirects=False,
        )
        response.raise_for_status.assert_called_once_with()
        self.assertEqual(video_data.duration, 125)
        assert video_data.extra_data
        self.assertEqual(video_data.extra_data["player_urls_dict"]["full_hd"], "https://example.com/video.mp4")


class BoostyMediaTests(SimpleTestCase):
    url = "https://boosty.to/channel/posts/post-id"
    hd = "https://cdn.example/1080.mp4?sig=private"
    ultra = "https://cdn.example/2160.mp4?sig=private"
    auth = quote(json.dumps({"accessToken": "TestOnly", "refreshToken": "Dummy"}))
    mp4 = b"\x00\x00\x00\x20ftypisom" + bytes(100)

    def setUp(self):
        super().setUp()
        self.video: dict = {
            "type": "ok_video",
            "id": "block-id",
            "vid": "ok-id",
            "title": "Not the post title",
            "duration": 39,
            "width": 1920,
            "height": 1080,
            "defaultPreview": "https://cdn.example/cover.jpg?sig=private",
            "playerUrls": [
                {"type": "hls", "url": "https://cdn.example/master.m3u8"},
                {"type": "ultra_hd", "url": self.ultra},
                {"type": "full_hd", "url": self.hd},
            ],
        }
        self.post: dict = {
            "id": "post-id",
            "hasAccess": True,
            "user": {"id": 123, "name": "Author"},
            "title": "Post title",
            "data": [
                {"type": "video", "url": "https://www.youtube.com/watch?v=other"},
                self.video,
                {**self.video, "vid": "second-video"},
            ],
        }
        # Exercise BoostyIE's real cookie parsing and format selection, not the network.
        self.api = self.enterContext(patch.object(BoostyIE, "_download_json", return_value=self.post))
        self.enterContext(patch.object(yt_dlp.YoutubeDL, "urlopen", side_effect=AssertionError("Unexpected network")))
        self.http = self.enterContext(patch("apps.connectors.parsers.media_command.boosty.requests.get"))
        self.http.side_effect = AssertionError("Unexpected fallback")
        self.enterContext(patch("apps.commands.media_command.services.boosty.ChatActionSender"))
        self.enterContext(patch("apps.bot.core.bot.bot.ChatActionSender"))
        self.enterContext(patch("apps.shared.decorators.time.sleep"))
        self.cached = self.enterContext(patch.object(BoostyService, "_get_cached", return_value=None))
        self.cache = self.enterContext(patch.object(BoostyService, "_cache_video"))
        self.download = self.enterContext(
            patch("apps.shared.utils.downloader.Downloader.download_in_parallel", return_value=self.mp4)
        )

    @staticmethod
    def page(*posts):
        state = {"posts": {"postsList": {"data": {"posts": posts}}}}
        return Mock(is_redirect=False, text=f'<script id="initial-state">{json.dumps(state)}</script>')

    def event_for(self, text, reply=False):
        raw = {
            "message_id": 45,
            "from": {"id": 1, "is_bot": False, "first_name": "User"},
            "chat": {"id": 17, "type": "private"},
            "text": text,
        }
        if reply:
            raw["reply_to_message"] = {**raw, "message_id": 41, "text": self.url}
        event = TgEvent({"message": raw}, use_db=False)
        event.setup_event()
        event.sender = Mock()
        event.sender.check_role.return_value = True
        self.bot = Mock(wraps=event.bot)
        self.bot.max_video_size_mb = 100
        self.bot.send_response_message_item = Mock(return_value=Mock(success=True))
        self.bot.delete_messages = Mock()
        return event

    def run_media(self, event):
        command = Media()
        self.assertTrue(command.accept(event) or command.accept_extra(event))
        return command.check_and_start(self.bot, event)

    def test_paid_post_uses_per_request_auth_and_preserves_id_title_and_quality(self):
        event = self.event_for(f"/медиа {self.url} --high\n{self.auth}")
        with patch("apps.bot.core.event.event.MessagesCache") as cache:
            event._cache()
            self.assertNotIn("TestOnly", str(cache.return_value.add_message.call_args))
        self.assertNotIn("TestOnly", str(event.to_log()))
        response = self.run_media(event)
        self.assertEqual(self.api.call_args.kwargs["headers"], {"Authorization": "Bearer TestOnly"})
        self.assertEqual(self.api.call_args.args[0], "https://api.boosty.to/v1/blog/channel/post/post-id")
        self.cached.assert_called_once_with(123, "ok-id", "Post title")
        self.download.assert_called_once_with(self.ultra, Boosty.DOWNLOAD_CHUNK_SIZE)
        self.assertFalse(response.send)
        item = response.messages[0]
        self.assertIn("Post title", item.text)
        self.assertIn(self.url, item.text)
        self.assertNotIn("TestOnly", item.text)
        self.assertNotIn("sig=private", str(response.to_log()))
        video = item.attachments[0]
        self.assertEqual((video.width, video.height, video.duration), (1920, 1080, 39))
        self.assertEqual(video.thumbnail_url, self.video["defaultPreview"])
        self.bot.send_response_message_item.assert_called_once_with(item)
        self.bot.delete_messages.assert_called_once_with(17, 45)
        self.http.assert_not_called()
        # The next user's request must not inherit the previous user's cookie.
        public = Boosty.get_video_info(self.url)
        Boosty.set_download_url(public)
        self.assertEqual(public.video_download_url, self.hd)
        self.assertNotIn("Authorization", self.api.call_args.kwargs["headers"])

    def test_reply_cookie_is_not_in_source_caption_or_raw_event(self):
        auth = json.dumps({"accessToken": "TestOnly", "refreshToken": "Dummy"})
        event = self.event_for(f"/медиа\nauth={auth}", reply=True)
        response = self.run_media(event)
        self.assertEqual(self.api.call_args.kwargs["headers"], {"Authorization": "Bearer TestOnly"})
        self.assertEqual(response.messages[0].reply_to, 41)
        self.assertNotIn("TestOnly", str(event.to_log()))
        self.assertNotIn("TestOnly", str(response.to_log()))
        self.bot.delete_messages.assert_called_once_with(17, 45)

    def test_missing_eligible_format_falls_back_without_exceeding_quality_limit(self):
        self.http.side_effect = [self.page(self.post)]
        self.video["playerUrls"] = [{"type": "ultra_hd", "url": self.ultra}]
        with self.assertLogs("bot", "INFO") as logs:
            self.run_media(self.event_for(self.url))
        self.assertEqual(len(logs.records), 1)
        self.assertIn(
            "service=boosty stage=format source=yt_dlp target=requests kind=video reason=no_eligible_format",
            logs.output[0],
        )
        self.download.assert_called_once_with(self.hd, Boosty.DOWNLOAD_CHUNK_SIZE)

    def test_nested_or_invalid_cookie_never_becomes_caption_text(self):
        for value in (
            'auth={"accessToken":"TestOnly","other":{"id":2}};',
            json.dumps({"accessToken": "TestOnly"}, indent=2),
            '{"accessToken":"TestOnly"',
        ):
            with self.subTest(value=value):
                event = self.event_for(f"{self.url}\n{value}")
                self.assertNotIn("TestOnly", str(event.to_log()))
                self.assertNotIn("TestOnly", str(self.run_media(event).to_log()))

    def test_missing_cdn_size_uses_fallback_without_losing_video_title(self):
        self.post["title"] = ""
        self.http.side_effect = [self.page(self.post)]
        self.download.side_effect = [KeyError("Content-Length"), self.mp4]
        with self.assertLogs("bot", "INFO") as logs:
            response = self.run_media(self.event_for(self.url))
        self.assertIn(self.video["title"], response.messages[0].text)
        self.assertEqual(len(logs.records), 1)
        self.assertIn(
            "stage=download source=yt_dlp target=requests kind=video reason=invalid_content_length", logs.output[0]
        )

    def test_expired_cdn_link_does_not_expose_signature_in_final_error(self):
        forbidden = requests.Response()
        forbidden.status_code = 403
        self.api.side_effect = yt_dlp.utils.ExtractorError("Unavailable", expected=True)
        self.http.side_effect = lambda *args, **kwargs: self.page(self.post)
        self.download.side_effect = requests.HTTPError(self.hd, response=forbidden)
        with self.assertRaises(PWarning) as caught:
            self.run_media(self.event_for(self.url))
        cause = caught.exception.__cause__
        self.assertIsInstance(cause, requests.HTTPError)
        self.assertNotIn("sig=private", str(cause))
        self.assertIn("отказал в доступе", caught.exception.msg)
        self.bot.delete_messages.assert_not_called()

    def test_fallback_logged_before_request_and_auth_survives_timeout(self):
        self.api.side_effect = yt_dlp.utils.ExtractorError("private token", expected=True)
        event = self.event_for(f"{self.url}?share=1\n{self.auth}")
        with self.assertLogs("bot", "INFO") as logs:

            def get_page(url, **kwargs):
                self.assertEqual(url, self.url)
                self.assertEqual(kwargs["cookies"], {"auth": self.auth})
                self.assertFalse(kwargs["allow_redirects"])
                self.assertEqual(len(logs.records), self.http.call_count)
                self.assertIn("ERROR:bot:media_fallback service=boosty stage=metadata", logs.output[-1])
                self.assertIn("target=requests kind=video reason=extractor_error error=ExtractorError", logs.output[-1])
                self.assertNotIn("private", logs.output[-1])
                self.assertNotIn("TestOnly", logs.output[-1])
                if self.http.call_count == 1:
                    raise requests.Timeout()
                return self.page({**self.post, "id": "other"}, self.post)

            self.http.side_effect = get_page
            response = self.run_media(event)
        self.assertEqual(self.http.call_count, 2)
        self.assertEqual(self.api.call_count, 2)
        self.assertTrue(
            all(c.kwargs["headers"] == {"Authorization": "Bearer TestOnly"} for c in self.api.call_args_list)
        )
        self.assertNotIn("TestOnly", str(response.to_log()))
        self.download.assert_called_once_with(self.hd, Boosty.DOWNLOAD_CHUNK_SIZE)
        self.bot.delete_messages.assert_called_once_with(17, 45)

    def test_denied_access_even_with_preview_does_not_read_cache(self):
        self.post["hasAccess"] = False
        self.http.side_effect = [self.page(self.post)]
        with self.assertRaisesMessage(PWarning, "подписки"):
            self.run_media(self.event_for(self.url))
        self.cached.assert_not_called()
        self.download.assert_not_called()
        self.bot.delete_messages.assert_not_called()

    def test_cached_post_requires_metadata_but_not_download(self):
        self.video.pop("playerUrls")
        self.cached.return_value = MediaServiceResponse(text="Cached video")
        response = self.run_media(self.event_for(self.url))
        self.api.assert_called_once()
        self.cached.assert_called_once_with(123, "ok-id", "Post title")
        self.assertIn("Cached video", response.messages[0].text)
        self.download.assert_not_called()

    def test_download_fallback_after_two_byte_response_uses_same_post_and_cookie(self):
        other_url = "https://cdn.example/refreshed.mp4"
        refreshed = {**self.video, "playerUrls": [{"type": "high", "url": other_url}]}
        self.http.side_effect = [self.page({**self.post, "data": [refreshed]})]
        self.download.side_effect = [b"\x00\x00", self.mp4]
        self.cache.return_value = MediaServiceResponse(text="Cached video")
        with self.assertLogs("bot", "INFO") as logs:
            self.run_media(self.event_for(f"{self.url}?share=1 --cache\n{self.auth}"))
        self.assertEqual(len(logs.records), 1)
        self.assertIn("stage=download source=yt_dlp target=requests kind=video reason=invalid_mp4", logs.output[0])
        self.assertEqual(self.http.call_args.kwargs["cookies"], {"auth": self.auth})
        self.assertEqual([c.args[0] for c in self.download.call_args_list], [self.hd, other_url])
        self.cache.assert_called_once_with("123", "ok-id", "Post title", self.url, self.mp4)

    def test_no_upload_or_cache_on_bad_fallback(self):
        self.download.return_value = b"<html>not an MP4</html>"
        for post in (
            self.post,
            {**self.post, "id": "wrong-post"},
            {**self.post, "data": [{**self.video, "vid": "other"}]},
        ):
            with self.subTest(post=post["id"]), self.assertRaises(PWarning):
                self.http.side_effect = [self.page(post)]
                self.run_media(self.event_for(f"{self.url} --cache"))
            self.bot.send_response_message_item.assert_not_called()
            self.bot.delete_messages.assert_not_called()
        self.cache.assert_not_called()

    def test_no_cookie_sent_to_unrelated_hosts_or_redirects(self):
        with self.assertRaises(PWarning):
            Boosty.get_video_info("https://boosty.to.example/channel/posts/post-id", self.auth)
        self.api.assert_not_called()
        self.http.assert_not_called()
        self.api.return_value = {**self.post, "id": "other"}
        self.http.side_effect = [Mock(is_redirect=True)]
        with self.assertRaises(PWarning):
            Boosty.get_video_info(self.url, self.auth)
        self.http.assert_called_once()
        self.assertFalse(self.http.call_args.kwargs["allow_redirects"])
