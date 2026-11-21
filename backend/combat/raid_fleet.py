"""Which docked hulls fly a raid.

Until 2026-11-21 a raid took every raid hull docked at its origin. A fleet flies at the speed of its
slowest hull, so twelve Small transports added 72,000 of cargo room to a 757,000 raid and made the
trip two thirds longer, and one raid on a small target emptied the colony of the cargo ships the next
raid needed.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.combat.cargo import fleet_cargo_capacity
from backend.combat.flight import estimate_fleet_flight_seconds, ship_effective_speed
from backend.combat.simulator import SpyReportLike, simulate_raid_outcome
from backend.core.catalog import safe_int
from backend.core.raid_ships import RAID_CARGO_HULL_KEYS, raid_hulls_docked

PLUNDER_DIVISOR: int = 2
# Beyond this the loot per second of two fleets is not told apart; it only keeps the division in float range.
_RATE_CEILING: int = 10**18


def lootable_resources(report: SpyReportLike) -> int:
    """Return how much a raid with unlimited cargo room would take: half of each resource in stock."""
    res = report.resources
    stock = (res.pig_iron, res.metal, res.kryptonite, res.spice)
    return sum(max(0, safe_int(amount, 0)) // PLUNDER_DIVISOR for amount in stock)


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
) -> dict[str, int]:
    """Return the docked raid hulls that bring most loot per hour from the target of `report`.

    A defended target, or one whose stock is unknown, gets every raid hull, as before. An undefended
    target with a known stock gets cargo hulls only: combat hulls carry next to nothing (a Small
    fighter 60, a Battleship 1,000) and are worth more at home. Cargo hull types join fastest first
    while the loot per hour rises, and each type sends only as many hulls as the loot still needs
    room for. Without a cargo hull docked there is no raid. Recyclers never raid: they are not raid
    hulls.
    """
    hulls = raid_hulls_docked(docked)
    loot = lootable_resources(report)
    if loot <= 0 or simulate_raid_outcome(hulls, report, attacker_researches=researches).defender_power > 0.0:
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


__all__ = ["PLUNDER_DIVISOR", "lootable_resources", "select_raid_fleet"]
