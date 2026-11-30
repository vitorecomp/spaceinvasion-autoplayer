"""Parameter normalization and attack-income basis resolution for ``run_ai_planner``."""

from __future__ import annotations

from collections.abc import Mapping
import copy
from typing import Protocol, runtime_checkable

from backend.core.catalog import MERCHANT_RATES_IN_SPICE, SolarSettings, resolve_solar_params
from backend.core.catalog.solar_power import solar_settings_effective_key
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.config import safe_cfg_bool
from backend.core.economy_focus import (
    economy_focus_effective_key,
    resolve_economy_focus,
    resolve_growth_payback_days,
)
from backend.planner._accelerator_payback import (
    AcceleratorPaybackConfigLike,
    accelerator_payback_settings_effective_key,
)
from backend.planner._late_game_policy import (
    normalize_ai_focus_and_horizon,
    sync_late_game_horizon_into_params,
)
from backend.planner.ai._end_date import account_end_settings_effective_key, sync_end_date_into_params
from backend.planner.ai._event_horizon import capped_sim_attack_inputs
from backend.planner.ai._payback import (
    DEFAULT_PAYBACK_WINDOW_DAYS,
    PaybackConfigLike,
    PigValueConfigLike,
    dispatch_delay_settings_effective_key,
    extract_prev_starbase_prices,
    normalize_planner_valuation,
    payback_settings_effective_key,
    pig_build_value_effective_key,
)
from backend.planner.ai._points_valuation import (
    POINTS_VALUATION_MODE,
    RANK_DEFAULT_GA_GENERATIONS,
    RANK_DEFAULT_GA_POPULATION_SIZE,
)
from backend.planner.ai._problem_queues import TravelLawConfigLike, travel_law_settings_effective_key
from backend.planner.ai._sim_types import Vec4
from backend.planner.ai._types import (
    DEFAULT_AI_PLANNER_PARAMS,
    DEFAULT_MEDIAN_ROUND_TRIP_SECONDS,
    GENE_NAMES,
    UPPER_AI_PARAM_ALIASES,
)
from backend.planner.ai.telemetry import is_realized_income_basis
from backend.planner.ai.tuning import _parse_warm_start_genes
from backend.planner.config_optimizer import RESOURCE_KEYS, normalize_planet_names_map


def _apply_rank_ga_defaults(merged: dict[str, object], explicit_keys: set[str]) -> None:
    if merged.get("economy_focus") != "rank":
        return
    if "ga_population_size" not in explicit_keys:
        merged["ga_population_size"] = min(
            coerce_int(merged["ga_population_size"], 10), RANK_DEFAULT_GA_POPULATION_SIZE
        )
    if "ga_generations" not in explicit_keys:
        merged["ga_generations"] = min(coerce_int(merged["ga_generations"], 6), RANK_DEFAULT_GA_GENERATIONS)
    pop_i = coerce_int(merged["ga_population_size"], RANK_DEFAULT_GA_POPULATION_SIZE)
    merged["ga_elite_count"] = max(1, min(coerce_int(merged["ga_elite_count"], 2), pop_i - 1))


