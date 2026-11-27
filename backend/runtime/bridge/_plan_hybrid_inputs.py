"""Input extraction helpers split from `_plan_hybrid.py` for clean module size."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import math

from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlannedAction, Resources
from backend.planner import ai as ai_mod
from backend.planner.heuristics import (
    hold_program_steps_for_p1_raid_cargo,
    plan_ai_blast_furnace_throttles,
    plan_fleet_and_attack_actions,
    select_planets_and_abandon_actions,
)
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import safe_api_float, safe_api_int
from backend.runtime.bridge.ledgers import LedgerTelemetryService


def build_adaptive_inputs(
    ledgers: LedgerTelemetryService,
    enriched_state: GameState,
    active_plan_result: Mapping[str, object],
    adaptive_on: bool,
) -> tuple[dict[int, Resources] | None, dict[int, float] | None, float | None, dict[str, object] | None]:
    """Build inbound cargo, in-progress build/research ETAs, and transport utilization."""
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


def plan_hybrid_abandon_actions(state: GameState, cfg: StrategyConfig) -> list[PlannedAction]:
    """Compute colony abandon recommendations for the active hybrid state."""
    abandon_actions: list[PlannedAction] = []
    active_p = state.active_planet() or (state.planets[0] if state.planets else None)
    if active_p is not None:
        select_planets_and_abandon_actions(state, active_p, cfg, abandon_actions)
    return abandon_actions


def resolve_hybrid_attack_telemetry(
    ledgers: LedgerTelemetryService,
    enriched_state: GameState,
    active_plan_result: Mapping[str, object],
    adaptive_on: bool,
    on_compute_live_attack_telemetry: Callable[[GameState], dict[str, object]] | None,
) -> Mapping[str, object]:
    """Overlay realized 24h loot telemetry onto AI-Planner attack telemetry when adaptive is enabled."""
    raw_atk_tel = active_plan_result.get("attack_telemetry")
    atk_tel: Mapping[str, object] = (
        raw_atk_tel
        if isinstance(raw_atk_tel, Mapping)
        else (on_compute_live_attack_telemetry(enriched_state) if on_compute_live_attack_telemetry is not None else {})
    )
    return ledgers.overlay_realized_loot_locked(atk_tel) if adaptive_on else atk_tel


def idle_complete_pids_for_starbase(
    enriched_state: GameState,
    active_plan_result: Mapping[str, object],
    ai_actions: Sequence[PlannedAction],
    cfg: StrategyConfig,
    *,
    field_conflicts: Sequence[Mapping[str, object]],
    inbound_cargo: Mapping[int, Resources] | None,
) -> frozenset[int]:
    """Return planet IDs classified `idle_complete` under starbase valuation."""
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


def plan_hybrid_fleet_and_throttles(
    ctx: BridgeContext,
    ledgers: LedgerTelemetryService,
    enriched_state: GameState,
    active_plan_result: Mapping[str, object],
    cfg: StrategyConfig,
    *,
    ai_actions: list[PlannedAction],
    field_conflicts: Sequence[Mapping[str, object]],
    inbound_cargo: dict[int, Resources] | None,
    in_prog_rem: dict[int, float] | None,
    in_prog_res_rem: float | None,
    transport_demand: dict[str, object] | None,
    adaptive_on: bool,
    reserved_cost: Resources,
    merged_priority_needs: Mapping[int, object],
    spare_pct: Mapping[str, float] | float,
    on_compute_live_attack_telemetry: Callable[[GameState], dict[str, object]] | None,
    planned_research_rows: Sequence[Mapping[str, object]] | None = None,
    fleet_fn: Callable[..., list[PlannedAction]] | None = None,
    throttle_fn: Callable[..., list[PlannedAction]] | None = None,
) -> tuple[list[PlannedAction], list[PlannedAction], set[int]]:
    """Synthesize spare-budget fleet/attack steps, Blast furnace throttles, and idle-complete overrides."""
    atk_tel = resolve_hybrid_attack_telemetry(
        ledgers, enriched_state, active_plan_result, adaptive_on, on_compute_live_attack_telemetry
    )
    spare_budget = ledgers.compute_spare_ship_budget_locked(
        enriched_state,
        spare_pct,
        attack_telemetry=atk_tel,
        reserved_cost=reserved_cost,
        adaptive_execution=adaptive_on,
        config=cfg,
    )
    eff_fleet_fn = fleet_fn or plan_fleet_and_attack_actions
    eff_throttle_fn = throttle_fn or plan_ai_blast_furnace_throttles
    raw_fleet = eff_fleet_fn(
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
        planned_research_rows=planned_research_rows,
    )
    fleet_actions = [a for a in raw_fleet if a.kind != "DEMOLISH_BUILDING"]
    hold_program_steps_for_p1_raid_cargo(enriched_state, ai_actions, fleet_actions)
    cleared_overflow_pids: set[int] = set()
    idle_complete_pids = idle_complete_pids_for_starbase(
        enriched_state,
        active_plan_result,
        ai_actions,
        cfg,
        field_conflicts=field_conflicts,
        inbound_cargo=inbound_cargo,
    )
    throttle_actions = eff_throttle_fn(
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
    return fleet_actions, throttle_actions, cleared_overflow_pids
