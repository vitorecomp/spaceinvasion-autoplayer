"""Parameter normalization, planet naming/specialization normalization, and manual pinning."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import copy
import math

import numpy as np

from backend.core import catalog as game_data
from backend.core.coercion import coerce_finite_float, coerce_int, coerce_optional_int
from backend.core.config import safe_cfg_bool
from backend.core.coords import normalize_coords
from backend.core.model import is_building_allowed_on_planet_type
from backend.planner.config_optimizer._external_loot import (
    EXTERNAL_LOOT_PARAM_KEYS,
    normalize_external_raid_loot,
)
from backend.planner.config_optimizer._pin_clamp import apply_pin_to_planet_plan
from backend.planner.config_optimizer._protocols import GameStateLike, as_int_dict, map_int, map_str
from backend.planner.config_optimizer._solar_co import SOLAR_OPT_PARAM_KEYS
from backend.planner.config_optimizer.catalog_math import catalog_top_level, resolve_solar_params
from backend.planner.config_optimizer.constants import (
    _SPECIALIZATION_ALIASES,
    _UPPER_PARAM_ALIASES,
    DEFAULT_CONFIG_OPTIMIZER_PARAMS,
    HORIZON_YEARS_MAX,
    HORIZON_YEARS_MIN,
    MAX_PLANET_NAME_LENGTH,
    SPECIALIZATION_ALLOWED_BUILDINGS,
    VALID_HORIZON_OBJECTIVES,
    VALID_PLANET_SPECIALIZATIONS,
)


def _json_ready(value: object) -> object:
    """Convert numpy/Python values into strictly finite JSON-safe structures."""
    if isinstance(value, Mapping):
        return {str(k): _json_ready(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_ready(item) for item in value]
    if isinstance(value, np.ndarray):
        return _json_ready(value.tolist())
    if isinstance(value, np.generic):
        return _json_ready(value.item())
    if isinstance(value, bool):
        return bool(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if value is None or isinstance(value, (str, int)):
        return value
    return str(value)


def _safe_speedup(state: GameStateLike, params: Mapping[str, object]) -> float:
    """Return a finite positive universe speedup factor from ``state`` or ``params``."""
    for candidate in (state.speedup_factor, params.get("speedup_factor")):
        if candidate is None or isinstance(candidate, bool):
            continue
        val = coerce_finite_float(candidate, 0.0)
        if math.isfinite(val) and val > 0.0:
            return val
    return 1.0


def normalize_planet_specialization(raw: object) -> str:
    """Normalize a single planet specialization value into ``VALID_PLANET_SPECIALIZATIONS``."""
    if raw is None:
        return "auto"
    norm = str(raw).strip().lower().replace(" ", "_")
    if not norm:
        return "auto"
    mapped = _SPECIALIZATION_ALIASES.get(norm, norm)
    return mapped if mapped in VALID_PLANET_SPECIALIZATIONS else "auto"


def normalize_planet_specializations_map(raw: object) -> dict[str, str]:
    """Normalize ``{planet_key: specialization}`` keeping only explicit non-``auto`` locks."""
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, str] = {}
    for pk_raw, spec_raw in raw.items():
        pk = str(pk_raw).strip()
        if not pk:
            continue
        spec = normalize_planet_specialization(spec_raw)
        if spec in SPECIALIZATION_ALLOWED_BUILDINGS:
            out[pk] = spec
    return out


def normalize_planet_name(raw: object) -> str:
    """Sanitize a custom planet display name (control-char free, single-line, max 48 chars)."""
    if raw is None or isinstance(raw, bool):
        return ""
    text = "".join(" " if ord(ch) < 32 or ord(ch) == 127 else ch for ch in str(raw))
    cleaned = " ".join(text.split()).strip()
    if not cleaned:
        return ""
    return cleaned[:MAX_PLANET_NAME_LENGTH].strip()


def normalize_planet_names_map(raw: object) -> dict[str, str]:
    """Normalize ``{planet_key: custom_name}`` dropping empty keys or blank names."""
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, str] = {}
    for pk_raw, name_raw in raw.items():
        pk = str(pk_raw).strip()
        if not pk:
            continue
        cleaned = normalize_planet_name(name_raw)
        if cleaned:
            out[pk] = cleaned
    return out


def normalize_planet_target_buildings(raw: object) -> dict[str, int]:
    """Normalize ``{b1..b21: level}`` clamping normal-planet buildings to ``0..catalog_top_level``."""
    out: dict[str, int] = {}
    src = raw if isinstance(raw, Mapping) else {}
    for bid_raw in sorted(game_data.BUILDING_BY_ID):
        bid = int(bid_raw)
        bk = f"b{bid}"
        if not is_building_allowed_on_planet_type("normal", bid):
            out[bk] = 0
            continue
        lvl = max(0, coerce_int(src.get(bk, 0), 0))
        out[bk] = min(lvl, catalog_top_level(bk))
    return out


def _normalize_locked_building_keys(raw: object) -> list[str]:
    """Normalize an optional ``locked_buildings`` sequence into sorted normal-planet building keys."""
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return []
    valid = {
        f"b{int(bid)}" for bid in game_data.BUILDING_BY_ID if is_building_allowed_on_planet_type("normal", int(bid))
    }
    return sorted({str(item).strip().lower() for item in raw if str(item).strip().lower() in valid})


def normalize_manual_planet_configs_map(raw: object) -> dict[str, dict[str, object]]:
    """Normalize ``{planet_key: {target_buildings, fields_max_override, auto_warehouses, ...}}``."""
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, dict[str, object]] = {}
    for pk_raw, entry in raw.items():
        pk = str(pk_raw).strip()
        if not pk or not isinstance(entry, Mapping):
            continue
        raw_tb = entry.get("target_buildings")
        raw_blds: object = raw_tb if isinstance(raw_tb, Mapping) else entry
        blds = normalize_planet_target_buildings(raw_blds)
        raw_fm = coerce_optional_int(entry.get("fields_max_override"), None)
        fm_override = max(1, min(2000, int(raw_fm))) if (raw_fm is not None and raw_fm > 0) else None
        raw_scope = str(entry.get("lock_scope") or "").strip().lower()
        locked_blds = _normalize_locked_building_keys(entry.get("locked_buildings"))
        if raw_scope == "edited_buildings" or (locked_blds and raw_scope != "planet"):
            if not locked_blds:
                continue
            out[pk] = {
                "target_buildings": {bk: int(blds[bk]) for bk in locked_blds},
                "lock_scope": "edited_buildings",
                "locked_buildings": locked_blds,
                "fields_max_override": fm_override,
                "auto_warehouses": bool(entry.get("auto_warehouses", False)),
            }
        else:
            out[pk] = {
                "target_buildings": blds,
                "fields_max_override": fm_override,
                "auto_warehouses": bool(entry.get("auto_warehouses", False)),
            }
    return out


def _resolve_manual_planet_config(
    plan: Mapping[str, object],
    manual_configs: Mapping[str, object] | None,
) -> dict[str, object] | None:
    """Match a planet plan against ``manual_planet_configs`` by ``planet_id``, ``coords``, or ``slot:<n>``."""
    if not isinstance(manual_configs, Mapping) or not manual_configs:
        return None
    pid = map_int(plan, "planet_id", 0)
    pid_str = str(pid) if pid > 0 else ""
    raw_coords = map_str(plan, "coords", "").strip()
    norm_coords = normalize_coords(raw_coords) if raw_coords and not raw_coords.startswith("EMPTY:") else raw_coords
    slot_idx = map_int(plan, "slot_index", map_int(plan, "slot", 0))
    slot_key = f"slot:{slot_idx}"

    if pid_str and isinstance(manual_configs.get(pid_str), Mapping):
        raw_match = manual_configs[pid_str]
        return {str(k): v for k, v in raw_match.items()} if isinstance(raw_match, Mapping) else None
    if raw_coords and isinstance(manual_configs.get(raw_coords), Mapping):
        raw_match = manual_configs[raw_coords]
        return {str(k): v for k, v in raw_match.items()} if isinstance(raw_match, Mapping) else None
    for lk_raw, entry in manual_configs.items():
        if not isinstance(entry, Mapping):
            continue
        lk = str(lk_raw).strip()
        if not lk:
            continue
        if ":" in lk and not lk.startswith("EMPTY:") and not lk.lower().startswith("slot:"):
            if norm_coords and normalize_coords(lk) == norm_coords:
                return {str(k): v for k, v in entry.items()}
        elif lk.lower() == slot_key:
            return {str(k): v for k, v in entry.items()}
    return None


def _apply_manual_planet_pins(
    planet_plans: list[dict[str, object]],
    manual_configs: Mapping[str, object] | None,
    optimized_keys: Iterable[str],
    *,
    allow_demolition: bool = False,
) -> None:
    """Pin manually configured planets/buildings in-place without undercutting hard floors."""
    if not isinstance(manual_configs, Mapping) or not manual_configs:
        return
    opt_keys = tuple(optimized_keys)
    for plan in planet_plans:
        pin = _resolve_manual_planet_config(plan, manual_configs)
        if pin is None:
            continue
        blds = normalize_planet_target_buildings(pin.get("target_buildings"))
        apply_pin_to_planet_plan(
            plan,
            pin,
            blds,
            optimized_keys=opt_keys,
            allow_demolition=allow_demolition,
        )


def _apply_param_override(merged: dict[str, object], key: str, raw_val: object) -> None:
    if key in ("misc_building_levels", "optimized_building_max_levels") and isinstance(raw_val, Mapping):
        existing = as_int_dict(merged.get(key))
        incoming = {str(k): coerce_int(v, 0) for k, v in raw_val.items()}
        merged[key] = incoming if set(incoming) == set(existing) else {**existing, **incoming}
    elif key == "min_fleet_per_planet" and isinstance(raw_val, Mapping):
        merged[key] = {str(k): coerce_int(v, 0) for k, v in raw_val.items()}
    elif key == "misc_building_levels_by_slot" and isinstance(raw_val, Mapping):
        merged[key] = {
            str(slot): {str(bk): coerce_int(lvl, 0) for bk, lvl in bmap.items()}
            for slot, bmap in raw_val.items()
            if isinstance(bmap, Mapping)
        }
    elif key == "reserved_floors_by_planet" and isinstance(raw_val, Mapping):
        merged[key] = {
            str(pk): {str(bk): max(0, coerce_int(lvl, 0)) for bk, lvl in bmap.items()}
            for pk, bmap in raw_val.items()
            if isinstance(bmap, Mapping)
        }
    elif key == "planet_specializations" and isinstance(raw_val, Mapping):
        merged[key] = normalize_planet_specializations_map(raw_val)
    elif key == "planet_names" and isinstance(raw_val, Mapping):
        existing_raw = merged.get("planet_names")
        existing_names = {str(k): str(v) for k, v in existing_raw.items()} if isinstance(existing_raw, Mapping) else {}
        merged[key] = {**existing_names, **normalize_planet_names_map(raw_val)}
    elif key == "manual_planet_configs" and isinstance(raw_val, Mapping):
        merged[key] = normalize_manual_planet_configs_map(raw_val)
    elif key == "hill_climb_step_sizes" and isinstance(raw_val, (list, tuple)):
        steps = [max(1, coerce_int(x, 1)) for x in raw_val]
        merged[key] = steps if steps else [1, 2, 4, 8]
    elif key == "external_raid_loot_per_hour":
        merged[key] = normalize_external_raid_loot(raw_val)
    elif key == "include_trailing_raid_loot":
        merged[key] = safe_cfg_bool(raw_val, False)
    else:
        merged[key] = raw_val


def normalize_horizon_years(raw: object) -> int | None:
    """Normalize ``horizon_years`` (`None` or `0` = legacy steady-state; integer `1..50` = horizon mode)."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        raise ValueError("horizon_years must be None, 0, or an integer between 1 and 50")
    if isinstance(raw, float):
        if not math.isfinite(raw) or int(raw) != raw:
            raise ValueError(f"horizon_years must be an integer between {HORIZON_YEARS_MIN} and {HORIZON_YEARS_MAX}")
        val = int(raw)
    elif isinstance(raw, int):
        val = raw
    elif isinstance(raw, str):
        txt = raw.strip().lower()
        if txt in ("", "none", "null", "off", "unbounded"):
            return None
        try:
            val = int(txt)
        except ValueError as exc:
            raise ValueError(f"Invalid horizon_years {raw!r}: expected None, 0, or 1..{HORIZON_YEARS_MAX}") from exc
    else:
        raise ValueError(f"Invalid horizon_years {raw!r}: expected None, 0, or 1..{HORIZON_YEARS_MAX}")
    if val == 0:
        return None
    if val < HORIZON_YEARS_MIN or val > HORIZON_YEARS_MAX:
        raise ValueError(f"horizon_years must be between {HORIZON_YEARS_MIN} and {HORIZON_YEARS_MAX} (or 0/None)")
    return val