def _normalize_ai_params(
    raw_params: Mapping[str, object] | None, *, starbase_config: object | None = None
) -> dict[str, object]:
    """Normalize and clamp AI-Planner parameter overrides against ``DEFAULT_AI_PLANNER_PARAMS``."""
    merged: dict[str, object] = copy.deepcopy(DEFAULT_AI_PLANNER_PARAMS)
    base_spare = merged["resource_spare_percent"]
    spare_dict: dict[str, float] = (
        {r: coerce_finite_float(base_spare.get(r), 10.0) for r in RESOURCE_KEYS}
        if isinstance(base_spare, Mapping)
        else {r: 10.0 for r in RESOURCE_KEYS}
    )
    explicit_keys: set[str] = set()
    if isinstance(raw_params, Mapping):
        for raw_key, raw_val in raw_params.items():
            key = UPPER_AI_PARAM_ALIASES.get(str(raw_key), str(raw_key))
            if key == "resource_spare_percent" and isinstance(raw_val, Mapping):
                spare_dict = {r: coerce_finite_float(raw_val.get(r), spare_dict[r]) for r in RESOURCE_KEYS}
                merged[key] = spare_dict
            elif raw_val is None and key in ("fleet_command_center_level", "attacks_per_day"):
                merged[key] = None
            elif raw_val is not None:
                merged[key] = raw_val
                explicit_keys.add(key)

    merged["reward_weeks"] = coerce_int(merged["reward_weeks"], 26)
    merged["weekly_discount"] = coerce_finite_float(merged["weekly_discount"], 0.90)
    merged["resource_spare_percent"] = {r: float(spare_dict[r]) for r in RESOURCE_KEYS}
    fc_raw, apd_raw = merged["fleet_command_center_level"], merged["attacks_per_day"]
    merged["fleet_command_center_level"] = None if fc_raw is None else coerce_int(fc_raw, 0)
    merged["attacks_per_day"] = None if apd_raw is None else coerce_finite_float(apd_raw, 0.0)
    merged["scarcity_focus"] = coerce_finite_float(merged["scarcity_focus"], 1.0)
    merged["critical_queue_share"] = coerce_finite_float(merged["critical_queue_share"], 0.9)
    merged["patience"] = coerce_finite_float(merged["patience"], 0.25)
    merged["speed_weight"] = coerce_finite_float(merged["speed_weight"], 1.5)
    merged["revalue_every_steps"] = max(1, coerce_int(merged["revalue_every_steps"], 25))
    merged["search_tolerance"] = max(0.0, coerce_finite_float(merged["search_tolerance"], 0.01))
    pop_size = max(2, coerce_int(merged["ga_population_size"], 10))
    merged["ga_population_size"] = pop_size
    merged["ga_generations"] = max(0, coerce_int(merged["ga_generations"], 6))
    merged["ga_tournament_size"] = max(1, coerce_int(merged["ga_tournament_size"], 3))
    merged["ga_crossover_rate"] = coerce_finite_float(merged["ga_crossover_rate"], 0.9)
    merged["ga_mutation_rate"] = coerce_finite_float(merged["ga_mutation_rate"], 0.3)
    merged["ga_elite_count"] = max(1, min(coerce_int(merged["ga_elite_count"], 2), pop_size - 1))
    merged["ga_random_seed"] = coerce_int(merged["ga_random_seed"], 20261117)
    merged["pad_generic_colonies"] = bool(merged["pad_generic_colonies"])
    merged["transport_dispatch_delay_minutes"] = min(
        1440.0, max(0.0, coerce_finite_float(merged.get("transport_dispatch_delay_minutes"), 30.0))
    )
    merged["ai_use_measured_travel_law"] = safe_cfg_bool(merged.get("ai_use_measured_travel_law"), True)
    merged["ai_pig_build_value_enabled"] = safe_cfg_bool(merged.get("ai_pig_build_value_enabled"), True)
    merged["ai_slot_saturation_enabled"] = safe_cfg_bool(merged.get("ai_slot_saturation_enabled"), True)
    merged["ai_accelerator_payback_enabled"] = safe_cfg_bool(merged.get("ai_accelerator_payback_enabled"), True)
    merged["planner_valuation"] = normalize_planner_valuation(merged.get("planner_valuation"))
    normalize_ai_focus_and_horizon(
        merged,
        raw_params if isinstance(raw_params, Mapping) else {},
        starbase_config=starbase_config,
        explicit_weeks=("reward_weeks" in explicit_keys),
        explicit_discount=("weekly_discount" in explicit_keys),
        default_payback_days=DEFAULT_PAYBACK_WINDOW_DAYS,
    )
    _apply_rank_ga_defaults(merged, explicit_keys)
    if "warm_start_genes" in merged:
        parsed_warm = _parse_warm_start_genes(merged.get("warm_start_genes"))
        if parsed_warm is not None:
            merged["warm_start_genes"] = {
                name: round(float(g), 6) for name, g in zip(GENE_NAMES, parsed_warm, strict=False)
            }
        else:
            merged.pop("warm_start_genes", None)
    solar_keys = (
        "solar_cells_mode",
        "solar_cells_trial_planet_id",
        "solar_vs_fusion_cost_ratio",
        "solar_cells_max_per_planet",
    )
    explicit_solar = isinstance(raw_params, Mapping) and any(k in raw_params for k in solar_keys)
    if explicit_solar or any(k in merged for k in solar_keys):
        solar_cfg = resolve_solar_params(merged)
        if solar_cfg.mode == "off" and not (isinstance(raw_params, Mapping) and "solar_cells_mode" in raw_params):
            for s_key in solar_keys:
                merged.pop(s_key, None)
        else:
            merged["solar_cells_mode"] = solar_cfg.mode
            merged["solar_cells_trial_planet_id"] = solar_cfg.trial_planet_id
            merged["solar_vs_fusion_cost_ratio"] = solar_cfg.vs_fusion_cost_ratio
            merged["solar_cells_max_per_planet"] = solar_cfg.max_per_planet
    return merged


