"""Pre-recovery provenance breadcrumbs captured when a live session check hits `SpaceInvasionAuthError`."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
import threading
import time
from typing import Protocol, TypeVar, cast
from weakref import WeakKeyDictionary

from backend.core.browser_restart import EVENT_SESSION_LOST
from backend.core.page_purpose import current_command_kind, current_requested_page
from backend.core.redaction import redact_text
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, bounded_api_str, safe_api_float
from backend.runtime.bridge._ledgers_plan_eval import record_runtime_event
from backend.session.auth import SpaceInvasionAuthError
from backend.session.client import clear_last_frame_wait_timeout_diag, consume_last_frame_wait_timeout_diag

_T = TypeVar("_T")
_PENDING_BREADCRUMB_MAX_AGE_SECONDS: float = 300.0
_BREADCRUMB_LOCK = threading.Lock()
_BREADCRUMB_BY_CTX: WeakKeyDictionary[BridgeContext, _SessionLossBreadcrumbRuntime] = WeakKeyDictionary()


class _DriverUrlProto(Protocol):
    current_url: object


class _ClientDriverProto(Protocol):
    @property
    def driver(self) -> _DriverUrlProto | None: ...


@dataclass
class _SessionLossBreadcrumbRuntime:
    last_error_url: str | None = None
    pending_breadcrumb: dict[str, object] | None = None
    pending_mono: float = 0.0
    event_emitted_for_episode: bool = False


def _rt(ctx: BridgeContext) -> _SessionLossBreadcrumbRuntime | None:
    with _BREADCRUMB_LOCK:
        try:
            state = _BREADCRUMB_BY_CTX.get(ctx)
            if state is None:
                state = _SessionLossBreadcrumbRuntime()
                _BREADCRUMB_BY_CTX[ctx] = state
            return state
        except TypeError:
            return None


def _clean_redacted_text(raw: object, *, limit: int) -> str | None:
    txt = redact_text(bounded_api_str(raw, default="").strip()).strip()
    return txt[:limit] if txt else None


def _idle_since_last_page_seconds(ctx: BridgeContext) -> float | None:
    try:
        idle = ctx.page_limiter.idle_since_last_view_seconds()
    except BRIDGE_RUNTIME_ERRORS:
        return None
    if isinstance(idle, (int, float)) and not isinstance(idle, bool):
        return round(max(0.0, float(idle)), 3)
    return None


def note_client_url_on_auth_error(ctx: BridgeContext, client: object | None) -> str | None:
    """Capture and redact the attached driver's current URL before client teardown on auth error."""
    if client is None:
        return None
    try:
        drv = cast("_ClientDriverProto", client).driver
        raw_url = drv.current_url if drv is not None else None
    except BRIDGE_RUNTIME_ERRORS:
        return None
    clean_url = _clean_redacted_text(raw_url, limit=256)
    if clean_url is None:
        return None
    ctx.last_url = clean_url
    rt = _rt(ctx)
    if rt is not None:
        with _BREADCRUMB_LOCK:
            rt.last_error_url = clean_url
    return clean_url


def run_with_auth_url_capture(
    ctx: BridgeContext,
    fn: Callable[[], _T],
    *,
    client_getter: Callable[[], object | None],
) -> _T:
    """Run `fn()` and capture the live client URL if `SpaceInvasionAuthError` escapes."""
    try:
        return fn()
    except SpaceInvasionAuthError:
        note_client_url_on_auth_error(ctx, client_getter())
        raise


@contextmanager
def auth_url_capture_scope(
    ctx: BridgeContext,
    client: object | None,
    *,
    clear_on_success: bool = False,
) -> Iterator[None]:
    """Capture attached client URL on `SpaceInvasionAuthError` before client teardown."""
    try:
        yield
    except SpaceInvasionAuthError:
        note_client_url_on_auth_error(ctx, client)
        raise
    else:
        if clear_on_success:
            clear_session_loss_breadcrumb_state(ctx)


def build_session_loss_breadcrumb(
    ctx: BridgeContext,
    *,
    exc: BaseException | None = None,
    now_ts: float | None = None,
    command_kind: str | None = None,
    requested_page: str | None = None,
    pre_recovery_url: str | None = None,
) -> dict[str, object]:
    """Assemble pre-recovery session-loss provenance without overwriting `ctx.browser_restart`."""
    eff_now = safe_api_float(now_ts, 0.0) if now_ts is not None else 0.0
    now = eff_now if eff_now > 0.0 else time.time()
    rt = _rt(ctx)
    captured_url: str | None = None
    if rt is not None:
        with _BREADCRUMB_LOCK:
            captured_url = rt.last_error_url
            rt.last_error_url = None
    cmd_kind = (
        bounded_api_str(command_kind if command_kind is not None else current_command_kind(), default="").strip()
        or None
    )
    req_page = _clean_redacted_text(
        requested_page if requested_page is not None else current_requested_page(), limit=96
    )
    try:
        ctx_last_url = ctx.last_url
    except AttributeError:
        ctx_last_url = None
    pre_url = _clean_redacted_text(
        pre_recovery_url if pre_recovery_url is not None else (captured_url or ctx_last_url), limit=256
    )
    err_summary = _clean_redacted_text(str(exc), limit=256) if exc is not None else None
    try:
        prev_login = safe_api_float(ctx.browser_restart.last_login_ts, 0.0)
    except AttributeError:
        prev_login = 0.0
    session_age_s = round(max(0.0, now - prev_login), 3) if prev_login > 0.0 and now >= prev_login else None
    out: dict[str, object] = {
        "command_kind": cmd_kind,
        "requested_page": req_page,
        "pre_recovery_url": pre_url,
        "error": err_summary,
        "session_age_seconds": session_age_s,
        "idle_since_last_page_seconds": _idle_since_last_page_seconds(ctx),
    }
    if exc is not None and "waiting for frame" in str(exc):
        ft_diag = consume_last_frame_wait_timeout_diag()
        if ft_diag is not None:
            out["frame_timeout_diag"] = ft_diag
    return out


