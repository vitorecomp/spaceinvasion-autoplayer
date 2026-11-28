"""Escape-aware combat garrison ownership helpers for one-way `STATION` decisions."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.combat.flight import normalize_coords
from backend.core._inflight import count_in_flight_ships_by_planet
from backend.core.model import GameState, PlanetState, is_in_flight_fleet_job
from backend.planner.heuristics._common import _safe_strategy_int, _safe_strategy_str


def owned_combat_total(
    state: GameState,
    planet: PlanetState,
    combat_keys: Sequence[str],
    *,
    inflight_info: Mapping[str, object] | None = None,
) -> int:
    """Return docked plus attributed in-flight (escape/return/inbound STATION) combat ships for ``planet``."""
    total = sum(max(0, _safe_strategy_int((planet.ships or {}).get(k, 0), 0)) for k in combat_keys)
    if not combat_keys:
        return total
    info = inflight_info if isinstance(inflight_info, Mapping) else count_in_flight_ships_by_planet(state)
    by_pid = info.get("by_planet_id")
    p_map = by_pid.get(planet.planet_id) if isinstance(by_pid, Mapping) else None
    if isinstance(p_map, Mapping):
        total += sum(max(0, _safe_strategy_int(p_map.get(k, 0), 0)) for k in combat_keys)
    return total


def planet_has_combat_garrison(
    state: GameState,
    planet: PlanetState,
    combat_keys: Sequence[str],
    *,
    inflight_info: Mapping[str, object] | None = None,
) -> bool:
    """Return True when ``planet`` has docked, in-flight escape/returning, or inbound `STATION` combat ships."""
    if not combat_keys:
        return True
    info = inflight_info if isinstance(inflight_info, Mapping) else count_in_flight_ships_by_planet(state)
    if owned_combat_total(state, planet, combat_keys, inflight_info=info) > 0:
        return True
    norm_p = normalize_coords(planet.coords)
    if not norm_p:
        return False
    for q in getattr(state, "active_queues", ()) or ():
        if not is_in_flight_fleet_job(q) or bool(getattr(q, "hostile", False)):
            continue
        name_s = _safe_strategy_str(getattr(q, "name", ""))
        detail_s = _safe_strategy_str(getattr(q, "detail", ""))
        comb = f"{name_s} {detail_s}".lower()
        orig = normalize_coords(_safe_strategy_str(getattr(q, "origin_coords", "")))
        if orig == norm_p and (
            "escape" in comb
            or "fleet save" in comb
            or "↩" in name_s
            or detail_s.strip().lower().startswith("returning")
        ):
            return True
    return False
