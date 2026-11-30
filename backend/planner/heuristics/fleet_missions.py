"""Galaxy scan, Spy scouting, Colonize, Transport/Station tiering, Recycle, and Attack mission planner."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace

from backend.combat.harvest_floor import ReadyHarvestDemand
from backend.combat.slot_yardstick import (
    SLOT_RESERVE_HOLD_NEEDLE,
    format_slot_yardstick_hold_tag,
    parse_reason_rph,
)
from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlanetState
from backend.core.raid_slots import is_priority_raid_slot_action, keep_slots_for_large_raids
from backend.core.standing_save_slots import append_standing_save_relaunch_hold
from backend.planner.heuristics._common import _safe_strategy_int
from backend.planner.heuristics._fleet_assembly import (
    _KEPT_RAIDS_BEYOND_CAP as _KEPT_RAIDS_BEYOND_CAP,
)
from backend.planner.heuristics._fleet_assembly import (
    _assemble_fleet_output,
)
from backend.planner.heuristics._fleet_assembly import (
    _keep_harvest_actions as _keep_harvest_actions,
)
from backend.planner.heuristics._fleet_context import _build_fleet_context, _FleetContext
from backend.planner.heuristics._fleet_harvest import (
    _HarvestSortKey,
    _plan_unified_harvest,
    estimate_ready_harvest_demand,
)
from backend.planner.heuristics._fleet_harvest_demand import build_yardstick_base_slots
from backend.planner.heuristics._fleet_helper_builds import (
    _build_colony_ship_action,
    _build_designated_probe_action,
    _ColonizeSortKey,
    _ColonySpySortKey,
)
from backend.planner.heuristics._fleet_raid_pairs import _AttackWorkPayload, plan_raid_pairs
from backend.planner.heuristics._fleet_scan_plan import _plan_tutorial_recycle_result
from backend.planner.heuristics._fleet_slots import (
    _append_slot_full_or_escape_hold,
    _apply_strict_spy_slot_gating,
    _gate_colonize_tier,
    _gate_station_tier,
    _gate_transport_tier,
    _SlotReservations,
    _spy_demand_planet_ids,
)
from backend.planner.heuristics._fleet_targets import _collect_target_candidates, _SpySortKey
from backend.planner.heuristics._hub_convoy import plan_hub_convoys
from backend.planner.heuristics._types import PlannedAction

__all__ = ["_plan_combat_and_raid_actions"]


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


def _raid_s3_by_pid(raid_payloads: Sequence[_AttackWorkPayload]) -> dict[int, int]:
    return {pid: q for pid, s in _collect_raid_hull_reservations(raid_payloads).items() if (q := s.get("s3", 0)) > 0}


def _gate_hub_convoys(
    cfg: StrategyConfig,
    ctx: _FleetContext,
    slots: _SlotReservations,
    raw_convoys: Sequence[PlannedAction],
    p1_transports: Sequence[PlannedAction],
    tr_res_by_planet: dict[int, int],
    col_res_by_planet: Mapping[int, int],
    low_dispatched: dict[int, int] | None = None,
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
        save_res = ctx.save_res_for(exec_p)
        spy_res = slots.spy_res_for(ctx, exec_p)
        col_res = col_res_by_planet.get(exec_p.planet_id, 0)
        slot_idx = ctx.used_slots_for(exec_p) + tr_dispatch.get(exec_p.planet_id, 0)
        rsn = act_hc.reason
        can_hc = bool(act_hc.executable_now and allow_tr)
        hc_rph = parse_reason_rph(rsn) or 0.0
        is_low_hc = slots.is_low_value_for(exec_p, kind="TRANSPORT", priority="P2", rph=hc_rph)
        if can_hc and slot_idx >= max_hc:
            can_hc = False
            rsn = _append_slot_full_or_escape_hold(rsn, ctx, exec_p, slot_idx)
        elif can_hc and save_res > 0 and slot_idx >= max_hc - save_res:
            can_hc = False
            rsn = append_standing_save_relaunch_hold(rsn, slot_idx, max_hc, save_res)
        elif can_hc and spy_res > 0 and slot_idx >= max_hc - save_res - spy_res:
            can_hc = False
            if "reserved for spy" not in rsn.lower():
                rsn += (
                    f" [Hold: Fleet slot reserved for Spy probes ({slot_idx}/{max_hc} in flight, {spy_res} reserved)]"
                )
        elif can_hc and col_res > 0 and slot_idx >= max_hc - save_res - spy_res - col_res:
            can_hc = False
            if "reserved for colony" not in rsn.lower():
                rsn += (
                    f" [Hold: Fleet slot reserved for Colony ship ({slot_idx}/{max_hc} in flight, {col_res} reserved)]"
                )
        elif can_hc and is_low_hc:
            cur_ld = (low_dispatched or {}).get(exec_p.planet_id, 0)
            rem_low = slots.free_low_slots(ctx, exec_p, dispatched_low=cur_ld)
            if rem_low is not None and rem_low <= 0 and slots.yardstick is not None:
                can_hc = False
                col_m = slots.yardstick.colony_for(exec_p.planet_id)
                low_cap_val = col_m.low_cap if col_m is not None else 0
                if SLOT_RESERVE_HOLD_NEEDLE not in rsn.lower():
                    rsn = f"{rsn} {format_slot_yardstick_hold_tag(low_cap_val, max_hc)}".strip()
        if can_hc:
            tr_dispatch[exec_p.planet_id] = tr_dispatch.get(exec_p.planet_id, 0) + 1
            if is_low_hc and low_dispatched is not None:
                low_dispatched[exec_p.planet_id] = low_dispatched.get(exec_p.planet_id, 0) + 1
        if allow_tr and act_hc.executable_now:
            cur_res = tr_res_by_planet.get(exec_p.planet_id, 0)
            tr_res_by_planet[exec_p.planet_id] = min(cur_res + 1, max(0, max_hc - save_res - spy_res))
        gated.append(replace(act_hc, executable_now=can_hc, reason=rsn))
    return gated


def _gate_harvest_tier(
    ctx: _FleetContext,
    slots: _SlotReservations,
    scored_attacks: Sequence[tuple[_HarvestSortKey, PlannedAction]],
    recycle_actions: Sequence[tuple[_HarvestSortKey, PlannedAction]],
    low_dispatched: dict[int, int],
) -> list[tuple[_HarvestSortKey, PlannedAction]]:
    harvest_actions: list[tuple[_HarvestSortKey, PlannedAction]] = []
    for sk, act in sorted((*scored_attacks, *recycle_actions), key=lambda item: item[0]):
        cur_low = low_dispatched.get(act.planet_id, 0)
        g = slots.gate_non_spy_slot(ctx, act, low_dispatched=cur_low)
        exec_p = ctx.planet_by_id.get(g.planet_id, ctx.pools.origin)
        if g.executable_now and slots.is_low_value_for(
            exec_p,
            kind=g.kind,
            priority=g.priority,
            rph=parse_reason_rph(g.reason) or 0.0,
            is_priority=is_priority_raid_slot_action(g),
            reason=g.reason,
        ):
            low_dispatched[g.planet_id] = cur_low + 1
        harvest_actions.append(((0 if g.executable_now else 1, sk[1], sk[2], sk[3]), g))
    return harvest_actions


def _plan_convoy_tier(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    base_slots: _SlotReservations,
    existing_plan: Sequence[PlannedAction],
    priority_resource_need: Mapping[int, object] | None,
    transport_actions: list[PlannedAction],
    tr_res_by_planet: dict[int, int],
    col_res_by_planet: Mapping[int, int],
    raid_payloads: Sequence[_AttackWorkPayload],
) -> dict[int, int]:
    raid_ships_by_pid = _collect_raid_hull_reservations(raid_payloads)
    raw_convoys = plan_hub_convoys(
        state,
        cfg,
        existing_plan,
        priority_resource_need=priority_resource_need,
        p1_transports=transport_actions,
        raid_ships_by_pid=raid_ships_by_pid,
        now_ts=ctx.ref_now,
    )
    low_dispatched: dict[int, int] = {}
    transport_actions.extend(
        _gate_hub_convoys(
            cfg,
            ctx,
            base_slots,
            raw_convoys,
            transport_actions,
            tr_res_by_planet,
            col_res_by_planet,
            low_dispatched=low_dispatched,
        )
    )
    return low_dispatched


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


def _plan_pre_raid_and_transport(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    base_slots: _SlotReservations,
    scanned: object,
    existing_plan: Sequence[PlannedAction],
    priority_resource_need: Mapping[int, object] | None,
    resource_weights: Mapping[str, float] | None,
    planned_research_rows: Sequence[Mapping[str, object]] | None,
    harvest_demand: ReadyHarvestDemand | None = None,
) -> tuple[list[PlannedAction], dict[int, int], list[tuple[_ColonizeSortKey, PlannedAction]], dict[int, int]]:
    attack_entries = scanned.attack_entries  # type: ignore[attr-defined]
    debris_entries = scanned.debris_entries  # type: ignore[attr-defined]
    colonize_entries: list[tuple[_ColonizeSortKey, PlannedAction]] = scanned.colonize_actions  # type: ignore[attr-defined]
    eff_demand = (
        harvest_demand
        if harvest_demand is not None
        else estimate_ready_harvest_demand(state, cfg, ctx, base_slots, debris_entries)
    )
    pre_raid_s3 = _raid_s3_by_pid(
        plan_raid_pairs(
            state,
            cfg,
            ctx,
            attack_entries,
            slots=base_slots,
            resource_weights=resource_weights,
            harvest_demand=eff_demand,
        )
    )
    transport_actions, tr_res_by_planet = _gate_transport_tier(
        state,
        cfg,
        ctx,
        base_slots,
        existing_plan,
        priority_resource_need,
        planned_research_rows,
        raid_s3_by_pid=pre_raid_s3,
    )
    colonize_actions, col_res_by_planet = _gate_colonize_tier(cfg, ctx, base_slots, tr_res_by_planet, colonize_entries)
    return transport_actions, tr_res_by_planet, colonize_actions, col_res_by_planet


def _plan_raid_tier_with_harvest_demand(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    base_slots: _SlotReservations,
    tr_res_by_planet: dict[int, int],
    col_res_by_planet: dict[int, int],
    scanned: object,
    *,
    resource_weights: Mapping[str, float] | None,
) -> list[_AttackWorkPayload]:
    raid_slots = replace(base_slots, tr_res_by_planet=tr_res_by_planet, col_res_by_planet=col_res_by_planet)
    raid_demand = estimate_ready_harvest_demand(state, cfg, ctx, raid_slots, scanned.debris_entries)  # type: ignore[attr-defined]
    return plan_raid_pairs(
        state,
        cfg,
        ctx,
        scanned.attack_entries,  # type: ignore[attr-defined]
        slots=raid_slots,
        resource_weights=resource_weights,
        harvest_demand=raid_demand,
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
    base_slots = build_yardstick_base_slots(state, cfg, ctx, res_spy_cfg, spy_only_res, all_spy_planet_ids)
    transport_actions, tr_res_by_planet, colonize_actions, col_res_by_planet = _plan_pre_raid_and_transport(
        state,
        cfg,
        ctx,
        base_slots,
        scanned,
        existing_plan,
        priority_resource_need,
        resource_weights,
        planned_research_rows,
    )
    raid_payloads = _plan_raid_tier_with_harvest_demand(
        state, cfg, ctx, base_slots, tr_res_by_planet, col_res_by_planet, scanned, resource_weights=resource_weights
    )
    low_dispatched = _plan_convoy_tier(
        state,
        cfg,
        ctx,
        base_slots,
        existing_plan,
        priority_resource_need,
        transport_actions,
        tr_res_by_planet,
        col_res_by_planet,
        raid_payloads,
    )
    station_actions, st_res_by_planet = _gate_station_tier(
        state,
        cfg,
        ctx,
        base_slots,
        tr_res_by_planet,
        col_res_by_planet,
        existing_plan,
        priority_resource_need=priority_resource_need,
        p1_transports=transport_actions,
        raid_s3_by_pid=_raid_s3_by_pid(raid_payloads),
    )
    slots = replace(
        base_slots,
        tr_res_by_planet=tr_res_by_planet,
        col_res_by_planet=col_res_by_planet,
        st_res_by_planet=st_res_by_planet,
    )
    recycle_actions, scored_attacks = _plan_unified_harvest(
        state, cfg, ctx, slots, scanned.debris_entries, scanned.attack_entries, raid_payloads=raid_payloads
    )
    if (tut_rec_result := _plan_tutorial_recycle_result(cfg, ctx, recycle_actions)) is not None:
        return tut_rec_result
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
        harvest_actions=_gate_harvest_tier(ctx, slots, scored_attacks, recycle_actions, low_dispatched),
    )
