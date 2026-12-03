"""Pre-harvest mission gating helpers (convoy/transport/colonize/station/harvest tiers)."""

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
from backend.core.full_events import is_full_events_priority_action, is_recycle_event_active
from backend.core.model import GameState
from backend.core.raid_slots import is_priority_raid_slot_action
from backend.core.standing_save_slots import append_standing_save_relaunch_hold
from backend.planner.heuristics._fleet_context import _AttackEntry, _DebrisEntry, _FleetContext
from backend.planner.heuristics._fleet_harvest import _HarvestSortKey, estimate_ready_harvest_demand
from backend.planner.heuristics._fleet_helper_builds import _ColonizeSortKey
from backend.planner.heuristics._fleet_raid_pairs import _AttackWorkPayload, plan_raid_pairs
from backend.planner.heuristics._fleet_slots import (
    _append_slot_full_or_escape_hold,
    _gate_colonize_tier,
    _gate_station_tier,
    _gate_transport_tier,
    _SlotReservations,
)
from backend.planner.heuristics._hub_convoy import plan_hub_convoys
from backend.planner.heuristics._types import PlannedAction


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
        ev_res = slots.event_res_for(exec_p)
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
        elif can_hc and ev_res > 0 and slot_idx >= max_hc - save_res - ev_res:
            can_hc = False
            if "full events" not in rsn.lower():
                rsn += (
                    f" [Hold: Fleet slot reserved for event fleets ({slot_idx}/{max_hc} in flight, {ev_res} reserved)]"
                )
        elif can_hc and spy_res > 0 and slot_idx >= max_hc - save_res - ev_res - spy_res:
            can_hc = False
            if "reserved for spy" not in rsn.lower():
                rsn += (
                    f" [Hold: Fleet slot reserved for Spy probes ({slot_idx}/{max_hc} in flight, {spy_res} reserved)]"
                )
        elif can_hc and col_res > 0 and slot_idx >= max_hc - save_res - ev_res - spy_res - col_res:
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
            tr_res_by_planet[exec_p.planet_id] = min(cur_res + 1, max(0, max_hc - save_res - ev_res - spy_res))
        gated.append(replace(act_hc, executable_now=can_hc, reason=rsn))
    return gated


def gate_harvest_tier(
    ctx: _FleetContext,
    slots: _SlotReservations,
    scored_attacks: Sequence[tuple[_HarvestSortKey, PlannedAction]],
    recycle_actions: Sequence[tuple[_HarvestSortKey, PlannedAction]],
    low_dispatched: dict[int, int],
) -> list[tuple[_HarvestSortKey, PlannedAction]]:
    """Apply slot and low-value reservation gates across unified RECYCLE and ATTACK candidates."""
    harvest_actions: list[tuple[_HarvestSortKey, PlannedAction]] = []
    full_ev = bool(slots.full_events_mode)
    rec_ev_active = is_recycle_event_active(ctx.state, now_ts=ctx.ref_now)

    def _harvest_tier(act: PlannedAction) -> int:
        if (full_ev or rec_ev_active) and "special event rubble:" in str(act.reason or "").lower():
            return -1
        if full_ev and is_full_events_priority_action(act, state=ctx.state, now_ts=ctx.ref_now):
            return 0
        return 1

    ordered = sorted((*scored_attacks, *recycle_actions), key=lambda item: (_harvest_tier(item[1]), item[0]))
    for sk, act in ordered:
        cur_low = low_dispatched.get(act.planet_id, 0)
        g = slots.gate_non_spy_slot(ctx, act, low_dispatched=cur_low)
        exec_p = ctx.planet_by_id.get(g.planet_id, ctx.pools.origin)
        is_ev_pri = full_ev and is_full_events_priority_action(g, state=ctx.state, now_ts=ctx.ref_now)
        if g.executable_now and slots.is_low_value_for(
            exec_p,
            kind=g.kind,
            priority=g.priority,
            rph=parse_reason_rph(g.reason) or 0.0,
            is_priority=is_ev_pri or is_priority_raid_slot_action(g),
            reason=g.reason,
        ):
            low_dispatched[g.planet_id] = cur_low + 1
        harvest_actions.append(((0 if g.executable_now else 1, sk[1], sk[2], sk[3]), g))
    return harvest_actions


def _append_convoy_tier(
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
    raw_convoys = plan_hub_convoys(
        state,
        cfg,
        existing_plan,
        priority_resource_need=priority_resource_need,
        p1_transports=transport_actions,
        raid_ships_by_pid=_collect_raid_hull_reservations(raid_payloads),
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


def plan_pre_harvest_tiers(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    base_slots: _SlotReservations,
    attack_entries: Sequence[_AttackEntry],
    debris_entries: Sequence[_DebrisEntry],
    colonize_entries: list[tuple[_ColonizeSortKey, PlannedAction]],
    existing_plan: Sequence[PlannedAction],
    priority_resource_need: Mapping[int, object] | None,
    resource_weights: Mapping[str, float] | None,
    planned_research_rows: Sequence[Mapping[str, object]] | None,
    harvest_demand: ReadyHarvestDemand | None = None,
) -> tuple[
    _SlotReservations,
    list[PlannedAction],
    list[tuple[_ColonizeSortKey, PlannedAction]],
    list[PlannedAction],
    dict[int, int],
    list[_AttackWorkPayload],
]:
    """Compute pre-harvest transport, colonize, convoy, and station tiers plus primary raid reservations."""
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
    raid_slots = replace(base_slots, tr_res_by_planet=tr_res_by_planet, col_res_by_planet=col_res_by_planet)
    raid_demand = estimate_ready_harvest_demand(state, cfg, ctx, raid_slots, debris_entries)
    raid_payloads = plan_raid_pairs(
        state,
        cfg,
        ctx,
        attack_entries,
        slots=raid_slots,
        resource_weights=resource_weights,
        harvest_demand=raid_demand,
    )
    low_dispatched = _append_convoy_tier(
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
    return slots, transport_actions, colonize_actions, station_actions, low_dispatched, raid_payloads


__all__ = ["gate_harvest_tier", "plan_pre_harvest_tiers"]
