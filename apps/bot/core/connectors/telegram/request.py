import logging
from time import monotonic
from uuid import uuid4

import requests
from requests import Response

from apps.bot.core.chat_actions import TG_CHAT_ACTIONS, chat_target
from apps.shared.utils.cache import MessagesCache
from petrovich.settings import env


class Request:
    API_TELEGRAM_URL = "api.telegram.org"
    PREFIX = "https"

    LOG_IGNORE_ACTIONS: list[str] = ["getUpdates"]

    LOG_WARNING_ERRORS = [
        "Forbidden: bot was blocked by the user",
        "Bad Request: message to edit not found",
        "Bad Request: message can't be deleted",
        "Bad Request: message can't be deleted for everyone",
    ]

    def __init__(self, token, log_filter=None):
        self.token = token
        self.logger = logging.getLogger("bot")
        self.log_filter = log_filter
        self.trace = uuid4().hex[:12]

    def get(self, action, params=None, **kwargs) -> Response:
        return self._do(action, "get", params, **kwargs)

    def post(self, action, params=None, **kwargs) -> Response:
        return self._do(action, "post", params, **kwargs)

    def _do(self, action, method="get", params=None, **kwargs) -> Response:
        url = f"{self.PREFIX}://{self.API_TELEGRAM_URL}/bot{self.token}/{action}"
        started = monotonic()
        r = getattr(requests, method)(url, params, **kwargs)
        r_json = r.json()
        self._log(r_json, action, params, started)
        self._cache(r_json)
        return r

    def _log(self, response: dict, action, params, started: float):
        if action in self.LOG_IGNORE_ACTIONS:
            return

        if response["ok"]:
            level = "debug"
        elif response["description"] in self.LOG_WARNING_ERRORS:
            level = "warning"
        else:
            level = "error"

        log_data = {"response": response, "action": action}
        if action in ("sendChatAction", "sendVideo") and params:
            log_data.update(chat_target(params["chat_id"], params.get("message_thread_id")))
            log_data["tg_trace"] = self.trace
            log_data["elapsed_ms"] = round((monotonic() - started) * 1000)
            if action == "sendChatAction":
                indicator = params.get("action")
                log_data["indicator"] = indicator if indicator in TG_CHAT_ACTIONS.values() else "unknown"
        if self.log_filter:
            log_data.update({"log_filter": self.log_filter})
        getattr(self.logger, level)(log_data)

    @staticmethod
    def _cache(response: dict):
        if not response["ok"]:
            return

        message = response["result"]
        if not isinstance(message, dict):
            return
        if "chat" not in message:
            return
        peer_id = message["chat"]["id"]
        message_id = message["message_id"]

        mc = MessagesCache(peer_id)
        mc.add_message(message_id, message)


class RequestLocal(Request):
    API_TELEGRAM_URL = env.str("API_TELEGRAM_URL")
    PREFIX = "http"
