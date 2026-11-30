"""Instance-aware login gate pause helper for `BridgeLifecycleService`."""

from __future__ import annotations

from collections.abc import Callable
import math

from backend.core.instances import resolve_novnc_port
from backend.runtime.bridge._browser_restart_state import serialize_browser_restart_payload
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._context_init import BridgeConstants
from backend.runtime.bridge._gate_hygiene import build_hygiene_runtime_payload
from backend.runtime.bridge._helpers import bounded_api_str
from backend.runtime.bridge._hostile_watch import serialize_hostile_watch_payload
from backend.runtime.bridge._lifecycle_gates import (
    get_last_gate_cleared_ts,
    record_gate_pause,
    resolve_login_gate_message,
)
from backend.runtime.bridge._planet_switch_hold import serialize_planet_switch_hold_payload
from backend.runtime.bridge._resume_safe import serialize_resume_safe_payload
from backend.runtime.bridge.universe_guard import UniverseMismatchError, is_universe_mismatch_blocked


def build_runtime_state_payload(
    ctx: BridgeContext,
    *,
    now_wall: float,
    now_mono: float,
) -> dict[str, object]:
    """Serialize in-memory runtime control flags, cooldowns, caches, and adaptive ledgers."""

    def _mono_to_wall(m: float) -> float:
        return round(now_wall - max(0.0, now_mono - float(m)), 3) if (math.isfinite(m) and m > 0.0) else 0.0

    def _pos_wall(v: float) -> float:
        return round(float(v), 3) if (math.isfinite(v) and v > 0.0) else 0.0

    fsc_wall = {
        str(int(pid)): round(now_wall + (float(until_m) - now_mono), 3)
        for pid, until_m in list(ctx.fleet_slot_cooldown_until.items())
        if math.isfinite(until_m) and (float(until_m) - now_mono) > 0.0
    }
    serialized_buckets: dict[str, dict[str, object]] = {
        str(bk): dict(ctx.adaptive_idle_buckets[bk]) for bk in sorted(ctx.adaptive_idle_buckets.keys())
    }
    _u_lo, _u_hi = BridgeConstants.TRANSPORT_UTIL_MIN, BridgeConstants.TRANSPORT_UTIL_MAX
    payload: dict[str, object] = {
        "bot_control": {k: v for k, v in ctx.bot_control.items() if k != "browser_restart_in_progress"},
        "economy_sync_timestamps": {
            str(int(k)): round(float(v), 3)
            for k, v in ctx.economy_sync_timestamps.items()
            if math.isfinite(v) and v > 0.0
        },
        "metal_overflow_paused_planets": {
            str(int(k)): round(float(v), 3)
            for k, v in ctx.metal_overflow_paused_planets.items()
            if math.isfinite(v) and v > 0.0
        },
        "fleet_slot_cooldown_until_wall": fsc_wall,
        "observed_fleet_slot_base_offset": ctx.observed_fleet_slot_base_offset,
        "observed_fleet_slots_by_pid": {
            str(int(k)): [int(v[0]), int(v[1])] for k, v in ctx.observed_fleet_slots_by_pid.items()
        },
        "observed_fleet_slots_filled_by_pid": {
            str(int(k)): [int(v[0]), int(v[1]), round(float(v[2]), 3)]
            for k, v in ctx.observed_fleet_slots_filled_by_pid.items()
            if math.isfinite(float(v[2])) and float(v[2]) > 0.0
        },
        "last_synced_unread_total": max(0, int(ctx.last_synced_unread_total)),
        "pending_spy_sync": bool(ctx.pending_spy_sync),
        "spio_sync_at_wall": _mono_to_wall(ctx.last_spio_sync_at),
        "research_sync_at_wall": _mono_to_wall(ctx.last_research_sync_at),
        "shipyard_sync_at_wall": _mono_to_wall(ctx.last_shipyard_sync_at),
        "spy_dispatched_at_wall": _mono_to_wall(ctx.last_spy_dispatched_at),
        "last_url": bounded_api_str(ctx.last_url, default="") if ctx.last_url else None,
        "adaptive_idle_buckets": serialized_buckets,
        "delivered_transport_events": [dict(e) for e in ctx.delivered_transport_events],
        "infra_transport_spend_ledger": [dict(e) for e in ctx.infra_transport_spend_ledger],
        "spare_ship_spend_ledger": [dict(e) for e in ctx.spare_ship_spend_ledger],
        "infra_transport_last_spend_ts": _pos_wall(ctx.infra_transport_last_spend_ts),
        "transport_realized_utilization": round(min(_u_hi, max(_u_lo, float(ctx.transport_realized_utilization))), 4),
        "last_auto_ai_replan_ts": _pos_wall(ctx.last_auto_ai_replan_ts),
        "last_auto_ai_replan_reason": str(ctx.last_auto_ai_replan_reason or "")[:128],
        "auto_handoff_last_ts": _pos_wall(ctx.auto_handoff_last_ts),
        "auto_handoff_consecutive_failures": max(0, int(ctx.auto_handoff_consecutive_failures)),
        "last_gate_cleared_ts": get_last_gate_cleared_ts(ctx),
        **serialize_hostile_watch_payload(ctx),
        **build_hygiene_runtime_payload(ctx, now_wall=now_wall, now_mono=now_mono),
        **serialize_browser_restart_payload(ctx),
        **serialize_resume_safe_payload(ctx, now_wall=now_wall),
        **serialize_planet_switch_hold_payload(ctx, now_ts=now_wall),
    }
    if isinstance(ctx.ai_planner_latched, bool):
        payload["ai_planner_latched"] = bool(ctx.ai_planner_latched)
    return payload


def record_login_pause_for_ctx(
    ctx: BridgeContext,
    persist_runtime_fn: Callable[[], None],
    exc: BaseException | str,
    *,
    account: str | None = None,
) -> None:
    """Auto-pause automation when manual browser login / universe selection is required."""
    if isinstance(exc, UniverseMismatchError) or is_universe_mismatch_blocked(ctx):
        return
    if account is not None and str(account).strip():
        ctx.account = str(account).strip()
    msg = resolve_login_gate_message(ctx, exc)
    novnc_port = resolve_novnc_port(ctx.novnc_url)
    record_gate_pause(
        ctx,
        persist_runtime_fn,
        flag_key="login_blocked",
        msg_key="login_message",
        message=msg,
        title="Login / Universe Selection Required",
        help_prompt=(
            "Page refreshes and automation are paused while awaiting manual sign-in. "
            f"Log in and join the target universe in Chrome (noVNC :{novnc_port}), then click Resume."
        ),
        severity="error",
        category="login_gate",
        action_kind="LOGIN_REQUIRED",
        dedupe_key="login:gate",
    )


__all__ = ["build_runtime_state_payload", "record_login_pause_for_ctx"]
