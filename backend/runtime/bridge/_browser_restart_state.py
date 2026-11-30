"""State hydration, serialization, and telemetry bookkeeping for browser container restarts."""

from __future__ import annotations

from collections.abc import Mapping
import logging
import time
from typing import Protocol

from backend.core.browser_restart import RESULT_FAILED, RESULT_RELAUNCHED_OLD_ENTRYPOINT, RESULT_RESTARTED
from backend.core.redaction import redact_text
from backend.runtime.bridge._browser_restart_status import build_browser_restart_status
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import (
    BRIDGE_RUNTIME_ERRORS,
    bounded_api_str,
    safe_api_float,
    safe_api_int,
    sanitize_json_dict,
)
from backend.runtime.bridge._ledgers_plan_eval import EVENT_BROWSER_RESTART, record_runtime_event
from backend.runtime.bridge._session_loss_breadcrumb import (
    apply_session_loss_breadcrumb_details,
    clear_session_loss_breadcrumb_state,
)
from backend.runtime.bridge._session_relogin import (
    extract_login_flags,
    hydrate_login_history_from_events,
    record_session_relogin_failure,
    record_session_relogin_outcome,
)
from backend.runtime.bridge.universe_guard import UniverseMismatchError
from backend.session.auth import AntiBotChallengeError

_LOGGER = logging.getLogger(__name__)


class _RestartLifecycle(Protocol):
    def persist_runtime_state(self) -> None: ...
    def record_antibot_pause(self, exc: BaseException) -> None: ...
    def record_login_pause(self, exc: BaseException) -> None: ...


def note_standing_save_launched(ctx: BridgeContext, *, ts: float | None = None) -> None:
    """Record timestamp of an executed P1 standing starbase save launch for post-save restart timing."""
    eff_ts = safe_api_float(ts, 0.0) if ts is not None else time.time()
    if eff_ts > 0.0:
        ctx.browser_restart.last_standing_save_launch_ts = eff_ts


def _hydrate_from_latest_event(ctx: BridgeContext) -> None:
    if ctx.db is None:
        return
    try:
        ev = ctx.db.get_latest_runtime_event(kinds=(EVENT_BROWSER_RESTART,))
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.debug("Failed loading latest browser_restart runtime_event", exc_info=True)
        return
    if not isinstance(ev, Mapping):
        return
    ev_ts = safe_api_float(ev.get("ts"), 0.0)
    if ev_ts <= 0.0:
        return
    br = ctx.browser_restart
    details_raw = ev.get("details")
    details = details_raw if isinstance(details_raw, Mapping) else {}
    res_s = bounded_api_str(details.get("result") or "", default="").strip()
    br.last_attempt_ts = max(br.last_attempt_ts, ev_ts)
    br.timer_anchor_ts = max(br.timer_anchor_ts, ev_ts)
    br.last_reason = bounded_api_str(details.get("reason") or ev.get("source") or "", default="")[:64]
    if res_s:
        br.last_result = res_s[:128]
    if res_s in (RESULT_RESTARTED, RESULT_RELAUNCHED_OLD_ENTRYPOINT):
        br.last_restart_ts = max(br.last_restart_ts, ev_ts)
    el = details.get("elapsed_seconds")
    if isinstance(el, (int, float)) and not isinstance(el, bool):
        br.last_elapsed_seconds = round(max(0.0, float(el)), 2)
    br.last_pages_loaded = max(0, safe_api_int(details.get("pages_loaded"), 0))


