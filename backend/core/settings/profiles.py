"""Canonical autonomy profile definitions and pure profile transition helpers (stdlib only)."""

from __future__ import annotations

from collections.abc import Mapping
import math
from types import MappingProxyType

from backend.core.settings.schema import DEFAULT_SHIPYARD_TARGETS

VALID_APPLIABLE_PROFILES: tuple[str, ...] = ("safe", "autonomous", "new_account")

_SAFE_SHIPYARD_TARGETS: Mapping[str, int] = MappingProxyType(dict(DEFAULT_SHIPYARD_TARGETS))
_AUTONOMOUS_SHIPYARD_TARGETS: Mapping[str, int] = MappingProxyType(
    {
        **dict(DEFAULT_SHIPYARD_TARGETS),
        "destroyer": 0,
        "stealth-bomber": 0,
    }
)
_NEW_ACCOUNT_SHIPYARD_TARGETS: Mapping[str, int] = MappingProxyType(
    {
        "small-fighter": 4,
        "small-transport": 4,
        "spy-probe": 4,
        "colony-ship": 1,
        "recycler": 2,
        "transmitter": 0,
        "starcruiser": 0,
        "phoenix": 0,
        "battleship": 0,
        "stealth-bomber": 0,
        "destroyer": 0,
    }
)

SAFE_PROFILE_VALUES: Mapping[str, object] = MappingProxyType(
    {
        "planner_mode": "priority",
        "ai_adaptive_execution": False,
        "allow_colonize": False,
        "allow_galaxy_scan": False,
        "allow_raids": False,
        "allow_transport": False,
        "allow_fleetsave": False,
        "allow_transmitter": False,
        "allow_free_building_upgrades": False,
        "allow_synth_nodes": False,
        "research_urplasma_lab_share": 0.0,
        "merchant_auto": False,
        "spy_reserved_slots_only": False,
        "forbid_planetary_solar": False,
        "max_actions_per_hour": 60,
        "action_batch_interval_seconds": 120,
        "shipyard_targets": _SAFE_SHIPYARD_TARGETS,
        "galaxy_sweep_pages": 100,
        "home_galaxy_block_interval_minutes": 5.0,
        "strategic_sweep_min_interval_minutes": 60,
        "allow_alien_attacks": False,
        "allow_pvp_in_az": False,
        "solar_cells_mode": "off",
        "opening_table_enabled": False,
    }
)

AUTONOMOUS_PROFILE_VALUES: Mapping[str, object] = MappingProxyType(
    {
        "planner_mode": "ai_planner",
        "ai_adaptive_execution": True,
        "allow_colonize": True,
        "allow_galaxy_scan": True,
        "allow_raids": True,
        "allow_transport": True,
        "allow_fleetsave": True,
        "allow_transmitter": True,
        "allow_free_building_upgrades": True,
        "allow_synth_nodes": True,
        "research_urplasma_lab_share": 0.30,
        "merchant_auto": True,
        "spy_reserved_slots_only": True,
        "forbid_planetary_solar": True,
        "max_actions_per_hour": 2000,
        "action_batch_interval_seconds": 60,
        "shipyard_targets": _AUTONOMOUS_SHIPYARD_TARGETS,
        "galaxy_sweep_pages": 20,
        "home_galaxy_block_interval_minutes": 10.0,
        "strategic_sweep_min_interval_minutes": 230,
        "allow_alien_attacks": False,
        "allow_pvp_in_az": False,
        "solar_cells_mode": "off",
        "opening_table_enabled": True,
    }
)

NEW_ACCOUNT_PROFILE_VALUES: Mapping[str, object] = MappingProxyType(
    {
        **dict(AUTONOMOUS_PROFILE_VALUES),
        "research_urplasma_lab_share": 0.0,
        "shipyard_targets": _NEW_ACCOUNT_SHIPYARD_TARGETS,
        "opening_table_enabled": False,
    }
)

# Day-1 tuning defaults overlaid by `apply_profile("new_account")` without forcing custom-flip on other presets.
NEW_ACCOUNT_DAY1_OVERRIDES: Mapping[str, object] = MappingProxyType(
    {
        "payback_window_days": 14.0,
        "account_end_utc": "",
        "transmitter_hold_deadline_utc": "",
        "recycle_hit_price_enabled": False,
        "raid_min_loot_spice_eq": 200.0,
        "recycler_transport_reserve": 0,
        "operator_alert_loss_min_resources": 50_000,
    }
)

