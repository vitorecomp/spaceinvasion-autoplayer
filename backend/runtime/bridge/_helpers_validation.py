"""Strict config-patch and combat-simulator parameter validation helpers."""

from __future__ import annotations

from collections.abc import Mapping
import math

from backend.core.account_end import normalize_account_end_utc
from backend.core.config import normalize_planner_mode
from backend.core.quiet_hours import normalize_quiet_hours_utc
from backend.core.settings.schema import (
    VALID_AUTONOMY_PROFILES,
    VALID_ECONOMY_FOCUS_MODES,
    VALID_HUB_LENDER_RESERVE_MODES,
    VALID_INACTIVE_RAID_STAGES,
    VALID_OPERATOR_ALERT_HOSTILE_MODES,
    VALID_PLANNER_VALUATIONS,
    VALID_SOLAR_CELLS_MODES,
)
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge._helpers import parse_command_int, redact_api_payload, validate_strict_int

_CONFIG_INT_SPECS: dict[str, tuple[int | None, int | None, bool]] = {
    "ga_population_size": (4, 200, False),
    "ga_generations": (1, 200, False),
    "action_batch_interval_seconds": (5, 86400, False),
    "max_actions_per_hour": (1, 100_000, False),
    "tick_build_streak_max": (0, 10, False),
    "page_view_limit_per_minute": (6, 600, False),
    "browser_restart_interval_hours": (0, 168, False),
    "operator_alert_repeat_minutes": (0, 720, False),
    "operator_alert_idle_minutes": (0, 1440, False),
    "operator_alert_loss_min_resources": (0, 1_000_000_000_000, False),
    "quiet_hours_galaxy_hit_budget": (0, 2000, False),
    "gate_probation_minutes": (0, 240, False),
    "min_free_fields_warning": (1, 1000, False),
    "min_colony_fields": (50, 600, False),
    "max_planets": (1, 50, False),
    "home_galaxy_sweeps_per_day": (0, 24, False),
    "home_galaxy_block_size": (1, 400, False),
    "inactive_refresh_daily_page_cap": (0, 400, False),
    "inactive_refresh_interval_hours": (1, 168, False),
    "galaxy_block_max_age_minutes": (5, 10080, False),
    "strategic_sweep_budget": (0, 400, False),
    "strategic_sweep_min_interval_minutes": (5, 1440, False),
    "strategic_sweep_min_spacia": (1, 16, False),
    "targeted_spacia_sweep_max_views_per_hour": (0, 120, False),
    "targeted_spacia_sweep_max_views_per_day": (0, 600, False),
    "targeted_spacia_max_galaxy_delta": (0, 13, False),
    "discovery_spies_per_hour": (0, 200, False),
    "discovery_max_scan_age_hours": (0, 720, False),
    "galaxy_sweep_interval_seconds": (30, 86400, False),
    "galaxy_sweep_pages": (1, 400, False),
    "galaxy_scan_refresh_pct": (0, 100, False),
    "reserved_spy_slots": (0, 10, False),
    "raid_cargo_max_transmitters": (0, 1_000_000, False),
    "alien_warship_max": (0, 100_000, False),
    "hot_planet_solar_temp_threshold": (-273, 1000, False),
    "fleet_save_fuel_reserve_spice": (0, 1_000_000_000_000, False),
    "escape_fuel_pad_floor_spice": (0, 1_000_000_000_000, False),
    "escape_fuel_lookahead_minutes": (0, 720, False),
    "colony_escape_reserve_max_per_planet": (0, 500, False),
    "hub_convoy_spice_floor": (0, 1_000_000_000_000, False),
    "hub_convoy_min_load": (0, 1_000_000_000_000, False),
    "hub_lender_convoy_cooldown_seconds": (0, 86_400, False),
    "merchant_pig_floor": (0, 1_000_000_000_000, False),
    "merchant_min_trade": (1, 1_000_000_000_000, False),
    "merchant_spice_reserve": (0, 1_000_000_000_000, False),
    "starbase_min_weapons_factory_level": (1, 50, False),
    "starbase_first_squadron": (0, 1000, False),
    "starbase_shipyard_max_planets": (0, 50, False),
    "starbase_save_min_docked": (1, 1000, False),
    "colony_escape_reserved_slots": (0, 5, False),
    "solar_cells_max_per_planet": (0, 100_000, False),
    "rubble_event_max_concurrent_slots": (0, 100, False),
    "recycler_transport_reserve": (0, 10_000, False),
    "inbox_sweep_hour_utc": (-1, 23, False),
    "christmas_gift_o_mat_hours": (2, 12, False),
}

