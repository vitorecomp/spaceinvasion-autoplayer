"""Hybrid AI-Planner action synthesis, manual queue merge, and queue-position Metal review helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import math
import time

from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlannedAction, Resources
from backend.planner import ai as ai_mod
from backend.planner.heuristics import (
    hold_program_steps_for_p1_raid_cargo,
    merge_manual_queue_actions,
    plan_ai_blast_furnace_throttles,
    plan_fleet_and_attack_actions,
    select_planets_and_abandon_actions,
)
from backend.planner.heuristics._assembly_guards import (
    append_hostile_escape_actions,
    hold_hostile_locked_fleet_actions,
)
from backend.planner.merchant import plan_merchant_actions
from backend.planner.space_pass import plan_space_pass_claim_actions
from backend.planner.specialization import plan_specialization_action
from backend.planner.teleporter_program import plan_teleporter_pair_actions
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import safe_api_float, safe_api_int
from backend.runtime.bridge._plan_helpers import (
    collect_early_transport_needs,
    dedupe_and_sort_hybrid_actions,
    extract_ai_resource_targets,
    extract_spare_pct,
    filter_demolish_actions,
)
from backend.runtime.bridge._space_pass import get_space_pass_status
from backend.runtime.bridge.ledgers import LedgerTelemetryService
from backend.runtime.bridge.merchant_status import get_merchant_status
from backend.runtime.bridge.specialization import get_specialization_planner_status


def _build_adaptive_inputs(
    ledgers: LedgerTelemetryService,
    enriched_state: GameState,
    active_plan_result: Mapping[str, object],
    adaptive_on: bool,
) -> tuple[dict[int, Resources] | None, dict[int, float] | None, float | None, dict[str, object] | None]:
    if not adaptive_on:
        return None, None, None, None
    inbound_cargo = dict(ai_mod.compute_inbound_friendly_cargo_by_planet(enriched_state))
    in_prog_rem = dict(ai_mod.compute_in_progress_build_rem_by_planet(enriched_state))
    raw_res_rem = ai_mod.compute_in_progress_research_rem_seconds(enriched_state)
    in_prog_res_rem: float | None = (
        max(0.0, float(raw_res_rem))
        if isinstance(raw_res_rem, (int, float)) and not isinstance(raw_res_rem, bool) and math.isfinite(raw_res_rem)
        else None
    )
    transport_demand: dict[str, object] | None = None
    raw_td = active_plan_result.get("transport_demand")
    if isinstance(raw_td, Mapping):
        transport_demand = dict(raw_td)
        td_rt = max(0.25, safe_api_float(transport_demand.get("round_trips_per_hour", 2.5), 2.5))
        transport_demand["realized_utilization"] = ledgers.recompute_transport_utilization_locked(rt_per_hour=td_rt)
        transport_demand["infra_cargo_ordered_last_hour"] = ledgers.get_infra_cargo_ordered_last_hour_locked()
    return inbound_cargo, in_prog_rem, in_prog_res_rem, transport_demand


def _plan_hybrid_abandon_actions(state: GameState, cfg: StrategyConfig) -> list[PlannedAction]:
    abandon_actions: list[PlannedAction] = []
    active_p = state.active_planet() or (state.planets[0] if state.planets else None)
    if active_p is not None:
        select_planets_and_abandon_actions(state, active_p, cfg, abandon_actions)
    return abandon_actions


def _resolve_hybrid_attack_telemetry(
    ledgers: LedgerTelemetryService,
    enriched_state: GameState,
    active_plan_result: Mapping[str, object],
    adaptive_on: bool,
    on_compute_live_attack_telemetry: Callable[[GameState], dict[str, object]] | None,
) -> Mapping[str, object]:
    raw_atk_tel = active_plan_result.get("attack_telemetry")
    atk_tel: Mapping[str, object] = (
        raw_atk_tel
        if isinstance(raw_atk_tel, Mapping)
        else (on_compute_live_attack_telemetry(enriched_state) if on_compute_live_attack_telemetry is not None else {})
    )
    return ledgers.overlay_realized_loot_locked(atk_tel) if adaptive_on else atk_tel


def _idle_complete_pids_for_starbase(
    enriched_state: GameState,
    active_plan_result: Mapping[str, object],
    ai_actions: Sequence[PlannedAction],
    cfg: StrategyConfig,
    *,
    field_conflicts: Sequence[Mapping[str, object]],
    inbound_cargo: Mapping[int, Resources] | None,
) -> frozenset[int]:
    if (
        str(cfg.planner_valuation or "starbase").strip().lower() != "starbase"
        or not isinstance(active_plan_result, Mapping)
        or not active_plan_result
    ):
        return frozenset()
    diag = ai_mod.diagnose_ai_colony_idle_states(
        enriched_state,
        active_plan_result,
        ai_actions=ai_actions,
        config=cfg,
        field_conflicts=field_conflicts,
        inbound_cargo_by_planet=inbound_cargo,
    )
    raw_cols = diag.get("colonies")
    if not isinstance(raw_cols, Sequence) or isinstance(raw_cols, (str, bytes)):
        return frozenset()
    return frozenset(
        pid_v
        for row in raw_cols
        if isinstance(row, Mapping)
        and row.get("state") == "idle_complete"
        and (pid_v := safe_api_int(row.get("planet_id"), 0)) > 0
    )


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
    raw_ai_actions, field_conflicts = ai_mod.reconcile_live_ai_actions(enriched_state, active_plan_result, cfg)
    ai_actions = filter_demolish_actions(enriched_state, raw_ai_actions, active_plan_result)
    if record_conflicts and field_conflicts and on_upsert_field_conflict is not None:
        for conflict in field_conflicts:
            if isinstance(conflict, Mapping):
                on_upsert_field_conflict(conflict)

    reserved_cost, prio_needs = extract_ai_resource_targets(ai_actions)
    reserved_cost, merged_priority_needs = collect_early_transport_needs(
        ctx, enriched_state, active_plan_result, ai_actions, cfg, reserved_cost, prio_needs
    )
    spare_pct = extract_spare_pct(active_plan_result, cfg)
    adaptive_on = bool(cfg.ai_adaptive_execution)
    atk_tel = _resolve_hybrid_attack_telemetry(
        ledgers, enriched_state, active_plan_result, adaptive_on, on_compute_live_attack_telemetry
    )
    inbound_cargo, in_prog_rem, in_prog_res_rem, transport_demand = _build_adaptive_inputs(
        ledgers, enriched_state, active_plan_result, adaptive_on
    )
    spare_budget = ledgers.compute_spare_ship_budget_locked(
        enriched_state,
        spare_pct,
        attack_telemetry=atk_tel,
        reserved_cost=reserved_cost,
        adaptive_execution=adaptive_on,
        config=cfg,
    )
    raw_fleet = plan_fleet_and_attack_actions(
        enriched_state,
        config=cfg,
        scanned_systems=ledgers.get_scanned_systems(),
        transmitter_status=ledgers.get_transmitter_status_locked(),
        building_upgrades=ledgers.get_building_upgrade_status_locked(),
        synth_status=ledgers.get_synth_status_locked(),
        alien_status=ledgers.get_alien_status_locked(),
        existing_plan=ai_actions,
        priority_resource_need=merged_priority_needs,
        spare_budget=spare_budget,
        transport_demand=transport_demand,
    )
    fleet_actions = [a for a in raw_fleet if a.kind != "DEMOLISH_BUILDING"]
    hold_program_steps_for_p1_raid_cargo(enriched_state, ai_actions, fleet_actions)
    cleared_overflow_pids: set[int] = set()
    idle_complete_pids = _idle_complete_pids_for_starbase(
        enriched_state,
        active_plan_result,
        ai_actions,
        cfg,
        field_conflicts=field_conflicts,
        inbound_cargo=inbound_cargo,
    )
    throttle_actions = plan_ai_blast_furnace_throttles(
        enriched_state,
        ai_actions,
        fleet_actions,
        cfg,
        throttle_cooldowns=ledgers.get_throttle_cooldowns(),
        throttle_events=ledgers.get_throttle_events(),
        throttle_toggles_24h=ledgers.get_furnace_toggles_24h(),
        storage_warn_ratio=cfg.storage_warn_ratio,
        metal_overflow_paused=tuple(ctx.metal_overflow_paused_planets.keys()),
        cleared_overflow_pids=cleared_overflow_pids,
        inbound_cargo_by_planet=inbound_cargo,
        in_progress_rem_by_planet=in_prog_rem,
        in_progress_research_rem_seconds=in_prog_res_rem,
        enable_donor_smelting=bool(adaptive_on and transport_demand),
        enable_surplus_smelting=bool(adaptive_on),
        idle_complete_pids=idle_complete_pids,
        ai_plan_result=active_plan_result,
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
        ctx, enriched_state, active_plan_result, cfg, ai_actions, fleet_actions, throttle_actions
    )


def _finalize_hybrid_plan(
    ctx: BridgeContext,
    enriched_state: GameState,
    active_plan_result: Mapping[str, object],
    cfg: StrategyConfig,
    ai_actions: Sequence[PlannedAction],
    fleet_actions: Sequence[PlannedAction],
    throttle_actions: Sequence[PlannedAction],
) -> list[PlannedAction]:
    now_wall = time.time()
    hostile_acts: list[PlannedAction] = []
    if (act_planet := enriched_state.active_planet()) is not None:
        append_hostile_escape_actions(enriched_state, act_planet, cfg, hostile_acts, now_ts=now_wall)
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
        *_plan_hybrid_abandon_actions(enriched_state, cfg),
        *eff_fleet,
        *throttle_actions,
    ]
    pre.extend(plan_teleporter_pair_actions(enriched_state, cfg, existing_plan=pre))
    m_status = get_merchant_status(ctx, now_ts=now_wall)
    m_acts = plan_merchant_actions(
        enriched_state,
        cfg,
        existing_plan=pre,
        merchant_status=m_status,
        ai_plan_result=active_plan_result,
        now_ts=now_wall,
    )
    sp_status = get_space_pass_status(ctx, now_ts=now_wall)
    sp_acts = plan_space_pass_claim_actions(
        enriched_state,
        cfg,
        space_pass_status=sp_status,
        merchant_status=m_status,
        ai_plan_result=active_plan_result,
        now_ts=now_wall,
    )
    spec_status = get_specialization_planner_status(ctx, now_ts=now_wall)
    spec_act = plan_specialization_action(enriched_state, specialization_status=spec_status, now_ts=now_wall)
    all_acts = [*pre, *m_acts, *sp_acts, *([spec_act] if spec_act is not None else [])]
    return dedupe_and_sort_hybrid_actions(
        enriched_state, hold_hostile_locked_fleet_actions(enriched_state, all_acts, now_ts=now_wall)
    )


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
    deferred_metal = any(
        a.manual_queue_id is not None and "[Metal production queued after" in str(a.reason or "") for a in p_acts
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
    elif deferred_metal:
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
    seen_pids = dict.fromkeys(safe_api_int(item.get("planet_id"), 0) for item in queue_items)
    return [
        review_queue_metal_status(ctx, ledgers, pid, queue_items, evaluate_gate_fn=evaluate_gate_fn)
        for pid in seen_pids
    ]
