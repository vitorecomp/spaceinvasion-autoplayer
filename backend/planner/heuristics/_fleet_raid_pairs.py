"""Raid pairing: which origin raids which target, and with which of its docked hulls."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from backend.combat.cargo import fleet_cargo_capacity
from backend.combat.flight import estimate_fleet_flight_seconds, estimate_resource_per_hour
from backend.combat.raid_fleet import (
    capped_target_cargo_floor,
    is_large_raid_loot,
    select_raid_fleet,
    too_small_for_capped_target,
)
from backend.combat.simulator import RaidRecommendation, score_raid_target
from backend.combat.slot_yardstick import extract_recycle_median_rph_48h
from backend.combat.specs import plunder_percent_for_specs
from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlanetState, has_in_flight_fleet_from_planet
from backend.core.page_cost import extract_attack_page_cost_params, should_hold_attack_by_page_cost
from backend.core.raid_ships import RAID_CARGO_HULL_KEYS, raid_hulls_docked
from backend.planner.heuristics._cargo_helpers import _in_flight_ship_counts
from backend.planner.heuristics._common import _safe_strategy_float, _safe_strategy_int
from backend.planner.heuristics._fleet_context import _AttackEntry, _FleetContext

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


@dataclass(frozen=True)
class _AttackWorkPayload:
    norm_coords: str
    tag: str
    target_label: str
    candidates: list[_AttackCandidate]


@dataclass(frozen=True)
class _RaidRules:
    min_loot: float
    min_rph: float
    safety_margin: float
    capped_floor: int
    page_cost_threshold: float = 0.0
    recycle_floor_48h: float = 0.0


def _raid_cargo_room(state: GameState, ctx: _FleetContext) -> int:
    """Return the cargo room of every raid cargo hull the empire owns: docked at a raid origin or in flight."""
    hulls = dict.fromkeys(RAID_CARGO_HULL_KEYS, 0)
    for _planet, ships in ctx.pools.attack_planets:
        for key in RAID_CARGO_HULL_KEYS:
            hulls[key] += max(0, ships.get(key, 0))
    in_flight = _in_flight_ship_counts(state).get("empire_in_flight")
    if isinstance(in_flight, Mapping):
        for key in RAID_CARGO_HULL_KEYS:
            hulls[key] += max(0, _safe_strategy_int(in_flight.get(key, 0), 0))
    return fleet_cargo_capacity({key: count for key, count in hulls.items() if count > 0})


def _raid_rules(cfg: StrategyConfig, state: GameState, ctx: _FleetContext) -> _RaidRules:
    margin = _safe_strategy_float(getattr(cfg, "combat_safety_margin", 1.4), 1.4)
    _pc_on, _pc_price, _est_atk, pc_thresh = extract_attack_page_cost_params(state, cfg)
    return _RaidRules(
        min_loot=max(0.0, _safe_strategy_float(getattr(cfg, "raid_min_loot_spice_eq", 1500.0), 1500.0)),
        min_rph=max(0.0, _safe_strategy_float(getattr(cfg, "attack_min_res_per_hour", 0.0), 0.0)),
        safety_margin=margin if margin > 0.0 else 1.4,
        capped_floor=capped_target_cargo_floor(_raid_cargo_room(state, ctx)),
        page_cost_threshold=pc_thresh,
        recycle_floor_48h=extract_recycle_median_rph_48h(state),
    )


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
) -> _AttackCandidate | None:
    if tutorial_fight_pending or entry.res.is_zero():
        return None
    page_hold = (
        rules.page_cost_threshold
        if should_hold_attack_by_page_cost(
            expected_loot=total_res,
            threshold_res=rules.page_cost_threshold,
            has_known_stock=True,
            is_tutorial=False,
        )
        else 0.0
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
    )


def _score_pair(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    rules: _RaidRules,
    entry: _AttackEntry,
    origin: PlanetState,
    docked: dict[str, int],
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
    )
    if rec is None:
        return None
    hold_tut = bool(ctx.tutorial_fight_pending and has_in_flight_fleet_from_planet(state, origin))
    hold_esc = bool(ctx.tutorial_escape_pending and not ctx.tutorial_fight_pending)
    can_exec = bool(
        cfg.allow_raids and ctx.pools.has_attack_fleet and rec.combat.safe_to_attack and not hold_tut and not hold_esc
    )
    total_res = max(0, int(rec.total_plunder_resources))
    if total_res <= 0:
        loot = rec.combat.expected_loot
        total_res = max(0, loot.pig_iron) + max(0, loot.metal) + max(0, loot.kryptonite) + max(0, loot.spice)
    flight_s = float(rec.flight_seconds or 0.0)
    if flight_s <= 0.0:
        flight_s = estimate_fleet_flight_seconds(
            origin.coords, entry.norm_coords, ships, researches=state.researches, round_trip=True
        )
    rph = estimate_resource_per_hour(total_res, flight_s)
    if not ctx.tutorial_fight_pending and rules.min_rph > 0.0 and rph < rules.min_rph - 1e-6:
        return None
    # Active players take 3 attacks in 24h and Spacia takes 3 plus specialization extras; inactives have no cap.
    # A small raid may only be the first of them; subsequent attacks stay for a large fleet.
    capped = rec.is_spacia or not rec.is_inactive
    if (
        capped
        and ctx.pools.has_attack_fleet
        and not ctx.tutorial_fight_pending
        and too_small_for_capped_target(ships, entry.report, rules.capped_floor, plunder_percent=plunder_pct)
        and ctx.bash_tracker.attacks_last_24h(entry.norm_coords, timestamp=ctx.ref_now) > 0
    ):
        return _AttackCandidate(
            origin, rec, total_res, flight_s, rph, False, hold_tut, ships, hold_cargo_floor=rules.capped_floor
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
    )
    if held is not None:
        return held
    large = can_exec and not ctx.tutorial_fight_pending and is_large_raid_loot(total_res, rules.capped_floor)
    undefended = bool(not entry.report.fleet and not entry.report.defense and rec.combat.defender_power <= 0.0)
    return _AttackCandidate(
        origin, rec, total_res, flight_s, rph, can_exec, hold_tut, ships, large=large, undefended=undefended
    )


def _rank(cand: _AttackCandidate, target: str, *, tutorial_fight: bool = False) -> tuple[float, float, float, int, str]:
    if tutorial_fight:
        return (0.0 if cand.undefended else 1.0, cand.flight_s, -cand.rph, cand.planet.planet_id, target)
    return (-cand.rph, -cand.total_res, cand.flight_s, cand.planet.planet_id, target)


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
) -> list[_AttackWorkPayload]:
    """Choose the origin and the hulls of every raid by yield, counting docked hulls and free slots once.

    Pairs are taken best resources per hour first across origins that have both docked hulls and free
    fleet slots. A raid takes only the hulls that pay (`select_raid_fleet`), they leave the origin's pool,
    and one slot is consumed from that origin before the remaining targets are scored again, spreading
    raids across every colony with docked cargo and open slots. Targets left over when no free-slot origin
    can serve them stay in the plan on hold.
    """
    has_fleet = ctx.pools.has_attack_fleet
    origins = ctx.pools.attack_planets if has_fleet else [(ctx.pools.origin, {"s1": 1})]
    planet_of = {planet.planet_id: planet for planet, _ships in origins}
    docked = {planet.planet_id: dict(ships) for planet, ships in origins}
    entry_of = {entry.norm_coords: entry for entry in attack_entries}
    rules = _raid_rules(cfg, state, ctx)
    raids_taken: dict[int, int] = {}
    low_taken: dict[int, int] = {}

    def score(origin_id: int, targets: Iterable[str]) -> dict[str, _AttackCandidate]:
        scored: dict[str, _AttackCandidate] = {}
        for target in targets:
            cand = _score_pair(state, cfg, ctx, rules, entry_of[target], planet_of[origin_id], docked[origin_id])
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
