from unittest.mock import Mock, patch

import requests
import yt_dlp
from django.test import SimpleTestCase
from yt_dlp.extractor.twitter import TwitterIE
from yt_dlp.networking.exceptions import HTTPError

from apps.connectors.parsers.media_command.data import VideoData
from apps.connectors.parsers.media_command.twitter import Twitter
from apps.connectors.parsers.media_command.youtube.video import YoutubeVideo
from apps.shared.exceptions import PWarning
from apps.shared.utils.media_logging import log_media_fallback, media_log_filter


class MediaLoggingTests(SimpleTestCase):
    def test_scoped_record_keeps_nested_http_error_without_exception_text(self):
        error = PWarning("private message")
        error.__cause__ = yt_dlp.utils.DownloadError("HTTP Error 403: https://cdn.example/?sig=private\ncookie=secret")
        scope = {"user_id": 1, "chat_id": 2, "message_id": 3}
        with self.assertLogs("bot", "ERROR") as logs:
            with media_log_filter.set(scope):
                log_media_fallback("twitch_clips", "yt_dlp", "twitch_dl", "extractor_error", error=error)
            log_media_fallback("instagram", "yt_dlp", "requests", "missing_media", kind="p")
        first, second = logs.records
        self.assertEqual(vars(first)["log_filter"], scope)
        self.assertIsNone(vars(second)["log_filter"])
        self.assertEqual(
            first.getMessage(),
            "media_fallback service=twitch_clips stage=metadata source=yt_dlp target=twitch_dl kind=video "
            "reason=extractor_error error=PWarning:DownloadError detail=http_403 http_status=403 "
            "site=- attempt=1 elapsed_ms=-",
        )
        self.assertIsNone(first.exc_info)
        self.assertNotIn("private", str(vars(first)))
        self.assertNotIn("secret", str(vars(first)))

    def test_redacted_extractor_details(self):
        for error, detail in (
            (requests.Timeout("private"), "timeout"),
            (yt_dlp.utils.ExtractorError("Instagram sent an empty media response: private"), "empty_media_response"),
            (
                yt_dlp.utils.ExtractorError("Unable to extract universal data for rehydration: private"),
                "missing_rehydration_data",
            ),
            (KeyError("private"), "-"),
        ):
            with self.subTest(detail=detail), self.assertLogs("bot", "ERROR") as logs:
                log_media_fallback("instagram", "yt_dlp", "requests", "extractor_error", error=error)
            self.assertIn(f"detail={detail} ", logs.output[0])
            self.assertNotIn("private", logs.output[0])

    def test_twitter_rate_limit_logged_before_syndication(self):
        cause = Mock(spec=HTTPError, status=429)
        error = yt_dlp.utils.ExtractorError("private", cause=cause, expected=True)
        with (
            self.assertLogs("bot", "ERROR") as logs,
            patch.object(TwitterIE, "_call_graphql_api", side_effect=error),
            patch.object(TwitterIE, "_call_syndication_api", return_value={"id_str": "123"}) as syndication,
            patch.object(yt_dlp.YoutubeDL, "urlopen", side_effect=AssertionError("Unexpected network")),
        ):
            Twitter._get_status("123")
        syndication.assert_called_once_with("123")
        self.assertEqual(len(logs.records), 1)
        self.assertIn("service=twitter stage=metadata source=yt_dlp target=syndication", logs.output[0])
        self.assertIn("http_status=429", logs.output[0])
        self.assertNotIn("private", logs.output[0])

    def test_youtube_alternatives_report_each_previous_failure_in_order(self):
        service = YoutubeVideo()
        errors = [PWarning("private"), PWarning("private")]
        errors[0].__cause__ = yt_dlp.utils.DownloadError("HTTP Error 404: private")
        errors[1].__cause__ = yt_dlp.utils.DownloadError("Requested format is not available: private")
        data = VideoData(
            extra_data={
                "source_url": "https://example.com/private",
                "video_format_id": "original",
                "fallback_video_format_ids": ["one", "two"],
            }
        )
        with (
            self.assertLogs("bot", "ERROR") as logs,
            patch.object(service.downloader, "download_to_bytes", side_effect=[*errors, b"video"]),
        ):
            service.download_video(data)
        first, second = logs.output
        self.assertIn("target=alternate_format", first)
        self.assertIn("http_status=404", first)
        self.assertIn("attempt=1 ", first)
        self.assertIn("detail=format_unavailable", second)
        self.assertIn("attempt=2 ", second)
        self.assertNotIn("private", str(logs.output))
