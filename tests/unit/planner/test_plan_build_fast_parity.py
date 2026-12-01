"""200-state randomized exact-parity & call-count tests for `plan-build-fast` optimizations."""

from __future__ import annotations

import cProfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
import importlib
import math
from pathlib import Path
import pstats
import random
import sys

import pytest

from backend.combat.cargo import fleet_cargo_capacity
from backend.combat.flight import (
    DEFAULT_UNKNOWN_DEBRIS_RESOURCES,
    estimate_fleet_flight_seconds,
    estimate_resource_per_hour,
    ship_effective_speed,
)
from backend.combat.harvest_floor import (
    MAX_RECYCLE_OUTBOUND_SECONDS,
    ReadyHarvestDemand,
    effective_colony_harvest_floor,
    extract_recycle_cost_gate,
    summarize_recycle_rejections,
)
from backend.combat.raid_fleet import capped_target_cargo_floor
from backend.combat.scanner import resolve_home_galaxy
from backend.combat.slot_yardstick import extract_recycle_median_rph_48h
from backend.combat.spacia_cadence import (
    SPACIA_CADENCE_HOLD_TAG,
    compute_net_loot_per_tx_hour,
    extract_spacia_refill_map,
    spacia_multi_attack_supported,
)
from backend.combat.specs import plunder_percent_for_specs
from backend.combat.target_discovery import min_flight_times_seconds
from backend.core.catalog import (
    BUILDINGS,
    DEFENSE_SLUG_BY_KEY,
    DEFENSES,
    RESEARCHES,
    SHIP_SLUG_BY_KEY,
    SHIPS,
    resolve_unit,
)
from backend.core.coercion import (
    coerce_finite_float,
    coerce_int,
    coerce_optional_finite_float,
    coerce_optional_int,
)
from backend.core.config import StrategyConfig
from backend.core.coords import (
    coords_distance,
    coords_distance_parts,
    extract_coords_parts,
    flight_distance,
    flight_distance_parts,
    flight_time_factor,
    flight_time_factor_parts,
    normalize_coords,
)
from backend.core.model import (
    EnergyBalance,
    GameState,
    PlanetState,
    QueueJob,
    Resources,
    TutorialStatus,
    TutorialTask,
    count_in_flight_ships_by_planet,
    extract_in_flight_recycle_coords,
    normalize_planet_type,
)
from backend.core.page_cost import enforcement_view_price_res, extract_attack_page_cost_params
from backend.core.raid_ships import RAID_CARGO_HULL_KEYS
from backend.planner.heuristics import (
    fleet_missions,
    plan_actions,
    plan_fleet_and_attack_actions,
)
from backend.planner.heuristics._fleet_raid_scoring import score_raid_pair

fleet_harvest_mod = importlib.import_module("backend.planner.heuristics._fleet_harvest")
fleet_harvest_stage0_mod = importlib.import_module("backend.planner.heuristics._fleet_harvest_stage0")
fleet_mission_tiers_mod = importlib.import_module("backend.planner.heuristics._fleet_mission_tiers")

BASE_EPOCH: float = 1_796_000_000.0


@dataclass(frozen=True)
class _OracleRaidRules:
    min_loot: float
    min_rph: float
    safety_margin: float
    capped_floor: int
    page_cost_threshold: float = 0.0
    page_cost_enabled: bool = True
    page_price_res: float = 0.0
    recycle_floor_48h: float = 0.0
    view_price_res: int = 3_500
    resource_weights: Mapping[str, float] | None = None
    home_galaxy: int = 1
    inactive_raid_stage: str = "off"


@dataclass(frozen=True)
class _OracleAttackWorkPayload:
    norm_coords: str
    tag: str
    target_label: str
    candidates: list[object]


def _oracle_rank(
    cand: object,
    target: str,
    *,
    tutorial_fight: bool = False,
    net_per_tx_h: float | None = None,
) -> tuple[float, float, float, float, int, str]:
    planet_id = int(cand.planet.planet_id)  # type: ignore[attr-defined]
    if tutorial_fight:
        return (
            0.0 if cand.undefended else 1.0,  # type: ignore[attr-defined]
            float(cand.flight_s),  # type: ignore[attr-defined]
            -float(cand.rph),  # type: ignore[attr-defined]
            0.0,
            planet_id,
            target,
        )
    primary = float(cand.priced_rph) if net_per_tx_h is None else float(net_per_tx_h)  # type: ignore[attr-defined]
    return (
        -primary,
        -float(cand.priced_rph),  # type: ignore[attr-defined]
        -float(cand.weighted_res),  # type: ignore[attr-defined]
        float(cand.flight_s),  # type: ignore[attr-defined]
        planet_id,
        target,
    )


def _oracle_has_docked(pool: Mapping[str, int], ships: Mapping[str, int]) -> bool:
    return all(pool.get(k, 0) >= max(0, cnt) for k, cnt in ships.items() if cnt > 0)


def _oracle_origin_has_raid_slot(
    origin: PlanetState,
    cand: object | None,
    ctx: object,
    slots: object | None,
    raids_taken: Mapping[int, int],
    low_taken: Mapping[int, int],
) -> bool:
    if slots is None:
        return True
    pid = origin.planet_id
    used_now = int(ctx.used_slots_for(origin)) + raids_taken.get(pid, 0)  # type: ignore[attr-defined]
    max_p = int(ctx.max_slots_for(origin))  # type: ignore[attr-defined]
    save_res = int(ctx.save_res_for(origin))  # type: ignore[attr-defined]
    col_res = int(slots.col_res_by_planet.get(pid, 0))  # type: ignore[attr-defined]
    if used_now >= max_p - save_res - col_res:
        return False
    if cand is None or bool(cand.large):  # type: ignore[attr-defined]
        return True
    reserved = (
        save_res
        + int(slots.spy_res_for(ctx, origin))  # type: ignore[attr-defined]
        + int(slots.tr_res_by_planet.get(pid, 0))  # type: ignore[attr-defined]
        + col_res
    )
    if used_now >= max_p - reserved:
        return False
    rem_low = slots.free_low_slots(ctx, origin, dispatched_low=low_taken.get(pid, 0))  # type: ignore[attr-defined]
    if rem_low is not None and rem_low <= 0:
        if slots.is_low_value_for(  # type: ignore[attr-defined]
            origin,
            kind="ATTACK",
            priority="P2",
            rph=float(cand.rph),
            is_priority=False,  # type: ignore[attr-defined]
        ):
            return False
    return True


