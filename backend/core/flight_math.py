"""Pure SpaceInvasion Classic ship speed and fleet flight duration formulas (`backend.core` leaf)."""

from __future__ import annotations

from collections.abc import Mapping
import math

from backend.core.catalog import SHIP_SLUG_BY_KEY, SHIPS, resolve_unit, safe_int, safe_key
from backend.core.coords import flight_time_factor

ENGINE_RESEARCH_BY_NAME: dict[str, str] = {
    "rocket engine": "r4",
    "diffusion engine": "r5",
    "warp engine": "r6",
}

# One-way flight seconds are `FLIGHT_SECONDS_SCALE * flight_time_factor / sqrt(speed)`.
FLIGHT_SECONDS_SCALE: float = 1000.0

_FLEETER_ENGINE_BONUS: tuple[int, ...] = (0, 1, 2, 3, 4)
_FLEETER_INACTIVE_SPEED_MULT: tuple[float, ...] = (1.0, 1.05, 1.10, 1.20, 1.30)
_FLEETER_FUEL_MULT: tuple[float, ...] = (1.0, 0.90, 0.85, 0.75, 0.50)


def fleeter_tier_from_specs(specs: Mapping[str, object] | None) -> int:
    """Return clamped Fleeter specialization tier in `0..4` (`0` when missing or invalid)."""
    if not isinstance(specs, Mapping):
        return 0
    raw = specs.get("fleeter")
    if isinstance(raw, bool):
        return 0
    if isinstance(raw, float) and (not math.isfinite(raw) or not raw.is_integer()):
        return 0
    tier = safe_int(raw, 0)
    return tier if 0 <= tier <= 4 else 0


def fleeter_engine_level_bonus(specs: Mapping[str, object] | None, *, is_recycler: bool = False) -> float:
    """Return effective Fleeter engine level bonus (`+1..+4`; halved `+0.5..+2.0` for Recyclers)."""
    bonus = float(_FLEETER_ENGINE_BONUS[fleeter_tier_from_specs(specs)])
    return 0.5 * bonus if is_recycler else bonus


def fleeter_inactive_speed_multiplier(specs: Mapping[str, object] | None) -> float:
    """Return Fleeter flight-speed multiplier against inactive targets (`1.00..1.30`)."""
    return _FLEETER_INACTIVE_SPEED_MULT[fleeter_tier_from_specs(specs)]


def fleeter_fuel_multiplier(specs: Mapping[str, object] | None) -> float:
    """Return Fleeter fuel-consumption multiplier (`1.00`, `0.90`, `0.85`, `0.75`, `0.50`)."""
    return _FLEETER_FUEL_MULT[fleeter_tier_from_specs(specs)]


def _build_ship_speed_spec() -> dict[str, tuple[float, str | None]]:
    table: dict[str, tuple[float, str | None]] = {}
    for slug, info in SHIPS.items():
        stats = info.get("stats") if isinstance(info, Mapping) else None
        if not isinstance(stats, Mapping):
            continue
        base_speed = float(max(0, safe_int(stats.get("speed", 0), 0)))
        eng_name = str(stats.get("engine") or "").strip().lower()
        table[slug] = (base_speed, ENGINE_RESEARCH_BY_NAME.get(eng_name))
    for key, slug in SHIP_SLUG_BY_KEY.items():
        if slug in table:
            table[key] = table[slug]
    return table


_SHIP_SPEED_SPEC: dict[str, tuple[float, str | None]] = _build_ship_speed_spec()


def ship_effective_speed(
    ship_key: object,
    researches: Mapping[str, object] | None = None,
    *,
    specs: Mapping[str, object] | None = None,
    is_inactive: bool = False,
) -> float:
    """Return effective SpaceInvasion ship speed including research engines and optional Fleeter bonuses."""
    spec = _SHIP_SPEED_SPEC.get(ship_key) if type(ship_key) is str else None
    if spec is not None:
        base_speed, r_key = spec
        if base_speed <= 0.0:
            return 0.0
        eng_lvl = 0
        if r_key and isinstance(researches, Mapping):
            raw_lvl = researches.get(r_key, 0)
            lvl = raw_lvl if type(raw_lvl) is int else safe_int(raw_lvl, 0)
            eng_lvl = 10_000 if lvl > 10_000 else (0 if lvl < 0 else lvl)
        is_rec = ship_key in ("s11", "recycler")
        eff_eng = float(eng_lvl) + (fleeter_engine_level_bonus(specs, is_recycler=is_rec) if (r_key and specs) else 0.0)
        spd = base_speed * (1.0 + 0.10 * eff_eng)
        if is_inactive and specs:
            spd *= fleeter_inactive_speed_multiplier(specs)
        return spd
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
    is_rec = key_s in ("s11", "recycler") or slug == "recycler"
    eff_eng = float(eng_lvl) + (fleeter_engine_level_bonus(specs, is_recycler=is_rec) if (r_key and specs) else 0.0)
    spd = base_speed * (1.0 + 0.10 * eff_eng)
    if is_inactive and specs:
        spd *= fleeter_inactive_speed_multiplier(specs)
    return spd


def fleet_effective_speed(
    ships: Mapping[str, int],
    researches: Mapping[str, object] | None = None,
    *,
    specs: Mapping[str, object] | None = None,
    is_inactive: bool = False,
) -> float:
    """Return the slowest mobile ship's effective speed in a multi-ship fleet."""
    if not isinstance(ships, Mapping):
        return 0.0
    slowest: float | None = None
    for key, count in ships.items():
        if (count if type(count) is int else safe_int(count, 0)) <= 0:
            continue
        key_s = key if type(key) is str else safe_key(key)
        if key_s in ("s9", "solar-cells"):
            continue
        spd = ship_effective_speed(key_s, researches, specs=specs, is_inactive=is_inactive)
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
    specs: Mapping[str, object] | None = None,
    is_inactive: bool = False,
) -> float:
    """Estimate a fleet's flight time in seconds (round trip by default) with the measured law."""
    speed = fleet_effective_speed(ships, researches, specs=specs, is_inactive=is_inactive)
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
    "fleeter_engine_level_bonus",
    "fleeter_fuel_multiplier",
    "fleeter_inactive_speed_multiplier",
    "fleeter_tier_from_specs",
    "ship_effective_speed",
]
