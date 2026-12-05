"""Galaxy scan, Spy scouting, Colonize, Transport/Station tiering, Recycle, and Attack mission planner."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import TypeVar

from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlanetState
from backend.core.open_price import open_price_night_pricing_scope
from backend.planner.heuristics._common import _safe_strategy_int
from backend.planner.heuristics._fleet_assembly import (
    _KEPT_RAIDS_BEYOND_CAP as _KEPT_RAIDS_BEYOND_CAP,
)
from backend.planner.heuristics._fleet_assembly import (
    _keep_harvest_actions as _keep_harvest_actions,
)
from backend.planner.heuristics._fleet_assembly import finalize_combat_plan
from backend.planner.heuristics._fleet_context import _build_fleet_context, _EventPlanetEntry, _FleetContext
from backend.planner.heuristics._fleet_event_flights import is_event_flight_p1, plan_event_planet_flights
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
from backend.planner.heuristics._fleet_slots import _SlotReservations, _spy_demand_planet_ids
from backend.planner.heuristics._fleet_spy_hygiene import (
    apply_strict_spy_slot_gating as _apply_strict_spy_slot_gating,
)
from backend.planner.heuristics._fleet_targets import _collect_target_candidates, _SpySortKey
from backend.planner.heuristics._types import PlannedAction

_SpyKT = TypeVar("_SpyKT", _SpySortKey, _ColonySpySortKey)

__all__ = ["_plan_combat_and_raid_actions"]


def _hold_spies_for_event_flights(
    entries: list[tuple[_SpyKT, PlannedAction]],
    ctx: _FleetContext,
    ev_slot_res: Mapping[int, int],
    kept_by_pid: dict[int, int],
) -> list[tuple[_SpyKT, PlannedAction]]:
    out: list[tuple[_SpyKT, PlannedAction]] = []
    for sk, act in entries:
        ev_r = max(0, int(ev_slot_res.get(act.planet_id, 0)))
        if act.executable_now and ev_r > 0:
            p_obj = ctx.planet_by_id.get(act.planet_id, ctx.pools.origin)
            used = ctx.used_slots_for(p_obj)
            max_c = ctx.max_slots_for(p_obj)
            save_r = ctx.save_res_for(p_obj)
            already = kept_by_pid.get(act.planet_id, 0)
            if used + already + ev_r >= max_c - save_r:
                rsn = act.reason
                if "event fleets" not in rsn.lower() and "full events" not in rsn.lower():
                    rsn = f"{rsn} [Hold: Fleet slot reserved for event fleets ({used}/{max_c} in flight, {ev_r} reserved)]"
                out.append(((1, sk[1], sk[2], sk[3]), replace(act, executable_now=False, reason=rsn)))
                continue
            kept_by_pid[act.planet_id] = already + 1
        out.append((sk, act))
    return out


def _count_exec_slots_by_pid(*action_groups: Sequence[PlannedAction]) -> dict[int, int]:
    counts: dict[int, int] = {}
    for group in action_groups:
        for act in group:
            if act.executable_now:
                counts[act.planet_id] = counts.get(act.planet_id, 0) + 1
    return counts


def _plan_p2_event_flights(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    event_entries: Sequence[_EventPlanetEntry],
    slots: _SlotReservations,
    transport_actions: Sequence[PlannedAction],
    colonize_actions: Sequence[tuple[_ColonizeSortKey, PlannedAction]],
    station_actions: Sequence[PlannedAction],
    harvest_actions: Sequence[tuple[_HarvestSortKey, PlannedAction]],
    colony_spy_actions: Sequence[tuple[_ColonySpySortKey, PlannedAction]],
    spy_actions: Sequence[tuple[_SpySortKey, PlannedAction]],
) -> list[PlannedAction]:
    non_spy_used = _count_exec_slots_by_pid(
        transport_actions,
        [act for _, act in colonize_actions],
        station_actions,
        [act for _, act in harvest_actions],
    )
    top_col_spies = [act for _, act in sorted(colony_spy_actions, key=lambda item: item[0])[:2]]
    top_spies = [act for _, act in sorted(spy_actions, key=lambda item: item[0])[:2]]
    spy_used = _count_exec_slots_by_pid(top_col_spies, top_spies)
    planned, _ = plan_event_planet_flights(
        state,
        cfg,
        ctx,
        event_entries,
        slots,
        extra_used_slots=non_spy_used,
        committed_spy_slots=spy_used,
    )
    return planned


def _plan_p1_event_flights(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    event_entries: Sequence[_EventPlanetEntry],
    base_slots: _SlotReservations,
    colony_spy_actions: list[tuple[_ColonySpySortKey, PlannedAction]],
    spy_actions: list[tuple[_SpySortKey, PlannedAction]],
) -> tuple[
    list[PlannedAction],
    _SlotReservations,
    list[tuple[_ColonySpySortKey, PlannedAction]],
    list[tuple[_SpySortKey, PlannedAction]],
]:
    event_flight_actions, ev_slot_res = plan_event_planet_flights(state, cfg, ctx, event_entries, base_slots)
    if ev_slot_res:
        base_slots = replace(base_slots, event_res_by_planet=ev_slot_res)
        kept_spies: dict[int, int] = {}
        colony_spy_actions = _hold_spies_for_event_flights(colony_spy_actions, ctx, ev_slot_res, kept_spies)
        spy_actions = _hold_spies_for_event_flights(spy_actions, ctx, ev_slot_res, kept_spies)
    return event_flight_actions, base_slots, colony_spy_actions, spy_actions


def _prepare_spy_and_base_slots(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    raw_col_spies: list[tuple[_ColonySpySortKey, PlannedAction]],
    raw_spies: list[tuple[_SpySortKey, PlannedAction]],
) -> tuple[list[tuple[_ColonySpySortKey, PlannedAction]], list[tuple[_SpySortKey, PlannedAction]], _SlotReservations]:
    res_spy_cfg = max(0, _safe_strategy_int(getattr(cfg, "reserved_spy_slots", 1), 1))
    spy_only_res = bool(getattr(cfg, "spy_reserved_slots_only", False))
    full_ev = bool(getattr(cfg, "full_events_mode", False))
    col_spies, spies = _apply_strict_spy_slot_gating(
        ctx, res_spy_cfg, spy_only_res, raw_col_spies, raw_spies, full_events_mode=full_ev, cfg=cfg
    )
    all_spy_pids = _spy_demand_planet_ids(cfg, spies, col_spies)
    base_slots = build_yardstick_base_slots(state, cfg, ctx, res_spy_cfg, spy_only_res, all_spy_pids)
    return col_spies, spies, base_slots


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
    with open_price_night_pricing_scope(bool(cfg.open_price_night_pricing), full_boost=bool(cfg.full_boost_enabled)):
        if (
            ctx := _build_fleet_context(
                state, active, cfg, scanned_systems=scanned_systems, now_ts=now_ts, raid_stats=raid_stats
            )
        ) is None:
            return []
        scanned = _collect_target_candidates(cfg, ctx)
        colony_spy_actions, spy_actions, base_slots = _prepare_spy_and_base_slots(
            state, cfg, ctx, scanned.colony_spy_actions, scanned.spy_actions
        )
        primary_entries, stage0_entries = partition_stage0_entries(state, cfg, ctx, scanned.attack_entries)
        ev_is_p1 = is_event_flight_p1(state, cfg, now_ts=ctx.ref_now)
        event_flight_actions: list[PlannedAction] = []
        if ev_is_p1:
            event_flight_actions, base_slots, colony_spy_actions, spy_actions = _plan_p1_event_flights(
                state, cfg, ctx, scanned.event_planet_entries, base_slots, colony_spy_actions, spy_actions
            )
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
            state, cfg, ctx, slots, scanned.debris_entries, primary_entries, raid_payloads=raid_payloads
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
        if not ev_is_p1:
            event_flight_actions = _plan_p2_event_flights(
                state,
                cfg,
                ctx,
                scanned.event_planet_entries,
                slots,
                transport_actions,
                colonize_actions,
                station_actions,
                harvest_actions,
                colony_spy_actions,
                spy_actions,
            )
        return finalize_combat_plan(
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
            raid_payloads=raid_payloads,
            event_flight_actions=event_flight_actions,
        )
