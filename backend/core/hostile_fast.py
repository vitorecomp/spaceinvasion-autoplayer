"""Fast hostile-attack detection and urgent escape classification helpers (`escape-fast`)."""

from __future__ import annotations

from collections.abc import Iterator
import contextlib
from contextvars import ContextVar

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


_P0_ESCAPE_FAST_ACTIVE: ContextVar[bool] = ContextVar("si_p0_escape_fast_active", default=False)
_P0_ESCAPE_WARM_SESSION: ContextVar[bool] = ContextVar("si_p0_escape_warm_session", default=False)


def is_p0_escape_action(action: object) -> bool:
    """Return True only for urgent non-standing, non-tutorial P0 `ESCAPE_FLIGHT` actions."""
    if action is None:
        return False
    kind = str(getattr(action, "kind", "") or "").strip().upper()
    priority = str(getattr(action, "priority", "") or "").strip().upper()
    if kind != "ESCAPE_FLIGHT" or priority != "P0":
        return False
    reason = str(getattr(action, "reason", "") or "")
    return not is_standing_save_reason(reason) and "tutorial" not in reason.lower()


def is_p0_escape_fast_active() -> bool:
    """Return True when executing inside a live P0 hostile-escape fast-path scope."""
    return bool(_P0_ESCAPE_FAST_ACTIVE.get())


def is_p0_warm_session_active() -> bool:
    """Return True when the active P0 fast-path scope was signaled as a warm game shell."""
    return bool(_P0_ESCAPE_FAST_ACTIVE.get() and _P0_ESCAPE_WARM_SESSION.get())


@contextlib.contextmanager
def p0_escape_fast_scope(active: bool = True, *, warm_session: bool | None = None) -> Iterator[None]:
    """Scope fast-path execution flags for P0 hostile escapes without mutating global config."""
    eff_active = bool(active)
    if eff_active:
        eff_warm = bool(
            _P0_ESCAPE_WARM_SESSION.get() if warm_session is None else (warm_session or _P0_ESCAPE_WARM_SESSION.get())
        )
    else:
        eff_warm = False
    tok_fast = _P0_ESCAPE_FAST_ACTIVE.set(eff_active)
    tok_warm = _P0_ESCAPE_WARM_SESSION.set(eff_warm)
    try:
        yield
    finally:
        _P0_ESCAPE_WARM_SESSION.reset(tok_warm)
        _P0_ESCAPE_FAST_ACTIVE.reset(tok_fast)


__all__ = [
    "has_active_hostile_attack",
    "has_docked_hostile_escape_target",
    "is_p0_escape_action",
    "is_p0_escape_fast_active",
    "is_p0_warm_session_active",
    "is_urgent_hostile_escape_command",
    "p0_escape_fast_scope",
    "planet_has_non_satellite_ships",
]
