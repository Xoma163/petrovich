import hmac
import json
import os
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests
from django.test import SimpleTestCase

from apps.bot.views import GithubView
from apps.connectors.api.github.issue import GithubIssueAPI
from apps.connectors.api.handler import APIHandler
from apps.shared.exceptions import PWarning
from apps.shared.utils.fernet import Fernet


def response(status, data):
    result = Mock(status_code=status)
    result.json.return_value = data
    return result


def issue_data(author):
    return {
        "id": 1,
        "number": 1234,
        "user": {"login": author},
        "title": "Title",
        "body": "Body",
        "labels": [{"name": "Баг"}],
        "assignees": [{"login": GithubIssueAPI.REPO_OWNER}],
        "html_url": "https://github.com/example/repo/issues/1234",
        "created_at": "2026-12-29T00:00:00Z",
        "state_reason": None,
    }


class GithubAppTests(SimpleTestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(
            patch.dict(
                os.environ,
                GITHUB_APP_CLIENT_ID="test-client",
                GITHUB_APP_INSTALLATION_ID="123",
                GITHUB_APP_PRIVATE_KEY_PATH="test.pem",
                GITHUB_TOKEN="unused-personal-token",
            )
        )
        self.cache = self.enterContext(patch("apps.connectors.api.github.github.cache"))
        self.cache.get.return_value = None
        path = self.enterContext(patch("apps.connectors.api.github.github.Path"))
        path.return_value.expanduser.return_value.read_bytes.return_value = b"test-key"
        self.sign = self.enterContext(patch("apps.connectors.api.github.github.jwt.encode", return_value="test-jwt"))
        self.get = self.enterContext(patch("requests.get"))
        self.post = self.enterContext(patch("requests.post"))
        self.patch_request = self.enterContext(patch("requests.patch"))
        self.log = self.enterContext(patch.object(APIHandler, "_log"))
        self.issue = GithubIssueAPI(log_filter=None)

    def test_scoped_app_token_is_cached_encrypted_and_reused_for_creation(self):
        self.post.side_effect = [
            response(201, {"token": "installation-token"}),
            response(201, issue_data(self.issue.BOT_LOGIN)),
        ]
        self.get.return_value = response(200, [{"name": "Баг"}])
        self.issue.labels = self.issue.get_all_labels()
        self.sign.assert_called_once()
        self.assertEqual(self.sign.call_args.args[0]["iss"], "test-client")
        self.assertEqual(self.sign.call_args.kwargs["algorithm"], "RS256")
        exchange = self.post.call_args
        self.assertEqual(exchange.args[0], "https://api.github.com/app/installations/123/access_tokens")
        self.assertEqual(exchange.kwargs["headers"]["Authorization"], "Bearer test-jwt")
        self.assertEqual(exchange.kwargs["json"], {"repositories": ["petrovich"], "permissions": {"issues": "write"}})
        self.assertFalse(exchange.kwargs["allow_redirects"])
        self.assertEqual(self.cache.set.call_args.kwargs["timeout"], 3300)
        key, encrypted = self.cache.set.call_args.args
        self.assertEqual(Fernet.decrypt(encrypted), "installation-token")
        self.cache.get.return_value = encrypted
        self.issue.assignee = self.issue.REPO_OWNER
        self.issue.create_in_github()
        self.cache.get.assert_called_with(key)
        self.assertEqual(self.post.call_count, 2)
        create = self.post.call_args
        self.assertEqual(create.args[0], self.issue.ISSUES_URL)
        self.assertEqual(create.kwargs["headers"]["Authorization"], "Bearer installation-token")
        self.assertEqual(create.kwargs["json"]["assignees"], [self.issue.REPO_OWNER])
        self.assertEqual(create.kwargs["json"]["labels"], ["Баг"])
        self.assertEqual(self.issue.remote_url, "https://github.com/example/repo/issues/1234")
        self.log.assert_not_called()

    def test_issue_read_comment_and_close_use_installation_token(self):
        self.cache.get.return_value = Fernet.encrypt("cached")
        self.get.return_value = response(200, issue_data(self.issue.BOT_LOGIN))
        self.post.return_value = response(201, {})
        self.patch_request.return_value = response(200, {"state": "closed"})
        self.issue.number = "1234"
        self.issue.get_from_github()
        self.assertEqual(self.issue.assignee, self.issue.REPO_OWNER)
        self.issue.add_comment("Reply")
        self.issue.delete_in_github()
        url = f"{self.issue.ISSUES_URL}/1234"
        for request, target in ((self.get, url), (self.post, url + "/comments"), (self.patch_request, url)):
            request.assert_called_once()
            self.assertEqual(request.call_args.args[0], target)
            self.assertEqual(request.call_args.kwargs["headers"]["Authorization"], "Bearer cached")
        self.assertEqual(self.post.call_args.kwargs["json"], {"body": "Reply"})
        self.assertEqual(
            self.patch_request.call_args.kwargs["json"], {"state": "closed", "labels": ["Баг", "Не пофикшу"]}
        )
        self.sign.assert_not_called()

    def test_rejected_cached_token_is_replaced_once(self):
        self.cache.get.return_value = Fernet.encrypt("old")
        self.get.side_effect = [response(401, {}), response(200, [])]
        self.post.return_value = response(201, {"token": "new"})
        self.assertEqual(self.issue.get_all_labels(), [])
        self.cache.delete.assert_called_once_with(self.cache.get.call_args.args[0])
        self.assertEqual(self.get.call_args.kwargs["headers"]["Authorization"], "Bearer new")
        self.post.assert_called_once()

    def test_cache_outage_does_not_prevent_app_authentication(self):
        self.cache.get.side_effect = ConnectionError()
        self.cache.set.side_effect = ConnectionError()
        self.post.return_value = response(201, {"token": "uncached"})
        self.get.return_value = response(200, [])
        self.assertEqual(self.issue.get_all_labels(), [])
        self.assertEqual(self.get.call_args.kwargs["headers"]["Authorization"], "Bearer uncached")
        self.post.assert_called_once()

    def test_ambiguous_write_failure_is_not_replayed(self):
        self.cache.get.return_value = Fernet.encrypt("cached")
        for failure in (requests.Timeout(), response(403, {}), response(502, {})):
            with self.subTest(failure=failure):
                self.post.reset_mock()
                self.post.side_effect = [failure]
                with self.assertRaises(PWarning):
                    self.issue.create_in_github()
                self.post.assert_called_once()
                self.sign.assert_not_called()

    def test_no_personal_token_fallback_on_configuration_or_exchange_failure(self):
        with patch.dict(os.environ, GITHUB_APP_PRIVATE_KEY_PATH=""), self.assertRaises(PWarning):
            self.issue.create_in_github()
        self.post.assert_not_called()
        self.post.return_value = response(403, {"token": "not-a-token"})
        with self.assertRaises(PWarning):
            self.issue.create_in_github()
        self.post.assert_called_once()
        self.cache.set.assert_not_called()
        self.log.assert_not_called()

    @patch("apps.connectors.api.github.github.ImgBBAPI")
    def test_auth_failure_does_not_publish_screenshots(self, imgbb):
        self.post.return_value = response(403, {})
        with self.assertRaises(PWarning):
            self.issue.get_text_for_images_in_body([Mock()])
        imgbb.assert_not_called()


class GithubWebhookTests(SimpleTestCase):
    @patch.dict(os.environ, GITHUB_WEBHOOK_SECRET="test-secret")
    @patch.object(GithubView, "closed_issue")
    def test_webhook_checks_signature_and_repository_before_notification(self, closed):
        payload = {
            "repository": {"full_name": "Xoma163/petrovich"},
            "action": "closed",
            "issue": issue_data(GithubIssueAPI.BOT_LOGIN),
        }

        def signed(body):
            signature = "sha256=" + hmac.new(b"test-secret", body, "sha256").hexdigest()
            return SimpleNamespace(body=body, headers={"X-Hub-Signature-256": signature})

        body = json.dumps(payload).encode()
        view = GithubView()
        self.assertEqual(view.post(SimpleNamespace(body=body, headers={})).status_code, 403)
        modified = signed(body)
        modified.body += b" "
        self.assertEqual(view.post(modified).status_code, 403)
        self.assertEqual(view.post(signed(body.replace(b"Xoma163/petrovich", b"Xoma163/other"))).status_code, 403)
        closed.assert_not_called()
        self.assertEqual(view.post(signed(body)).status_code, 200)
        closed.assert_called_once()

    @patch.dict(os.environ, GITHUB_WEBHOOK_SECRET="")
    def test_only_owner_comments_on_bot_and_legacy_issues_are_forwarded(self):
        owner, bot = GithubIssueAPI.REPO_OWNER, GithubIssueAPI.BOT_LOGIN
        for author, commenter, expected in (
            (bot, owner, True),
            (owner, owner, True),
            (bot, bot, False),
            (bot, "other", False),
            ("other", owner, False),
        ):
            payload = {
                "repository": {"full_name": "Xoma163/petrovich"},
                "action": "created",
                "issue": issue_data(author),
                "comment": {"user": {"login": commenter}, "body": "Reply"},
            }
            with (
                self.subTest(author=author, commenter=commenter),
                patch.object(GithubView, "send_notify_to_user") as notify,
                patch.object(GithubIssueAPI, "_create_token") as create_token,
                patch("apps.connectors.api.github.github.cache") as cache,
            ):
                result = GithubView().post(SimpleNamespace(body=json.dumps(payload)))
                self.assertEqual(result.status_code, 200)
                self.assertEqual(notify.called, expected)
                cache.get.assert_not_called()
                create_token.assert_not_called()
