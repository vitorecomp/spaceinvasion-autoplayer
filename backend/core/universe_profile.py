"""Canonical SpaceInvasion universe rules profile (RETRO defaults, HTML + instance env overrides)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import math

from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.coords import register_universe_bounds_resolver
from backend.core.env import get_process_env

_VALID_BASH_MODES = frozenset({"standard", "attack_zone_only"})
_VALID_ALIEN_MODES = frozenset({"waves", "boss_off"})


def _parse_bool(raw: object, default: bool) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int) and raw in (0, 1):
        return bool(raw)
    if isinstance(raw, str):
        low = raw.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
    return default


def _clamp_pos_int(raw: object, default: int, *, hi: int) -> int:
    val = coerce_int(raw, default)
    if val < 1:
        val = default
    return max(1, min(hi, val))


def _clamp_nonneg_int(raw: object, default: int, *, hi: int) -> int:
    val = coerce_int(raw, default)
    if val < 0:
        return default
    return max(0, min(hi, val))


def _clamp_pos_float(raw: object, default: float, *, lo: float) -> float:
    val = coerce_finite_float(raw, default)
    if not math.isfinite(val) or val < lo:
        return default
    return float(val)


def _clamp_nonneg_float(raw: object, default: float) -> float:
    val = coerce_finite_float(raw, default)
    if not math.isfinite(val) or val < 0.0:
        return default
    return float(val)


def _norm_mode(raw: object, valid: frozenset[str], default: str) -> str:
    if raw is None:
        return default
    txt = str(raw).strip().lower()
    return txt if txt in valid else default


@dataclass(frozen=True, slots=True)
class UniverseProfile:
    """Rules differing across SpaceInvasion universes; defaults match RETRO exactly."""

    max_galaxies: int = 14
    systems_per_galaxy: int = 400
    max_slots: int = 16
    universe_speed: float = 1.0
    fleet_speed_factor: float = 1.0
    min_flight_seconds: float = 0.0
    min_attack_flight_seconds: float = 0.0
    max_planets_default: int = 11
    max_colonies_per_system: int = 0
    bash_rule_mode: str = "standard"
    merchant_permanent: bool = False
    alien_mode: str = "waves"
    build_batch_depth: int = 1

    def __post_init__(self) -> None:
        object.__setattr__(self, "max_galaxies", _clamp_pos_int(self.max_galaxies, 14, hi=50))
        object.__setattr__(self, "systems_per_galaxy", _clamp_pos_int(self.systems_per_galaxy, 400, hi=1000))
        object.__setattr__(self, "max_slots", _clamp_pos_int(self.max_slots, 16, hi=30))
        object.__setattr__(self, "universe_speed", _clamp_pos_float(self.universe_speed, 1.0, lo=0.1))
        object.__setattr__(self, "fleet_speed_factor", _clamp_pos_float(self.fleet_speed_factor, 1.0, lo=0.01))
        object.__setattr__(self, "min_flight_seconds", _clamp_nonneg_float(self.min_flight_seconds, 0.0))
        object.__setattr__(self, "min_attack_flight_seconds", _clamp_nonneg_float(self.min_attack_flight_seconds, 0.0))
        object.__setattr__(self, "max_planets_default", _clamp_pos_int(self.max_planets_default, 11, hi=100))
        object.__setattr__(self, "max_colonies_per_system", _clamp_nonneg_int(self.max_colonies_per_system, 0, hi=30))
        object.__setattr__(self, "bash_rule_mode", _norm_mode(self.bash_rule_mode, _VALID_BASH_MODES, "standard"))
        object.__setattr__(self, "merchant_permanent", bool(self.merchant_permanent))
        object.__setattr__(self, "alien_mode", _norm_mode(self.alien_mode, _VALID_ALIEN_MODES, "waves"))
        object.__setattr__(self, "build_batch_depth", _clamp_pos_int(self.build_batch_depth, 1, hi=10))


RETRO_UNIVERSE_PROFILE = UniverseProfile()

SPEED_UNIVERSE_PROFILE = UniverseProfile(
    max_galaxies=1,
    systems_per_galaxy=200,
    max_slots=16,
    universe_speed=400.0,
    fleet_speed_factor=100.0,
    min_flight_seconds=180.0,
    min_attack_flight_seconds=300.0,
    max_planets_default=10,
    max_colonies_per_system=3,
    bash_rule_mode="attack_zone_only",
    merchant_permanent=True,
    alien_mode="boss_off",
    build_batch_depth=5,
)


def _read_int_override(raw: Mapping[str, object], key: str, current: int, lo: int, hi: int) -> int:
    if key in raw and raw[key] is not None and str(raw[key]).strip() != "":
        val = coerce_int(raw[key], -1)
        if lo <= val <= hi:
            return val
    return current


def _read_float_override(raw: Mapping[str, object], key: str, current: float, lo: float) -> float:
    if key in raw and raw[key] is not None and str(raw[key]).strip() != "":
        val = coerce_finite_float(raw[key], -1.0)
        if math.isfinite(val) and val >= lo:
            return float(val)
    return current


def _apply_mapping_overrides(base: UniverseProfile, raw: Mapping[str, object]) -> UniverseProfile:
    max_galaxies = _read_int_override(raw, "max_galaxies", base.max_galaxies, 1, 50)
    systems_per_galaxy = _read_int_override(raw, "systems_per_galaxy", base.systems_per_galaxy, 1, 1000)
    max_slots = _read_int_override(raw, "max_slots", base.max_slots, 1, 30)
    max_planets_default = _read_int_override(raw, "max_planets_default", base.max_planets_default, 1, 100)
    max_colonies_per_system = _read_int_override(raw, "max_colonies_per_system", base.max_colonies_per_system, 0, 30)
    build_batch_depth = _read_int_override(raw, "build_batch_depth", base.build_batch_depth, 1, 10)
    universe_speed = _read_float_override(raw, "universe_speed", base.universe_speed, 0.1)
    fleet_speed_factor = _read_float_override(raw, "fleet_speed_factor", base.fleet_speed_factor, 0.01)
    min_flight_seconds = _read_float_override(raw, "min_flight_seconds", base.min_flight_seconds, 0.0)
    min_attack_flight_seconds = _read_float_override(
        raw, "min_attack_flight_seconds", base.min_attack_flight_seconds, 0.0
    )
    bash_rule_mode = base.bash_rule_mode
    if raw.get("bash_rule_mode") is not None:
        cand_b = str(raw["bash_rule_mode"]).strip().lower()
        if cand_b in _VALID_BASH_MODES:
            bash_rule_mode = cand_b
    alien_mode = base.alien_mode
    if raw.get("alien_mode") is not None:
        cand_a = str(raw["alien_mode"]).strip().lower()
        if cand_a in _VALID_ALIEN_MODES:
            alien_mode = cand_a
    merchant_permanent = base.merchant_permanent
    if raw.get("merchant_permanent") is not None and str(raw["merchant_permanent"]).strip() != "":
        merchant_permanent = _parse_bool(raw["merchant_permanent"], base.merchant_permanent)
    return UniverseProfile(
        max_galaxies=max_galaxies,
        systems_per_galaxy=systems_per_galaxy,
        max_slots=max_slots,
        universe_speed=universe_speed,
        fleet_speed_factor=fleet_speed_factor,
        min_flight_seconds=min_flight_seconds,
        min_attack_flight_seconds=min_attack_flight_seconds,
        max_planets_default=max_planets_default,
        max_colonies_per_system=max_colonies_per_system,
        bash_rule_mode=bash_rule_mode,
        merchant_permanent=merchant_permanent,
        alien_mode=alien_mode,
        build_batch_depth=build_batch_depth,
    )


def _env_mapping(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return get_process_env() if env is None else env


def _extract_html_profile_updates(
    state: object | None,
    universe_status: Mapping[str, object] | None,
    meta: Mapping[str, object] | None,
) -> dict[str, object]:
    html_updates: dict[str, object] = {}
    for src in (meta, getattr(state, "raid_stats", None) if state is not None else None):
        if isinstance(src, Mapping):
            if src.get("universe_max_galaxies") is not None:
                html_updates["max_galaxies"] = src.get("universe_max_galaxies")
            if src.get("universe_systems_per_galaxy") is not None:
                html_updates["systems_per_galaxy"] = src.get("universe_systems_per_galaxy")
    rs = getattr(state, "raid_stats", None) if state is not None else None
    uni = (
        universe_status
        if isinstance(universe_status, Mapping)
        else (rs.get("universe_status") if isinstance(rs, Mapping) else None)
    )
    if isinstance(uni, Mapping):
        for key in ("max_galaxies", "systems_per_galaxy", "fleet_speed_factor"):
            if uni.get(key) is not None:
                html_updates[key] = uni.get(key)
        if uni.get("universe_speed") is not None:
            html_updates["universe_speed"] = uni.get("universe_speed")
        elif uni.get("speedup_factor") is not None:
            html_updates["universe_speed"] = uni.get("speedup_factor")
        if uni.get("planet_limit") is not None:
            html_updates["max_planets_default"] = uni.get("planet_limit")
    if state is not None:
        sp = coerce_finite_float(getattr(state, "speedup_factor", None), 0.0)
        if math.isfinite(sp) and sp > 0.0:
            html_updates["universe_speed"] = sp
    return html_updates


def resolve_universe_profile(
    *,
    state: object | None = None,
    universe_status: Mapping[str, object] | None = None,
    meta: Mapping[str, object] | None = None,
    env: Mapping[str, str] | None = None,
    profile: UniverseProfile | None = None,
    max_galaxies: int | None = None,
    systems_per_galaxy: int | None = None,
    max_slots: int | None = None,
    universe_speed: float | None = None,
    fleet_speed_factor: float | None = None,
    min_flight_seconds: float | None = None,
    min_attack_flight_seconds: float | None = None,
    max_planets_default: int | None = None,
    max_colonies_per_system: int | None = None,
    bash_rule_mode: str | None = None,
    merchant_permanent: bool | None = None,
    alien_mode: str | None = None,
    build_batch_depth: int | None = None,
) -> UniverseProfile:
    """Resolve active `UniverseProfile` from preset/env, parsed HTML/state/meta, and explicit overrides."""
    explicit_batch_env = profile is not None
    if profile is not None:
        base = profile
    else:
        env_map = _env_mapping(env)
        explicit_batch_env = bool(str(env_map.get("SPACEINVASION_BUILD_BATCH_DEPTH") or "").strip())
        preset = str(env_map.get("SPACEINVASION_UNIVERSE_PROFILE") or "").strip().lower()
        base = SPEED_UNIVERSE_PROFILE if preset == "speed" else RETRO_UNIVERSE_PROFILE
        env_updates = {
            "max_galaxies": env_map.get("SPACEINVASION_MAX_GALAXIES"),
            "systems_per_galaxy": env_map.get("SPACEINVASION_SYSTEMS_PER_GALAXY"),
            "max_slots": env_map.get("SPACEINVASION_MAX_SLOTS"),
            "universe_speed": env_map.get("SPACEINVASION_UNIVERSE_SPEED"),
            "fleet_speed_factor": env_map.get("SPACEINVASION_FLEET_SPEED_FACTOR"),
            "min_flight_seconds": env_map.get("SPACEINVASION_MIN_FLIGHT_SECONDS"),
            "min_attack_flight_seconds": env_map.get("SPACEINVASION_MIN_ATTACK_FLIGHT_SECONDS"),
            "max_planets_default": env_map.get("SPACEINVASION_MAX_PLANETS_DEFAULT"),
            "max_colonies_per_system": env_map.get("SPACEINVASION_MAX_COLONIES_PER_SYSTEM"),
            "bash_rule_mode": env_map.get("SPACEINVASION_BASH_RULE_MODE"),
            "merchant_permanent": env_map.get("SPACEINVASION_MERCHANT_PERMANENT"),
            "alien_mode": env_map.get("SPACEINVASION_ALIEN_MODE"),
            "build_batch_depth": env_map.get("SPACEINVASION_BUILD_BATCH_DEPTH"),
        }
        base = _apply_mapping_overrides(base, env_updates)

    html_updates = _extract_html_profile_updates(state, universe_status, meta)
    if html_updates:
        base = _apply_mapping_overrides(base, html_updates)
    if (
        not explicit_batch_env
        and (base.fleet_speed_factor > 1.0 or base.universe_speed >= 100.0)
        and base.build_batch_depth == 1
    ):
        base = _apply_mapping_overrides(base, {"build_batch_depth": SPEED_UNIVERSE_PROFILE.build_batch_depth})

    explicit = {
        "max_galaxies": max_galaxies,
        "systems_per_galaxy": systems_per_galaxy,
        "max_slots": max_slots,
        "universe_speed": universe_speed,
        "fleet_speed_factor": fleet_speed_factor,
        "min_flight_seconds": min_flight_seconds,
        "min_attack_flight_seconds": min_attack_flight_seconds,
        "max_planets_default": max_planets_default,
        "max_colonies_per_system": max_colonies_per_system,
        "bash_rule_mode": bash_rule_mode,
        "merchant_permanent": merchant_permanent,
        "alien_mode": alien_mode,
        "build_batch_depth": build_batch_depth,
    }
    return _apply_mapping_overrides(base, {k: v for k, v in explicit.items() if v is not None})


def is_speed_universe_profile(profile: UniverseProfile | None = None, *, state: object | None = None) -> bool:
    """Return True when high-speed universe pacing rules apply (never True on RETRO 1x..50x)."""
    prof = profile if profile is not None else resolve_universe_profile(state=state)
    return prof.build_batch_depth > 1 or prof.fleet_speed_factor > 1.0 or prof.universe_speed >= 100.0


def effective_flight_seconds_scale(profile: UniverseProfile | None = None) -> float:
    """Return `1000.0 / fleet_speed_factor` flight duration scale."""
    prof = profile if profile is not None else resolve_universe_profile()
    return 1000.0 / max(0.01, float(prof.fleet_speed_factor))


def min_flight_seconds_for_mission(mission: object, profile: UniverseProfile | None = None) -> float:
    """Return minimum one-way flight seconds for `mission` (`min_attack_flight_seconds` on ATTACK)."""
    prof = profile if profile is not None else resolve_universe_profile()
    m_up = str(mission or "").strip().upper()
    if m_up == "ATTACK":
        return float(prof.min_attack_flight_seconds)
    return float(prof.min_flight_seconds)


def _universe_bounds_for_coords() -> tuple[int, int]:
    prof = resolve_universe_profile()
    return prof.max_galaxies, prof.systems_per_galaxy


register_universe_bounds_resolver(_universe_bounds_for_coords)


__all__ = [
    "RETRO_UNIVERSE_PROFILE",
    "SPEED_UNIVERSE_PROFILE",
    "UniverseProfile",
    "effective_flight_seconds_scale",
    "is_speed_universe_profile",
    "min_flight_seconds_for_mission",
    "resolve_universe_profile",
]
