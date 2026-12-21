import os
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Lock
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.db import DatabaseError, IntegrityError, connections, transaction
from django.test import TransactionTestCase
from django.utils import timezone

from apps.bot.core.bot.telegram.tg_bot import TgBot
from apps.bot.core.event.telegram.tg_event import TgEvent
from apps.bot.core.messages.attachments.audio import AudioAttachment
from apps.bot.core.messages.attachments.photo import PhotoAttachment
from apps.bot.core.messages.attachments.video import VideoAttachment
from apps.commands.media_command.commands.media_command import Media
from apps.commands.media_command.models import VideoCache
from apps.commands.media_command.service import MediaKeys, MediaServiceResponse
from apps.commands.media_command.services.tiktok import TikTokService
from apps.commands.media_command.services.youtube_video import YoutubeVideoService
from apps.connectors.parsers.media_command.data import VideoData
from apps.connectors.parsers.media_command.instagram import InstagramAPIData, InstagramParser
from apps.connectors.parsers.media_command.tiktok import TikTok
from apps.shared.exceptions import PSkip, PWarning
from apps.shared.management.commands.auto_delete import Command
from apps.shared.utils.downloader import Downloader
from apps.shared.utils.video import video_cache
from apps.shared.utils.video.video_cache import VideoFiles, VideoKey
from apps.shared.utils.video.video_handler import VideoHandler


