"""Which docked hulls fly a raid, and when a raid is too small for its target.

Until 2026-11-21 a raid took every raid hull docked at its origin. A fleet flies at the speed of its
slowest hull, so twelve Small transports added 72,000 of cargo room to a 757,000 raid and made the
trip 29% longer, and one raid on a small target emptied the colony of the cargo ships the next raid
needed.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math

from backend.combat._loot_split import (
    available_loot_tuple,
    compute_quarter_pass_loot,
    normalize_resource_weights,
    weighted_resource_value,
)
from backend.combat.cargo import fleet_cargo_capacity
from backend.combat.flight import estimate_fleet_flight_seconds, ship_effective_speed
from backend.combat.simulator import SpyReportLike, simulate_raid_outcome
from backend.combat.specs import BASE_PLUNDER_PERCENT
from backend.core.catalog import safe_int
from backend.core.raid_ships import RAID_CARGO_HULL_KEYS, raid_hulls_docked

# A raid on a target with an attack cap needs one part in this many of the empire's raid cargo room
# (see `too_small_for_capped_target`). A whole number, so that no stock or hull count overflows a float.
CAPPED_TARGET_CARGO_DIVISOR: int = 20
# A raid that brings less than this is never first in line for a fleet slot, however small the
# empire's fleet (see `is_large_raid_loot`). The rule was measured on an empire with 3.8 million of raid
# cargo room, where recycling brought about 7,000 an hour per fleet slot.
LARGE_RAID_MIN_LOOT: int = 100_000
# Beyond this the loot per second of two fleets is not told apart; it only keeps the division in float range.
_RATE_CEILING: int = 10**18


def lootable_resources(report: SpyReportLike, *, plunder_percent: int = BASE_PLUNDER_PERCENT) -> int:
    """Return how much a raid with unlimited cargo room would take at `plunder_percent`% of stock."""
    pct = max(0, min(100, safe_int(plunder_percent, BASE_PLUNDER_PERCENT)))
    res = report.resources
    stock = (res.pig_iron, res.metal, res.kryptonite, res.spice)
    return sum((max(0, safe_int(amount, 0)) * pct) // 100 for amount in stock)


def _cargo_hulls_for(types: Sequence[str], docked: Mapping[str, int], loot: int) -> dict[str, int]:
    """Load `types` in order, each only as far as `loot` still needs room."""
    fleet: dict[str, int] = {}
    left = loot
    for key in types:
        room_one = fleet_cargo_capacity({key: 1})
        if left <= 0 or room_one <= 0:
            continue
        fleet[key] = min(docked[key], -(-left // room_one))
        left -= fleet[key] * room_one
    return fleet


def _slow_hull_counts_to_test(
    avail: tuple[int, int, int, int],
    fast_cap: int,
    room_slow: int,
    max_q: int,
    *,
    fine_knee: bool = False,
) -> list[int]:
    """Return candidate slow-hull counts including quarter-pass threshold boundaries."""
    small_limit = 256 if fine_knee else 128
    if max_q <= small_limit:
        return list(range(1, max_q + 1))
    steps = 256 if fine_knee else 64
    candidates: set[int] = {1, max_q}
    for i in range(1, steps):
        candidates.add(max(1, min(max_q, (max_q * i) // steps)))
    if room_slow > 0 and max(avail) <= _RATE_CEILING:
        dq_offsets = (-1, 0, 1) if fine_knee else (0, 1)
        for amt in (*avail, sum(avail)):
            if amt <= 0:
                continue
            target_cap = 4 * amt if amt < sum(avail) else amt
            delta = target_cap - fast_cap
            if delta > 0:
                base_q = delta // room_slow
                for dq in dq_offsets:
                    cand = base_q + dq
                    if 1 <= cand <= max_q:
                        candidates.add(cand)
    return sorted(candidates)


def has_non_neutral_weights(resource_weights: Mapping[str, float] | None) -> bool:
    """Return True when `resource_weights` is present and differentiates resources non-uniformly."""
    if resource_weights is None:
        return False
    weights = normalize_resource_weights(resource_weights)
    hi = max(weights)
    lo = min(weights)
    return hi > 0.0 and (hi - lo) > 1e-9 * max(1.0, hi)


def _pick_knee_fleet(
    evals: Sequence[tuple[int, dict[str, int], int, float]],
    *,
    fast_fleet: dict[str, int],
    fast_cap: int,
    fast_val: float,
    seconds: float,
    min_marginal_loot_per_cap: float,
) -> tuple[dict[str, int], float, int]:
    """Stop adding hulls past the peak `val/cap` anchor once marginal value falls below opportunity cost."""
    _, anchor_fleet, anchor_cap, anchor_val = max(
        evals,
        key=lambda item: (item[3] / max(1, item[2]), item[3], -item[2]),
    )
    anchor_idx = next(i for i, item in enumerate(evals) if item[2] == anchor_cap)
    if (
        fast_cap > 0
        and anchor_cap > fast_cap
        and (anchor_val - fast_val) < min_marginal_loot_per_cap * float(anchor_cap - fast_cap) - 1e-9
        and (fast_val / fast_cap) >= (anchor_val / anchor_cap) - 1e-12
    ):
        return fast_fleet, max(0.0, fast_val / max(1.0, seconds)), fast_cap
    knee_fleet, knee_cap, knee_val = anchor_fleet, anchor_cap, anchor_val
    for _q, cand, cap, val in evals[anchor_idx + 1 :]:
        if val > knee_val + 1e-9 and (val - knee_val) >= min_marginal_loot_per_cap * float(cap - knee_cap) - 1e-9:
            knee_fleet, knee_cap, knee_val = cand, cap, val
    return knee_fleet, max(0.0, knee_val / max(1.0, seconds)), knee_cap


def _best_fleet_for_tier(
    types: Sequence[str],
    cargo: Mapping[str, int],
    avail: tuple[int, int, int, int],
    loot: int,
    origin_coords: str,
    target_coords: str,
    *,
    researches: Mapping[str, int] | None,
    resource_weights: Mapping[str, float] | None,
    min_marginal_loot_per_cap: float = 0.0,
) -> tuple[dict[str, int], float, int]:
    """Return `(fleet, weighted_loot_per_second, fleet_cap)` for speed tier `types`."""
    full_fleet = _cargo_hulls_for(types, cargo, loot)
    seconds = estimate_fleet_flight_seconds(origin_coords, target_coords, full_fleet, researches=researches)
    if resource_weights is None or not full_fleet or loot > _RATE_CEILING:
        cap = fleet_cargo_capacity(full_fleet)
        eff_cap = min(cap, _RATE_CEILING)
        if resource_weights is None:
            val = float(min(loot, eff_cap))
        else:
            val = weighted_resource_value(compute_quarter_pass_loot(avail, eff_cap), resource_weights)
        return full_fleet, val / max(1.0, seconds), cap

    slow_key = types[-1]
    fast_fleet = {k: full_fleet[k] for k in types[:-1] if full_fleet.get(k, 0) > 0}
    fast_cap = fleet_cargo_capacity(fast_fleet)
    max_q = full_fleet.get(slow_key, 0)
    if max_q <= 0:
        eff_cap = min(fast_cap, _RATE_CEILING)
        val = weighted_resource_value(compute_quarter_pass_loot(avail, eff_cap), resource_weights)
        return fast_fleet, val / max(1.0, seconds), fast_cap

    room_slow = fleet_cargo_capacity({slow_key: 1})
    use_knee = (
        has_non_neutral_weights(resource_weights)
        and math.isfinite(min_marginal_loot_per_cap)
        and min_marginal_loot_per_cap > 0.0
        and room_slow > 0
    )
    if use_knee:
        evals: list[tuple[int, dict[str, int], int, float]] = []
        for q in _slow_hull_counts_to_test(avail, fast_cap, room_slow, max_q, fine_knee=True):
            cand = {**fast_fleet, slow_key: q}
            cap = fast_cap + q * room_slow
            val = weighted_resource_value(compute_quarter_pass_loot(avail, cap), resource_weights)
            evals.append((q, cand, cap, val))
        if not evals:
            return full_fleet, 0.0, fleet_cargo_capacity(full_fleet)
        fast_val = (
            weighted_resource_value(compute_quarter_pass_loot(avail, fast_cap), resource_weights)
            if fast_cap > 0
            else 0.0
        )
        return _pick_knee_fleet(
            evals,
            fast_fleet=fast_fleet,
            fast_cap=fast_cap,
            fast_val=fast_val,
            seconds=seconds,
            min_marginal_loot_per_cap=min_marginal_loot_per_cap,
        )

    best_fleet = full_fleet
    best_rate = -1.0
    best_cap = fleet_cargo_capacity(full_fleet)
    for q in _slow_hull_counts_to_test(avail, fast_cap, room_slow, max_q):
        cand = {**fast_fleet, slow_key: q}
        cap = fast_cap + q * room_slow
        val = weighted_resource_value(compute_quarter_pass_loot(avail, cap), resource_weights)
        rate = val / max(1.0, seconds)
        if rate > best_rate * (1.0 + 1e-9):
            best_fleet, best_rate, best_cap = cand, rate, cap
    return best_fleet, max(0.0, best_rate), best_cap


def select_raid_fleet(
    docked: Mapping[str, object] | None,
    report: SpyReportLike,
    origin_coords: str,
    target_coords: str,
    *,
    researches: Mapping[str, int] | None = None,
    plunder_percent: int = BASE_PLUNDER_PERCENT,
    allow_starbases: bool = False,
    resource_weights: Mapping[str, float] | None = None,
    min_marginal_loot_per_cap: float = 0.0,
) -> dict[str, int]:
    """Return the docked raid hulls that bring most (weighted) loot per hour from `report`.

    A defended target, or one whose stock is unknown, gets every raid hull, as before. An undefended
    target with a known stock gets cargo hulls only: hull types join fastest first while weighted
    loot per slot-hour rises, trimming excess slow hulls when quarter-pass saturation makes extra
    room unproductive or harmful to weighted plunder. Returns ``{}`` if no hull improves weighted loot.
    """
    hulls = raid_hulls_docked(docked, allow_starbases=allow_starbases)
    avail = available_loot_tuple(report.resources, plunder_percent=plunder_percent)
    loot = sum(avail)
    if (
        loot <= 0
        or simulate_raid_outcome(
            hulls, report, attacker_researches=researches, plunder_percent=plunder_percent
        ).defender_power
        > 0.0
    ):
        return hulls
    cargo = {key: hulls[key] for key in RAID_CARGO_HULL_KEYS if key in hulls}
    fastest_first = sorted(cargo, key=lambda key: (-ship_effective_speed(key, researches), key))
    best: dict[str, int] = {}
    best_per_second = 0.0
    best_cap = 0
    for count in range(1, len(fastest_first) + 1):
        fleet, per_second, cap = _best_fleet_for_tier(
            fastest_first[:count],
            cargo,
            avail,
            loot,
            origin_coords,
            target_coords,
            researches=researches,
            resource_weights=resource_weights,
            min_marginal_loot_per_cap=min_marginal_loot_per_cap,
        )
        if per_second > best_per_second * (1.0 + 1e-9) or (
            best and abs(per_second - best_per_second) <= best_per_second * 1e-9 and cap < best_cap
        ):
            best, best_per_second, best_cap = fleet, per_second, cap
    return {key: best[key] for key in RAID_CARGO_HULL_KEYS if key in best}


def capped_target_cargo_floor(empire_cargo_room: int) -> int:
    """Return the cargo room that makes a raid large: a twentieth of the empire's raid cargo room."""
    return max(0, empire_cargo_room) // CAPPED_TARGET_CARGO_DIVISOR


