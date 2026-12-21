import json
from io import BytesIO
from unittest.mock import Mock, patch

import requests
import yt_dlp
from django.test import SimpleTestCase
from PIL import Image
from yt_dlp.extractor.tiktok import TikTokIE

from apps.bot.core.bot.telegram.tg_bot import TgBot
from apps.bot.core.event.telegram.tg_event import TgEvent
from apps.bot.core.messages.attachments.audio import AudioAttachment
from apps.bot.core.messages.attachments.photo import PhotoAttachment
from apps.commands.media_command.commands.media_command import Media
from apps.commands.media_command.services.tiktok import TikTokService
from apps.connectors.parsers.media_command.tiktok import TikTok, TikTokPhotos
from apps.shared.exceptions import PWarning


class TikTokTests(SimpleTestCase):
    photo_url = "https://www.tiktok.com/@author/photo/123"
    video_url = "https://www.tiktok.com/@author/video/123"
    first = "https://p.tiktokcdn.com/first"
    second = "https://p.tiktokcdn.com/second"
    track = "https://music.tiktokcdn-eu.com/audio"
    play = "https://v.tiktok.com/video"

    def setUp(self):
        super().setUp()
        self.post: dict = {
            "id": "123",
            "imagePost": {"images": [{"imageURL": {"urlList": [url]}} for url in (self.first, self.second)]},
            "music": {"playUrl": self.track, "title": "Track", "authorName": "Artist"},
        }
        self.extract = self.enterContext(patch.object(TikTokIE, "_extract_web_data_and_status"))
        self.extract.return_value = (self.post, 0)
        self.enterContext(patch.object(yt_dlp.YoutubeDL, "urlopen", side_effect=AssertionError("Unexpected network")))
        self.http = self.enterContext(patch("apps.connectors.parsers.media_command.tiktok.requests.get"))
        self.http.side_effect = AssertionError("Unexpected HTTP fallback")

    @staticmethod
    def page(item):
        detail = {"itemInfo": {"itemStruct": item}, "statusCode": 0}
        data = {"__DEFAULT_SCOPE__": {"webapp.video-detail": detail}}
        response = requests.Response()
        response.status_code = 200
        response._content = f'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__">{json.dumps(data)}</script>'.encode()
        response.cookies.set("session", "private")
        return response

    def test_primary_matches_post_id_and_preserves_video_metadata(self):
        video = {"playAddr": self.play, "width": 720, "height": 1280, "originCover": self.first, "duration": 12}
        self.extract.return_value = ({"id": "123", "video": video, "desc": "text"}, 0)
        with self.assertLogs("bot", "INFO") as logs:
            data = TikTok().get_post("https://m.tiktok.com/@author/video/123/?token=private")
        self.extract.assert_called_once_with(self.video_url, "123")
        self.assertEqual(data.video_download_url, self.play)
        self.assertEqual((data.width, data.height, data.duration), (720, 1280, 12))
        self.assertEqual((data.thumbnail_url, data.description), (self.first, "text"))
        self.assertIn("route=yt_dlp kind=video", logs.output[0])
        self.assertNotIn("private", str(logs.output))
        self.http.assert_not_called()

    def test_short_links_resolve_photos_before_extraction(self):
        for short in ("vm.tiktok.com/token/", "vt.tiktok.com/token/", "www.tiktok.com/t/token/"):
            with self.subTest(short=short):
                redirect = requests.Response()
                redirect.status_code = 301
                redirect.headers["Location"] = self.photo_url + "?ref=private"
                self.http.side_effect = [redirect]
                data = TikTok().get_post("https://" + short + "?tracking=private")
                self.assertIsInstance(data, TikTokPhotos)
                self.assertEqual(data.images, [[self.first], [self.second]])
                self.assertEqual(data.audio_url, self.track)
                self.assertFalse(self.http.call_args.kwargs["allow_redirects"])
                self.assertEqual(self.http.call_args.args[0], "https://" + short)
                self.extract.assert_called_with(self.video_url, "123")

    def test_video_can_have_a_list_of_sources_or_only_bitrate_variants(self):
        for video in (
            {"playAddr": [None, {"src": "https://example.com/wrong"}, {"src": "//v.tiktok.com/video"}]},
            {
                "bitrateInfo": [
                    {"PlayAddr": {"UrlKey": "bytevc2", "UrlList": [self.play + "/unsupported"]}},
                    {"PlayAddr": {"UrlList": [self.play + "/media-video-hvc1/", self.play]}},
                ]
            },
        ):
            with self.subTest(video=video):
                self.extract.return_value = ({"id": "123", "video": video}, 0)
                self.assertEqual(TikTok().get_post(self.video_url).video_download_url, self.play)
        self.http.assert_not_called()

    def test_protocol_relative_music_is_normalized_before_validation(self):
        self.post["music"]["playUrl"] = "//music.tiktokcdn-eu.com/audio"
        self.assertEqual(TikTok().get_post(self.photo_url).audio_url, self.track)
        self.post["music"]["playUrl"] = "//music.tiktokcdn-eu.com.example/audio"
        self.assertIsNone(TikTok().get_post(self.photo_url).audio_url)

    def test_short_link_does_not_follow_external_redirect(self):
        redirect = requests.Response()
        redirect.status_code = 302
        redirect.headers["Location"] = "https://www.tiktok.com.example/@author/video/123"
        self.http.side_effect = [redirect]
        with self.assertRaises(PWarning):
            TikTok().get_post("https://vm.tiktok.com/token/")
        self.http.assert_called_once()
        self.extract.assert_not_called()

    def test_fallback_is_logged_before_request_even_if_it_fails(self):
        self.extract.side_effect = yt_dlp.utils.ExtractorError("private URL", expected=True)
        for post_id in ("123", "456"):
            with self.subTest(post_id=post_id), self.assertLogs("bot", "INFO") as logs:

                def fallback(url, **kwargs):
                    self.assertEqual(url, self.video_url)
                    self.assertFalse(kwargs["allow_redirects"])
                    self.assertEqual(len(logs.records), 1)
                    self.assertIn(
                        "target=requests kind=photo reason=extractor_error error=ExtractorError", logs.output[0]
                    )
                    self.assertNotIn("private", logs.output[0])
                    self.assertNotIn("author", logs.output[0])
                    return self.page({**self.post, "id": post_id})

                self.http.side_effect = fallback
                if post_id != "123":
                    with self.assertRaises(PWarning):
                        TikTok().get_post(self.photo_url)
                else:
                    data = TikTok().get_post(self.photo_url + "?token=private")
                    self.assertEqual(data.images, [[self.first], [self.second]])

    def test_incomplete_or_wrong_post_falls_back_without_losing_slides(self):
        first = self.post["imagePost"]["images"][0]
        empty: dict = {"imageURL": {"urlList": []}}
        unsafe = {"imageURL": {"urlList": ["https://unrelated.example/file"]}}
        for item, reason in (
            ({**self.post, "id": "456"}, "post_id_mismatch"),
            ({"id": "123", "video": {"playAddr": self.play}}, "missing_slides"),
            ({"id": "123", "imagePost": {"images": [first, empty]}}, "missing_image_url"),
            ({"id": "123", "imagePost": {"images": [unsafe]}}, "missing_image_url"),
        ):
            with self.subTest(item=item), self.assertLogs("bot", "INFO") as logs:
                self.extract.return_value = (item, 0)
                self.http.side_effect = [self.page(self.post)]
                data = TikTok().get_post(self.photo_url)
                self.assertEqual(data.images, [[self.first], [self.second]])
                self.assertIn(f"target=requests kind=photo reason={reason}", logs.output[0])

    def test_video_fallback_keeps_cookies_and_headers(self):
        self.extract.return_value = (None, 0)
        self.http.side_effect = [self.page({"id": "123", "video": {"playAddr": self.play}})]
        data = TikTok().get_post(self.video_url)
        self.assertEqual(data.video_download_url, self.play)
        assert data.extra_data
        self.assertEqual(data.extra_data["cookies"], {"session": "private"})
        self.assertEqual(data.extra_data["headers"]["referer"], "https://www.tiktok.com/")

    def test_known_restrictions_stop_before_retry(self):
        for status, warning in ((10231, "регионе"), (10216, "входа"), (10222, "входа")):
            with self.subTest(status=status), self.assertRaisesMessage(PWarning, warning):
                self.extract.return_value = (None, status)
                TikTok().get_post(self.video_url)
        self.http.assert_not_called()

    def test_login_gate_in_fallback_has_specific_warning(self):
        self.extract.return_value = (None, 0)
        page = requests.Response()
        page.status_code = 200
        page._content = f"<p>{TikTok.LOGIN_MESSAGES[1]}</p>".encode()
        self.http.side_effect = [page]
        with self.assertRaisesMessage(PWarning, "требует входа"):
            TikTok().get_post(self.video_url)
        self.http.assert_called_once()

    def test_video_cookie_fallback_logs_once_without_cookie_values(self):
        video = Mock()
        forbidden = requests.Response()
        forbidden.status_code = 403
        video.download_content.side_effect = [requests.HTTPError(response=forbidden), b"video"]
        with self.assertLogs("bot", "INFO") as logs:
            TikTokService._download_video(video, {"tt_chain_token": "private"}, {})
        self.assertEqual(len(logs.records), 1)
        self.assertIn(
            "ERROR:bot:media_fallback service=tiktok stage=download source=cdn target=without_cookie", logs.output[0]
        )
        self.assertIn("reason=http_403 error=HTTPError detail=http_403 http_status=403", logs.output[0])
        self.assertNotIn("private", logs.output[0])

    @staticmethod
    def jpeg(color):
        buffer = BytesIO()
        Image.new("RGB", (4, 4), color).save(buffer, "JPEG")
        return buffer.getvalue()

    def run_media(self, files, reply=False, success=True):
        raw = {
            "message_id": 45,
            "from": {"id": 1, "is_bot": False, "first_name": "User"},
            "chat": {"id": 17, "type": "private"},
            "text": self.photo_url,
        }
        if reply:
            raw["reply_to_message"] = {**raw, "message_id": 42}
            raw["text"] = "/медиа"
        event = TgEvent({"message": raw}, use_db=False)
        event.setup_event()
        event.message_thread_id = 7
        event.sender = Mock()
        event.sender.check_role.return_value = True
        self.bot = Mock(spec=TgBot, wraps=event.bot)
        self.bot.send_response_message_item = Mock(return_value=Mock(success=success))
        self.bot.delete_messages = Mock()
        command = Media()
        self.assertTrue(command.accept(event) or command.accept_extra(event))

        def download(url, limit):
            value = files[url]
            if isinstance(value, Exception):
                raise value
            return value

        with (
            patch("apps.bot.core.bot.bot.ChatActionSender"),
            patch("apps.commands.media_command.services.tiktok.ChatActionSender"),
            patch.object(TikTokService, "_download_file", side_effect=download),
        ):
            return command.check_and_start(self.bot, event)

    def test_reply_sends_music_first_then_ordered_photos_with_source(self):
        first, second = self.jpeg("red"), self.jpeg("blue")
        for track, ext in (
            (b"ID3" + bytes(512), "mp3"),
            (b"\0\0\0\x1cftypM4A hdlr" + bytes(8) + b"soun audio vide", "m4a"),
        ):
            with self.subTest(ext=ext):
                response = self.run_media({self.first: first, self.second: second, self.track: track}, reply=True)
                self.assertFalse(response.send)
                audio, photos = response.messages
                self.assertEqual(
                    [x.args[0] for x in self.bot.send_response_message_item.call_args_list], [audio, photos]
                )
                self.assertIsNone(audio.text)
                self.assertEqual(len(audio.attachments), 1)
                self.assertIsInstance(audio.attachments[0], AudioAttachment)
                self.assertEqual(audio.attachments[0].content, track)
                self.assertEqual(audio.attachments[0].ext, ext)
                self.assertEqual([p.content for p in photos.attachments], [first, second])
                self.assertIn(self.photo_url, photos.text)
                self.assertIn("Источник:", photos.text)
                for message in response.messages:
                    self.assertEqual((message.peer_id, message.message_thread_id, message.reply_to), (17, 7, 42))
                self.bot.delete_messages.assert_called_once_with(17, 45)

    def test_unavailable_music_still_sends_photos_with_source(self):
        for track in (None, b"", b"<html>not music</html>", requests.Timeout()):
            with self.subTest(track=track):
                self.post["music"] = {"playUrl": self.track} if track is not None else None
                response = self.run_media(
                    {self.first: self.jpeg("red"), self.second: self.jpeg("blue"), self.track: track}
                )
                self.assertEqual(len(response.messages), 1)
                photos = response.messages[0]
                self.assertIn(self.photo_url, photos.text)
                self.assertEqual(len(photos.attachments), 2)
                self.assertTrue(all(isinstance(p, PhotoAttachment) for p in photos.attachments))
                self.bot.send_response_message_item.assert_called_once_with(photos)

    def test_bad_slide_never_sends_music_alone_or_deletes_link(self):
        with self.assertRaisesMessage(PWarning, "фотографии"):
            self.run_media({self.first: self.jpeg("red"), self.second: b"<html>error</html>", self.track: b"ID3"})
        self.bot.send_response_message_item.assert_not_called()
        self.bot.delete_messages.assert_not_called()

    def test_failed_image_candidate_uses_next_url_in_same_slide(self):
        self.post["imagePost"]["images"][0]["imageURL"]["urlList"].insert(0, self.first + "?private")
        self.post.pop("music")
        first, second = self.jpeg("red"), self.jpeg("blue")
        with self.assertLogs("bot", "INFO") as logs:
            files = {self.first + "?private": requests.Timeout(), self.first: first, self.second: second}
            response = self.run_media(files)
        self.assertEqual([p.content for p in response.messages[0].attachments], [first, second])
        self.assertIn(
            "target=next_image_url kind=photo reason=download_failed error=Timeout detail=timeout", logs.output[-1]
        )
        self.assertEqual(vars(logs.records[-1])["log_filter"]["message_id"], 45)
        self.assertNotIn("private", str(logs.output))

    def test_failed_delivery_preserves_original(self):
        files = {self.first: self.jpeg("red"), self.second: self.jpeg("blue"), self.track: b"ID3" + bytes(512)}
        self.run_media(files, success=False)
        self.assertEqual(self.bot.send_response_message_item.call_count, 2)
        self.bot.delete_messages.assert_not_called()
