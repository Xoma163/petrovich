from unittest.mock import Mock, call, patch

from django.test import SimpleTestCase
from redis.exceptions import LockNotOwnedError

from apps.bot.core.bot.telegram.tg_bot import TgBot
from apps.bot.core.chat_action_sender import ChatActionSender
from apps.bot.core.chat_actions import ChatActionEnum


class ChatActionSenderTests(SimpleTestCase):
    def setUp(self):
        self.cache = self.enterContext(patch("apps.bot.core.chat_action_sender.cache"))
        self.thread = self.enterContext(patch("apps.bot.core.chat_action_sender.threading.Thread"))
        self.bot = TgBot.__new__(TgBot)
        self.action = self.enterContext(patch.object(self.bot, "set_chat_action"))

    def sender(self, peer):
        return ChatActionSender(self.bot, ChatActionEnum.UPLOAD_VIDEO, peer, 42)

    def test_nested_video_attachment_cannot_stop_either_chat(self):
        first, second, nested = Mock(), Mock(), Mock()
        nested.acquire.return_value = False
        self.cache.lock.side_effect = [first, second, nested]
        with self.sender(1):
            with self.sender(2):
                self.bot.get_video_attachment(_bytes=b"video", peer_id=1, message_thread_id=42)
                self.bot.get_video_attachment(_bytes=b"video", peer_id=1, send_chat_action=False)
                self.assertEqual(self.thread.call_count, 2)
                for lock in (first, second, nested):
                    lock.release.assert_not_called()
                for launched in self.thread.call_args_list:
                    lock, stopped = launched.kwargs["args"]
                    self.assertFalse(stopped.is_set())
                    with patch.object(stopped, "wait", side_effect=[False, True]):
                        launched.kwargs["target"](lock, stopped)
                    lock.reacquire.assert_called_once()
            second.release.assert_called_once()
            first.release.assert_not_called()
        first.release.assert_called_once()
        nested.release.assert_not_called()
        self.cache.delete.assert_not_called()
        self.assertEqual(
            self.action.call_args_list, [call(peer, ChatActionEnum.UPLOAD_VIDEO, 42) for peer in (1, 1, 2, 2)]
        )
        self.assertEqual(
            self.cache.lock.call_args_list,
            [call(f"chat_action_{peer}", timeout=15, blocking=False, thread_local=False) for peer in (1, 2, 1)],
        )

    def test_lost_lease_stops_refresh_and_does_not_mask_download_error(self):
        lock = self.cache.lock.return_value
        lock.reacquire.side_effect = LockNotOwnedError("expired")
        lock.release.side_effect = LockNotOwnedError("replaced")
        with self.assertRaisesMessage(ValueError, "download failed"), self.sender(1):
            worker = self.thread.call_args.kwargs
            with patch.object(worker["args"][1], "wait", return_value=False):
                worker["target"](*worker["args"])
            raise ValueError("download failed")
        self.action.assert_called_once_with(1, ChatActionEnum.UPLOAD_VIDEO, 42)
        self.cache.delete.assert_not_called()

    def test_redis_failure_does_not_block_delivery(self):
        self.cache.lock.side_effect = ConnectionError()
        with self.assertLogs("bot", "WARNING"), self.sender(1):
            self.thread.assert_not_called()
        self.cache.delete.assert_not_called()

    def test_delayed_worker_does_not_send_after_exit(self):
        with self.sender(1):
            worker = self.thread.call_args.kwargs
        worker["target"](*worker["args"])
        self.action.assert_not_called()

    def test_busy_lease_is_distinguishable_from_a_stopped_worker(self):
        owner, nested = Mock(), Mock()
        nested.acquire.return_value = False
        self.cache.lock.side_effect = [owner, nested]
        with self.assertLogs("bot", "DEBUG") as logs, self.sender(-123456789), self.sender(-123456789):
            pass
        self.assertEqual([vars(record)["args"][0] for record in logs.records], ["started", "lease_busy", "stopped"])
        self.assertEqual(len({vars(record)["chat_ref"] for record in logs.records}), 1)
        self.assertNotIn("123456789", str(logs.output))
