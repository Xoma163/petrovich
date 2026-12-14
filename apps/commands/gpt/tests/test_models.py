from unittest.mock import Mock, patch

from django.db import IntegrityError
from django.test import TestCase

from apps.commands.gpt.api.providers.chatgpt import ChatGPTAPI
from apps.commands.gpt.commands.chatgpt import ChatGPTCommand
from apps.commands.gpt.models import CompletionsModel, Provider
from apps.shared.exceptions import PError


class CompletionsModelDefaultTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.provider = Provider.objects.create(name="chatgpt")

    def create_model(self, name: str, *, is_default: bool) -> CompletionsModel:
        return CompletionsModel.objects.create(
            provider=self.provider,
            name=name,
            is_default=is_default,
            input_1m_token_cost=1,
            input_cached_1m_token_cost=1,
            output_1m_token_cost=1,
            web_search_1k_token_cost=1,
        )

    @patch.object(ChatGPTAPI, "do_request", return_value={"usage": {}})
    def test_key_check_follows_current_provider_default(self, request):
        command = ChatGPTCommand()
        command.provider_model = self.provider
        command.event = Mock(log_filter={})
        settings = Mock(completions_model=self.create_model("personal", is_default=False))

        for name in ("first-default", "new-default"):
            self.create_model(name, is_default=True)
            command._set_key(settings, "test-key")
            self.assertEqual(request.call_args.kwargs["json"]["model"], name)

    @patch.object(ChatGPTAPI, "do_request")
    def test_missing_default_does_not_check_or_save_key(self, request):
        command = ChatGPTCommand()
        command.provider_model = self.provider
        command.event = Mock(log_filter={})
        settings = Mock()

        with self.assertRaisesMessage(PError, command.NO_DEFAULT_MODEL_ERROR_MSG):
            command._set_key(settings, "test-key")

        request.assert_not_called()
        settings.set_key.assert_not_called()
        settings.save.assert_not_called()

    def test_adding_default_model_clears_previous_default(self):
        previous_default = self.create_model("previous", is_default=True)

        new_default = self.create_model("new", is_default=True)

        previous_default.refresh_from_db()
        self.assertFalse(previous_default.is_default)
        self.assertTrue(new_default.is_default)

    def test_updating_model_to_default_clears_previous_default(self):
        previous_default = self.create_model("previous", is_default=True)
        new_default = self.create_model("new", is_default=False)

        new_default.is_default = True
        new_default.save()

        previous_default.refresh_from_db()
        new_default.refresh_from_db()
        self.assertFalse(previous_default.is_default)
        self.assertTrue(new_default.is_default)

    def test_failed_new_default_save_restores_previous_default(self):
        previous_default = self.create_model("duplicate", is_default=True)
        new_default = self.create_model("new", is_default=False)
        new_default.name = "duplicate"
        new_default.is_default = True

        with self.assertRaises(IntegrityError):
            new_default.save()

        previous_default.refresh_from_db()
        self.assertTrue(previous_default.is_default)
