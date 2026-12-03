"""Non-secret strategy profile loader (`config.json` / schema-driven validation) for SpaceInvasion."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path

from backend.core._config_coerce import (
    _SAFE_COERCE_ERRORS,
    safe_cfg_bool,
    safe_cfg_exc_text,
    safe_cfg_float,
    safe_cfg_int,
    safe_cfg_key,
    safe_cfg_key_repr,
    safe_cfg_optional_int,
    sanitize_cfg_json_tree,
)
from backend.core._config_coerce import (
    canonicalize_fleet_research_key as _canonicalize_fleet_research_key,
)
from backend.core._config_coerce import (
    canonicalize_shipyard_target_key as _canonicalize_shipyard_target_key,
)
from backend.core._config_coerce import (
    clamp_cfg_int as _clamp_cfg_int,
)
from backend.core._config_coerce import (
    decode_cfg_bytes as _decode_cfg_bytes,
)
from backend.core._config_coerce import (
    safe_cfg_bool as _safe_cfg_bool,
)
from backend.core._config_coerce import (
    safe_cfg_exc_text as _safe_cfg_exc_text,
)
from backend.core._config_coerce import (
    safe_cfg_float as _safe_cfg_float,
)
from backend.core._config_coerce import (
    safe_cfg_int as _safe_cfg_int,
)
from backend.core._config_coerce import (
    safe_cfg_key as _safe_cfg_key,
)
from backend.core._config_coerce import (
    safe_cfg_key_repr as _safe_cfg_key_repr,
)
from backend.core._config_coerce import (
    safe_cfg_optional_int as _safe_cfg_optional_int,
)
from backend.core._config_coerce import (
    safe_fspath as _safe_fspath,
)
from backend.core._config_coerce import (
    sanitize_cfg_json_tree as _sanitize_cfg_json_tree,
)
from backend.core.quiet_hours import normalize_quiet_hours_utc
from backend.core.redaction import redact_text as _redact_cfg_text
from backend.core.settings import (
    ALL_SETTING_SPECS,
    VALID_AUTONOMY_PROFILES,
    apply_profile_to_dict,
)
from backend.core.settings.schema import (
    DEFAULT_FLEET_RESEARCH_TARGETS as _SCHEMA_FLEET_RESEARCH_TARGETS,
)
from backend.core.settings.schema import (
    DEFAULT_SHIPYARD_TARGETS as _SCHEMA_SHIPYARD_TARGETS,
)
from backend.core.settings.schema import (
    VALID_PLANNER_MODES,
    SettingSpec,
)

DEFAULT_SHIPYARD_TARGETS: dict[str, int] = dict(_SCHEMA_SHIPYARD_TARGETS)
DEFAULT_FLEET_RESEARCH_TARGETS: dict[str, int] = dict(_SCHEMA_FLEET_RESEARCH_TARGETS)


def normalize_planner_mode(value: object, *, strict: bool = False) -> str:
    """Validate and normalize `planner_mode` (`'priority'` default or `'ai_planner'`; legacy `'ga_nn'` maps to `'priority'`)."""
    if value is None:
        return "priority"
    if isinstance(value, os.PathLike):
        ok, fsp = _safe_fspath(value)
        if not ok:
            if strict:
                raise ValueError(f"Unsupported planner_mode; expected one of {VALID_PLANNER_MODES}.")
            return "priority"
        value = fsp
        if value is None:
            return "priority"
    if isinstance(value, (bool, int, float, Mapping, list, tuple, set, frozenset)):
        if strict:
            raise ValueError(f"Unsupported planner_mode {type(value).__name__}; expected one of {VALID_PLANNER_MODES}.")
        return "priority"
    if isinstance(value, (bytes, bytearray)):
        value = _decode_cfg_bytes(value)
    try:
        mode = str(value).strip().lower()
    except _SAFE_COERCE_ERRORS as exc:
        if strict:
            raise ValueError(f"Unsupported planner_mode; expected one of {VALID_PLANNER_MODES}.") from exc
        return "priority"
    if not mode or mode == "ga_nn":
        return "priority"
    if mode in VALID_PLANNER_MODES:
        return mode
    if strict:
        raise ValueError(f"Unsupported planner_mode {_redact_cfg_text(mode)!r}; expected one of {VALID_PLANNER_MODES}.")
    return "priority"


@dataclass(frozen=True)
class StrategyConfig:
    """Empire strategy toggles and safety thresholds loaded from PostgreSQL or JSON profile."""

    autonomy_profile: str = "safe"
    playstyle: str = "fleeter"
    merchant_mode: bool = False
    auto_throttle_blast_furnace: bool = True
    allow_research: bool = True
    allow_fleet_research: bool = True
    research_urplasma_lab_share: float = 0.30
    research_max_idle_minutes: float = 10.0
    research_lab_upgrade_defer_hours: float = 24.0
    allow_shipyard: bool = True
    allow_multi_planet: bool = True
    allow_fleetsave: bool = False
    allow_galaxy_scan: bool = False
    allow_raids: bool = False
    inactive_raid_stage: str = "off"
    allow_pvp_in_az: bool = False
    allow_colonize: bool = False
    allow_transport: bool = False
    allow_transmitter: bool = False
    transmitter_hold_deadline_utc: str = "2026-12-06T22:59Z"
    boost_day_start_utc: str = ""
    allow_free_building_upgrades: bool = False
    allow_synth_nodes: bool = False
    space_pass_status_enabled: bool = True
    space_pass_auto_claim: bool = True
    inbox_sweep_hour_utc: int = 15
    inbox_sweep_delete_personal: bool = False
    advent_calendar_auto_open: bool = True
    christmas_gift_o_mat_auto: bool = True
    christmas_gift_o_mat_hours: int = 2
    christmas_auto_spend_auto: bool = False
    merchant_auto: bool = False
    merchant_pig_floor: int = 500_000
    merchant_min_trade: int = 3_000_000
    merchant_recipe_balance: bool = True
    merchant_spice_reserve: int = 2_000_000
    merchant_pig_keep_hours: float = 24.0
    forbid_planetary_solar: bool = False
    solar_cells_mode: str = "off"
    solar_cells_trial_planet_id: int = 0
    solar_vs_fusion_cost_ratio: float = 0.5
    solar_cells_max_per_planet: int = 1000
    storage_warn_ratio: float = 0.85
    blast_pig_iron_max_share: float = 0.70
    combat_safety_margin: float = 1.4
    raid_min_loot_spice_eq: float = 1500.0
    attack_min_res_per_hour: float = 0.0
    recycle_min_res_per_hour: float = 0.0
    slot_yardstick_enabled: bool = True
    slot_reserve_sigma: float = 2.0
    harvest_floor_raid_share: float = 0.0
    harvest_floor_r_hi_share: float = 0.0
    flight_page_cost_enabled: bool = True
    recycle_hit_price_enabled: bool = True
    open_price_night_pricing: bool = False
    event_calendar_enabled: bool = True
    rubble_event_enabled: bool = True
    rubble_event_bypass_low_cap: bool = True
    rubble_event_max_concurrent_slots: int = 0
    recycler_transport_reserve: int = 20
    raid_cargo_auto: bool = True
    raid_cargo_fill_share: float = 0.5
    raid_cargo_max_transmitters: int = 600
    raid_cargo_fast_payback_hours: float = 6.0
    allow_alien_attacks: bool = False
    alien_warship_auto: bool = True
    alien_warship_max: int = 150
    hub_convoy_enabled: bool = True
    hub_convoy_spice_floor: int = 100_000
    hub_convoy_min_load: int = 400_000
    hub_lender_enabled: bool = True
    hub_lender_convoy_cooldown_seconds: int = 3600
    hub_lender_reserve_mode: str = "binding"
    fleet_save_fuel_reserve_spice: int = 500
    escape_fuel_pad_floor_spice: int = 500
    escape_fuel_lookahead_minutes: int = 60
    colony_escape_reserve_max_per_planet: int = 25
    action_batch_interval_seconds: int = 120
    max_actions_per_hour: int = 60
    tick_build_streak_max: int = 2
    page_view_limit_per_minute: int = 60
    browser_restart_interval_hours: int = 8
    browser_fresh_login_on_restart: bool = False
    browser_restart_in_quiet_hours: bool = True
    operator_alerts_enabled: bool = True
    operator_alert_repeat_minutes: int = 30
    operator_alert_idle_minutes: int = 60
    operator_alert_hostile_mode: str = "landed"
    operator_alert_loss_min_resources: int = 1_000_000
    operator_quiet_hours_utc: str = ""
    quiet_hours_galaxy_hit_budget: int = 300
    gate_probation_minutes: int = 45
    full_boost_enabled: bool = False
    full_events_mode: bool = False
    hot_planet_solar_temp_threshold: int = 40
    min_free_fields_warning: int = 20
    min_colony_fields: int = 300
    max_planets: int = 11
    planet_limit_from_universe: bool = True
    opening_table_enabled: bool = False
    home_galaxy_sweeps_per_day: int = 2
    home_galaxy_min_page_delay_seconds: float = 0.15
    home_galaxy_block_size: int = 50
    home_galaxy_block_interval_minutes: float = 5.0
    galaxy_block_max_age_minutes: int = 4320
    strategic_sweep_budget: int = 50
    strategic_sweep_min_interval_minutes: int = 60
    strategic_sweep_min_spacia: int = 1
    targeted_spacia_sweep_max_views_per_hour: int = 12
    targeted_spacia_sweep_max_views_per_day: int = 120
    targeted_spacia_max_galaxy_delta: int = 1
    inactive_refresh_daily_page_cap: int = 42
    inactive_refresh_interval_hours: int = 12
    discovery_spies_per_hour: int = 10
    discovery_max_scan_age_hours: int = 24
    galaxy_sweep_interval_seconds: int = 270
    galaxy_sweep_pages: int = 100
    galaxy_scan_click_delay_seconds: float = 1.5
    galaxy_scan_click_jitter_seconds: float = 0.6
    galaxy_scan_explore_first: bool = True
    galaxy_scan_refresh_pct: int = 0
    galaxy_scan_all_galaxies: bool = False
    galaxy_scan_block_other_actions: bool = True
    galaxy_scan_near_weight: float = 2.0
    galaxy_scan_attack_weight: float = 3.0
    reserved_spy_slots: int = 1
    spy_reserved_slots_only: bool = False
    spy_via_galaxy_bar: bool = False
    spy_dispatch_planet_id: int = 0
    fleet_direct_planet_open: bool = True
    planner_mode: str = "priority"
    planner_valuation: str = "starbase"
    payback_window_days: float = 14.0
    economy_focus: str = "starbases"
    economy_focus_growth_payback_days: float = 30.0
    economy_focus_loan_starvation_hours: float = 168.0
    account_end_utc: str = ""
    ai_resource_spare_pct: float = 10.0
    ai_adaptive_execution: bool = False
    ai_use_measured_travel_law: bool = True
    ai_pig_build_value_enabled: bool = True
    starbase_value_enabled: bool = True
    ai_slot_saturation_enabled: bool = True
    ai_accelerator_payback_enabled: bool = True
    transport_dispatch_delay_minutes: float = 30.0
    ga_population_size: int = 24
    ga_generations: int = 12
    ga_mutation_rate: float = 0.25
    starbase_program_enabled: bool = True
    starbase_min_weapons_factory_level: int = 13
    starbase_first_squadron: int = 3
    starbase_sink_enabled: bool = True
    starbase_colony_shipyards_enabled: bool = True
    starbase_station_to_hub_enabled: bool = True
    starbase_shipyard_max_planets: int = 0
    starbase_queue_horizon_hours: float = 12.0
    starbases_fly_missions: bool = False
    station_combat_hulls_enabled: bool = False
    starbase_standing_save_enabled: bool = True
    starbase_save_round_trip_hours: float = 8.0
    starbase_save_min_docked: int = 1
    colony_escape_reserved_slots: int = 1
    teleporter_pair_auto: bool = True
    shipyard_targets: dict[str, int] = field(default_factory=lambda: dict(DEFAULT_SHIPYARD_TARGETS))
    fleet_research_targets: dict[str, int] = field(default_factory=lambda: dict(DEFAULT_FLEET_RESEARCH_TARGETS))


def _coerce_playstyle(raw_playstyle: object) -> str:
    if isinstance(raw_playstyle, os.PathLike):
        ok, fsp = _safe_fspath(raw_playstyle)
        raw_playstyle = fsp if ok else "fleeter"
        if isinstance(raw_playstyle, (bytes, bytearray)):
            raw_playstyle = _decode_cfg_bytes(raw_playstyle)
    if raw_playstyle is None or isinstance(
        raw_playstyle, (Mapping, list, tuple, set, frozenset, bytes, bytearray, int, float, bool)
    ):
        return "fleeter"
    try:
        return str(raw_playstyle).strip().lower() or "fleeter"
    except _SAFE_COERCE_ERRORS:
        return "fleeter"


def _coerce_int_map(spec: SettingSpec, raw_map: object) -> dict[str, int]:
    if spec.key == "shipyard_targets":
        targets = dict(DEFAULT_SHIPYARD_TARGETS)
        if isinstance(raw_map, Mapping):
            for k, v in raw_map.items():
                key_str = _canonicalize_shipyard_target_key(_safe_cfg_key(k))
                targets[key_str] = max(0, _safe_cfg_int(v, targets.get(key_str, 0)))
        return targets
    fleet_targets = dict(DEFAULT_FLEET_RESEARCH_TARGETS)
    if isinstance(raw_map, Mapping):
        max_v = int(spec.max_value) if spec.max_value is not None else 100
        for k, v in raw_map.items():
            key_str = _canonicalize_fleet_research_key(_safe_cfg_key(k))
            if not key_str:
                continue
            lvl = max(0, min(max_v, _safe_cfg_int(v, 0)))
            if lvl > 0:
                fleet_targets[key_str] = lvl
            else:
                fleet_targets.pop(key_str, None)
    return fleet_targets


def _coerce_setting_from_spec(spec: SettingSpec, raw_val: object) -> object:
    if spec.kind == "bool":
        return _safe_cfg_bool(raw_val, bool(spec.default))
    if spec.kind == "int_map":
        return _coerce_int_map(spec, raw_val)
    if spec.kind == "enum":
        if spec.key == "playstyle":
            return _coerce_playstyle(raw_val)
        if isinstance(raw_val, os.PathLike):
            ok, fsp = _safe_fspath(raw_val)
            raw_val = fsp if ok else str(spec.default)
        if isinstance(raw_val, (Mapping, list, tuple, set, frozenset, int, float, bool)) or raw_val is None:
            raw_val = str(spec.default)
        elif isinstance(raw_val, (bytes, bytearray)):
            raw_val = _decode_cfg_bytes(raw_val)
        if spec.key == "planner_mode":
            return normalize_planner_mode(raw_val)
        norm = str(raw_val).strip().lower()
        return norm if (not spec.enum_values or norm in spec.enum_values) else str(spec.default)
    if spec.kind == "str":
        if raw_val is None:
            return str(spec.default)
        if isinstance(raw_val, (bytes, bytearray)):
            raw_val = _decode_cfg_bytes(raw_val)
        if spec.key == "operator_quiet_hours_utc":
            try:
                return normalize_quiet_hours_utc(raw_val)
            except ValueError:
                return str(spec.default)
        if spec.key in ("account_end_utc", "transmitter_hold_deadline_utc", "boost_day_start_utc"):
            from backend.core.account_end import normalize_account_end_utc

            return normalize_account_end_utc(
                raw_val,
                strict=False,
                field_name=spec.key,
                default=str(spec.default),
            )
        return str(raw_val).strip() if isinstance(raw_val, str) else str(spec.default)
    if spec.kind in ("int", "planet_id"):
        default_i = int(spec.default) if isinstance(spec.default, int) else 0
        val_i = _safe_cfg_int(raw_val, default_i)
        if spec.min_value is not None:
            val_i = max(int(spec.min_value), val_i)
        if spec.max_value is not None:
            val_i = min(int(spec.max_value), val_i)
        if spec.key == "christmas_gift_o_mat_hours" and val_i not in (2, 8, 12):
            return default_i
        return val_i
    default_f = float(spec.default) if isinstance(spec.default, (int, float)) else 0.0
    val_f = _safe_cfg_float(raw_val, default_f)
    if spec.min_value is not None:
        val_f = max(float(spec.min_value), val_f)
    if spec.max_value is not None:
        val_f = min(float(spec.max_value), val_f)
    return val_f


def apply_autonomy_profile(cfg: StrategyConfig, profile: str) -> StrategyConfig:
    """Return a copy of `cfg` with all settings from named `profile` (`safe` | `autonomous`) applied."""
    patched = apply_profile_to_dict(asdict(cfg), profile)
    return strategy_config_from_dict(patched)


def strategy_config_from_dict(data: object) -> StrategyConfig:
    """Build a schema-validated `StrategyConfig` from parsed mapping data using `ALL_SETTING_SPECS`."""
    if not isinstance(data, Mapping):
        return StrategyConfig()
    kwargs: dict[str, object] = {}
    for spec in ALL_SETTING_SPECS:
        raw_val = data.get(spec.key, spec.default if spec.kind != "int_map" else None)
        kwargs[spec.key] = _coerce_setting_from_spec(spec, raw_val)
    return StrategyConfig(**kwargs)  # type: ignore[arg-type]


def _serialize_strategy_config_json(cfg: StrategyConfig, *, indent: int | None = None) -> str:
    clean_cfg = strategy_config_from_dict(asdict(cfg))
    cfg_dict = _sanitize_cfg_json_tree(asdict(clean_cfg))
    return json.dumps(cfg_dict, indent=indent, sort_keys=True, allow_nan=False)


def load_strategy_config(path: Path | str) -> StrategyConfig:
    """Load `StrategyConfig` from an explicit JSON file path."""
    if isinstance(path, str) and path.strip().lower().startswith(("postgresql://", "postgres://")):
        raise ValueError("Use backend.db.config_store.load_strategy_config for PostgreSQL DSNs.")
    path_obj = Path(path) if isinstance(path, str) else path
    if not path_obj.exists():
        return StrategyConfig()
    try:
        text = path_obj.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return StrategyConfig()
    if not text.strip():
        return StrategyConfig()
    try:
        parsed = _sanitize_cfg_json_tree(json.loads(text))
    except (ValueError, TypeError):
        return StrategyConfig()
    if not isinstance(parsed, Mapping):
        return StrategyConfig()
    return strategy_config_from_dict(parsed)


def save_strategy_config(cfg: StrategyConfig, path: Path | str) -> Path:
    """Persist `StrategyConfig` to an explicit JSON file path."""
    if isinstance(path, str) and path.strip().lower().startswith(("postgresql://", "postgres://")):
        raise ValueError("Use backend.db.config_store.save_strategy_config for PostgreSQL DSNs.")
    if not isinstance(path, Path):
        ok_fsp, fsp_val = _safe_fspath(path)
        if not ok_fsp:
            raise TypeError("Expected Path, str, or os.PathLike for config path.")
        path = Path(os.fsdecode(fsp_val))  # type: ignore[arg-type]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_serialize_strategy_config_json(cfg, indent=2) + "\n", encoding="utf-8")
    return path


__all__ = [
    "DEFAULT_FLEET_RESEARCH_TARGETS",
    "DEFAULT_SHIPYARD_TARGETS",
    "StrategyConfig",
    "VALID_AUTONOMY_PROFILES",
    "VALID_PLANNER_MODES",
    "_canonicalize_fleet_research_key",
    "_canonicalize_shipyard_target_key",
    "_clamp_cfg_int",
    "_decode_cfg_bytes",
    "_safe_cfg_bool",
    "_safe_cfg_exc_text",
    "_safe_cfg_float",
    "_safe_cfg_int",
    "_safe_cfg_key",
    "_safe_cfg_key_repr",
    "_safe_cfg_optional_int",
    "_safe_fspath",
    "_sanitize_cfg_json_tree",
    "_serialize_strategy_config_json",
    "apply_autonomy_profile",
    "load_strategy_config",
    "normalize_planner_mode",
    "safe_cfg_bool",
    "safe_cfg_exc_text",
    "safe_cfg_float",
    "safe_cfg_int",
    "safe_cfg_key",
    "safe_cfg_key_repr",
    "safe_cfg_optional_int",
    "sanitize_cfg_json_tree",
    "save_strategy_config",
    "strategy_config_from_dict",
]
