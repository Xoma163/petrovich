from contextlib import suppress
from pathlib import Path
from time import time

import jwt
import requests
from cryptography.fernet import InvalidToken
from django.core.cache import cache
from django_redis.exceptions import ConnectionInterrupted
from redis.exceptions import RedisError

from apps.bot.core.messages.attachments.photo import PhotoAttachment
from apps.connectors.api.handler import API
from apps.connectors.api.imgdb import ImgBBAPI
from apps.shared.exceptions import PWarning
from apps.shared.utils.fernet import Fernet
from petrovich.settings import env


class GithubAPI(API):
    REPO_OWNER = "Xoma163"
    REPO_NAME = "petrovich"
    BOT_LOGIN = "petrovich-bot[bot]"

    BASE_API_URL = f"https://api.github.com/repos/{REPO_OWNER}/{REPO_NAME}"

    ISSUES_URL = f"{BASE_API_URL}/issues"
    LABELS_URL = f"{BASE_API_URL}/labels"
    HEADERS = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2026-03-10"}
    CACHE_ERRORS = (RedisError, ConnectionInterrupted, OSError)

    def _create_token(self, client_id: str, installation_id: str, key_path: str) -> str:
        now = int(time())
        try:
            app_jwt = jwt.encode(
                {"iss": client_id, "iat": now - 60, "exp": now + 540},
                Path(key_path).expanduser().read_bytes(),
                algorithm="RS256",
            )
            # The response contains a bearer token. Never pass it to APIHandler's response logger.
            response = self.requests.post(
                f"https://api.github.com/app/installations/{installation_id}/access_tokens",
                headers={**self.HEADERS, "Authorization": f"Bearer {app_jwt}"},
                json={"repositories": [self.REPO_NAME], "permissions": {"issues": "write"}},
                allow_redirects=False,
                log=False,
            )
            if response.status_code != 201:
                raise ValueError
            token = response.json()["token"]
            if not isinstance(token, str) or not token:
                raise ValueError
            return token
        except OSError, jwt.PyJWTError, ValueError, TypeError, KeyError:
            raise PWarning("Не удалось авторизоваться в GitHub от имени приложения") from None

    def _installation_token(self, *, refresh: bool = False) -> tuple[str, str]:
        # Webhook parsing also constructs GithubIssueAPI, but needs no outbound credentials.
        client_id = env.str("GITHUB_APP_CLIENT_ID", default="")
        installation_id = env.str("GITHUB_APP_INSTALLATION_ID", default="")
        key_path = env.str("GITHUB_APP_PRIVATE_KEY_PATH", default="")
        if not client_id or not installation_id.isdecimal() or not key_path:
            raise PWarning("Не настроена авторизация GitHub App")

        key = f"github:issues:{client_id}:{installation_id}:{self.REPO_NAME}"
        if not refresh:
            with suppress(*self.CACHE_ERRORS, InvalidToken):
                if cached := cache.get(key):
                    return key, Fernet.decrypt(cached)
        token = self._create_token(client_id, installation_id, key_path)
        with suppress(*self.CACHE_ERRORS):
            cache.set(key, Fernet.encrypt(token), timeout=55 * 60)
        return key, token

    def _request_json(self, method, url: str, warning: str, **kwargs):
        # Only a definitive authentication rejection is safe to retry for writes.
        for refresh in (False, True):
            key, token = self._installation_token(refresh=refresh)
            try:
                response = method(
                    url,
                    headers={**self.HEADERS, "Authorization": f"Bearer {token}"},
                    log=False,
                    allow_redirects=False,
                    **kwargs,
                )
                if response.status_code == 401:
                    with suppress(*self.CACHE_ERRORS):
                        cache.delete(key)
                    continue
                if 200 <= response.status_code < 300:
                    return response.json()
            except requests.RequestException, ValueError:
                raise PWarning(warning) from None
            raise PWarning(warning)
        raise PWarning("GitHub отклонил токен приложения")

    def get_text_for_images_in_body(self, images: list[PhotoAttachment], log_filter=None) -> str:
        # A report without tags may not have made a GitHub request yet.
        self._installation_token()
        result = []
        i_api = ImgBBAPI(log_filter=log_filter)
        for image in images:
            image_url = i_api.upload_image(image)
            result.append(f"![image]({image_url})")
        return "\n" + "\n".join(result)
