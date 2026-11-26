"""AI-Planner Starbase leaf valuation adapter and furnace-pause Metal opportunity cost (`#595`, `#628`)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Protocol, runtime_checkable

from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.config import safe_cfg_bool
from backend.core.starbase_value import (
    DEFAULT_STARBASE_WINDOW_HOURS,
    STARBASE_RECIPE_COST,
    starbase_value_weights,
)
from backend.planner._starbase_counts import select_hub_planet
from backend.planner._starbase_horizon import estimate_queued_starbases_before_end
from backend.planner._starbase_value_state import starbase_value_unlock_active
from backend.planner.ai._sim_types import SimulatorView, Vec4, int_mapping
from backend.planner.ai._types import GameStateLike
from backend.planner.config_optimizer import (
    PRODUCTION_FLOW_KEYS,
    RESOURCE_KEYS,
    building_level_flows,
    solar_cell_energy_per_unit,
    technology_multiplier,
)

_FLOW_BLDG_KEYS: tuple[str, ...] = ("b1", "b2", "b3", "b4", "b5", "b6")
_MINE_FLOW_KEYS: frozenset[str] = frozenset({"b1", "b2", "b3", "b4"})


@runtime_checkable
class StarbaseValueConfigLike(Protocol):
    """Structural config interface exposing ``starbase_value_enabled``."""

    starbase_value_enabled: bool


@runtime_checkable
class _MerchantConfigLike(Protocol):
    merchant_mode: bool


@runtime_checkable
class _MinWfConfigLike(Protocol):
    starbase_min_weapons_factory_level: int


def starbase_value_settings_effective_key(source: object) -> bool:
    """Return canonical ``starbase_value_enabled`` switch (legacy missing key -> ``True``)."""
    if isinstance(source, StarbaseValueConfigLike):
        return bool(source.starbase_value_enabled)
    if isinstance(source, Mapping):
        if "starbase_value_enabled" not in source:
            return True
        return safe_cfg_bool(source.get("starbase_value_enabled"), True)
    return True


def furnace_pause_metal_opportunity_cost(
    *,
    shortfall_pig: float,
    bf_pig_hr: float,
    gross_pig_hr: float,
    w_metal: float = 1.0,
    w_pig: float = 0.0,
) -> float:
    """Extra Metal opportunity cost when pausing a colony's furnace to accumulate ``shortfall_pig``.

    Matches `#628(a)`: ``0.5 * min(1.0, bf_pig_hr / max(gross_pig_hr, 1e-6)) * shortfall_pig * w_metal``,
    net of whatever marginal Pig weight ``w_pig`` is already priced on ``shortfall_pig``.
    """
    sf = max(0.0, float(shortfall_pig))
    bf_p = max(0.0, float(bf_pig_hr))
    wm = max(0.0, float(w_metal))
    if sf <= 0.0 or bf_p <= 0.0 or wm <= 0.0:
        return 0.0
    gp = max(0.0, float(gross_pig_hr))
    pause_unit_w = 0.5 * min(1.0, bf_p / max(gp, 1e-6)) * wm
    extra_unit_w = max(0.0, pause_unit_w - max(0.0, float(w_pig)))
    return extra_unit_w * sf


def step_effective_cost_value(
    sim: SimulatorView,
    step: int,
    cost: Sequence[float],
    weights: Vec4,
) -> float:
    """Price ``cost`` under ``weights``, adding colony furnace-pause Metal opportunity cost for Pig shortfalls."""
    base = weights[0] * cost[0] + weights[1] * cost[1] + weights[2] * cost[2] + weights[3] * cost[3]
    if (
        not bool(sim.problem.get("starbase_value_active", False))
        or sim.valuation_mode != "starbase"
        or cost[0] <= 0.0
        or weights[1] <= 0.0
    ):
        return base
    p_idx = sim.pay_planet[step]
    if not (0 <= p_idx < sim.planet_count) or not sim.founded[p_idx]:
        return base
    t = sim.totals[p_idx]
    pwr = min(1.0, t[6] / t[7]) if t[7] > 0.0 else 1.0
    bf_pig_hr = 2.0 * max(0.0, t[1] * pwr)
    if bf_pig_hr <= 0.0:
        return base
    gross_pig_hr = max(0.0, t[0] * pwr)
    local_pig = max(0.0, sim.planet_stock[p_idx][0]) if sim.model_transport_travel else max(0.0, sim.stock[0])
    shortfall_pig = max(0.0, float(cost[0]) - local_pig)
    if shortfall_pig <= 0.0:
        return base
    return base + furnace_pause_metal_opportunity_cost(
        shortfall_pig=shortfall_pig,
        bf_pig_hr=bf_pig_hr,
        gross_pig_hr=gross_pig_hr,
        w_metal=weights[1],
        w_pig=weights[0],
    )


def _extract_metal_normalized_prev(prev: object) -> dict[str, float] | None:
    if not isinstance(prev, Mapping):
        return None
    pm = coerce_finite_float(prev.get("metal"), -1.0)
    pp = coerce_finite_float(prev.get("pig_iron"), -1.0)
    if not (abs(pm - 1.0) <= 1e-4 and 0.0 <= pp <= 0.5001):
        return None
    pk = coerce_finite_float(prev.get("kryptonite"), -1.0)
    ps = coerce_finite_float(prev.get("spice"), -1.0)
    if pk < 0.0 or ps < 0.0:
        return None
    return {"pig_iron": pp, "metal": pm, "kryptonite": pk, "spice": ps}


def _problem_flows_and_stocks(
    problem: Mapping[str, object],
    hub_pid: int,
) -> tuple[tuple[float, float, float, float], tuple[float, float, float, float], float, float, float, float]:
    speedup = max(0.1, coerce_finite_float(problem.get("speedup_factor"), 1.0))
    res = int_mapping(problem.get("research_levels"))
    r1, r2 = res.get("r1", 0), res.get("r2", 0)
    r2_mult = float(technology_multiplier("r2", r2))
    flow_cache: dict[tuple[str, int, int], tuple[float, ...]] = {}
    mined_pig = b2_cap = kry_hr = spice_hr = 0.0
    emp_stock = [0.0, 0.0, 0.0, 0.0]
    hub_stock = [0.0, 0.0, 0.0, 0.0]
    found_hub = False
    raw_planets = problem.get("planets")
    planets = raw_planets if isinstance(raw_planets, Sequence) else ()
    for p in planets:
        if not isinstance(p, Mapping) or not bool(p.get("founded", False)):
            continue
        pid = coerce_int(p.get("planet_id"), 0)
        lvls = int_mapping(p.get("levels"))
        temp = coerce_int(p.get("temperature_c"), 0)
        solar = max(0, coerce_int(p.get("solar_cells"), 0))
        res_t = p.get("resources")
        if isinstance(res_t, Sequence) and len(res_t) >= 4:
            vals = [max(0.0, coerce_finite_float(res_t[i], 0.0)) for i in range(4)]
            for i in range(4):
                emp_stock[i] += vals[i]
            if pid > 0 and pid == hub_pid:
                hub_stock = vals
                found_hub = True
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
        spice_hr += max(0.0, totals[3] * pwr - totals[5])
    if not found_hub:
        hub_stock = list(emp_stock)
    return (
        (hub_stock[0], hub_stock[1], hub_stock[2], hub_stock[3]),
        (emp_stock[0], emp_stock[1], emp_stock[2], emp_stock[3]),
        mined_pig,
        b2_cap,
        kry_hr,
        spice_hr,
    )


def resolve_ai_starbase_value_weights(
    state: GameStateLike,
    problem: dict[str, object],
    *,
    val_mode: str,
    cfg: Mapping[str, object],
    starbase_config: object | None,
    attack_telemetry: Mapping[str, object] | None,
    prev_prices: object,
    rem_end_h: float | None,
) -> tuple[bool, Vec4 | None, dict[str, object]]:
    """Compute Metal-normalized leaf Starbase weights for AI-Planner when enabled and Starbase-unlocked."""
    sb_enabled = safe_cfg_bool(cfg.get("starbase_value_enabled"), True)
    if isinstance(starbase_config, StarbaseValueConfigLike) and "starbase_value_enabled" not in cfg:
        sb_enabled = bool(starbase_config.starbase_value_enabled)
    merchant_on = bool(starbase_config.merchant_mode) if isinstance(starbase_config, _MerchantConfigLike) else False
    if val_mode != "starbase" or not sb_enabled or merchant_on:
        return False, None, {}
    if not starbase_value_unlock_active(state, starbase_config):
        return False, None, {}
    hub = select_hub_planet(state)
    if hub is None:
        return False, None, {}

    hub_stock, emp_stock, mined_pig, b2_cap, kry_hr, spice_hr = _problem_flows_and_stocks(problem, int(hub.planet_id))
    loot_24h = [0.0, 0.0, 0.0, 0.0]
    if isinstance(attack_telemetry, Mapping):
        raw_wl = attack_telemetry.get("won_loot_24h_per_hour")
        if isinstance(raw_wl, Mapping):
            loot_24h = [max(0.0, coerce_finite_float(raw_wl.get(rk), 0.0)) for rk in RESOURCE_KEYS]

    eff_window_h = (
        min(DEFAULT_STARBASE_WINDOW_HOURS, max(0.0, float(rem_end_h)))
        if rem_end_h is not None
        else DEFAULT_STARBASE_WINDOW_HOURS
    )
    cap_rem: int | None = None
    if rem_end_h is not None:
        min_wf = (
            max(1, coerce_int(starbase_config.starbase_min_weapons_factory_level, 13))
            if isinstance(starbase_config, _MinWfConfigLike)
            else 13
        )
        if any(
            str(p.planet_type or "normal").strip().lower() in ("normal", "") and p.building_level(9) >= min_wf
            for p in (state.planets or ())
        ):
            _, cap_rem = estimate_queued_starbases_before_end(state, rem_end_h=rem_end_h, min_wf=min_wf)

    gross_pig = mined_pig + loot_24h[0]
    furn_pig_cap = 2.0 * b2_cap
    smelt_m_hr = min(b2_cap, 0.5 * gross_pig)
    inflow_hr = {
        "pig_iron": max(0.0, gross_pig - 2.0 * smelt_m_hr),
        "metal": smelt_m_hr + loot_24h[1],
        "kryptonite": kry_hr + loot_24h[2],
        "spice": spice_hr + loot_24h[3],
    }
    prev_w = _extract_metal_normalized_prev(prev_prices)
    res = starbase_value_weights(
        enabled=True,
        starbase_unlocked=True,
        has_hub=True,
        hub_stock=hub_stock,
        hub_inflow_per_hour=inflow_hr,
        window_hours=eff_window_h,
        empire_gross_pig_per_hour=gross_pig,
        empire_furnace_pig_cap_per_hour=furn_pig_cap,
        empire_spare_pig_stock=emp_stock[0],
        empire_stock=emp_stock,
        remaining_starbase_cap=cap_rem,
        prev_weights=prev_w,
    )
    if not res.active:
        return False, None, {}
    problem["starbase_value_active"] = True
    pot_sb_day = min(
        (inflow_hr["metal"] * 24.0) / float(STARBASE_RECIPE_COST["metal"]),
        (inflow_hr["kryptonite"] * 24.0) / float(STARBASE_RECIPE_COST["kryptonite"]),
        (inflow_hr["spice"] * 24.0) / float(STARBASE_RECIPE_COST["spice"]),
    )
    meta: dict[str, object] = {
        "starbase_value_active": True,
        "potential_starbases_per_day": round(max(0.0, pot_sb_day), 3),
        "starbase_value": {
            "active": True,
            "weights": res.weights.as_mapping(),
            "smeltable_share": res.smeltable_share,
            "window_hours": round(res.window_hours, 2),
            **res.meta,
        },
    }
    return True, res.weights.as_tuple(), meta


def resolve_runner_starbase_prices(
    state: GameStateLike,
    problem: dict[str, object],
    *,
    val_mode: str,
    cfg: Mapping[str, object],
    starbase_config: object | None,
    telemetry: Mapping[str, object],
    params: Mapping[str, object] | None,
    price_pb_h: float,
    rem_end_h: float | None,
) -> tuple[Vec4, dict[str, object]]:
    """Resolve leaf Starbase weights when enabled & unlocked, else fall back to legacy problem Starbase prices."""
    from backend.planner.ai._payback import compute_problem_starbase_prices

    prev_p = params.get("prev_starbase_prices") if isinstance(params, Mapping) else None
    sb_val_on, leaf_w, leaf_meta = resolve_ai_starbase_value_weights(
        state,
        problem,
        val_mode=val_mode,
        cfg=cfg,
        starbase_config=starbase_config,
        attack_telemetry=telemetry,
        prev_prices=prev_p,
        rem_end_h=rem_end_h,
    )
    if sb_val_on and leaf_w is not None:
        return leaf_w, leaf_meta
    return compute_problem_starbase_prices(
        problem,
        attack_telemetry=telemetry,
        prev_prices=prev_p,
        payback_window_hours=price_pb_h,
        has_end_date=(rem_end_h is not None),
    )


__all__ = [
    "StarbaseValueConfigLike",
    "furnace_pause_metal_opportunity_cost",
    "resolve_ai_starbase_value_weights",
    "resolve_runner_starbase_prices",
    "starbase_value_settings_effective_key",
    "step_effective_cost_value",
]