def _oracle_launchable(scored: Mapping[str, object]) -> dict[str, object]:
    return {
        target: cand
        for target, cand in scored.items()
        if bool(cand.rec.combat.safe_to_attack)  # type: ignore[attr-defined]
        and int(cand.hold_cargo_floor) <= 0  # type: ignore[attr-defined]
        and float(cand.hold_page_cost) <= 0.0  # type: ignore[attr-defined]
        and float(cand.hold_recycle_floor) <= 0.0  # type: ignore[attr-defined]
        and cand.hold_hub_slot_cost is None  # type: ignore[attr-defined]
        and not cand.hold_open_price  # type: ignore[attr-defined]
    }


def _oracle_raid_rules(
    cfg: StrategyConfig,
    state: GameState,
    ctx: object,
    *,
    resource_weights: Mapping[str, float] | None,
) -> _OracleRaidRules:
    hulls = dict.fromkeys(RAID_CARGO_HULL_KEYS, 0)
    for _planet, ships in ctx.pools.attack_planets:  # type: ignore[attr-defined]
        for key in RAID_CARGO_HULL_KEYS:
            hulls[key] += max(0, int(ships.get(key, 0)))
    in_flight = count_in_flight_ships_by_planet(state).get("empire_in_flight")
    if isinstance(in_flight, Mapping):
        for key in RAID_CARGO_HULL_KEYS:
            hulls[key] += max(0, coerce_int(in_flight.get(key, 0), 0))
    cargo_room = fleet_cargo_capacity({k: c for k, c in hulls.items() if c > 0})
    margin = coerce_finite_float(getattr(cfg, "combat_safety_margin", 1.4), 1.4)
    pc_on, pc_price, _, pc_thresh = extract_attack_page_cost_params(state, cfg)
    return _OracleRaidRules(
        min_loot=max(0.0, coerce_finite_float(getattr(cfg, "raid_min_loot_spice_eq", 1500.0), 1500.0)),
        min_rph=max(0.0, coerce_finite_float(getattr(cfg, "attack_min_res_per_hour", 0.0), 0.0)),
        safety_margin=margin if margin > 0.0 else 1.4,
        capped_floor=capped_target_cargo_floor(cargo_room),
        page_cost_threshold=pc_thresh,
        page_cost_enabled=bool(pc_on),
        page_price_res=float(pc_price),
        recycle_floor_48h=extract_recycle_median_rph_48h(state),
        view_price_res=enforcement_view_price_res(state, cfg=cfg, now_ts=float(ctx.ref_now))[0],  # type: ignore[attr-defined]
        resource_weights=resource_weights,
        home_galaxy=resolve_home_galaxy(state),
        inactive_raid_stage=str(getattr(cfg, "inactive_raid_stage", "off") or "off").strip().lower(),
    )


