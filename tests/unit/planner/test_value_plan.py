"""`value-plan`: slow 7-day hub-ledger Starbase weights, 4-component log-EMA, and honest furnace duty baseline."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from backend.core.starbase_value_plan import (
    VALUE_PLAN_HALF_LIFE_HOURS,
    ValuePlanSmoothState,
    compute_slow_hub_target_w123,
    smooth_value_plan_prices,
    value_plan_smooth_state_from_mapping,
)
from backend.db.queries.furnace_duty import FurnaceDutySample, compute_realized_furnace_duty
from backend.db.queries.hub_ledger import HubShipInflowHour
from backend.planner.ai._sim_production import ProductionModel
from backend.planner.ai._sim_setup import build_problem_data

BASE_TS = 1_795_600_800.0
YEAR_S = 365.0 * 86_400.0
HOUR_S = 3600.0
M = 1_000_000


def _hour(
    t_end: float,
    *,
    stock: tuple[int, int, int],
    inflow: tuple[float, float, float],
    complete: bool = True,
) -> HubShipInflowHour:
    st = {"pig_iron": 0, "metal": stock[0], "kryptonite": stock[1], "spice": stock[2]}
    fl = {"pig_iron": 0.0, "metal": inflow[0], "kryptonite": inflow[1], "spice": inflow[2]}
    z = {"pig_iron": 0, "metal": 0, "kryptonite": 0, "spice": 0}
    return HubShipInflowHour(
        bucket_start=t_end - HOUR_S,
        bucket_end=t_end,
        complete=complete,
        stock_start=st,
        stock_end=st,
        in_flight_cargo_start=z,
        in_flight_cargo_end=z,
        effective_stock_start=st,
        effective_stock_end=st,
        save_cargo_out=z,
        save_cargo_in=z,
        ship_spend=z,
        starbases_spend=z,
        starbases_ordered=0,
        realized_net_for_ships={k: int(v) for k, v in fl.items()},
        realized_net_for_ships_per_hour=fl,
    )


def test_value_plan_leaf_imports_only_stdlib_and_starbase_value() -> None:
    src = Path(__file__).resolve().parents[3] / "backend" / "core" / "starbase_value_plan.py"
    for node in ast.walk(ast.parse(src.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("backend"):
            assert node.module == "backend.core.starbase_value"
        elif isinstance(node, ast.Import):
            assert not any(a.name.startswith("backend") for a in node.names)


@pytest.mark.parametrize("offset_s", [0.0, -YEAR_S, YEAR_S])
def test_slow_hub_target_scale_invariance_cold_start_and_day1_spice_safety(offset_s: float) -> None:
    now = BASE_TS + offset_s + 48.0 * HOUR_S
    # Cold start (< 12 active hours) stays None -> fallback to E1.
    short = [
        _hour(now - i * HOUR_S, stock=(10 * M, 5 * M, 40 * M), inflow=(4.5 * M, 2.0 * M, 2.0 * M)) for i in range(11)
    ]
    assert compute_slow_hub_target_w123(short, now_ts=now) is None

    # 48h active hub: Day 1 has 0 Spice inflow (convoys off), Day 2 has full K-short inflows -> K scarce, Spice never spikes.
    hrs: list[HubShipInflowHour] = []
    for i in range(48):
        t_e = BASE_TS + offset_s + (i + 1) * HOUR_S
        if i < 24:
            hrs.append(_hour(t_e, stock=(20 * M, 10 * M, 30 * M), inflow=(4.4 * M, 2.5 * M, 0.0)))
        else:
            hrs.append(_hour(t_e, stock=(10 * M, 4 * M, 55 * M), inflow=(5.2 * M, 2.8 * M, 2.5 * M)))
    res = compute_slow_hub_target_w123(hrs, now_ts=now)
    assert res is not None and res.binding == "kryptonite" and res.active_hours == 48
    assert res.w123[1] == pytest.approx(1.0)
    assert 0.45 < res.w123[0] < 0.75
    assert res.w123[2] < 0.35

    # Exact scale invariance: 100x bigger empire produces identical w123.
    hrs_100x = [
        _hour(
            h.bucket_end,
            stock=(
                h.effective_stock_end["metal"] * 100,
                h.effective_stock_end["kryptonite"] * 100,
                h.effective_stock_end["spice"] * 100,
            ),
            inflow=(
                h.realized_net_for_ships_per_hour["metal"] * 100.0,
                h.realized_net_for_ships_per_hour["kryptonite"] * 100.0,
                h.realized_net_for_ships_per_hour["spice"] * 100.0,
            ),
        )
        for h in hrs
    ]
    res_100x = compute_slow_hub_target_w123(hrs_100x, now_ts=now)
    assert res_100x is not None and res_100x.w123 == pytest.approx(res.w123, abs=1e-5)


@pytest.mark.parametrize("offset_s", [0.0, -YEAR_S, YEAR_S])
def test_log_ema_smooths_all_four_weights_is_replan_rate_invariant_and_guards_stale_ts(offset_s: float) -> None:
    t0 = BASE_TS + offset_s
    seed = (0.55, 0.67, 1.0, 0.20)
    w0, st0 = smooth_value_plan_prices(None, seed, now_ts=t0)
    assert w0 == pytest.approx(seed) and st0.alpha == pytest.approx(1.0)
    assert value_plan_smooth_state_from_mapping(st0.as_mapping()) == st0

    # Target with noisy w_0 jump (0.90 vs 0.55): 4x1h replans == 1x4h replan (replan-frequency invariant!).
    tgt = (0.90, 0.62, 1.0, 0.10)
    one_step_w, one_step_st = smooth_value_plan_prices(st0, tgt, now_ts=t0 + 4.0 * HOUR_S)
    cur_st: ValuePlanSmoothState = st0
    for k in range(1, 5):
        _, cur_st = smooth_value_plan_prices(cur_st, tgt, now_ts=t0 + k * HOUR_S)
    assert cur_st.prices == pytest.approx(one_step_w, abs=1e-4)
    # 4h move with 72h half-life damps the +64% Pig jump to < +3%.
    assert abs(one_step_w[0] - seed[0]) < 0.025
    assert one_step_st.alpha == pytest.approx(1.0 - 2.0 ** (-4.0 / VALUE_PLAN_HALF_LIFE_HOURS), rel=1e-4)

    # Stale timestamp (restart with older snapshot) preserves persisted prices with alpha=0.
    stale_w, stale_st = smooth_value_plan_prices(one_step_st, (0.20, 1.0, 0.25, 0.20), now_ts=t0)
    assert stale_w == one_step_w and stale_st.alpha == 0.0 and stale_st.last_update_ts == one_step_st.last_update_ts


@pytest.mark.parametrize("offset_s", [0.0, -YEAR_S, YEAR_S])
def test_realized_furnace_duty_and_production_model_baseline_conserve_pig_and_metal(offset_s: float) -> None:
    t0 = BASE_TS + offset_s
    # Planet 1 (cap 400k/h) ON 100%, Planet 2 (cap 200k/h) OFF 0% -> capacity-weighted duty = 2/3.
    samples: list[FurnaceDutySample] = []
    for i in range(25):
        ts = t0 + i * 1800.0
        samples.append(FurnaceDutySample(ts=ts, planet_id=1, b2_level=26, b2_pct=100, b2_metal_cap_per_hour=400_000.0))
        samples.append(FurnaceDutySample(ts=ts, planet_id=2, b2_level=20, b2_pct=0, b2_metal_cap_per_hour=200_000.0))
    summary = compute_realized_furnace_duty(samples, since_ts=t0, until_ts=t0 + 12.0 * HOUR_S, half_life_hours=72.0)
    assert summary.duty_ratio == pytest.approx(2.0 / 3.0, abs=1e-3)
    assert summary.realized_metal_per_hour == pytest.approx(400_000.0, rel=1e-3)
    assert summary.realized_pig_burn_per_hour == pytest.approx(800_000.0, rel=1e-3)

    # ProductionModel with baseline_furnace_duty=0.5 blends rate_off 50/50 between OFF and ON with exact 2:1 conservation.
    planet_base = {
        "planet_id": 1,
        "coords": "01:001:01",
        "name": "Hub",
        "founded": True,
        "temperature_c": 25,
        "fields_max": 300,
        "solar_cells": 0,
        "levels": {"b1": 24, "b2": 20, "b3": 20, "b4": 18, "b5": 24, "b7": 10, "b10": 6},
        "resources": [1_000_000, 1_000_000, 1_000_000, 1_000_000],
    }
    prob_zero = {
        "speedup_factor": 20.0,
        "research_levels": {"r1": 10, "r2": 10},
        "planets": [planet_base],
        "steps": [],
    }
    prob_half = {**prob_zero, "baseline_furnace_duty": 0.5}
    d0 = build_problem_data(prob_zero, {"pig_iron": 0.0, "metal": 0.0, "kryptonite": 0.0, "spice": 0.0})
    d5 = build_problem_data(prob_half, {"pig_iron": 0.0, "metal": 0.0, "kryptonite": 0.0, "spice": 0.0})
    pm0, pm5 = ProductionModel(d0), ProductionModel(d5)
    lvls = [dict(planet_base["levels"])]
    out = [
        (
            pm0.planet_totals(0, lvls[0], 0, 10, 10)[0],
            pm0.planet_totals(0, lvls[0], 0, 10, 10)[0] - 2.0 * pm0.planet_totals(0, lvls[0], 0, 10, 10)[1],
            pm0.planet_totals(0, lvls[0], 0, 10, 10)[1],
            pm0.planet_totals(0, lvls[0], 0, 10, 10)[2],
            pm0.planet_totals(0, lvls[0], 0, 10, 10)[3],
            1.0,
            1.0,
        )
    ]
    r0 = pm0.compute_rates(lvls, [True], out)
    r5 = pm5.compute_rates(lvls, [True], out)
    assert r0.rate_off[1] == 0.0 and r5.rate_off[1] == pytest.approx(0.5 * r0.rate_on[1])
    assert r0.rate_off[0] - r5.rate_off[0] == pytest.approx(2.0 * r5.rate_off[1])
    assert r5.planet_rate_off[0] == pytest.approx(r5.rate_off)
