"""Yardstick slot reservation builder, harvest tier accounting, and RECYCLE wave assignment."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace

from backend.combat.harvest_floor import RecycleCostGate
from backend.combat.slot_yardstick import summarize_slot_yardstick
from backend.core.config import StrategyConfig
from backend.core.event_rules import RUBBLE_EVENT_PREFIX
from backend.core.full_events import is_recycle_event_active
from backend.core.model import GameState, PlanetState
from backend.planner.heuristics._fleet_context import _FleetContext
from backend.planner.heuristics._fleet_harvest_waves import (
    _DebrisWorkPayload,
    _HarvestSortKey,
    _RecycleCandidate,
    assign_recycle_wave,
)
from backend.planner.heuristics._fleet_slots import _SlotReservations
from backend.planner.heuristics._types import PlannedAction


def build_yardstick_base_slots(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    res_spy_cfg: int,
    spy_only_res: bool,
    all_spy_planet_ids: set[int],
) -> _SlotReservations:
    """Construct `_SlotReservations` populated with the colony's slot-yardstick snapshot."""
    raw_slots = _SlotReservations(res_spy_cfg, spy_only_res, all_spy_planet_ids, {}, {}, {})
    reserved_spy_by_pid = {p.planet_id: raw_slots.spy_res_for(ctx, p) for p in state.planets}
    yardstick = summarize_slot_yardstick(
        state,
        cfg,
        fleet_slot_limits={p.planet_id: ctx.physical_max_slots_for(p) for p in state.planets},
        reserved_spy_by_pid=reserved_spy_by_pid,
    )
    full_events = bool(getattr(cfg, "full_events_mode", False))
    rubble_bypass = bool(getattr(cfg, "rubble_event_bypass_low_cap", True)) or full_events
    return replace(raw_slots, yardstick=yardstick, rubble_bypass_low_cap=rubble_bypass, full_events_mode=full_events)


def _has_low_headroom(
    slots: _SlotReservations,
    soft_low_slots: Mapping[int, int],
    planet: PlanetState,
    *,
    kind: str,
    priority: str,
    rph: float,
    is_priority: bool = False,
    reason: str = "",
) -> bool:
    if not slots.is_low_value_for(
        planet, kind=kind, priority=priority, rph=rph, is_priority=is_priority, reason=reason
    ):
        return True
    return bool(soft_low_slots.get(planet.planet_id, 1) > 0)


def _consume_soft_harvest_slot(
    ctx: _FleetContext,
    slots: _SlotReservations,
    soft_free_slots: dict[int, int],
    soft_low_slots: dict[int, int],
    planet: PlanetState,
    *,
    kind: str,
    rph: float,
    is_priority: bool = False,
    reason: str = "",
    is_event: bool = False,
) -> bool:
    free_here = slots.free_event_slots(ctx, planet) if is_event else slots.free_harvest_slots(ctx, planet)
    if free_here <= 0 or not _has_low_headroom(
        slots, soft_low_slots, planet, kind=kind, priority="P2", rph=rph, is_priority=is_priority, reason=reason
    ):
        return False
    pid = planet.planet_id
    if soft_free_slots.get(pid, 0) > 0:
        soft_free_slots[pid] -= 1
    if (
        pid in soft_low_slots
        and slots.is_low_value_for(planet, kind=kind, priority="P2", rph=rph, is_priority=is_priority, reason=reason)
        and soft_low_slots[pid] > 0
    ):
        soft_low_slots[pid] -= 1
    return True


def _cand_slot_tiers(
    ctx: _FleetContext,
    slots: _SlotReservations,
    soft_free_slots: Mapping[int, int],
    soft_low_slots: Mapping[int, int],
    planet: PlanetState,
    *,
    can_exec: bool,
    kind: str,
    rph: float,
    is_priority: bool = False,
    reason: str = "",
    is_event: bool = False,
) -> tuple[int, int]:
    low_ok = _has_low_headroom(
        slots, soft_low_slots, planet, kind=kind, priority="P2", rph=rph, is_priority=is_priority, reason=reason
    )
    free_here = slots.free_event_slots(ctx, planet) if is_event else slots.free_harvest_slots(ctx, planet)
    t0 = 0 if (can_exec and free_here > 0 and low_ok) else 1
    t1 = 0 if (soft_free_slots.get(planet.planet_id, 0) > 0 and low_ok) else 1
    return t0, t1


def _assign_recycle_item(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    slots: _SlotReservations,
    soft_free_slots: dict[int, int],
    soft_low_slots: dict[int, int],
    soft_s11: dict[int, int],
    payload: _DebrisWorkPayload,
    *,
    cost_gate: RecycleCostGate,
    per_rec_cap: int,
    miner_spec: int,
    debris_count: int,
    remaining_by_coord: dict[str, int],
    waves_by_coord: dict[str, int],
    incoming_1h_by_pid: Mapping[int, int],
    docked_s11_by_pid: Mapping[int, int],
) -> tuple[tuple[_HarvestSortKey, PlannedAction] | None, float | None]:
    is_spec = bool(payload.entry.is_special_rubble)
    ev_rsn = RUBBLE_EVENT_PREFIX if payload.is_event else ("Special event rubble:" if is_spec else "")
    rec_ev_active = is_recycle_event_active(state, cfg, now_ts=ctx.ref_now)
    is_ev_rec = bool(
        (slots.full_events_mode and (payload.is_event or is_spec or rec_ev_active)) or (is_spec and rec_ev_active)
    )

    def _tiers_for(cand: _RecycleCandidate) -> tuple[int, int]:
        return _cand_slot_tiers(
            ctx,
            slots,
            soft_free_slots,
            soft_low_slots,
            cand.planet,
            can_exec=cand.can_exec,
            kind="RECYCLE",
            rph=cand.rph,
            is_priority=is_ev_rec,
            reason=ev_rsn,
            is_event=is_ev_rec,
        )

    def _consume_for(cand: _RecycleCandidate) -> bool:
        return bool(
            cand.can_exec
            and _consume_soft_harvest_slot(
                ctx,
                slots,
                soft_free_slots,
                soft_low_slots,
                cand.planet,
                kind="RECYCLE",
                rph=cand.rph,
                is_priority=is_ev_rec,
                reason=ev_rsn,
                is_event=is_ev_rec,
            )
        )

    return assign_recycle_wave(
        state,
        cfg,
        ctx,
        payload,
        soft_s11,
        _tiers_for,
        _consume_for,
        cost_gate=cost_gate,
        yardstick=slots.yardstick,
        per_rec_cap=per_rec_cap,
        miner_spec=miner_spec,
        debris_count=debris_count,
        remaining_by_coord=remaining_by_coord,
        waves_by_coord=waves_by_coord,
        incoming_1h_by_pid=incoming_1h_by_pid,
        docked_s11_by_pid=docked_s11_by_pid,
    )


def harvest_item_event_tier(
    kind: str,
    is_debris_event: bool,
    is_spacia_attack: bool,
    full_ev: bool,
    rec_ev_active: bool,
    is_special_rubble: bool = False,
) -> int:
    """Return `-1` for special glowing event rubble, `0` for event harvest items under Full Events, else `1`."""
    if kind == "RECYCLE" and is_special_rubble and (full_ev or rec_ev_active):
        return -1
    if not full_ev:
        return 1
    if kind == "RECYCLE" and (is_debris_event or rec_ev_active):
        return 0
    return 0 if (kind == "ATTACK" and is_spacia_attack) else 1