def _oracle_plan_raid_pairs(
    state: GameState,
    cfg: StrategyConfig,
    ctx: object,
    attack_entries: Sequence[object],
    *,
    slots: object | None = None,
    resource_weights: Mapping[str, float] | None = None,
    harvest_demand: ReadyHarvestDemand | None = None,
    extra_used_slots: Mapping[int, int] | None = None,
    extra_low_taken: Mapping[int, int] | None = None,
    docked_s3_used_by_pid: Mapping[int, int] | None = None,
) -> list[_OracleAttackWorkPayload]:
    """Exact pre-optimization reference `plan_raid_pairs` calling uncached `score_raid_pair`."""
    if not attack_entries:
        return []
    has_fleet = bool(ctx.pools.has_attack_fleet)  # type: ignore[attr-defined]
    origins = ctx.pools.attack_planets if has_fleet else [(ctx.pools.origin, {"s1": 1})]  # type: ignore[attr-defined]
    planet_of = {planet.planet_id: planet for planet, _ships in origins}
    docked = {planet.planet_id: dict(ships) for planet, ships in origins}
    if docked_s3_used_by_pid:
        for pid, used_s3 in docked_s3_used_by_pid.items():
            if pid in docked and used_s3 > 0:
                left_s3 = max(0, docked[pid].get("s3", 0) - int(used_s3))
                if left_s3 > 0:
                    docked[pid]["s3"] = left_s3
                else:
                    docked[pid].pop("s3", None)
    entry_of = {entry.norm_coords: entry for entry in attack_entries}  # type: ignore[attr-defined]
    rules = _oracle_raid_rules(cfg, state, ctx, resource_weights=resource_weights)
    miner_spec = coerce_int((getattr(state, "specs", None) or {}).get("miner", 0), 0)
    plunder_pct = plunder_percent_for_specs(getattr(state, "specs", None))
    spacia_refill = extract_spacia_refill_map(ctx.stats_sources)  # type: ignore[attr-defined]
    cadence_reason = SPACIA_CADENCE_HOLD_TAG.removeprefix("[Hold: ").removesuffix("]")
    net_txh: dict[tuple[int, str], float] = {}
    raids_taken: dict[int, int] = {pid: max(0, int(cnt)) for pid, cnt in (extra_used_slots or {}).items()}
    low_taken: dict[int, int] = {pid: max(0, int(cnt)) for pid, cnt in (extra_low_taken or {}).items()}

    def score(origin_id: int, targets: Iterable[str]) -> dict[str, object]:
        scored: dict[str, object] = {}
        for target in targets:
            entry = entry_of[target]
            cand = score_raid_pair(
                state,
                cfg,
                ctx,  # type: ignore[arg-type]
                rules,  # type: ignore[arg-type]
                entry,  # type: ignore[arg-type]
                planet_of[origin_id],
                docked[origin_id],
                slots=slots,  # type: ignore[arg-type]
                harvest_demand=harvest_demand,
                raids_taken=raids_taken.get(origin_id, 0),
                low_taken=low_taken.get(origin_id, 0),
            )
            if cand is not None:
                eff = (
                    cand
                    if has_fleet
                    else replace(
                        cand,  # type: ignore[type-var]
                        hold_page_cost=0.0,
                        hold_fuel_cost=0.0,
                        hold_recycle_floor=0.0,
                        hold_hub_slot_cost=None,
                        hold_open_price="",
                    )
                )
                net = compute_net_loot_per_tx_hour(
                    float(eff.weighted_res),  # type: ignore[attr-defined]
                    eff.ships,  # type: ignore[attr-defined]
                    origin_coords=eff.planet.coords,  # type: ignore[attr-defined]
                    target_coords=entry.norm_coords,  # type: ignore[attr-defined]
                    flight_s=float(eff.flight_s),  # type: ignore[attr-defined]
                    researches=state.researches,
                    page_cost_res=rules.view_price_res,
                    miner_spec_level=miner_spec,
                )
                if bool(entry.slot.is_spacia) and not bool(ctx.tutorial_fight_pending):  # type: ignore[attr-defined]
                    atk_24h = ctx.bash_tracker.attacks_last_24h(  # type: ignore[attr-defined]
                        entry.norm_coords,  # type: ignore[attr-defined]
                        timestamp=float(ctx.ref_now),  # type: ignore[attr-defined]
                    )
                    if not spacia_multi_attack_supported(
                        is_spacia=True,
                        attacks_24h=atk_24h,
                        target_coords=entry.norm_coords,  # type: ignore[attr-defined]
                        spacia_refill_rph=spacia_refill,
                        ref_plunder_pct=plunder_pct,
                        flight_s=float(eff.flight_s),  # type: ignore[attr-defined]
                        ships=eff.ships,  # type: ignore[attr-defined]
                        origin_coords=eff.planet.coords,  # type: ignore[attr-defined]
                        researches=state.researches,
                        page_cost_res=rules.view_price_res,
                        rph_floor=max(rules.min_rph, float(eff.hold_recycle_floor)),  # type: ignore[attr-defined]
                        miner_spec_level=miner_spec,
                    ):
                        eff = replace(
                            eff,  # type: ignore[type-var]
                            can_exec=False,
                            hold_tut=False,
                            rec=replace(
                                eff.rec,  # type: ignore[attr-defined]
                                combat=replace(eff.rec.combat, safe_to_attack=False, reason=cadence_reason),  # type: ignore[attr-defined]
                            ),
                        )
                net_txh[(origin_id, target)] = net
                scored[target] = eff
        return scored

    with_all_hulls = {origin_id: score(origin_id, entry_of) for origin_id in docked}
    open_pairs = {
        origin_id: _oracle_launchable(scored)
        for origin_id, scored in with_all_hulls.items()
        if _oracle_origin_has_raid_slot(planet_of[origin_id], None, ctx, slots, raids_taken, low_taken)
    }
    chosen: dict[str, object] = {}
    tut_fight = bool(ctx.tutorial_fight_pending)  # type: ignore[attr-defined]
    while has_fleet:
        ranked = [
            (
                _oracle_rank(cand, target, tutorial_fight=tut_fight, net_per_tx_h=net_txh.get((origin_id, target))),
                origin_id,
            )
            for origin_id, scored in open_pairs.items()
            for target, cand in scored.items()
            if _oracle_origin_has_raid_slot(planet_of[origin_id], cand, ctx, slots, raids_taken, low_taken)
        ]
        if not ranked:
            break
        (_r0, _r1, _r2, _r3, _r4, target), origin_id = min(ranked)
        cand = open_pairs[origin_id][target]
        chosen[target] = cand
        docked[origin_id] = {
            k: left
            for k, n in docked[origin_id].items()
            if (left := n - cand.ships.get(k, 0)) > 0  # type: ignore[attr-defined]
        }
        raids_taken[origin_id] = raids_taken.get(origin_id, 0) + 1
        if slots is not None and slots.is_low_value_for(  # type: ignore[attr-defined]
            cand.planet,  # type: ignore[attr-defined]
            kind="ATTACK",
            priority="P2",
            rph=float(cand.rph),  # type: ignore[attr-defined]
            is_priority=bool(cand.large),  # type: ignore[attr-defined]
        ):
            low_taken[origin_id] = low_taken.get(origin_id, 0) + 1
        for other_id, scored in open_pairs.items():
            scored.pop(target, None)
            if other_id == origin_id:
                has_slot = _oracle_origin_has_raid_slot(planet_of[other_id], None, ctx, slots, raids_taken, low_taken)
                open_pairs[other_id] = (
                    _oracle_launchable(score(other_id, list(scored))) if (docked[other_id] and has_slot) else {}
                )

    payloads: list[_OracleAttackWorkPayload] = []
    for target, entry in entry_of.items():
        picked = chosen.get(target)
        if picked is None:
            options = [scored[target] for scored in with_all_hulls.values() if target in scored]
            if not options:
                continue
            best = min(
                options,
                key=lambda opt: (
                    not bool(opt.rec.combat.safe_to_attack)  # type: ignore[attr-defined]
                    or int(opt.hold_cargo_floor) > 0  # type: ignore[attr-defined]
                    or float(opt.hold_page_cost) > 0.0  # type: ignore[attr-defined]
                    or float(opt.hold_recycle_floor) > 0.0  # type: ignore[attr-defined]
                    or opt.hold_hub_slot_cost is not None  # type: ignore[attr-defined]
                    or bool(opt.hold_open_price),  # type: ignore[attr-defined]
                    _oracle_rank(
                        opt,
                        target,
                        tutorial_fight=tut_fight,
                        net_per_tx_h=net_txh.get((int(opt.planet.planet_id), target)),  # type: ignore[attr-defined]
                    ),
                ),
            )
            passes = (
                bool(best.rec.combat.safe_to_attack)  # type: ignore[attr-defined]
                and int(best.hold_cargo_floor) <= 0  # type: ignore[attr-defined]
                and float(best.hold_page_cost) <= 0.0  # type: ignore[attr-defined]
                and float(best.hold_recycle_floor) <= 0.0  # type: ignore[attr-defined]
                and best.hold_hub_slot_cost is None  # type: ignore[attr-defined]
                and not best.hold_open_price  # type: ignore[attr-defined]
            )
            if has_fleet and passes:
                if _oracle_has_docked(docked[best.planet.planet_id], best.ships):  # type: ignore[attr-defined]
                    slot_ok = _oracle_origin_has_raid_slot(best.planet, best, ctx, slots, raids_taken, low_taken)  # type: ignore[attr-defined]
                    picked = replace(best, can_exec=False, hold_slots=True, large=False) if not slot_ok else best  # type: ignore[type-var]
                else:
                    picked = replace(best, can_exec=False, hold_ships=True, large=False)  # type: ignore[type-var]
            else:
                picked = best
        payloads.append(_OracleAttackWorkPayload(target, entry.tag, entry.target_label, [picked]))  # type: ignore[attr-defined]
    return payloads


