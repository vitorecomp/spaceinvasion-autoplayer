"""Starbase bottleneck resource pricing, empire-Pig valuation adjustment, and order-time payback gating."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math
from typing import Protocol, runtime_checkable

from backend.core.coercion import coerce_finite_float, coerce_int
from backend.planner.ai._sim_types import SimulatorView, Vec4, int_mapping
from backend.planner.config_optimizer import (
    PRODUCTION_FLOW_KEYS,
    RESOURCE_KEYS,
    building_level_flows,
    solar_cell_energy_per_unit,
    technology_multiplier,
)

STARBASE_RECIPE: Vec4 = (0.0, 3_000_000.0, 2_000_000.0, 500_000.0)
STARBASE_PRICE_GAMMA: float = 3.0
STARBASE_PRICE_BLEND: float = 0.5
STARBASE_PIG_METAL_RATIO: float = 0.5
DEFAULT_PLANNER_VALUATION: str = "starbase"
DEFAULT_PAYBACK_WINDOW_DAYS: float = 14.0
PAYBACK_MAX_EXTRA_BLDG_LEVELS: int = 8
PAYBACK_MAX_EXTRA_RES_LEVELS: int = 3
PAYBACK_EXPAND_MINE_ENERGY_KEYS: tuple[str, ...] = ("b1", "b2", "b3", "b4", "b5")
PAYBACK_EXPAND_BLDG_KEYS: frozenset[str] = frozenset({"b1", "b2", "b3", "b4", "b5", "b11", "b12", "b13", "b14"})
PAYBACK_GATED_KEYS: frozenset[str] = frozenset(
    {"b1", "b2", "b3", "b4", "b5", "b6", "b11", "b12", "b13", "b14", "r1", "r2", "s9"}
)
_FLOW_BLDG_KEYS: tuple[str, ...] = ("b1", "b2", "b3", "b4", "b5", "b6")
_MINE_FLOW_KEYS: frozenset[str] = frozenset({"b1", "b2", "b3", "b4"})
_SUPPLY_EPS: float = 1e-6


def normalize_planner_valuation(value: object, *, default: str = DEFAULT_PLANNER_VALUATION) -> str:
    """Normalize planner valuation mode to ``'merchant'`` or ``'starbase'``."""
    raw = str(value or "").strip().lower()
    if raw in ("merchant", "starbase"):
        return raw
    return default


def coerce_price_vector(raw: object) -> Vec4 | None:
    """Coerce a stored 4-element resource weight vector from list/tuple/mapping, or return ``None``."""
    vals: list[float] | None = None
    if isinstance(raw, Mapping):
        vals = [coerce_finite_float(raw.get(rk), float("nan")) for rk in RESOURCE_KEYS]
    elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes, bytearray)) and len(raw) == 4:
        vals = [coerce_finite_float(v, float("nan")) for v in raw]
    if not vals or any(not math.isfinite(v) or v < 0.0 for v in vals):
        return None
    if max(vals[1], vals[2], vals[3]) <= 0.0:
        return None
    return (float(vals[0]), float(vals[1]), float(vals[2]), float(vals[3]))


def prices_dict(weights: Vec4) -> dict[str, float]:
    """Serialize a 4-resource weight tuple into rounded ``{pig_iron, metal, kryptonite, spice}`` JSON."""
    return {rk: round(float(weights[idx]), 6) for idx, rk in enumerate(RESOURCE_KEYS)}


def compute_starbase_price_vector(
    *,
    mined_pig_per_hour: float,
    b2_metal_cap_per_hour: float,
    kryptonite_per_hour: float,
    spice_per_hour: float,
    spare_pig_stock: float = 0.0,
    won_loot_24h_per_hour: Vec4 = (0.0, 0.0, 0.0, 0.0),
    prev_prices: object = None,
    gamma: float = STARBASE_PRICE_GAMMA,
    blend: float = STARBASE_PRICE_BLEND,
) -> tuple[Vec4, dict[str, object]]:
    """Compute bottleneck-weighted Starbase resource prices ``w = (w0, w1, w2, w3)`` with Pig headroom and blend."""
    pig_supply_hr = max(0.0, float(mined_pig_per_hour)) + max(0.0, float(spare_pig_stock)) / 24.0
    smelt_metal_hr = min(max(0.0, float(b2_metal_cap_per_hour)), 0.5 * pig_supply_hr)
    cap_pig = 2.0 * max(0.0, float(b2_metal_cap_per_hour))
    idle_drain = max(0.0, float(spare_pig_stock)) / 24.0
    headroom = (
        max(0.0, min(1.0, (cap_pig - max(0.0, float(mined_pig_per_hour)) - idle_drain) / max(cap_pig, 1.0)))
        if cap_pig > 0.0
        else 0.0
    )
    supply: Vec4 = (
        max(0.0, float(mined_pig_per_hour) - 2.0 * smelt_metal_hr) + max(0.0, float(won_loot_24h_per_hour[0])),
        smelt_metal_hr + max(0.0, float(won_loot_24h_per_hour[1])),
        max(0.0, float(kryptonite_per_hour)) + max(0.0, float(won_loot_24h_per_hour[2])),
        max(0.0, float(spice_per_hour)) + max(0.0, float(won_loot_24h_per_hour[3])),
    )
    u_vals = tuple(max(supply[q], _SUPPLY_EPS) / STARBASE_RECIPE[q] for q in (1, 2, 3))
    u_min = min(u_vals)
    r_vals = tuple(u_val / max(u_min, 1e-18) for u_val in u_vals)
    tilde = tuple((1.0 / STARBASE_RECIPE[q]) * (r_vals[q - 1] ** (-gamma)) for q in (1, 2, 3))
    t_max = max(tilde)
    raw_w123 = tuple(t / max(t_max, 1e-18) for t in tilde)
    raw_w: Vec4 = (
        STARBASE_PIG_METAL_RATIO * raw_w123[0] * headroom if headroom > 0.0 else 0.0,
        raw_w123[0],
        raw_w123[1],
        raw_w123[2],
    )
    prev_vec = coerce_price_vector(prev_prices)
    alpha = max(0.0, min(1.0, float(blend)))
    if prev_vec is not None and alpha < 1.0:
        b123 = tuple(alpha * raw_w[q] + (1.0 - alpha) * prev_vec[q] for q in (1, 2, 3))
        norm = max(max(b123), 1e-18)
        b0 = (alpha * raw_w[0] + (1.0 - alpha) * prev_vec[0]) / norm if headroom > 0.0 else 0.0
        final_w: Vec4 = (b0, b123[0] / norm, b123[1] / norm, b123[2] / norm)
    else:
        final_w = raw_w
    potential_per_day = 24.0 * min(supply[q] / STARBASE_RECIPE[q] for q in (1, 2, 3))
    meta: dict[str, object] = {
        "supply_per_hour": {rk: round(supply[i], 2) for i, rk in enumerate(RESOURCE_KEYS)},
        "pig_headroom": round(headroom, 6),
        "potential_starbases_per_day": round(max(0.0, potential_per_day), 4),
        "blended_with_previous": prev_vec is not None,
    }
    return final_w, meta


def compute_problem_starbase_prices(
    problem: Mapping[str, object],
    *,
    attack_telemetry: Mapping[str, object] | None = None,
    prev_prices: object = None,
) -> tuple[Vec4, dict[str, object]]:
    """Compute live Starbase price weights ``w`` directly from an AI-Planner problem dictionary."""
    speedup = max(0.1, coerce_finite_float(problem.get("speedup_factor"), 1.0))
    res = int_mapping(problem.get("research_levels"))
    r1, r2 = res.get("r1", 0), res.get("r2", 0)
    r2_mult = float(technology_multiplier("r2", r2))
    flow_cache: dict[tuple[str, int, int], tuple[float, ...]] = {}
    mined_pig = b2_cap = kry_hr = spice_hr = spare_pig_stock = 0.0
    raw_planets = problem.get("planets")
    planets = raw_planets if isinstance(raw_planets, Sequence) else ()
    for p in planets:
        if not isinstance(p, Mapping) or not bool(p.get("founded", False)):
            continue
        lvls = int_mapping(p.get("levels"))
        temp = coerce_int(p.get("temperature_c"), 0)
        solar = max(0, coerce_int(p.get("solar_cells"), 0))
        res_t = p.get("resources")
        if isinstance(res_t, Sequence) and len(res_t) >= 1:
            spare_pig_stock += max(0.0, coerce_finite_float(res_t[0], 0.0))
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
    won_24h: Vec4 = (0.0, 0.0, 0.0, 0.0)
    if isinstance(attack_telemetry, Mapping):
        raw_wl = attack_telemetry.get("won_loot_24h_per_hour")
        if isinstance(raw_wl, Mapping):
            won_24h = tuple(max(0.0, coerce_finite_float(raw_wl.get(rk), 0.0)) for rk in RESOURCE_KEYS)  # type: ignore[assignment]
    return compute_starbase_price_vector(
        mined_pig_per_hour=mined_pig,
        b2_metal_cap_per_hour=b2_cap,
        kryptonite_per_hour=kry_hr,
        spice_per_hour=spice_hr,
        spare_pig_stock=spare_pig_stock,
        won_loot_24h_per_hour=won_24h,
        prev_prices=prev_prices,
    )


def empire_pig_iron_surplus_hr(sim: SimulatorView) -> float:
    """Return total empire hourly Pig iron supply (mining + idle stock/24h) minus total smelting demand."""
    mined = wanted = 0.0
    for p in range(sim.planet_count):
        if not sim.founded[p]:
            continue
        t = sim.totals[p]
        pwr = min(1.0, t[6] / t[7]) if t[7] > 0.0 else 1.0
        mined += t[0] * pwr
        wanted += t[4] * pwr
    return mined + max(0.0, sim.stock[0]) / 24.0 - wanted


def starbase_adjusted_planet_gain(
    sim: SimulatorView,
    planet: int,
    changes: Mapping[str, int],
    *,
    raw_gain: Vec4,
    before_totals: Sequence[float],
    after_totals: Sequence[float],
) -> Vec4:
    """Fix ``b1``/``b2`` marginal Metal valuation under empire Pig iron surplus/stock in Starbase mode."""
    if sim.valuation_mode != "starbase" or not sim.founded[planet]:
        return raw_gain
    surplus = empire_pig_iron_surplus_hr(sim)
    if surplus <= 0.0 and sim.price_weights[0] > 0.0:
        return raw_gain
    pwr0 = min(1.0, before_totals[6] / before_totals[7]) if before_totals[7] > 0.0 else 1.0
    pwr1 = min(1.0, after_totals[6] / after_totals[7]) if after_totals[7] > 0.0 else 1.0
    d_pig_mined = after_totals[0] * pwr1 - before_totals[0] * pwr0
    d_b2_cap = after_totals[1] * pwr1 - before_totals[1] * pwr0
    keep = sim.keep
    has_b2 = "b2" in changes
    if has_b2:
        smeltable = d_b2_cap if d_b2_cap < 0.0 else min(d_b2_cap, max(0.0, 0.5 * surplus))
        metal_delta = smeltable
        pig_delta = d_pig_mined - 2.0 * smeltable
    else:
        metal_delta = d_b2_cap if d_b2_cap < 0.0 else (min(d_b2_cap, max(0.0, 0.5 * surplus)) if surplus > 0.0 else 0.0)
        pig_delta = d_pig_mined if surplus > 0.0 else raw_gain[0] / max(keep[0], 1e-18)
    dl_b10 = (
        max(0, int(changes["b10"]) - sim.levels[planet].get("b10", 0))
        if ("b10" in changes and sim.fleet_command_center_level is None)
        else 0
    )
    return (
        keep[0] * (pig_delta + dl_b10 * sim.slot_attack[0]) if surplus > 0.0 else raw_gain[0],
        keep[1] * (metal_delta + dl_b10 * sim.slot_attack[1]),
        raw_gain[2],
        raw_gain[3],
    )


def evaluate_payback_hours(*, duration_hours: float, price: float, added: float) -> float | None:
    """Compute order-to-payback hours ``duration + price / added``, or ``None`` when non-positive gain."""
    if added <= 0.0 or not math.isfinite(added):
        return None
    if price <= 0.0:
        return max(0.0, float(duration_hours))
    return max(0.0, float(duration_hours)) + float(price) / float(added)


def step_passes_payback(
    sim: SimulatorView,
    step: int,
    *,
    duration_hours: float,
    cost: Sequence[float],
    gain: Sequence[float],
) -> tuple[bool, float | None]:
    """Check whether ``step`` satisfies ``payback_window_hours`` under ``sim.price_weights``."""
    w = sim.price_weights
    added = w[0] * gain[0] + w[1] * gain[1] + w[2] * gain[2] + w[3] * gain[3]
    price = w[0] * cost[0] + w[1] * cost[1] + w[2] * cost[2] + w[3] * cost[3]
    pb_hours = evaluate_payback_hours(duration_hours=duration_hours, price=price, added=added)
    if sim.payback_window_hours <= 0.0 or not sim.is_economy_step[step]:
        return True, pb_hours
    if pb_hours is None or not math.isfinite(pb_hours) or pb_hours > sim.payback_window_hours:
        return False, pb_hours
    return True, pb_hours


def step_payback_days_for_report(
    *,
    price_weights: Vec4,
    cost: Sequence[float],
    gain: Sequence[float],
    duration_hours: float,
) -> float | None:
    """Compute rounded ``payback_days`` metadata for an executed AI-Planner step."""
    added = sum(price_weights[i] * gain[i] for i in range(4))
    price = sum(price_weights[i] * cost[i] for i in range(4))
    pb_h = evaluate_payback_hours(duration_hours=duration_hours, price=price, added=added)
    if pb_h is None or not math.isfinite(pb_h):
        return None
    return round(pb_h / 24.0, 2)


def build_payback_telemetry(
    sim: SimulatorView,
    *,
    rejected_hours: Mapping[int, float | None],
    started_steps: Sequence[int],
) -> dict[str, object]:
    """Assemble ``summary['payback']`` telemetry comparing accepted and best rejected steps."""
    best_rej_days: float | None = None
    best_rej_label: str | None = None
    for s_idx, pb_h in rejected_hours.items():
        if pb_h is None or not math.isfinite(pb_h):
            continue
        days = round(pb_h / 24.0, 2)
        if best_rej_days is None or days < best_rej_days:
            best_rej_days = days
            st = sim.steps[s_idx]
            p_i = coerce_int(st.get("planet"), -1)
            loc = str(sim.planets[p_i]["coords"]) if 0 <= p_i < len(sim.planets) else "account"
            best_rej_label = f"{st.get('name', st.get('key', ''))} L{coerce_int(st.get('level_to'), 0)} @ {loc}"
    accepted_econ = sum(1 for s in started_steps if 0 <= s < len(sim.is_economy_step) and sim.is_economy_step[s])
    return {
        "window_days": round(sim.payback_window_hours / 24.0, 2) if sim.payback_window_hours > 0.0 else 0.0,
        "valuation": sim.valuation_mode,
        "accepted": accepted_econ,
        "rejected": len(rejected_hours),
        "best_rejected": ({"step": best_rej_label, "payback_days": best_rej_days} if best_rej_label else None),
    }


@runtime_checkable
class PaybackConfigLike(Protocol):
    """Structural config interface exposing payback valuation fields without ``getattr``."""

    planner_valuation: str
    payback_window_days: float


def payback_settings_effective_key(source: object) -> tuple[str, float]:
    """Return canonical ``(planner_valuation, payback_window_days)`` for drift checks and param sync.

    A result/meta mapping without payback keys (or ``None``) represents a legacy Merchant plan
    created before payback gating (``("merchant", 0.0)``).
    """
    if isinstance(source, PaybackConfigLike):
        val = normalize_planner_valuation(source.planner_valuation, default=DEFAULT_PLANNER_VALUATION)
        win = round(max(0.0, coerce_finite_float(source.payback_window_days, DEFAULT_PAYBACK_WINDOW_DAYS)), 4)
        return val, win
    if isinstance(source, Mapping):
        if "planner_valuation" not in source and "payback_window_days" not in source:
            return "merchant", 0.0
        val = normalize_planner_valuation(source.get("planner_valuation"), default=DEFAULT_PLANNER_VALUATION)
        fallback_win = 0.0 if val == "merchant" else DEFAULT_PAYBACK_WINDOW_DAYS
        raw_win = source.get("payback_window_days")
        win = round(max(0.0, coerce_finite_float(raw_win, fallback_win)), 4) if raw_win is not None else fallback_win
        return val, win
    return "merchant", 0.0


def extract_prev_starbase_prices(active_ai: object) -> dict[str, float] | None:
    """Extract persisted Starbase resource prices from an active AI-Planner DB/memory record."""
    if not isinstance(active_ai, Mapping):
        return None
    raw_res = active_ai.get("result")
    res = raw_res if isinstance(raw_res, Mapping) else active_ai
    summary = res.get("summary")
    if not isinstance(summary, Mapping):
        return None
    pb_meta = summary.get("payback")
    val_raw = summary.get("valuation") or (pb_meta.get("valuation") if isinstance(pb_meta, Mapping) else None)
    if val_raw is not None and normalize_planner_valuation(val_raw, default="") != "starbase":
        return None
    vec = coerce_price_vector(summary.get("prices"))
    return prices_dict(vec) if vec is not None else None


__all__ = [
    "DEFAULT_PAYBACK_WINDOW_DAYS",
    "DEFAULT_PLANNER_VALUATION",
    "PAYBACK_EXPAND_BLDG_KEYS",
    "PAYBACK_EXPAND_MINE_ENERGY_KEYS",
    "PAYBACK_GATED_KEYS",
    "PAYBACK_MAX_EXTRA_BLDG_LEVELS",
    "PAYBACK_MAX_EXTRA_RES_LEVELS",
    "PaybackConfigLike",
    "STARBASE_PIG_METAL_RATIO",
    "STARBASE_PRICE_BLEND",
    "STARBASE_PRICE_GAMMA",
    "STARBASE_RECIPE",
    "build_payback_telemetry",
    "coerce_price_vector",
    "compute_problem_starbase_prices",
    "compute_starbase_price_vector",
    "empire_pig_iron_surplus_hr",
    "evaluate_payback_hours",
    "extract_prev_starbase_prices",
    "normalize_planner_valuation",
    "payback_settings_effective_key",
    "prices_dict",
    "starbase_adjusted_planet_gain",
    "step_payback_days_for_report",
    "step_passes_payback",
]
