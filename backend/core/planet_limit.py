"""Shared planet-limit resolution, refusal-cap helpers, and settled-colony checks."""

from __future__ import annotations

from collections.abc import Mapping
import time
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.model import GameState, PlanetState, is_undersized_fresh_colony, normalize_planet_type
from backend.core.universe_profile import resolve_universe_profile

if TYPE_CHECKING:
    from backend.core.config import StrategyConfig

COLONY_REFUSAL_CAP_TTL_S: float = 7.0 * 86400.0
COLONY_REFUSAL_GRACE_S: float = 600.0
DEFAULT_MAX_PLANETS: int = 11
PROGRAM_PHASE_LATCH_META_KEY: str = "program_phase_latched"


@runtime_checkable
class PlanetLimitConfigLike(Protocol):
    """Minimal structural config interface for effective planet-limit checks."""

    @property
    def max_planets(self) -> int: ...

    @property
    def planet_limit_from_universe(self) -> bool: ...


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
    cfg: object | None,
    *,
    universe_status: Mapping[str, object] | None = None,
    refusal_cap: Mapping[str, object] | int | None = None,
    now_ts: float | None = None,
) -> int:
    """Return effective max normal planets (universe limit or setting fallback, capped on refusals)."""
    profile_default = resolve_universe_profile(universe_status=universe_status).max_planets_default
    raw_max = getattr(cfg, "max_planets", None) if cfg is not None else None
    setting_max = max(1, coerce_int(raw_max, profile_default)) if raw_max is not None else profile_default
    raw_from_uni = getattr(cfg, "planet_limit_from_universe", True) if cfg is not None else True
    if not bool(raw_from_uni):
        return setting_max
    uni_limit = _opt_pos_int(universe_status.get("planet_limit")) if isinstance(universe_status, Mapping) else None
    if uni_limit is not None:
        base_limit = uni_limit
    elif setting_max == DEFAULT_MAX_PLANETS and profile_default != DEFAULT_MAX_PLANETS:
        base_limit = profile_default
    else:
        base_limit = setting_max
    cap_val = active_refusal_cap(refusal_cap, now_ts=now_ts)
    if cap_val is not None:
        return max(1, min(base_limit, cap_val))
    return max(1, base_limit)


def effective_max_planets_from_state(
    state: object,
    cfg: object | None = None,
    *,
    now_ts: float | None = None,
) -> int:
    """Resolve effective planet limit from `state.raid_stats` (when attached) and `cfg`."""
    raw_rs = getattr(state, "raid_stats", None)
    rs_map: Mapping[str, object] = raw_rs if isinstance(raw_rs, Mapping) else {}
    raw_uni = rs_map.get("universe_status")
    raw_cap = rs_map.get("refusal_cap")
    return resolve_effective_max_planets(
        cfg,
        universe_status=raw_uni if isinstance(raw_uni, Mapping) else None,
        refusal_cap=raw_cap if isinstance(raw_cap, (Mapping, int)) and not isinstance(raw_cap, bool) else None,
        now_ts=now_ts,
    )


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


def program_gate_planet_limit(
    state: object,
    cfg: object | None = None,
    *,
    now_ts: float | None = None,
) -> int:
    """Return `min(cfg.max_planets, resolve_effective_max_planets(...))` for program unlock gates."""
    raw_max = getattr(cfg, "max_planets", DEFAULT_MAX_PLANETS) if cfg is not None else DEFAULT_MAX_PLANETS
    setting_max = max(1, coerce_int(raw_max, DEFAULT_MAX_PLANETS))
    eff_limit = effective_max_planets_from_state(state, cfg, now_ts=now_ts)
    return max(1, min(setting_max, eff_limit))


def is_program_phase_latched_in_state(state: object) -> bool:
    """Return True when persisted `program_phase_latched` flag is attached to `state.raid_stats`."""
    raw_rs = getattr(state, "raid_stats", None)
    return isinstance(raw_rs, Mapping) and bool(raw_rs.get(PROGRAM_PHASE_LATCH_META_KEY))


def should_latch_program_phase(
    state: object,
    cfg: object | None = None,
    *,
    now_ts: float | None = None,
) -> bool:
    """Return True when program phase is already latched or owned normal planets meet `program_gate_planet_limit`."""
    if state is None:
        return False
    if is_program_phase_latched_in_state(state):
        return True
    raw_planets = getattr(state, "planets", ()) or ()
    owned = sum(1 for p in raw_planets if normalize_planet_type(p) == "normal")
    return owned >= program_gate_planet_limit(state, cfg, now_ts=now_ts)
