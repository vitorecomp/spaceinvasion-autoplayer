"""Shared Starbase/Merchant +1 Fleet base (b10) payback evaluation and CO goal hold formatting."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math

from backend.core import catalog as game_data
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.config import StrategyConfig
from backend.core.model import GameState, normalize_planet_type
from backend.planner._starbase_prices import PriceVec4, coerce_price_vector, compute_starbase_price_vector

_FLOW_BLDG_KEYS: tuple[str, ...] = ("b1", "b2", "b3", "b4", "b5", "b6")
_MINE_FLOW_KEYS: frozenset[str] = frozenset({"b1", "b2", "b3", "b4"})
_RES_KEYS: tuple[str, str, str, str] = ("pig_iron", "metal", "kryptonite", "spice")


@dataclass(frozen=True)
class B10PaybackVerdict:
    """Payback evaluation result for upgrading Fleet base (``b10``) by +1 level."""

    passes: bool
    payback_days: float | None
    window_days: float
    valuation_mode: str
    share: float
    marginal_vec4: PriceVec4
    credited_vec4: PriceVec4
    added_value_per_hour: float
    cost_value: float
    duration_hours: float
    reason: str


def _resolve_speedup(state: object, speedup_factor: float | None) -> float:
    if speedup_factor is not None:
        val = coerce_finite_float(speedup_factor, 0.0)
        if math.isfinite(val) and val > 0.0:
            return val
    raw_sf = getattr(state, "speedup_factor", None) if state is not None else None
    val_sf = coerce_finite_float(raw_sf, 0.0)
    if math.isfinite(val_sf) and val_sf > 0.0:
        return val_sf
    rs = getattr(state, "raid_stats", None) if state is not None else None
    if isinstance(rs, Mapping):
        val_rs = coerce_finite_float(rs.get("speedup_factor"), 0.0)
        if math.isfinite(val_rs) and val_rs > 0.0:
            return val_rs
    return 1.0


def _planet_levels_map(planet: object) -> dict[str, int]:
    if isinstance(planet, Mapping):
        raw = planet.get("levels") or planet.get("buildings") or planet.get("built_levels")
        if isinstance(raw, Mapping):
            return {str(k): max(0, coerce_int(v, 0)) for k, v in raw.items()}
        return {}
    raw_b = getattr(planet, "buildings", None)
    if isinstance(raw_b, Mapping):
        return {str(k): max(0, coerce_int(v, 0)) for k, v in raw_b.items()}
    return {}


def _planet_pig_stock(planet: object) -> float:
    res = getattr(planet, "resources", None)
    if res is None and isinstance(planet, Mapping):
        res = planet.get("resources")
    if isinstance(res, Mapping):
        return max(0.0, coerce_finite_float(res.get("pig_iron"), 0.0))
    if isinstance(res, Sequence) and not isinstance(res, (str, bytes)) and res:
        return max(0.0, coerce_finite_float(res[0], 0.0))
    return max(0.0, coerce_finite_float(getattr(res, "pig_iron", 0.0), 0.0))


def _state_research_levels(state: object) -> dict[str, int]:
    raw = getattr(state, "researches", None) if state is not None else None
    if isinstance(raw, Mapping):
        return {str(k): max(0, coerce_int(v, 0)) for k, v in raw.items()}
    return {}


def _won_loot_24h_per_hour(state: object, telemetry: Mapping[str, object] | None) -> PriceVec4:
    src: Mapping[str, object] | None = None
    if isinstance(telemetry, Mapping) and isinstance(telemetry.get("won_loot_24h"), Mapping):
        raw_t = telemetry.get("won_loot_24h")
        src = raw_t if isinstance(raw_t, Mapping) else None
    else:
        rs = getattr(state, "raid_stats", None) if state is not None else None
        if isinstance(rs, Mapping) and isinstance(rs.get("won_loot_24h"), Mapping):
            raw_r = rs.get("won_loot_24h")
            src = raw_r if isinstance(raw_r, Mapping) else None
    if src is None:
        return (0.0, 0.0, 0.0, 0.0)
    return (
        max(0.0, coerce_finite_float(src.get("pig_iron"), 0.0)) / 24.0,
        max(0.0, coerce_finite_float(src.get("metal"), 0.0)) / 24.0,
        max(0.0, coerce_finite_float(src.get("kryptonite"), 0.0)) / 24.0,
        max(0.0, coerce_finite_float(src.get("spice"), 0.0)) / 24.0,
    )


def _merchant_weights() -> PriceVec4:
    rates = game_data.MERCHANT_RATES_IN_SPICE
    return (
        1.0 / max(1.0, float(rates.get("pig_iron", 1000.0))),
        1.0 / max(1.0, float(rates.get("metal", 400.0))),
        1.0 / max(1.0, float(rates.get("kryptonite", 300.0))),
        1.0 / max(1.0, float(rates.get("spice", 100.0))),
    )


def _collect_empire_starbase_flows(
    state: object,
    speedup: float,
    res: Mapping[str, int],
) -> tuple[float, float, float, float, float, list[dict[str, object]]]:
    from backend.planner.config_optimizer.catalog_math import (
        building_level_flows,
        solar_cell_energy_per_unit,
        technology_multiplier,
    )
    from backend.planner.config_optimizer.constants import PRODUCTION_FLOW_KEYS

    r1, r2 = res.get("r1", 0), res.get("r2", 0)
    r2_mult = float(technology_multiplier("r2", r2))
    flow_cache: dict[tuple[str, int, int], tuple[float, ...]] = {}
    mined_pig = b2_cap = kry_hr = spice_hr = spare_pig_stock = 0.0
    problem_planets: list[dict[str, object]] = []
    for p in getattr(state, "planets", None) or ():
        if normalize_planet_type(p) != "normal":
            continue
        lvls = _planet_levels_map(p)
        temp = coerce_int(getattr(p, "temperature", 0), 0)
        ships = getattr(p, "ships", None)
        solar = max(0, coerce_int(ships.get("s9"), 0)) if isinstance(ships, Mapping) else 0
        spare_pig_stock += _planet_pig_stock(p)
        totals = [0.0] * len(PRODUCTION_FLOW_KEYS)
        for bk in _FLOW_BLDG_KEYS:
            lvl = lvls.get(bk, 0)
            if lvl <= 0:
                continue
            ck = (bk, lvl, temp)
            flows = flow_cache.get(ck)
            if flows is None:
                ctx = {
                    "speedup_factor": speedup,
                    "planet_temperature_c": temp,
                    "r1_mining_tech": r1 if bk in _MINE_FLOW_KEYS else 0,
                    "r2_energy_tech": r2,
                }
                flows = flow_cache[ck] = tuple(float(v) for v in building_level_flows(bk, lvl, ctx))
            for pos, fv in enumerate(flows):
                totals[pos] += fv
        if solar > 0:
            totals[6] += float(solar) * float(solar_cell_energy_per_unit(temp)) * r2_mult
        pwr = min(1.0, totals[6] / totals[7]) if totals[7] > 0.0 else 1.0
        mined_pig += totals[0] * pwr
        b2_cap += totals[1] * pwr
        kry_hr += totals[2] * pwr
        spice_hr += totals[3] * pwr - totals[5]
        problem_planets.append(
            {
                "founded": True,
                "levels": lvls,
                "target_levels": dict(lvls),
                "temperature_c": temp,
                "solar_cells": solar,
                "resources": (_planet_pig_stock(p), 0.0, 0.0, 0.0),
            }
        )
    return mined_pig, b2_cap, kry_hr, spice_hr, spare_pig_stock, problem_planets


def resolve_state_payback_weights(
    state: object,
    *,
    telemetry: Mapping[str, object] | None = None,
    valuation_mode: str = "starbase",
    payback_window_days: float = 14.0,
    speedup_factor: float | None = None,
    starbase_prices: object = None,
    prev_starbase_prices: object = None,
) -> tuple[str, PriceVec4, float]:
    """Return ``(normalized_valuation_mode, price_weights_4, effective_payback_window_hours)``."""
    raw_mode = str(valuation_mode or "starbase").strip().lower()
    mode = raw_mode if raw_mode in ("merchant", "starbase") else "starbase"
    if mode != "starbase":
        return "merchant", _merchant_weights(), 0.0

    win_days = max(0.0, coerce_finite_float(payback_window_days, 14.0))
    pb_hours = win_days * 24.0
    explicit = coerce_price_vector(starbase_prices)
    if explicit is not None:
        return "starbase", explicit, pb_hours

    from backend.planner._starbase_pig_value import (
        compute_build_pig_unblock_value,
        compute_hub_metal_reserve_shortfall,
    )

    speedup = _resolve_speedup(state, speedup_factor)
    res = _state_research_levels(state)
    mined_pig, b2_cap, kry_hr, spice_hr, spare_pig_stock, problem_planets = _collect_empire_starbase_flows(
        state, speedup, res
    )

    if not problem_planets or max(b2_cap, kry_hr, spice_hr) <= 0.0:
        rs = getattr(state, "raid_stats", None) if state is not None else None
        if isinstance(rs, Mapping):
            cached = coerce_price_vector(rs.get("starbase_value_weights"))
            if cached is not None:
                return "starbase", cached, pb_hours

    won_24h = _won_loot_24h_per_hour(state, telemetry)
    base_w, _ = compute_starbase_price_vector(
        mined_pig_per_hour=mined_pig,
        b2_metal_cap_per_hour=b2_cap,
        kryptonite_per_hour=kry_hr,
        spice_per_hour=spice_hr,
        spare_pig_stock=spare_pig_stock,
        won_loot_24h_per_hour=won_24h,
        blend=1.0,
    )
    pseudo_problem: dict[str, object] = {
        "speedup_factor": speedup,
        "research_levels": res,
        "planets": problem_planets,
    }
    build_pig_val = compute_build_pig_unblock_value(
        pseudo_problem,
        weights_123=(base_w[1], base_w[2], base_w[3]),
        empire_pig_supply_hr=mined_pig + spare_pig_stock / 24.0,
        b2_metal_cap_per_hour=b2_cap,
        payback_window_hours=pb_hours,
        has_end_date=False,
    )
    sb_cfg = StrategyConfig(planner_valuation="starbase", payback_window_days=win_days)
    shortfall = compute_hub_metal_reserve_shortfall(state, sb_cfg) if isinstance(state, GameState) else 0.0
    final_w, _ = compute_starbase_price_vector(
        mined_pig_per_hour=mined_pig,
        b2_metal_cap_per_hour=b2_cap,
        kryptonite_per_hour=kry_hr,
        spice_per_hour=spice_hr,
        spare_pig_stock=spare_pig_stock,
        won_loot_24h_per_hour=won_24h,
        prev_prices=prev_starbase_prices,
        build_pig_value=build_pig_val,
        hub_metal_reserve_shortfall=shortfall,
        blend_zero_pig=True,
    )
    return "starbase", final_w, pb_hours


def b10_upgrade_cost_and_duration(
    planet: object,
    target_level: int,
    *,
    state: object = None,
    speedup_factor: float | None = None,
) -> tuple[PriceVec4, float]:
    """Return ``(cost4, duration_hours)`` for building ``b10`` at ``target_level``."""
    from backend.planner.config_optimizer.catalog_math import (
        build_monotonic_base_times,
        building_levels_map,
        building_time_divisor,
        full_cost,
    )

    lvl = max(1, int(target_level))
    cost_map = full_cost(game_data.building_cost(10, lvl))
    cost4: PriceVec4 = (
        float(cost_map["pig_iron"]),
        float(cost_map["metal"]),
        float(cost_map["kryptonite"]),
        float(cost_map["spice"]),
    )
    lvls = _planet_levels_map(planet)
    b7 = lvls.get("b7", 0)
    b17 = lvls.get("b17", 0)
    speedup = _resolve_speedup(state, speedup_factor)
    base_times = build_monotonic_base_times(building_levels_map(10), lvl)
    div = building_time_divisor(b7, b17, speedup)
    duration_hours = float(base_times.get(lvl, 0.0)) / (3600.0 * div)
    return cost4, duration_hours


def evaluate_b10_payback(
    *,
    state: object,
    planet: object,
    target_level: int,
    share: float,
    marginal_vec4: PriceVec4,
    telemetry: Mapping[str, object] | None = None,
    valuation_mode: str = "starbase",
    payback_window_days: float = 14.0,
    speedup_factor: float | None = None,
    starbase_prices: object = None,
    prev_starbase_prices: object = None,
    keep_fraction: float = 0.90,
    reason_if_empty: str = "no_samples_at_cap",
) -> B10PaybackVerdict:
    """Compute Starbase/Merchant payback verdict for +1 ``b10`` using ``keep * share * marginal_vec4``.

    ``keep_fraction`` defaults to ``0.90`` to match ``DEFAULT_AI_PLANNER_PARAMS["resource_spare_percent"]`` (10%).
    """
    eff_share = min(1.0, max(0.0, coerce_finite_float(share, 0.0)))
    keep = min(1.0, max(0.0, coerce_finite_float(keep_fraction, 0.90)))
    mode, weights, pb_hours = resolve_state_payback_weights(
        state,
        telemetry=telemetry,
        valuation_mode=valuation_mode,
        payback_window_days=payback_window_days,
        speedup_factor=speedup_factor,
        starbase_prices=starbase_prices,
        prev_starbase_prices=prev_starbase_prices,
    )
    win_days = pb_hours / 24.0 if mode == "starbase" else 0.0
    cost4, dur_h = b10_upgrade_cost_and_duration(planet, target_level, state=state, speedup_factor=speedup_factor)
    cost_val = sum(weights[i] * cost4[i] for i in range(4))
    credited: PriceVec4 = (
        eff_share * keep * marginal_vec4[0],
        eff_share * keep * marginal_vec4[1],
        eff_share * keep * marginal_vec4[2],
        eff_share * keep * marginal_vec4[3],
    )
    added = sum(weights[i] * credited[i] for i in range(4))
    if eff_share <= 0.0:
        return B10PaybackVerdict(
            False, None, win_days, mode, 0.0, marginal_vec4, credited, added, cost_val, dur_h, reason_if_empty
        )
    if added <= 0.0 or not math.isfinite(added):
        return B10PaybackVerdict(
            False, None, win_days, mode, eff_share, marginal_vec4, credited, 0.0, cost_val, dur_h, "no_measured_yield"
        )
    pb_h = max(0.0, dur_h) + (cost_val / added if cost_val > 0.0 else 0.0)
    pb_d = round(pb_h / 24.0, 2) if math.isfinite(pb_h) else None
    passes = (pb_hours <= 0.0) or (pb_h <= pb_hours)
    return B10PaybackVerdict(
        passes=passes,
        payback_days=pb_d,
        window_days=win_days,
        valuation_mode=mode,
        share=eff_share,
        marginal_vec4=marginal_vec4,
        credited_vec4=credited,
        added_value_per_hour=added,
        cost_value=cost_val,
        duration_hours=dur_h,
        reason="ok" if passes else "payback_exceeds_window",
    )


def format_b10_hold_reason(
    *,
    wanted_b10: int,
    target_b10: int,
    samples: int,
    min_samples: int,
    sat_samples: int,
    usable_slots: int,
    mean_flights: float,
    peak_flights: int,
    window_hours: float = 48.0,
    payback: B10PaybackVerdict | None = None,
) -> str:
    """Format concise human-readable reason when ``misc_building_levels.b10`` minimum is held."""
    if wanted_b10 <= target_b10:
        return ""
    win_h = max(1, int(round(window_hours)))
    if samples < min_samples:
        return (
            f"Minimum {wanted_b10}, held at {target_b10}: "
            f"{samples}/{min_samples} running samples at {usable_slots} usable slots in {win_h} h"
        )
    if sat_samples <= 0:
        return (
            f"Minimum {wanted_b10}, held at {target_b10}: "
            f"mean {mean_flights:.1f} / peak {peak_flights} of {usable_slots} usable slots in {win_h} h"
        )
    pct = 100.0 * sat_samples / max(1, samples)
    base = (
        f"Minimum {wanted_b10}, held at {target_b10}: "
        f"{sat_samples}/{samples} ({pct:.0f}%) at {usable_slots} usable slots in {win_h} h"
    )
    if payback is not None and not payback.passes:
        if payback.payback_days is not None and payback.window_days > 0.0:
            return f"{base}; +1 payback {payback.payback_days:.1f}d > {payback.window_days:.0f}d"
        if payback.reason == "no_measured_yield":
            return f"{base}; +1 has no measured slot yield"
    return base


__all__ = [
    "B10PaybackVerdict",
    "b10_upgrade_cost_and_duration",
    "evaluate_b10_payback",
    "format_b10_hold_reason",
    "resolve_state_payback_weights",
]
