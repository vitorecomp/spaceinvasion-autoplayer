"""Low-level fast cargo selection, fuel, combat stats, and recommendation builders for raids."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
from typing import TYPE_CHECKING

from backend.combat._loot_split import compute_quarter_pass_loot
from backend.combat.flight import estimate_resource_per_hour
from backend.combat.harvest_floor import ReadyHarvestDemand, raid_competes_with_ready_harvest
from backend.combat.raid_fleet import _RATE_CEILING, _slow_hull_counts_to_test
from backend.combat.simulator import CombatEstimate, RaidRecommendation
from backend.core.catalog import cap_json_int
from backend.core.coords import coords_distance_parts, flight_distance_parts
from backend.core.escape_fuel import ESCAPE_FUEL_DISTANCE_DIVISOR
from backend.core.flight_math import FLIGHT_SECONDS_SCALE
from backend.core.model import Resources
from backend.core.raid_ships import RAID_CARGO_HULL_KEYS
from backend.planner.heuristics._fleet_context import _FleetContext
from backend.planner.heuristics._fleet_raid_prep import (
    _SQRT_3000,
    _DockedPoolMeta,
    _OriginFastMeta,
    _RaidShipTable,
    _TargetFastMeta,
    _weighted_tuple,
)
from backend.planner.heuristics._fleet_raid_rules import _RaidRules
from backend.planner.heuristics._fleet_raid_scoring import _AttackCandidate

if TYPE_CHECKING:
    from backend.planner.heuristics._fleet_slots import _SlotReservations

_RankKey = tuple[float, float, float, int, str]


@dataclass(frozen=True)
class _BasePairScore:
    rec: RaidRecommendation
    ships: dict[str, int]
    total_res: int
    weighted_res: float
    flight_s: float
    rph: float
    eff_priced: float
    can_exec: bool
    hold_tut: bool
    capped_held: bool
    page_hold: float
    fuel_cost: float
    large: bool
    undefended: bool


def _best_tier_fleet_fast(
    types: Sequence[str],
    cargo: Mapping[str, int],
    target: _TargetFastMeta,
    factor: float,
    tbl: _RaidShipTable,
) -> tuple[dict[str, int], float, int, int]:
    full_fleet: dict[str, int] = {}
    left = target.loot
    full_cap = 0
    slowest_spd = 0.0
    slowest_sqrt = _SQRT_3000
    for key in types:
        room_one = tbl.cargo[key]
        if left <= 0 or room_one <= 0:
            continue
        qty = min(cargo[key], -(-left // room_one))
        full_fleet[key] = qty
        left -= qty * room_one
        full_cap += qty * room_one
        if qty > 0:
            spd = tbl.speed[key]
            if spd > 0.0 and (slowest_spd == 0.0 or spd < slowest_spd):
                slowest_spd = spd
                slowest_sqrt = tbl.sqrt_speed[key]
    seconds = round(max(1.0, 2.0 * (FLIGHT_SECONDS_SCALE * factor / slowest_sqrt)), 2)
    weights = tbl.weights
    avail = target.avail
    loot = target.loot
    if weights is None or not full_fleet or loot > _RATE_CEILING:
        eff_cap = min(full_cap, _RATE_CEILING)
        val = (
            float(min(loot, eff_cap))
            if weights is None
            else _weighted_tuple(compute_quarter_pass_loot(avail, eff_cap), weights)
        )
        return full_fleet, val / max(1.0, seconds), full_cap, left
    slow_key = types[-1]
    max_q = full_fleet.get(slow_key, 0)
    fast_fleet = {k: full_fleet[k] for k in types[:-1] if full_fleet.get(k, 0) > 0}
    room_slow = tbl.cargo[slow_key]
    fast_cap = full_cap - max_q * room_slow
    if max_q <= 0:
        eff_cap = min(fast_cap, _RATE_CEILING)
        val = _weighted_tuple(compute_quarter_pass_loot(avail, eff_cap), weights)
        return fast_fleet, val / max(1.0, seconds), fast_cap, left
    best_fleet = full_fleet
    best_rate = -1.0
    best_cap = full_cap
    for q in _slow_hull_counts_to_test(avail, fast_cap, room_slow, max_q):
        cand_cap = fast_cap + q * room_slow
        val = _weighted_tuple(compute_quarter_pass_loot(avail, cand_cap), weights)
        rate = val / max(1.0, seconds)
        if rate > best_rate * (1.0 + 1e-9):
            best_fleet = {**fast_fleet, slow_key: q}
            best_rate = rate
            best_cap = cand_cap
    return best_fleet, max(0.0, best_rate), best_cap, left


def select_cargo_fleet_fast(
    pool: _DockedPoolMeta, target: _TargetFastMeta, factor: float, tbl: _RaidShipTable
) -> dict[str, int]:
    """Select optimal cargo hull subset for an undefended raid target."""
    fastest_first = pool.fastest_cargo_keys
    if not fastest_first:
        return {}
    best: dict[str, int] = {}
    best_per_second = 0.0
    best_cap = 0
    for count in range(1, len(fastest_first) + 1):
        fleet, per_second, cap, left = _best_tier_fleet_fast(fastest_first[:count], pool.cargo, target, factor, tbl)
        if per_second > best_per_second * (1.0 + 1e-9) or (
            best and abs(per_second - best_per_second) <= best_per_second * 1e-9 and cap < best_cap
        ):
            best, best_per_second, best_cap = fleet, per_second, cap
        if left <= 0:
            break
    return {key: best[key] for key in RAID_CARGO_HULL_KEYS if key in best}


def estimate_fuel_fast(
    ships: Mapping[str, int], origin: _OriginFastMeta, target: _TargetFastMeta, tbl: _RaidShipTable
) -> int:
    """Estimate round-trip raid Spice fuel using precomputed ship speeds, base fuel, and parsed coords."""
    if not ships:
        return 0
    v_fleet = 0.0
    for sk, qty in ships.items():
        if qty <= 0 or sk == "s9":
            continue
        spd = tbl.speed.get(sk, 0.0)
        eff_spd = spd if spd > 0.0 else 1.0
        if v_fleet == 0.0 or eff_spd < v_fleet:
            v_fleet = eff_spd
    if v_fleet == 0.0:
        return 0
    fd = (
        flight_distance_parts(origin.norm_coords_parts, target.norm_parts)
        if (origin.norm_ok and target.dest_norm_ok)
        else 1000.0
    )
    fd_div = fd / ESCAPE_FUEL_DISTANCE_DIVISOR
    total = 0.0
    for sk, qty in ships.items():
        if qty <= 0 or sk == "s9":
            continue
        bf = tbl.base_fuel.get(sk, 0)
        if bf <= 0:
            continue
        spd = tbl.speed.get(sk, 0.0)
        eff_spd = spd if spd > 0.0 else 1.0
        total += float(qty) * float(bf) * fd_div * (v_fleet / eff_spd)
    if not math.isfinite(total) or total <= 0.0:
        return 0
    return int(cap_json_int(math.ceil(total)))


def fleet_stats_fast(ships: Mapping[str, int], tbl: _RaidShipTable) -> tuple[float, float, int, float]:
    """Return `(atk_power, stealth_strike, cargo_cap, slowest_sqrt_speed)` for `ships`."""
    atk_power = 0.0
    stealth_strike = 0.0
    cap = 0
    slowest_spd = 0.0
    slowest_sqrt = _SQRT_3000
    for k, n in ships.items():
        atk_power += n * tbl.power[k]
        stealth_strike += n * tbl.stealth[k]
        cap += n * tbl.cargo[k]
        spd = tbl.speed[k]
        if spd > 0.0 and (slowest_spd == 0.0 or spd < slowest_spd):
            slowest_spd = spd
            slowest_sqrt = tbl.sqrt_speed[k]
    return atk_power, stealth_strike, cap, slowest_sqrt


def build_raid_recommendation_fast(
    tbl: _RaidShipTable,
    origin: _OriginFastMeta,
    target: _TargetFastMeta,
    *,
    atk_power: float,
    def_power: float,
    ratio: float,
    stealth_strike: float,
    cap: int,
    loot_t: tuple[int, int, int, int],
    loot_sp_eq: float,
    flight_s: float,
    weighted_res: float,
    rph: float,
) -> tuple[RaidRecommendation, int]:
    """Build exact `RaidRecommendation` and `total_res` for a safe raid pair."""
    loot_res = Resources(pig_iron=loot_t[0], metal=loot_t[1], kryptonite=loot_t[2], spice=loot_t[3])
    total_res = loot_t[0] + loot_t[1] + loot_t[2] + loot_t[3]
    dist = coords_distance_parts(origin.coords_parts, target.slot_parts)
    bonus = 1.15 if (target.is_spacia and dist > 1020) else 1.0
    score_basis = weighted_res if tbl.weights is not None else loot_sp_eq
    dist_score = (score_basis * bonus) / max(1.0, dist / 1000.0)
    combat = CombatEstimate(
        attacker_power=atk_power,
        defender_power=def_power,
        power_ratio=ratio,
        stealth_first_strike_power=stealth_strike,
        expected_loot=loot_res,
        loot_spice_equivalent=loot_sp_eq,
        cargo_capacity=cap,
        safe_to_attack=True,
        reason=f"Safe margin {ratio:.2f}x >= {tbl.safety_margin:.2f}x; est loot {loot_sp_eq:.0f} Spice-eq",
    )
    rec = RaidRecommendation(
        target_coords=target.entry.slot.coords,
        target_owner=target.target_owner,
        mission="ATTACK",
        distance_score=dist_score,
        loot_spice_equivalent=loot_sp_eq,
        combat=combat,
        is_spacia=target.is_spacia,
        is_inactive=target.is_inactive,
        total_plunder_resources=total_res,
        flight_seconds=flight_s,
        resources_per_hour=estimate_resource_per_hour(total_res, flight_s),
        weighted_loot=weighted_res,
        weighted_resources_per_hour=rph,
    )
    return rec, total_res


def select_best_open_raid(
    ranked_by_origin: dict[int, list[tuple[_RankKey, str, _AttackCandidate]]],
    cursors: dict[int, int],
    chosen: set[str],
    origins: Mapping[int, _OriginFastMeta],
    ctx: _FleetContext,
    slots: _SlotReservations | None,
    normal_res_by_pid: Mapping[int, int],
    raids_taken: Mapping[int, int],
    low_taken: Mapping[int, int],
) -> tuple[int, str, _AttackCandidate] | None:
    """Pick the globally top-ranked slot-eligible open raid across origins via forward cursors."""
    best_key: tuple[_RankKey, int] | None = None
    best_pick: tuple[int, str, _AttackCandidate] | None = None
    for origin_id, items in ranked_by_origin.items():
        if not items:
            continue
        om = origins[origin_id]
        if slots is not None:
            used_now = om.used_slots + raids_taken.get(origin_id, 0)
            col_r = slots.col_res_by_planet.get(origin_id, 0)
            if used_now >= om.max_slots - om.save_res - col_r:
                items.clear()
                continue
            normal_ok = used_now < om.max_slots - normal_res_by_pid[origin_id]
            rem_low = (
                slots.free_low_slots(ctx, om.planet, dispatched_low=low_taken.get(origin_id, 0)) if normal_ok else None
            )
            low_blocked = rem_low is not None and rem_low <= 0
        else:
            normal_ok = True
            low_blocked = False
        idx = cursors[origin_id]
        n_items = len(items)
        while idx < n_items:
            rk, target, cand = items[idx]
            if target in chosen:
                idx += 1
                continue
            if not cand.large:
                if not normal_ok:
                    idx += 1
                    continue
                if (
                    low_blocked
                    and slots is not None
                    and slots.is_low_value_for(om.planet, kind="ATTACK", priority="P2", rph=cand.rph, is_priority=False)
                ):
                    idx += 1
                    continue
            cursors[origin_id] = idx
            cand_key = (rk, origin_id)
            if best_key is None or cand_key < best_key:
                best_key = cand_key
                best_pick = (origin_id, target, cand)
            break
        else:
            cursors[origin_id] = n_items
            items.clear()
    return best_pick


def select_stage0_s3_fleet_fast(
    pool: _DockedPoolMeta, target: _TargetFastMeta, factor: float, tbl: _RaidShipTable
) -> tuple[dict[str, int], float, float, int, float]:
    """Select strictly docked `s3` hulls and combat/cargo stats for a Stage-0 target."""
    s3_cnt = max(0, int(pool.hulls.get("s3", 0)))
    if s3_cnt <= 0:
        return {}, 0.0, 0.0, 0, tbl.sqrt_speed["s3"]
    if target.loot <= 0:
        ships: dict[str, int] = {"s3": s3_cnt}
    else:
        fleet, _rate, _cap, _left = _best_tier_fleet_fast(("s3",), {"s3": s3_cnt}, target, factor, tbl)
        ships = {k: v for k, v in fleet.items() if v > 0}
    qty = ships.get("s3", 0)
    return ships, qty * tbl.power["s3"], qty * tbl.stealth["s3"], qty * tbl.cargo["s3"], tbl.sqrt_speed["s3"]


def eval_recycle_floor_hold_fast(
    ctx: _FleetContext,
    rules: _RaidRules,
    origin: _OriginFastMeta,
    target: _TargetFastMeta,
    base: _BasePairScore,
    pool: _DockedPoolMeta,
    *,
    slots: _SlotReservations | None,
    harvest_demand: ReadyHarvestDemand | None,
    raids_taken: int,
    low_taken: int,
) -> float:
    """Return `recycle_floor_48h` hold threshold when a raid competes with ready harvests, else `0.0`."""
    if (
        target.stage0_target
        or ctx.tutorial_fight_pending
        or target.res_is_zero
        or rules.recycle_floor_48h <= 0.0
        or float(base.rph) >= rules.recycle_floor_48h - 1e-6
    ):
        return 0.0
    if slots is not None:
        free_s = max(0, slots.free_harvest_slots(ctx, origin.planet) - max(0, int(raids_taken)))
        raw_low = slots.free_low_slots(ctx, origin.planet, dispatched_low=low_taken)
        is_low = slots.is_low_value_for(origin.planet, kind="ATTACK", priority="P2", rph=base.rph)
    else:
        free_s = max(0, origin.max_slots - origin.used_slots - max(0, int(raids_taken)))
        raw_low = None
        is_low = False
    if raid_competes_with_ready_harvest(
        harvest_demand,
        planet_id=origin.planet_id,
        ships=base.ships,
        free_slots=free_s,
        free_low_slots=raw_low,
        is_low_value=is_low,
        docked_s11=pool.docked_s11,
    ):
        return rules.recycle_floor_48h
    return 0.0


def build_attack_candidate_fast(
    origin: _OriginFastMeta,
    base: _BasePairScore,
    *,
    can_exec: bool = False,
    hold_cargo_floor: int = 0,
    hold_page_cost: float = 0.0,
    hold_fuel_cost: float = 0.0,
    hold_recycle_floor: float = 0.0,
    hold_hub_slot_cost: tuple[float, float] | None = None,
    large: bool = False,
    undefended: bool = False,
) -> _AttackCandidate:
    """Build `_AttackCandidate` from a precomputed `_BasePairScore` and slot/yield hold flags."""
    return _AttackCandidate(
        origin.planet,
        base.rec,
        base.total_res,
        base.flight_s,
        base.rph,
        can_exec,
        base.hold_tut,
        base.ships,
        hold_cargo_floor=hold_cargo_floor,
        hold_page_cost=hold_page_cost,
        hold_fuel_cost=hold_fuel_cost,
        hold_recycle_floor=hold_recycle_floor,
        large=large,
        undefended=undefended,
        weighted_res=base.weighted_res,
        priced_rph=base.eff_priced,
        hold_hub_slot_cost=hold_hub_slot_cost,
    )