def _oracle_summarize_recycle_rejections(state: GameState, cfg: StrategyConfig) -> tuple[int, int, int]:
    """Reference uncached recycle rejection counts `(floor_cnt, page_cnt, floor_val_day)`."""
    rec_planets = [
        p
        for p in state.planets
        if normalize_planet_type(p) != "raid" and coerce_int((p.ships or {}).get("s11", 0), 0) > 0
    ]
    if not rec_planets:
        return 0, 0, 0
    in_flight = extract_in_flight_recycle_coords(state)
    own_coords = {normalize_coords(str(p.coords or "")) for p in state.planets}
    debris: list[tuple[str, int]] = []
    seen: set[str] = set()
    for raw in state.raid_targets or ():
        if not isinstance(raw, Mapping) or not bool(raw.get("has_debris", False)):
            continue
        nc = normalize_coords(str(raw.get("coords") or raw.get("target_coords") or ""))
        if not nc or nc in seen or nc in in_flight or nc in own_coords:
            continue
        seen.add(nc)
        debris.append((nc, max(0, coerce_int(raw.get("debris_total", 0), 0))))
    if not debris:
        return 0, 0, 0
    miner_spec = coerce_int((state.specs or {}).get("miner", 0), 0)
    per_rec_cap = max(1, fleet_cargo_capacity({"s11": 1}, miner_spec_level=miner_spec))
    cost_gate = extract_recycle_cost_gate(state, cfg)
    is_tut = bool(state.tutorial is not None and not state.tutorial.can_complete)
    floor_cnt, page_cnt, floor_val_day = 0, 0, 0.0
    for nc, known in debris:
        any_valid = False
        best_rej_rph = 0.0
        saw_page_rej = False
        accepted = False
        for rp in rec_planets:
            avail_s11 = max(0, coerce_int((rp.ships or {}).get("s11", 0), 0))
            if avail_s11 <= 0:
                continue
            qty = (
                avail_s11
                if len(debris) <= 1
                else max(
                    1,
                    min(
                        avail_s11,
                        math.ceil(known / per_rec_cap)
                        if known > 0
                        else max(2, math.ceil(DEFAULT_UNKNOWN_DEBRIS_RESOURCES / per_rec_cap)),
                    ),
                )
            )
            cap = fleet_cargo_capacity({"s11": qty}, miner_spec_level=miner_spec)
            exp_r = min(known, cap) if known > 0 else min(cap, DEFAULT_UNKNOWN_DEBRIS_RESOURCES)
            fs = estimate_fleet_flight_seconds(str(rp.coords or ""), nc, {"s11": qty}, researches=state.researches)
            if (fs / 2.0) > MAX_RECYCLE_OUTBOUND_SECONDS + 1e-6:
                continue
            if fs > 12.0 * 3600.0 and str(rp.coords or "").split(":")[0].lstrip("0") != nc.split(":")[0].lstrip("0"):
                continue
            rph = estimate_resource_per_hour(exp_r, fs)
            any_valid = True
            fl = effective_colony_harvest_floor(cfg, None, rp.planet_id)
            if fl > 0.0 and rph < fl - 1e-6:
                best_rej_rph = max(best_rej_rph, rph)
                continue
            if cost_gate.rejects(known_debris=known, exp_rubble=exp_r, is_event=False, is_tutorial=is_tut):
                saw_page_rej = True
                continue
            accepted = True
            break
        if accepted or not any_valid:
            continue
        if saw_page_rej:
            page_cnt += 1
        else:
            floor_cnt += 1
            floor_val_day += best_rej_rph * 24.0
    return floor_cnt, page_cnt, round(floor_val_day)