def resolve_attack_income_basis(
    telemetry: Mapping[str, object], cfg: Mapping[str, object]
) -> tuple[dict[str, float], dict[str, float], dict[str, float], float, int, bool, float, bool, str]:
    """Compute fixed vs per-slot attack income dictionaries and pace attribution label."""
    raw_ml = telemetry.get("median_loot")
    raw_median_loot: Mapping[str, object] = raw_ml if isinstance(raw_ml, Mapping) else {}
    median_loot = {r: max(0.0, coerce_finite_float(raw_median_loot.get(r), 0.0)) for r in RESOURCE_KEYS}
    median_rt = coerce_finite_float(
        telemetry.get("median_round_trip_seconds", telemetry.get("median_round_trip_sec")),
        DEFAULT_MEDIAN_ROUND_TRIP_SECONDS,
    )
    if median_rt <= 0.0:
        median_rt = DEFAULT_MEDIAN_ROUND_TRIP_SECONDS
    sample_count = coerce_int(telemetry.get("sample_count", telemetry.get("attacks_in_history")), -1)
    has_active_loot = (sample_count > 0) or (sample_count < 0 and any(v > 0.0 for v in median_loot.values()))
    per_slot_hour = (3600.0 / median_rt) if (has_active_loot and median_rt > 0.0) else 0.0
    raw_realized_slot = telemetry.get("income_per_slot_per_hour")
    apd = cfg.get("attacks_per_day")
    use_realized = apd is None and is_realized_income_basis(telemetry) and isinstance(raw_realized_slot, Mapping)
    fixed_cc = cfg.get("fleet_command_center_level")
    if isinstance(fixed_cc, int) and fixed_cc < 0:
        raise ValueError(f"fleet_command_center_level must be >= 0 or None, got {fixed_cc!r}")

    if use_realized and isinstance(raw_realized_slot, Mapping):
        slot_inc = {r: max(0.0, coerce_finite_float(raw_realized_slot.get(r), 0.0)) for r in RESOURCE_KEYS}
        fixed_inc = {r: 0.0 for r in RESOURCE_KEYS}
        pace_set_by = (
            "realized loot and recycling per Fleet base (b10) slot"
            if fixed_cc is None
            else f"realized loot and recycling per fleet_command_center_level ({fixed_cc}) slot"
        )
    elif apd is None:
        slot_inc = {r: median_loot[r] * per_slot_hour for r in RESOURCE_KEYS}
        fixed_inc = {r: 0.0 for r in RESOURCE_KEYS}
        pace_set_by = (
            "Fleet base (b10) slots x median round-trip"
            if fixed_cc is None
            else f"fleet_command_center_level ({fixed_cc}) x median round-trip"
        )
    else:
        per_day = max(0.0, coerce_finite_float(apd, 0.0))
        slot_inc = {r: 0.0 for r in RESOURCE_KEYS}
        fixed_inc = {r: median_loot[r] * per_day / 24.0 for r in RESOURCE_KEYS}
        pace_set_by = "attacks_per_day"
    return (
        fixed_inc,
        slot_inc,
        median_loot,
        median_rt,
        sample_count,
        has_active_loot,
        per_slot_hour,
        use_realized,
        pace_set_by,
    )


def merchant_price_weights() -> Vec4:
    """Return per-unit Spice equivalents for Pig iron, Metal, Kryptonite, and Spice."""
    mr = MERCHANT_RATES_IN_SPICE
    return (
        1.0 / float(mr["pig_iron"]),
        1.0 / float(mr["metal"]),
        1.0 / float(mr["kryptonite"]),
        1.0 / float(mr["spice"]),
    )


