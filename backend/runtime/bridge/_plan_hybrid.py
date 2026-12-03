"""Hybrid AI-Planner action synthesis, manual queue merge, and queue-position Metal review helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import time

from backend.core.config import StrategyConfig
from backend.core.economy_focus import is_growth_or_rank_economy_focus
from backend.core.model import GameState, PlannedAction, Resources
from backend.planner import ai as ai_mod
from backend.planner._urplasma_co import merge_ai_plan_research_rows
from backend.planner.heuristics import (
    merge_manual_queue_actions,
    plan_ai_blast_furnace_throttles,
    plan_fleet_and_attack_actions,
)
from backend.planner.heuristics._assembly_guards import (
    append_hostile_escape_actions,
    hold_hostile_locked_fleet_actions,
)
from backend.planner.merchant import plan_merchant_actions
from backend.planner.specialization import plan_specialization_action
from backend.planner.teleporter_program import plan_teleporter_pair_actions
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import safe_api_int
from backend.runtime.bridge._plan_helpers import (
    collect_early_transport_needs,
    dedupe_and_sort_hybrid_actions,
    extract_ai_resource_targets,
    extract_spare_pct,
    filter_demolish_actions,
)
from backend.runtime.bridge._plan_hybrid_inputs import (
    build_adaptive_inputs,
    plan_hybrid_abandon_actions,
    plan_hybrid_fleet_and_throttles,
)
from backend.runtime.bridge._space_pass import get_space_pass_status
from backend.runtime.bridge._space_pass_hold import plan_bridge_space_pass_and_research
from backend.runtime.bridge.economy_focus import (
    apply_growth_sink_and_record_loan_waits,
    attach_economy_focus_state,
)
from backend.runtime.bridge.ledgers import LedgerTelemetryService
from backend.runtime.bridge.merchant_status import get_merchant_status
from backend.runtime.bridge.specialization import get_specialization_planner_status
from backend.runtime.bridge.urplasma_status import (
    get_active_co_planned_research_rows,
    get_urplasma_lab_ledger_input,
)


def _plan_hybrid_pre_actions(
    ctx: BridgeContext,
    enriched_state: GameState,
    active_plan_result: Mapping[str, object],
    cfg: StrategyConfig,
    *,
    now_wall: float,
    sp_status: Mapping[str, object],
    record_conflicts: bool,
    on_upsert_field_conflict: Callable[[Mapping[str, object]], dict[str, object]] | None,
) -> tuple[list[PlannedAction], list[dict[str, object]]]:
    raw_ai_actions, field_conflicts = ai_mod.reconcile_live_ai_actions(
        enriched_state,
        active_plan_result,
        cfg,
        space_pass_status=sp_status,
        planned_research_rows=get_active_co_planned_research_rows(ctx),
        urplasma_lab_ledger=get_urplasma_lab_ledger_input(ctx, now_ts=now_wall),
        now_ts=now_wall,
        include_starbase_sink=not is_growth_or_rank_economy_focus(cfg),
    )
    ai_actions = filter_demolish_actions(enriched_state, raw_ai_actions, active_plan_result)
    if record_conflicts and field_conflicts and on_upsert_field_conflict is not None:
        for conflict in field_conflicts:
            if isinstance(conflict, Mapping):
                on_upsert_field_conflict(conflict)
    return ai_actions, field_conflicts


def plan_hybrid_ai_actions(
    ctx: BridgeContext,
    ledgers: LedgerTelemetryService,
    enriched_state: GameState,
    active_plan_result: Mapping[str, object],
    cfg: StrategyConfig,
    *,
    record_conflicts: bool = True,
    on_upsert_field_conflict: Callable[[Mapping[str, object]], dict[str, object]] | None = None,
    on_compute_live_attack_telemetry: Callable[[GameState], dict[str, object]] | None = None,
    on_persist_runtime_state: Callable[[], None] | None = None,
) -> list[PlannedAction]:
    """Synthesize hybrid AI-Planner steps, fleet/attack actions, and Blast furnace throttles."""
    now_wall = time.time()
    enriched_state, prev_loan_waits = attach_economy_focus_state(ctx, enriched_state, cfg, now_ts=now_wall)
    sp_status = get_space_pass_status(ctx, now_ts=now_wall)
    co_rows = get_active_co_planned_research_rows(ctx)
    merged_research_rows = merge_ai_plan_research_rows(active_plan_result, co_rows)
    ai_actions, field_conflicts = _plan_hybrid_pre_actions(
        ctx,
        enriched_state,
        active_plan_result,
        cfg,
        now_wall=now_wall,
        sp_status=sp_status,
        record_conflicts=record_conflicts,
        on_upsert_field_conflict=on_upsert_field_conflict,
    )
    reserved_cost, prio_needs = extract_ai_resource_targets(
        ai_actions, state=enriched_state, plan_result=active_plan_result, now_ts=now_wall
    )
    reserved_cost, merged_priority_needs = collect_early_transport_needs(
        ctx, enriched_state, active_plan_result, ai_actions, cfg, reserved_cost, prio_needs
    )
    spare_pct, adaptive_on = extract_spare_pct(active_plan_result, cfg), bool(cfg.ai_adaptive_execution)
    inbound_cargo, in_prog_rem, in_prog_res_rem, transport_demand = build_adaptive_inputs(
        ledgers, enriched_state, active_plan_result, adaptive_on
    )
    fleet_actions, throttle_actions, cleared_overflow_pids = plan_hybrid_fleet_and_throttles(
        ctx,
        ledgers,
        enriched_state,
        active_plan_result,
        cfg,
        ai_actions=ai_actions,
        field_conflicts=field_conflicts,
        inbound_cargo=inbound_cargo,
        in_prog_rem=in_prog_rem,
        in_prog_res_rem=in_prog_res_rem,
        transport_demand=transport_demand,
        adaptive_on=adaptive_on,
        reserved_cost=reserved_cost,
        merged_priority_needs=merged_priority_needs,
        spare_pct=spare_pct,
        on_compute_live_attack_telemetry=on_compute_live_attack_telemetry,
        planned_research_rows=merged_research_rows,
        fleet_fn=plan_fleet_and_attack_actions,
        throttle_fn=plan_ai_blast_furnace_throttles,
    )
    m_status = get_merchant_status(ctx, now_ts=now_wall)
    ai_actions, _loan_wait_snap = apply_growth_sink_and_record_loan_waits(
        ctx,
        enriched_state,
        active_plan_result,
        cfg,
        ai_actions=ai_actions,
        fleet_actions=fleet_actions,
        planned_research_rows=merged_research_rows,
        prev_waits=prev_loan_waits,
        merchant_status=m_status,
        now_ts=now_wall,
        persist=record_conflicts,
    )
    _persist_hybrid_post_plan_state(
        ctx,
        ledgers,
        enriched_state,
        active_plan_result,
        ai_actions=ai_actions,
        cfg=cfg,
        field_conflicts=field_conflicts,
        inbound_cargo=inbound_cargo,
        cleared_overflow_pids=cleared_overflow_pids,
        record_conflicts=record_conflicts,
        on_persist_runtime_state=on_persist_runtime_state,
    )
    return _finalize_hybrid_plan(
        ctx,
        enriched_state,
        active_plan_result,
        cfg,
        ai_actions,
        fleet_actions,
        throttle_actions,
        sp_status=sp_status,
        merchant_status=m_status,
        now_wall=now_wall,
    )


def _finalize_hybrid_plan(
    ctx: BridgeContext,
    enriched_state: GameState,
    active_plan_result: Mapping[str, object],
    cfg: StrategyConfig,
    ai_actions: Sequence[PlannedAction],
    fleet_actions: Sequence[PlannedAction],
    throttle_actions: Sequence[PlannedAction],
    *,
    sp_status: Mapping[str, object] | None = None,
    merchant_status: Mapping[str, object] | None = None,
    now_wall: float | None = None,
) -> list[PlannedAction]:
    eff_now = time.time() if now_wall is None else now_wall
    hostile_acts: list[PlannedAction] = []
    if (act_planet := enriched_state.active_planet()) is not None:
        append_hostile_escape_actions(enriched_state, act_planet, cfg, hostile_acts, now_ts=eff_now)
    p0_esc_pids = {int(a.planet_id) for a in hostile_acts if a.kind == "ESCAPE_FLIGHT" and a.priority == "P0"}
    eff_fleet = (
        [
            a
            for a in fleet_actions
            if not (a.kind == "ESCAPE_FLIGHT" and a.priority != "P0" and int(a.planet_id) in p0_esc_pids)
        ]
        if p0_esc_pids
        else list(fleet_actions)
    )
    pre = [
        *hostile_acts,
        *ai_actions,
        *plan_hybrid_abandon_actions(enriched_state, cfg),
        *eff_fleet,
        *throttle_actions,
    ]
    pre.extend(plan_teleporter_pair_actions(enriched_state, cfg, existing_plan=pre))
    m_status = get_merchant_status(ctx, now_ts=eff_now) if merchant_status is None else merchant_status
    m_acts = plan_merchant_actions(
        enriched_state,
        cfg,
        existing_plan=pre,
        merchant_status=m_status,
        ai_plan_result=active_plan_result,
        now_ts=eff_now,
    )
    eff_sp = get_space_pass_status(ctx, now_ts=eff_now) if sp_status is None else sp_status
    sp_acts = plan_bridge_space_pass_and_research(
        enriched_state,
        cfg,
        space_pass_status=eff_sp,
        merchant_status=m_status,
        ai_plan_result=active_plan_result,
        existing_plan=pre,
        now_ts=eff_now,
        allow_claim_hold_research=False,
    )
    spec_act = plan_specialization_action(
        enriched_state, specialization_status=get_specialization_planner_status(ctx, now_ts=eff_now), now_ts=eff_now
    )
    filtered = hold_hostile_locked_fleet_actions(
        enriched_state, [*pre, *m_acts, *sp_acts, *([spec_act] if spec_act is not None else [])], now_ts=eff_now
    )
    return dedupe_and_sort_hybrid_actions(enriched_state, filtered, full_events_mode=bool(cfg.full_events_mode))


def _persist_hybrid_post_plan_state(
    ctx: BridgeContext,
    ledgers: LedgerTelemetryService,
    enriched_state: GameState,
    active_plan_result: Mapping[str, object],
    *,
    ai_actions: Sequence[PlannedAction],
    cfg: StrategyConfig,
    field_conflicts: Sequence[Mapping[str, object]],
    inbound_cargo: dict[int, Resources] | None,
    cleared_overflow_pids: set[int],
    record_conflicts: bool,
    on_persist_runtime_state: Callable[[], None] | None,
) -> None:
    if not record_conflicts:
        return
    runtime_dirty = False
    for cpid in cleared_overflow_pids:
        if ctx.metal_overflow_paused_planets.pop(cpid, None) is not None:
            runtime_dirty = True
    ctx.plan_eval.field_conflicts = tuple(c for c in field_conflicts if isinstance(c, Mapping))
    ctx.plan_eval.inbound_cargo = inbound_cargo
    if ledgers.record_adaptive_idle_bucket_locked(
        enriched_state,
        active_plan_result,
        ai_actions=ai_actions,
        cfg=cfg,
        field_conflicts=field_conflicts,
        inbound_cargo_by_planet=inbound_cargo,
    ):
        runtime_dirty = True
    if runtime_dirty and on_persist_runtime_state is not None:
        on_persist_runtime_state()


def review_queue_metal_status(
    ctx: BridgeContext,
    ledgers: LedgerTelemetryService,
    planet_id: int,
    pending_mq: Sequence[Mapping[str, object]],
    *,
    evaluate_gate_fn: Callable[[GameState, StrategyConfig], Mapping[str, object]],
) -> dict[str, object]:
    """Inspect Blast furnace Metal production vs pinned queue position on `planet_id`."""
    if ctx.last_state is None or not pending_mq:
        return {"checked": False, "summary": ""}
    enriched = ledgers.attach_raid_stats(ctx.last_state)
    planet = (
        next((p for p in enriched.planets if p.planet_id == planet_id), None)
        if planet_id > 0
        else enriched.active_planet()
    )
    if planet is None:
        return {"checked": False, "summary": ""}
    b2_lvl = planet.building_level(2)
    cur_b2_pct = max(0, min(100, safe_api_int(planet.economy_rates.get("resource2", 100), 100)))
    gate = evaluate_gate_fn(enriched, ctx.strategy_config)
    in_ai_planner = gate.get("effective_planner_mode") == "ai_planner"
    merged, _ = merge_manual_queue_actions(
        enriched, [], pending_mq, config=ctx.strategy_config, reconcile_metal_production=not in_ai_planner
    )
    p_acts = [a for a in merged if a.planet_id == planet.planet_id]
    bf_throttle = next(
        (a for a in p_acts if a.manual_queue_id is None and a.kind == "THROTTLE_BUILDING" and a.target_id == 2),
        None,
    )
    pinned_needs_metal = any(a.manual_queue_id is not None and safe_api_int(a.missing.metal, 0) > 0 for a in p_acts)
    scheduled_pct = safe_api_int(bf_throttle.target_level, cur_b2_pct) if bf_throttle is not None else None
    if in_ai_planner and pinned_needs_metal:
        summary_txt = "Blast furnace controlled exclusively by AI-Planner (+ 100% Metal overflow guard)"
    elif scheduled_pct is not None:
        summary_txt = (
            f"Metal production scheduled: Blast furnace {cur_b2_pct}% -> {scheduled_pct}%"
            if scheduled_pct > 0
            else "Blast furnace held at 0% until earlier Pig iron item completes"
        )
    elif any(a.manual_queue_id is not None and "[Metal production queued after" in str(a.reason or "") for a in p_acts):
        summary_txt = "Metal production queued after earlier Pig iron item completes"
    elif pinned_needs_metal and b2_lvl <= 0:
        summary_txt = "Warning: pinned item needs Metal, and Colony has no Blast furnace (b2=0)"
    elif pinned_needs_metal and cur_b2_pct > 0:
        summary_txt = f"Metal production active (Blast furnace {cur_b2_pct}%)"
    else:
        summary_txt = ""
    return {
        "checked": True,
        "planet_id": planet.planet_id,
        "planet_coords": planet.coords,
        "blast_furnace_level": b2_lvl,
        "current_blast_furnace_pct": cur_b2_pct,
        "scheduled_blast_furnace_pct": scheduled_pct,
        "pinned_needs_metal": pinned_needs_metal,
        "summary": summary_txt,
    }


def record_manual_queue_metal_review(
    ctx: BridgeContext,
    ledgers: LedgerTelemetryService,
    queue_items: Sequence[Mapping[str, object]],
    *,
    evaluate_gate_fn: Callable[[GameState, StrategyConfig], Mapping[str, object]],
) -> list[dict[str, object]]:
    """Compute per-planet Blast furnace Metal production reviews across `queue_items`."""
    if ctx.last_state is None or not queue_items:
        return []
    pids = dict.fromkeys(safe_api_int(item.get("planet_id"), 0) for item in queue_items)
    return [
        review_queue_metal_status(ctx, ledgers, pid, queue_items, evaluate_gate_fn=evaluate_gate_fn) for pid in pids
    ]
