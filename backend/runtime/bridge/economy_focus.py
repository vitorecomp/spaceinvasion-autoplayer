"""Bridge runtime helpers for `economy_focus`: config change event/bell, loan-wait tracking, and growth sink."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
import logging
import math
import time
import weakref

from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.config import StrategyConfig
from backend.core.economy_focus import (
    ECONOMY_FOCUS_EVENT_KIND,
    ECONOMY_FOCUS_LOAN_WAITS_META_KEY,
    ECONOMY_FOCUS_SAMPLE_EVENT_KIND,
    effective_loan_starvation_hours,
    effective_payback_window_days,
    format_economy_focus_label,
    is_growth_or_rank_economy_focus,
    is_rank_economy_focus,
    resolve_economy_focus,
)
from backend.core.model import GameState, PlannedAction, Resources
from backend.planner import starbase_program
from backend.planner._urplasma_co import compute_hub_research_reserved_total
from backend.planner.economy_focus import (
    ColonyLoanWaitSnapshot,
    add_resources,
    compute_rank_lender_horizon_reserve,
    evaluate_colony_loan_waits,
    extract_fifo1_starved_pid,
    is_rank_sink_paused_for_merchant,
    planned_hub_loan_reserved_cost,
)
from backend.planner.eta import attach_action_etas
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._economy_focus_buildout import (
    build_growth_buildout_payload as build_growth_buildout_payload,
)
from backend.runtime.bridge._economy_focus_buildout import (
    compact_buildout_planets,
    evaluate_and_notify_growth_buildout,
    reset_growth_buildout_session,
)
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS
from backend.runtime.bridge._ledgers_plan_eval import record_runtime_event

_LOGGER = logging.getLogger(__name__)
_SAMPLE_INTERVAL_SECONDS: float = 1800.0
_LAST_SAMPLE_BY_CTX: weakref.WeakKeyDictionary[BridgeContext, tuple[float, tuple[object, ...]]] = (
    weakref.WeakKeyDictionary()
)


def _resolve_eff_now(now_ts: float | None) -> float:
    return float(now_ts) if (now_ts is not None and math.isfinite(now_ts) and now_ts > 0.0) else time.time()


def load_economy_focus_loan_waits(ctx: BridgeContext) -> dict[str, dict[str, object]]:
    """Load persisted `meta['economy_focus_loan_waits']` mapping, or `{}`."""
    if ctx.db is None:
        return {}
    try:
        raw = ctx.db.load_meta_json(ECONOMY_FOCUS_LOAN_WAITS_META_KEY)
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed to load %s from meta", ECONOMY_FOCUS_LOAN_WAITS_META_KEY, exc_info=True)
        return {}
    if not isinstance(raw, Mapping):
        return {}
    return {str(k): dict(v) for k, v in raw.items() if isinstance(v, Mapping)}


def attach_economy_focus_state(
    ctx: BridgeContext,
    state: GameState,
    cfg: StrategyConfig,
    *,
    now_ts: float | None = None,
) -> tuple[GameState, dict[str, dict[str, object]]]:
    """Attach persisted colony loan waits and active FIFO-1 starved planet onto `state.raid_stats`."""
    eff_now = _resolve_eff_now(now_ts)
    prev_waits = load_economy_focus_loan_waits(ctx)
    starved_pid = extract_fifo1_starved_pid(prev_waits, cfg, eff_now)
    if not prev_waits and starved_pid is None:
        return state, prev_waits
    rs = dict(state.raid_stats) if isinstance(state.raid_stats, Mapping) else {}
    rs[ECONOMY_FOCUS_LOAN_WAITS_META_KEY] = prev_waits
    if starved_pid is not None:
        rs["economy_focus_starved_pid"] = starved_pid
    else:
        rs.pop("economy_focus_starved_pid", None)
    return replace(state, raid_stats=rs), prev_waits


def _persist_loan_wait_telemetry(
    ctx: BridgeContext,
    cfg: StrategyConfig,
    wait_snap: ColonyLoanWaitSnapshot,
    *,
    prev_waits: Mapping[str, object],
    buildout_progress: Mapping[str, object],
    eff_now: float,
) -> None:
    if ctx.db is None:
        return
    if wait_snap.active_waits != dict(prev_waits):
        try:
            ctx.db.save_meta_json(ECONOMY_FOCUS_LOAN_WAITS_META_KEY, wait_snap.active_waits, ts=eff_now)
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.warning("Failed to persist %s to meta", ECONOMY_FOCUS_LOAN_WAITS_META_KEY, exc_info=True)
    mode = resolve_economy_focus(cfg)
    steps_completed = coerce_int(buildout_progress.get("plan_steps_completed"), 0)
    steps_total = coerce_int(buildout_progress.get("plan_steps_total"), 0)
    g_done = coerce_int(buildout_progress.get("growth_steps_done"), steps_completed)
    g_total = coerce_int(buildout_progress.get("growth_steps_total"), steps_total)
    g_rem = coerce_int(buildout_progress.get("growth_steps_remaining"), max(0, g_total - g_done))
    g_pct = coerce_finite_float(buildout_progress.get("growth_progress_pct"), 0.0)
    g_complete = bool(buildout_progress.get("buildout_complete", False))
    co_reached = coerce_int(buildout_progress.get("optimizer_goals_reached_count"), 0)
    co_total_p = coerce_int(buildout_progress.get("optimizer_goals_total_planets"), 0)
    sig: tuple[object, ...] = (
        mode,
        wait_snap.short_gt24h_count,
        wait_snap.starved_planet_id,
        g_done,
        g_total,
        co_reached,
        co_total_p,
    )
    prev_sample = _LAST_SAMPLE_BY_CTX.get(ctx)
    should_emit = prev_sample is None or prev_sample[1] != sig or (eff_now - prev_sample[0]) >= _SAMPLE_INTERVAL_SECONDS
    if not should_emit:
        return
    details: dict[str, object] = {
        "economy_focus": mode,
        "short_gt24h_count": wait_snap.short_gt24h_count,
        "oldest_short_hours": wait_snap.oldest_short_hours,
        "waiting_count": len(wait_snap.entries),
        "starved_planet_id": wait_snap.starved_planet_id,
        "starved_step_key": wait_snap.starved_step_key,
        "plan_steps_completed": steps_completed,
        "plan_steps_total": steps_total,
        "growth_steps_done": g_done,
        "growth_steps_total": g_total,
        "growth_steps_remaining": g_rem,
        "growth_progress_pct": g_pct,
        "buildout_complete": g_complete,
        "optimizer_goals_reached_count": co_reached,
        "optimizer_goals_total_planets": co_total_p,
        "planets": compact_buildout_planets(buildout_progress),
    }
    record_runtime_event(
        ctx,
        ECONOMY_FOCUS_SAMPLE_EVENT_KIND,
        source="economy_focus",
        message=(
            f"focus={mode} loan_short>24h={wait_snap.short_gt24h_count} "
            f"(oldest {wait_snap.oldest_short_hours:.1f}h) growth={g_done}/{g_total} "
            f"co_goals={co_reached}/{co_total_p}"
        ),
        details=details,
        ts=eff_now,
    )
    _LAST_SAMPLE_BY_CTX[ctx] = (eff_now, sig)


def apply_growth_sink_and_record_loan_waits(
    ctx: BridgeContext,
    enriched_state: GameState,
    active_plan_result: Mapping[str, object],
    cfg: StrategyConfig,
    *,
    ai_actions: Sequence[PlannedAction],
    fleet_actions: Sequence[PlannedAction],
    planned_research_rows: Sequence[Mapping[str, object]] | None = None,
    prev_waits: Mapping[str, object] | None = None,
    merchant_status: Mapping[str, object] | None = None,
    now_ts: float | None = None,
    persist: bool = True,
) -> tuple[list[PlannedAction], ColonyLoanWaitSnapshot]:
    """Update loan-short wait timers and, in `'growth'`/`'rank'` mode, append leftovers `P2` Starbase sink actions."""
    eff_now = _resolve_eff_now(now_ts)
    base_waits: Mapping[str, object] = prev_waits if prev_waits is not None else {}
    combined_plan = [*ai_actions, *fleet_actions]
    wait_snap = evaluate_colony_loan_waits(enriched_state, combined_plan, cfg, prev_waits=base_waits, now_ts=eff_now)
    buildout_progress = evaluate_and_notify_growth_buildout(
        ctx,
        enriched_state,
        active_plan_result,
        cfg,
        eff_now=eff_now,
        persist=persist,
    )
    if persist:
        _persist_loan_wait_telemetry(
            ctx,
            cfg,
            wait_snap,
            prev_waits=base_waits,
            buildout_progress=buildout_progress,
            eff_now=eff_now,
        )
    out_actions = list(ai_actions)
    if (
        not is_growth_or_rank_economy_focus(cfg)
        or not starbase_program.program_unlock_active(enriched_state, cfg)
        or is_rank_sink_paused_for_merchant(cfg, merchant_status, now_ts=eff_now)
    ):
        return out_actions, wait_snap

    hub = starbase_program.select_hub_planet(enriched_state)
    sb_res_cost = compute_hub_research_reserved_total(
        enriched_state,
        cfg,
        planned_research_rows=planned_research_rows,
        existing_plan=combined_plan,
        now_ts=eff_now,
        plan_result=active_plan_result,
    )
    loan_res = planned_hub_loan_reserved_cost(int(hub.planet_id), fleet_actions) if hub is not None else Resources()
    colony_reserve = (
        compute_rank_lender_horizon_reserve(wait_snap) if is_rank_economy_focus(cfg) else wait_snap.starvation_reserve
    )
    total_extra_reserved = add_resources(sb_res_cost, loan_res, colony_reserve)
    sink_acts = starbase_program.plan_starbase_program_actions(
        enriched_state,
        cfg,
        existing_plan=combined_plan,
        reserved_cost=total_extra_reserved,
        include_factory=False,
        include_squadron=False,
        include_sink=True,
        now_ts=eff_now,
        plan_result=active_plan_result,
    )
    if sink_acts:
        attached = [a for a in attach_action_etas(enriched_state, sink_acts) if isinstance(a, PlannedAction)]
        out_actions.extend(attached)
    return out_actions, wait_snap


def record_economy_focus_change(
    ctx: BridgeContext,
    prev_cfg: StrategyConfig,
    new_cfg: StrategyConfig,
    *,
    now_ts: float | None = None,
) -> dict[str, object] | None:
    """Emit one `runtime_events` row and one non-action bell notification when `economy_focus` changes."""
    prev_mode = resolve_economy_focus(prev_cfg)
    new_mode = resolve_economy_focus(new_cfg)
    if prev_mode == new_mode:
        return None
    ctx.last_auto_ai_replan_ts = 0.0
    ctx.last_drift_check_mono = 0.0
    eff_now = _resolve_eff_now(now_ts)
    if is_growth_or_rank_economy_focus(new_cfg):
        reset_growth_buildout_session(ctx, eff_now=eff_now)
    eff_pb = effective_payback_window_days(new_cfg)
    starv_h = effective_loan_starvation_hours(new_cfg)
    prev_lbl = format_economy_focus_label(prev_mode)
    new_lbl = format_economy_focus_label(new_mode)
    msg = (
        f"Economy Focus changed from {prev_lbl} ({prev_mode}) to {new_lbl} ({new_mode}). "
        f"Effective AI payback={eff_pb:g} d, FIFO-1 starvation bound={starv_h:g} h; "
        f"saved payback_window_days ({new_cfg.payback_window_days:g} d) and "
        f"starbase_sink_enabled ({bool(new_cfg.starbase_sink_enabled)}) remain unchanged."
    )
    details: dict[str, object] = {
        "requires_action": False,
        "previous_mode": prev_mode,
        "economy_focus": new_mode,
        "effective_payback_days": eff_pb,
        "loan_starvation_hours": starv_h,
        "saved_payback_window_days": float(new_cfg.payback_window_days),
        "saved_starbase_sink_enabled": bool(new_cfg.starbase_sink_enabled),
    }
    record_runtime_event(
        ctx,
        ECONOMY_FOCUS_EVENT_KIND,
        source="config",
        message=msg,
        details=details,
        ts=eff_now,
    )
    if ctx.db is None:
        return None
    try:
        return ctx.db.create_or_bump_notification(
            title=f"Economy Focus switched to {new_lbl}",
            message=msg,
            help_prompt="",
            severity="info",
            category=ECONOMY_FOCUS_EVENT_KIND,
            action_kind="ECONOMY_FOCUS",
            target_name=new_lbl,
            dedupe_key=f"{ECONOMY_FOCUS_EVENT_KIND}:{int(eff_now)}:{prev_mode}:{new_mode}",
            details=details,
            requires_action=False,
            ts=eff_now,
        )
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed to persist %s notification", ECONOMY_FOCUS_EVENT_KIND, exc_info=True)
        return None


__all__ = [
    "apply_growth_sink_and_record_loan_waits",
    "attach_economy_focus_state",
    "build_growth_buildout_payload",
    "load_economy_focus_loan_waits",
    "record_economy_focus_change",
]
