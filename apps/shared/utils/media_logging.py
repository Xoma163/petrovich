import logging
import re
from contextvars import ContextVar
from time import monotonic

from apps.shared.exceptions import PWarning


media_log_filter: ContextVar[dict | None] = ContextVar("media_log_filter", default=None)

_ERROR_MARKERS = {
    "timed out": "timeout",
    "requested format is not available": "format_unavailable",
    "no longer available": "media_unavailable",
    "certificate verify failed": "certificate_error",
    "sent an empty media response": "empty_media_response",
    "unable to extract universal data": "missing_rehydration_data",
    "unable to extract user id": "missing_user_id",
    "unable to extract": "extraction_failed",
    "rate-limit": "rate_limited",
    "too many requests": "rate_limited",
    "login required": "login_required",
    "log in": "login_required",
    "requires a subscription": "subscription_required",
    "unable to download webpage": "webpage_unavailable",
    "unable to download json": "json_unavailable",
    "failed to parse json": "invalid_json",
    "unsupported url": "unsupported_url",
    "bytes read": "truncated_response",
}


class InvalidMedia(PWarning):
    """Keep the internal validation code separate from the user-facing warning."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


def _failure_details(error: Exception | None, reason: str) -> tuple[str, str, str, str]:
    # yt-dlp wraps HTTP errors in ExtractorError.cause or DownloadError; the shared
    # downloader can wrap those again in PWarning. Never serialize their messages.
    cause: BaseException | None = error
    codes = []
    status = reason[5:] if re.fullmatch(r"http_[1-5]\d\d", reason) else "-"
    detail = "-"
    site = "-"
    for _ in range(5):
        if not isinstance(cause, BaseException):
            break
        codes.append(type(cause).__name__)
        trace = cause.__traceback__
        if trace:
            while trace.tb_next:
                trace = trace.tb_next
            site = f"{trace.tb_frame.f_code.co_name}:{trace.tb_lineno}"
        response = getattr(cause, "response", None)
        code = getattr(response, "status_code", None) or getattr(cause, "status", None)
        text = str(cause).lower()
        if isinstance(code, int) and 100 <= code <= 599:
            status = str(code)
        elif match := re.search(r"\bhttp (?:error )?([1-5]\d\d)\b", text):
            status = match[1]
        if isinstance(cause, TimeoutError) or "timeout" in codes[-1].lower():
            detail = "timeout"
        elif isinstance(cause, ConnectionError) or codes[-1] == "ConnectionError":
            detail = "connection_failed"
        else:
            detail = next((code for marker, code in _ERROR_MARKERS.items() if marker in text), detail)
        cause = cause.__cause__ or getattr(cause, "cause", None)
    if status != "-":
        detail = f"http_{status}"
    return ":".join(codes) or "-", detail, status, site


def log_media_fallback(
    service: str,
    source: str,
    target: str,
    reason: str,
    *,
    stage: str = "metadata",
    kind: str = "video",
    error: Exception | None = None,
    started: float | None = None,
    attempt: int = 1,
) -> None:
    """One event before each switch. Pass only fixed labels, never URLs, IDs or exception text."""
    if isinstance(error, InvalidMedia):
        reason = error.reason
    error_type, detail, status, site = _failure_details(error, reason)
    elapsed = round((monotonic() - started) * 1000) if started is not None else "-"
    logging.getLogger("bot").error(
        "media_fallback service=%s stage=%s source=%s target=%s kind=%s reason=%s "
        "error=%s detail=%s http_status=%s site=%s attempt=%d elapsed_ms=%s",
        service,
        stage,
        source,
        target,
        kind,
        reason,
        error_type,
        detail,
        status,
        site,
        attempt,
        elapsed,
        extra={"log_filter": media_log_filter.get()},
        stacklevel=2,
    )