AUTONOMY_PROFILES: Mapping[str, Mapping[str, object]] = MappingProxyType(
    {
        "safe": SAFE_PROFILE_VALUES,
        "autonomous": AUTONOMOUS_PROFILE_VALUES,
        "new_account": NEW_ACCOUNT_PROFILE_VALUES,
    }
)

PROFILE_MANAGED_KEYS: tuple[str, ...] = tuple(AUTONOMOUS_PROFILE_VALUES.keys())
_PROFILE_MANAGED_SET: frozenset[str] = frozenset(PROFILE_MANAGED_KEYS)


def _copy_profile_value(val: object) -> object:
    if isinstance(val, Mapping):
        return {str(k): int(v) for k, v in val.items()}
    return val


def profile_values_for(profile: str) -> dict[str, object]:
    """Return a mutable JSON-ready copy of all settings governed by `profile`."""
    norm = str(profile or "").strip().lower()
    table = AUTONOMY_PROFILES.get(norm)
    if table is None:
        raise ValueError(f"Unsupported autonomy profile {profile!r}; expected one of {VALID_APPLIABLE_PROFILES}.")
    return {key: _copy_profile_value(val) for key, val in table.items()}


def apply_profile_to_dict(base: Mapping[str, object], profile: str) -> dict[str, object]:
    """Overlay `profile` values and set `autonomy_profile` onto a config dict copy."""
    norm = str(profile or "").strip().lower()
    values = profile_values_for(norm)
    out = dict(base)
    if norm == "new_account":
        out.update(NEW_ACCOUNT_DAY1_OVERRIDES)
    out.update(values)
    out["autonomy_profile"] = norm
    return out


def _profile_value_matches(actual: object, expected: object) -> bool:
    if isinstance(expected, Mapping):
        if not isinstance(actual, Mapping):
            return False
        norm_act = {str(k): int(v) for k, v in actual.items() if isinstance(v, int) and not isinstance(v, bool)}
        norm_exp = {str(k): int(v) for k, v in expected.items()}
        return norm_act == norm_exp
    if isinstance(expected, bool):
        return isinstance(actual, bool) and actual is expected
    if isinstance(expected, float):
        if isinstance(actual, bool) or not isinstance(actual, (int, float)):
            return False
        return math.isfinite(float(actual)) and math.isclose(float(actual), expected, rel_tol=0.0, abs_tol=1e-9)
    if isinstance(expected, int):
        return isinstance(actual, int) and not isinstance(actual, bool) and actual == expected
    return actual == expected


def resolve_post_patch_autonomy_profile(
    prev_profile: object,
    patch: Mapping[str, object],
    merged_values: Mapping[str, object],
) -> str:
    """Determine resulting `autonomy_profile` after a manual `update_config` patch."""
    if "autonomy_profile" in patch:
        cand = str(patch["autonomy_profile"] or "").strip().lower()
    else:
        cand = str(prev_profile or "custom").strip().lower()
    if cand not in VALID_APPLIABLE_PROFILES:
        return "custom"
    expected_map = AUTONOMY_PROFILES[cand]
    touches_profiled = "autonomy_profile" in patch or any(k in _PROFILE_MANAGED_SET for k in patch)
    if not touches_profiled:
        return cand
    for key in PROFILE_MANAGED_KEYS:
        if (key in patch or "autonomy_profile" in patch) and not _profile_value_matches(
            merged_values.get(key), expected_map[key]
        ):
            return "custom"
    return cand


__all__ = [
    "AUTONOMOUS_PROFILE_VALUES",
    "AUTONOMY_PROFILES",
    "NEW_ACCOUNT_DAY1_OVERRIDES",
    "NEW_ACCOUNT_PROFILE_VALUES",
    "PROFILE_MANAGED_KEYS",
    "SAFE_PROFILE_VALUES",
    "VALID_APPLIABLE_PROFILES",
    "apply_profile_to_dict",
    "profile_values_for",
    "resolve_post_patch_autonomy_profile",
]