def normalize_horizon_objective(raw: object) -> str:
    """Normalize ``horizon_objective`` into ``'net_ships'`` (Obj A) or ``'end_rate'`` (Obj B)."""
    if raw is None or raw == "":
        return "net_ships"
    txt = str(raw).strip().lower()
    aliases = {
        "a": "net_ships",
        "net": "net_ships",
        "net_ships": "net_ships",
        "b": "end_rate",
        "rate": "end_rate",
        "end_rate": "end_rate",
    }
    mapped = aliases.get(txt)
    if mapped not in VALID_HORIZON_OBJECTIVES:
        raise ValueError(f"Invalid horizon_objective {raw!r}: choose one of {VALID_HORIZON_OBJECTIVES}")
    return mapped


def _normalize_params(raw_params: Mapping[str, object] | None) -> dict[str, object]:
    """Merge user/DB parameter overrides onto ``DEFAULT_CONFIG_OPTIMIZER_PARAMS``."""
    merged: dict[str, object] = copy.deepcopy(DEFAULT_CONFIG_OPTIMIZER_PARAMS)
    if isinstance(raw_params, Mapping):
        for raw_key, raw_val in raw_params.items():
            key = _UPPER_PARAM_ALIASES.get(str(raw_key), str(raw_key))
            if raw_val is None and key in merged and key != "horizon_years":
                continue
            _apply_param_override(merged, key, raw_val)

    pop_size = max(2, coerce_int(merged["ga_population_size"], 200))
    raw_thresh = coerce_finite_float(merged.get("specialization_switch_threshold_pct"), 0.5)
    merged["target_ship_key"] = str(merged["target_ship_key"])
    merged["production_month_days"] = coerce_finite_float(merged["production_month_days"], 30.0)
    merged["research_percent_of_universe_max"] = coerce_finite_float(merged["research_percent_of_universe_max"], 100.0)
    merged["warehouse_hours_of_production"] = coerce_finite_float(merged["warehouse_hours_of_production"], 24.0)
    merged["min_warehouse_level"] = coerce_int(merged.get("min_warehouse_level", 0), 0)
    merged["min_weapons_factory_level"] = coerce_int(merged.get("min_weapons_factory_level", 0), 0)
    merged["central_planet_slot"] = coerce_int(merged["central_planet_slot"], 1)
    merged["central_planet_min_warehouse_level"] = coerce_int(merged["central_planet_min_warehouse_level"], 15)
    merged["catalogue_grid_size"] = max(16, coerce_int(merged["catalogue_grid_size"], 25000))
    merged["catalogue_priority_steps"] = max(1, coerce_int(merged["catalogue_priority_steps"], 4))
    merged["ga_population_size"] = pop_size
    merged["ga_generations"] = max(0, coerce_int(merged["ga_generations"], 150))
    merged["ga_tournament_size"] = max(1, coerce_int(merged["ga_tournament_size"], 3))
    merged["ga_crossover_rate"] = coerce_finite_float(merged["ga_crossover_rate"], 0.9)
    merged["ga_mutation_rate"] = coerce_finite_float(merged["ga_mutation_rate"], 0.1)
    merged["ga_elite_count"] = max(1, min(coerce_int(merged["ga_elite_count"], 4), pop_size - 1))
    merged["ga_random_seed"] = coerce_int(merged["ga_random_seed"], 20261117)
    merged["pad_generic_colonies"] = bool(merged["pad_generic_colonies"])
    merged["allow_demolition"] = bool(merged.get("allow_demolition", False))
    merged["max_planets"] = max(1, coerce_int(merged["max_planets"], 11))
    merged["empty_colony_fields"] = max(1, coerce_int(merged["empty_colony_fields"], 300))
    merged["planet_specializations"] = normalize_planet_specializations_map(merged.get("planet_specializations"))
    merged["planet_names"] = normalize_planet_names_map(merged.get("planet_names"))
    merged["manual_planet_configs"] = normalize_manual_planet_configs_map(merged.get("manual_planet_configs"))
    merged["preserve_previous_specializations"] = bool(merged.get("preserve_previous_specializations", True))
    merged["ai_slot_saturation_enabled"] = safe_cfg_bool(merged.get("ai_slot_saturation_enabled"), True)
    merged["ai_accelerator_payback_enabled"] = safe_cfg_bool(merged.get("ai_accelerator_payback_enabled"), True)
    merged["horizon_years"] = normalize_horizon_years(merged.get("horizon_years"))
    merged["horizon_objective"] = normalize_horizon_objective(merged.get("horizon_objective"))
    merged["teleporter_all_planets"] = safe_cfg_bool(merged.get("teleporter_all_planets"), True)
    merged["specialization_switch_threshold_pct"] = (
        max(0.0, min(100.0, raw_thresh)) if math.isfinite(raw_thresh) else 0.5
    )
    explicit_solar = isinstance(raw_params, Mapping) and any(
        _UPPER_PARAM_ALIASES.get(str(k), str(k)) in SOLAR_OPT_PARAM_KEYS for k in raw_params
    )
    if explicit_solar or any(k in merged for k in SOLAR_OPT_PARAM_KEYS):
        solar_cfg = resolve_solar_params(merged)
        if solar_cfg.mode == "off" and not (isinstance(raw_params, Mapping) and "solar_cells_mode" in raw_params):
            for s_key in SOLAR_OPT_PARAM_KEYS:
                merged.pop(s_key, None)
        else:
            merged["solar_cells_mode"] = solar_cfg.mode
            merged["solar_cells_trial_planet_id"] = solar_cfg.trial_planet_id
            merged["solar_vs_fusion_cost_ratio"] = solar_cfg.vs_fusion_cost_ratio
            merged["solar_cells_max_per_planet"] = solar_cfg.max_per_planet
    explicit_ext = isinstance(raw_params, Mapping) and any(
        _UPPER_PARAM_ALIASES.get(str(k), str(k)) in EXTERNAL_LOOT_PARAM_KEYS for k in raw_params
    )
    if explicit_ext or any(k in merged for k in EXTERNAL_LOOT_PARAM_KEYS):
        ext_loot = normalize_external_raid_loot(merged.get("external_raid_loot_per_hour"))
        inc_trailing = safe_cfg_bool(merged.get("include_trailing_raid_loot"), False)
        if not ext_loot and not inc_trailing and not explicit_ext:
            for e_key in EXTERNAL_LOOT_PARAM_KEYS:
                merged.pop(e_key, None)
        else:
            if "external_raid_loot_per_hour" in merged or ext_loot:
                merged["external_raid_loot_per_hour"] = ext_loot
            if "include_trailing_raid_loot" in merged or inc_trailing:
                merged["include_trailing_raid_loot"] = inc_trailing
    return merged