def resolve_plan_policy_settings(
    cfg: Mapping[str, object], target_config: Mapping[str, object]
) -> tuple[SolarSettings | None, str, float, bool]:
    """Resolve solar settings, valuation mode, payback horizon hours, and travel-law flag."""
    solar_settings: SolarSettings | None = resolve_solar_params(cfg) if "solar_cells_mode" in cfg else None
    if solar_settings is None:
        raw_tc_meta = target_config.get("meta_parameters") if isinstance(target_config, Mapping) else None
        if isinstance(raw_tc_meta, Mapping) and "solar_cells_mode" in raw_tc_meta:
            solar_settings = resolve_solar_params(raw_tc_meta)
    if cfg.get("economy_focus") == "rank":
        return solar_settings, POINTS_VALUATION_MODE, 0.0, safe_cfg_bool(cfg.get("ai_use_measured_travel_law"), True)
    val_mode = str(cfg["planner_valuation"])
    pb_days = coerce_finite_float(cfg["payback_window_days"], 14.0)
    pb_hours = pb_days * 24.0 if (val_mode == "starbase" and pb_days > 0.0) else 0.0
    return solar_settings, val_mode, pb_hours, safe_cfg_bool(cfg.get("ai_use_measured_travel_law"), True)


@runtime_checkable
class SlotSaturationConfigLike(Protocol):
    """Structural config interface exposing ``ai_slot_saturation_enabled``."""

    ai_slot_saturation_enabled: bool


def slot_saturation_settings_effective_key(source: object) -> bool:
    """Return canonical ``ai_slot_saturation_enabled`` switch (legacy missing key -> ``False``)."""
    if isinstance(source, SlotSaturationConfigLike):
        return bool(source.ai_slot_saturation_enabled)
    if isinstance(source, Mapping):
        return (
            safe_cfg_bool(source.get("ai_slot_saturation_enabled"), True)
            if "ai_slot_saturation_enabled" in source
            else False
        )
    return False


def sync_ai_policy_params(target: dict[str, object], cfg: object, active_ai: Mapping[str, object] | None) -> None:
    """Sync runtime strategy valuation, travel law, Pig value, and prior prices into job params."""
    if isinstance(cfg, PaybackConfigLike):
        val, win = payback_settings_effective_key(cfg)
        target["planner_valuation"] = val
        target["payback_window_days"] = win
    target["economy_focus"] = resolve_economy_focus(cfg)
    target["economy_focus_growth_payback_days"] = resolve_growth_payback_days(cfg)
    if isinstance(cfg, TravelLawConfigLike):
        target["ai_use_measured_travel_law"] = travel_law_settings_effective_key(cfg)
    if isinstance(cfg, PigValueConfigLike):
        target["ai_pig_build_value_enabled"] = pig_build_value_effective_key(cfg)
        target["transport_dispatch_delay_minutes"] = dispatch_delay_settings_effective_key(cfg)
    if isinstance(cfg, SlotSaturationConfigLike):
        target["ai_slot_saturation_enabled"] = slot_saturation_settings_effective_key(cfg)
    if isinstance(cfg, AcceleratorPaybackConfigLike):
        target["ai_accelerator_payback_enabled"] = accelerator_payback_settings_effective_key(cfg)
    sync_end_date_into_params(target, cfg)
    if isinstance(cfg, PaybackConfigLike):
        sync_late_game_horizon_into_params(target)
    prev_prices = extract_prev_starbase_prices(active_ai)
    if prev_prices is not None:
        target["prev_starbase_prices"] = prev_prices


def resolve_runner_slot_saturation(cfg: Mapping[str, object]) -> tuple[int | None, bool]:
    """Return `(fixed_command_center_level, slot_saturation_enabled)` for `run_ai_planner`."""
    fixed_cc = (
        coerce_int(cfg["fleet_command_center_level"], 0) if cfg["fleet_command_center_level"] is not None else None
    )
    sat_enabled = (
        safe_cfg_bool(cfg.get("ai_slot_saturation_enabled"), True)
        and cfg.get("attacks_per_day") is None
        and fixed_cc is None
    )
    return fixed_cc, sat_enabled


