"""Unified building-input Pig iron pricing and cross-rule thresholds (`b1`, `b2`, `merchant`)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.core import catalog
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.config import StrategyConfig
from backend.core.model import GameState
from backend.planner._starbase_prices import PriceVec4, coerce_price_vector
from backend.planner.config_optimizer import (
    PRODUCTION_FLOW_KEYS,
    building_level_flows,
    full_cost,
    solar_cell_energy_per_unit,
    technology_multiplier,
)

_FLOW_BLDG_KEYS: tuple[str, ...] = ("b1", "b2", "b3", "b4", "b5", "b6")
_MINE_FLOW_KEYS: frozenset[str] = frozenset({"b1", "b2", "b3", "b4"})
_CANDIDATE_BUILD_KEYS: tuple[str, ...] = ("b2", "b3", "b4", "b5", "b6", "b7", "b8", "b9", "b10", "b17")
_MINE_DIRECT_KEYS: tuple[tuple[str, int, int], ...] = (("b2", 1, 1), ("b3", 2, 2), ("b4", 3, 3))


def compute_hub_metal_reserve_shortfall(state: object, starbase_config: object | None = None) -> float:
    """Return ``max(0, capacity_need.metal - hub.metal - inflow_horizon.metal)`` when hub lender qualifies."""
    if not isinstance(state, GameState):
        return 0.0
    from backend.planner.heuristics._hub_lender_pool import is_hub_lender_qualified, summarize_hub_lender

    cfg = starbase_config if isinstance(starbase_config, StrategyConfig) else StrategyConfig()
    hub, qualified = is_hub_lender_qualified(state, cfg)
    if hub is None or not qualified:
        return 0.0
    summary = summarize_hub_lender(state, cfg)
    raw_cap = summary.get("capacity_need") or summary.get("horizon_reserve")
    cap_metal = coerce_finite_float(raw_cap.get("metal") if isinstance(raw_cap, Mapping) else 0.0, 0.0)
    raw_inflow = summary.get("inflow_horizon")
    inflow_metal = coerce_finite_float(raw_inflow.get("metal") if isinstance(raw_inflow, Mapping) else 0.0, 0.0)
    hub_metal = float(max(0, coerce_int(getattr(getattr(hub, "resources", None), "metal", 0), 0)))
    return max(0.0, cap_metal - hub_metal - inflow_metal)


def extract_ai_pig_metal_weights(ai_plan_result: object, config: object | None = None) -> PriceVec4 | None:
    """Return active AI Starbase ``(w0, w1, w2, w3)`` weights when Pig build valuation is enabled."""
    if config is not None:
        if not bool(getattr(config, "ai_pig_build_value_enabled", True)):
            return None
        val_mode = str(getattr(config, "planner_valuation", "starbase") or "starbase").strip().lower()
        if val_mode != "starbase":
            return None
    if not isinstance(ai_plan_result, Mapping):
        return None
    summary = ai_plan_result.get("summary")
    if not isinstance(summary, Mapping):
        return None
    pb_meta = summary.get("payback")
    val_raw = summary.get("valuation") or (pb_meta.get("valuation") if isinstance(pb_meta, Mapping) else None)
    if val_raw is not None and str(val_raw).strip().lower() != "starbase":
        return None
    return coerce_price_vector(summary.get("prices"))


def pig_smelting_unprofitable(weights: PriceVec4 | None) -> bool:
    """Return True when building-input Pig iron value meets or exceeds `0.5 * w_1` (`2*w_0 >= w_1`)."""
    return weights is not None and weights[0] > 0.0 and (2.0 * weights[0]) >= weights[1]


def merchant_pig_hold_rates(weights: PriceVec4 | None, rates: Mapping[str, float]) -> tuple[bool, bool]:
    """Return `(hold_all_pig, hold_pig_to_metal)` comparing `w_0` to Merchant swap returns."""
    if weights is None or weights[0] <= 0.0:
        return False, False
    m_pig = max(1e-9, coerce_finite_float(rates.get("pig_iron"), 6.0))
    r_m = max(0.0, coerce_finite_float(rates.get("metal"), 2.5)) / m_pig
    r_k = max(0.0, coerce_finite_float(rates.get("kryptonite"), 3.0)) / m_pig
    r_s = max(0.0, coerce_finite_float(rates.get("spice"), 1.0)) / m_pig
    best_swap = max(weights[1] * r_m, weights[2] * r_k, weights[3] * r_s)
    return weights[0] >= best_swap, weights[0] >= (weights[1] * r_m)


def _planet_flows_for_levels(
    levels: Mapping[str, int],
    *,
    solar: int,
    temp: int,
    speedup: float,
    r1: int,
    r2: int,
    flow_cache: dict[tuple[str, int, int], tuple[float, ...]],
) -> list[float]:
    totals = [0.0] * len(PRODUCTION_FLOW_KEYS)
    r2_mult = float(technology_multiplier("r2", r2))
    for bk in _FLOW_BLDG_KEYS:
        lvl = coerce_int(levels.get(bk), 0)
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
    return totals


def _planet_first_step_targets(problem: Mapping[str, object]) -> dict[tuple[int, str], tuple[int, bool]]:
    first_steps: dict[tuple[int, str], tuple[int, bool]] = {}
    raw_steps = problem.get("steps")
    if not isinstance(raw_steps, Sequence):
        return first_steps
    for st in raw_steps:
        if not isinstance(st, Mapping) or str(st.get("kind") or "") != "build":
            continue
        bkey = str(st.get("key") or "")
        if bkey not in _CANDIDATE_BUILD_KEYS:
            continue
        p_idx = coerce_int(st.get("planet"), -1)
        lvl = coerce_int(st.get("level_to"), 0)
        if p_idx < 0 or lvl <= 0:
            continue
        k = (p_idx, bkey)
        prev = first_steps.get(k)
        is_extra = bool(st.get("is_payback_extra", False))
        if prev is None or lvl < prev[0]:
            first_steps[k] = (lvl, not is_extra)
    return first_steps


def _candidate_other_value_rate(
    bkey: str,
    nxt_lvl: int,
    *,
    levels: Mapping[str, int],
    base_totals: Sequence[float],
    solar: int,
    temp: int,
    speedup: float,
    r1: int,
    r2: int,
    w123: tuple[float, float, float],
    marginal_ve: float,
    best_mine_v: float,
    smelt_share: float,
    flow_cache: dict[tuple[str, int, int], tuple[float, ...]],
) -> float:
    if bkey in ("b2", "b3", "b4", "b5", "b6"):
        aft = _planet_flows_for_levels(
            {**levels, bkey: nxt_lvl},
            solar=solar,
            temp=temp,
            speedup=speedup,
            r1=r1,
            r2=r2,
            flow_cache=flow_cache,
        )
        pwr0 = min(1.0, base_totals[6] / base_totals[7]) if base_totals[7] > 0.0 else 1.0
        pwr1 = min(1.0, aft[6] / aft[7]) if aft[7] > 0.0 else 1.0
        d_m = (aft[1] * pwr1 - base_totals[1] * pwr0) * smelt_share
        d_k = aft[2] * pwr1 - base_totals[2] * pwr0
        d_s = (aft[3] * pwr1 - aft[5]) - (base_totals[3] * pwr0 - base_totals[5])
        v_direct = w123[0] * d_m + w123[1] * d_k + w123[2] * d_s
        if bkey in ("b5", "b6"):
            de = max(0.0, aft[6] - base_totals[6])
            return max(v_direct, de * marginal_ve - w123[2] * max(0.0, aft[5] - base_totals[5]))
        return v_direct
    return best_mine_v * 0.5


def _eval_planet_pig_unblock(
    idx: int,
    p: Mapping[str, object],
    *,
    first_steps: Mapping[tuple[int, str], tuple[int, bool]],
    weights_123: tuple[float, float, float],
    speedup: float,
    r1: int,
    r2: int,
    smelt_share: float,
    payback_window_hours: float,
    flow_cache: dict[tuple[str, int, int], tuple[float, ...]],
) -> tuple[float, float, float, float, float, tuple[float, float, float] | None, list[tuple[float, float]]]:
    raw_lvls = p.get("levels")
    lvls = {str(k): coerce_int(v, 0) for k, v in raw_lvls.items()} if isinstance(raw_lvls, Mapping) else {}
    co_raw = p.get("co_target_levels") if isinstance(p.get("co_target_levels"), Mapping) else p.get("target_levels")
    co_tgts = {str(k): coerce_int(v, 0) for k, v in co_raw.items()} if isinstance(co_raw, Mapping) else {}
    temp = coerce_int(p.get("temperature_c"), 0)
    solar = max(0, coerce_int(p.get("solar_cells"), 0))
    res_t = p.get("resources")
    res_pig = max(0.0, coerce_finite_float(res_t[0], 0.0)) if isinstance(res_t, Sequence) and len(res_t) >= 1 else 0.0
    base_t = _planet_flows_for_levels(
        lvls, solar=solar, temp=temp, speedup=speedup, r1=r1, r2=r2, flow_cache=flow_cache
    )
    pwr = min(1.0, base_t[6] / base_t[7]) if base_t[7] > 0.0 else 1.0
    mined_p, b2_used_p = base_t[0] * pwr, base_t[4] * pwr
    if mined_p <= 0.0:
        return 0.0, 0.0, 0.0, res_pig, 0.0, None, []
    eff_rate = max(0.35 * mined_p, mined_p - b2_used_p)
    free_fields = coerce_int(p.get("fields_max"), 0) - sum(lvls.values())

    marginal_ve = best_mine_v = 0.0
    for bk, pos, wi in _MINE_DIRECT_KEYS:
        lvl_cur = lvls.get(bk, 0)
        aft_m = _planet_flows_for_levels(
            {**lvls, bk: lvl_cur + 1},
            solar=solar,
            temp=temp,
            speedup=speedup,
            r1=r1,
            r2=r2,
            flow_cache=flow_cache,
        )
        dv = (weights_123[wi - 1] * max(0.0, aft_m[pos] - base_t[pos])) * (smelt_share if bk == "b2" else 1.0)
        marginal_ve = max(marginal_ve, dv / max(1.0, aft_m[7] - base_t[7]))
        best_mine_v = max(best_mine_v, dv)

    best_step: tuple[int, float, float, float] | None = None
    hc: list[tuple[float, float]] = []
    for bkey in _CANDIDATE_BUILD_KEYS:
        step_info = first_steps.get((idx, bkey))
        if step_info is not None:
            nxt_lvl, is_co = step_info
        else:
            cur_lvl = lvls.get(bkey, 0)
            if co_tgts.get(bkey, 0) > cur_lvl:
                nxt_lvl, is_co = cur_lvl + 1, True
            elif free_fields > 0 and bkey in ("b2", "b3", "b4"):
                nxt_lvl, is_co = cur_lvl + 1, False
            else:
                continue
        c = full_cost(catalog.building_cost(int(bkey[1:]), nxt_lvl))
        c_pig = float(c["pig_iron"])
        if c_pig <= 0.0:
            continue
        p_other = (
            weights_123[0] * float(c["metal"])
            + weights_123[1] * float(c["kryptonite"])
            + weights_123[2] * float(c["spice"])
        )
        v_other = _candidate_other_value_rate(
            bkey,
            nxt_lvl,
            levels=lvls,
            base_totals=base_t,
            solar=solar,
            temp=temp,
            speedup=speedup,
            r1=r1,
            r2=r2,
            w123=weights_123,
            marginal_ve=marginal_ve,
            best_mine_v=best_mine_v,
            smelt_share=smelt_share,
            flow_cache=flow_cache,
        )
        if v_other <= 0.0 or (not is_co and payback_window_hours > 0.0 and (p_other / v_other) > payback_window_hours):
            continue
        hc.append((c_pig, v_other / eff_rate))
        prio_flag = 1 if (is_co and c_pig > res_pig) else 0
        if best_step is None or (prio_flag, v_other / c_pig) > (best_step[0], best_step[1]):
            best_step = (prio_flag, v_other / c_pig, c_pig, v_other)

    if best_step is None:
        return mined_p, b2_used_p, 0.0, res_pig, 0.0, None, hc
    c_pig_s, v_s = best_step[2], best_step[3]
    gap = max(0.0, c_pig_s - res_pig)
    blk = (gap, gap / eff_rate, v_s / eff_rate) if gap > 0.0 else None
    return mined_p, b2_used_p, c_pig_s, max(0.0, res_pig - c_pig_s), c_pig_s, blk, hc


def compute_build_pig_unblock_value(
    problem: Mapping[str, object],
    *,
    weights_123: tuple[float, float, float],
    empire_pig_supply_hr: float,
    b2_metal_cap_per_hour: float,
    payback_window_hours: float = 336.0,
    has_end_date: bool = False,
) -> float:
    """Value 1 Pig iron from the non-Pig builder value per hour it unblocks across Pig-constrained colonies."""
    if max(weights_123) <= 0.0 or (has_end_date and payback_window_hours <= 0.0):
        return 0.0
    speedup = max(0.1, coerce_finite_float(problem.get("speedup_factor"), 1.0))
    res = problem.get("research_levels")
    r_map = res if isinstance(res, Mapping) else {}
    r1, r2 = coerce_int(r_map.get("r1"), 0), coerce_int(r_map.get("r2"), 0)
    raw_planets = problem.get("planets")
    planets = raw_planets if isinstance(raw_planets, Sequence) else ()
    first_steps = _planet_first_step_targets(problem)
    smelt_share = min(1.0, (0.5 * empire_pig_supply_hr) / b2_metal_cap_per_hour) if b2_metal_cap_per_hour > 0.0 else 1.0
    flow_cache: dict[tuple[str, int, int], tuple[float, ...]] = {}

    blocked_gaps: list[tuple[float, float, float]] = []
    horizon_cands: list[tuple[float, float]] = []
    total_excess_pig = total_mined_pig = total_b2_pig_used = total_build_pig_24h = 0.0

    for idx, p in enumerate(planets):
        if not isinstance(p, Mapping) or not bool(p.get("founded", False)):
            continue
        mp, b2u, _cp, exc, b24, blk, hc = _eval_planet_pig_unblock(
            idx,
            p,
            first_steps=first_steps,
            weights_123=weights_123,
            speedup=speedup,
            r1=r1,
            r2=r2,
            smelt_share=smelt_share,
            payback_window_hours=payback_window_hours,
            flow_cache=flow_cache,
        )
        total_mined_pig += mp
        total_b2_pig_used += b2u
        total_excess_pig += exc
        total_build_pig_24h += b24
        horizon_cands.extend(hc)
        if blk is not None:
            blocked_gaps.append(blk)

    if blocked_gaps:
        tot_gap = sum(g for g, _w, _sv in blocked_gaps)
        tot_wait = sum(w for _g, w, _sv in blocked_gaps)
        raw_shadow = sum(g * sv for g, _w, sv in blocked_gaps) / max(tot_gap, 1.0)
        wait_scale = min(1.0, max(0.0, tot_wait - 2.0) / 4.0)
        excess_disc = max(0.0, 1.0 - total_excess_pig / max(2.0 * tot_gap, 1.0))
        return min(1.0, max(0.0, raw_shadow * wait_scale * excess_disc))

    resid_24h = 24.0 * max(0.0, total_mined_pig - total_b2_pig_used) + total_excess_pig
    if horizon_cands and total_build_pig_24h > resid_24h + 1e-6:
        tot_hc = sum(cp for cp, _ in horizon_cands)
        avg_sv = sum(cp * sv for cp, sv in horizon_cands) / max(tot_hc, 1.0)
        tightness = min(1.0, (total_build_pig_24h - resid_24h) / max(total_build_pig_24h, 1.0))
        return min(1.0, max(0.0, avg_sv * tightness))
    return 0.0


__all__ = [
    "compute_build_pig_unblock_value",
    "compute_hub_metal_reserve_shortfall",
    "extract_ai_pig_metal_weights",
    "merchant_pig_hold_rates",
    "pig_smelting_unprofitable",
]
