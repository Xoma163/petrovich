import json
from unittest.mock import Mock, patch

from django.test import SimpleTestCase

from apps.bot.core.bot.telegram.tg_bot import TgBot
from apps.bot.core.chat_actions import ChatActionEnum
from apps.bot.core.connectors.telegram.telegram import TelegramAPI, TelegramAPIRequestMode


class TelegramChatActionDiagnosticsTests(SimpleTestCase):
    @patch("apps.bot.core.connectors.telegram.request.requests.post")
    def test_actions_and_video_share_a_destination_and_trace_without_logging_request_contents(self, post):
        post.return_value.json.return_value = {"ok": True, "result": True}
        api = TelegramAPI("secret-token", TelegramAPIRequestMode.LOCAL_SERVER)
        other = TelegramAPI("secret-token", TelegramAPIRequestMode.LOCAL_SERVER)
        with self.assertLogs("bot", "DEBUG") as logs:
            api.send_chat_action(123456789, "upload_video")
            api.send_video(123456789, caption="private caption", video="private-file")
            other.send_chat_action(-987654321, "upload_video", message_thread_id=1234567)
            other.send_chat_action(-987654321, "upload_video", message_thread_id=7654321)
        action, video, group, topic = [vars(record)["msg"] for record in logs.records]
        self.assertEqual(action["action"], "sendChatAction")
        self.assertEqual(action["indicator"], "upload_video")
        self.assertEqual(action["peer_kind"], "private")
        self.assertEqual(action["topic_ref"], "-")
        self.assertGreaterEqual(action["elapsed_ms"], 0)
        self.assertEqual(action["tg_trace"], video["tg_trace"])
        self.assertEqual(action["chat_ref"], video["chat_ref"])
        self.assertNotEqual(action["tg_trace"], group["tg_trace"])
        self.assertNotEqual(action["chat_ref"], group["chat_ref"])
        self.assertEqual(group["peer_kind"], "group_or_channel")
        self.assertEqual(group["chat_ref"], topic["chat_ref"])
        self.assertNotEqual(group["topic_ref"], topic["topic_ref"])
        for value in ("secret-token", "private caption", "private-file", "123456789", "-987654321"):
            self.assertNotIn(value, str(logs.output))

    @patch("apps.bot.core.connectors.telegram.request.requests.post")
    def test_rejected_action_keeps_the_destination_and_telegram_error_code(self, post):
        post.return_value.json.return_value = {"ok": False, "error_code": 429, "description": "Too Many Requests"}
        api = TelegramAPI("secret-token", TelegramAPIRequestMode.TG_SERVER)
        with self.assertLogs("bot", "ERROR") as logs:
            api.send_chat_action(42, "upload_video")
        record = vars(logs.records[0])["msg"]
        self.assertEqual(record["response"]["error_code"], 429)
        self.assertEqual(record["indicator"], "upload_video")
        self.assertEqual(record["peer_kind"], "private")

    @patch("apps.bot.core.bot.telegram.tg_bot.threading.Thread")
    def test_background_request_failure_never_logs_the_exception_url(self, thread):
        bot = TgBot()
        bot.api_handler = TelegramAPI("secret-token", TelegramAPIRequestMode.LOCAL_SERVER)
        with patch.object(bot.api_handler, "send_chat_action", side_effect=TimeoutError("secret-token")):
            bot.set_chat_action(123456789, ChatActionEnum.UPLOAD_VIDEO)
            with self.assertLogs("bot", "WARNING") as logs:
                thread.call_args.kwargs["target"]()
        self.assertIn("request_failed error=TimeoutError", logs.output[0])
        self.assertNotIn("secret-token", logs.output[0])
        self.assertEqual(vars(logs.records[0])["tg_trace"], bot.api_handler.requests.trace)
        self.assertEqual(vars(logs.records[0])["peer_kind"], "private")


class TelegramAPIInlineQueryTestCase(SimpleTestCase):
    def test_answer_inline_query_sends_pagination_and_personal_cache_fields(self):
        api = TelegramAPI("token", TelegramAPIRequestMode.TG_SERVER)
        api.requests = Mock()
        api.requests.post.return_value.json.return_value = {"ok": True}
        results = [{"id": "1", "type": "video", "video_file_id": "file-id", "title": "Видео"}]

        response = api.answer_inline_query(
            "query-id",
            results,
            cache_time=0,
            next_offset="photos",
            is_personal=True,
        )

        method, params = api.requests.post.call_args.args
        self.assertEqual(method, "answerInlineQuery")
        self.assertEqual(params["inline_query_id"], "query-id")
        self.assertEqual(json.loads(params["results"]), results)
        self.assertEqual(params["next_offset"], "photos")
        self.assertIs(params["is_personal"], True)
        self.assertEqual(response, {"ok": True})
