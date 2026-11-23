"""Which docked hulls fly a raid, and when a raid is too small for its target.

Until 2026-11-21 a raid took every raid hull docked at its origin. A fleet flies at the speed of its
slowest hull, so twelve Small transports added 72,000 of cargo room to a 757,000 raid and made the
trip 29% longer, and one raid on a small target emptied the colony of the cargo ships the next raid
needed.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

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


def select_raid_fleet(
    docked: Mapping[str, object] | None,
    report: SpyReportLike,
    origin_coords: str,
    target_coords: str,
    *,
    researches: Mapping[str, int] | None = None,
    plunder_percent: int = BASE_PLUNDER_PERCENT,
    allow_starbases: bool = False,
) -> dict[str, int]:
    """Return the docked raid hulls that bring most loot per hour from the target of `report`.

    A defended target, or one whose stock is unknown, gets every raid hull, as before. An undefended
    target with a known stock gets cargo hulls only: combat hulls carry next to nothing (a Small
    fighter 60, a Battleship 1,000) and are worth more at home. Cargo hull types join fastest first
    while the loot per hour rises, and each type sends only as many hulls as the loot still needs
    room for. Without a cargo hull docked there is no raid. Recyclers never raid: they are not raid
    hulls; Imperial starbases stay docked unless ``allow_starbases=True``.
    """
    hulls = raid_hulls_docked(docked, allow_starbases=allow_starbases)
    loot = lootable_resources(report, plunder_percent=plunder_percent)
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
    for count in range(1, len(fastest_first) + 1):
        fleet = _cargo_hulls_for(fastest_first[:count], cargo, loot)
        seconds = estimate_fleet_flight_seconds(origin_coords, target_coords, fleet, researches=researches)
        per_second = min(loot, fleet_cargo_capacity(fleet), _RATE_CEILING) / max(1.0, seconds)
        if per_second > best_per_second * (1.0 + 1e-9):
            best, best_per_second = fleet, per_second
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
    "is_large_raid_loot",
    "lootable_resources",
    "select_raid_fleet",
    "too_small_for_capped_target",
]
