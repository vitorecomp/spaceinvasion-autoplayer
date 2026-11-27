"""Pure SpaceInvasion Classic ship speed and fleet flight duration formulas (`backend.core` leaf)."""

from __future__ import annotations

from collections.abc import Mapping
import math

from backend.core.catalog import SHIP_SLUG_BY_KEY, resolve_unit, safe_int, safe_key
from backend.core.coords import flight_time_factor

ENGINE_RESEARCH_BY_NAME: dict[str, str] = {
    "rocket engine": "r4",
    "diffusion engine": "r5",
    "warp engine": "r6",
}

# One-way flight seconds are `FLIGHT_SECONDS_SCALE * flight_time_factor / sqrt(speed)`.
FLIGHT_SECONDS_SCALE: float = 1000.0


def ship_effective_speed(
    ship_key: object,
    researches: Mapping[str, object] | None = None,
) -> float:
    """Return effective SpaceInvasion ship speed (`base_speed * (1 + 0.10 * engine_level)`)."""
    key_s = safe_key(ship_key)
    slug = SHIP_SLUG_BY_KEY.get(key_s, key_s)
    info = resolve_unit("ships", slug)
    if not info:
        return 0.0
    stats = info.get("stats")
    if not isinstance(stats, Mapping):
        return 0.0
    base_speed = float(max(0, safe_int(stats.get("speed", 0), 0)))
    if base_speed <= 0.0:
        return 0.0
    eng_name = str(stats.get("engine") or "").strip().lower()
    r_key = ENGINE_RESEARCH_BY_NAME.get(eng_name)
    eng_lvl = 0
    if r_key and isinstance(researches, Mapping):
        eng_lvl = min(10_000, max(0, safe_int(researches.get(r_key, 0), 0)))
    return base_speed * (1.0 + 0.10 * eng_lvl)


def fleet_effective_speed(
    ships: Mapping[str, int],
    researches: Mapping[str, object] | None = None,
) -> float:
    """Return the slowest mobile ship's effective speed in a multi-ship fleet."""
    if not isinstance(ships, Mapping):
        return 0.0
    slowest: float | None = None
    for key, count in ships.items():
        if safe_int(count, 0) <= 0:
            continue
        key_s = safe_key(key)
        if key_s in ("s9", "solar-cells"):
            continue
        spd = ship_effective_speed(key_s, researches)
        if spd > 0.0 and (slowest is None or spd < slowest):
            slowest = spd
    return float(slowest or 0.0)


def estimate_fleet_flight_seconds(
    origin_coords: object,
    target_coords: object,
    ships: Mapping[str, int],
    *,
    researches: Mapping[str, object] | None = None,
    round_trip: bool = True,
) -> float:
    """Estimate a fleet's flight time in seconds (round trip by default) with the measured law."""
    speed = fleet_effective_speed(ships, researches)
    if speed <= 0.0:
        speed = 3000.0
    one_way_s = FLIGHT_SECONDS_SCALE * flight_time_factor(origin_coords, target_coords) / math.sqrt(speed)
    total_s = (2.0 * one_way_s) if round_trip else one_way_s
    return round(max(1.0, total_s), 2)


__all__ = [
    "ENGINE_RESEARCH_BY_NAME",
    "FLIGHT_SECONDS_SCALE",
    "estimate_fleet_flight_seconds",
    "fleet_effective_speed",
    "ship_effective_speed",
]
