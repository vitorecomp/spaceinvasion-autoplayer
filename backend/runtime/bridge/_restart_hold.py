"""Scheduled browser-restart priority-hold latching, timeout backoff, and HTTP 409 error type."""

from __future__ import annotations

from collections.abc import Mapping
import threading
import time

from backend.core.coercion import coerce_int
from backend.core.restart_priority import (
    BROWSER_RESTART_HOLD_COOLDOWN_SECONDS,
    BROWSER_RESTART_HOLD_MAX_SECONDS,
    RESTART_HOLD_ERROR_PREFIX,
    is_restart_hold_error_message,
)
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._ledgers_plan_eval import EVENT_BROWSER_RESTART, record_runtime_event

EVENT_BROWSER_RESTART_HOLD_TIMEOUT: str = "browser_restart_hold_timeout"
_HOLD_LOCK = threading.Lock()


class BrowserRestartHoldError(RuntimeError):
    """Raised when non-exempt browser admission is held for a due scheduled browser restart."""

    status_code: int = 409

    def __init__(
        self,
        message: str,
        *,
        command: str = "",
        status: Mapping[str, object] | None = None,
    ) -> None:
        super().__init__(message)
        self.command = str(command or "")
        self.status: dict[str, object] = dict(status) if isinstance(status, Mapping) else {}


def format_restart_hold_reason(status: Mapping[str, object], *, ctx: BridgeContext) -> str:
    """Build operator-facing explanation for why new non-P0 browser admission is held."""
    conds_raw = status.get("conditions")
    other_busy = bool(ctx.lock.locked() or ctx.inflight_browser_waiters > 0 or ctx.sweep_in_progress)
    if not other_busy and isinstance(conds_raw, Mapping):
        other_busy = not bool(conds_raw.get("no_browser_work_or_sweep", True))
    if other_busy:
        return (
            f"{RESTART_HOLD_ERROR_PREFIX}: waiting for current browser work to finish "
            "before admitting new non-P0 commands."
        )
    return f"{RESTART_HOLD_ERROR_PREFIX}: holding non-P0 browser admission until scheduled restart runs."


def clear_restart_priority_hold(ctx: BridgeContext, *, reset_cooldown: bool = True) -> None:
    """Clear latched priority-hold state once a restart begins or completes."""
    with _HOLD_LOCK:
        br = ctx.browser_restart
        br.priority_hold_active = False
        br.priority_hold_since_ts = 0.0
        if reset_cooldown:
            br.priority_hold_cooldown_until_ts = 0.0


def sync_restart_priority_hold(
    ctx: BridgeContext,
    status: Mapping[str, object],
    *,
    now_ts: float | None = None,
    latch_if_blocked: bool = True,
) -> tuple[bool, str | None]:
    """Synchronize latched priority-hold state with `status`, enforcing bounded hold timeout."""
    eff_now = time.time() if now_ts is None else float(now_ts)
    in_progress = bool(status.get("in_progress"))
    gap_eligible = bool(status.get("scheduled_gap_eligible"))
    conds_raw = status.get("conditions")
    browser_idle = bool(conds_raw.get("no_browser_work_or_sweep", True)) if isinstance(conds_raw, Mapping) else True
    blocked_by_browser = not browser_idle
    emit_timeout = False
    hold_started = 0.0
    other_waiters = max(0, coerce_int(ctx.inflight_browser_waiters, 0))
    with _HOLD_LOCK:
        br = ctx.browser_restart
        if in_progress or not gap_eligible:
            br.priority_hold_active = False
            br.priority_hold_since_ts = 0.0
            if in_progress:
                br.priority_hold_cooldown_until_ts = 0.0
            return False, None
        if br.priority_hold_cooldown_until_ts > eff_now:
            br.priority_hold_active = False
            br.priority_hold_since_ts = 0.0
            return False, None
        if not br.priority_hold_active:
            if not latch_if_blocked or not blocked_by_browser:
                return False, None
            br.priority_hold_active = True
            br.priority_hold_since_ts = eff_now
        elif br.priority_hold_since_ts <= 0.0 or br.priority_hold_since_ts > eff_now:
            br.priority_hold_since_ts = eff_now
        elif (eff_now - br.priority_hold_since_ts) > BROWSER_RESTART_HOLD_MAX_SECONDS:
            hold_started = br.priority_hold_since_ts
            br.priority_hold_active = False
            br.priority_hold_since_ts = 0.0
            br.priority_hold_cooldown_until_ts = eff_now + BROWSER_RESTART_HOLD_COOLDOWN_SECONDS
            emit_timeout = True
        active_now = not emit_timeout

    if emit_timeout:
        held_s = round(max(0.0, eff_now - hold_started), 1)
        record_runtime_event(
            ctx,
            EVENT_BROWSER_RESTART_HOLD_TIMEOUT,
            source=EVENT_BROWSER_RESTART,
            message=f"Released scheduled browser restart priority hold after {held_s:.1f}s without restart trigger.",
            details={
                "held_seconds": held_s,
                "cooldown_seconds": BROWSER_RESTART_HOLD_COOLDOWN_SECONDS,
                "other_waiters": other_waiters,
            },
            ts=eff_now,
        )
        return False, None

    if not active_now:
        return False, None
    return True, format_restart_hold_reason(status, ctx=ctx)


__all__ = [
    "BrowserRestartHoldError",
    "EVENT_BROWSER_RESTART_HOLD_TIMEOUT",
    "clear_restart_priority_hold",
    "format_restart_hold_reason",
    "is_restart_hold_error_message",
    "sync_restart_priority_hold",
]
