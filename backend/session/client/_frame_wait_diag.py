"""Redacted diagnostic capture and BitMeUp portal-URL fast-fail helpers for `wait_frame_ready`."""

from __future__ import annotations

from collections.abc import Mapping
import logging
import threading

from backend.core.bounded_poll import SyncBudgetTimeoutError
from backend.core.redaction import redact_text
from backend.session.auth import SpaceInvasionAuthError
from backend.session.client._guards_diag import _extract_visible_text_preview, is_portal_redirect_url

_LOGGER = logging.getLogger(__name__)
_DIAG_LOCK = threading.Lock()
_LAST_FRAME_WAIT_DIAG: dict[int, dict[str, object]] = {}
_PORTAL_REDIRECT_MSG = "Browser redirected to BitMeUp portal/login while waiting for game frame."


def _bump_polls(diag: dict[str, object]) -> None:
    raw = diag.get("polls")
    diag["polls"] = (raw if isinstance(raw, int) and not isinstance(raw, bool) else 0) + 1


def _bounded_diag_str(val: object, *, limit: int = 180) -> str:
    return redact_text(str(val or ""))[:limit]


def clear_last_frame_wait_timeout_diag() -> None:
    """Clear any per-thread `wait_frame_ready` timeout diagnostic snapshot."""
    with _DIAG_LOCK:
        _LAST_FRAME_WAIT_DIAG.pop(threading.get_ident(), None)


def init_frame_wait_diag() -> dict[str, object]:
    """Reset per-thread timeout breadcrumb state and return a fresh per-wait diagnostic dict."""
    clear_last_frame_wait_timeout_diag()
    return {"recovered_timeout": False}


def consume_last_frame_wait_timeout_diag() -> dict[str, object] | None:
    """Return and clear the most recent redacted `wait_frame_ready` timeout diagnostic snapshot."""
    with _DIAG_LOCK:
        raw = _LAST_FRAME_WAIT_DIAG.pop(threading.get_ident(), None)
    return dict(raw) if isinstance(raw, Mapping) else None


def probe_frame_wait_ready(
    diag: dict[str, object],
    nav_token: str | None,
    cur_token: object,
    ready: object,
    href: str,
    allow_ok: bool,
    is_ready: bool,
) -> bool:
    """Fail fast on BitMeUp portal/logout URLs, record probe state, and return True when DOM read may proceed."""
    _bump_polls(diag)
    token_same = nav_token is not None and cur_token == nav_token
    diag["ready"] = str(ready or "")
    diag["token_same"] = bool(token_same)
    diag["allow_interactive"] = bool(allow_ok)
    if href:
        diag["last_href"] = href
    if not token_same and is_portal_redirect_url(href):
        diag["stage"] = "portal_redirect_url"
        _LOGGER.warning("frame_wait.portal_redirect ready=%s href=%r", diag["ready"], _bounded_diag_str(href))
        raise SpaceInvasionAuthError(_PORTAL_REDIRECT_MSG)
    if token_same or not is_ready:
        diag["stage"] = "token_unchanged" if token_same else "not_ready"
        return False
    diag["stage"] = "dom_probe"
    return True


def note_frame_wait_html_rejected(diag: dict[str, object], ok_use: bool, html: str) -> None:
    """Record why a completed/interactive DOM read did not satisfy the expected frame action."""
    diag["stage"] = "action_mismatch" if ok_use else "dom_unusable"
    diag["last_html"] = html


def note_frame_wait_nav_error(diag: dict[str, object], exc: BaseException, *, recovered: bool = False) -> None:
    """Record a Selenium navigation exception seen while polling `wait_frame_ready`."""
    _bump_polls(diag)
    diag["stage"] = "nav_exception"
    diag["exc_type"] = type(exc).__name__
    if recovered:
        diag["recovered_timeout"] = True


def record_and_log_frame_wait_timeout(
    frame_id: str,
    expected_action: str | None,
    *,
    diag: object = None,
) -> dict[str, object]:
    """Store redacted frame-wait timeout details for session breadcrumbs and log `frame_wait.timeout`."""
    src = diag if isinstance(diag, Mapping) else {}
    raw_html = src.get("last_html")
    html_str = raw_html if isinstance(raw_html, str) else ""
    preview_raw = _extract_visible_text_preview(html_str)[1] if html_str else ""
    raw_polls = src.get("polls")
    polls_val = int(raw_polls) if isinstance(raw_polls, (int, float)) and not isinstance(raw_polls, bool) else 0
    payload: dict[str, object] = {
        "frame_id": str(frame_id or ""),
        "expected_action": str(expected_action or "ready"),
        "stage": str(src.get("stage") or "no_probe"),
        "ready": str(src.get("ready") or ""),
        "token_same": bool(src.get("token_same", False)),
        "allow_interactive": bool(src.get("allow_interactive", False)),
        "recovered_timeout": bool(src.get("recovered_timeout", False)),
        "polls": polls_val,
        "html_len": len(html_str),
        "href": _bounded_diag_str(src.get("last_href")),
        "preview": _bounded_diag_str(preview_raw),
    }
    exc_type = str(src.get("exc_type") or "")
    if exc_type:
        payload["exc_type"] = exc_type
    with _DIAG_LOCK:
        _LAST_FRAME_WAIT_DIAG[threading.get_ident()] = dict(payload)
    _LOGGER.warning(
        "frame_wait.timeout frame=%s action=%s stage=%s ready=%s token_same=%s "
        "allow_i=%s polls=%s html_len=%s href=%r preview=%r exc=%s",
        payload["frame_id"],
        payload["expected_action"],
        payload["stage"],
        payload["ready"],
        payload["token_same"],
        payload["allow_interactive"],
        payload["polls"],
        payload["html_len"],
        payload["href"],
        payload["preview"],
        exc_type,
    )
    return payload


def build_frame_wait_timeout_error(
    frame_id: str,
    expected_action: str | None,
    *,
    sync_low: bool,
    diag: object = None,
) -> SpaceInvasionAuthError | SyncBudgetTimeoutError:
    """Record redacted timeout diagnostics and construct `SyncBudgetTimeoutError` or `SpaceInvasionAuthError`."""
    record_and_log_frame_wait_timeout(frame_id, expected_action, diag=diag)
    label = f"{frame_id} ({expected_action or 'ready'})"
    if sync_low:
        return SyncBudgetTimeoutError(f"Sync budget expired waiting for frame {label}.")
    return SpaceInvasionAuthError(f"Timed out waiting for frame {label}.")
