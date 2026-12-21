import logging
import threading
from typing import cast

from django.core.cache import cache
from django_redis.cache import RedisCache
from django_redis.exceptions import ConnectionInterrupted
from redis.exceptions import LockError, RedisError
from redis.lock import Lock

from apps.bot.core.chat_actions import ChatActionEnum, chat_target


logger = logging.getLogger("bot")
REDIS_ERRORS = (RedisError, ConnectionInterrupted, OSError)


class ChatActionSender:
    REFRESH_SECONDS = 4
    LEASE_SECONDS = 15

    def __init__(
        self, bot, chat_action: ChatActionEnum, peer_id, message_thread_id: int | None = None, send_chat_action=True
    ):
        self.bot = bot
        self.chat_action: ChatActionEnum = chat_action
        self.peer_id = peer_id
        self.message_thread_id = message_thread_id
        self.send_chat_action: bool = send_chat_action
        self._owner: tuple[Lock, threading.Event] | None = None

    def __enter__(self):
        self.set_chat_action_thread()

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.stop_chat_action_thread()

    def _log_action(self, result: str, error: Exception | None = None):
        if self.chat_action != ChatActionEnum.UPLOAD_VIDEO and error is None:
            return
        logger.log(
            logging.WARNING if error else logging.DEBUG,
            "chat_action result=%s indicator=%s error=%s",
            result,
            self.chat_action,
            type(error).__name__ if error else "-",
            extra=chat_target(self.peer_id, self.message_thread_id),
        )

    def set_chat_action_thread(self):
        if not self.send_chat_action or not self.peer_id or not self.chat_action or self._owner is not None:
            return
        try:
            # Only this instance shares its token with its own refresh thread.
            lock = cast(RedisCache, cache).lock(
                self.__get_key(), timeout=self.LEASE_SECONDS, blocking=False, thread_local=False
            )
            if not lock.acquire():
                self._log_action("lease_busy")
                return
        except REDIS_ERRORS as error:
            self._log_action("acquire_failed", error)
            return

        self._owner = (lock, threading.Event())
        try:
            self._log_action("started")
            threading.Thread(target=self._set_chat_action_thread, args=self._owner).start()
        except RuntimeError:
            self.stop_chat_action_thread()
            raise

    def stop_chat_action_thread(self):
        if self._owner is None:
            return
        lock, stopped = self._owner
        self._owner = None
        stopped.set()
        try:
            lock.release()
        except LockError:
            # The lease expired. Another sender may already own this chat.
            self._log_action("lease_expired")
        except REDIS_ERRORS as error:
            self._log_action("release_failed", error)
        else:
            self._log_action("stopped")

    def _set_chat_action_thread(self, lock: Lock, stopped: threading.Event):
        while not stopped.is_set():
            self.bot.set_chat_action(self.peer_id, self.chat_action, self.message_thread_id)
            if stopped.wait(self.REFRESH_SECONDS):
                return
            try:
                lock.reacquire()
            except LockError:
                if not stopped.is_set():
                    self._log_action("lease_lost")
                return
            except REDIS_ERRORS as error:
                self._log_action("refresh_failed", error)
                return

    def __get_key(self):
        return f"chat_action_{self.peer_id}"
