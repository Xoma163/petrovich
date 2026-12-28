from types import SimpleNamespace
from unittest.mock import Mock, patch

import yt_dlp
from django.test import SimpleTestCase
from yt_dlp.extractor.youtube import YoutubeIE

from apps.bot.core.chat_actions import ChatActionEnum
from apps.bot.core.messages.message import Message
from apps.commands.media_command.service import MediaKeys, MediaServiceResponse
from apps.commands.media_command.services.youtube_video import YoutubeVideoService
from apps.connectors.parsers.media_command.data import VideoData
from apps.connectors.parsers.media_command.youtube.video import YoutubeVideo
from apps.shared.exceptions import PSkip, PWarning
from apps.shared.utils.video.yt_dlp_video_downloader import YtDlpVideoDownloader


class YoutubeVideoTests(SimpleTestCase):
    @staticmethod
    def _get_video_info_with_formats(formats):
        return {
            "id": "video-id",
            "title": "Video",
            "duration": 10,
            "width": 640,
            "height": 360,
            "channel_id": "channel-id",
            "channel": "Channel",
            "media_type": "video",
            "thumbnails": [],
            "formats": formats,
        }

    def test_get_video_download_urls_prefers_english_and_limited_video_when_original_is_not_marked(self):
        service = YoutubeVideo()

        video, audio, filesize_mb = service._get_video_download_urls(
            {
                "duration": 10,
                "media_type": "video",
                "formats": [
                    {
                        "format_id": "audio-en",
                        "resolution": "audio only",
                        "filesize": 10,
                        "language": "en-US",
                    },
                    {
                        "format_id": "audio-ru",
                        "resolution": "audio only",
                        "filesize": 20,
                        "language": "ru",
                    },
                    {
                        "format_id": "video-1080",
                        "vbr": 200,
                        "ext": "mp4",
                        "vcodec": "avc1",
                        "dynamic_range": "SDR",
                        "height": 1080,
                        "width": 1920,
                    },
                    {
                        "format_id": "video-720",
                        "vbr": 100,
                        "ext": "mp4",
                        "vcodec": "avc1",
                        "dynamic_range": "SDR",
                        "height": 720,
                        "width": 1280,
                    },
                ],
            },
        )

        self.assertEqual(video["format_id"], "video-720")
        self.assertEqual(audio["format_id"], "audio-en")
        self.assertGreater(filesize_mb, 0)

    def test_get_video_download_urls_prefers_original_audio_over_russian_dub(self):
        service = YoutubeVideo()

        _, audio, _ = service._get_video_download_urls(
            {
                "duration": 10,
                "media_type": "video",
                "formats": [
                    {
                        "format_id": "audio-ru-dub",
                        "resolution": "audio only",
                        "filesize": 20,
                        "language": "ru",
                        "language_preference": -1,
                    },
                    {
                        "format_id": "audio-en-original",
                        "resolution": "audio only",
                        "filesize": 10,
                        "language": "en-US",
                        "language_preference": 10,
                    },
                    {
                        "format_id": "video-720",
                        "vbr": 100,
                        "ext": "mp4",
                        "vcodec": "avc1",
                        "dynamic_range": "SDR",
                        "height": 720,
                        "width": 1280,
                    },
                ],
            },
        )

        self.assertEqual(audio["format_id"], "audio-en-original")

    def test_get_video_download_urls_prefers_h264_and_aac_for_telegram(self):
        service = YoutubeVideo()
        info = self._get_video_info_with_formats(
            [
                {
                    "format_id": "251", "resolution": "audio only", "filesize": 303652,
                    "acodec": "opus", "language": "ar",
                },
                {
                    "format_id": "140", "resolution": "audio only", "filesize": 302904,
                    "acodec": "mp4a.40.2", "language": "ar", "url": "https://example.com/aac",
                },
                {
                    "format_id": "395", "vbr": 110, "ext": "mp4", "vcodec": "av01.0.00M.08",
                    "acodec": "none", "dynamic_range": "SDR", "width": 322, "height": 214,
                    "protocol": "https", "url": "https://example.com/av1",
                },
                {
                    "format_id": "133", "vbr": 90, "ext": "mp4", "vcodec": "avc1.4d400d",
                    "acodec": "none", "dynamic_range": "SDR", "width": 322, "height": 214,
                    "protocol": "https", "url": "https://example.com/h264",
                },
            ]
        )
        service._get_video_info = Mock(return_value=info)

        data = service.get_video_info("https://youtu.be/xhMYPSnO7ro")

        self.assertEqual(data.extra_data["video_format_id"], "133")
        self.assertEqual(data.extra_data["audio_format_id"], "140")
        self.assertEqual(data.extra_data["fallback_video_format_ids"], [])

    def test_original_audio_is_kept_even_if_only_dub_has_aac(self):
        service = YoutubeVideo()
        info = self._get_video_info_with_formats(
            [
                {
                    "format_id": "original", "resolution": "audio only", "filesize": 100,
                    "acodec": "opus", "language": "ar", "language_preference": 10,
                },
                {
                    "format_id": "dub", "resolution": "audio only", "filesize": 100,
                    "acodec": "mp4a.40.2", "language": "en", "language_preference": -1,
                },
                {
                    "format_id": "video", "vbr": 100, "ext": "mp4", "vcodec": "avc1",
                    "dynamic_range": "SDR", "width": 640, "height": 360,
                },
            ]
        )

        _, audio, _ = service._get_video_download_urls(info)

        self.assertEqual(audio["format_id"], "original")

    def test_original_aac_is_preferred_over_original_opus(self):
        service = YoutubeVideo()
        info = self._get_video_info_with_formats(
            [
                {
                    "format_id": "original-opus", "resolution": "audio only", "filesize": 110,
                    "acodec": "opus", "language": "ar", "language_preference": 10,
                },
                {
                    "format_id": "original-aac", "resolution": "audio only", "filesize": 100,
                    "acodec": "mp4a.40.2", "language": "ar", "language_preference": 10,
                },
                {
                    "format_id": "video", "vbr": 100, "ext": "mp4", "vcodec": "avc1",
                    "dynamic_range": "SDR", "width": 640, "height": 360,
                },
            ]
        )

        _, audio, _ = service._get_video_download_urls(info)

        self.assertEqual(audio["format_id"], "original-aac")

    def test_get_video_download_urls_uses_explicit_language(self):
        service = YoutubeVideo()
        video_info = self._get_video_info_with_formats(
            [
                {
                    "format_id": "audio-en-original",
                    "resolution": "audio only",
                    "filesize": 20,
                    "language": "en-US",
                    "language_preference": 10,
                },
                {
                    "format_id": "audio-ru",
                    "resolution": "audio only",
                    "filesize": 10,
                    "language": "ru",
                },
                {
                    "format_id": "video-720",
                    "vbr": 100,
                    "ext": "mp4",
                    "vcodec": "avc1",
                    "dynamic_range": "SDR",
                    "height": 720,
                    "width": 1280,
                },
            ]
        )

        _, audio, _ = service._get_video_download_urls(video_info, audio_language="ru")

        self.assertEqual(audio["format_id"], "audio-ru")

    def test_get_video_download_urls_matches_base_language_to_regional_track(self):
        service = YoutubeVideo()
        video_info = self._get_video_info_with_formats(
            [
                {
                    "format_id": "audio-en-us",
                    "resolution": "audio only",
                    "filesize": 10,
                    "language": "en-US",
                },
                {
                    "format_id": "video-720",
                    "vbr": 100,
                    "ext": "mp4",
                    "vcodec": "avc1",
                    "dynamic_range": "SDR",
                    "height": 720,
                    "width": 1280,
                },
            ]
        )

        _, audio, _ = service._get_video_download_urls(video_info, audio_language="en")

        self.assertEqual(audio["format_id"], "audio-en-us")

    def test_get_video_download_urls_reports_available_languages(self):
        service = YoutubeVideo()
        video_info = self._get_video_info_with_formats(
            [
                {
                    "format_id": "audio-en",
                    "resolution": "audio only",
                    "filesize": 10,
                    "language": "en-US",
                }
            ]
        )

        with self.assertRaisesMessage(PWarning, "Доступны: en-US"):
            service._get_video_download_urls(video_info, audio_language="ru")

    def test_normalize_audio_language_rejects_invalid_value(self):
        with self.assertRaisesMessage(PWarning, "Неверный язык аудиодорожки"):
            YoutubeVideo._normalize_audio_language("russian!")

    def test_get_video_download_urls_uses_high_resolution_when_requested(self):
        service = YoutubeVideo()

        video, _, _ = service._get_video_download_urls(
            {
                "duration": 10,
                "media_type": "video",
                "formats": [
                    {
                        "format_id": "audio",
                        "resolution": "audio only",
                        "filesize": 10,
                    },
                    {
                        "format_id": "video-1080",
                        "vbr": 200,
                        "ext": "mp4",
                        "vcodec": "avc1",
                        "dynamic_range": "SDR",
                        "height": 1080,
                        "width": 1920,
                    },
                    {
                        "format_id": "video-720",
                        "vbr": 100,
                        "ext": "mp4",
                        "vcodec": "avc1",
                        "dynamic_range": "SDR",
                        "height": 720,
                        "width": 1280,
                    },
                ],
            },
            high_res=True,
        )

        self.assertEqual(video["format_id"], "video-1080")

    def test_shorts_prefer_direct_stream_over_hls_at_same_resolution(self):
        service = YoutubeVideo()
        info = self._get_video_info_with_formats(
            [
                {"format_id": "audio", "resolution": "audio only", "filesize": 10},
                {
                    "format_id": "hls-1080",
                    "vbr": 4000,
                    "ext": "mp4",
                    "vcodec": "avc1",
                    "dynamic_range": "SDR",
                    "width": 1080,
                    "height": 1920,
                    "protocol": "m3u8_native",
                },
                {
                    "format_id": "hls-720",
                    "vbr": 2400,
                    "ext": "mp4",
                    "vcodec": "avc1",
                    "dynamic_range": "SDR",
                    "width": 720,
                    "height": 1280,
                    "protocol": "m3u8_native",
                },
                {
                    "format_id": "https-720",
                    "vbr": 1900,
                    "ext": "mp4",
                    "vcodec": "avc1",
                    "dynamic_range": "SDR",
                    "width": 720,
                    "height": 1280,
                    "protocol": "https",
                },
                {
                    "format_id": "https-480",
                    "vbr": 1000,
                    "ext": "mp4",
                    "vcodec": "avc1",
                    "dynamic_range": "SDR",
                    "width": 480,
                    "height": 854,
                    "protocol": "https",
                },
            ]
        )
        info["media_type"] = "short"

        video, _, _ = service._get_video_download_urls(info)

        self.assertEqual(video["format_id"], "https-720")

    def test_hls_is_kept_when_no_direct_stream_has_matching_resolution(self):
        service = YoutubeVideo()
        info = self._get_video_info_with_formats(
            [
                {"format_id": "audio", "resolution": "audio only", "filesize": 10},
                {
                    "format_id": "hls-720",
                    "vbr": 2400,
                    "ext": "mp4",
                    "vcodec": "avc1",
                    "dynamic_range": "SDR",
                    "width": 720,
                    "height": 1280,
                    "protocol": "m3u8_native",
                },
                {
                    "format_id": "https-480",
                    "vbr": 1000,
                    "ext": "mp4",
                    "vcodec": "avc1",
                    "dynamic_range": "SDR",
                    "width": 480,
                    "height": 854,
                    "protocol": "https",
                },
            ]
        )
        info["media_type"] = "short"

        video, _, _ = service._get_video_download_urls(info)

        self.assertEqual(video["format_id"], "hls-720")

    def test_unavailable_video_format_falls_back_to_lower_direct_stream_with_same_audio(self):
        service = YoutubeVideo()
        info = self._get_video_info_with_formats(
            [
                {"format_id": "audio-en", "resolution": "audio only", "filesize": 10, "language": "en", "url": "https://example.com/audio"},
                {
                    "format_id": "https-720", "vbr": 2000, "ext": "mp4", "vcodec": "avc1", "dynamic_range": "SDR",
                    "width": 720, "height": 1280, "protocol": "https", "url": "https://example.com/video",
                },
                {
                    "format_id": "https-480", "vbr": 1000, "ext": "mp4", "vcodec": "avc1", "dynamic_range": "SDR",
                    "width": 480, "height": 854, "protocol": "https", "url": "https://example.com/video-low",
                },
                {
                    "format_id": "hls-720", "vbr": 2400, "ext": "mp4", "vcodec": "avc1", "dynamic_range": "SDR",
                    "width": 720, "height": 1280, "protocol": "m3u8_native", "url": "https://example.com/hls",
                },
            ]
        )
        info["media_type"] = "short"
        service._get_video_info = Mock(return_value=info)
        data = service.get_video_info("https://www.youtube.com/shorts/video-id", audio_language="en")
        self.assertEqual(data.extra_data["fallback_video_format_ids"], ["https-480", "hls-720"])

        unavailable = PWarning("Не смог найти видео")
        unavailable.__cause__ = yt_dlp.utils.DownloadError("HTTP Error 404: Not Found")
        service.downloader.download_to_bytes = Mock(side_effect=[unavailable, b"video-content"])

        attachment = service.download_video(data)

        self.assertEqual(attachment.content, b"video-content")
        self.assertEqual(
            [call.kwargs["ydl_params"]["format"] for call in service.downloader.download_to_bytes.call_args_list],
            [
                "https-720+audio-en/best[ext=mp4][vcodec!=none][acodec!=none]",
                "https-480+audio-en/best[ext=mp4][vcodec!=none][acodec!=none]",
            ],
        )

    def test_unrelated_download_error_does_not_try_other_format(self):
        service = YoutubeVideo()
        unavailable = PWarning("Не смог найти видео")
        unavailable.__cause__ = yt_dlp.utils.DownloadError("Video unavailable")
        service.downloader.download_to_bytes = Mock(side_effect=unavailable)
        with self.assertRaises(PWarning):
            service.download_video(
                VideoData(extra_data={
                    "source_url": "https://www.youtube.com/shorts/video-id",
                    "video_format_id": "video-720",
                    "fallback_video_format_ids": ["video-480"],
                })
            )

        service.downloader.download_to_bytes.assert_called_once()

    def test_fallback_stops_after_two_alternatives(self):
        service = YoutubeVideo()
        unavailable = PWarning("Не смог найти видео")
        unavailable.__cause__ = yt_dlp.utils.DownloadError("HTTP Error 404: Not Found")
        service.downloader.download_to_bytes = Mock(side_effect=unavailable)

        with self.assertRaises(PWarning):
            service.download_video(
                VideoData(extra_data={
                    "source_url": "https://www.youtube.com/shorts/video-id",
                    "video_format_id": "video-720",
                    "fallback_video_format_ids": ["video-480", "video-360", "video-240"],
                })
            )

        self.assertEqual(service.downloader.download_to_bytes.call_count, 3)

    def test_progressive_fallback_does_not_select_silent_video(self):
        info = self._get_video_info_with_formats([
            {
                "format_id": "progressive-720", "vbr": 1000, "ext": "mp4", "vcodec": "avc1",
                "acodec": "mp4a", "dynamic_range": "SDR", "width": 1280, "height": 720, "protocol": "https",
            },
            {
                "format_id": "silent-720", "vbr": 900, "ext": "mp4", "vcodec": "avc1",
                "acodec": "none", "dynamic_range": "SDR", "width": 1280, "height": 720, "protocol": "https",
            },
            {
                "format_id": "progressive-480", "vbr": 500, "ext": "mp4", "vcodec": "avc1",
                "acodec": "mp4a", "dynamic_range": "SDR", "width": 854, "height": 480, "protocol": "https",
            },
        ])

        self.assertEqual(
            YoutubeVideo._get_fallback_video_format_ids(info, info["formats"][0]),
            ["progressive-480"],
        )

    @patch(
        "apps.connectors.parsers.media_command.youtube.video.shutil.which",
        return_value="/opt/projects/petrovich/.venv/bin/deno",
    )
    def test_download_video_uses_selected_format_ids(self, _):
        service = YoutubeVideo()
        service.downloader.download_to_bytes = Mock(return_value=b"video-content")

        attachment = service.download_video(
            VideoData(
                duration=10,
                width=1280,
                height=720,
                thumbnail_url="https://example.com/thumbnail.jpg",
                extra_data={
                    "source_url": "https://www.youtube.com/watch?v=video-id",
                    "video_format_id": "video-720",
                    "audio_format_id": "audio-ru",
                },
            ),
        )

        self.assertEqual(attachment.content, b"video-content")
        self.assertEqual(attachment.width, 1280)
        self.assertEqual(attachment.height, 720)
        service.downloader.download_to_bytes.assert_called_once_with(
            "https://www.youtube.com/watch?v=video-id",
            ydl_params={
                "noplaylist": True,
                "js_runtimes": {"deno": {"path": "/opt/projects/petrovich/.venv/bin/deno"}},
                "remote_components": ["ejs:npm", "ejs:github"],
                "format": "video-720+audio-ru/best[ext=mp4][vcodec!=none][acodec!=none]",
                "merge_output_format": "mp4",
            },
        )

    @patch("apps.connectors.parsers.media_command.youtube.video.Path.is_file", return_value=True)
    @patch("apps.connectors.parsers.media_command.youtube.video.sys.executable", "C:\\app\\.venv\\Scripts\\python.exe")
    @patch("apps.connectors.parsers.media_command.youtube.video.shutil.which", return_value=None)
    def test_ydl_params_find_deno_next_to_virtualenv_python(self, _, __):
        params = YoutubeVideo._get_ydl_params()

        self.assertEqual(params["js_runtimes"], {"deno": {"path": "C:\\app\\.venv\\Scripts\\deno.exe"}})

    @patch("yt_dlp.YoutubeDL")
    def test_embedded_client_fallback_is_scoped_to_one_video(self, ydl):
        service = YoutubeVideo()
        info = self._get_video_info_with_formats([
            {
                "format_id": "140", "resolution": "audio only", "acodec": "mp4a.40.2",
                "language": "ru", "url": "https://example.com/audio",
            },
            {
                "format_id": "136", "vbr": 1000, "ext": "mp4", "vcodec": "avc1", "acodec": "none",
                "dynamic_range": "SDR", "width": 1280, "height": 720, "url": "https://example.com/video",
            },
        ])
        extract = ydl.return_value.__enter__.return_value.extract_info
        extract.side_effect = [
            yt_dlp.utils.DownloadError("Requested format is not available. private"),
            info,
            info,
        ]
        with self.assertLogs("bot", "ERROR") as logs:
            data = service.get_video_info("https://youtu.be/example", audio_language="ru")
        self.assertEqual(len(logs.output), 1)
        self.assertIn("service=youtube stage=metadata source=yt_dlp target=web_embedded", logs.output[0])
        self.assertNotIn("private", logs.output[0])

        service.get_video_info("https://youtu.be/other")
        clients = {"youtube": {"player_client": ["default", "web_embedded"]}}
        self.assertEqual(
            [call.args[0].get("extractor_args") for call in ydl.call_args_list],
            [None, clients, None],
        )
        with patch.object(service.downloader, "download_to_bytes", return_value=b"video") as download:
            service.download_video(data)
        params = download.call_args.kwargs["ydl_params"]
        self.assertEqual(params["extractor_args"], clients)
        self.assertTrue(params["format"].startswith("136+140/"))

    @patch("yt_dlp.YoutubeDL")
    def test_get_video_info_retries_unavailable_format_within_existing_attempt_limit(self, ydl):
        service = YoutubeVideo()
        info = self._get_video_info_with_formats([
            {
                "format_id": "18", "ext": "mp4", "vcodec": "avc1", "acodec": "mp4a",
                "dynamic_range": "SDR", "width": 640, "height": 360, "url": "https://example.com/video.mp4",
            },
        ])
        extract = ydl.return_value.__enter__.return_value.extract_info
        extract.side_effect = [
            yt_dlp.utils.DownloadError("ERROR: [youtube] video-id: Requested format is not available."),
            info,
            info,
        ]

        data = service.get_video_info("https://www.youtube.com/shorts/video-id")

        self.assertEqual(extract.call_count, 3)
        self.assertEqual(data.extra_data["video_format_id"], "18")
        self.assertEqual(
            ydl.call_args.args[0]["extractor_args"], {"youtube": {"player_client": ["default", "web_embedded"]}}
        )

    @patch("yt_dlp.YoutubeDL")
    def test_get_video_info_preserves_last_unavailable_format_error(self, ydl):
        errors = [yt_dlp.utils.DownloadError("Requested format is not available.") for _ in range(3)]
        extract = ydl.return_value.__enter__.return_value.extract_info
        extract.side_effect = errors

        with self.assertRaises(PWarning) as raised:
            YoutubeVideo().get_video_info("https://www.youtube.com/shorts/video-id")

        self.assertEqual(extract.call_count, 3)
        self.assertIs(raised.exception.__cause__, errors[-1])
        self.assertEqual(raised.exception.msg, "Не удалось получить доступный формат видео. Попробуйте позже")

    def test_api_refusal_with_only_storyboards_stops_metadata_retries(self):
        def extract(ie, url):
            ie.report_warning("Unable to download API page: HTTP Error 403: Forbidden (private)")
            return self._get_video_info_with_formats([
                {
                    "format_id": "sb0", "url": "https://example.com/storyboard", "ext": "mhtml",
                    "protocol": "mhtml", "vcodec": "none", "acodec": "none",
                },
            ])

        with (
            patch.object(YoutubeIE, "_real_extract", autospec=True, side_effect=extract) as extract_video,
            patch.object(yt_dlp.YoutubeDL, "urlopen", side_effect=AssertionError("Unexpected network")),
            self.assertNoLogs("bot", "WARNING"),
            self.assertRaises(PWarning) as raised,
        ):
            YoutubeVideo().get_video_info("https://www.youtube.com/shorts/abc123XYZ_-")

        extract_video.assert_called_once()
        self.assertEqual(raised.exception.msg, "YouTube отказал в доступе к данным видео (HTTP 403). Попробуйте позже")
        self.assertIsInstance(raised.exception.__cause__, yt_dlp.utils.DownloadError)

    @patch("yt_dlp.YoutubeDL")
    def test_api_warning_does_not_discard_usable_formats_or_affect_the_next_attempt(self, ydl):
        info = self._get_video_info_with_formats([
            {
                "format_id": "18", "ext": "mp4", "vcodec": "avc1", "acodec": "mp4a",
                "dynamic_range": "SDR", "width": 640, "height": 360, "url": "https://example.com/video.mp4",
            },
        ])

        def extract(url, download):
            logger = ydl.call_args.args[0]["logger"]
            if ydl.call_count == 2:
                logger.warning("Unable to download m3u8 information: HTTP Error 403: Forbidden")
                logger.warning("Only images are available for download. Use --list-formats to see them")
                raise yt_dlp.utils.DownloadError("Requested format is not available.")
            logger.warning("Unable to download API page: HTTP Error 403: Forbidden")
            return info

        ydl.return_value.__enter__.return_value.extract_info.side_effect = extract
        data = YoutubeVideo().get_video_info("https://www.youtube.com/shorts/abc123XYZ_-")
        self.assertEqual(ydl.call_count, 3)
        self.assertEqual(data.video_download_url, "https://example.com/video.mp4")

    @patch("yt_dlp.YoutubeDL")
    def test_get_video_info_does_not_retry_other_extraction_errors(self, ydl):
        extract = ydl.return_value.__enter__.return_value.extract_info
        for message in ("HTTP Error 403: Forbidden", "HTTP Error 404: Not Found", "Private video"):
            with self.subTest(message=message):
                extract.reset_mock()
                extract.side_effect = yt_dlp.utils.DownloadError(message)

                with self.assertRaises(PWarning):
                    YoutubeVideo().get_video_info("https://www.youtube.com/shorts/video-id")

                extract.assert_called_once()

    def test_get_video_info_retries_incomplete_format_response(self):
        service = YoutubeVideo()
        incomplete_info = self._get_video_info_with_formats(
            [
                {
                    "format_id": "18",
                    "ext": "mp4",
                    "vcodec": "avc1",
                    "acodec": "mp4a",
                    "dynamic_range": "SDR",
                    "width": 640,
                    "height": 360,
                    "url": "https://example.com/progressive.mp4",
                    "filesize": 100,
                }
            ]
        )
        complete_info = self._get_video_info_with_formats(
            [
                {
                    "format_id": "audio",
                    "resolution": "audio only",
                    "filesize": 10,
                    "url": "https://example.com/audio.m4a",
                },
                {
                    "format_id": "video",
                    "vbr": 100,
                    "ext": "mp4",
                    "vcodec": "avc1",
                    "dynamic_range": "SDR",
                    "height": 720,
                    "width": 1280,
                    "url": "https://example.com/video.mp4",
                },
            ]
        )
        service._get_video_info = Mock(side_effect=[incomplete_info, complete_info])

        data = service.get_video_info("https://www.youtube.com/watch?v=video-id")

        self.assertEqual(service._get_video_info.call_count, 2)
        self.assertEqual(data.extra_data["video_format_id"], "video")
        self.assertEqual(data.extra_data["audio_format_id"], "audio")

    def test_get_video_info_falls_back_to_progressive_format(self):
        service = YoutubeVideo()
        incomplete_info = self._get_video_info_with_formats(
            [
                {
                    "format_id": "18",
                    "ext": "mp4",
                    "vcodec": "avc1",
                    "acodec": "mp4a",
                    "dynamic_range": "SDR",
                    "width": 640,
                    "height": 360,
                    "url": "https://example.com/progressive.mp4",
                    "filesize": 100,
                }
            ]
        )
        service._get_video_info = Mock(return_value=incomplete_info)

        data = service.get_video_info("https://www.youtube.com/watch?v=video-id")

        self.assertEqual(service._get_video_info.call_count, service.VIDEO_INFO_EXTRACTION_ATTEMPTS)
        self.assertEqual(data.extra_data["video_format_id"], "18")
        self.assertIsNone(data.extra_data["audio_format_id"])
        self.assertIsNone(data.audio_download_url)

    @patch(
        "apps.connectors.parsers.media_command.youtube.video.shutil.which",
        return_value="/opt/projects/petrovich/.venv/bin/deno",
    )
    def test_download_video_uses_progressive_format_without_audio_merge(self, _):
        service = YoutubeVideo()
        service.downloader.download_to_bytes = Mock(return_value=b"video-content")

        service.download_video(
            VideoData(
                extra_data={
                    "source_url": "https://www.youtube.com/watch?v=video-id",
                    "video_format_id": "18",
                    "audio_format_id": None,
                }
            )
        )

        service.downloader.download_to_bytes.assert_called_once_with(
            "https://www.youtube.com/watch?v=video-id",
            ydl_params={
                "noplaylist": True,
                "js_runtimes": {"deno": {"path": "/opt/projects/petrovich/.venv/bin/deno"}},
                "remote_components": ["ejs:npm", "ejs:github"],
                "format": "18",
                "merge_output_format": "mp4",
            },
        )


