import logging
import re
import shutil
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from time import monotonic, time
from typing import cast
from uuid import uuid4

from django.core.cache import cache
from django.db import DatabaseError
from django_redis.cache import RedisCache
from django_redis.exceptions import ConnectionInterrupted
from redis.exceptions import RedisError

from apps.shared.utils.media_logging import log_media_fallback, media_log_filter
from petrovich.settings import BASE_DIR


ROOT = Path(BASE_DIR) / ".video-cache"
TTL = timedelta(days=14)
FREE_SPACE_RESERVE = 2 * 1024**3
REDIS_ERRORS = (RedisError, ConnectionInterrupted, OSError)
CACHE_ERRORS = (DatabaseError, TypeError, KeyError, ValueError, *REDIS_ERRORS)
logger = logging.getLogger("bot")


def log_video_cache(
    service: str, stage: str, result: str, *, started: float | None = None, lock_name: str | None = None
) -> None:
    # Correlate requests and competing workers without logging chat IDs, links or Redis keys.
    context = media_log_filter.get()
    trace = sha256(str(context).encode()).hexdigest()[:12] if context else "-"
    ref = sha256(lock_name.encode()).hexdigest()[:12] if lock_name else "-"
    logger.info(
        "video_cache service=%s result=%s stage=%s trace=%s lock=%s elapsed_ms=%s",
        service,
        result,
        stage,
        trace,
        ref,
        round((monotonic() - started) * 1000) if started is not None else "-",
        stacklevel=2,
    )


@dataclass(frozen=True)
class VideoKey:
    service: str
    video_id: str
    variant: str = ""

    @property
    def lock_name(self) -> str:
        name = f"media:lock:{self.service}:{self.video_id}"
        return f"{name}:{self.variant}" if self.variant else name


@contextmanager
def video_lock(key: VideoKey, *, stage: str = "download"):
    started = monotonic()
    log_video_cache(key.service, stage, "lock_wait", lock_name=key.lock_name)
    try:
        lock = cast(RedisCache, cache).lock(key.lock_name, timeout=300, blocking_timeout=30)
        if not lock.acquire():
            raise TimeoutError
    except REDIS_ERRORS as error:
        result = "lock_timeout" if isinstance(error, TimeoutError) else "lock_failed"
        log_video_cache(key.service, stage, result, started=started, lock_name=key.lock_name)
        fallback = "upload" if stage == "upload" else "network"
        log_media_fallback(key.service, "redis", fallback, "lock_failed", stage="cache", error=error)
        yield None
        return
    # Keep errors from the actual transfer outside the Redis exception handler.
    acquired = monotonic()
    try:
        log_video_cache(key.service, stage, "lock_acquired", started=started, lock_name=key.lock_name)
        yield lock
    finally:
        try:
            lock.release()
        except REDIS_ERRORS as error:
            log_video_cache(key.service, stage, "lock_release_failed", started=acquired, lock_name=key.lock_name)
            logger.warning("video_cache service=%s result=unlock_failed error=%s", key.service, type(error).__name__)
        else:
            log_video_cache(key.service, stage, "lock_released", started=acquired, lock_name=key.lock_name)


