"""Multi-planet unified RECYCLE and ATTACK origin assignment ranked by resources per hour."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import heapq
import math

from backend.combat.cargo import fleet_cargo_capacity
from backend.combat.flight import (
    DEFAULT_UNKNOWN_DEBRIS_RESOURCES,
    estimate_fleet_flight_seconds,
    estimate_resource_per_hour,
)
from backend.combat.harvest_floor import (
    MAX_RECYCLE_OUTBOUND_SECONDS,
    ReadyHarvestDemand,
    RecycleCostGate,
    effective_colony_harvest_floor,
    extract_recycle_cost_gate,
)
from backend.combat.slot_yardstick import SlotYardstickSnapshot, extract_recycle_median_rph_48h
from backend.core.config import StrategyConfig
from backend.core.hub_drain import incoming_s11_within_window
from backend.core.hub_slot_pricing import priced_slot_rph
from backend.core.model import GameState, has_in_flight_fleet_from_planet
from backend.planner.heuristics._common import _safe_strategy_int, _safe_strategy_str
from backend.planner.heuristics._fleet_context import _AttackEntry, _DebrisEntry, _FleetContext
from backend.planner.heuristics._fleet_harvest_demand import (
    _assign_recycle_item,
    _cand_slot_tiers,
    _consume_soft_harvest_slot,
)
from backend.planner.heuristics._fleet_harvest_waves import (
    OWN_PLANET_RUBBLE_SORT_FLOOR,
    is_same_planet_coords,
)
from backend.planner.heuristics._fleet_harvest_waves import (
    _DebrisWorkPayload as _DebrisWorkPayload,
)
from backend.planner.heuristics._fleet_harvest_waves import (
    _HarvestSortKey as _HarvestSortKey,
)
from backend.planner.heuristics._fleet_harvest_waves import (
    _RecycleCandidate as _RecycleCandidate,
)
from backend.planner.heuristics._fleet_raid_pairs import _AttackWorkPayload, plan_raid_pairs
from backend.planner.heuristics._fleet_slots import _SlotReservations
from backend.planner.heuristics._opening_guards import build_attack_gate_note, build_harvest_attack_entry
from backend.planner.heuristics._rubble_event import select_rubblefields_event_choices
from backend.planner.heuristics._types import PlannedAction


@dataclass(frozen=True)
class _HarvestWorkItem:
    neg_best_rph: float
    kind: str
    debris: _DebrisWorkPayload | None = None
    attack: _AttackWorkPayload | None = None


def _evaluate_debris_work_items(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    debris_entries: Sequence[_DebrisEntry],
    *,
    yardstick: SlotYardstickSnapshot | None = None,
) -> list[_HarvestWorkItem]:
    debris_count = len(debris_entries)
    miner_spec_rec = _safe_strategy_int((getattr(state, "specs", None) or {}).get("miner", 0), 0)
    per_rec_cap = max(1, fleet_cargo_capacity({"s11": 1}, miner_spec_level=miner_spec_rec))
    cost_gate = extract_recycle_cost_gate(state, cfg, ref_now=ctx.ref_now)
    ev_choices, ev_anchor = select_rubblefields_event_choices(
        state,
        cfg,
        ctx,
        debris_entries,
        yardstick=yardstick,
        per_rec_cap=per_rec_cap,
        miner_spec=miner_spec_rec,
        cost_gate=cost_gate,
    )

    items: list[_HarvestWorkItem] = []
    for entry in debris_entries:
        ev_sel = ev_choices.get(entry.norm_coords)
        if ev_sel is not None:
            cands = [
                _RecycleCandidate(c.planet, c.qty, c.exp_rubble, c.flight_s, c.rph, c.can_exec, False)
                for c in ev_sel.candidates
            ]
            best_ev_rph = ev_sel.candidates[0].rph
            sort_rph = (max(best_ev_rph, ev_anchor) + best_ev_rph) if ev_sel.priority_boost else best_ev_rph
            items.append(_HarvestWorkItem(-sort_rph, "RECYCLE", debris=_DebrisWorkPayload(entry, cands, is_event=True)))
            continue
        rec_cands: list[_RecycleCandidate] = []
        best_rph_d = -1.0
        for rp in ctx.pools.recycler_planets:
            avail_s11_rp = max(1, _safe_strategy_int(rp.ships.get("s11", 0), 1))
            if ctx.tutorial_recycle_pending or debris_count <= 1:
                rec_qty_rp = avail_s11_rp
            elif entry.known_debris > 0:
                rec_qty_rp = max(1, min(avail_s11_rp, math.ceil(entry.known_debris / per_rec_cap)))
            else:
                rec_qty_rp = max(
                    1, min(avail_s11_rp, max(2, math.ceil(DEFAULT_UNKNOWN_DEBRIS_RESOURCES / per_rec_cap)))
                )
            rec_cap_rp = fleet_cargo_capacity({"s11": rec_qty_rp}, miner_spec_level=miner_spec_rec)
            known_d_rp = entry.known_debris if entry.known_debris > 0 else DEFAULT_UNKNOWN_DEBRIS_RESOURCES
            exp_rubble_rp = min(rec_cap_rp, known_d_rp)
            rec_flight_rp = estimate_fleet_flight_seconds(
                rp.coords, entry.norm_coords, {"s11": rec_qty_rp}, researches=state.researches, round_trip=True
            )
            if (rec_flight_rp / 2.0) > MAX_RECYCLE_OUTBOUND_SECONDS + 1e-6:
                continue
            if not ctx.tutorial_recycle_pending and rec_flight_rp > 12.0 * 3600.0:
                if _safe_strategy_str(rp.coords).strip().split(":", 1)[0].lstrip("0") != entry.norm_coords.split(
                    ":", 1
                )[0].lstrip("0"):
                    continue
            rec_rph_rp = estimate_resource_per_hour(exp_rubble_rp, rec_flight_rp)
            eff_floor = effective_colony_harvest_floor(cfg, yardstick, rp.planet_id)
            if not ctx.tutorial_recycle_pending and eff_floor > 0.0 and rec_rph_rp < eff_floor - 1e-6:
                continue
            if cost_gate.rejects(
                known_debris=entry.known_debris, exp_rubble=exp_rubble_rp, is_tutorial=ctx.tutorial_recycle_pending
            ):
                continue
            hold_rec_rp = bool(ctx.tutorial_recycle_pending and has_in_flight_fleet_from_planet(state, rp))
            can_exec_rp = bool((cfg.allow_raids or cfg.allow_galaxy_scan) and not hold_rec_rp)
            rec_cands.append(
                _RecycleCandidate(rp, rec_qty_rp, exp_rubble_rp, rec_flight_rp, rec_rph_rp, can_exec_rp, hold_rec_rp)
            )
            priced_r = priced_slot_rph(
                rec_rph_rp, state=state, planet_id=rp.planet_id, duration_h=rec_flight_rp / 3600.0
            )
            if priced_r > best_rph_d:
                best_rph_d = priced_r
        if rec_cands:
            has_own_same_exec = any(
                c.can_exec and not c.hold_inflight and is_same_planet_coords(c.planet, entry.norm_coords)
                for c in rec_cands
            )
            sort_rph = max(best_rph_d, OWN_PLANET_RUBBLE_SORT_FLOOR + best_rph_d) if has_own_same_exec else best_rph_d
            items.append(_HarvestWorkItem(-sort_rph, "RECYCLE", debris=_DebrisWorkPayload(entry, rec_cands)))
    return items


def _assign_attack_item(
    cfg: StrategyConfig,
    ctx: _FleetContext,
    slots: _SlotReservations,
    soft_free_slots: dict[int, int],
    soft_low_slots: dict[int, int],
    payload: _AttackWorkPayload,
) -> tuple[_HarvestSortKey, PlannedAction]:
    best_ac = min(
        payload.candidates,
        key=lambda c: (
            *_cand_slot_tiers(
                ctx,
                slots,
                soft_free_slots,
                soft_low_slots,
                c.planet,
                can_exec=c.can_exec,
                kind="ATTACK",
                rph=c.rph,
                is_priority=c.large,
            ),
            -c.priced_rph,
            -c.total_res,
            c.flight_s,
            c.planet.planet_id,
        ),
    )
    ap, rec = best_ac.planet, best_ac.rec
    if best_ac.can_exec:
        _consume_soft_harvest_slot(
            ctx, slots, soft_free_slots, soft_low_slots, ap, kind="ATTACK", rph=best_ac.rph, is_priority=best_ac.large
        )
    gate_suffix = build_attack_gate_note(
        cfg, ctx, best_ac, bool(ctx.tutorial_escape_pending and not ctx.tutorial_fight_pending)
    )
    return build_harvest_attack_entry(
        planet=ap,
        target_label=payload.target_label,
        tag=payload.tag,
        ships=best_ac.ships,
        total_res=best_ac.total_res,
        rph=best_ac.rph,
        flight_s=best_ac.flight_s,
        can_exec=best_ac.can_exec,
        undefended=best_ac.undefended,
        large=best_ac.large,
        loot_spice_eq=rec.loot_spice_equivalent,
        power_ratio=rec.combat.power_ratio,
        safe_to_attack=rec.combat.safe_to_attack,
        tutorial_fight_pending=ctx.tutorial_fight_pending,
        has_attack_fleet=ctx.pools.has_attack_fleet,
        gate_suffix=gate_suffix,
        sort_rph=best_ac.priced_rph,
    )


def _init_harvest_buffers(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    slots: _SlotReservations,
    debris_entries: Sequence[_DebrisEntry],
) -> tuple[
    dict[int, int],
    dict[int, int],
    dict[int, int],
    dict[int, int],
    dict[int, int],
    int,
    int,
    RecycleCostGate,
    list[_HarvestWorkItem],
]:
    soft_free_slots = {p.planet_id: slots.free_harvest_slots(ctx, p) for p in state.planets}
    soft_low_slots = {p.planet_id: r for p in state.planets if (r := slots.free_low_slots(ctx, p)) is not None}
    soft_s11 = {p.planet_id: max(0, _safe_strategy_int(p.ships.get("s11", 0), 0)) for p in ctx.pools.recycler_planets}
    docked_s11_by_pid = dict(soft_s11)
    incoming_1h_by_pid = {p.planet_id: incoming_s11_within_window(state, p) for p in ctx.pools.recycler_planets}
    miner_spec_rec = _safe_strategy_int((getattr(state, "specs", None) or {}).get("miner", 0), 0)
    per_rec_cap = max(1, fleet_cargo_capacity({"s11": 1}, miner_spec_level=miner_spec_rec))
    cost_gate = extract_recycle_cost_gate(state, cfg, ref_now=ctx.ref_now)
    work_items = _evaluate_debris_work_items(state, cfg, ctx, debris_entries, yardstick=slots.yardstick)
    return (
        soft_free_slots,
        soft_low_slots,
        soft_s11,
        docked_s11_by_pid,
        incoming_1h_by_pid,
        miner_spec_rec,
        per_rec_cap,
        cost_gate,
        work_items,
    )


def estimate_ready_harvest_demand(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    slots: _SlotReservations,
    debris_entries: Sequence[_DebrisEntry],
) -> ReadyHarvestDemand:
    """Simulate RECYCLE-only dispatch to measure ready harvest slot and `s11` demand per origin."""
    if not debris_entries or extract_recycle_median_rph_48h(state) <= 0.0:
        return ReadyHarvestDemand({}, {}, {}, {})
    (
        soft_free_slots,
        soft_low_slots,
        soft_s11,
        docked_s11_by_pid,
        incoming_1h_by_pid,
        miner_spec_rec,
        per_rec_cap,
        cost_gate,
        work_items,
    ) = _init_harvest_buffers(state, cfg, ctx, slots, debris_entries)
    init_free, init_low = dict(soft_free_slots), dict(soft_low_slots)
    heap: list[tuple[float, str, int, _HarvestWorkItem]] = [
        (item.neg_best_rph, item.kind, idx, item) for idx, item in enumerate(work_items)
    ]
    heapq.heapify(heap)
    next_seq = len(heap)
    rem_by_coord: dict[str, int] = {e.norm_coords: e.known_debris for e in debris_entries}
    waves_by_coord: dict[str, int] = {}
    while heap:
        _, _, _, item = heapq.heappop(heap)
        if item.debris is None:
            continue
        _entry, followup_rph = _assign_recycle_item(
            state,
            cfg,
            ctx,
            slots,
            soft_free_slots,
            soft_low_slots,
            soft_s11,
            item.debris,
            cost_gate=cost_gate,
            per_rec_cap=per_rec_cap,
            miner_spec=miner_spec_rec,
            debris_count=len(debris_entries),
            remaining_by_coord=rem_by_coord,
            waves_by_coord=waves_by_coord,
            incoming_1h_by_pid=incoming_1h_by_pid,
            docked_s11_by_pid=docked_s11_by_pid,
        )
        if followup_rph is not None:
            f_item = _HarvestWorkItem(-followup_rph, "RECYCLE", debris=item.debris)
            heapq.heappush(heap, (-followup_rph, "RECYCLE", next_seq, f_item))
            next_seq += 1
    return ReadyHarvestDemand(
        ready_slots_by_pid={pid: max(0, init_free[pid] - soft_free_slots.get(pid, 0)) for pid in init_free},
        ready_low_slots_by_pid={pid: max(0, init_low[pid] - soft_low_slots.get(pid, 0)) for pid in init_low},
        ready_s11_by_pid={pid: max(0, docked_s11_by_pid[pid] - soft_s11.get(pid, 0)) for pid in docked_s11_by_pid},
        docked_s11_by_pid=docked_s11_by_pid,
    )


def _plan_unified_harvest(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    slots: _SlotReservations,
    debris_entries: Sequence[_DebrisEntry],
    attack_entries: Sequence[_AttackEntry],
    *,
    raid_payloads: Sequence[_AttackWorkPayload] | None = None,
    harvest_demand: ReadyHarvestDemand | None = None,
) -> tuple[list[tuple[_HarvestSortKey, PlannedAction]], list[tuple[_HarvestSortKey, PlannedAction]]]:
    """Evaluate and greedily assign multi-planet RECYCLE (multi-wave) and ATTACK actions by top res/h."""
    (
        soft_free_slots,
        soft_low_slots,
        soft_s11,
        docked_s11_by_pid,
        incoming_1h_by_pid,
        miner_spec_rec,
        per_rec_cap,
        cost_gate,
        work_items,
    ) = _init_harvest_buffers(state, cfg, ctx, slots, debris_entries)
    resolved_raids = (
        list(raid_payloads)
        if raid_payloads is not None
        else plan_raid_pairs(state, cfg, ctx, attack_entries, slots=slots, harvest_demand=harvest_demand)
    )
    work_items.extend(_HarvestWorkItem(-p.candidates[0].priced_rph, "ATTACK", attack=p) for p in resolved_raids)

    heap: list[tuple[float, str, int, _HarvestWorkItem]] = [
        (item.neg_best_rph, item.kind, idx, item) for idx, item in enumerate(work_items)
    ]
    heapq.heapify(heap)
    next_seq = len(heap)
    remaining_by_coord: dict[str, int] = {e.norm_coords: e.known_debris for e in debris_entries}
    waves_by_coord: dict[str, int] = {}
    recycle_actions: list[tuple[_HarvestSortKey, PlannedAction]] = []
    scored_attacks: list[tuple[_HarvestSortKey, PlannedAction]] = []

    while heap:
        _, _, _, item = heapq.heappop(heap)
        if item.kind == "RECYCLE" and item.debris is not None:
            action_entry, followup_rph = _assign_recycle_item(
                state,
                cfg,
                ctx,
                slots,
                soft_free_slots,
                soft_low_slots,
                soft_s11,
                item.debris,
                cost_gate=cost_gate,
                per_rec_cap=per_rec_cap,
                miner_spec=miner_spec_rec,
                debris_count=len(debris_entries),
                remaining_by_coord=remaining_by_coord,
                waves_by_coord=waves_by_coord,
                incoming_1h_by_pid=incoming_1h_by_pid,
                docked_s11_by_pid=docked_s11_by_pid,
            )
            if action_entry is not None:
                recycle_actions.append(action_entry)
            if followup_rph is not None:
                heapq.heappush(
                    heap,
                    (
                        -followup_rph,
                        "RECYCLE",
                        next_seq,
                        _HarvestWorkItem(-followup_rph, "RECYCLE", debris=item.debris),
                    ),
                )
                next_seq += 1
        elif item.attack is not None:
            scored_attacks.append(_assign_attack_item(cfg, ctx, slots, soft_free_slots, soft_low_slots, item.attack))
    return recycle_actions, scored_attacks
