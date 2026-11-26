"""Raid pairing: which origin raids which target, and with which of its docked hulls."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from backend.combat._loot_split import weighted_resource_value
from backend.combat.flight import estimate_fleet_flight_seconds, estimate_resource_per_hour
from backend.combat.raid_fleet import is_large_raid_loot, select_raid_fleet, too_small_for_capped_target
from backend.combat.simulator import RaidRecommendation, score_raid_target
from backend.combat.specs import plunder_percent_for_specs
from backend.core.account_end import resolve_remaining_end_hours
from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlanetState, has_in_flight_fleet_from_planet
from backend.core.page_cost import should_hold_attack_candidate
from backend.core.raid_ships import raid_hulls_docked
from backend.planner.heuristics._end_game import round_trip_clears_end_margin
from backend.planner.heuristics._fleet_context import _AttackEntry, _FleetContext
from backend.planner.heuristics._fleet_raid_rules import _raid_rules, _RaidRules

if TYPE_CHECKING:
    from backend.planner.heuristics._fleet_slots import _SlotReservations


@dataclass(frozen=True)
class _AttackCandidate:
    planet: PlanetState
    rec: RaidRecommendation
    total_res: int
    flight_s: float
    rph: float
    can_exec: bool
    hold_tut: bool
    ships: dict[str, int]
    hold_ships: bool = False
    hold_slots: bool = False
    # Cargo room that would make the raid large enough for its target; 0 when the raid may fly as it is.
    hold_cargo_floor: int = 0
    hold_page_cost: float = 0.0
    hold_recycle_floor: float = 0.0
    # A large raid that is ready is first in line for a fleet slot of its colony (`backend/core/raid_slots.py`).
    large: bool = False
    undefended: bool = False
    weighted_res: float = 0.0


@dataclass(frozen=True)
class _AttackWorkPayload:
    norm_coords: str
    tag: str
    target_label: str
    candidates: list[_AttackCandidate]


def _low_yield_hold_candidate(
    origin: PlanetState,
    rec: RaidRecommendation,
    rules: _RaidRules,
    entry: _AttackEntry,
    *,
    tutorial_fight_pending: bool,
    hold_tut: bool,
    ships: dict[str, int],
    total_res: int,
    flight_s: float,
    rph: float,
    weighted_res: float,
) -> _AttackCandidate | None:
    if tutorial_fight_pending or entry.res.is_zero():
        return None
    page_hold = should_hold_attack_candidate(
        expected_loot=weighted_res,
        page_threshold=rules.page_cost_threshold,
        view_price_res=rules.view_price_res,
        is_spacia=entry.slot.is_spacia,
        status_color=entry.slot.status_color,
        has_known_stock=True,
        is_tutorial=False,
    )
    rec_hold = (
        rules.recycle_floor_48h
        if (rules.recycle_floor_48h > 0.0 and float(rph) < rules.recycle_floor_48h - 1e-6)
        else 0.0
    )
    if page_hold <= 0.0 and rec_hold <= 0.0:
        return None
    return _AttackCandidate(
        origin,
        rec,
        total_res,
        flight_s,
        rph,
        False,
        hold_tut,
        ships,
        hold_page_cost=page_hold,
        hold_recycle_floor=rec_hold,
        weighted_res=weighted_res,
    )


def _build_attack_candidate(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    rules: _RaidRules,
    entry: _AttackEntry,
    origin: PlanetState,
    rec: RaidRecommendation,
    ships: dict[str, int],
    *,
    plunder_pct: int,
) -> _AttackCandidate | None:
    hold_tut = bool(ctx.tutorial_fight_pending and has_in_flight_fleet_from_planet(state, origin))
    hold_esc = bool(ctx.tutorial_escape_pending and not ctx.tutorial_fight_pending)
    can_exec = bool(
        cfg.allow_raids and ctx.pools.has_attack_fleet and rec.combat.safe_to_attack and not hold_tut and not hold_esc
    )
    total_res = max(0, int(rec.total_plunder_resources))
    if total_res <= 0:
        loot = rec.combat.expected_loot
        total_res = max(0, loot.pig_iron) + max(0, loot.metal) + max(0, loot.kryptonite) + max(0, loot.spice)
    weighted_res = (
        weighted_resource_value(rec.combat.expected_loot, rules.resource_weights)
        if rules.resource_weights is not None
        else float(total_res)
    )
    flight_s = float(rec.flight_seconds or 0.0) or estimate_fleet_flight_seconds(
        origin.coords, entry.norm_coords, ships, researches=state.researches, round_trip=True
    )
    rph = estimate_resource_per_hour(weighted_res, flight_s)
    if not ctx.tutorial_fight_pending and rules.min_rph > 0.0 and rph < rules.min_rph - 1e-6:
        return None
    capped = rec.is_spacia or not rec.is_inactive
    if (
        capped
        and ctx.pools.has_attack_fleet
        and not ctx.tutorial_fight_pending
        and too_small_for_capped_target(ships, entry.report, rules.capped_floor, plunder_percent=plunder_pct)
        and ctx.bash_tracker.attacks_last_24h(entry.norm_coords, timestamp=ctx.ref_now) > 0
    ):
        return _AttackCandidate(
            origin,
            rec,
            total_res,
            flight_s,
            rph,
            False,
            hold_tut,
            ships,
            hold_cargo_floor=rules.capped_floor,
            weighted_res=weighted_res,
        )
    held = _low_yield_hold_candidate(
        origin,
        rec,
        rules,
        entry,
        tutorial_fight_pending=ctx.tutorial_fight_pending,
        hold_tut=hold_tut,
        ships=ships,
        total_res=total_res,
        flight_s=flight_s,
        rph=rph,
        weighted_res=weighted_res,
    )
    if held is not None:
        return held
    large = can_exec and not ctx.tutorial_fight_pending and is_large_raid_loot(total_res, rules.capped_floor)
    undefended = bool(not entry.report.fleet and not entry.report.defense and rec.combat.defender_power <= 0.0)
    return _AttackCandidate(
        origin,
        rec,
        total_res,
        flight_s,
        rph,
        can_exec,
        hold_tut,
        ships,
        large=large,
        undefended=undefended,
        weighted_res=weighted_res,
    )


def _score_pair(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    rules: _RaidRules,
    entry: _AttackEntry,
    origin: PlanetState,
    docked: dict[str, int],
    rem_end_h: float | None = None,
) -> _AttackCandidate | None:
    """Score a raid from `origin` on the target of `entry` with the hulls still `docked` there."""
    plunder_pct = plunder_percent_for_specs(getattr(state, "specs", None))
    ships = select_raid_fleet(
        docked,
        entry.report,
        origin.coords,
        entry.norm_coords,
        researches=state.researches,
        plunder_percent=plunder_pct,
        allow_starbases=bool(getattr(cfg, "starbases_fly_missions", False)),
        resource_weights=rules.resource_weights,
    )
    if not ships and ctx.tutorial_fight_pending:
        ships = raid_hulls_docked(docked, allow_starbases=bool(getattr(cfg, "starbases_fly_missions", False)))
    if not ships:
        return None
    rec = score_raid_target(
        origin.coords,
        entry.slot,
        entry.report,
        ships,
        attacker_researches=state.researches,
        bash_tracker=ctx.bash_tracker,
        safety_margin=rules.safety_margin,
        min_loot_spice_eq=0.0 if (entry.res.is_zero() or ctx.tutorial_fight_pending) else rules.min_loot,
        allow_pvp_in_az=cfg.allow_pvp_in_az,
        timestamp=ctx.ref_now,
        plunder_percent=plunder_pct,
        resource_weights=rules.resource_weights,
    )
    if rec is None:
        return None
    cand = _build_attack_candidate(state, cfg, ctx, rules, entry, origin, rec, ships, plunder_pct=plunder_pct)
    if cand is not None and not round_trip_clears_end_margin(cand.flight_s, rem_end_h):
        return None
    return cand


def _rank(cand: _AttackCandidate, target: str, *, tutorial_fight: bool = False) -> tuple[float, float, float, int, str]:
    if tutorial_fight:
        return (0.0 if cand.undefended else 1.0, cand.flight_s, -cand.rph, cand.planet.planet_id, target)
    return (-cand.rph, -cand.weighted_res, cand.flight_s, cand.planet.planet_id, target)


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
    col_res = slots.col_res_by_planet.get(pid, 0)
    if used_now >= max_p - col_res:
        return False
    if cand is None or cand.large:
        return True
    reserved = slots.spy_res_for(ctx, origin) + slots.tr_res_by_planet.get(pid, 0) + col_res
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
            option.hold_cargo_floor > 0 or option.hold_page_cost > 0.0 or option.hold_recycle_floor > 0.0,
            _rank(option, target, tutorial_fight=tut_fight_active),
        ),
    )
    passes_thresholds = best.hold_cargo_floor <= 0 and best.hold_page_cost <= 0.0 and best.hold_recycle_floor <= 0.0
    if not (has_fleet and passes_thresholds):
        return best
    if _has_docked(docked[best.planet.planet_id], best.ships):
        slot_ok = _origin_has_raid_slot(best.planet, best, ctx, slots, raids_taken, low_taken)
        return replace(best, can_exec=False, hold_slots=not slot_ok, large=False) if not slot_ok else best
    return replace(best, can_exec=False, hold_ships=True, large=False)


def plan_raid_pairs(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    attack_entries: Sequence[_AttackEntry],
    *,
    slots: _SlotReservations | None = None,
    resource_weights: Mapping[str, float] | None = None,
) -> list[_AttackWorkPayload]:
    """Choose the origin and hulls of every raid by yield, counting docked hulls and slots once."""
    has_fleet = ctx.pools.has_attack_fleet
    origins = ctx.pools.attack_planets if has_fleet else [(ctx.pools.origin, {"s1": 1})]
    planet_of = {planet.planet_id: planet for planet, _ships in origins}
    docked = {planet.planet_id: dict(ships) for planet, ships in origins}
    entry_of = {entry.norm_coords: entry for entry in attack_entries}
    rules = _raid_rules(cfg, state, ctx, resource_weights=resource_weights)
    rem_h = resolve_remaining_end_hours(state, cfg, now_ts=ctx.ref_now)
    raids_taken: dict[int, int] = {}
    low_taken: dict[int, int] = {}

    def score(origin_id: int, targets: Iterable[str]) -> dict[str, _AttackCandidate]:
        scored: dict[str, _AttackCandidate] = {}
        for target in targets:
            cand = _score_pair(state, cfg, ctx, rules, entry_of[target], planet_of[origin_id], docked[origin_id], rem_h)
            if cand is not None:
                scored[target] = cand if has_fleet else replace(cand, hold_page_cost=0.0, hold_recycle_floor=0.0)
        return scored

    def launchable(scored: Mapping[str, _AttackCandidate]) -> dict[str, _AttackCandidate]:
        return {
            target: cand
            for target, cand in scored.items()
            if cand.hold_cargo_floor <= 0 and cand.hold_page_cost <= 0.0 and cand.hold_recycle_floor <= 0.0
        }

    with_all_hulls = {origin_id: score(origin_id, entry_of) for origin_id in docked}
    open_pairs = {
        origin_id: launchable(scored)
        for origin_id, scored in with_all_hulls.items()
        if _origin_has_raid_slot(planet_of[origin_id], None, ctx, slots, raids_taken, low_taken)
    }
    chosen: dict[str, _AttackCandidate] = {}
    tut_fight_active = ctx.tutorial_fight_pending
    while has_fleet:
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
                    launchable(score(other_id, list(scored))) if (docked[other_id] and has_slot) else {}
                )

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
