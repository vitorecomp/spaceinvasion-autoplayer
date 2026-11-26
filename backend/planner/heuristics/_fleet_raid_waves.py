"""Multi-wave opportunity-cost knee trimming and post-commit residual pair updates."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from typing import TYPE_CHECKING

from backend.combat.cargo import fleet_cargo_capacity
from backend.combat.flight import BashTracker
from backend.core.config import StrategyConfig
from backend.core.model import PlanetState
from backend.planner.heuristics._fleet_bash import clone_bash_tracker
from backend.planner.heuristics._fleet_context import _AttackEntry, _FleetContext
from backend.planner.heuristics._fleet_raid_rules import (
    _RaidRules,
    _TargetWaveMeta,
    advance_wave_meta,
    anchor_opp_threshold,
    build_wave_competing_tuple,
    max_waves_for_target,
)

if TYPE_CHECKING:
    from backend.planner.heuristics._fleet_raid_pairs import _AttackCandidate, _AttackWorkPayload
    from backend.planner.heuristics._fleet_slots import _SlotReservations


def is_launchable_candidate(cand: _AttackCandidate) -> bool:
    """Return True if `cand` passes capped cargo floor, page-cost, and recycle-floor gates."""
    return cand.hold_cargo_floor <= 0 and cand.hold_page_cost <= 0.0 and cand.hold_recycle_floor <= 0.0


def apply_knee_opportunity_cost(
    ctx: _FleetContext,
    rules: _RaidRules,
    entry: _AttackEntry,
    origin: PlanetState,
    cand: _AttackCandidate,
    *,
    docked_origin: dict[str, int],
    open_for_origin: Mapping[str, _AttackCandidate],
    slots: _SlotReservations | None,
    raids_taken: Mapping[int, int],
    low_taken: Mapping[int, int],
    sim_bash: BashTracker,
    wave_meta: _TargetWaveMeta | None,
    has_slot_fn: Callable[[PlanetState, _AttackCandidate | None, Mapping[int, int], Mapping[int, int]], bool],
    score_fn: Callable[
        [_AttackEntry, PlanetState, dict[str, int], BashTracker, float, _TargetWaveMeta | None],
        _AttackCandidate | None,
    ],
) -> _AttackCandidate:
    """Trim `cand` at its Pareto knee when surplus hulls earn more on Wave `w+1` or another target."""
    after_raids = {**raids_taken, origin.planet_id: raids_taken.get(origin.planet_id, 0) + 1}
    if not has_slot_fn(origin, None, after_raids, low_taken):
        return cand
    col_res = slots.col_res_by_planet.get(origin.planet_id, 0) if slots is not None else 0
    free_after = max(
        1,
        ctx.max_slots_for(origin) - ctx.used_slots_for(origin) - after_raids[origin.planet_id] - col_res,
    )
    other_pairs = [
        (oc.rph, oc.weighted_res / cap_o, cap_o)
        for ot, oc in open_for_origin.items()
        if ot != entry.norm_coords and (cap_o := fleet_cargo_capacity(oc.ships)) > 0
    ]

    def _score_next(meta: _TargetWaveMeta) -> tuple[float, float, int] | None:
        if meta.wave >= max_waves_for_target(entry, sim_bash):
            return None
        a_cand = score_fn(entry, origin, docked_origin, sim_bash, anchor_opp_threshold(rules.resource_weights), meta)
        if a_cand is None:
            return None
        rem_docked = {k: left for k, n in docked_origin.items() if (left := n - a_cand.ships.get(k, 0)) > 0}
        if not rem_docked:
            return None
        a_arr = ctx.ref_now + a_cand.flight_s * 0.5
        nxt_meta = advance_wave_meta(meta, a_cand.rec.combat.expected_loot, arrival_ts=a_arr)
        if nxt_meta.cursor_stock.is_zero() and not nxt_meta.buildings:
            return None
        nxt_bash = clone_bash_tracker(sim_bash)
        nxt_bash.record_attack(entry.norm_coords, timestamp=ctx.ref_now, arrival_ts=a_arr)
        nxt_cand = score_fn(entry, origin, rem_docked, nxt_bash, 0.0, nxt_meta)
        if nxt_cand is None or not is_launchable_candidate(nxt_cand) or not nxt_cand.can_exec:
            return None
        ncap = fleet_cargo_capacity(nxt_cand.ships)
        return (nxt_cand.rph, nxt_cand.weighted_res / ncap, ncap) if ncap > 0 else None

    opp = build_wave_competing_tuple(
        _score_next,
        wave_meta,
        other_pairs,
        fleet_cargo_capacity(cand.ships),
        fleet_cargo_capacity(docked_origin),
        free_slots_after=free_after,
    )
    if opp <= 0.0:
        return cand
    trimmed = score_fn(entry, origin, docked_origin, sim_bash, opp, wave_meta)
    return trimmed if (trimmed is not None and is_launchable_candidate(trimmed) and trimmed.can_exec) else cand


def advance_pairs_after_commit(
    cfg: StrategyConfig,
    ctx: _FleetContext,
    entry: _AttackEntry,
    origin_id: int,
    cand: _AttackCandidate,
    *,
    planet_of: Mapping[int, PlanetState],
    docked: dict[int, dict[str, int]],
    open_pairs: dict[int, dict[str, _AttackCandidate]],
    slots: _SlotReservations | None,
    raids_taken: dict[int, int],
    low_taken: dict[int, int],
    multi_wave: bool,
    sim_bash: BashTracker,
    wave_meta: dict[str, _TargetWaveMeta],
    has_slot_fn: Callable[[PlanetState, _AttackCandidate | None, Mapping[int, int], Mapping[int, int]], bool],
    score_batch_fn: Callable[[int, Iterable[str]], dict[str, _AttackCandidate]],
) -> None:
    """Commit `cand` on `(origin_id, target)` and update open pairs + residual wave state."""
    target = entry.norm_coords
    docked[origin_id] = {k: left for k, n in docked[origin_id].items() if (left := n - cand.ships.get(k, 0)) > 0}
    raids_taken[origin_id] = raids_taken.get(origin_id, 0) + 1
    if slots is not None and slots.is_low_value_for(
        cand.planet, kind="ATTACK", priority="P2", rph=cand.rph, is_priority=cand.large
    ):
        low_taken[origin_id] = low_taken.get(origin_id, 0) + 1

    allow_next = False
    if multi_wave:
        arr_w = ctx.ref_now + cand.flight_s * 0.5
        sim_bash.record_attack(target, timestamp=ctx.ref_now, arrival_ts=arr_w)
        nxt_meta = advance_wave_meta(wave_meta[target], cand.rec.combat.expected_loot, arrival_ts=arr_w)
        wave_meta[target] = nxt_meta
        allow_next = (
            cfg.allow_raids
            and nxt_meta.wave <= max_waves_for_target(entry, sim_bash)
            and (not nxt_meta.cursor_stock.is_zero() or bool(nxt_meta.buildings))
        )

    for other_id, scored in open_pairs.items():
        scored.pop(target, None)
        has_slot = has_slot_fn(planet_of[other_id], None, raids_taken, low_taken)
        if other_id == origin_id:
            targets_left = [*scored, target] if allow_next else list(scored)
            rescored = (
                {k: v for k, v in score_batch_fn(other_id, targets_left).items() if is_launchable_candidate(v)}
                if (docked[other_id] and has_slot)
                else {}
            )
            if allow_next and target in rescored and not rescored[target].can_exec:
                rescored.pop(target, None)
            open_pairs[other_id] = rescored
        elif allow_next and docked[other_id] and has_slot:
            nxt_cand = score_batch_fn(other_id, [target]).get(target)
            if nxt_cand is not None and is_launchable_candidate(nxt_cand) and nxt_cand.can_exec:
                open_pairs[other_id][target] = nxt_cand


def run_greedy_wave_selection(
    cfg: StrategyConfig,
    ctx: _FleetContext,
    rules: _RaidRules,
    *,
    has_fleet: bool,
    tut_fight_active: bool,
    entry_of: Mapping[str, _AttackEntry],
    planet_of: Mapping[int, PlanetState],
    docked: dict[int, dict[str, int]],
    open_pairs: dict[int, dict[str, _AttackCandidate]],
    slots: _SlotReservations | None,
    raids_taken: dict[int, int],
    low_taken: dict[int, int],
    multi_wave: bool,
    sim_bash: BashTracker,
    wave_meta: dict[str, _TargetWaveMeta],
    rank_fn: Callable[[_AttackCandidate, str, bool], tuple[float, float, float, int, str]],
    has_slot_fn: Callable[[PlanetState, _AttackCandidate | None, Mapping[int, int], Mapping[int, int]], bool],
    score_fn: Callable[
        [_AttackEntry, PlanetState, dict[str, int], BashTracker, float, _TargetWaveMeta | None],
        _AttackCandidate | None,
    ],
    score_batch_fn: Callable[[int, Iterable[str]], dict[str, _AttackCandidate]],
) -> list[tuple[str, int, _AttackCandidate]]:
    """Greedily pick Wave `1..N` raids across origins by RPH with knee opportunity-cost trimming."""
    chosen_list: list[tuple[str, int, _AttackCandidate]] = []
    while has_fleet:
        ranked = [
            (rank_fn(cand, target, tut_fight_active), origin_id)
            for origin_id, scored in open_pairs.items()
            for target, cand in scored.items()
            if has_slot_fn(planet_of[origin_id], cand, raids_taken, low_taken)
        ]
        if not ranked:
            break
        (_neg_rph, _neg_res, _flight_s, _pid, target), origin_id = min(ranked)
        cur_wave = wave_meta[target].wave if multi_wave else 1
        cand = open_pairs[origin_id][target]
        if multi_wave and cfg.allow_raids:
            cand = apply_knee_opportunity_cost(
                ctx,
                rules,
                entry_of[target],
                planet_of[origin_id],
                cand,
                docked_origin=docked[origin_id],
                open_for_origin=open_pairs[origin_id],
                slots=slots,
                raids_taken=raids_taken,
                low_taken=low_taken,
                sim_bash=sim_bash,
                wave_meta=wave_meta.get(target),
                has_slot_fn=has_slot_fn,
                score_fn=score_fn,
            )
        chosen_list.append((target, cur_wave, cand))
        advance_pairs_after_commit(
            cfg,
            ctx,
            entry_of[target],
            origin_id,
            cand,
            planet_of=planet_of,
            docked=docked,
            open_pairs=open_pairs,
            slots=slots,
            raids_taken=raids_taken,
            low_taken=low_taken,
            multi_wave=multi_wave,
            sim_bash=sim_bash,
            wave_meta=wave_meta,
            has_slot_fn=has_slot_fn,
            score_batch_fn=score_batch_fn,
        )
    return chosen_list


def build_raid_work_payloads(
    entry_of: Mapping[str, _AttackEntry],
    chosen_list: list[tuple[str, int, _AttackCandidate]],
    with_all_hulls: Mapping[int, Mapping[str, _AttackCandidate]],
    *,
    pick_unlaunched_fn: Callable[[list[_AttackCandidate], str], _AttackCandidate],
    make_payload_fn: Callable[[_AttackEntry, _AttackCandidate, int], _AttackWorkPayload],
) -> list[_AttackWorkPayload]:
    """Assemble final ordered Wave 1 (chosen or unlaunched-hold) and chosen Wave `>= 2` payloads."""
    chosen_w1 = {target: cand for target, wave, cand in chosen_list if wave == 1}
    last_rph: dict[str, float] = {}
    payloads: list[_AttackWorkPayload] = []
    for target, entry in entry_of.items():
        picked = chosen_w1.get(target)
        if picked is None:
            options = [scored[target] for scored in with_all_hulls.values() if target in scored]
            if not options:
                continue
            picked = pick_unlaunched_fn(options, target)
        else:
            last_rph[target] = picked.rph
        payloads.append(make_payload_fn(entry, picked, 1))
    for target, wave, picked in chosen_list:
        if wave >= 2:
            prev_rph = last_rph.get(target)
            if prev_rph is not None and picked.rph > prev_rph - 1.0:
                # Keep later waves strictly behind their prerequisite wave across harvest cap & tick rank.
                capped_rph = max(0.0, min(picked.rph, float(max(0, round(prev_rph) - 1))))
                picked = replace(picked, rph=capped_rph)
            last_rph[target] = picked.rph
            payloads.append(make_payload_fn(entry_of[target], picked, wave))
    return payloads