_CONFIG_FLOAT_SPECS: dict[str, tuple[float | None, float | None]] = {
    "solar_vs_fusion_cost_ratio": (0.05, 5.0),
    "ai_resource_spare_pct": (0.0, 100.0),
    "payback_window_days": (0.0, 365.0),
    "economy_focus_growth_payback_days": (0.0, 365.0),
    "economy_focus_loan_starvation_hours": (0.0, 720.0),
    "ga_mutation_rate": (0.0, 1.0),
    "storage_warn_ratio": (0.1, 0.99),
    "blast_pig_iron_max_share": (0.1, 1.0),
    "combat_safety_margin": (1.0, 1000.0),
    "raid_min_loot_spice_eq": (0.0, 1e12),
    "attack_min_res_per_hour": (0.0, 1e12),
    "recycle_min_res_per_hour": (0.0, 1e12),
    "slot_reserve_sigma": (0.0, 5.0),
    "harvest_floor_raid_share": (0.0, 5.0),
    "harvest_floor_r_hi_share": (0.0, 5.0),
    "raid_cargo_fill_share": (0.05, 1.0),
    "raid_cargo_fast_payback_hours": (0.0, 336.0),
    "home_galaxy_min_page_delay_seconds": (0.0, 60.0),
    "home_galaxy_block_interval_minutes": (0.0, 1440.0),
    "galaxy_scan_click_delay_seconds": (0.2, 60.0),
    "galaxy_scan_click_jitter_seconds": (0.0, 30.0),
    "galaxy_scan_near_weight": (0.0, 20.0),
    "galaxy_scan_attack_weight": (0.0, 20.0),
    "starbase_queue_horizon_hours": (0.0, 48.0),
    "starbase_save_round_trip_hours": (1.0, 48.0),
    "merchant_pig_keep_hours": (0.0, 168.0),
    "transport_dispatch_delay_minutes": (0.0, 1440.0),
    "research_urplasma_lab_share": (0.0, 1.0),
    "research_max_idle_minutes": (0.0, 1440.0),
    "research_lab_upgrade_defer_hours": (0.0, 168.0),
}

_CONFIG_BOOL_KEYS: tuple[str, ...] = (
    "merchant_mode",
    "auto_throttle_blast_furnace",
    "allow_research",
    "allow_fleet_research",
    "allow_shipyard",
    "allow_multi_planet",
    "allow_fleetsave",
    "allow_galaxy_scan",
    "galaxy_scan_block_other_actions",
    "allow_raids",
    "raid_cargo_auto",
    "allow_alien_attacks",
    "alien_warship_auto",
    "allow_pvp_in_az",
    "allow_colonize",
    "planet_limit_from_universe",
    "opening_table_enabled",
    "allow_transport",
    "allow_transmitter",
    "allow_free_building_upgrades",
    "allow_synth_nodes",
    "space_pass_status_enabled",
    "space_pass_auto_claim",
    "inbox_sweep_delete_personal",
    "advent_calendar_auto_open",
    "christmas_gift_o_mat_auto",
    "christmas_auto_spend_auto",
    "merchant_auto",
    "merchant_recipe_balance",
    "forbid_planetary_solar",
    "galaxy_scan_explore_first",
    "galaxy_scan_all_galaxies",
    "spy_reserved_slots_only",
    "spy_via_galaxy_bar",
    "fleet_direct_planet_open",
    "ai_adaptive_execution",
    "ai_use_measured_travel_law",
    "ai_pig_build_value_enabled",
    "starbase_value_enabled",
    "ai_slot_saturation_enabled",
    "ai_accelerator_payback_enabled",
    "starbase_program_enabled",
    "starbase_sink_enabled",
    "starbase_colony_shipyards_enabled",
    "starbase_station_to_hub_enabled",
    "starbases_fly_missions",
    "station_combat_hulls_enabled",
    "starbase_standing_save_enabled",
    "hub_convoy_enabled",
    "hub_lender_enabled",
    "slot_yardstick_enabled",
    "flight_page_cost_enabled",
    "recycle_hit_price_enabled",
    "open_price_night_pricing",
    "event_calendar_enabled",
    "rubble_event_enabled",
    "rubble_event_bypass_low_cap",
    "teleporter_pair_auto",
    "browser_fresh_login_on_restart",
    "browser_restart_in_quiet_hours",
    "operator_alerts_enabled",
    "full_boost_enabled",
    "full_events_mode",
)


