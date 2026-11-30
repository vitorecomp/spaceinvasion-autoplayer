"""Bridge hold management for Case (a) operator-at-wheel and Case (b) failed planet switches."""

from __future__ import annotations

from collections.abc import Mapping
import time

from backend.core.coords import normalize_coords
from backend.core.model import GameState
from backend.core.planet_switch_hold import (
    MISMATCH_CASE_SWITCH_FAILED,
    PLANET_SWITCH_BLOCKED_HOLD_KIND,
    PLANET_SWITCH_HOLD_SECONDS,
    format_planet_switch_blocked_message,
)
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import safe_api_float, safe_api_int
from backend.runtime.bridge._planet_switch_hold_state import (
    active_hold_payload,
    emit_hold_notification,
    format_planet_switch_hold_preflight_response,
    hydrate_planet_switch_hold_payload,
    serialize_planet_switch_hold_payload,
    should_suppress_planet_mismatch_validation_notif,
    sync_interrupted_execution_planet_state,
    valid_pid,
)
from backend.runtime.bridge._snapshot_rebuilder import mark_snapshot_dirty_for
from backend.session.executor import ExecutionResult


def prune_expired_planet_switch_hold(ctx: BridgeContext, *, now_ts: float | None = None) -> bool:
    """Clear expired `planet_switch_blocked` holds."""
    raw = ctx.planet_switch_hold
    if not isinstance(raw, Mapping) or not raw:
        return False
    if active_hold_payload(ctx, now_ts=now_ts) is not None:
        return False
    ctx.planet_switch_hold.clear()
    ctx.snapshot_dirty = True
    mark_snapshot_dirty_for(ctx)
    return True


def is_planet_switch_hold_active(ctx: BridgeContext, *, now_ts: float | None = None) -> bool:
    """Return True when Case (b) `planet_switch_blocked` hold is currently active."""
    prune_expired_planet_switch_hold(ctx, now_ts=now_ts)
    return active_hold_payload(ctx, now_ts=now_ts) is not None


def reset_planet_switch_hold_baseline(
    ctx: BridgeContext,
    *,
    clear_blocked_hold: bool = False,
) -> None:
    """Clear active switch hold on resume or browser restart when requested."""
    if clear_blocked_hold and ctx.planet_switch_hold:
        ctx.planet_switch_hold.clear()
        ctx.snapshot_dirty = True
        mark_snapshot_dirty_for(ctx)


def enter_planet_switch_blocked_hold(
    ctx: BridgeContext,
    *,
    observed_pid: int | None,
    requested_pid: int | None,
    coords: str,
    now_ts: float | None = None,
) -> None:
    """Activate Case (b) `planet_switch_blocked` hold; do not extend if already active."""
    eff_now = round(safe_api_float(now_ts, time.time()) if now_ts is not None else time.time(), 3)
    prune_expired_planet_switch_hold(ctx, now_ts=eff_now)
    if active_hold_payload(ctx, now_ts=eff_now) is not None:
        return
    clean_coords = normalize_coords(str(coords or "")) or str(coords or "").strip() or "?"
    until_ts = round(eff_now + PLANET_SWITCH_HOLD_SECONDS, 3)
    msg = format_planet_switch_blocked_message(clean_coords, until_ts)
    obs_clean = valid_pid(observed_pid)
    req_clean = valid_pid(requested_pid)
    ctx.planet_switch_hold.clear()
    ctx.planet_switch_hold.update(
        {
            "kind": PLANET_SWITCH_BLOCKED_HOLD_KIND,
            "started_ts": eff_now,
            "until_ts": until_ts,
            "observed_pid": obs_clean,
            "requested_pid": req_clean,
            "planet_coords": clean_coords,
            "message": msg,
        }
    )
    ctx.snapshot_dirty = True
    mark_snapshot_dirty_for(ctx)
    emit_hold_notification(
        ctx,
        kind=PLANET_SWITCH_BLOCKED_HOLD_KIND,
        msg=msg,
        started_ts=eff_now,
        coords=clean_coords,
        observed_pid=obs_clean,
        requested_pid=req_clean,
    )


def record_planet_switch_hold_outcome(
    ctx: BridgeContext,
    state: GameState,
    res: ExecutionResult,
    *,
    dry_run: bool,
    now_ts: float | None = None,
) -> None:
    """Enter Case (b) `planet_switch_blocked` hold from a persistent switch-failure abort result."""
    if dry_run or res.executed:
        return
    eff_now = time.time() if now_ts is None else float(now_ts)
    prune_expired_planet_switch_hold(ctx, now_ts=eff_now)
    details = res.details
    if not isinstance(details, Mapping) or details.get("planet_mismatch_case") != MISMATCH_CASE_SWITCH_FAILED:
        return
    obs_pid = safe_api_int(details.get("observed_active_planet_id"), 0) or None
    req_pid = safe_api_int(details.get("requested_planet_id"), safe_api_int(res.action.planet_id, 0))
    coords = normalize_coords(str(res.action.planet_coords or ""))
    if not coords:
        matched_p = next((p for p in (state.planets or ()) if p.planet_id == req_pid), None)
        coords = normalize_coords(matched_p.coords or "") if matched_p is not None else ""
    enter_planet_switch_blocked_hold(
        ctx,
        observed_pid=obs_pid,
        requested_pid=req_pid or None,
        coords=coords,
        now_ts=eff_now,
    )


def build_bot_control_planet_switch_fields(
    ctx: BridgeContext,
    *,
    now_ts: float | None = None,
) -> dict[str, object]:
    """Return `/bot_status` fields for any active `planet_switch_blocked` hold."""
    prune_expired_planet_switch_hold(ctx, now_ts=now_ts)
    payload = active_hold_payload(ctx, now_ts=now_ts)
    if payload is None:
        return {}
    return {
        "planet_switch_hold": payload,
        "planet_switch_blocked": True,
        "planet_switch_hold_until_ts": payload["until_ts"],
        "planet_switch_hold_until_utc_hhmm": payload["until_utc_hhmm"],
        "planet_switch_hold_remaining_seconds": payload["remaining_seconds"],
        "planet_switch_hold_message": payload["message"],
    }


__all__ = [
    "build_bot_control_planet_switch_fields",
    "enter_planet_switch_blocked_hold",
    "format_planet_switch_hold_preflight_response",
    "hydrate_planet_switch_hold_payload",
    "is_planet_switch_hold_active",
    "prune_expired_planet_switch_hold",
    "record_planet_switch_hold_outcome",
    "reset_planet_switch_hold_baseline",
    "serialize_planet_switch_hold_payload",
    "should_suppress_planet_mismatch_validation_notif",
    "sync_interrupted_execution_planet_state",
]