def _make_random_state_and_cfg(
    rng: random.Random, trial: int
) -> tuple[GameState, StrategyConfig, dict[str, float] | None]:
    n_planets = rng.randint(1, 6)
    planets: list[PlanetState] = []
    used_coords: set[str] = set()
    has_hub_s16 = rng.random() < 0.75
    no_fleet_trial = trial % 25 == 0
    for idx in range(n_planets):
        pid = 1000 + idx
        while True:
            gal = rng.randint(1, 3)
            sys_n = rng.randint(1, 400)
            pos = rng.randint(1, 15)
            coords = f"{gal:02d}:{sys_n:03d}:{pos:02d}"
            if coords not in used_coords:
                used_coords.add(coords)
                break
        ships: dict[str, int] = {}
        if not no_fleet_trial:
            if rng.random() < 0.85:
                ships["s1"] = rng.randint(0, 60)
            if rng.random() < 0.85:
                ships["s2"] = rng.randint(0, 45)
            if rng.random() < 0.85:
                ships["s3"] = rng.randint(0, 90)
            for sk in ("s4", "s5", "s6", "s7", "s13", "s14", "s15"):
                if rng.random() < 0.35:
                    ships[sk] = rng.randint(1, 35)
            if idx == 0 and has_hub_s16:
                ships["s16"] = rng.randint(1, 20)
            if rng.random() < 0.7:
                ships["s10"] = rng.randint(1, 15)
            if rng.random() < 0.7:
                ships["s11"] = rng.randint(1, 50)
        blds = {
            "b1": rng.randint(5, 25),
            "b2": rng.randint(2, 20),
            "b3": rng.randint(5, 22),
            "b4": rng.randint(4, 18),
            "b8": 15 if idx == 0 else rng.randint(0, 10),
            "b9": rng.randint(4, 13),
            "b10": rng.randint(3, 12),
        }
        planets.append(
            PlanetState(
                planet_id=pid,
                name=f"P{idx}",
                coords=coords,
                planet_type="raid" if (idx == n_planets - 1 and n_planets >= 4 and rng.random() < 0.2) else "normal",
                temperature=rng.randint(-80, 120),
                fields_used=40,
                fields_max=320,
                resources=Resources(
                    rng.randint(10_000, 300_000),
                    rng.randint(10_000, 300_000),
                    rng.randint(10_000, 200_000),
                    rng.randint(5_000, 100_000),
                ),
                storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
                energy=EnergyBalance(produced=5000, used=1500),
                buildings=blds,
                ships=ships,
            )
        )

    queues: list[QueueJob] = []
    for p in planets:
        for _ in range(rng.randint(0, 4)):
            mission = rng.choice(["Attack", "Spy", "Recycle", "Transport", "Save"])
            queues.append(
                QueueJob(
                    category="fleet",
                    name=f"{mission} -> 02:200:05",
                    detail=f"{mission} -> 02:200:05 (5x s3)",
                    remaining_seconds=rng.randint(120, 7200),
                    origin_coords=p.coords,
                )
            )

    n_targets = rng.randint(8, 30)
    raid_targets: list[dict[str, object]] = []
    recent_raids: list[dict[str, object]] = []
    for ti in range(n_targets):
        while True:
            coords = f"{rng.randint(1, 3):02d}:{rng.randint(1, 400):03d}:{rng.randint(1, 16):02d}"
            if coords not in used_coords:
                used_coords.add(coords)
                break
        is_spacia = rng.random() < 0.3
        color = "purple" if is_spacia else rng.choice(["yellow", "yellow", "yellow", "light_red", "blue", "free"])
        has_intel = rng.random() < 0.75
        zero_res = rng.random() < 0.1
        res_d = (
            {"pig_iron": 0, "metal": 0, "kryptonite": 0, "spice": 0}
            if (zero_res or not has_intel)
            else {
                "pig_iron": rng.randint(0, 400_000),
                "metal": rng.randint(0, 400_000),
                "kryptonite": rng.randint(0, 300_000),
                "spice": rng.randint(0, 150_000),
            }
        )
        fleet_d = {"s4": rng.randint(1, 25)} if (has_intel and rng.random() < 0.25) else {}
        def_d = {"d1": rng.randint(1, 40), "d2": rng.randint(0, 15)} if (has_intel and rng.random() < 0.3) else {}
        has_debris = rng.random() < 0.25
        row: dict[str, object] = {
            "coords": coords,
            "owner": "Spacia" if is_spacia else ("" if color == "free" else f"Player{ti}"),
            "planet_name": f"T{ti}",
            "status_color": color,
            "is_spacia": is_spacia,
            "has_spy_intel": has_intel,
            "last_spied_ts": BASE_EPOCH - rng.randint(60, 12_000) if has_intel else 0.0,
            "resources": res_d,
            "fleet": fleet_d,
            "defense": def_d,
            "has_debris": has_debris,
            "debris_total": rng.randint(5_000, 350_000) if has_debris else 0,
            "blocked_until_ts": BASE_EPOCH + 3600.0 if rng.random() < 0.08 else 0.0,
            "block_reason": "bash" if rng.random() < 0.5 else "",
        }
        raid_targets.append(row)
        if rng.random() < 0.25:
            for _ in range(rng.randint(1, 4)):
                recent_raids.append(
                    {
                        "target_coords": coords,
                        "launch_ts": BASE_EPOCH - rng.randint(600, 80_000),
                        "arrival_ts": BASE_EPOCH - rng.randint(60, 70_000),
                        "is_spacia": is_spacia,
                        "is_inactive": color == "yellow",
                    }
                )

    hub_pid_str = str(planets[0].planet_id)
    raid_stats: dict[str, object] = {
        "fleet_slot_limits": {str(p.planet_id): rng.randint(4, 14) for p in planets},
        "recent_raids": recent_raids,
    }
    if rng.random() < 0.65:
        r_hi_val = rng.uniform(40_000.0, 260_000.0)
        raid_stats["slot_yardstick_history"] = {
            "empire": {"r_hi": r_hi_val, "hi_mean_rt_h": rng.uniform(1.0, 4.0), "hi_count_24h": rng.randint(5, 40)},
            "by_planet": {
                hub_pid_str: {
                    "r_hi": r_hi_val,
                    "r_hi_count": 12,
                    "hi_mean_rt_h": rng.uniform(1.0, 3.5),
                    "hi_rt_count": 12,
                    "hi_count_24h": rng.randint(5, 30),
                }
            },
        }
    if rng.random() < 0.5:
        raid_stats["recycle_median_rph_48h"] = rng.uniform(15_000.0, 120_000.0)
    if rng.random() < 0.5:
        raid_stats["page_cost_economics"] = {
            "page_price_res": rng.randint(2_500, 10_000),
            "day_view_price_res": rng.randint(2_500, 10_000),
            "night_view_price_res": rng.randint(10_000, 60_000),
            "est_pages": {"ATTACK": 4.0, "RECYCLE": 4.0, "SPY": 3.0},
            "using_default_price": False,
        }

    tutorial: TutorialStatus | None = None
    if trial % 40 == 7:
        tutorial = TutorialStatus(
            step=5,
            total_steps=11,
            can_complete=False,
            reward_text="R",
            tasks=(TutorialTask(description="Attack an inactive planet", category="milestone", current=0, target=1),),
        )

    state = GameState(
        universe_id=1,
        user_id=1001,
        nickname="Parity",
        timestamp=BASE_EPOCH,
        planets=tuple(planets),
        active_planet_id=planets[0].planet_id,
        researches={f"r{i}": rng.randint(0, 16) for i in range(1, 16)},
        active_queues=tuple(queues),
        raid_targets=tuple(raid_targets),
        raid_stats=raid_stats,
        specs={"fleeter": rng.randint(0, 4), "miner": rng.randint(0, 4), "researcher": rng.randint(0, 4)},
        tutorial=tutorial,
    )
    cfg = StrategyConfig(
        planner_mode="priority",
        allow_raids=rng.random() < 0.85,
        inactive_raid_stage=("stage0" if trial % 4 == 0 else "off"),
        allow_galaxy_scan=rng.random() < 0.6,
        allow_multi_planet=True,
        allow_transport=rng.random() < 0.5,
        allow_pvp_in_az=rng.random() < 0.35,
        starbases_fly_missions=rng.random() < 0.25,
        raid_min_loot_spice_eq=rng.choice([0.0, 1500.0, 25_000.0]),
        attack_min_res_per_hour=rng.choice([0.0, 20_000.0, 90_000.0]),
        combat_safety_margin=rng.choice([1.2, 1.4, 2.0]),
        reserved_spy_slots=rng.randint(0, 2),
        colony_escape_reserved_slots=rng.randint(0, 2),
    )
    weights: dict[str, float] | None = None
    if rng.random() < 0.5:
        weights = {
            "pig_iron": round(rng.uniform(0.1, 2.0), 3),
            "metal": round(rng.uniform(0.2, 3.0), 3),
            "kryptonite": round(rng.uniform(0.2, 3.0), 3),
            "spice": round(rng.uniform(0.0, 4.0), 3),
        }
    return state, cfg, weights


