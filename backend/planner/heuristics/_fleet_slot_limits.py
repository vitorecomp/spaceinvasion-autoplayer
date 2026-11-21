"""Fleet slots per colony: how many fleets a colony may have in flight at once.

The game decides the number and universes differ: some give one slot per Fleet base level, some one
more. The bridge reads it from the fleet page ("Fleet bases (available: N, filled: M)") and hands it
to the planner inside `GameState.raid_stats`. Until a fleet page has been read the planner assumes
level + 1, which is also what the bridge assumes, so the two always count the same.
"""

from __future__ import annotations

from collections.abc import Mapping

from backend.core.model import GameState, PlanetState
from backend.planner.heuristics._common import _safe_strategy_int
from backend.planner.heuristics._types import FLEET_BASE

FLEET_SLOT_LIMITS_KEY: str = "fleet_slot_limits"


def default_fleet_slot_limit(planet: PlanetState) -> int:
    """Slots assumed for a colony whose fleet page has not been read yet: Fleet base level + 1."""
    return 1 + max(0, planet.building_level(FLEET_BASE))


def _limits_in(source: object) -> dict[int, int] | None:
    raw = source.get(FLEET_SLOT_LIMITS_KEY) if isinstance(source, Mapping) else None
    if not isinstance(raw, Mapping):
        return None
    out: dict[int, int] = {}
    for pid_raw, limit_raw in raw.items():
        pid = _safe_strategy_int(pid_raw, 0)
        limit = _safe_strategy_int(limit_raw, -1)
        if pid > 0 and limit >= 0:
            out[pid] = limit
    return out


def fleet_slot_limits(state: GameState, raid_stats: Mapping[str, object] | None = None) -> dict[int, int]:
    """Return the slots per planet id that the game reported (empty until a fleet page was read).

    `raid_stats` is looked at first, then the raid stats attached to `state`.
    """
    found = _limits_in(raid_stats)
    if found is None:
        found = _limits_in(getattr(state, "raid_stats", None))
    return found or {}


def fleet_slot_limit(state: GameState, planet: PlanetState) -> int:
    """Return the fleet slots of `planet`: what the game reported, else Fleet base level + 1."""
    return fleet_slot_limits(state).get(planet.planet_id, default_fleet_slot_limit(planet))


__all__ = [
    "FLEET_SLOT_LIMITS_KEY",
    "default_fleet_slot_limit",
    "fleet_slot_limit",
    "fleet_slot_limits",
]
