"""Raid pairing: which origin raids which target, and with which of its docked hulls."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from backend.combat._loot_split import weighted_resource_value
from backend.combat.flight import BashTracker, estimate_fleet_flight_seconds, estimate_resource_per_hour
from backend.combat.raid_fleet import (
    has_non_neutral_weights,
    is_large_raid_loot,
    select_raid_fleet,
    too_small_for_capped_target,
)
from backend.combat.simulator import RaidRecommendation, score_raid_target
from backend.combat.specs import plunder_percent_for_specs
from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlanetState, has_in_flight_fleet_from_planet
from backend.core.raid_ships import raid_hulls_docked
from backend.planner.heuristics._fleet_bash import clone_bash_tracker
from backend.planner.heuristics._fleet_context import _AttackEntry, _FleetContext
from backend.planner.heuristics._fleet_raid_rules import (
    _raid_rules,
    _RaidRules,
    _TargetWaveMeta,
    bash_allows_wave_at_arrival,
    est_one_way_seconds,
    extract_target_wave_meta,
    hold_yield_thresholds,
    refill_entry_for_arrival,
)
from backend.planner.heuristics._fleet_raid_waves import (
    build_raid_work_payloads,
    is_launchable_candidate,
    run_greedy_wave_selection,
)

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
    wave: int = 1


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
    bash_tracker: BashTracker | None = None,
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
    eff_bash = bash_tracker if bash_tracker is not None else ctx.bash_tracker
    capped = rec.is_spacia or not rec.is_inactive
    if (
        capped
        and ctx.pools.has_attack_fleet
        and not ctx.tutorial_fight_pending
        and too_small_for_capped_target(ships, entry.report, rules.capped_floor, plunder_percent=plunder_pct)
        and eff_bash.attacks_last_24h(entry.norm_coords, timestamp=ctx.ref_now) > 0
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
    page_hold, rec_hold = hold_yield_thresholds(
        rules, entry, tutorial_fight_pending=ctx.tutorial_fight_pending, weighted_res=weighted_res, rph=rph
    )
    if page_hold > 0.0 or rec_hold > 0.0:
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
    *,
    bash_tracker: BashTracker | None = None,
    min_marginal_loot_per_cap: float = 0.0,
    meta: _TargetWaveMeta | None = None,
) -> _AttackCandidate | None:
    """Score a raid from `origin` on the target of `entry` with the hulls still `docked` there."""
    plunder_pct = plunder_percent_for_specs(getattr(state, "specs", None))
    allow_sb = bool(getattr(cfg, "starbases_fly_missions", False))
    eff_entry = (
        refill_entry_for_arrival(
            entry,
            meta,
            arrival_ts=ctx.ref_now
            + est_one_way_seconds(state, origin, entry.norm_coords, docked, allow_starbases=allow_sb),
        )
        if meta is not None
        else entry
    )
    ships = select_raid_fleet(
        docked,
        eff_entry.report,
        origin.coords,
        eff_entry.norm_coords,
        researches=state.researches,
        plunder_percent=plunder_pct,
        allow_starbases=allow_sb,
        resource_weights=rules.resource_weights,
        min_marginal_loot_per_cap=min_marginal_loot_per_cap,
    )
    if not ships and ctx.tutorial_fight_pending:
        ships = raid_hulls_docked(docked, allow_starbases=allow_sb)
    if not ships:
        return None
    eff_bash = bash_tracker if bash_tracker is not None else ctx.bash_tracker
    rec = score_raid_target(
        origin.coords,
        eff_entry.slot,
        eff_entry.report,
        ships,
        attacker_researches=state.researches,
        bash_tracker=eff_bash,
        safety_margin=rules.safety_margin,
        min_loot_spice_eq=0.0 if (eff_entry.res.is_zero() or ctx.tutorial_fight_pending) else rules.min_loot,
        allow_pvp_in_az=cfg.allow_pvp_in_az,
        timestamp=ctx.ref_now,
        plunder_percent=plunder_pct,
        resource_weights=rules.resource_weights,
    )
    if rec is None:
        return None
    if has_non_neutral_weights(rules.resource_weights) and not bash_allows_wave_at_arrival(
        eff_bash, eff_entry, now_ts=ctx.ref_now, flight_seconds=float(rec.flight_seconds or 0.0)
    ):
        return None
    return _build_attack_candidate(
        state, cfg, ctx, rules, eff_entry, origin, rec, ships, plunder_pct=plunder_pct, bash_tracker=eff_bash
    )


def _rank(cand: _AttackCandidate, target: str, tutorial_fight: bool = False) -> tuple[float, float, float, int, str]:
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
    """Choose the origin, wave, and hulls of every raid by yield, counting docked hulls and slots once."""
    has_fleet = ctx.pools.has_attack_fleet
    origins = ctx.pools.attack_planets if has_fleet else [(ctx.pools.origin, {"s1": 1})]
    planet_of = {planet.planet_id: planet for planet, _ships in origins}
    docked = {planet.planet_id: dict(ships) for planet, ships in origins}
    entry_of = {entry.norm_coords: entry for entry in attack_entries}
    rules = _raid_rules(cfg, state, ctx, resource_weights=resource_weights)
    multi_wave = has_non_neutral_weights(rules.resource_weights)
    sim_bash = clone_bash_tracker(ctx.bash_tracker) if multi_wave else ctx.bash_tracker
    plunder_pct = plunder_percent_for_specs(getattr(state, "specs", None))
    wave_meta = extract_target_wave_meta(state, ctx, attack_entries, plunder_pct=plunder_pct, multi_wave=multi_wave)
    raids_taken: dict[int, int] = {}
    low_taken: dict[int, int] = {}

    def score_one(
        entry: _AttackEntry,
        origin: PlanetState,
        pool: dict[str, int],
        tracker: BashTracker,
        opp: float,
        meta: _TargetWaveMeta | None,
    ) -> _AttackCandidate | None:
        return _score_pair(
            state, cfg, ctx, rules, entry, origin, pool, bash_tracker=tracker, min_marginal_loot_per_cap=opp, meta=meta
        )

    def score(origin_id: int, targets: Iterable[str]) -> dict[str, _AttackCandidate]:
        scored: dict[str, _AttackCandidate] = {}
        for target in targets:
            cand = score_one(
                entry_of[target], planet_of[origin_id], docked[origin_id], sim_bash, 0.0, wave_meta.get(target)
            )
            if cand is not None:
                scored[target] = cand if has_fleet else replace(cand, hold_page_cost=0.0, hold_recycle_floor=0.0)
        return scored

    def slot_ok(
        origin: PlanetState, cand: _AttackCandidate | None, rt: Mapping[int, int], lt: Mapping[int, int]
    ) -> bool:
        return _origin_has_raid_slot(origin, cand, ctx, slots, rt, lt)

    with_all_hulls = {origin_id: score(origin_id, entry_of) for origin_id in docked}
    open_pairs: dict[int, dict[str, _AttackCandidate]] = {
        origin_id: {t: c for t, c in scored.items() if is_launchable_candidate(c)}
        for origin_id, scored in with_all_hulls.items()
        if slot_ok(planet_of[origin_id], None, raids_taken, low_taken)
    }
    tut_fight_active = ctx.tutorial_fight_pending
    chosen_list = run_greedy_wave_selection(
        cfg,
        ctx,
        rules,
        has_fleet=has_fleet,
        tut_fight_active=tut_fight_active,
        entry_of=entry_of,
        planet_of=planet_of,
        docked=docked,
        open_pairs=open_pairs,
        slots=slots,
        raids_taken=raids_taken,
        low_taken=low_taken,
        multi_wave=multi_wave,
        sim_bash=sim_bash,
        wave_meta=wave_meta,
        rank_fn=_rank,
        has_slot_fn=slot_ok,
        score_fn=score_one,
        score_batch_fn=score,
    )
    return build_raid_work_payloads(
        entry_of,
        chosen_list,
        with_all_hulls,
        pick_unlaunched_fn=lambda options, target: _pick_unlaunched_raid_pair(
            options,
            target,
            has_fleet=has_fleet,
            tut_fight_active=tut_fight_active,
            docked=docked,
            ctx=ctx,
            slots=slots,
            raids_taken=raids_taken,
            low_taken=low_taken,
        ),
        make_payload_fn=lambda entry, picked, wave: _AttackWorkPayload(
            entry.norm_coords, entry.tag, entry.target_label, [picked], wave=wave
        ),
    )
