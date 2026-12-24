import logging
import os
from types import SimpleNamespace

from echodhamma.services.notifier import Notifier


def test_notifier_formats_cloudflare_html_concisely():
    cf_html = """<!DOCTYPE html>
    <html><head><title>Attention Required! | Cloudflare</title></head>
    <body><h1>Sorry, you have been blocked</h1><p>Cloudflare Ray ID: abc123</p></body></html>"""
    resp = SimpleNamespace(headers={"Content-Type": "text/html; charset=UTF-8"}, text=cf_html)
    summary = Notifier._format_error_response(resp)
    assert "<html" not in summary.lower()
    assert "Cloudflare block" in summary
    assert "Attention Required! | Cloudflare" in summary


def test_notifier_truncates_long_plain_text():
    resp = SimpleNamespace(headers={"Content-Type": "text/plain"}, text="err " * 100)
    summary = Notifier._format_error_response(resp, max_len=200)
    assert len(summary) <= 200
    assert summary.endswith("...")


def test_health_check_filter():
    os.environ.setdefault("LISTENS_TRACKER_UMAMI_WEBSITE_ID", "test-id")
    from echodhamma.server import HealthCheckFilter

    filt = HealthCheckFilter()
    make_rec = lambda msg: logging.LogRecord("gunicorn.access", logging.INFO, "", 0, msg, (), None)

    assert filt.filter(make_rec('127.0.0.1 - - [22/Dec/2026:11:52:59 +0000] "GET /health HTTP/1.1" 200 16 "-" "curl/8.14.1"')) is False
    assert filt.filter(make_rec('127.0.0.1 - - [22/Dec/2026:11:52:59 +0000] "HEAD /health HTTP/1.1" 200 0')) is False
    assert filt.filter(make_rec('127.0.0.1 - - [22/Dec/2026:11:52:59 +0000] "GET /sync HTTP/1.1" 202 55')) is True
    assert filt.filter(make_rec('127.0.0.1 - - [22/Dec/2026:11:52:59 +0000] "POST /minio-event HTTP/1.1" 200 20')) is True


def test_sentry_before_send_drops_transient_upstream_errors():
    from echodhamma.services.ai_manager import (
        AIGenerationError,
        AIRateLimitError,
        AITimeoutError,
    )
    from echodhamma.utils.sentry_filter import sentry_before_send

    base_event = {"message": "test"}

    # Dropped (transient / out of our control)
    dropped_cases = [
        (AIGenerationError("503 UNAVAILABLE: experiencing high demand"), {}),
        (AIGenerationError("504 DEADLINE_EXCEEDED: Deadline expired"), {}),
        (AITimeoutError("The read operation timed out"), {}),
        (AIRateLimitError("429 RESOURCE_EXHAUSTED"), {}),
        (
            None,
            {
                "exception": {
                    "values": [
                        {
                            "type": "ServerError",
                            "value": "This model is currently experiencing high demand. Spikes in demand are usually temporary.",
                        }
                    ]
                }
            },
        ),
    ]
    for exc, event_override in dropped_cases:
        event = event_override or dict(base_event)
        hint = {"exc_info": (type(exc), exc, None)} if exc is not None else {}
        assert sentry_before_send(event, hint) is None, f"Should drop {exc or event}"

    # Kept (actionable errors)
    kept_cases = [
        RuntimeError("ERROR: [youtube] 2L67nzTpHiw: Requested format is not available"),
        RuntimeError("Sign in to confirm you’re not a bot."),
        AIGenerationError("403 PERMISSION_DENIED: invalid API key"),
        KeyError("missing_field"),
        ValueError("bad data"),
    ]
    for exc in kept_cases:
        event = dict(base_event)
        hint = {"exc_info": (type(exc), exc, None)}
        assert sentry_before_send(event, hint) is event, f"Should keep {exc}"