class YoutubeVideoAutoDownloadTests(SimpleTestCase):
    @patch("apps.commands.media_command.services.youtube_video.ChatActionSender")
    @patch("apps.shared.decorators.time.sleep")
    def test_long_group_video_with_only_storyboards_is_skipped_before_format_selection(self, sleep, sender):
        event = SimpleNamespace(log_filter={}, is_from_chat=True)
        service = YoutubeVideoService(Mock(), event, MediaKeys([], []), has_command_name=False)
        info = YoutubeVideoTests._get_video_info_with_formats([
            {
                "format_id": "sb0", "url": "https://example.com/storyboard", "ext": "mhtml",
                "protocol": "mhtml", "vcodec": "none", "acodec": "none",
            },
        ])
        info.update(id="abc123XYZ_-", duration=187)
        with (
            patch.object(YoutubeIE, "_real_extract", return_value=info) as extract,
            patch.object(yt_dlp.YoutubeDL, "urlopen", side_effect=AssertionError("Unexpected network")),
            patch.object(service, "_get_cached_video", side_effect=lambda key, download: download()),
            self.assertNoLogs("bot", "ERROR"),
            self.assertRaises(PSkip),
        ):
            service.get_content_by_url("https://youtu.be/abc123XYZ_-")
        extract.assert_called_once()
        sender.assert_not_called()
        sleep.assert_not_called()

    def test_early_duration_check_exempts_shorts_by_url_or_metadata(self):
        for path, media_type in (("shorts/abc123XYZ_-", "video"), ("watch?v=abc123XYZ_-", "short")):
            with self.subTest(path=path):
                service = YoutubeVideo()
                info = YoutubeVideoTests._get_video_info_with_formats([
                    {
                        "format_id": "18", "ext": "mp4", "vcodec": "avc1", "acodec": "mp4a",
                        "dynamic_range": "SDR", "width": 640, "height": 360, "url": "https://example.com/video.mp4",
                    },
                ])
                info.update(id="abc123XYZ_-", duration=150, media_type=media_type)
                with (
                    patch.object(YoutubeIE, "_real_extract", return_value=info),
                    patch.object(yt_dlp.YoutubeDL, "urlopen", side_effect=AssertionError("Unexpected network")),
                ):
                    data = service.get_video_info(
                        f"https://www.youtube.com/{path}", check_duration=YoutubeVideoService._check_duration
                    )
                self.assertTrue(data.is_short_video)

    @patch("apps.commands.media_command.services.youtube_video.ChatActionSender")
    def test_shorts_indicator_covers_cache_wait_even_when_another_chat_downloads(self, sender):
        event = SimpleNamespace(log_filter={}, is_from_chat=True, peer_id=-17, message_thread_id=42)
        service = YoutubeVideoService(Mock(), event, MediaKeys([], []), has_command_name=False)
        cached = MediaServiceResponse(text="cached")
        action = sender.return_value
        steps = []
        action.__enter__.side_effect = lambda: steps.append("start")
        action.__exit__.side_effect = lambda *args: steps.append("stop")

        def wait_for_video(key, download):
            steps.append("wait")
            return cached

        with patch.object(service, "_get_cached_video", side_effect=wait_for_video):
            result = service.get_content_by_url("https://www.youtube.com/shorts/abc123XYZ_-")
        self.assertIs(result, cached)
        self.assertEqual(steps, ["start", "wait", "stop"])
        sender.assert_called_once_with(service.bot, ChatActionEnum.UPLOAD_VIDEO, -17, 42)

    @patch("apps.commands.media_command.services.youtube_video.ChatActionSender")
    @patch("apps.shared.decorators.time.sleep")
    def test_long_video_skip_does_not_retry_metadata(self, sleep, sender):
        event = SimpleNamespace(log_filter={}, is_from_chat=True)
        service = YoutubeVideoService(Mock(), event, MediaKeys([], []), has_command_name=False)
        service.service.get_video_info = Mock(return_value=VideoData(duration=121, is_short_video=False))

        with self.assertRaises(PSkip):
            service.get_content_by_url("https://youtu.be/example")

        service.service.get_video_info.assert_called_once()
        sleep.assert_not_called()
        sender.assert_not_called()

    @patch("apps.commands.media_command.services.youtube_video.ChatActionSender")
    def test_explicit_force_shorts_and_two_minute_videos_still_download(self, _):
        event = SimpleNamespace(log_filter={}, is_from_chat=True, peer_id=1, message_thread_id=None)
        for group, explicit, keys, short, duration in (
            (True, True, [], False, 121),
            (True, False, ["force"], False, 121),
            (True, False, [], True, 121),
            (True, False, [], False, 120),
            (False, False, [], False, 121),
        ):
            with self.subTest(group=group, explicit=explicit, keys=keys, short=short, duration=duration):
                event.is_from_chat = group
                service = YoutubeVideoService(Mock(), event, MediaKeys(keys, []), has_command_name=explicit)
                data = VideoData(duration=duration, is_short_video=short)
                service.service.get_video_info = Mock(return_value=data)
                service._get_content_by_url = Mock()
                service.get_content_by_url("https://youtu.be/example")
                service._get_content_by_url.assert_called_once_with(data, "https://youtu.be/example")
                if explicit or keys or not group:
                    self.assertIsNone(service.service.get_video_info.call_args.kwargs["check_duration"])


