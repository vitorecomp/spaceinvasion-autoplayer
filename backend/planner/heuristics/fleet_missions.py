"""Galaxy scan, Spy scouting, Colonize, Transport/Station tiering, Recycle, and Attack mission planner."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlanetState
from backend.core.open_price import open_price_night_pricing_scope
from backend.core.raid_slots import keep_slots_for_large_raids
from backend.planner.heuristics._common import _safe_strategy_int
from backend.planner.heuristics._fleet_assembly import (
    _KEPT_RAIDS_BEYOND_CAP as _KEPT_RAIDS_BEYOND_CAP,
)
from backend.planner.heuristics._fleet_assembly import _assemble_fleet_output
from backend.planner.heuristics._fleet_assembly import (
    _keep_harvest_actions as _keep_harvest_actions,
)
from backend.planner.heuristics._fleet_context import _build_fleet_context, _FleetContext
from backend.planner.heuristics._fleet_harvest import _HarvestSortKey, _plan_unified_harvest
from backend.planner.heuristics._fleet_harvest_demand import build_yardstick_base_slots
from backend.planner.heuristics._fleet_harvest_stage0 import append_stage0_idle_raids, partition_stage0_entries
from backend.planner.heuristics._fleet_helper_builds import (
    _build_colony_ship_action,
    _build_designated_probe_action,
    _ColonizeSortKey,
    _ColonySpySortKey,
)
from backend.planner.heuristics._fleet_mission_tiers import gate_harvest_tier, plan_pre_harvest_tiers
from backend.planner.heuristics._fleet_scan_plan import _plan_tutorial_recycle_result
from backend.planner.heuristics._fleet_slots import (
    _apply_strict_spy_slot_gating,
    _spy_demand_planet_ids,
)
from backend.planner.heuristics._fleet_targets import _collect_target_candidates, _SpySortKey
from backend.planner.heuristics._types import PlannedAction

__all__ = ["_plan_combat_and_raid_actions"]


def _finalize_combat_plan(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    *,
    colony_spy_actions: list[tuple[_ColonySpySortKey, PlannedAction]],
    spy_actions: list[tuple[_SpySortKey, PlannedAction]],
    transport_actions: list[PlannedAction],
    colonize_actions: list[tuple[_ColonizeSortKey, PlannedAction]],
    station_actions: list[PlannedAction],
    colony_ship_build_act: PlannedAction | None,
    designated_probe_build_act: PlannedAction | None,
    harvest_actions: list[tuple[_HarvestSortKey, PlannedAction]],
) -> list[PlannedAction]:
    planned = _assemble_fleet_output(
        state,
        cfg,
        ctx,
        colony_spy_actions=colony_spy_actions,
        spy_actions=spy_actions,
        transport_actions=transport_actions,
        colonize_actions=colonize_actions,
        station_actions=station_actions,
        colony_ship_build_act=colony_ship_build_act,
        designated_probe_build_act=designated_probe_build_act,
        harvest_actions=harvest_actions,
    )
    return keep_slots_for_large_raids(
        planned,
        {p.planet_id: ctx.used_slots_for(p) for p in state.planets},
        {p.planet_id: max(0, ctx.max_slots_for(p) - ctx.save_res_for(p)) for p in state.planets},
        state=state,
    )


def _plan_combat_and_raid_actions(
    state: GameState,
    active: PlanetState,
    cfg: StrategyConfig,
    *,
    scanned_systems: Mapping[str, float] | None = None,
    now_ts: float | None = None,
    raid_stats: Mapping[str, object] | None = None,
    existing_plan: Sequence[PlannedAction] = (),
    priority_resource_need: Mapping[int, object] | None = None,
    resource_weights: Mapping[str, float] | None = None,
    planned_research_rows: Sequence[Mapping[str, object]] | None = None,
) -> list[PlannedAction]:
    """Plan Galaxy exploration sweep, Spy probe scouting, Space Rubble recycling, and scored Attack targets."""
    if state.tutorial is not None and state.tutorial.can_complete:
        return []
    with open_price_night_pricing_scope(bool(getattr(cfg, "open_price_night_pricing", False))):
        if (
            ctx := _build_fleet_context(
                state, active, cfg, scanned_systems=scanned_systems, now_ts=now_ts, raid_stats=raid_stats
            )
        ) is None:
            return []
        scanned = _collect_target_candidates(cfg, ctx)
        res_spy_cfg = max(0, _safe_strategy_int(getattr(cfg, "reserved_spy_slots", 1), 1))
        spy_only_res = bool(getattr(cfg, "spy_reserved_slots_only", False))
        colony_spy_actions, spy_actions = _apply_strict_spy_slot_gating(
            ctx, res_spy_cfg, spy_only_res, scanned.colony_spy_actions, scanned.spy_actions
        )
        all_spy_planet_ids = _spy_demand_planet_ids(cfg, spy_actions, colony_spy_actions)
        primary_entries, stage0_entries = partition_stage0_entries(state, cfg, ctx, scanned.attack_entries)
        base_slots = build_yardstick_base_slots(state, cfg, ctx, res_spy_cfg, spy_only_res, all_spy_planet_ids)
        slots, transport_actions, colonize_actions, station_actions, low_dispatched, raid_payloads = (
            plan_pre_harvest_tiers(
                state,
                cfg,
                ctx,
                base_slots,
                primary_entries,
                scanned.debris_entries,
                scanned.colonize_actions,
                existing_plan,
                priority_resource_need,
                resource_weights,
                planned_research_rows,
            )
        )
        recycle_actions, scored_attacks = _plan_unified_harvest(
            state,
            cfg,
            ctx,
            slots,
            scanned.debris_entries,
            primary_entries,
            raid_payloads=raid_payloads,
        )
        if (tut_rec_result := _plan_tutorial_recycle_result(cfg, ctx, recycle_actions)) is not None:
            return tut_rec_result
        harvest_actions = gate_harvest_tier(ctx, slots, scored_attacks, recycle_actions, low_dispatched)
        append_stage0_idle_raids(
            state,
            cfg,
            ctx,
            slots,
            stage0_entries,
            harvest_actions=harvest_actions,
            transport_actions=transport_actions,
            station_actions=station_actions,
            low_dispatched=low_dispatched,
            resource_weights=resource_weights,
        )
        return _finalize_combat_plan(
            state,
            cfg,
            ctx,
            colony_spy_actions=colony_spy_actions,
            spy_actions=spy_actions,
            transport_actions=transport_actions,
            colonize_actions=colonize_actions,
            station_actions=station_actions,
            colony_ship_build_act=_build_colony_ship_action(state, active, cfg, ctx),
            designated_probe_build_act=_build_designated_probe_action(state, cfg, ctx),
            harvest_actions=harvest_actions,
        )