def test_200_randomized_states_exact_plan_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    """Optimized plan_fleet_and_attack_actions & harvest/discovery helpers match oracle across 200 random states."""
    rng = random.Random(20261130)
    for trial in range(200):
        state, cfg, weights = _make_random_state_and_cfg(rng, trial)

        got_new = plan_fleet_and_attack_actions(
            state, config=cfg, scanned_systems={}, now_ts=BASE_EPOCH, resource_weights=weights
        )
        with monkeypatch.context() as mp:
            mp.setattr(fleet_mission_tiers_mod, "plan_raid_pairs", _oracle_plan_raid_pairs)
            mp.setattr(fleet_harvest_stage0_mod, "plan_raid_pairs", _oracle_plan_raid_pairs)
            mp.setattr(fleet_harvest_mod, "plan_raid_pairs", _oracle_plan_raid_pairs)
            got_ref = plan_fleet_and_attack_actions(
                state, config=cfg, scanned_systems={}, now_ts=BASE_EPOCH, resource_weights=weights
            )
        assert got_new == got_ref, f"plan_fleet_and_attack_actions drift on trial={trial}"

        # Also verify full plan_actions on a representative subset (40 trials)
        if trial % 5 == 0:
            pa_new = plan_actions(state, config=cfg, scanned_systems={}, now_ts=BASE_EPOCH, resource_weights=weights)
            with monkeypatch.context() as mp:
                mp.setattr(fleet_mission_tiers_mod, "plan_raid_pairs", _oracle_plan_raid_pairs)
                mp.setattr(fleet_harvest_stage0_mod, "plan_raid_pairs", _oracle_plan_raid_pairs)
                mp.setattr(fleet_harvest_mod, "plan_raid_pairs", _oracle_plan_raid_pairs)
                pa_ref = plan_actions(
                    state, config=cfg, scanned_systems={}, now_ts=BASE_EPOCH, resource_weights=weights
                )
            assert pa_new == pa_ref, f"plan_actions drift on trial={trial}"

        # Verify summarize_recycle_rejections exact parity
        rej_new = summarize_recycle_rejections(state, cfg, None)
        ref_fc, ref_pc, ref_fvd = _oracle_summarize_recycle_rejections(state, cfg)
        assert rej_new["floor_rejected_count"] == ref_fc, f"recycle floor_cnt drift trial={trial}"
        assert rej_new["rejected_by_page_cost"]["RECYCLE"] == ref_pc, f"recycle page_cnt drift trial={trial}"  # type: ignore[index]
        assert rej_new["floor_rejected_value_per_day"] == ref_fvd, f"recycle val_day drift trial={trial}"

        # Verify min_flight_times_seconds exact parity
        origins = [p.coords for p in state.planets]
        t_coords = str(state.raid_targets[0]["coords"])  # type: ignore[index]
        ships_probe = {"s3": 1} if trial % 2 == 0 else {"s10": 1}
        got_min_ft = min_flight_times_seconds(origins, t_coords, ships=ships_probe, researches=state.researches)
        clean_o = [normalize_coords(c) for c in origins if str(c or "").strip()]
        ref_out = min(
            estimate_fleet_flight_seconds(o, t_coords, ships_probe, researches=state.researches, round_trip=False)
            for o in clean_o
        )
        assert got_min_ft == (ref_out, round(2.0 * ref_out, 2)), f"min_flight_times drift trial={trial}"