def hydrate_browser_restart_state(ctx: BridgeContext, rt: Mapping[str, object]) -> None:
    """Hydrate persisted browser-restart schedule anchor, login age history, and standing-save ts."""
    br = ctx.browser_restart
    anchor_w = safe_api_float(rt.get("browser_restart_timer_anchor_ts", 0.0), 0.0)
    if anchor_w > 0.0:
        br.timer_anchor_ts = anchor_w
    last_w = safe_api_float(rt.get("browser_restart_last_ts", 0.0), 0.0)
    if last_w > 0.0:
        br.last_restart_ts = last_w
    attempt_w = safe_api_float(rt.get("browser_restart_last_attempt_ts", 0.0), 0.0)
    if attempt_w > 0.0:
        br.last_attempt_ts = attempt_w
    login_w = safe_api_float(rt.get("browser_restart_last_login_ts", 0.0), 0.0)
    if login_w > 0.0:
        br.last_login_ts = login_w
    res_s = rt.get("browser_restart_last_result")
    if isinstance(res_s, str) and res_s.strip():
        br.last_result = bounded_api_str(res_s, default="")[:128]
    rsn_s = rt.get("browser_restart_last_reason")
    if isinstance(rsn_s, str) and rsn_s.strip():
        br.last_reason = bounded_api_str(rsn_s, default="")[:64]
    raw_el = rt.get("browser_restart_last_elapsed_seconds")
    if isinstance(raw_el, (int, float)) and not isinstance(raw_el, bool) and float(raw_el) >= 0.0:
        br.last_elapsed_seconds = round(float(raw_el), 2)
    br.last_pages_loaded = max(0, safe_api_int(rt.get("browser_restart_last_pages_loaded", 0), 0))
    err_s = rt.get("browser_restart_last_error")
    if isinstance(err_s, str) and err_s.strip():
        br.last_error = bounded_api_str(err_s, default="")[:256]
    boot_s = rt.get("browser_restart_last_boot_id")
    if isinstance(boot_s, str) and boot_s.strip():
        br.hydrated_boot_id = bounded_api_str(boot_s, default="")[:128]
        br.last_known_boot_id = br.last_known_boot_id or br.hydrated_boot_id
    save_w = safe_api_float(rt.get("last_standing_save_launch_ts", 0.0), 0.0)
    if save_w > 0.0:
        br.last_standing_save_launch_ts = save_w
    if br.last_attempt_ts <= 0.0:
        _hydrate_from_latest_event(ctx)
    if br.last_login_ts <= 0.0:
        hydrate_login_history_from_events(ctx)


def serialize_browser_restart_payload(ctx: BridgeContext) -> dict[str, object]:
    """Serialize persisted browser-restart bookkeeping fields into `runtime_state`."""
    br = ctx.browser_restart
    save_ts = br.last_standing_save_launch_ts
    return {
        "browser_restart_timer_anchor_ts": round(br.timer_anchor_ts, 3) if br.timer_anchor_ts > 0.0 else 0.0,
        "browser_restart_last_ts": round(br.last_restart_ts, 3) if br.last_restart_ts > 0.0 else 0.0,
        "browser_restart_last_attempt_ts": round(br.last_attempt_ts, 3) if br.last_attempt_ts > 0.0 else 0.0,
        "browser_restart_last_login_ts": round(br.last_login_ts, 3) if br.last_login_ts > 0.0 else 0.0,
        "browser_restart_last_result": str(br.last_result or "")[:128],
        "browser_restart_last_reason": str(br.last_reason or "")[:64],
        "browser_restart_last_elapsed_seconds": br.last_elapsed_seconds,
        "browser_restart_last_pages_loaded": max(0, int(br.last_pages_loaded)),
        "browser_restart_last_error": str(br.last_error or "")[:256],
        "browser_restart_last_boot_id": str(br.last_known_boot_id or "")[:128],
        "last_standing_save_launch_ts": round(save_ts, 3) if save_ts > 0.0 else 0.0,
    }


