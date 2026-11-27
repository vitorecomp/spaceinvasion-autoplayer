"""Fast hostile-attack detection and urgent escape classification helpers (`escape-fast`)."""

from __future__ import annotations

from backend.core._model_types import GameState, PlanetState
from backend.core.coercion import coerce_int
from backend.core.hostile_alerts import (
    effective_now_ts,
    is_attack_alert_active,
    resolve_alert_target_planets,
    resolve_starbase_hub_planet_id,
)
from backend.core.standing_save import is_standing_save_reason


def planet_has_non_satellite_ships(planet: PlanetState | None) -> bool:
    """Return True when ``planet`` has at least one mobile (non-``s9``) ship docked."""
    if planet is None:
        return False
    return any(coerce_int(cnt, 0) > 0 for sk, cnt in (planet.ships or {}).items() if str(sk).strip().lower() != "s9")


def has_active_hostile_attack(state: GameState | None, *, now_ts: float | None = None) -> bool:
    """Return True when ``state.fleet_alerts`` contains any un-arrived hostile attack alert."""
    if state is None or not state.fleet_alerts:
        return False
    eff_now = effective_now_ts(state, now_ts=now_ts)
    return any(is_attack_alert_active(fa, now_ts=eff_now) for fa in state.fleet_alerts)


def has_docked_hostile_escape_target(state: GameState | None, *, now_ts: float | None = None) -> bool:
    """Return True when an active hostile attack threatens any planet holding docked mobile ships."""
    if state is None or not state.fleet_alerts or not state.planets:
        return False
    eff_now = effective_now_ts(state, now_ts=now_ts)
    hub_id = resolve_starbase_hub_planet_id(state)
    for alert in state.fleet_alerts:
        if not is_attack_alert_active(alert, now_ts=eff_now):
            continue
        for planet in resolve_alert_target_planets(state, alert, hub_planet_id=hub_id):
            if planet_has_non_satellite_ships(planet):
                return True
    return False


def is_urgent_hostile_escape_command(
    state: GameState | None,
    planet_id: int | None,
    *,
    reason: object = None,
    now_ts: float | None = None,
) -> bool:
    """Return True when an ``escape_flight`` request targets a planet under active hostile attack."""
    rsn_s = str(reason or "").strip() if isinstance(reason, str) else ""
    if is_standing_save_reason(rsn_s) or "tutorial" in rsn_s.lower():
        return False
    if state is None or not state.fleet_alerts or not state.planets:
        return False
    eff_now = effective_now_ts(state, now_ts=now_ts)
    hub_id = resolve_starbase_hub_planet_id(state)
    target_pid = planet_id if (planet_id is not None and planet_id > 0) else state.active_planet_id
    if target_pid is None or target_pid <= 0:
        return has_docked_hostile_escape_target(state, now_ts=eff_now)
    for alert in state.fleet_alerts:
        if not is_attack_alert_active(alert, now_ts=eff_now):
            continue
        if any(
            p.planet_id == target_pid and planet_has_non_satellite_ships(p)
            for p in resolve_alert_target_planets(state, alert, hub_planet_id=hub_id)
        ):
            return True
    return False


__all__ = [
    "has_active_hostile_attack",
    "has_docked_hostile_escape_target",
    "is_urgent_hostile_escape_command",
    "planet_has_non_satellite_ships",
]
