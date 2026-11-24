"""Tiny stdlib incoming-webhook sender for out-of-band operator alerts (never raises, never logs URLs)."""

from __future__ import annotations

import http.client
import json
import re
from typing import Protocol, runtime_checkable
import urllib.error
from urllib.parse import urlparse
import urllib.request

from backend.core.env import get_env

VALID_ALERT_WEBHOOK_FORMATS: tuple[str, ...] = ("json", "ntfy")

_DEFAULT_TIMEOUT_S: float = 5.0
_HEADER_CTRL_RE = re.compile(r"[\r\n\x00-\x1f\x7f]+")

WEBHOOK_SEND_ERRORS: tuple[type[Exception], ...] = (
    urllib.error.URLError,
    http.client.HTTPException,
    OSError,
    TimeoutError,
    ValueError,
    RuntimeError,
    TypeError,
    UnicodeError,
)


@runtime_checkable
class _HttpResponseLike(Protocol):
    def getcode(self) -> int | None: ...

    def read(self, amt: int = -1) -> bytes: ...

    def __enter__(self) -> _HttpResponseLike: ...

    def __exit__(self, *exc_info: object) -> None: ...


class AlertWebhookOpener(Protocol):
    """Typed callable matching `urllib.request.urlopen(req, timeout=...)` for test injection."""

    def __call__(self, req: urllib.request.Request, *, timeout: float = 5.0) -> _HttpResponseLike: ...


def resolve_webhook_format(url: str, raw_format: str | None) -> str:
    """Resolve `json` vs `ntfy`: explicit format wins, unset auto-detects `ntfy.sh` / `ntfy.*`."""
    explicit = str(raw_format or "").strip().lower()
    if explicit in VALID_ALERT_WEBHOOK_FORMATS:
        return explicit
    clean_url = str(url or "").strip()
    if clean_url:
        try:
            host = (urlparse(clean_url).hostname or "").strip().lower()
        except ValueError:
            host = ""
        if host == "ntfy.sh" or host.startswith("ntfy."):
            return "ntfy"
    return "json"


def load_alert_webhook_config() -> tuple[str, str]:
    """Read webhook URL and effective format purely from process environment variables."""
    url = get_env("SPACEINVASION_ALERT_WEBHOOK_URL", "").strip()
    raw_fmt = get_env("SPACEINVASION_ALERT_WEBHOOK_FORMAT", "")
    return url, resolve_webhook_format(url, raw_fmt)


def is_valid_webhook_url(url: str) -> bool:
    """Return True when `url` is a clean single-line HTTP/HTTPS URL."""
    clean = str(url or "").strip()
    if not clean or any(ch.isspace() for ch in clean):
        return False
    try:
        parsed = urlparse(clean)
    except ValueError:
        return False
    return parsed.scheme.lower() in ("http", "https") and bool(parsed.netloc)


def _clean_header_value(raw: str, *, fallback: str) -> str:
    cleaned = _HEADER_CTRL_RE.sub(" ", str(raw or "")).strip()
    return cleaned or fallback


def build_webhook_request(
    url: str,
    *,
    fmt: str,
    message: str,
    title: str = "SpaceInvasion bot alert",
    priority: str = "urgent",
    tags: str = "warning",
) -> urllib.request.Request:
    """Build a `POST` `urllib.request.Request` for `json` or `ntfy` incoming webhooks."""
    clean_url = str(url or "").strip()
    if not is_valid_webhook_url(clean_url):
        raise ValueError("Invalid webhook URL")
    eff_fmt = fmt if fmt in VALID_ALERT_WEBHOOK_FORMATS else "json"
    if eff_fmt == "ntfy":
        body = str(message or "").encode("utf-8")
        headers = {
            "Content-Type": "text/plain; charset=utf-8",
            "Title": _clean_header_value(title, fallback="SpaceInvasion bot alert"),
            "Priority": _clean_header_value(priority, fallback="urgent"),
            "Tags": _clean_header_value(tags, fallback="warning"),
        }
    else:
        body = json.dumps({"text": str(message or "")}, ensure_ascii=False, allow_nan=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json; charset=utf-8",
        }
    return urllib.request.Request(clean_url, data=body, headers=headers, method="POST")


def _default_urlopen(req: urllib.request.Request, *, timeout: float) -> _HttpResponseLike:
    resp: _HttpResponseLike = urllib.request.urlopen(req, timeout=timeout)  # noqa: S310
    return resp


def send_webhook_sync(
    *,
    url: str,
    fmt: str,
    message: str,
    title: str = "SpaceInvasion bot alert",
    timeout: float = _DEFAULT_TIMEOUT_S,
    priority: str = "urgent",
    tags: str = "warning",
    opener: AlertWebhookOpener | None = None,
) -> tuple[bool, str | None]:
    """Send one webhook POST with a bounded timeout; never raises and returns `(ok, error_class)`."""
    eff_timeout = max(0.1, min(30.0, float(timeout) if timeout and timeout > 0 else _DEFAULT_TIMEOUT_S))
    try:
        req = build_webhook_request(
            url,
            fmt=fmt,
            message=message,
            title=title,
            priority=priority,
            tags=tags,
        )
        open_fn = opener if opener is not None else _default_urlopen
        with open_fn(req, timeout=eff_timeout) as resp:
            code = resp.getcode()
            resp.read(4096)
        if isinstance(code, int) and code >= 400:
            return False, "HTTPError"
        return True, None
    except WEBHOOK_SEND_ERRORS as exc:
        return False, type(exc).__name__


__all__ = [
    "AlertWebhookOpener",
    "VALID_ALERT_WEBHOOK_FORMATS",
    "WEBHOOK_SEND_ERRORS",
    "build_webhook_request",
    "is_valid_webhook_url",
    "load_alert_webhook_config",
    "resolve_webhook_format",
    "send_webhook_sync",
]
