"""Raid pairing: which origin raids which target, and with which of its docked hulls."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING

from backend.combat.harvest_floor import ReadyHarvestDemand
from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlanetState
from backend.planner.heuristics._fleet_context import _AttackEntry, _FleetContext
from backend.planner.heuristics._fleet_raid_rules import _raid_rules
from backend.planner.heuristics._fleet_raid_scoring import (
    _AttackCandidate as _AttackCandidate,
)
from backend.planner.heuristics._fleet_raid_scoring import (
    _AttackWorkPayload as _AttackWorkPayload,
)
from backend.planner.heuristics._fleet_raid_scoring import score_raid_pair

if TYPE_CHECKING:
    from backend.planner.heuristics._fleet_slots import _SlotReservations


def _rank(cand: _AttackCandidate, target: str, *, tutorial_fight: bool = False) -> tuple[float, float, float, int, str]:
    if tutorial_fight:
        return (0.0 if cand.undefended else 1.0, cand.flight_s, -cand.rph, cand.planet.planet_id, target)
    return (-cand.priced_rph, -cand.weighted_res, cand.flight_s, cand.planet.planet_id, target)


def _has_docked(pool: Mapping[str, int], ships: Mapping[str, int]) -> bool:
    return all(pool.get(key, 0) >= max(0, count) for key, count in ships.items() if count > 0)


def _origin_has_raid_slot(
    origin: PlanetState,
    cand: _AttackCandidate | None,
    ctx: _FleetContext,
    slots: _SlotReservations | None,
    raids_taken: Mapping[int, int],
    low_taken: Mapping[int, int],
) -> bool:
    if slots is None:
        return True
    pid = origin.planet_id
    used_now = ctx.used_slots_for(origin) + raids_taken.get(pid, 0)
    max_p = ctx.max_slots_for(origin)
    save_res = ctx.save_res_for(origin)
    col_res = slots.col_res_by_planet.get(pid, 0)
    if used_now >= max_p - save_res - col_res:
        return False
    if cand is None or cand.large:
        return True
    reserved = save_res + slots.spy_res_for(ctx, origin) + slots.tr_res_by_planet.get(pid, 0) + col_res
    if used_now >= max_p - reserved:
        return False
    rem_low = slots.free_low_slots(ctx, origin, dispatched_low=low_taken.get(pid, 0))
    if rem_low is not None and rem_low <= 0:
        if slots.is_low_value_for(origin, kind="ATTACK", priority="P2", rph=cand.rph, is_priority=False):
            return False
    return True


def _pick_unlaunched_raid_pair(
    options: Sequence[_AttackCandidate],
    target: str,
    *,
    has_fleet: bool,
    tut_fight_active: bool,
    docked: Mapping[int, Mapping[str, int]],
    ctx: _FleetContext,
    slots: _SlotReservations | None,
    raids_taken: Mapping[int, int],
    low_taken: Mapping[int, int],
) -> _AttackCandidate:
    # A fleet that is large enough once its hulls are back is shown before one that is too small.
    best = min(
        options,
        key=lambda option: (
            option.hold_cargo_floor > 0
            or option.hold_page_cost > 0.0
            or option.hold_recycle_floor > 0.0
            or option.hold_hub_slot_cost is not None
            or bool(option.hold_open_price),
            _rank(option, target, tutorial_fight=tut_fight_active),
        ),
    )
    passes_thresholds = (
        best.hold_cargo_floor <= 0
        and best.hold_page_cost <= 0.0
        and best.hold_recycle_floor <= 0.0
        and best.hold_hub_slot_cost is None
        and not best.hold_open_price
    )
    if not (has_fleet and passes_thresholds):
        return best
    if _has_docked(docked[best.planet.planet_id], best.ships):
        slot_ok = _origin_has_raid_slot(best.planet, best, ctx, slots, raids_taken, low_taken)
        return replace(best, can_exec=False, hold_slots=not slot_ok, large=False) if not slot_ok else best
    return replace(best, can_exec=False, hold_ships=True, large=False)


def _launchable_candidates(scored: Mapping[str, _AttackCandidate]) -> dict[str, _AttackCandidate]:
    return {
        target: cand
        for target, cand in scored.items()
        if cand.hold_cargo_floor <= 0
        and cand.hold_page_cost <= 0.0
        and cand.hold_recycle_floor <= 0.0
        and cand.hold_hub_slot_cost is None
        and not cand.hold_open_price
    }


def _greedy_assign_raid_pairs(
    open_pairs: dict[int, dict[str, _AttackCandidate]],
    docked: dict[int, dict[str, int]],
    planet_of: Mapping[int, PlanetState],
    ctx: _FleetContext,
    slots: _SlotReservations | None,
    raids_taken: dict[int, int],
    low_taken: dict[int, int],
    rescore_fn: Callable[[int, Iterable[str]], dict[str, _AttackCandidate]],
) -> dict[str, _AttackCandidate]:
    chosen: dict[str, _AttackCandidate] = {}
    tut_fight_active = ctx.tutorial_fight_pending
    while True:
        ranked = [
            (_rank(cand, target, tutorial_fight=tut_fight_active), origin_id)
            for origin_id, scored in open_pairs.items()
            for target, cand in scored.items()
            if _origin_has_raid_slot(planet_of[origin_id], cand, ctx, slots, raids_taken, low_taken)
        ]
        if not ranked:
            break
        (_neg_rph, _neg_res, _flight_s, _pid, target), origin_id = min(ranked)
        cand = open_pairs[origin_id][target]
        chosen[target] = cand
        docked[origin_id] = {k: left for k, n in docked[origin_id].items() if (left := n - cand.ships.get(k, 0)) > 0}
        raids_taken[origin_id] = raids_taken.get(origin_id, 0) + 1
        if slots is not None and slots.is_low_value_for(
            cand.planet, kind="ATTACK", priority="P2", rph=cand.rph, is_priority=cand.large
        ):
            low_taken[origin_id] = low_taken.get(origin_id, 0) + 1
        for other_id, scored in open_pairs.items():
            scored.pop(target, None)
            if other_id == origin_id:
                has_slot = _origin_has_raid_slot(planet_of[other_id], None, ctx, slots, raids_taken, low_taken)
                open_pairs[other_id] = (
                    _launchable_candidates(rescore_fn(other_id, list(scored)))
                    if (docked[other_id] and has_slot)
                    else {}
                )
    return chosen


def plan_raid_pairs(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    attack_entries: Sequence[_AttackEntry],
    *,
    slots: _SlotReservations | None = None,
    resource_weights: Mapping[str, float] | None = None,
    harvest_demand: ReadyHarvestDemand | None = None,
) -> list[_AttackWorkPayload]:
    """Choose the origin and hulls of every raid by yield, counting docked hulls and slots once."""
    has_fleet = ctx.pools.has_attack_fleet
    origins = ctx.pools.attack_planets if has_fleet else [(ctx.pools.origin, {"s1": 1})]
    planet_of = {planet.planet_id: planet for planet, _ships in origins}
    docked = {planet.planet_id: dict(ships) for planet, ships in origins}
    entry_of = {entry.norm_coords: entry for entry in attack_entries}
    rules = _raid_rules(cfg, state, ctx, resource_weights=resource_weights)
    raids_taken: dict[int, int] = {}
    low_taken: dict[int, int] = {}

    def score(origin_id: int, targets: Iterable[str]) -> dict[str, _AttackCandidate]:
        scored: dict[str, _AttackCandidate] = {}
        for target in targets:
            cand = score_raid_pair(
                state,
                cfg,
                ctx,
                rules,
                entry_of[target],
                planet_of[origin_id],
                docked[origin_id],
                slots=slots,
                harvest_demand=harvest_demand,
                raids_taken=raids_taken.get(origin_id, 0),
                low_taken=low_taken.get(origin_id, 0),
            )
            if cand is None:
                continue
            scored[target] = (
                cand
                if has_fleet
                else replace(
                    cand,
                    hold_page_cost=0.0,
                    hold_fuel_cost=0.0,
                    hold_recycle_floor=0.0,
                    hold_hub_slot_cost=None,
                    hold_open_price="",
                )
            )
        return scored

    with_all_hulls = {origin_id: score(origin_id, entry_of) for origin_id in docked}
    open_pairs = {
        origin_id: _launchable_candidates(scored)
        for origin_id, scored in with_all_hulls.items()
        if _origin_has_raid_slot(planet_of[origin_id], None, ctx, slots, raids_taken, low_taken)
    }
    chosen = (
        _greedy_assign_raid_pairs(open_pairs, docked, planet_of, ctx, slots, raids_taken, low_taken, score)
        if has_fleet
        else {}
    )
    tut_fight_active = ctx.tutorial_fight_pending
    payloads: list[_AttackWorkPayload] = []
    for target, entry in entry_of.items():
        picked = chosen.get(target)
        if picked is None:
            options = [scored[target] for scored in with_all_hulls.values() if target in scored]
            if not options:
                continue
            picked = _pick_unlaunched_raid_pair(
                options,
                target,
                has_fleet=has_fleet,
                tut_fight_active=tut_fight_active,
                docked=docked,
                ctx=ctx,
                slots=slots,
                raids_taken=raids_taken,
                low_taken=low_taken,
            )
        payloads.append(_AttackWorkPayload(target, entry.tag, entry.target_label, [picked]))
    return payloads