def record_restart_outcome(
    ctx: BridgeContext,
    lifecycle: _RestartLifecycle,
    *,
    attempt_ts: float,
    reason: str,
    elapsed_s: float,
    pages_loaded: int,
    result: str,
    message: str,
    err_msg: str = "",
    fresh_login: bool = False,
    login_seconds: float | None = None,
    breadcrumb: Mapping[str, object] | None = None,
) -> None:
    """Persist outcome fields on `ctx.browser_restart`, emit a `runtime_events` row, and flush state."""
    br = ctx.browser_restart
    br.last_attempt_ts = attempt_ts
    br.timer_anchor_ts = attempt_ts
    br.last_result = result
    br.last_reason = reason
    br.last_elapsed_seconds = round(max(0.0, elapsed_s), 2)
    br.last_pages_loaded = max(0, int(pages_loaded))
    br.last_error = err_msg[:256]
    if result in (RESULT_RESTARTED, RESULT_RELAUNCHED_OLD_ENTRYPOINT):
        br.last_restart_ts = attempt_ts
        br.last_login_ts = attempt_ts
        br.last_error = ""
    eff_login_s = round(max(0.0, float(login_seconds)), 3) if login_seconds is not None else None
    details: dict[str, object] = {
        "reason": reason,
        "elapsed_seconds": br.last_elapsed_seconds,
        "pages_loaded": br.last_pages_loaded,
        "result": result,
        "fresh_login": bool(fresh_login),
        "login_seconds": eff_login_s,
    }
    if err_msg:
        details["error"] = redact_text(err_msg)[:256]
    apply_session_loss_breadcrumb_details(details, breadcrumb)
    record_runtime_event(
        ctx,
        EVENT_BROWSER_RESTART,
        source=reason,
        message=redact_text(message),
        details=details,
        ts=attempt_ts,
    )
    clear_session_loss_breadcrumb_state(ctx)
    lifecycle.persist_runtime_state()


