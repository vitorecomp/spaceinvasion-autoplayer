"""Slow `value-plan` price resolution and realized furnace duty handoff for `run_ai_planner`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.config import safe_cfg_bool
from backend.core.starbase_value_plan import (
    VALUE_PLAN_HALF_LIFE_HOURS,
    VALUE_PLAN_META_KEY,
    ValuePlanResult,
    smooth_value_plan_prices,
    value_plan_smooth_state_from_mapping,
)
from backend.planner._starbase_pig_value import compute_build_pig_unblock_value
from backend.planner.ai._payback import compute_problem_starbase_prices
from backend.planner.ai._sim_types import Vec4, int_mapping
from backend.planner.config_optimizer import (
    PRODUCTION_FLOW_KEYS,
    building_level_flows,
    solar_cell_energy_per_unit,
    technology_multiplier,
)

VALUE_PLAN_CONTEXT_PARAM_KEY: str = "value_plan_context"
_FLOW_BLDG_KEYS: tuple[str, ...] = ("b1", "b2", "b3", "b4", "b5", "b6")
_MINE_FLOW_KEYS: frozenset[str] = frozenset({"b1", "b2", "b3", "b4"})


def _empire_pig_and_b2_flows(problem: Mapping[str, object]) -> tuple[float, float, float]:
    """Return `(mined_pig_per_hour, b2_metal_cap_per_hour, spare_pig_stock)` for founded planets."""
    speedup = max(0.1, coerce_finite_float(problem.get("speedup_factor"), 1.0))
    res = int_mapping(problem.get("research_levels"))
    r1, r2 = res.get("r1", 0), res.get("r2", 0)
    r2_mult = float(technology_multiplier("r2", r2))
    flow_cache: dict[tuple[str, int, int], tuple[float, ...]] = {}
    mined_pig = b2_cap = spare_pig_stock = 0.0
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
    return mined_pig, b2_cap, spare_pig_stock


def _coerce_w123(raw: object) -> tuple[float, float, float] | None:
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes, bytearray)) and len(raw) == 3:
        vals = [max(0.0, coerce_finite_float(v, 0.0)) for v in raw]
        return (vals[0], vals[1], vals[2]) if max(vals) > 0.0 else None
    return None


def resolve_runner_starbase_prices(
    problem: dict[str, object],
    *,
    attack_telemetry: Mapping[str, object] | None,
    params: Mapping[str, object] | None,
    payback_window_hours: float,
    has_end_date: bool,
    apply_baseline_furnace_duty: bool = True,
) -> tuple[Vec4, dict[str, object]]:
    """Resolve Starbase payback prices: slow hub-ledger `value-plan` when active, else E1 baseline."""
    raw_vp = params.get(VALUE_PLAN_CONTEXT_PARAM_KEY) if isinstance(params, Mapping) else None
    vp_ctx = raw_vp if isinstance(raw_vp, Mapping) else None
    target_w123 = _coerce_w123(vp_ctx.get("target_w123")) if vp_ctx is not None else None
    if vp_ctx is None or target_w123 is None:
        return compute_problem_starbase_prices(
            problem,
            attack_telemetry=attack_telemetry,
            prev_prices=params.get("prev_starbase_prices") if isinstance(params, Mapping) else None,
            payback_window_hours=payback_window_hours,
            has_end_date=has_end_date,
        )

    mined_pig, b2_cap, spare_pig = _empire_pig_and_b2_flows(problem)
    cap_pig = 2.0 * b2_cap
    headroom = max(0.0, min(1.0, (cap_pig - mined_pig - spare_pig / 24.0) / max(cap_pig, 1.0))) if cap_pig > 0 else 0.0
    eff_pig_build = safe_cfg_bool(problem.get("pig_build_value_enabled"), True)
    build_pig_val = (
        compute_build_pig_unblock_value(
            problem,
            weights_123=target_w123,
            empire_pig_supply_hr=mined_pig + spare_pig / 24.0,
            b2_metal_cap_per_hour=b2_cap,
            payback_window_hours=payback_window_hours,
            has_end_date=has_end_date,
        )
        if eff_pig_build
        else 0.0
    )
    raw_w0 = max(0.5 * target_w123[0] * headroom, build_pig_val)
    raw_target4: Vec4 = (raw_w0, target_w123[0], target_w123[1], target_w123[2])
    prev_smooth = value_plan_smooth_state_from_mapping(vp_ctx.get("prev_smooth_state"))
    now_ts = coerce_finite_float(vp_ctx.get("now_ts"), coerce_finite_float(problem.get("live_snapshot_ts"), 0.0))
    half_life_h = coerce_finite_float(vp_ctx.get("half_life_hours"), VALUE_PLAN_HALF_LIFE_HOURS)
    final4, new_smooth = smooth_value_plan_prices(prev_smooth, raw_target4, now_ts=now_ts, half_life_hours=half_life_h)

    duty = max(0.0, min(1.0, coerce_finite_float(vp_ctx.get("realized_furnace_duty"), 0.0)))
    if apply_baseline_furnace_duty and duty > 0.0:
        problem["baseline_furnace_duty"] = duty

    raw_units = vp_ctx.get("supply_units")
    units_map = (
        {str(k): coerce_finite_float(v, 0.0) for k, v in raw_units.items()} if isinstance(raw_units, Mapping) else {}
    )
    vp_meta: dict[str, object] = {"source": "value_plan"}
    raw_ev_meta = vp_ctx.get("event_income_horizon")
    if isinstance(raw_ev_meta, Mapping):
        vp_meta["event_income_horizon"] = dict(raw_ev_meta)
    vp_res = ValuePlanResult(
        prices=final4,
        raw_target=new_smooth.raw_target,
        smooth_state=new_smooth,
        binding=str(vp_ctx.get("binding") or ""),
        supply_units=units_map,
        realized_furnace_duty=duty,
        realized_metal_per_hour=max(0.0, coerce_finite_float(vp_ctx.get("realized_metal_per_hour"), 0.0)),
        realized_pig_burn_per_hour=max(0.0, coerce_finite_float(vp_ctx.get("realized_pig_burn_per_hour"), 0.0)),
        active_hours=max(0, coerce_int(vp_ctx.get("active_hours"), 0)),
        complete_hours=max(0, coerce_int(vp_ctx.get("complete_hours"), 0)),
        evaluated_ts=now_ts,
        meta=vp_meta,
    )
    meta: dict[str, object] = {
        "source": "value_plan",
        "pig_headroom": round(headroom, 6),
        "pig_build_value": round(build_pig_val, 6),
        "realized_furnace_duty": round(duty, 6),
        "blended_with_previous": prev_smooth is not None,
        VALUE_PLAN_META_KEY: vp_res.as_mapping(),
    }
    return final4, meta


def resolve_runner_sim_bundle(
    problem: dict[str, object],
    *,
    val_mode: str,
    attack_telemetry: Mapping[str, object],
    params: Mapping[str, object] | None,
    price_pb_h: float,
    rem_end_h: float | None,
    fixed_inc: Mapping[str, float],
    slot_inc: Mapping[str, float],
    sat_enabled: bool,
    eff_weeks: int,
    h_cap: float | None,
    now_ts: float | None,
    merchant_weights: Vec4,
) -> tuple[Mapping[str, float], Mapping[str, float], Vec4, dict[str, object]]:
    """Resolve simulator attack streams, valuation weights, and Starbase price metadata for ``run_ai_planner``."""
    from backend.planner.ai._points_valuation import POINTS_VALUATION_MODE, resolve_runner_valuation_weights
    from backend.planner.ai._runner_params import resolve_runner_sim_attack_pair

    sb_weights, sb_meta = resolve_runner_starbase_prices(
        problem,
        attack_telemetry=attack_telemetry,
        params=params,
        payback_window_hours=price_pb_h,
        has_end_date=(rem_end_h is not None),
        apply_baseline_furnace_duty=(val_mode != POINTS_VALUATION_MODE),
    )
    sim_fixed, sim_slot = resolve_runner_sim_attack_pair(
        problem, fixed_inc, slot_inc, sat_enabled=sat_enabled, eff_weeks=eff_weeks, horizon_cap_hours=h_cap
    )
    horizon_h = float(h_cap) if h_cap is not None else float(eff_weeks) * 168.0
    val_weights = resolve_runner_valuation_weights(
        val_mode, sb_weights, merchant_weights, params, now_ts=now_ts, horizon_hours=horizon_h
    )
    return sim_fixed, sim_slot, val_weights, sb_meta


def build_runner_simulator(
    problem: dict[str, object],
    *,
    cfg: Mapping[str, object],
    val_mode: str,
    pb_hours: float,
    price_pb_h: float,
    use_measured_travel: bool,
    end_utc: str,
    rem_end_h: float | None,
    eff_weeks: int,
    h_cap: float | None,
    fixed_cc: int | None,
    sat_enabled: bool,
    attack_telemetry: Mapping[str, object],
    fixed_inc: Mapping[str, float],
    slot_inc: Mapping[str, float],
    params: Mapping[str, object] | None,
    now_ts: float | None,
) -> tuple[object, dict[str, object]]:
    """Construct ``EmpirePathSimulator`` with resolved valuation weights and Starbase metadata."""
    from backend.planner.ai._runner_params import merchant_price_weights, resolve_runner_spare_map
    from backend.planner.ai.simulator import EmpirePathSimulator

    sim_fixed, sim_slot, val_w, sb_meta = resolve_runner_sim_bundle(
        problem,
        val_mode=val_mode,
        attack_telemetry=attack_telemetry,
        params=params,
        price_pb_h=price_pb_h,
        rem_end_h=rem_end_h,
        fixed_inc=fixed_inc,
        slot_inc=slot_inc,
        sat_enabled=sat_enabled,
        eff_weeks=eff_weeks,
        h_cap=h_cap,
        now_ts=now_ts,
        merchant_weights=merchant_price_weights(),
    )
    sim = EmpirePathSimulator(
        problem,
        sim_fixed,
        slot_attack_income=sim_slot,
        fleet_command_center_level=fixed_cc,
        spare_percent=resolve_runner_spare_map(cfg),
        reward_weeks=eff_weeks,
        weekly_discount=coerce_finite_float(cfg["weekly_discount"], 0.90),
        transport_dispatch_delay_minutes=coerce_finite_float(cfg["transport_dispatch_delay_minutes"], 30.0),
        model_transport_travel=True,
        valuation_mode=val_mode,
        payback_window_hours=pb_hours,
        starbase_prices=val_w,
        use_measured_travel_law=use_measured_travel,
        horizon_cap_hours=h_cap,
        has_end_date=(rem_end_h is not None),
        account_end_utc=end_utc,
    )
    return sim, sb_meta


__all__ = [
    "VALUE_PLAN_CONTEXT_PARAM_KEY",
    "build_runner_simulator",
    "resolve_runner_sim_bundle",
    "resolve_runner_starbase_prices",
]