def too_small_for_capped_target(
    fleet: Mapping[str, int],
    report: SpyReportLike,
    floor: int,
    *,
    plunder_percent: int = BASE_PLUNDER_PERCENT,
) -> bool:
    """Tell whether `fleet` would spend one attack of a capped target on a small load.

    Active players allow three attacks in 24 hours and Spacia planets allow 3 plus specialization
    extras; an attack frees up 24 hours after it was flown, so the hulls that happen to be docked
    at that moment take it. A raid is large when it carries `floor` or everything there is to take.
    An unknown stock passes: nothing says the raid is small. The planner lets a small raid fly only
    as the first attack on a target in 24 hours, keeping remaining attacks for a large fleet.
    """
    return fleet_cargo_capacity(fleet) < min(lootable_resources(report, plunder_percent=plunder_percent), max(0, floor))


def is_large_raid_loot(expected_loot: int, floor: int) -> bool:
    """Tell whether a raid expected to bring `expected_loot` is first in line for a fleet slot of its colony.

    It has to bring `floor`, the twentieth of the empire's raid cargo room that
    `capped_target_cargo_floor` returns, and at least `LARGE_RAID_MIN_LOOT`. A raid on a target whose
    stock is unknown expects nothing and is never large.
    """
    return expected_loot >= max(floor, LARGE_RAID_MIN_LOOT)


__all__ = [
    "CAPPED_TARGET_CARGO_DIVISOR",
    "LARGE_RAID_MIN_LOOT",
    "capped_target_cargo_floor",
    "has_non_neutral_weights",
    "is_large_raid_loot",
    "lootable_resources",
    "select_raid_fleet",
    "too_small_for_capped_target",
]
