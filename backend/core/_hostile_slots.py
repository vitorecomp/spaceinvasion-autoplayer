"""Leaf helpers for in-flight starbase counting and permanent hub escape-slot reservation."""

from __future__ import annotations

from collections.abc import Mapping

from backend.core._inflight import count_in_flight_ships_by_planet
from backend.core._model_types import GameState, PlanetState
from backend.core.coercion import coerce_int

_STARBASE_KEY: str = "s16"


def _s16_docked(planet: PlanetState | None) -> int:
    if planet is None:
        return 0
    return max(0, coerce_int((planet.ships or {}).get(_STARBASE_KEY, 0), 0))


def count_in_flight_starbases(state: GameState | None) -> int:
    """Return total friendly Imperial starbases (``s16``) currently in flight across the empire."""
    if state is None or not getattr(state, "active_queues", ()):
        return 0
    raw = count_in_flight_ships_by_planet(state).get("empire_in_flight")
    if not isinstance(raw, Mapping):
        return 0
    return max(0, coerce_int(raw.get(_STARBASE_KEY, 0), 0))


def resolve_hub_planet_id(state: GameState) -> int | None:
    """Return preferred starbase hub planet ID (highest Research lab, else most docked ``s16``)."""
    planets = list(state.planets or ())
    if not planets:
        return None
    normal = [p for p in planets if str(p.planet_type or "").lower() not in ("raid", "asteroid")]
    candidates = normal or planets
    best = max(
        candidates,
        key=lambda p: (max(0, coerce_int(p.building_level(8), 0)), _s16_docked(p), -int(p.planet_id)),
    )
    return int(best.planet_id)


def hub_has_permanent_escape_reserve(
    state: GameState | None,
    planet: PlanetState | None,
    *,
    physical_slots: int | None = None,
) -> bool:
    """Return True when ``planet`` is the starbase hub and keeps 1 slot permanently reserved for P0 escape."""
    if state is None or planet is None:
        return False
    if physical_slots is not None and int(physical_slots) < 2:
        return False
    hub_id = resolve_hub_planet_id(state)
    if hub_id is None or int(planet.planet_id) != hub_id:
        return False
    return any(_s16_docked(p) > 0 for p in state.planets) or count_in_flight_starbases(state) > 0


__all__ = [
    "count_in_flight_starbases",
    "hub_has_permanent_escape_reserve",
    "resolve_hub_planet_id",
]