def resolve_runner_sim_attack(
    problem: Mapping[str, object],
    default_fixed: Mapping[str, float],
    sat_enabled: bool,
) -> Mapping[str, float]:
    """Return fixed hourly attack income dict passed to ``EmpirePathSimulator``."""
    raw_sat = problem.get("slot_saturation_fixed_attack")
    if sat_enabled and isinstance(raw_sat, (list, tuple)) and len(raw_sat) == 4:
        return {rk: coerce_finite_float(rv, 0.0) for rk, rv in zip(RESOURCE_KEYS, raw_sat, strict=True)}
    return default_fixed


def resolve_runner_sim_attack_pair(
    problem: dict[str, object],
    default_fixed: Mapping[str, float],
    default_slot: Mapping[str, float],
    *,
    sat_enabled: bool,
    eff_weeks: int,
    horizon_cap_hours: float | None,
) -> tuple[Mapping[str, float], Mapping[str, float]]:
    """Return event-horizon-capped `(fixed_attack, slot_attack)` dicts for ``EmpirePathSimulator``."""
    raw_fixed = resolve_runner_sim_attack(problem, default_fixed, sat_enabled)
    horizon_h = horizon_cap_hours if horizon_cap_hours is not None else float(eff_weeks) * 168.0
    return capped_sim_attack_inputs(problem, raw_fixed, default_slot, sat_enabled=sat_enabled, horizon_hours=horizon_h)


def resolve_runner_planet_names(params: Mapping[str, object] | None) -> dict[str, str] | None:
    """Merge ``custom_planet_names`` and ``planet_names`` from runner ``params``."""
    if not isinstance(params, Mapping):
        return None
    names: dict[str, str] = {}
    names.update(normalize_planet_names_map(params.get("custom_planet_names")))
    names.update(normalize_planet_names_map(params.get("planet_names")))
    return names or None


def resolve_runner_spare_map(cfg: Mapping[str, object]) -> dict[str, float]:
    """Return float ``resource_spare_percent`` mapping extracted from normalized ``cfg``."""
    raw_spare = cfg.get("resource_spare_percent")
    return (
        {str(k): coerce_finite_float(v, 10.0) for k, v in raw_spare.items()} if isinstance(raw_spare, Mapping) else {}
    )


def detect_ai_config_drift(eff_cfg: object, meta_p: object) -> str | None:
    """Return the first AI-Planner policy drift reason comparing live config to saved plan meta."""
    for key_fn, reason in (
        (solar_settings_effective_key, "solar_cells_config_changed"),
        (economy_focus_effective_key, "economy_focus_changed"),
        (payback_settings_effective_key, "payback_config_changed"),
        (travel_law_settings_effective_key, "travel_law_config_changed"),
        (pig_build_value_effective_key, "pig_value_config_changed"),
        (dispatch_delay_settings_effective_key, "dispatch_delay_config_changed"),
        (slot_saturation_settings_effective_key, "slot_saturation_config_changed"),
        (accelerator_payback_settings_effective_key, "accelerator_payback_config_changed"),
        (account_end_settings_effective_key, "end_date_config_changed"),
    ):
        if key_fn(eff_cfg) != key_fn(meta_p):
            return reason
    return None


def extract_plan_speedup_factor(active_result: object) -> float | None:
    """Return positive saved ``speedup_factor`` from an AI-Planner result, or ``None`` for legacy plans."""
    if not isinstance(active_result, Mapping):
        return None
    for key in ("meta_parameters", "summary"):
        section = active_result.get(key)
        if isinstance(section, Mapping) and "speedup_factor" in section:
            raw = section.get("speedup_factor")
            if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                val = coerce_finite_float(raw, 0.0)
                if val > 0.0:
                    return val
    return None


@runtime_checkable
class _SpeedupStateLike(Protocol):
    @property
    def speedup_factor(self) -> float | None: ...


def detect_ai_speedup_drift(state: object, active_result: object) -> str | None:
    """Return ``'speedup_factor_changed'`` when live ``state.speedup_factor`` differs from the saved plan."""
    plan_sp = extract_plan_speedup_factor(active_result)
    if plan_sp is None or not isinstance(state, _SpeedupStateLike):
        return None
    raw_live = state.speedup_factor
    if not isinstance(raw_live, (int, float)) or isinstance(raw_live, bool):
        return None
    live_sp = coerce_finite_float(raw_live, 0.0)
    if live_sp > 0.0 and abs(live_sp - plan_sp) > 1e-6:
        return "speedup_factor_changed"
    return None
