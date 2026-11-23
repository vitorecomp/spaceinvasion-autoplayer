"""Galaxy scan, Spy scouting, Colonize, Transport/Station tiering, Recycle, and Attack mission planner."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace

from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlanetState
from backend.core.raid_slots import keep_slots_for_large_raids
from backend.planner.heuristics._common import _safe_strategy_int
from backend.planner.heuristics._fleet_context import _build_fleet_context, _FleetContext
from backend.planner.heuristics._fleet_harvest import _HarvestSortKey, _plan_unified_harvest
from backend.planner.heuristics._fleet_helper_builds import (
    _build_colony_ship_action,
    _build_designated_probe_action,
    _ColonizeSortKey,
    _ColonySpySortKey,
)
from backend.planner.heuristics._fleet_raid_pairs import _AttackWorkPayload, plan_raid_pairs
from backend.planner.heuristics._fleet_scan_plan import (
    _next_spiral_scan_action,
    _plan_tutorial_recycle_result,
)
from backend.planner.heuristics._fleet_slots import (
    _apply_strict_spy_slot_gating,
    _gate_colonize_tier,
    _gate_station_tier,
    _gate_transport_tier,
    _SlotReservations,
    _spy_demand_planet_ids,
)
from backend.planner.heuristics._fleet_targets import (
    _collect_target_candidates,
    _SpySortKey,
)
from backend.planner.heuristics._hub_convoy import plan_hub_convoys
from backend.planner.heuristics._types import PlannedAction

__all__ = ["_plan_combat_and_raid_actions"]

_KEPT_RAIDS_BEYOND_CAP: int = 3


def _keep_harvest_actions(
    harvest_actions: Sequence[tuple[_HarvestSortKey, PlannedAction]], harvest_cap: int
) -> list[PlannedAction]:
    """Keep the first `harvest_cap` harvest actions, plus the best raids the cap would cut.

    The list is sorted ready-first. With many recycling runs ahead of it, a raid that waits for a
    slot used to vanish from the plan, so neither the operator nor the plan evaluation samples could
    see what the cargo fleet was waiting to do.
    """
    kept = [act for _, act in harvest_actions[:harvest_cap]]
    cut_raids = sorted(
        (item for item in harvest_actions[harvest_cap:] if item[1].kind == "ATTACK"),
        key=lambda item: item[0][1:],
    )
    kept.extend(act for _, act in cut_raids[:_KEPT_RAIDS_BEYOND_CAP])
    return kept


def _maybe_tutorial_bootstrap_scan(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    spy_actions: Sequence[tuple[_SpySortKey, PlannedAction]],
    harvest_actions: Sequence[tuple[_HarvestSortKey, PlannedAction]],
) -> PlannedAction | None:
    if (ctx.tutorial_fight_pending or ctx.tutorial_spy_pending) and not spy_actions and not harvest_actions:
        return _next_spiral_scan_action(state, cfg, ctx)
    return None


def _assemble_fleet_output(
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
    """Assemble final ordered fleet mission actions according to tutorial, tier, and scan fallbacks."""
    if ctx.tutorial_spy_pending and spy_actions:
        spy_actions.sort(key=lambda item: item[0])
        out_tut_spy = [act for _, act in spy_actions[:3]]
        if designated_probe_build_act is not None:
            out_tut_spy.insert(0, designated_probe_build_act)
        if colony_ship_build_act is not None:
            out_tut_spy.insert(0, colony_ship_build_act)
        return out_tut_spy

    tut_boot_scan = _maybe_tutorial_bootstrap_scan(state, cfg, ctx, spy_actions, harvest_actions)

    if (
        transport_actions
        or station_actions
        or colonize_actions
        or colony_spy_actions
        or colony_ship_build_act is not None
        or harvest_actions
    ):
        out_actions: list[PlannedAction] = []
        if colony_spy_actions:
            colony_spy_actions.sort(key=lambda item: item[0])
            out_actions.extend(act for _, act in colony_spy_actions[:2])
        if spy_actions:
            spy_actions.sort(key=lambda item: item[0])
            out_actions.extend(act for _, act in spy_actions[:2])
        if transport_actions:
            out_actions.extend(transport_actions)
        if colonize_actions:
            colonize_actions.sort(key=lambda item: item[0])
            out_actions.extend(act for _, act in colonize_actions)
        if station_actions:
            out_actions.extend(station_actions)
        if colony_ship_build_act is not None:
            out_actions.append(colony_ship_build_act)
        if designated_probe_build_act is not None:
            out_actions.append(designated_probe_build_act)
        if harvest_actions:
            harvest_actions.sort(key=lambda item: item[0])
            harvest_cap = min(12, max(5, 3 * max(len(ctx.pools.attack_planets), len(ctx.pools.recycler_planets), 1)))
            out_actions.extend(_keep_harvest_actions(harvest_actions, harvest_cap))
        if tut_boot_scan is not None:
            out_actions.append(tut_boot_scan)
        return out_actions

    if spy_actions or colony_spy_actions or designated_probe_build_act is not None:
        out_spy_only: list[PlannedAction] = []
        if colony_ship_build_act is not None:
            out_spy_only.append(colony_ship_build_act)
        if designated_probe_build_act is not None:
            out_spy_only.append(designated_probe_build_act)
        if colony_spy_actions:
            colony_spy_actions.sort(key=lambda item: item[0])
            out_spy_only.extend(act for _, act in colony_spy_actions[:3])
        if spy_actions:
            spy_actions.sort(key=lambda item: item[0])
            out_spy_only.extend(act for _, act in spy_actions[:3])
        if tut_boot_scan is not None:
            out_spy_only.append(tut_boot_scan)
        return out_spy_only

    out_tail: list[PlannedAction] = []
    if colony_ship_build_act is not None:
        out_tail.append(colony_ship_build_act)
    if tut_boot_scan is not None:
        out_tail.append(tut_boot_scan)
    return out_tail


def _collect_raid_hull_reservations(raid_payloads: Sequence[_AttackWorkPayload]) -> dict[int, dict[str, int]]:
    reserved: dict[int, dict[str, int]] = {}
    for payload in raid_payloads:
        for cand in payload.candidates:
            if not cand.can_exec:
                continue
            buf = reserved.setdefault(cand.planet.planet_id, {})
            for sk, qty in cand.ships.items():
                buf[sk] = buf.get(sk, 0) + max(0, qty)
    return reserved


def _gate_hub_convoys(
    cfg: StrategyConfig,
    ctx: _FleetContext,
    slots: _SlotReservations,
    raw_convoys: Sequence[PlannedAction],
    p1_transports: Sequence[PlannedAction],
    tr_res_by_planet: dict[int, int],
    col_res_by_planet: Mapping[int, int],
) -> list[PlannedAction]:
    if not raw_convoys:
        return []
    tr_dispatch: dict[int, int] = {}
    for act in p1_transports:
        if act.executable_now:
            tr_dispatch[act.planet_id] = tr_dispatch.get(act.planet_id, 0) + 1
    gated: list[PlannedAction] = []
    allow_tr = bool(getattr(cfg, "allow_transport", False))
    for act_hc in raw_convoys:
        exec_p = ctx.planet_by_id.get(act_hc.planet_id, ctx.pools.origin)
        max_hc = ctx.max_slots_for(exec_p)
        spy_res = slots.spy_res_for(ctx, exec_p)
        col_res = col_res_by_planet.get(exec_p.planet_id, 0)
        slot_idx = ctx.used_slots_for(exec_p) + tr_dispatch.get(exec_p.planet_id, 0)
        rsn = act_hc.reason
        can_hc = bool(act_hc.executable_now and allow_tr)
        if can_hc and slot_idx >= max_hc:
            can_hc = False
            if "in flight" not in rsn.lower():
                rsn += f" [Hold: Fleet slots full ({slot_idx}/{max_hc} in flight)]"
        elif can_hc and spy_res > 0 and slot_idx >= max_hc - spy_res:
            can_hc = False
            if "reserved for spy" not in rsn.lower():
                rsn += (
                    f" [Hold: Fleet slot reserved for Spy probes ({slot_idx}/{max_hc} in flight, {spy_res} reserved)]"
                )
        elif can_hc and col_res > 0 and slot_idx >= max_hc - spy_res - col_res:
            can_hc = False
            if "reserved for colony" not in rsn.lower():
                rsn += (
                    f" [Hold: Fleet slot reserved for Colony ship ({slot_idx}/{max_hc} in flight, {col_res} reserved)]"
                )
        if can_hc:
            tr_dispatch[exec_p.planet_id] = tr_dispatch.get(exec_p.planet_id, 0) + 1
        if allow_tr:
            cur_res = tr_res_by_planet.get(exec_p.planet_id, 0)
            tr_res_by_planet[exec_p.planet_id] = min(cur_res + 1, max(0, max_hc - spy_res))
        gated.append(replace(act_hc, executable_now=can_hc, reason=rsn))
    return gated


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
) -> list[PlannedAction]:
    """Plan Galaxy exploration sweep, Spy probe scouting, Space Rubble recycling, and scored Attack targets."""
    if state.tutorial is not None and state.tutorial.can_complete:
        return []

    ctx = _build_fleet_context(
        state,
        active,
        cfg,
        scanned_systems=scanned_systems,
        now_ts=now_ts,
        raid_stats=raid_stats,
    )
    if ctx is None:
        return []

    designated_probe_build_act = _build_designated_probe_action(state, cfg, ctx)
    colony_ship_build_act = _build_colony_ship_action(state, active, cfg, ctx)
    scanned = _collect_target_candidates(cfg, ctx)

    res_spy_cfg = max(0, _safe_strategy_int(getattr(cfg, "reserved_spy_slots", 1), 1))
    spy_only_res = bool(getattr(cfg, "spy_reserved_slots_only", False))
    colony_spy_actions, spy_actions = _apply_strict_spy_slot_gating(
        ctx, res_spy_cfg, spy_only_res, scanned.colony_spy_actions, scanned.spy_actions
    )
    all_spy_planet_ids = _spy_demand_planet_ids(cfg, spy_actions, colony_spy_actions)
    base_slots = _SlotReservations(res_spy_cfg, spy_only_res, all_spy_planet_ids, {}, {}, {})

    transport_actions, tr_res_by_planet = _gate_transport_tier(
        state, cfg, ctx, base_slots, existing_plan, priority_resource_need
    )
    colonize_actions, col_res_by_planet = _gate_colonize_tier(
        cfg, ctx, base_slots, tr_res_by_planet, scanned.colonize_actions
    )
    raid_payloads = plan_raid_pairs(state, cfg, ctx, scanned.attack_entries)
    raid_ships_by_pid = _collect_raid_hull_reservations(raid_payloads)
    raw_convoys = plan_hub_convoys(
        state,
        cfg,
        existing_plan,
        priority_resource_need=priority_resource_need,
        p1_transports=transport_actions,
        raid_ships_by_pid=raid_ships_by_pid,
    )
    transport_actions.extend(
        _gate_hub_convoys(cfg, ctx, base_slots, raw_convoys, transport_actions, tr_res_by_planet, col_res_by_planet)
    )
    station_actions, st_res_by_planet = _gate_station_tier(
        state, cfg, ctx, base_slots, tr_res_by_planet, col_res_by_planet, existing_plan
    )
    slots = _SlotReservations(
        res_spy_cfg, spy_only_res, all_spy_planet_ids, tr_res_by_planet, col_res_by_planet, st_res_by_planet
    )

    recycle_actions, scored_attacks = _plan_unified_harvest(
        state, cfg, ctx, slots, scanned.debris_entries, scanned.attack_entries, raid_payloads=raid_payloads
    )
    tut_rec_result = _plan_tutorial_recycle_result(cfg, ctx, recycle_actions)
    if tut_rec_result is not None:
        return tut_rec_result

    harvest_actions: list[tuple[_HarvestSortKey, PlannedAction]] = []
    for sk, act in scored_attacks:
        g = slots.gate_non_spy_slot(ctx, act)
        harvest_actions.append(((0 if g.executable_now else 1, sk[1], sk[2], sk[3]), g))
    for sk, act in recycle_actions:
        g = slots.gate_non_spy_slot(ctx, act)
        harvest_actions.append(((0 if g.executable_now else 1, sk[1], sk[2], sk[3]), g))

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
        {p.planet_id: ctx.max_slots_for(p) for p in state.planets},
    )