class YoutubeVideoLanguageOptionTests(SimpleTestCase):
    def test_media_keys_extracts_audio_language(self):
        message = Message("/медиа --lang-en https://youtube.com/watch?v=video-id")
        media_keys = MediaKeys(message.keys, message.short_keys)

        self.assertTrue(media_keys.language_en)
        self.assertFalse(media_keys.language_ru)

    def test_language_specific_download_uses_separate_cache_identity(self):
        event = SimpleNamespace(log_filter={})
        service = YoutubeVideoService(
            Mock(),
            event,
            media_keys=MediaKeys([], []),
            has_command_name=True,
        )
        cached_response = MediaServiceResponse(text="cached")
        service._get_cached = Mock(return_value=cached_response)

        result = service._get_content_by_url(
            VideoData(
                channel_id="channel-id",
                video_id="video-id",
                title="Video",
                extra_data={"audio_language": "ru"},
            ),
            "https://www.youtube.com/watch?v=video-id",
        )

        self.assertIs(result, cached_response)
        service._get_cached.assert_called_once_with("channel-id", "video-id:ru", "Video")


class YtDlpVideoDownloaderTests(SimpleTestCase):
    def test_download_retries_temporary_http_errors_with_fresh_download(self):
        for status in (500, 502, 503, 504):
            with self.subTest(status=status):
                downloader = YtDlpVideoDownloader()
                with patch("apps.shared.utils.video.yt_dlp_video_downloader.time.sleep") as sleep:
                    with patch.object(
                        downloader,
                        "_download_to_bytes",
                        side_effect=[yt_dlp.utils.DownloadError(f"HTTP Error {status}"), b"video-content"],
                    ) as download:
                        content = downloader.download_to_bytes("https://example.com/video", {"format": "298+140-1"})

                self.assertEqual(content, b"video-content")
                self.assertEqual(download.call_count, 2)
                download.assert_called_with("https://example.com/video", {"format": "298+140-1"})
                sleep.assert_called_once_with(downloader.DEFAULT_DOWNLOAD_RETRY_DELAY)

    def test_temporary_http_error_retries_are_bounded_and_preserve_cause(self):
        for handler in (None, YoutubeVideo._prepare_ytdlp_error):
            with self.subTest(handler=handler):
                downloader = YtDlpVideoDownloader(ytdlp_error_handler=handler)
                error = yt_dlp.utils.DownloadError("HTTP Error 503: Service Unavailable")
                with patch("apps.shared.utils.video.yt_dlp_video_downloader.time.sleep") as sleep:
                    with patch.object(downloader, "_download_to_bytes", side_effect=error) as download:
                        with self.assertRaises(PWarning) as caught:
                            downloader.download_to_bytes("https://example.com/video")

                self.assertIs(caught.exception.__cause__, error)
                self.assertIn("временно недоступен", caught.exception.msg)
                self.assertEqual(download.call_count, downloader.DEFAULT_DOWNLOAD_ATTEMPTS)
                self.assertEqual(sleep.call_count, downloader.DEFAULT_DOWNLOAD_ATTEMPTS - 1)

    def test_client_http_errors_do_not_trigger_full_download_retries(self):
        for status in (401, 403, 404, 429, 501):
            with self.subTest(status=status):
                downloader = YtDlpVideoDownloader()
                with patch("apps.shared.utils.video.yt_dlp_video_downloader.time.sleep") as sleep:
                    with patch.object(
                        downloader, "_download_to_bytes", side_effect=yt_dlp.utils.DownloadError(f"HTTP Error {status}")
                    ) as download:
                        with self.assertRaises(PWarning):
                            downloader.download_to_bytes("https://example.com/video")

                download.assert_called_once()
                sleep.assert_not_called()

    def test_download_to_bytes_retries_timeout_with_fresh_download(self):
        downloader = YtDlpVideoDownloader()
        with patch("apps.shared.utils.video.yt_dlp_video_downloader.time.sleep") as sleep:
            with patch.object(
                downloader,
                "_download_to_bytes",
                side_effect=[
                    yt_dlp.utils.DownloadError("Read timed out"),
                    b"video-content",
                ],
            ) as download:
                content = downloader.download_to_bytes("https://example.com/video")

        self.assertEqual(content, b"video-content")
        self.assertEqual(download.call_count, 2)
        sleep.assert_called_once_with(downloader.DEFAULT_DOWNLOAD_RETRY_DELAY)

    def test_download_to_bytes_retries_truncated_response_with_fresh_download(self):
        downloader = YtDlpVideoDownloader()
        with patch("apps.shared.utils.video.yt_dlp_video_downloader.time.sleep") as sleep:
            with patch.object(
                downloader,
                "_download_to_bytes",
                side_effect=[
                    yt_dlp.utils.DownloadError("1130496 bytes read, 688189 more expected"),
                    b"video-content",
                ],
            ) as download:
                content = downloader.download_to_bytes("https://example.com/video")

        self.assertEqual(content, b"video-content")
        self.assertEqual(download.call_count, 2)
        sleep.assert_called_once_with(downloader.DEFAULT_DOWNLOAD_RETRY_DELAY)

    def test_download_to_bytes_does_not_retry_non_transient_error(self):
        downloader = YtDlpVideoDownloader()
        with patch.object(
            downloader,
            "_download_to_bytes",
            side_effect=yt_dlp.utils.DownloadError("Video unavailable"),
        ) as download:
            with self.assertRaises(PWarning):
                downloader.download_to_bytes("https://example.com/video")

        download.assert_called_once()
