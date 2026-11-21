"""Raid pairing: which origin raids which target, and with which of its docked hulls."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace

from backend.combat.flight import estimate_fleet_flight_seconds, estimate_resource_per_hour
from backend.combat.raid_fleet import select_raid_fleet
from backend.combat.simulator import RaidRecommendation, score_raid_target
from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlanetState, has_in_flight_fleet_from_planet
from backend.planner.heuristics._common import _safe_strategy_float
from backend.planner.heuristics._fleet_context import _AttackEntry, _FleetContext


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


def _raid_rules(cfg: StrategyConfig) -> _RaidRules:
    margin = _safe_strategy_float(getattr(cfg, "combat_safety_margin", 1.4), 1.4)
    return _RaidRules(
        min_loot=max(0.0, _safe_strategy_float(getattr(cfg, "raid_min_loot_spice_eq", 1500.0), 1500.0)),
        min_rph=max(0.0, _safe_strategy_float(getattr(cfg, "attack_min_res_per_hour", 0.0), 0.0)),
        safety_margin=margin if margin > 0.0 else 1.4,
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
    ships = select_raid_fleet(docked, entry.report, origin.coords, entry.norm_coords, researches=state.researches)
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
    return _AttackCandidate(origin, rec, total_res, flight_s, rph, can_exec, hold_tut, ships)


def _rank(cand: _AttackCandidate, target: str) -> tuple[float, int, float, int, str]:
    return (-cand.rph, -cand.total_res, cand.flight_s, cand.planet.planet_id, target)


def plan_raid_pairs(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    attack_entries: Sequence[_AttackEntry],
) -> list[_AttackWorkPayload]:
    """Choose the origin and the hulls of every raid by yield, counting each docked hull once.

    Pairs are taken best resources per hour first. A raid takes only the hulls that pay
    (`select_raid_fleet`), they leave the origin's pool, and the origin's other targets are scored
    again with what is left, so one colony can raid several targets in a cycle and no raid is planned
    on hulls another raid already took. A target no hull is left for stays in the plan on hold, shown
    with the fleet of its best origin. Until 2026-11-21 a target went to whichever origin seemed to
    have a free slot, and every raid took every hull docked.
    """
    has_fleet = ctx.pools.has_attack_fleet
    origins = ctx.pools.attack_planets if has_fleet else [(ctx.pools.origin, {"s1": 1})]
    planet_of = {planet.planet_id: planet for planet, _ships in origins}
    docked = {planet.planet_id: dict(ships) for planet, ships in origins}
    entry_of = {entry.norm_coords: entry for entry in attack_entries}
    rules = _raid_rules(cfg)

    def score(origin_id: int, targets: Iterable[str]) -> dict[str, _AttackCandidate]:
        scored: dict[str, _AttackCandidate] = {}
        for target in targets:
            cand = _score_pair(state, cfg, ctx, rules, entry_of[target], planet_of[origin_id], docked[origin_id])
            if cand is not None:
                scored[target] = cand
        return scored

    with_all_hulls = {origin_id: score(origin_id, entry_of) for origin_id in docked}
    open_pairs = {origin_id: dict(scored) for origin_id, scored in with_all_hulls.items()}
    chosen: dict[str, _AttackCandidate] = {}
    while has_fleet:
        ranked = [
            (_rank(cand, target), origin_id)
            for origin_id, scored in open_pairs.items()
            for target, cand in scored.items()
        ]
        if not ranked:
            break
        (_neg_rph, _neg_res, _flight_s, _pid, target), origin_id = min(ranked)
        cand = open_pairs[origin_id][target]
        chosen[target] = cand
        docked[origin_id] = {k: left for k, n in docked[origin_id].items() if (left := n - cand.ships.get(k, 0)) > 0}
        for other_id, scored in open_pairs.items():
            scored.pop(target, None)
            if other_id == origin_id:
                open_pairs[other_id] = score(other_id, list(scored)) if docked[other_id] else {}

    payloads: list[_AttackWorkPayload] = []
    for target, entry in entry_of.items():
        picked = chosen.get(target)
        if picked is None:
            options = [scored[target] for scored in with_all_hulls.values() if target in scored]
            if not options:
                continue
            best = min(options, key=lambda option: _rank(option, target))
            picked = replace(best, can_exec=False, hold_ships=True) if has_fleet else best
        payloads.append(_AttackWorkPayload(target, entry.tag, entry.target_label, [picked]))
    return payloads