def validate_strict_float(
    name: str,
    val: object,
    *,
    min_val: float | None = None,
    max_val: float | None = None,
) -> float:
    """Strictly parse a config finite float field with legacy error wording."""
    if isinstance(val, bool) or val is None or isinstance(val, (Mapping, list, tuple, set, frozenset)):
        raise ApiRequestError(f"Config field {name!r} must be a finite number.", field=name)
    raw: int | float | str
    if isinstance(val, str):
        txt = val.strip()
        if not txt or not txt.isascii() or "_" in txt:
            raise ApiRequestError(f"Config field {name!r} must be a finite number.", field=name)
        raw = txt
    elif isinstance(val, (int, float)):
        raw = val
    else:
        raise ApiRequestError(f"Config field {name!r} must be a finite number.", field=name)
    try:
        parsed = float(raw)
    except (ValueError, TypeError, OverflowError) as exc:
        raise ApiRequestError(f"Config field {name!r} must be a finite number.", field=name) from exc
    if not math.isfinite(parsed):
        raise ApiRequestError(f"Config field {name!r} must be a finite number.", field=name)
    if min_val is not None and parsed < min_val:
        raise ApiRequestError(f"Config field {name!r} must be >= {min_val}.", field=name)
    if max_val is not None and parsed > max_val:
        raise ApiRequestError(f"Config field {name!r} must be <= {max_val}.", field=name)
    return parsed


def _validate_target_map(raw_cfg: Mapping[str, object], key: str, *, max_val: int, type_err: str) -> None:
    if key not in raw_cfg:
        return
    raw_targets = raw_cfg[key]
    if not isinstance(raw_targets, Mapping):
        raise ApiRequestError(type_err, field=key)
    for item_k, item_v in raw_targets.items():
        if not isinstance(item_k, str) or not item_k.strip():
            raise ApiRequestError(f"Config field {key!r} keys must be non-empty strings.", field=key)
        validate_strict_int(f"{key}.{item_k.strip()}", item_v, min_val=0, max_val=max_val, allow_none=False)


def _validate_str_enum_setting(raw_cfg: Mapping[str, object], key: str, valid_values: tuple[str, ...]) -> None:
    if key not in raw_cfg:
        return
    raw_val = raw_cfg[key]
    if not isinstance(raw_val, str) or not raw_val.strip():
        quoted = ", ".join(f"{v!r}" for v in valid_values)
        raise ApiRequestError(f"{key!r} must be a non-empty string ({quoted}).")
    norm_val = raw_val.strip().lower()
    if norm_val not in valid_values:
        raise ApiRequestError(f"Unsupported {key} {norm_val!r}; expected one of {valid_values}.")


_CONFIG_STR_ENUM_SPECS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("autonomy_profile", VALID_AUTONOMY_PROFILES),
    ("solar_cells_mode", VALID_SOLAR_CELLS_MODES),
    ("inactive_raid_stage", VALID_INACTIVE_RAID_STAGES),
    ("planner_valuation", VALID_PLANNER_VALUATIONS),
    ("economy_focus", VALID_ECONOMY_FOCUS_MODES),
    ("hub_lender_reserve_mode", VALID_HUB_LENDER_RESERVE_MODES),
    ("operator_alert_hostile_mode", VALID_OPERATOR_ALERT_HOSTILE_MODES),
)