def cached_download[T](
    key: VideoKey,
    read: Callable[[], T | None],
    download: Callable[[], T],
    save: Callable[[T], None],
    *,
    stage: str = "download",
) -> T:
    """Only the lock owner may publish. Hits need neither a lock nor a network request to the source."""
    try:
        hit = read()
    except CACHE_ERRORS:
        # A file may disappear during replacement. Recheck under the lock
        # before treating it as corrupt or reporting a fallback.
        hit = None
    if hit is not None:
        log_video_cache(key.service, stage, "cache_hit")
        return hit
    log_video_cache(key.service, stage, "cache_miss")
    with video_lock(key, stage=stage) as lock:
        try:
            hit = read()
        except CACHE_ERRORS as error:
            log_media_fallback(key.service, "cache", "network", "read_failed", stage="cache", error=error)
            hit = None
        if hit is not None:
            log_video_cache(key.service, stage, "hit_after_wait")
            return hit
        started = monotonic()
        log_video_cache(key.service, stage, "fetch_start")
        try:
            result = download()
        except Exception:
            log_video_cache(key.service, stage, "fetch_failed", started=started)
            raise
        log_video_cache(key.service, stage, "fetch_done", started=started)
        try:
            if lock and lock.owned():
                save(result)
            else:
                log_video_cache(key.service, stage, "write_skipped")
        except CACHE_ERRORS as error:
            logger.warning("video_cache service=%s result=write_failed error=%s", key.service, type(error).__name__)
        return result


def resolve_video_link(key: VideoKey, resolve: Callable[[], tuple[str, str, str]]) -> tuple[str, str, str]:
    """Cache only the canonical, parameter-free target, never the sharing token."""
    name = f"media:redirect:{key.service}:{key.video_id}"

    def save(target: tuple[str, str, str]) -> None:
        if target[2] == "video":
            cache.set(name, target, timeout=int(TTL.total_seconds()))

    return cached_download(key, lambda: cache.get(name), resolve, save, stage="redirect")


@dataclass(frozen=True)
class VideoFiles:
    service: str
    filename: str

    @property
    def path(self) -> Path:
        if not re.fullmatch(r"[a-z_]+", self.service) or not re.fullmatch(r"[a-f0-9]{32}\.mp4", self.filename):
            raise ValueError("Invalid private cache path")
        return ROOT / self.service / self.filename

    def read(self, checksum: str) -> tuple[bytes, bytes | None]:
        path = self.path
        content = path.read_bytes()
        if sha256(content).hexdigest() != checksum:
            raise ValueError("Corrupt cached video")
        thumbnail = path.with_suffix(".jpg")
        cover = thumbnail.read_bytes() if thumbnail.is_file() else None
        log_video_cache(self.service, "disk", "hit")
        return content, cover

    def delete(self) -> None:
        for path in (self.path, self.path.with_suffix(".jpg")):
            try:
                path.unlink(missing_ok=True)
            except OSError as error:
                logger.warning(
                    "video_cache service=%s result=delete_failed error=%s", self.service, type(error).__name__
                )

    @staticmethod
    def delete_orphans(active: set[tuple[str, str]]) -> None:
        # A worker can die between writing a file and committing its database row.
        cutoff = time() - TTL.total_seconds()
        for path in ROOT.glob("*/*"):
            if not re.fullmatch(r"[a-f0-9]{32}\.(mp4|jpg)", path.name) or path.parent.is_symlink():
                continue
            if (path.parent.name, path.with_suffix(".mp4").name) in active:
                continue
            try:
                if path.stat().st_mtime <= cutoff:
                    path.unlink()
            except FileNotFoundError:
                continue
            except OSError as error:
                logger.warning("video_cache result=cleanup_failed error=%s", type(error).__name__)

    @classmethod
    @contextmanager
    def create(cls, service: str, content: bytes, thumbnail: bytes | None):
        # A fresh filename per generation makes a committed row the publication
        # point. A concurrent expiry or admin deletion cannot remove its replacement.
        files = cls(service, f"{uuid4().hex}.mp4")
        path = files.path
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if shutil.disk_usage(ROOT).free < FREE_SPACE_RESERVE + len(content) + len(thumbnail or b""):
            logger.warning("video_cache service=%s result=skipped reason=low_disk_space", service)
            yield None
            return
        try:
            path.write_bytes(content)
            if thumbnail:
                path.with_suffix(".jpg").write_bytes(thumbnail)
            if shutil.disk_usage(ROOT).free < FREE_SPACE_RESERVE:
                files.delete()
                yield None
                return
            yield files
        except BaseException:
            files.delete()
            raise