def test_leaf_fast_paths_edge_case_parity() -> None:
    """Coercion, catalog resolve_unit, coords parts, and ship_effective_speed preserve edge-case behavior."""

    class _IntSub(int):
        pass

    class _PathObj:
        def __fspath__(self) -> str:
            return "42"

    assert coerce_int(123) == 123
    assert coerce_int(True, 9) == 9
    assert coerce_int(_IntSub(7)) == 7
    assert coerce_optional_int(False, None) is None
    assert coerce_optional_int(" 15 ") == 15
    assert coerce_finite_float(1.5) == 1.5
    assert coerce_finite_float(-0.0, normalize_neg_zero=True) == 0.0
    assert math.copysign(1.0, coerce_finite_float(-0.0, normalize_neg_zero=True)) > 0.0
    assert coerce_finite_float(float("nan"), 7.0) == 7.0
    assert coerce_finite_float(10**400, overflow_cap=1e300) == 1e300
    assert coerce_finite_float(-(10**400), overflow_cap=1e300) == -1e300
    assert coerce_optional_finite_float(_PathObj()) == 42.0
    assert coerce_optional_finite_float(True, None) is None

    for key, slug in SHIP_SLUG_BY_KEY.items():
        assert resolve_unit("ships", key) == SHIPS[slug]
        assert resolve_unit("ships", slug) == SHIPS[slug]
        assert ship_effective_speed(key, {"r4": 5, "r5": 7, "r6": 9}) == ship_effective_speed(
            slug, {"r4": 5, "r5": 7, "r6": 9}
        )
    for key, slug in DEFENSE_SLUG_BY_KEY.items():
        assert resolve_unit("defense", key) == DEFENSES[slug]
    assert resolve_unit("buildings", "1") == resolve_unit("buildings", 1)
    assert resolve_unit("buildings", "b1") == BUILDINGS["pig-iron-mine"]
    assert resolve_unit("research", "r1") == RESEARCHES["mining-technology"]
    assert resolve_unit("ships", True) is None

    for a, b in (
        ("01:001:01", "01:400:15"),
        ("2:380:12", "03:005:01"),
        ("bad", "01:001:01"),
        ("02:100:05", "02:100:05"),
    ):
        pa, pb = extract_coords_parts(a), extract_coords_parts(b)
        assert coords_distance_parts(pa, pb) == coords_distance(a, b)
        assert flight_distance_parts(pa, pb) == flight_distance(a, b)
        assert flight_time_factor_parts(pa, pb) == flight_time_factor(a, b)


def test_plan_build_fast_call_count_guards() -> None:
    """Hub resolution, slot limits, and combat simulation are not hammered per (origin, target) pair."""
    planets = tuple(
        PlanetState(
            planet_id=2000 + i,
            name=f"Col{i}",
            coords=f"02:{100 + i * 5:03d}:04",
            planet_type="normal",
            temperature=20,
            fields_used=40,
            fields_max=320,
            resources=Resources(200_000, 200_000, 200_000, 100_000),
            storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
            energy=EnergyBalance(produced=5000, used=1500),
            buildings={"b1": 15, "b2": 12, "b3": 15, "b4": 12, "b8": 15 if i == 0 else 5, "b10": 10},
            ships={"s1": 30, "s2": 30, "s3": 120, "s4": 25, "s10": 10, "s11": 35, "s16": 5 if i == 0 else 0},
        )
        for i in range(5)
    )
    extra_targets = tuple(
        {
            "coords": f"02:{101 + i:03d}:05",
            "owner": f"Farm{i}",
            "planet_name": f"F{i}",
            "status_color": "yellow",
            "is_spacia": False,
            "has_spy_intel": True,
            "last_spied_ts": BASE_EPOCH - 600.0,
            "resources": {"pig_iron": 250_000, "metal": 250_000, "kryptonite": 150_000, "spice": 80_000},
            "fleet": {},
            "defense": {},
            "has_debris": i % 2 == 0,
            "debris_total": 800_000 if i % 2 == 0 else 0,
        }
        for i in range(60)
    )
    big_state = GameState(
        universe_id=1,
        user_id=1001,
        nickname="Guard",
        timestamp=BASE_EPOCH,
        planets=planets,
        active_planet_id=planets[0].planet_id,
        researches={f"r{k}": 10 for k in range(1, 16)},
        raid_targets=extra_targets,
        raid_stats={
            "fleet_slot_limits": {str(p.planet_id): 10 for p in planets},
            "slot_yardstick_history": {
                "empire": {"r_hi": 100_000.0, "hi_mean_rt_h": 2.0, "hi_count_24h": 20},
                "by_planet": {
                    str(planets[0].planet_id): {
                        "r_hi": 100_000.0,
                        "r_hi_count": 10,
                        "hi_mean_rt_h": 2.0,
                        "hi_rt_count": 10,
                        "hi_count_24h": 15,
                    }
                },
            },
        },
        specs={"fleeter": 2, "miner": 1},
    )
    big_cfg = StrategyConfig(
        planner_mode="priority",
        allow_raids=True,
        allow_galaxy_scan=True,
        allow_multi_planet=True,
        attack_min_res_per_hour=0.0,
        raid_min_loot_spice_eq=1500.0,
    )

    if sys.getprofile() is None and sys.gettrace() is None:
        pr = cProfile.Profile()
        pr.enable()
        try:
            actions = plan_fleet_and_attack_actions(big_state, config=big_cfg, scanned_systems={}, now_ts=BASE_EPOCH)
        finally:
            pr.disable()
        assert any(a.kind == "ATTACK" and a.executable_now for a in actions)
        assert any(a.kind == "RECYCLE" and a.executable_now for a in actions)
        stats = pstats.Stats(pr).stats  # type: ignore[attr-defined]
        calls: dict[tuple[str, str], int] = {}
        for (filename, _ln, fn), (_cc, nc, _tt, _ct, _cl) in stats.items():
            k = (Path(filename).name, fn)
            calls[k] = calls.get(k, 0) + int(nc)
        n_p = len(big_state.planets)
        assert calls.get(("_hostile_slots.py", "resolve_hub_planet_id"), 0) <= n_p * 6
        assert calls.get(("hub_drain.py", "resolve_hub_planet"), 0) <= len(actions) * 3 + n_p * 6
        assert calls.get(("simulator.py", "simulate_raid_outcome"), 0) == 0
        assert calls.get(("raid_fleet.py", "select_raid_fleet"), 0) == 0


