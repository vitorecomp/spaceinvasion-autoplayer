"""Pure SpaceInvasion Classic account-specialization effects on raid loot and Spacia attacks."""

from __future__ import annotations

from collections.abc import Mapping
import math

from backend.core.coercion import coerce_int
from backend.core.flight_math import (
    fleeter_engine_level_bonus,
    fleeter_fuel_multiplier,
    fleeter_inactive_speed_multiplier,
    fleeter_tier_from_specs,
)

BASE_PLUNDER_PERCENT: int = 50
_FLEETER_PLUNDER_PERCENT: tuple[int, ...] = (50, 53, 57, 65, 70)
_FLEETER_RAID_COLONY_ALLOWANCE: tuple[int, ...] = (0, 1, 2, 3, 3)

BASE_ACTIVE_ATTACKS_24H: int = 3
BASE_SPACIA_ATTACKS_24H: int = 3
_FLEETER_SPACIA_BONUS: tuple[int, ...] = (0, 0, 1, 1, 2)
_RESEARCHER_SPACIA_BONUS: tuple[int, ...] = (0, 0, 0, 0, 1)


def _strict_spec_tier(specs: Mapping[str, object] | None, key: str) -> int | None:
    """Return an explicit tier in ``0..4`` from ``specs[key]``, or ``None`` when missing/invalid."""
    if not isinstance(specs, Mapping) or key not in specs:
        return None
    raw = specs.get(key)
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        tier = raw
    elif isinstance(raw, float):
        if not math.isfinite(raw) or not raw.is_integer():
            return None
        tier = int(raw)
    elif isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned or not cleaned.isascii() or not cleaned.isdigit():
            return None
        tier = int(cleaned)
    else:
        return None
    return tier if 0 <= tier <= 4 else None


def _spec_tier(specs: Mapping[str, object] | None, key: str) -> int:
    if not isinstance(specs, Mapping):
        return 0
    raw = specs.get(key)
    if isinstance(raw, float) and (not math.isfinite(raw) or not raw.is_integer()):
        return 0
    tier = coerce_int(raw, 0)
    return tier if 0 <= tier <= 4 else 0


def plunder_percent_for_specs(specs: Mapping[str, object] | None) -> int:
    """Return the integer percent of a target's stock stolen on a winning raid."""
    return _FLEETER_PLUNDER_PERCENT[_spec_tier(specs, "fleeter")]


def spacia_attack_limit_for_specs(specs: Mapping[str, object] | None) -> int:
    """Return the 24-hour attack cap per Spacia planet for an account's specialization."""
    fleeter = _spec_tier(specs, "fleeter")
    researcher = _spec_tier(specs, "researcher")
    return BASE_SPACIA_ATTACKS_24H + _FLEETER_SPACIA_BONUS[fleeter] + _RESEARCHER_SPACIA_BONUS[researcher]


def raid_colony_allowance_for_specs(specs: Mapping[str, object] | None) -> int | None:
    """Return free raid-colony cap for Fleeter tier (`0/1/2/3/3` for T0..T4), or `None` if unknown."""
    fleeter = _strict_spec_tier(specs, "fleeter")
    return None if fleeter is None else _FLEETER_RAID_COLONY_ALLOWANCE[fleeter]


def raid_colony_allowance_from_internal_specs(spec_meta: Mapping[str, object] | None) -> int | None:
    """Return raid-colony allowance from persisted `internalSpecs` metadata, or `None` if never read."""
    if not isinstance(spec_meta, Mapping):
        return None
    raw_ts = spec_meta.get("last_read_ts")
    if (
        raw_ts is None
        or isinstance(raw_ts, bool)
        or not isinstance(raw_ts, (int, float))
        or not math.isfinite(float(raw_ts))
        or float(raw_ts) <= 0.0
    ):
        return None
    raw_tiers = spec_meta.get("tiers")
    return raid_colony_allowance_for_specs(raw_tiers if isinstance(raw_tiers, Mapping) else None)


__all__ = [
    "BASE_ACTIVE_ATTACKS_24H",
    "BASE_PLUNDER_PERCENT",
    "BASE_SPACIA_ATTACKS_24H",
    "fleeter_engine_level_bonus",
    "fleeter_fuel_multiplier",
    "fleeter_inactive_speed_multiplier",
    "fleeter_tier_from_specs",
    "plunder_percent_for_specs",
    "raid_colony_allowance_for_specs",
    "raid_colony_allowance_from_internal_specs",
    "spacia_attack_limit_for_specs",
]