class ShortVideoCacheTests(TransactionTestCase):
    content = b"\x00\x00\x00\x18ftypmp42" + bytes(64)
    tiktok = "https://www.tiktok.com/@author/video/123"
    youtube = "https://www.youtube.com/shorts/abc123XYZ_-"

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(video_cache, "ROOT", self.root))
        self.enterContext(patch.object(video_cache, "FREE_SPACE_RESERVE", 0))
        self.redis = self.enterContext(patch.object(video_cache, "cache"))
        locks: defaultdict[str, Lock] = defaultdict(Lock)
        aliases: dict[str, tuple[str, str, str]] = {}

        def lock(name, **kwargs):
            gate = locks[name]
            return Mock(acquire=lambda: gate.acquire(timeout=5), release=gate.release, owned=gate.locked)

        self.redis.lock.side_effect = lock
        self.redis.get.side_effect = aliases.get
        self.redis.set.side_effect = lambda name, value, timeout: aliases.update({name: value})
        self.enterContext(patch("apps.bot.core.bot.bot.ChatActionSender"))
        self.enterContext(patch("apps.commands.media_command.services.tiktok.ChatActionSender"))
        self.enterContext(patch("apps.commands.media_command.services.youtube_video.ChatActionSender"))
        self.event = SimpleNamespace(peer_id=1, message_thread_id=None, log_filter={}, is_from_chat=True)
        self.download = self.enterContext(patch.object(Downloader, "download_by_url", return_value=self.content))

    def run_media(self, text, peer_id, trusted=True):
        message = {
            "message_id": 45,
            "from": {"id": 1, "is_bot": False, "first_name": "User"},
            "chat": {"id": peer_id, "type": "private"},
            "text": text,
        }
        event = TgEvent({"message": message}, use_db=False)
        event.setup_event()
        event.sender = Mock()
        event.sender.check_role.return_value = trusted
        bot = Mock(spec=TgBot, wraps=event.bot)
        bot.send_response_message_item = Mock(return_value=Mock(success=True))
        bot.delete_messages = Mock()
        command = Media()
        self.assertTrue(command.accept(event) or command.accept_extra(event))
        result = command.check_and_start(bot, event)
        bot.send_response_message_item.assert_called_once()
        bot.delete_messages.assert_called_once_with(peer_id, 45)
        return result.messages[0]

    def test_tiktok_share_direct_and_embed_reuse_bytes_not_sender_or_signed_urls(self):
        data = VideoData(video_download_url="https://cdn.example/?sig=private", width=720, height=1280)
        redirect = Mock(is_redirect=True, headers={"Location": self.tiktok + "?tracking=private"})
        with (
            patch.object(TikTok, "_request_page", return_value=redirect) as resolve,
            patch.object(TikTok, "get_post", return_value=data) as extract,
        ):
            first = self.run_media("https://vm.tiktok.com/secret/?a=1 первая подпись", 17)
            second = self.run_media("https://vm.tiktok.com/secret/?a=2 вторая подпись", 18)
            third = self.run_media("https://m.tiktok.com/embed/v2/123", 19)
        resolve.assert_called_once()
        extract.assert_called_once()
        self.download.assert_called_once()
        for peer, message in enumerate((first, second, third), 17):
            self.assertEqual(message.peer_id, peer)
            video = message.attachments[0]
            self.assertIsInstance(video, VideoAttachment)
            self.assertEqual((video.content, video.width, video.height), (self.content, 720, 1280))
        self.assertIn("вторая подпись", second.text)
        self.assertNotIn("первая подпись", second.text)
        self.assertIn("m.tiktok.com/embed/v2/123", third.text)
        self.assertIsNone(third.attachments[0].public_download_url)
        entry = VideoCache.objects.get()
        self.assertEqual((entry.service, entry.video_id, entry.hits), ("tiktok", "123", 2))
        self.assertFalse(entry.video)
        self.assertEqual(entry.size_bytes, len(self.content))
        self.assertNotIn("private", str(entry.metadata))
        self.assertNotIn("secret", str(self.redis.mock_calls))
        self.assertEqual(list(self.root.rglob("*.mp4")), [self.root / "tiktok" / entry.filename])
        self.assertFalse(list(self.root.rglob("*.lock")))
        self.assertEqual(self.redis.lock.call_count, 2)

    def test_three_simultaneous_requests_share_one_extraction_and_download(self):
        start = Barrier(3)
        entered, release = Event(), Event()

        def extract(url):
            entered.set()
            self.assertTrue(release.wait(5))
            return VideoData(video_download_url="https://example.com/video")

        def request(index):
            try:
                service = TikTokService(TgBot(), self.event, MediaKeys([], []), False)
                start.wait(timeout=5)
                return service.get_content_by_url(f"{self.tiktok}?tracking={index}")
            finally:
                connections.close_all()

        with patch.object(TikTok, "get_post", side_effect=extract) as get_post, ThreadPoolExecutor(3) as pool:
            jobs = [pool.submit(request, i) for i in range(3)]
            self.assertTrue(entered.wait(5))
            release.set()
            videos = [job.result(timeout=5).attachments[0] for job in jobs]
        self.assertEqual(len({id(video) for video in videos}), 3)
        self.assertTrue(all(video.content == self.content for video in videos))
        self.download.assert_called_once()
        get_post.assert_called_once()
        self.assertEqual(VideoCache.objects.get().hits, 2)

    def test_audio_extraction_and_spoiler_use_the_current_request_not_the_cached_response(self):
        data = VideoData(video_download_url="https://cdn.example/video")
        with (
            patch.object(TikTok, "get_post", return_value=data) as extract,
            patch.object(VideoHandler, "get_audio_track", return_value=b"track"),
        ):
            self.run_media(self.tiktok, 1)
            audio = self.run_media(f"/медиа {self.tiktok} --audio", 2)
            final = self.run_media(f"/медиа {self.tiktok} --spoiler", 3)
        self.assertIsInstance(audio.attachments[0], AudioAttachment)
        self.assertEqual(audio.attachments[0].content, b"track")
        self.assertTrue(final.spoiler)
        self.assertEqual(final.attachments[0].content, self.content)
        extract.assert_called_once()
        self.download.assert_called_once()

    def test_instagram_post_and_reel_caption_rules_do_not_leak_across_paths(self):
        post = InstagramAPIData()
        post.add_video("https://cdn.example/post", None)
        post.caption = "Source caption"
        reel = InstagramAPIData()
        reel.add_video("https://cdn.example/reel", None)
        with patch.object(InstagramParser, "get_data", side_effect=[post, reel]) as extract:
            for kind in ("p", "reel", "tv", "reels"):
                message = self.run_media(f"https://instagram.com/{kind}/same/", 1)
                self.assertEqual("Source caption" in message.text, kind in ("p", "tv"))
        self.assertEqual(extract.call_count, 2)

    def test_instagram_role_is_checked_even_on_hit_and_no_partial_album_is_saved(self):
        reel = InstagramAPIData()
        reel.add_video("https://cdn.example/reel", None)
        album = InstagramAPIData()
        album.add_image("https://cdn.example/photo")
        album.add_video("https://cdn.example/movie", None)
        with patch.object(InstagramParser, "get_data", side_effect=[reel, album, album]) as extract:
            self.run_media("https://instagram.com/reel/Abc/?igsh=private", 17)
            with self.assertRaises(PWarning):
                self.run_media("https://instagram.com/reel/Abc/", 18, trusted=False)
            cached = self.run_media("https://www.instagram.com/user/reels/Abc/", 19)
            self.assertEqual(cached.attachments[0].content, self.content)
            extract.assert_called_once()
            for peer in (20, 21):
                result = self.run_media("https://instagram.com/p/album/", peer)
                self.assertEqual(len(result.attachments), 2)
        self.assertEqual(extract.call_count, 3)
        self.assertEqual(VideoCache.objects.count(), 1)

    def youtube_service(self, keys, short=True):
        bot = Mock(max_video_size_mb=50)
        service = YoutubeVideoService(bot, self.event, MediaKeys(keys, []), False)
        data = VideoData(video_id="abc123XYZ_-", channel_id="channel", title="Title", duration=98, is_short_video=short)
        self.enterContext(patch.object(service.service, "get_video_info", return_value=data))
        self.enterContext(patch.object(service, "_get_cached", return_value=None))
        video = VideoAttachment()
        video.content = self.content
        video.duration = data.duration
        video.thumbnail = PhotoAttachment()
        video.thumbnail.content = b"cover"
        self.enterContext(patch.object(service.service, "download_video", return_value=video))
        return service

    def test_shorts_preserve_metadata_and_separate_language_quality_and_public_cache(self):
        for keys in ([], ["lang-en"], ["lang-ru"], ["high"], ["high", "lang-ru"]):
            with self.subTest(keys=keys):
                service = self.youtube_service(keys)
                service.get_content_by_url(self.youtube + "?si=private")
                for url in ("https://youtu.be/abc123XYZ_-", "https://m.youtube.com/watch?v=abc123XYZ_-&t=1"):
                    response = service.get_content_by_url(url)
                    self.assertIsNone(response.cache_url)
                    self.assertEqual((response.text, response.video_title), ("Title", "Title"))
                    video = response.attachments[0]
                    self.assertEqual(
                        (video.content, video.duration, video.thumbnail.content), (self.content, 98, b"cover")
                    )
                service.service.get_video_info.assert_called_once()
                service.service.download_video.assert_called_once()
        public = self.youtube_service(["cache"])
        public._cache_video = Mock(return_value=MediaServiceResponse(cache_url="public"))
        self.assertEqual(public.get_content_by_url(self.youtube).cache_url, "public")
        public._cache_video.assert_called_once()
        self.assertEqual(VideoCache.objects.count(), 5)

    def test_regular_video_cannot_bypass_group_skip_through_shorts_url(self):
        service = self.youtube_service([])
        data = service.service.get_video_info.return_value
        data.duration = 900
        service.get_content_by_url(self.youtube)
        data.is_short_video = False
        with self.assertRaises(PSkip):
            service.get_content_by_url("https://youtu.be/abc123XYZ_-")
        self.assertFalse(VideoCache.objects.exists())

    def test_expiry_does_not_slide_and_cleanup_removes_only_stale_entries(self):
        service = self.youtube_service([])
        service.get_content_by_url(self.youtube)
        entry = VideoCache.objects.get()
        path = VideoFiles(entry.service, entry.filename).path
        old = timezone.now() - timedelta(days=14, seconds=1)
        fresh = old + timedelta(hours=1)
        VideoCache.objects.update(created_at=fresh)
        service.get_content_by_url(self.youtube)
        entry.refresh_from_db()
        self.assertEqual(entry.created_at, fresh)
        VideoCache.objects.update(created_at=old)
        service.get_content_by_url(self.youtube)
        self.assertEqual(service.service.download_video.call_count, 2)
        self.assertFalse(path.exists())
        self.assertFalse(path.with_suffix(".jpg").exists())
        new = VideoCache.objects.get()
        new_path = VideoFiles(new.service, new.filename).path
        self.assertTrue(new_path.is_file())
        self.assertTrue(new_path.with_suffix(".jpg").is_file())
        public = VideoCache.objects.create(channel_id="legacy", video_id="123", filename="old.mp4")
        VideoCache.objects.update(created_at=old)
        with patch.object(Command, "delete_unattached_settings"):
            Command().handle()
        self.assertEqual(VideoCache.objects.get(), public)
        self.assertFalse(new_path.exists())
        self.assertFalse(new_path.with_suffix(".jpg").exists())
        VideoCache.objects.update(created_at=old - timedelta(days=17))
        Command.delete_video_caches()
        self.assertFalse(VideoCache.objects.exists())

    def test_corruption_and_disk_pressure_do_not_break_delivery_or_repeat_a_failed_download(self):
        service = self.youtube_service([])
        service.get_content_by_url(self.youtube)
        (path,) = self.root.rglob("*.mp4")
        path.write_bytes(b"truncated")
        with self.assertLogs("bot", "ERROR") as logs:
            result = service.get_content_by_url(self.youtube)
        self.assertIn("stage=cache source=cache target=network", logs.output[0])
        self.assertEqual(result.attachments[0].content, self.content)
        self.assertFalse(path.exists())
        VideoCache.objects.all().delete()
        with patch.object(video_cache.shutil, "disk_usage", return_value=SimpleNamespace(free=0)):
            self.assertEqual(service.get_content_by_url(self.youtube).attachments[0].content, self.content)
        self.assertFalse(VideoCache.objects.exists())
        with patch.object(TikTok, "get_post", side_effect=OSError("download")) as extract:
            with self.assertRaisesMessage(OSError, "download"):
                self.run_media(self.tiktok, 1)
            extract.assert_called_once()

    def test_write_and_cleanup_errors_do_not_retry_the_download(self):
        service = self.youtube_service([])
        with (
            patch.object(Path, "write_bytes", side_effect=PermissionError),
            patch.object(Path, "unlink", side_effect=PermissionError),
            self.assertLogs("bot", "WARNING") as logs,
        ):
            result = service.get_content_by_url(self.youtube)
        self.assertIn("result=write_failed", logs.output[-1])
        self.assertFalse(VideoCache.objects.exists())
        self.assertEqual(result.attachments[0].content, self.content)
        service.service.download_video.assert_called_once()

    def test_redis_failure_or_lost_lock_never_publishes_unlocked_data(self):
        key = VideoKey("tiktok", "123")
        for failure in (ConnectionError(), Mock(acquire=lambda: False), Mock(owned=lambda: False)):
            with self.subTest(failure=failure):
                self.redis.lock.side_effect = [failure]
                save = Mock()
                download = Mock(return_value=b"movie")
                self.assertEqual(video_cache.cached_download(key, lambda: None, download, save), b"movie")
                download.assert_called_once()
                save.assert_not_called()
        self.redis.lock.assert_called_with(key.lock_name, timeout=300, blocking_timeout=30)

    def test_deletion_waits_for_commit_and_removes_private_files(self):
        self.youtube_service([]).get_content_by_url(self.youtube)
        (path,) = self.root.rglob("*.mp4")
        with transaction.atomic():
            VideoCache.objects.all().delete()
            transaction.set_rollback(True)
        self.assertTrue(path.is_file())
        VideoCache.objects.get().delete()
        self.assertFalse(path.exists())
        self.assertFalse(path.with_suffix(".jpg").exists())

    def test_expired_lock_holder_cannot_replace_the_new_owners_video(self):
        key = VideoKey("youtube", "abc123XYZ_-", "default:original")
        service = self.youtube_service([])
        service.get_content_by_url(self.youtube)
        old = VideoCache.objects.get()
        VideoCache.objects.update(created_at=timezone.now() - timedelta(days=15))
        service.get_content_by_url(self.youtube)
        current = VideoCache.objects.get()
        with self.assertRaises(IntegrityError):
            VideoCache.store_private(key, old.filename, len(self.content), old.metadata, old.pk)
        self.assertEqual(VideoCache.objects.get(), current)
        self.assertTrue(VideoFiles(current.service, current.filename).path.is_file())

    def test_public_and_private_entries_can_share_an_id_but_not_files_or_lookups(self):
        private_service = self.youtube_service([])
        private_service.get_content_by_url(self.youtube)
        private = VideoCache.objects.get()
        public = YoutubeVideoService(Mock(), self.event, MediaKeys(["cache"], []), True)
        with self.settings(MEDIA_ROOT=self.root / "public"):
            self.assertIsNone(public._get_cached(private.channel_id, private.video_id, "Video"))
            response = public._cache_video(private.channel_id, str(private.video_id), "Video", self.youtube, b"public")
            public_file = Path(response.cache.video.path)
            self.assertEqual(public_file.read_bytes(), b"public")
            self.assertEqual(response.cache.kind, VideoCache.Kind.PUBLIC)
            self.assertEqual(public._get_cached("", private.video_id, "Video").cache_url, response.cache_url)
            self.assertEqual(private_service.get_content_by_url(self.youtube).attachments[0].content, self.content)
            response.cache.delete()
            self.assertFalse(public_file.exists())
            replacement = public._cache_video("", "other", "Video", self.youtube, b"other")
            self.assertNotEqual(response.cache_url, replacement.cache_url)
        self.assertTrue(VideoFiles(private.service, private.filename).path.is_file())

    def test_db_failure_after_writes_leaves_no_files_and_no_second_download(self):
        service = self.youtube_service([])
        with patch.object(VideoCache, "store_private", side_effect=DatabaseError), self.assertLogs("bot", "WARNING"):
            result = service.get_content_by_url(self.youtube)
        self.assertEqual(result.attachments[0].content, self.content)
        service.service.download_video.assert_called_once()
        self.assertFalse([file for file in self.root.rglob("*") if file.is_file()])

    def test_cleanup_only_sweeps_stale_unreferenced_private_files(self):
        self.youtube_service([]).get_content_by_url(self.youtube)
        (active,) = self.root.rglob("*.mp4")
        stale = active.with_name("1" * 32 + ".mp4")
        new = active.with_name("2" * 32 + ".jpg")
        unrelated = active.with_name("unrelated.mp4")
        new.write_bytes(b"new")
        stale.write_bytes(b"partial")
        unrelated.write_bytes(b"other")
        old = (timezone.now() - timedelta(days=15)).timestamp()
        for path in (active, stale, unrelated):
            os.utime(path, (old, old))
        Command.delete_video_caches()
        self.assertFalse(stale.exists())
        self.assertTrue(all(path.exists() for path in (active, new, unrelated)))
