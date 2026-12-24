from typing import Any

_IGNORED_EXCEPTION_TYPES = frozenset(
    {
        "AIRateLimitError",
        "AITimeoutError",
        "ReadTimeout",
        "ConnectTimeout",
        "Timeout",
    }
)

_IGNORED_SUBSTRINGS = (
    # Gemini transient / capacity / rate-limit errors
    "503 unavailable",
    "experiencing high demand",
    "service unavailable",
    "504 deadline_exceeded",
    "deadline expired",
    "gateway timeout",
    "429 resource_exhausted",
    "ai rate limit reached",
    "the read operation timed out",
    "timed out",
    # YouTube transient rate-limit & inaccessible video errors
    "too many requests",
    "http error 429",
    "premieres in",
    "live event will begin",
    "private video",
    "video unavailable",
)


def is_transient_upstream_error(exc_or_msg: Any) -> bool:
    """
    Returns True for transient or externally-controlled upstream errors
    (Gemini 503/504/429/timeouts, YouTube bot checks/rate limits/private videos)
    that should not spam GlitchTip/Sentry.
    """
    if isinstance(exc_or_msg, BaseException):
        if type(exc_or_msg).__name__ in _IGNORED_EXCEPTION_TYPES:
            return True
        msg = str(exc_or_msg)
    else:
        msg = str(exc_or_msg or "")

    lower = msg.lower()
    return any(sub in lower for sub in _IGNORED_SUBSTRINGS)


def sentry_before_send(event: dict[str, Any], hint: dict[str, Any]) -> dict[str, Any] | None:
    """
    Sentry/GlitchTip before_send hook that drops non-actionable upstream errors
    while keeping all actionable bugs, auth failures, and format/DB/S3 errors.
    """
    exc_info = hint.get("exc_info") if hint else None
    if exc_info and len(exc_info) >= 2 and exc_info[1] is not None:
        if is_transient_upstream_error(exc_info[1]):
            return None

    for exc_val in (event.get("exception") or {}).get("values") or []:
        exc_type = exc_val.get("type") or ""
        exc_msg = exc_val.get("value") or ""
        if exc_type in _IGNORED_EXCEPTION_TYPES or is_transient_upstream_error(exc_msg):
            return None

    return event