def validate_config_patch(raw_cfg: Mapping[str, object], *, strict_bools: bool = True) -> None:
    """Validate an incoming `update_config` patch mapping against strict domain bounds."""
    if "planner_mode" in raw_cfg:
        raw_mode = raw_cfg["planner_mode"]
        if not isinstance(raw_mode, str) or not raw_mode.strip():
            raise ApiRequestError("'planner_mode' must be a non-empty string ('priority' or 'ai_planner').")
        try:
            normalize_planner_mode(raw_mode, strict=True)
        except ValueError as exc:
            raise ApiRequestError(str(redact_api_payload(exc))) from exc
    if "playstyle" in raw_cfg:
        raw_playstyle = raw_cfg["playstyle"]
        if not isinstance(raw_playstyle, str) or not raw_playstyle.strip():
            raise ApiRequestError("'playstyle' must be a non-empty string.")
    for enum_key, valid_vals in _CONFIG_STR_ENUM_SPECS:
        _validate_str_enum_setting(raw_cfg, enum_key, valid_vals)
    if "operator_quiet_hours_utc" in raw_cfg:
        try:
            normalize_quiet_hours_utc(raw_cfg["operator_quiet_hours_utc"])
        except ValueError as exc:
            raise ApiRequestError(str(redact_api_payload(exc)), field="operator_quiet_hours_utc") from exc
    for date_key in ("account_end_utc", "transmitter_hold_deadline_utc", "boost_day_start_utc"):
        if date_key in raw_cfg:
            raw_end = raw_cfg[date_key]
            if raw_end not in (None, ""):
                try:
                    normalize_account_end_utc(raw_end, strict=True, field_name=date_key)
                except ValueError as exc:
                    raise ApiRequestError(str(redact_api_payload(exc)), field=date_key) from exc
    for key, (lo, hi, allow_none) in _CONFIG_INT_SPECS.items():
        if key in raw_cfg:
            parsed_i = validate_strict_int(key, raw_cfg[key], min_val=lo, max_val=hi, allow_none=allow_none)
            if key == "christmas_gift_o_mat_hours" and parsed_i not in (2, 8, 12):
                raise ApiRequestError(
                    "Config field 'christmas_gift_o_mat_hours' must be 2, 8, or 12.",
                    field=key,
                )
    for pid_key in ("spy_dispatch_planet_id", "solar_cells_trial_planet_id"):
        if pid_key in raw_cfg and raw_cfg[pid_key] not in (None, ""):
            validate_strict_int(
                pid_key,
                raw_cfg[pid_key],
                min_val=0,
                max_val=2**63 - 1,
                allow_none=False,
            )
    for key, (f_lo, f_hi) in _CONFIG_FLOAT_SPECS.items():
        if key in raw_cfg:
            validate_strict_float(key, raw_cfg[key], min_val=f_lo, max_val=f_hi)
    if strict_bools:
        for key in _CONFIG_BOOL_KEYS:
            if key in raw_cfg and not isinstance(raw_cfg[key], bool):
                raise ApiRequestError(f"Config field {key!r} must be a boolean.", field=key)
    _validate_target_map(
        raw_cfg,
        "shipyard_targets",
        max_val=1_000_000_000,
        type_err="Config field 'shipyard_targets' must be a mapping of ship keys to integer counts.",
    )
    _validate_target_map(
        raw_cfg,
        "fleet_research_targets",
        max_val=100,
        type_err="Config field 'fleet_research_targets' must be a mapping of research keys to integer target levels.",
    )


def parse_sim_count_map(field_name: str, raw: object, *, max_val: int = 1_000_000_000) -> dict[str, int]:
    """Validate and coerce a combat simulator unit count mapping."""
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ApiRequestError(
            f"'simulate_combat' field {field_name!r} must be a mapping of unit keys to integer counts."
        )
    out: dict[str, int] = {}
    for key, val in raw.items():
        if not isinstance(key, str) or not key.strip():
            raise ApiRequestError(f"'simulate_combat' field {field_name!r} keys must be non-empty strings.")
        parsed = parse_command_int(f"{field_name}[{key!r}]", val, min_val=0, max_val=max_val)
        if parsed is None:
            raise ApiRequestError(f"Command parameter '{field_name}[{key!r}]' must be an integer.")
        out[key.strip()] = parsed
    return out
