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
