"""Automatic galaxy sweep readiness guards, quiet-hours hold, 1.5x filler floor, and preconditions."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import logging
import time

from backend.combat.sweep_value import AUTO_SWEEP_GATE_VIEW_BRAKE, RUBBLE_OFF_MIN_AGE_MINUTES
from backend.core.action_priority import (
    collect_waiting_raid_coords,
    is_emergency_throttle_reason,
    is_high_value_action,
)
from backend.core.model import GameState, PlannedAction
from backend.core.quiet_hours import is_quiet_hours_utc
from backend.runtime.bridge._commander_flow import is_consecutive_auto_sweep_blocked
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._event_planet_hunt import is_event_planet_hunt_debris_bypass
from backend.runtime.bridge._gate_hygiene import post_gate_sweep_cooldown_remaining
from backend.runtime.bridge._gate_page_floor import resolve_galaxy_views_since_gate
from backend.runtime.bridge._gate_probation import get_ctx_gate_probation_status
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_float
from backend.runtime.bridge._lifecycle_gates import get_last_gate_cleared_ts
from backend.runtime.bridge._lock_hold_meter import browser_lock_context
from backend.runtime.bridge._restart_priority import should_defer_browser_admission
from backend.runtime.bridge._sweep_format import (
    check_sweep_view_price_deferral,
    sweep_debris_backlog_status_for_ctx,
    sweep_skip_payload,
)
from backend.runtime.bridge._sweep_smart import has_urgent_p0_escape_flight_for_ctx
from backend.runtime.bridge._targeted_spacia_guard import (
    evaluate_targeted_spacia_blocked_locked,
    has_open_hostile_alert_for_ctx,
)

_LOGGER = logging.getLogger(__name__)
_HIGH_VALUE_REASON_TOKENS: tuple[str, ...] = (
    "p0",
    "escape",
    "pinned",
    "attack",
    "pre-raid",
    "safety spy",
    "tutorial spy",
    "build:",
    "build_ship:",
    "research:",
    "transport:",
    "merchant_trade:",
    "colonize:",
    "abandon_colony:",
    "specialization_spend:",
)


def home_block_interval_seconds(ctx: BridgeContext) -> float:
    """Return configured minimum cooldown in seconds between consecutive automatic sweep blocks."""
    if bool(ctx.strategy_config.full_boost_enabled):
        return 0.0
    raw_min = safe_api_float(ctx.strategy_config.home_galaxy_block_interval_minutes, 5.0)
    return max(0.0, min(86_400.0, raw_min * 60.0))


_ROUTINE_TRANSPORT_MARKER: str = "(transport:"


def _is_routine_transport_blocker_reason(reason: str) -> bool:
    low = str(reason or "").lower()
    return _ROUTINE_TRANSPORT_MARKER in low and "pinned" not in low


def _is_high_value_blocker_reason(reason: str) -> bool:
    low = str(reason or "").lower()
    if "(p2 filler)" in low:
        return False
    if is_emergency_throttle_reason(low):
        return True
    return any(tok in low for tok in _HIGH_VALUE_REASON_TOKENS)


def classify_ready_sweep_blocker_for_ctx(
    ctx: BridgeContext,
    *,
    plan_fn: Callable[[GameState], list[PlannedAction]] | None = None,
) -> tuple[str, str]:
    """Return `('high'|'filler'|'', reason)` for any ready non-sweep action blocking automatic sweeps."""
    p0_esc, p0_rsn = has_urgent_p0_escape_flight_for_ctx(ctx)
    if p0_esc:
        msg = p0_rsn if "P0" in p0_rsn.upper() else f"P0 emergency escape: {p0_rsn}"
        return "high", msg

    cached_plan = ctx.dash_plan_cache_val
    actions: list[PlannedAction] = []
    if cached_plan is not None and isinstance(cached_plan[0], list):
        actions = cached_plan[0]
    elif ctx.last_state is not None and plan_fn is not None:
        try:
            actions = plan_fn(ctx.last_state)
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.debug("Failed to evaluate ready actions for sweep guard", exc_info=True)
            actions = []

    waiting_raids = collect_waiting_raid_coords(actions)
    high_match: PlannedAction | None = None
    transport_match: PlannedAction | None = None
    filler_match: PlannedAction | None = None
    for act in actions:
        if not act.executable_now or act.kind == "SCAN_GALAXY":
            continue
        prio = str(act.priority or "").strip().upper() or "P2"
        if prio == "P0":
            return "high", f"Deferred galaxy sweep for ready P0 action ({act.kind}: {act.target_name})."
        if is_high_value_action(act, waiting_raid_coords=waiting_raids):
            if str(act.kind or "").strip().upper() == "TRANSPORT" and act.manual_queue_id is None:
                if transport_match is None:
                    transport_match = act
            elif high_match is None:
                high_match = act
        elif filler_match is None:
            filler_match = act
    if high_match is not None:
        prio = str(high_match.priority or "").strip().upper() or "P2"
        return "high", f"Deferred galaxy sweep for ready {prio} action ({high_match.kind}: {high_match.target_name})."
    if transport_match is not None:
        prio = str(transport_match.priority or "").strip().upper() or "P2"
        return (
            "high",
            f"Deferred galaxy sweep for ready {prio} action ({transport_match.kind}: {transport_match.target_name}).",
        )
    if filler_match is not None:
        prio = str(filler_match.priority or "").strip().upper() or "P2"
        return (
            "filler",
            f"Deferred galaxy sweep (P2 filler) for ready {prio} action ({filler_match.kind}: {filler_match.target_name}).",
        )

    if ctx.db is not None and not actions:
        try:
            pending = ctx.db.get_manual_queue(status="pending", limit=50)
        except BRIDGE_RUNTIME_ERRORS:
            pending = []
        for item in pending or ():
            if not isinstance(item, Mapping):
                continue
            prio = str(item.get("priority") or "").strip().upper()
            kind = str(item.get("kind") or "").strip().upper()
            if kind == "SCAN_GALAXY":
                continue
            if prio in ("P0", "P1"):
                return "high", f"Deferred galaxy sweep for pinned {prio} action ({kind})."
    return "", ""


def has_ready_p0_or_p1_action_for_ctx(
    ctx: BridgeContext,
    *,
    plan_fn: Callable[[GameState], list[PlannedAction]] | None = None,
) -> tuple[bool, str]:
    """Return `(True, reason)` whenever any executable non-sweep action is ready."""
    level, reason = classify_ready_sweep_blocker_for_ctx(ctx, plan_fn=plan_fn)
    return bool(level), reason


def is_post_gate_sweep_hold_active(ctx: BridgeContext, *, now_ts: float | None = None) -> tuple[bool, float]:
    """Return `(True, remaining_seconds)` while the post-gate galaxy sweep cooldown is active."""
    rem = post_gate_sweep_cooldown_remaining(
        ctx,
        last_gate_cleared_ts=get_last_gate_cleared_ts(ctx),
        now_ts=now_ts,
    )
    return rem > 0.0, rem


def is_auto_sweep_gate_view_braked(ctx: BridgeContext) -> tuple[bool, int]:
    """Return `(True, views_since_gate)` once galaxy views since last cleared gate reach `300`."""
    views_since = resolve_galaxy_views_since_gate(ctx, last_cleared_ts=get_last_gate_cleared_ts(ctx))
    if bool(ctx.strategy_config.full_boost_enabled):
        return False, views_since
    return views_since >= AUTO_SWEEP_GATE_VIEW_BRAKE, views_since


def evaluate_auto_sweep_blocked_locked(
    ctx: BridgeContext,
    *,
    is_manual: bool,
    now_ts: float | None = None,
    has_p0_p1_ready_fn: Callable[[], tuple[bool, str]] | None = None,
    has_overdue_fn: Callable[[float], bool],
    has_overdue_spacia_fn: Callable[[float], bool] | None = None,
    default_max_age_minutes: int = RUBBLE_OFF_MIN_AGE_MINUTES,
    sweep_mode: str | None = None,
) -> tuple[bool, str, bool]:
    """Enforce probation, quiet hours, 300-hit brake, 2.5d backlog cap, view_price, P0/P1/raid protection."""
    if is_manual:
        return False, "", False
    eff_now = float(now_ts) if now_ts is not None else time.time()
    restart_held, restart_hold_msg, _ = should_defer_browser_admission(
        ctx, cmd_name="galaxy_sweep", now_ts=eff_now, latch_if_blocked=False
    )
    if restart_held:
        return True, restart_hold_msg, False
    prob = get_ctx_gate_probation_status(ctx, now_ts=eff_now)
    if prob.active:
        win_lbl = "post-boot probation" if (prob.boot_active and not prob.gate_active) else "post-gate probation"
        return (
            True,
            f"Deferred automatic galaxy sweep during {win_lbl} until {prob.until_hhmm_utc} UTC ({prob.remaining_seconds:.0f}s remaining).",
            True,
        )
    held, rem = is_post_gate_sweep_hold_active(ctx, now_ts=eff_now)
    if held:
        return (
            True,
            f"Deferred automatic galaxy sweep ({rem:.0f}s remaining in 10-minute post-gate cooldown).",
            True,
        )
    if (not bool(ctx.strategy_config.full_boost_enabled)) and is_quiet_hours_utc(
        ctx.strategy_config.operator_quiet_hours_utc, now_ts=eff_now
    ):
        return True, "Deferred automatic galaxy sweep during operator quiet hours (UTC).", False
    has_alert, alert_rsn = has_open_hostile_alert_for_ctx(ctx, now_ts=eff_now)
    if has_alert:
        return True, f"Deferred automatic galaxy sweep ({alert_rsn}).", False
    eff_mode = str(sweep_mode or "").strip().lower()
    if eff_mode == "strategic":
        t_blk, t_rsn, t_hold = evaluate_targeted_spacia_blocked_locked(ctx, now_ts=eff_now)
        if t_blk:
            return True, t_rsn, t_hold
    braked, views_since = is_auto_sweep_gate_view_braked(ctx)
    if braked:
        return (
            True,
            f"Deferred automatic galaxy sweep ({views_since} galaxy hits since last gate >= brake {AUTO_SWEEP_GATE_VIEW_BRAKE}).",
            False,
        )
    if eff_mode not in ("strategic", "inactive_stage0"):
        bypass_debris_pause = eff_mode == "home" and is_event_planet_hunt_debris_bypass(ctx, now_ts=eff_now)
        if not bypass_debris_pause:
            backlog = sweep_debris_backlog_status_for_ctx(ctx)
            if bool(backlog.get("paused")):
                return (
                    True,
                    str(backlog.get("reason") or "Paused automatic galaxy sweep (debris backlog >= 2.5d)."),
                    False,
                )
        vp_deferred, vp_reason = check_sweep_view_price_deferral(
            ctx, default_minutes=default_max_age_minutes, now_ts=eff_now
        )
        if vp_deferred:
            return True, vp_reason, False

    has_ready_work = False
    if has_p0_p1_ready_fn is not None:
        ready, reason = has_p0_p1_ready_fn()
        if ready:
            has_ready_work = True
            if has_urgent_p0_escape_flight_for_ctx(ctx)[0]:
                return True, reason, False
            if _is_high_value_blocker_reason(reason):
                allow_spacia_override = (
                    _is_routine_transport_blocker_reason(reason)
                    and has_overdue_spacia_fn is not None
                    and has_overdue_spacia_fn(eff_now)
                )
                if not allow_spacia_override:
                    return True, reason, False
            if not has_overdue_fn(eff_now):
                return True, reason, False

    if not ctx.sweep_in_progress:
        chained, chain_rsn = is_consecutive_auto_sweep_blocked(
            ctx,
            has_ready_work=has_ready_work,
            block_interval_s=home_block_interval_seconds(ctx),
            now_ts=eff_now,
        )
        if chained:
            return True, chain_rsn, False
    return False, "", False


def check_sweep_start_preconditions_impl(
    ctx: BridgeContext,
    *,
    dry_run: bool,
    is_manual: bool,
    get_state_fn: Callable[..., dict[str, object]],
    has_p0_escape_fn: Callable[[], tuple[bool, str]],
    check_blocked_fn: Callable[[], tuple[bool, str, bool]],
) -> dict[str, object] | None:
    """Return early skip payload if CAPTCHA, P0 escape, post-gate hold, quiet hours, or work blocks sweep."""
    with browser_lock_context("galaxy_sweep_check"), ctx.lock:
        if ctx.bot_control.get("captcha_blocked"):
            return sweep_skip_payload(
                dry_run,
                "Paused for CAPTCHA — confirm solved in UI before sweeping galaxy.",
                get_state_fn(),
                captcha_blocked=True,
            )
        if not dry_run:
            p0_urg, p0_rsn = has_p0_escape_fn()
            if p0_urg:
                return sweep_skip_payload(False, p0_rsn, get_state_fn(), preempted=True)
            restart_held, restart_hold_msg, _ = should_defer_browser_admission(
                ctx, cmd_name="galaxy_sweep", latch_if_blocked=False
            )
            if restart_held:
                return sweep_skip_payload(False, restart_hold_msg, get_state_fn(), preempted=True)
            blocked, reason, is_hold = check_blocked_fn()
            if blocked:
                return sweep_skip_payload(
                    False, reason, get_state_fn(), preempted=not is_hold, post_gate_cooldown=is_hold
                )
    return None


__all__ = [
    "check_sweep_start_preconditions_impl",
    "classify_ready_sweep_blocker_for_ctx",
    "evaluate_auto_sweep_blocked_locked",
    "has_ready_p0_or_p1_action_for_ctx",
    "home_block_interval_seconds",
    "is_auto_sweep_gate_view_braked",
    "is_post_gate_sweep_hold_active",
]
