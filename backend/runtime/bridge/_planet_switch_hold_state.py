"""Persistence, DB notification emission, and preflight rejection for planet-switch holds."""

from __future__ import annotations

from collections.abc import Mapping
import logging
import time

from backend.core.model import GameState, PlannedAction
from backend.core.planet_switch_hold import (
    MISMATCH_CASE_SWITCH_FAILED,
    PLANET_SWITCH_BLOCKED_HOLD_KIND,
    PLANET_SWITCH_HOLD_SECONDS,
    build_planet_switch_hold_payload,
    is_p0_escape_action,
)
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_float
from backend.session.executor import ExecutionResult

_LOGGER = logging.getLogger(__name__)


def valid_pid(raw: object) -> int | None:
    """Return strictly positive non-bool planet ID int, else ``None``."""
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None
    return raw if raw > 0 else None


def active_hold_payload(ctx: BridgeContext, *, now_ts: float | None = None) -> dict[str, object] | None:
    """Build normalized active hold dict when unexpired, else ``None``."""
    raw = ctx.planet_switch_hold
    if not isinstance(raw, Mapping) or not raw:
        return None
    return build_planet_switch_hold_payload(
        kind=str(raw.get("kind") or "").strip() or None,
        until_ts=safe_api_float(raw.get("until_ts"), 0.0),
        observed_pid=valid_pid(raw.get("observed_pid")),
        requested_pid=valid_pid(raw.get("requested_pid")),
        planet_coords=str(raw.get("planet_coords") or ""),
        message=str(raw.get("message") or ""),
        now_ts=now_ts,
    )


def emit_hold_notification(
    ctx: BridgeContext,
    *,
    kind: str,
    msg: str,
    started_ts: float,
    coords: str,
    observed_pid: int | None,
    requested_pid: int | None = None,
) -> None:
    """Record one bell warning notification row for persistent Case (b) switch-failure hold."""
    db = ctx.db
    if db is None:
        return
    help_prompt = (
        "Planet switch failed twice on this target; holding regular bot actions for 5 minutes (P0 escapes exempt)."
    )
    coords_tag = coords or "all"
    dedupe_key = f"planet_switch_hold:{kind}:{coords_tag}:{int(started_ts)}"
    try:
        db.create_or_bump_notification(
            title=msg,
            message=msg,
            help_prompt=help_prompt,
            severity="warning",
            category="planet_switch_hold",
            action_kind="PLANET_SWITCH_HOLD",
            planet_coords=coords,
            target_name=kind,
            dedupe_key=dedupe_key,
            details={
                "kind": kind,
                "observed_planet_id": observed_pid,
                "requested_planet_id": requested_pid,
                "hold_seconds": PLANET_SWITCH_HOLD_SECONDS,
            },
            dedupe_window_seconds=PLANET_SWITCH_HOLD_SECONDS,
            ts=started_ts,
        )
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed to record %s notification", kind, exc_info=True)


def serialize_planet_switch_hold_payload(ctx: BridgeContext, *, now_ts: float | None = None) -> dict[str, object]:
    """Serialize unexpired planet-switch hold state into runtime snapshot persistence."""
    if active_hold_payload(ctx, now_ts=now_ts) is None:
        return {}
    kept_keys = ("kind", "started_ts", "until_ts", "observed_pid", "requested_pid", "planet_coords", "message")
    return {"planet_switch_hold": {k: v for k, v in ctx.planet_switch_hold.items() if k in kept_keys}}


def hydrate_planet_switch_hold_payload(
    ctx: BridgeContext,
    rt_data: Mapping[str, object],
    *,
    now_ts: float | None = None,
) -> None:
    """Restore unexpired planet-switch hold state from persisted runtime JSON."""
    ctx.planet_switch_hold.clear()
    raw = rt_data.get("planet_switch_hold")
    if not isinstance(raw, Mapping) or not raw:
        return
    eff_now = time.time() if now_ts is None else float(now_ts)
    until_ts = safe_api_float(raw.get("until_ts"), 0.0)
    kind = str(raw.get("kind") or "").strip()
    if kind != PLANET_SWITCH_BLOCKED_HOLD_KIND or until_ts <= eff_now:
        return
    ctx.planet_switch_hold.update({str(k): v for k, v in raw.items()})


def should_suppress_planet_mismatch_validation_notif(res: ExecutionResult) -> bool:
    """Return True when Case (b) switch-failure hold already owns notification emission."""
    details = res.details
    return isinstance(details, Mapping) and (
        details.get("planet_mismatch_case") == MISMATCH_CASE_SWITCH_FAILED or "planet_switch_hold" in details
    )


def format_planet_switch_hold_preflight_response(
    ctx: BridgeContext,
    cmd: str,
    state: GameState,
    planned: PlannedAction,
    *,
    serialize_action_fn: object,
    now_ts: float | None = None,
) -> dict[str, object] | None:
    """Reject non-P0 commands without Chrome calls when a planet-switch hold is active."""
    if is_p0_escape_action(planned):
        return None
    from backend.runtime.bridge._planet_switch_hold import prune_expired_planet_switch_hold

    prune_expired_planet_switch_hold(ctx, now_ts=now_ts)
    payload = active_hold_payload(ctx, now_ts=now_ts)
    if payload is None:
        return None
    return {
        "ok": True,
        "command": cmd,
        "dry_run": False,
        "executed": False,
        "action": serialize_action_fn(planned, state),  # type: ignore[operator]
        "message": f"Deferred: {payload['message']}",
        "planet_switch_hold": payload,
    }


def sync_interrupted_execution_planet_state(
    _ctx: BridgeContext,
    state_cache: object,
    state: GameState,
    executor: object,
) -> None:
    """Propagate observed planet state when an execution raises before completion."""
    try:
        raw_pid: object = executor.last_observed_active_planet_id  # type: ignore[attr-defined]
        raw_conf: object = executor.last_observed_active_planet_confirmed  # type: ignore[attr-defined]
    except AttributeError:
        return
    obs_pid = raw_pid if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) else None
    obs_conf = raw_conf if isinstance(raw_conf, bool) else None
    state_cache.sync_observed_active_planet_state(state, obs_pid=obs_pid, obs_confirmed=obs_conf)  # type: ignore[attr-defined]


def has_pending_manual_p0_escape(ctx: BridgeContext, planet_id: int | None) -> bool:
    """Return True when a pending `manual_queue` P0 `ESCAPE_FLIGHT` matches `planet_id`."""
    if ctx.db is None:
        return False
    try:
        items = ctx.db.get_manual_queue(status="pending", limit=200)
    except BRIDGE_RUNTIME_ERRORS:
        return False
    pid_clean = valid_pid(planet_id)
    for item in items:
        if not isinstance(item, Mapping):
            continue
        prio = str(item.get("priority") or "").strip().upper()
        kind = str(item.get("kind") or "").strip().upper()
        if prio != "P0" or kind != "ESCAPE_FLIGHT":
            continue
        item_pid = valid_pid(item.get("planet_id"))
        if pid_clean is None or item_pid is None or item_pid == pid_clean:
            return True
    return False


__all__ = [
    "active_hold_payload",
    "emit_hold_notification",
    "format_planet_switch_hold_preflight_response",
    "has_pending_manual_p0_escape",
    "hydrate_planet_switch_hold_payload",
    "serialize_planet_switch_hold_payload",
    "should_suppress_planet_mismatch_validation_notif",
    "sync_interrupted_execution_planet_state",
    "valid_pid",
]
