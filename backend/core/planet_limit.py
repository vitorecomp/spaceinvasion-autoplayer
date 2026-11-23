"""Shared planet-limit resolution, refusal-cap helpers, and settled-colony checks."""

from __future__ import annotations

from collections.abc import Mapping
import time
from typing import TYPE_CHECKING

from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.model import GameState, PlanetState, is_undersized_fresh_colony, normalize_planet_type

if TYPE_CHECKING:
    from backend.core.config import StrategyConfig

COLONY_REFUSAL_CAP_TTL_S: float = 7.0 * 86400.0
COLONY_REFUSAL_GRACE_S: float = 600.0
DEFAULT_MAX_PLANETS: int = 11


def _opt_pos_int(raw: object) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    val = max(0, coerce_int(raw, 0))
    return val if val >= 1 else None


def active_refusal_cap(
    refusal_cap: Mapping[str, object] | int | None,
    *,
    now_ts: float | None = None,
) -> int | None:
    """Return active 7-day refusal cap (integer >= 1) or None when absent/expired."""
    if refusal_cap is None or isinstance(refusal_cap, bool):
        return None
    if isinstance(refusal_cap, int):
        return refusal_cap if refusal_cap >= 1 else None
    if not isinstance(refusal_cap, Mapping):
        return None
    cap_val = _opt_pos_int(refusal_cap.get("cap_planets"))
    if cap_val is None:
        return None
    eff_now = float(now_ts) if now_ts is not None else time.time()
    exp_ts = coerce_finite_float(refusal_cap.get("cap_expires_ts"), 0.0)
    if exp_ts <= 0.0 or eff_now >= exp_ts:
        return None
    return cap_val


def resolve_effective_max_planets(
    cfg: StrategyConfig,
    *,
    universe_status: Mapping[str, object] | None = None,
    refusal_cap: Mapping[str, object] | int | None = None,
    now_ts: float | None = None,
) -> int:
    """Return effective max normal planets (universe limit or setting fallback, capped on refusals)."""
    setting_max = max(1, coerce_int(cfg.max_planets, DEFAULT_MAX_PLANETS))
    if not bool(cfg.planet_limit_from_universe):
        return setting_max
    uni_limit = _opt_pos_int(universe_status.get("planet_limit")) if isinstance(universe_status, Mapping) else None
    base_limit = uni_limit if uni_limit is not None else setting_max
    cap_val = active_refusal_cap(refusal_cap, now_ts=now_ts)
    if cap_val is not None:
        return max(1, min(base_limit, cap_val))
    return max(1, base_limit)


def count_normal_planets_owned(state: GameState | None) -> int:
    """Count currently owned normal planets (excluding asteroids and in-flight colony ships)."""
    if state is None:
        return 0
    return sum(1 for p in state.planets if normalize_planet_type(p) == "normal")


def owned_normal_planet_ids(state: GameState | None) -> set[int]:
    """Return IDs of currently owned normal planets."""
    if state is None:
        return set()
    return {int(p.planet_id) for p in state.planets if int(p.planet_id) > 0 and normalize_planet_type(p) == "normal"}


def is_settled_normal_planet(planet: PlanetState, state: GameState | None, cfg: StrategyConfig) -> bool:
    """Return True when `planet` is an owned normal planet not marked as an undersized fresh colony."""
    if normalize_planet_type(planet) != "normal" or int(planet.planet_id) <= 0:
        return False
    min_fields = max(50, coerce_int(cfg.min_colony_fields, 300))
    return not is_undersized_fresh_colony(planet, state, min_fields)


def settled_normal_planet_ids(state: GameState | None, cfg: StrategyConfig) -> set[int]:
    """Return IDs of owned normal planets excluding undersized fresh colonies pending abandon."""
    if state is None:
        return set()
    return {int(p.planet_id) for p in state.planets if is_settled_normal_planet(p, state, cfg)}