def test_stealth_cleared_turrets_min_rph_bound_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    """When docked s14 neutralizes turrets (`hulls_def == 0`), min_rph bound uses cargo speed, not slowest hull."""
    researches = {"r4": 8, "r5": 8, "r6": 10}
    origin_c, target_c = "02:100:04", "02:120:05"
    max_loot = 450_000  # 50% of 900,000 target stock
    s1_rph_bound = estimate_resource_per_hour(
        max_loot, estimate_fleet_flight_seconds(origin_c, target_c, {"s1": 1}, researches=researches)
    )
    s3_rph = estimate_resource_per_hour(
        max_loot, estimate_fleet_flight_seconds(origin_c, target_c, {"s3": 1}, researches=researches)
    )
    mid_rph = round((s1_rph_bound + s3_rph) / 2.0, 2)
    assert s1_rph_bound < mid_rph < s3_rph

    cases = (
        # Slow s1 hull + fast s3 + s14 neutralizing d1 turret with min_rph between s1 bound and s3 rph
        ({"s1": 1, "s3": 100, "s14": 10}, {"d1": 1}, mid_rph, False, False, "[Fleet: 2x s3]"),
        # Starbase slow hull variant with starbases_fly_missions enabled
        ({"s16": 1, "s3": 100, "s14": 10}, {"d1": 1}, mid_rph, True, False, "[Fleet: 2x s3]"),
        # No cargo hulls at all: non-tutorial drops cleanly; tutorial falls back to full hulls
        ({"s14": 10}, {"d1": 1}, 10_000.0, False, False, None),
        ({"s14": 10}, {"d1": 1}, 10_000.0, False, True, "[Fleet: 10x s14]"),
        # Partially neutralized turrets (hulls_def > 0 -> using_all=True, flies at slow s1 speed)
        ({"s1": 1, "s3": 100, "s14": 1}, {"d1": 500}, mid_rph, False, False, None),
        ({"s1": 1, "s3": 100, "s14": 1}, {"d1": 500}, 10_000.0, False, False, "1x s1"),
    )
    for idx, (ships, defense, min_rph, starbases_fly, tut_fight, expected_fleet_frag) in enumerate(cases):
        planet = PlanetState(
            planet_id=3001 + idx,
            name="Origin",
            coords=origin_c,
            planet_type="normal",
            temperature=20,
            fields_used=40,
            fields_max=320,
            resources=Resources(200_000, 200_000, 200_000, 100_000),
            storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
            energy=EnergyBalance(produced=5000, used=1500),
            buildings={"b1": 15, "b2": 12, "b3": 15, "b4": 12, "b8": 10, "b10": 10},
            ships=ships,
        )
        target = {
            "coords": target_c,
            "owner": "TurretFarm",
            "planet_name": "TF",
            "status_color": "yellow",
            "is_spacia": False,
            "has_spy_intel": True,
            "last_spied_ts": BASE_EPOCH - 600.0,
            "resources": {"pig_iron": 300_000, "metal": 300_000, "kryptonite": 200_000, "spice": 100_000},
            "fleet": {},
            "defense": defense,
            "has_debris": False,
            "debris_total": 0,
        }
        tutorial = (
            TutorialStatus(
                step=5,
                total_steps=11,
                can_complete=False,
                reward_text="R",
                tasks=(
                    TutorialTask(description="Attack an inactive planet", category="milestone", current=0, target=1),
                ),
            )
            if tut_fight
            else None
        )
        state = GameState(
            universe_id=1,
            user_id=1001,
            nickname="StealthTest",
            timestamp=BASE_EPOCH,
            planets=(planet,),
            active_planet_id=planet.planet_id,
            researches=researches,
            raid_targets=(target,),
            raid_stats={"fleet_slot_limits": {str(planet.planet_id): 8}},
            tutorial=tutorial,
        )
        cfg = StrategyConfig(
            planner_mode="priority",
            allow_raids=True,
            allow_galaxy_scan=True,
            allow_multi_planet=True,
            starbases_fly_missions=starbases_fly,
            attack_min_res_per_hour=min_rph,
            raid_min_loot_spice_eq=0.0,
        )
        got_new = plan_fleet_and_attack_actions(state, config=cfg, scanned_systems={}, now_ts=BASE_EPOCH)
        with monkeypatch.context() as mp:
            mp.setattr(fleet_mission_tiers_mod, "plan_raid_pairs", _oracle_plan_raid_pairs)
            mp.setattr(fleet_harvest_stage0_mod, "plan_raid_pairs", _oracle_plan_raid_pairs)
            mp.setattr(fleet_harvest_mod, "plan_raid_pairs", _oracle_plan_raid_pairs)
            got_ref = plan_fleet_and_attack_actions(state, config=cfg, scanned_systems={}, now_ts=BASE_EPOCH)
        assert got_new == got_ref, f"stealth-turret case={idx} drifted from oracle"
        attacks = [a for a in got_new if a.kind == "ATTACK"]
        if expected_fleet_frag is not None:
            assert len(attacks) == 1, f"case={idx} expected ATTACK, got {got_new}"
            assert expected_fleet_frag in attacks[0].reason
        else:
            assert not attacks, f"case={idx} expected no ATTACK, got {attacks}"
