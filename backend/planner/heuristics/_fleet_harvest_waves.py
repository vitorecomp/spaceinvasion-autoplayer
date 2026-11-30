"""Multi-wave debris harvest wave selection and priority-queue assignment helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace
import math

from backend.combat.harvest_floor import RecycleCostGate
from backend.combat.slot_yardstick import SlotYardstickSnapshot
from backend.core.config import StrategyConfig
from backend.core.model import GameState
from backend.planner.heuristics._fleet_context import _FleetContext
from backend.planner.heuristics._fleet_harvest_metrics import (
    OWN_PLANET_RUBBLE_SORT_FLOOR as OWN_PLANET_RUBBLE_SORT_FLOOR,
)
from backend.planner.heuristics._fleet_harvest_metrics import (
    _DebrisWorkPayload as _DebrisWorkPayload,
)
from backend.planner.heuristics._fleet_harvest_metrics import (
    _HarvestSortKey as _HarvestSortKey,
)
from backend.planner.heuristics._fleet_harvest_metrics import (
    _RecycleCandidate as _RecycleCandidate,
)
from backend.planner.heuristics._fleet_harvest_metrics import (
    build_recycle_harvest_entry as build_recycle_harvest_entry,
)
from backend.planner.heuristics._fleet_harvest_metrics import (
    compute_wave_candidate_metrics as compute_wave_candidate_metrics,
)
from backend.planner.heuristics._fleet_harvest_metrics import fragment_hold_for_wave
from backend.planner.heuristics._fleet_harvest_metrics import (
    is_same_planet_coords as is_same_planet_coords,
)
from backend.planner.heuristics._fleet_raid_prep import hub_pricing_refs_for_ctx, priced_slot_rph_fast
from backend.planner.heuristics._types import PlannedAction


def _select_best_exec_wave(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    payload: _DebrisWorkPayload,
    soft_s11: Mapping[int, int],
    tier_fn: Callable[[_RecycleCandidate], tuple[int, int]],
    *,
    wave_num: int,
    rem_debris: int,
    per_rec_cap: int,
    miner_spec: int,
    debris_count: int,
    cost_gate: RecycleCostGate,
    yardstick: SlotYardstickSnapshot | None,
    incoming_1h_by_pid: Mapping[int, int] | None = None,
    docked_s11_by_pid: Mapping[int, int] | None = None,
) -> tuple[_RecycleCandidate | None, bool]:
    entry = payload.entry
    hub_refs = hub_pricing_refs_for_ctx(ctx, state)
    exec_waves: list[tuple[tuple[int, float, int, float, int], _RecycleCandidate]] = []
    for base in payload.candidates:
        t0, t1 = tier_fn(base)
        avail_now = max(0, soft_s11.get(base.planet.planet_id, 0))
        if t0 != 0 or t1 != 0 or avail_now <= 0 or base.hold_inflight:
            continue
        if payload.is_event:
            dyn: _RecycleCandidate | None = base if avail_now >= base.qty else None
        else:
            if ctx.tutorial_recycle_pending or (wave_num == 0 and debris_count <= 1):
                qty = avail_now
            elif rem_debris > 0:
                qty = max(1, min(avail_now, math.ceil(rem_debris / per_rec_cap)))
            else:
                qty = min(avail_now, base.qty)
            dyn = compute_wave_candidate_metrics(
                state,
                cfg,
                ctx,
                entry,
                base,
                qty,
                rem_debris if entry.known_debris > 0 else 0,
                miner_spec=miner_spec,
                cost_gate=cost_gate,
                yardstick=yardstick,
            )
        if dyn is None:
            continue
        if (
            fragment_hold_for_wave(
                ctx,
                entry,
                dyn,
                rem_debris,
                per_rec_cap,
                is_event=payload.is_event,
                incoming_1h_by_pid=incoming_1h_by_pid,
                docked_s11_by_pid=docked_s11_by_pid,
            )
            is not None
        ):
            continue
        same_p = 0 if is_same_planet_coords(dyn.planet, entry.norm_coords) else 1
        cand_p = priced_slot_rph_fast(dyn.rph, dyn.flight_s / 3600.0, hub_refs.get(dyn.planet.planet_id))
        exec_waves.append(((same_p, -cand_p, -dyn.exp_rubble, dyn.flight_s, dyn.planet.planet_id), dyn))
    if not exec_waves:
        return None, False
    best_key, best_rc = min(exec_waves, key=lambda item: item[0])
    return best_rc, (best_key[0] == 0)


def _fallback_held_recycle_wave(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    payload: _DebrisWorkPayload,
    soft_s11: dict[int, int],
    tier_fn: Callable[[_RecycleCandidate], tuple[int, int]],
    *,
    rem_debris: int,
    per_rec_cap: int,
    miner_spec: int,
    cost_gate: RecycleCostGate,
    yardstick: SlotYardstickSnapshot | None,
    incoming_1h_by_pid: Mapping[int, int] | None,
    docked_s11_by_pid: Mapping[int, int] | None,
) -> tuple[_RecycleCandidate, str] | None:
    entry = payload.entry
    docked = docked_s11_by_pid if docked_s11_by_pid is not None else soft_s11
    with_hulls = [c for c in payload.candidates if docked.get(c.planet.planet_id, 0) > 0]
    if not with_hulls:
        return None
    hub_refs = hub_pricing_refs_for_ctx(ctx, state)
    pick_base = min(
        with_hulls,
        key=lambda c: (
            *tier_fn(c),
            0
            if soft_s11.get(c.planet.planet_id, 0) >= c.qty
            else (1 if soft_s11.get(c.planet.planet_id, 0) > 0 else 2),
            0 if is_same_planet_coords(c.planet, entry.norm_coords) else 1,
            -priced_slot_rph_fast(c.rph, c.flight_s / 3600.0, hub_refs.get(c.planet.planet_id)),
            -c.exp_rubble,
            c.planet.planet_id,
        ),
    )
    soft_avail = max(0, soft_s11.get(pick_base.planet.planet_id, 0))
    docked_avail = max(0, docked.get(pick_base.planet.planet_id, 0))
    avail_h = soft_avail if soft_avail > 0 else docked_avail
    if avail_h <= 0 or (payload.is_event and avail_h < pick_base.qty):
        return None
    qty_h = pick_base.qty if avail_h >= pick_base.qty else avail_h
    dyn_h = compute_wave_candidate_metrics(
        state,
        cfg,
        ctx,
        entry,
        pick_base,
        qty_h,
        rem_debris if entry.known_debris > 0 else 0,
        miner_spec=miner_spec,
        cost_gate=cost_gate,
        yardstick=yardstick,
        allow_open_price_hold=True,
    )
    if dyn_h is None:
        return None
    frag_rsn = fragment_hold_for_wave(
        ctx,
        entry,
        dyn_h,
        rem_debris,
        per_rec_cap,
        is_event=payload.is_event,
        incoming_1h_by_pid=incoming_1h_by_pid,
        docked_s11_by_pid=docked_s11_by_pid,
    )
    extra = (
        frag_rsn if (frag_rsn and not pick_base.hold_inflight and (cfg.allow_raids or cfg.allow_galaxy_scan)) else ""
    )
    return replace(dyn_h, can_exec=False), extra


def assign_recycle_wave(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    payload: _DebrisWorkPayload,
    soft_s11: dict[int, int],
    tier_fn: Callable[[_RecycleCandidate], tuple[int, int]],
    consume_slot_fn: Callable[[_RecycleCandidate], bool],
    *,
    cost_gate: RecycleCostGate,
    yardstick: SlotYardstickSnapshot | None,
    per_rec_cap: int,
    miner_spec: int,
    debris_count: int,
    remaining_by_coord: dict[str, int],
    waves_by_coord: dict[str, int],
    incoming_1h_by_pid: Mapping[int, int] | None = None,
    docked_s11_by_pid: Mapping[int, int] | None = None,
) -> tuple[tuple[_HarvestSortKey, PlannedAction] | None, float | None]:
    """Assign the next `RECYCLE` wave and return `(action_entry, next_wave_rph)`."""
    entry = payload.entry
    wave_num = waves_by_coord.get(entry.norm_coords, 0)
    rem_debris = remaining_by_coord.get(entry.norm_coords, entry.known_debris)
    best_rc, is_own_same = _select_best_exec_wave(
        state,
        cfg,
        ctx,
        payload,
        soft_s11,
        tier_fn,
        wave_num=wave_num,
        rem_debris=rem_debris,
        per_rec_cap=per_rec_cap,
        miner_spec=miner_spec,
        debris_count=debris_count,
        cost_gate=cost_gate,
        yardstick=yardstick,
        incoming_1h_by_pid=incoming_1h_by_pid,
        docked_s11_by_pid=docked_s11_by_pid,
    )
    extra_hold_note = ""
    if best_rc is None:
        if wave_num > 0:
            return None, None
        fb = _fallback_held_recycle_wave(
            state,
            cfg,
            ctx,
            payload,
            soft_s11,
            tier_fn,
            rem_debris=rem_debris,
            per_rec_cap=per_rec_cap,
            miner_spec=miner_spec,
            cost_gate=cost_gate,
            yardstick=yardstick,
            incoming_1h_by_pid=incoming_1h_by_pid,
            docked_s11_by_pid=docked_s11_by_pid,
        )
        if fb is None:
            return None, None
        best_rc, extra_hold_note = fb
        consumed = False
    else:
        consumed = consume_slot_fn(best_rc)
        if consumed:
            soft_s11[best_rc.planet.planet_id] = max(0, soft_s11.get(best_rc.planet.planet_id, 0) - best_rc.qty)
    waves_by_coord[entry.norm_coords] = wave_num + 1

    followup_rph: float | None = None
    if consumed and not payload.is_event and not ctx.tutorial_recycle_pending and entry.known_debris > 0:
        rem_next = rem_debris - best_rc.qty * per_rec_cap
        remaining_by_coord[entry.norm_coords] = rem_next
        if rem_next > 0:
            followup_rph = pick_best_followup_wave_rph(
                state,
                cfg,
                ctx,
                payload,
                rem_next,
                soft_s11,
                tier_fn,
                per_rec_cap=per_rec_cap,
                miner_spec=miner_spec,
                cost_gate=cost_gate,
                yardstick=yardstick,
                incoming_1h_by_pid=incoming_1h_by_pid,
                docked_s11_by_pid=docked_s11_by_pid,
            )
    action_entry = build_recycle_harvest_entry(
        cfg,
        ctx,
        entry,
        best_rc,
        is_event=payload.is_event,
        own_same_planet_boost=(is_own_same and consumed),
        extra_hold_note=extra_hold_note,
        state=state,
    )
    return action_entry, followup_rph


def pick_best_followup_wave_rph(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    payload: _DebrisWorkPayload,
    rem_debris: int,
    soft_s11: Mapping[int, int],
    slot_tiers_fn: Callable[[_RecycleCandidate], tuple[int, int]],
    *,
    per_rec_cap: int,
    miner_spec: int,
    cost_gate: RecycleCostGate,
    yardstick: SlotYardstickSnapshot | None,
    incoming_1h_by_pid: Mapping[int, int] | None = None,
    docked_s11_by_pid: Mapping[int, int] | None = None,
) -> float | None:
    """Return best positive priced RPH among remaining hull/slot-ready planets for `rem_debris`, else None."""
    if rem_debris <= 0 or payload.is_event or ctx.tutorial_recycle_pending:
        return None
    need_s11 = max(1, math.ceil(rem_debris / per_rec_cap))
    hub_refs = hub_pricing_refs_for_ctx(ctx, state)
    best_rph: float | None = None
    for base in payload.candidates:
        if not base.can_exec or base.hold_inflight:
            continue
        t0, t1 = slot_tiers_fn(base)
        avail = max(0, int(soft_s11.get(base.planet.planet_id, 0)))
        if t0 != 0 or t1 != 0 or avail <= 0:
            continue
        cand = compute_wave_candidate_metrics(
            state,
            cfg,
            ctx,
            payload.entry,
            base,
            min(avail, need_s11),
            rem_debris,
            miner_spec=miner_spec,
            cost_gate=cost_gate,
            yardstick=yardstick,
        )
        if cand is None:
            continue
        if (
            fragment_hold_for_wave(
                ctx,
                payload.entry,
                cand,
                rem_debris,
                per_rec_cap,
                is_event=payload.is_event,
                incoming_1h_by_pid=incoming_1h_by_pid,
                docked_s11_by_pid=docked_s11_by_pid,
            )
            is not None
        ):
            continue
        c_p = priced_slot_rph_fast(cand.rph, cand.flight_s / 3600.0, hub_refs.get(cand.planet.planet_id))
        if best_rph is None or c_p > best_rph:
            best_rph = c_p
    return best_rph


__all__ = [
    "OWN_PLANET_RUBBLE_SORT_FLOOR",
    "_DebrisWorkPayload",
    "_HarvestSortKey",
    "_RecycleCandidate",
    "assign_recycle_wave",
    "build_recycle_harvest_entry",
    "compute_wave_candidate_metrics",
    "is_same_planet_coords",
    "pick_best_followup_wave_rph",
]