def record_session_lost_breadcrumb(
    ctx: BridgeContext,
    *,
    exc: BaseException,
    source: str,
    now_ts: float | None = None,
    store_pending: bool = False,
    breadcrumb: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Persist one deduped `session_lost` breadcrumb event per loss episode (e.g. `GET /state` -> 503)."""
    try:
        bc_state = ctx.bot_control
        if bc_state.get("login_blocked") or bc_state.get("captcha_blocked"):
            return {}
    except AttributeError:
        pass
    eff_now = safe_api_float(now_ts, 0.0) if now_ts is not None else 0.0
    now = eff_now if eff_now > 0.0 else time.time()
    bc = dict(breadcrumb) if breadcrumb is not None else build_session_loss_breadcrumb(ctx, exc=exc, now_ts=now)
    rt = _rt(ctx)
    should_emit = True
    if rt is not None:
        should_emit = False
        with _BREADCRUMB_LOCK:
            if store_pending:
                rt.pending_breadcrumb = dict(bc)
                rt.pending_mono = time.monotonic()
            if not rt.event_emitted_for_episode:
                rt.event_emitted_for_episode = True
                should_emit = True
    if should_emit:
        cmd_txt = str(bc.get("command_kind") or source or "session")
        page_raw = bc.get("requested_page")
        page_txt = f" ({page_raw})" if isinstance(page_raw, str) and page_raw else ""
        err_txt = str(bc.get("error") or "session authentication lost")
        msg = redact_text(f"Session lost during {cmd_txt}{page_txt}: {err_txt}")
        record_runtime_event(ctx, EVENT_SESSION_LOST, source=source, message=msg, details=bc, ts=now)
    return bc


def handle_live_state_auth_loss(ctx: BridgeContext, exc: BaseException) -> None:
    """Record a `GET /state` auth-loss breadcrumb when not already nested under a command wrapper."""
    if current_command_kind() == "get_state":
        record_session_lost_breadcrumb(ctx, exc=exc, source="get_state", store_pending=True)


def consume_pending_session_loss_breadcrumb(
    ctx: BridgeContext,
    *,
    max_age_seconds: float = _PENDING_BREADCRUMB_MAX_AGE_SECONDS,
) -> dict[str, object] | None:
    """Return and clear any fresh pending `session_lost` breadcrumb captured before `ensure_session`."""
    rt = _rt(ctx)
    if rt is None:
        return None
    with _BREADCRUMB_LOCK:
        pending = rt.pending_breadcrumb
        captured_mono = rt.pending_mono
        rt.pending_breadcrumb = None
        rt.pending_mono = 0.0
        rt.last_error_url = None
    if pending is None:
        return None
    if captured_mono > 0.0 and (time.monotonic() - captured_mono) > max(0.0, float(max_age_seconds)):
        return None
    return dict(pending)


def clear_session_loss_breadcrumb_state(ctx: BridgeContext) -> None:
    """Reset transient URL, pending breadcrumb, and per-episode `session_lost` dedup latch."""
    clear_last_frame_wait_timeout_diag()
    rt = _rt(ctx)
    if rt is None:
        return
    with _BREADCRUMB_LOCK:
        rt.last_error_url = None
        rt.pending_breadcrumb = None
        rt.pending_mono = 0.0
        rt.event_emitted_for_episode = False


def apply_session_loss_breadcrumb_details(
    details: dict[str, object],
    breadcrumb: Mapping[str, object] | None,
) -> dict[str, object]:
    """Attach pre-recovery trigger provenance keys onto `session_relogin` or `browser_restart` details."""
    if not isinstance(breadcrumb, Mapping):
        return details
    details["trigger_command_kind"] = breadcrumb.get("command_kind")
    details["trigger_requested_page"] = breadcrumb.get("requested_page")
    details["pre_recovery_url"] = breadcrumb.get("pre_recovery_url")
    details["trigger_error"] = breadcrumb.get("error")
    details["trigger_session_age_seconds"] = breadcrumb.get("session_age_seconds")
    details["idle_since_last_page_seconds"] = breadcrumb.get("idle_since_last_page_seconds")
    frame_diag = breadcrumb.get("frame_timeout_diag")
    if isinstance(frame_diag, Mapping):
        details["frame_timeout_diag"] = dict(frame_diag)
    return details


__all__ = [
    "apply_session_loss_breadcrumb_details",
    "auth_url_capture_scope",
    "build_session_loss_breadcrumb",
    "clear_session_loss_breadcrumb_state",
    "consume_pending_session_loss_breadcrumb",
    "handle_live_state_auth_loss",
    "note_client_url_on_auth_error",
    "record_session_lost_breadcrumb",
    "run_with_auth_url_capture",
]