def handle_restart_failure(
    ctx: BridgeContext,
    lifecycle: _RestartLifecycle,
    *,
    exc: BaseException,
    reason: str,
    elapsed_s: float,
    pages_loaded: int,
    now_ts: float,
    fresh_login: bool = False,
    login_seconds: float | None = None,
    breadcrumb: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Latch anti-bot/login gates cleanly after restart failure without retrying."""
    err_clean = bounded_api_str(redact_text(str(exc)), default="browser restart failed")
    msg = f"Browser restart fresh login failed: {err_clean}" if fresh_login else f"Browser restart failed: {err_clean}"
    record_restart_outcome(
        ctx,
        lifecycle,
        attempt_ts=now_ts,
        reason=reason,
        elapsed_s=elapsed_s,
        pages_loaded=max(0, pages_loaded),
        result=RESULT_FAILED,
        message=msg,
        err_msg=err_clean,
        fresh_login=fresh_login,
        login_seconds=login_seconds,
        breadcrumb=breadcrumb,
    )
    if isinstance(exc, AntiBotChallengeError):
        lifecycle.record_antibot_pause(exc)
    elif not isinstance(exc, UniverseMismatchError):
        lifecycle.record_login_pause(exc)
    ctx.invalidate_dashboard_cache()
    status = build_browser_restart_status(ctx, reason=reason, mem_only=False, now_ts=now_ts)
    return sanitize_json_dict(
        {
            "ok": False,
            "command": "restart_browser",
            "dry_run": False,
            "executed": False,
            "started": True,
            "in_progress": False,
            "container_restarted": False,
            "result": RESULT_FAILED,
            "elapsed_seconds": round(max(0.0, elapsed_s), 2),
            "pages_loaded": max(0, pages_loaded),
            "fresh_login": bool(fresh_login),
            "login_seconds": round(max(0.0, float(login_seconds)), 3) if login_seconds is not None else None,
            "error": err_clean,
            "message": msg,
            "browser_restart": status,
            **status,
        }
    )


def record_restart_success(
    ctx: BridgeContext,
    lifecycle: _RestartLifecycle,
    *,
    reason: str,
    elapsed_s: float,
    pages_loaded: int,
    container_restarted: bool,
    end_ts: float,
    fresh_login: bool = False,
    login_seconds: float | None = None,
) -> dict[str, object]:
    """Record container vs old-entrypoint restart success into PostgreSQL and build response."""
    result_str = RESULT_RESTARTED if container_restarted else RESULT_RELAUNCHED_OLD_ENTRYPOINT
    if fresh_login:
        msg = (
            f"Browser container restarted with fresh login and game session verified ({pages_loaded} page(s), {elapsed_s:.1f}s)."
            if container_restarted
            else f"Chromium relaunched cleanly with fresh login in existing container ({pages_loaded} page(s), {elapsed_s:.1f}s)."
        )
    else:
        msg = (
            f"Browser container restarted and game session verified ({pages_loaded} page(s), {elapsed_s:.1f}s)."
            if container_restarted
            else f"Chromium relaunched cleanly in existing container ({pages_loaded} page(s), {elapsed_s:.1f}s)."
        )
    eff_login_s = round(max(0.0, float(login_seconds)), 3) if login_seconds is not None else None
    record_restart_outcome(
        ctx,
        lifecycle,
        attempt_ts=end_ts,
        reason=reason,
        elapsed_s=elapsed_s,
        pages_loaded=pages_loaded,
        result=result_str,
        message=msg,
        fresh_login=fresh_login,
        login_seconds=eff_login_s,
    )
    ctx.invalidate_dashboard_cache()
    status = build_browser_restart_status(ctx, reason=reason, mem_only=False, now_ts=end_ts)
    return sanitize_json_dict(
        {
            "ok": True,
            "command": "restart_browser",
            "dry_run": False,
            "executed": True,
            "started": True,
            "in_progress": False,
            "container_restarted": container_restarted,
            "result": result_str,
            "elapsed_seconds": round(elapsed_s, 2),
            "pages_loaded": pages_loaded,
            "fresh_login": bool(fresh_login),
            "login_seconds": eff_login_s,
            "message": msg,
            "browser_restart": status,
            **status,
        }
    )


def record_fresh_recovery_outcome(
    ctx: BridgeContext,
    lifecycle: _RestartLifecycle,
    *,
    is_container_restart: bool,
    reason: str,
    end_ts: float,
    elapsed_s: float,
    pages_loaded: int,
    login_seconds: float,
    login_meta: Mapping[str, object],
    breadcrumb: Mapping[str, object] | None,
) -> None:
    """Record either container-restart or unchanged-boot session-relogin success."""
    if is_container_restart:
        msg = f"Browser container self-restarted with fresh login and game session verified ({pages_loaded} page(s), {elapsed_s:.1f}s)."
        record_restart_outcome(
            ctx,
            lifecycle,
            attempt_ts=end_ts,
            reason=reason,
            elapsed_s=elapsed_s,
            pages_loaded=pages_loaded,
            result=RESULT_RESTARTED,
            message=msg,
            fresh_login=True,
            login_seconds=login_seconds,
            breadcrumb=breadcrumb,
        )
        ctx.invalidate_dashboard_cache()
        return
    form_sub, portal_reused = extract_login_flags(login_meta)
    record_session_relogin_outcome(
        ctx,
        lifecycle,
        attempt_ts=end_ts,
        elapsed_s=elapsed_s,
        pages_loaded=pages_loaded,
        login_seconds=login_seconds,
        form_submitted=form_sub,
        portal_session_reused=portal_reused,
        breadcrumb=breadcrumb,
    )


def record_fresh_recovery_failure(
    ctx: BridgeContext,
    lifecycle: _RestartLifecycle,
    *,
    is_container_restart: bool,
    exc: BaseException,
    reason: str,
    elapsed_s: float,
    pages_loaded: int,
    end_ts: float,
    breadcrumb: Mapping[str, object] | None,
) -> None:
    """Record either container-restart or unchanged-boot session-relogin failure."""
    if is_container_restart:
        handle_restart_failure(
            ctx,
            lifecycle,
            exc=exc,
            reason=reason,
            elapsed_s=elapsed_s,
            pages_loaded=pages_loaded,
            now_ts=end_ts,
            fresh_login=True,
            login_seconds=None,
            breadcrumb=breadcrumb,
        )
        return
    record_session_relogin_failure(
        ctx, lifecycle, exc=exc, elapsed_s=elapsed_s, pages_loaded=pages_loaded, now_ts=end_ts, breadcrumb=breadcrumb
    )


__all__ = [
    "handle_restart_failure",
    "hydrate_browser_restart_state",
    "note_standing_save_launched",
    "record_fresh_recovery_failure",
    "record_fresh_recovery_outcome",
    "record_restart_outcome",
    "record_restart_success",
    "serialize_browser_restart_payload",
]
