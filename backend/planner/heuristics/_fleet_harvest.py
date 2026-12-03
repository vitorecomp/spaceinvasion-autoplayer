"""Multi-planet unified RECYCLE and ATTACK origin assignment ranked by resources per hour."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import heapq
import math

from backend.combat.cargo import fleet_cargo_capacity
from backend.combat.flight import estimate_fleet_flight_seconds, ship_effective_speed
from backend.combat.harvest_floor import (
    ReadyHarvestDemand,
    RecycleCostGate,
    effective_colony_harvest_floor,
    extract_recycle_cost_gate,
)
from backend.combat.slot_yardstick import SlotYardstickSnapshot, extract_recycle_median_rph_48h
from backend.core.config import StrategyConfig
from backend.core.coords import extract_coords_parts
from backend.core.full_events import is_recycle_event_active
from backend.core.hub_drain import incoming_s11_within_window
from backend.core.model import GameState, has_in_flight_fleet_from_planet
from backend.planner.heuristics._common import _safe_strategy_int, _safe_strategy_str
from backend.planner.heuristics._fleet_context import _AttackEntry, _DebrisEntry, _FleetContext
from backend.planner.heuristics._fleet_harvest_demand import (
    _assign_recycle_item,
    _cand_slot_tiers,
    _consume_soft_harvest_slot,
    harvest_item_event_tier,
)
from backend.planner.heuristics._fleet_harvest_metrics import eval_debris_entry_fast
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
from backend.planner.heuristics._fleet_raid_prep import hub_pricing_refs_for_ctx
from backend.planner.heuristics._fleet_slots import _SlotReservations
from backend.planner.heuristics._opening_guards import build_attack_gate_note, build_harvest_attack_entry
from backend.planner.heuristics._rubble_event import select_rubblefields_event_choices
from backend.planner.heuristics._types import PlannedAction

_DEFAULT_ESTIMATE_FLEET_FLIGHT_SECONDS = estimate_fleet_flight_seconds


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
    base_s11_cargo = fleet_cargo_capacity({"s11": 1})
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
    s11_spd = ship_effective_speed("s11", state.researches)
    s11_sqrt = math.sqrt(s11_spd if s11_spd > 0.0 else 3000.0)
    flight_fn = (
        None
        if estimate_fleet_flight_seconds is _DEFAULT_ESTIMATE_FLEET_FLIGHT_SECONDS
        else estimate_fleet_flight_seconds
    )
    hub_refs = hub_pricing_refs_for_ctx(ctx, state)
    spec_lvl = min(100_000, max(0, miner_spec_rec))
    allow_rec = bool(cfg.allow_raids or cfg.allow_galaxy_scan)
    rec_meta = [
        (
            rp,
            max(1, _safe_strategy_int(rp.ships.get("s11", 0), 1)),
            extract_coords_parts(rp.coords),
            _safe_strategy_str(rp.coords).strip().split(":", 1)[0].lstrip("0"),
            effective_colony_harvest_floor(cfg, yardstick, rp.planet_id),
            bool(ctx.tutorial_recycle_pending and has_in_flight_fleet_from_planet(state, rp)),
            hub_refs.get(rp.planet_id),
        )
        for rp in ctx.pools.recycler_planets
    ]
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
        rec_cands, best_rph_d = eval_debris_entry_fast(
            entry,
            rec_meta,
            tutorial_recycle_pending=ctx.tutorial_recycle_pending,
            debris_count=debris_count,
            per_rec_cap=per_rec_cap,
            base_s11_cargo=base_s11_cargo,
            spec_lvl=spec_lvl,
            s11_sqrt=s11_sqrt,
            cost_gate=cost_gate,
            allow_rec=allow_rec,
            flight_fn=flight_fn,
            researches=state.researches,
        )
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
    is_ev_atk = bool(
        slots.full_events_mode and (payload.tag == "Spacia" or any(c.is_spacia for c in payload.candidates))
    )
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
                is_priority=c.large or is_ev_atk,
                is_event=is_ev_atk,
            ),
            -c.priced_rph,
            -c.total_res,
            c.flight_s,
            c.planet.planet_id,
        ),
    )
    ap, rec = best_ac.planet, best_ac.rec
    if rec is None:
        raise ValueError("Attack candidate recommendation must be materialized before harvest formatting")
    if best_ac.can_exec:
        _consume_soft_harvest_slot(
            ctx,
            slots,
            soft_free_slots,
            soft_low_slots,
            ap,
            kind="ATTACK",
            rph=best_ac.rph,
            is_priority=best_ac.large or is_ev_atk,
            is_event=is_ev_atk,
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


@dataclass(frozen=True)
class _HarvestBuffers:
    soft_free_slots: dict[int, int]
    soft_low_slots: dict[int, int]
    soft_s11: dict[int, int]
    docked_s11_by_pid: dict[int, int]
    incoming_1h_by_pid: dict[int, int]
    miner_spec_rec: int
    per_rec_cap: int
    cost_gate: RecycleCostGate
    work_items: list[_HarvestWorkItem]


def _init_harvest_buffers(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    slots: _SlotReservations,
    debris_entries: Sequence[_DebrisEntry],
) -> _HarvestBuffers:
    soft_free_slots = {p.planet_id: slots.free_harvest_slots(ctx, p) for p in state.planets}
    soft_low_slots = {p.planet_id: r for p in state.planets if (r := slots.free_low_slots(ctx, p)) is not None}
    soft_s11 = {p.planet_id: max(0, _safe_strategy_int(p.ships.get("s11", 0), 0)) for p in ctx.pools.recycler_planets}
    docked_s11_by_pid = dict(soft_s11)
    incoming_1h_by_pid = {p.planet_id: incoming_s11_within_window(state, p) for p in ctx.pools.recycler_planets}
    miner_spec_rec = _safe_strategy_int((getattr(state, "specs", None) or {}).get("miner", 0), 0)
    per_rec_cap = max(1, fleet_cargo_capacity({"s11": 1}, miner_spec_level=miner_spec_rec))
    cost_gate = extract_recycle_cost_gate(state, cfg, ref_now=ctx.ref_now)
    work_items = _evaluate_debris_work_items(state, cfg, ctx, debris_entries, yardstick=slots.yardstick)
    return _HarvestBuffers(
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
    buf = _init_harvest_buffers(state, cfg, ctx, slots, debris_entries)
    init_free, init_low = dict(buf.soft_free_slots), dict(buf.soft_low_slots)
    heap: list[tuple[float, str, int, _HarvestWorkItem]] = [
        (item.neg_best_rph, item.kind, idx, item) for idx, item in enumerate(buf.work_items)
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
            buf.soft_free_slots,
            buf.soft_low_slots,
            buf.soft_s11,
            item.debris,
            cost_gate=buf.cost_gate,
            per_rec_cap=buf.per_rec_cap,
            miner_spec=buf.miner_spec_rec,
            debris_count=len(debris_entries),
            remaining_by_coord=rem_by_coord,
            waves_by_coord=waves_by_coord,
            incoming_1h_by_pid=buf.incoming_1h_by_pid,
            docked_s11_by_pid=buf.docked_s11_by_pid,
        )
        if followup_rph is not None:
            heapq.heappush(
                heap,
                (-followup_rph, "RECYCLE", next_seq, _HarvestWorkItem(-followup_rph, "RECYCLE", debris=item.debris)),
            )
            next_seq += 1
    return ReadyHarvestDemand(
        ready_slots_by_pid={pid: max(0, init_free[pid] - buf.soft_free_slots.get(pid, 0)) for pid in init_free},
        ready_low_slots_by_pid={pid: max(0, init_low[pid] - buf.soft_low_slots.get(pid, 0)) for pid in init_low},
        ready_s11_by_pid={
            pid: max(0, buf.docked_s11_by_pid[pid] - buf.soft_s11.get(pid, 0)) for pid in buf.docked_s11_by_pid
        },
        docked_s11_by_pid=buf.docked_s11_by_pid,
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
    buf = _init_harvest_buffers(state, cfg, ctx, slots, debris_entries)
    resolved_raids = (
        list(raid_payloads)
        if raid_payloads is not None
        else plan_raid_pairs(state, cfg, ctx, attack_entries, slots=slots, harvest_demand=harvest_demand)
    )
    buf.work_items.extend(_HarvestWorkItem(-p.candidates[0].priced_rph, "ATTACK", attack=p) for p in resolved_raids)

    full_ev = bool(getattr(cfg, "full_events_mode", False))
    rec_ev_active = full_ev and is_recycle_event_active(state, cfg, now_ts=ctx.ref_now)
    heap: list[tuple[int, float, str, int, _HarvestWorkItem]] = [
        (
            harvest_item_event_tier(
                item.kind,
                bool(item.debris and item.debris.is_event),
                bool(item.attack and (item.attack.tag == "Spacia" or any(c.is_spacia for c in item.attack.candidates))),
                full_ev,
                rec_ev_active,
            ),
            item.neg_best_rph,
            item.kind,
            idx,
            item,
        )
        for idx, item in enumerate(buf.work_items)
    ]
    heapq.heapify(heap)
    next_seq = len(heap)
    remaining_by_coord: dict[str, int] = {e.norm_coords: e.known_debris for e in debris_entries}
    waves_by_coord: dict[str, int] = {}
    recycle_actions: list[tuple[_HarvestSortKey, PlannedAction]] = []
    scored_attacks: list[tuple[_HarvestSortKey, PlannedAction]] = []

    while heap:
        ev_tier, _, _, _, item = heapq.heappop(heap)
        if item.kind == "RECYCLE" and item.debris is not None:
            action_entry, followup_rph = _assign_recycle_item(
                state,
                cfg,
                ctx,
                slots,
                buf.soft_free_slots,
                buf.soft_low_slots,
                buf.soft_s11,
                item.debris,
                cost_gate=buf.cost_gate,
                per_rec_cap=buf.per_rec_cap,
                miner_spec=buf.miner_spec_rec,
                debris_count=len(debris_entries),
                remaining_by_coord=remaining_by_coord,
                waves_by_coord=waves_by_coord,
                incoming_1h_by_pid=buf.incoming_1h_by_pid,
                docked_s11_by_pid=buf.docked_s11_by_pid,
            )
            if action_entry is not None:
                recycle_actions.append(action_entry)
            if followup_rph is not None:
                heapq.heappush(
                    heap,
                    (
                        ev_tier,
                        -followup_rph,
                        "RECYCLE",
                        next_seq,
                        _HarvestWorkItem(-followup_rph, "RECYCLE", debris=item.debris),
                    ),
                )
                next_seq += 1
        elif item.attack is not None:
            scored_attacks.append(
                _assign_attack_item(cfg, ctx, slots, buf.soft_free_slots, buf.soft_low_slots, item.attack)
            )
    return recycle_actions, scored_attacks
