"""Pure SpaceInvasion Classic account-specialization effects on raid loot and Spacia attacks."""

from __future__ import annotations

from collections.abc import Mapping
import math

from backend.core.coercion import coerce_int

BASE_PLUNDER_PERCENT: int = 50
_FLEETER_PLUNDER_PERCENT: tuple[int, ...] = (50, 53, 57, 65, 70)

BASE_ACTIVE_ATTACKS_24H: int = 3
BASE_SPACIA_ATTACKS_24H: int = 3
_FLEETER_SPACIA_BONUS: tuple[int, ...] = (0, 0, 1, 1, 2)
_RESEARCHER_SPACIA_BONUS: tuple[int, ...] = (0, 0, 0, 0, 1)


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


__all__ = [
    "BASE_ACTIVE_ATTACKS_24H",
    "BASE_PLUNDER_PERCENT",
    "BASE_SPACIA_ATTACKS_24H",
    "plunder_percent_for_specs",
    "spacia_attack_limit_for_specs",
]
