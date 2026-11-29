"""Unit & scenario tests for unified Pig iron value, reserve guard, furnace/merchant holds, and drift keys."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from backend.core import catalog
from backend.core.config import StrategyConfig, save_strategy_config, strategy_config_from_dict
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.core.settings import SETTING_SPEC_BY_KEY
from backend.planner import ai as ai_mod
from backend.planner._starbase_pig_value import (
    compute_hub_metal_reserve_shortfall,
    extract_ai_pig_metal_weights,
    merchant_pig_hold_rates,
    pig_smelting_unprofitable,
)
from backend.planner._starbase_prices import compute_starbase_price_vector
from backend.planner.ai._payback import (
    compute_problem_starbase_prices,
    dispatch_delay_settings_effective_key,
    pig_build_value_effective_key,
)
from backend.planner.ai._types import PATH_NEVER
from backend.planner.heuristics.blast_furnace import plan_ai_blast_furnace_throttles
from backend.planner.merchant import plan_merchant_actions
from backend.runtime.api.payloads.strategy_config import StrategyConfigData
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge._helpers_validation import validate_config_patch
from backend.runtime.bridge._planner_jobs_ai_runner import resolve_ai_job_params
from backend.runtime.bridge._planner_jobs_telemetry import detect_drift_reason
from backend.runtime.bridge.bridge import ModularGameApiBridge as GameApiBridge
from tests.goldens.scenarios import AI_PLANNER_PARAMS, ai_target_config, lategame_five_colonies


def _make_colony(
    pid: int,
    coords: str,
    name: str,
    *,
    b1: int = 24,
    b2: int = 22,
    b3: int = 16,
    b4: int = 20,
    b5: int = 26,
    b9: int = 6,
    b17: int = 0,
    pig: int = 500_000,
    metal: int = 500_000,
    kry: int = 500_000,
    spice: int = 500_000,
    b2_pct: int = 100,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        planet_type="normal",
        temperature=25,
        fields_used=120,
        fields_max=300,
        resources=Resources(pig, metal, kry, spice),
        storage=Resources(200_000_000, 200_000_000, 200_000_000, 200_000_000),
        energy=EnergyBalance(50_000, 20_000),
        buildings={
            "b1": b1,
            "b2": b2,
            "b3": b3,
            "b4": b4,
            "b5": b5,
            "b7": 12,
            "b8": 10,
            "b9": b9,
            "b10": 6,
            "b11": 20,
            "b12": 20,
            "b13": 20,
            "b14": 20,
            "b17": b17,
        },
        economy_rates={"resource1": 100, "resource2": b2_pct, "resource3": 100, "resource4": 100},
        ships={"s1": 100, "s2": 200, "s16": 3},
    )


def _kbound_fusion27_scenario(*, hub_b17: int = 1) -> tuple[GameState, dict[str, object]]:
    """K-bound hub (83M Metal, 50M Kry, 22M Spice) + 3 colonies waiting ~9h for ~3M Pig for b5 L27."""
    st = lategame_five_colonies()
    b5_27 = catalog.building_cost(5, 27)
    need_pig = max(0, int(b5_27["pig_iron"]) - 3_000_000)
    cols = [p for p in st.planets if p.planet_type == "normal"]
    planets: list[PlanetState] = []
    for idx, p in enumerate(cols):
        if idx == 0:
            planets.append(
                replace(
                    p,
                    buildings={
                        **p.buildings,
                        "b1": 26,
                        "b2": 26,
                        "b3": 16,
                        "b4": 22,
                        "b5": 26,
                        "b9": 13,
                        "b17": hub_b17,
                        "b11": 20,
                        "b12": 20,
                        "b13": 20,
                        "b14": 20,
                    },
                    resources=Resources(600_000, 83_000_000, 50_000_000, 22_000_000),
                    storage=Resources(200_000_000, 200_000_000, 200_000_000, 200_000_000),
                    economy_rates={"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
                    ships={**p.ships, "s2": 500, "s16": 3},
                )
            )
        else:
            planets.append(
                replace(
                    p,
                    buildings={
                        **p.buildings,
                        "b1": 26,
                        "b2": 22,
                        "b3": 16,
                        "b4": 21,
                        "b5": 26,
                        "b7": 12,
                        "b11": 20,
                        "b12": 20,
                        "b13": 20,
                        "b14": 20,
                    },
                    resources=Resources(need_pig, 500_000, 500_000, 500_000),
                    storage=Resources(200_000_000, 200_000_000, 200_000_000, 200_000_000),
                    economy_rates={"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
                )
            )
    k_state = replace(st, planets=tuple(planets), researches={**st.researches, "r15": 2}, speedup_factor=2.0)
    k_target = ai_target_config(k_state)
    for idx, tp in enumerate(k_target["planets"]):
        lv = dict(planets[idx].buildings)
        if idx in (1, 2, 3):
            lv["b5"] = 27
        lv["b1"] = lv["b1"] + 2
        lv["b2"] = lv["b2"] + 2
        lv["b3"] = lv["b3"] + 2
        tp["buildings"] = [{"key": k, "target_level": v} for k, v in lv.items()]
    k_target["planned_research_levels"] = {
        k: int(k_state.researches.get(k, 0)) for k in k_target["planned_research_levels"]
    }
    return k_state, k_target


def test_reserve_guard_caps_pig_value_and_preserves_50pct_blend() -> None:
    # Reserve guard enforces w_0 <= 0.49 * w_1 when hub_metal_reserve_shortfall > 0 (raw + blended).
    raw_w, meta_ok = compute_starbase_price_vector(
        mined_pig_per_hour=100_000.0,
        b2_metal_cap_per_hour=50_000.0,
        kryptonite_per_hour=10_000.0,
        spice_per_hour=10_000.0,
        build_pig_value=0.90,
        hub_metal_reserve_shortfall=0.0,
    )
    assert raw_w[0] == pytest.approx(0.90)
    assert meta_ok["pig_build_value"] == pytest.approx(0.90)

    guarded_w, meta_short = compute_starbase_price_vector(
        mined_pig_per_hour=100_000.0,
        b2_metal_cap_per_hour=50_000.0,
        kryptonite_per_hour=10_000.0,
        spice_per_hour=10_000.0,
        prev_prices=(0.95, 0.20, 1.0, 0.20),
        build_pig_value=0.90,
        hub_metal_reserve_shortfall=1_000_000.0,
    )
    assert (2.0 * guarded_w[0]) < guarded_w[1]
    assert guarded_w[0] == pytest.approx(0.49 * guarded_w[1])
    assert meta_short["blended_with_previous"] is True

    # 50% blend keeps w_0 smooth instead of jumping straight to 0 on one run.
    blended_zero, _ = compute_starbase_price_vector(
        mined_pig_per_hour=200_000.0,
        b2_metal_cap_per_hour=50_000.0,
        kryptonite_per_hour=20_000.0,
        spice_per_hour=20_000.0,
        prev_prices=(0.80, 0.20, 1.0, 0.20),
        build_pig_value=0.0,
        blend_zero_pig=True,
    )
    assert blended_zero[0] == pytest.approx(0.40)

    # Real hub reserve check: at 83M Metal reserve_shortfall=0; when hub Metal < horizon_reserve (9M at b17=2), shortfall > 0.
    st_b17_1, _ = _kbound_fusion27_scenario(hub_b17=1)
    st_b17_2, _ = _kbound_fusion27_scenario(hub_b17=2)
    cfg = StrategyConfig()
    assert compute_hub_metal_reserve_shortfall(st_b17_1, cfg) == 0.0
    assert compute_hub_metal_reserve_shortfall(st_b17_2, cfg) == 0.0
    st_low_metal = replace(
        st_b17_2,
        planets=(
            replace(st_b17_2.planets[0], resources=replace(st_b17_2.planets[0].resources, metal=8_000_000)),
            *st_b17_2.planets[1:],
        ),
    )
    assert compute_hub_metal_reserve_shortfall(st_low_metal, cfg) == pytest.approx(1_000_000.0)
    prob_low = ai_mod.build_path_problem(st_low_metal, ai_target_config(st_low_metal), starbase_config=cfg)
    w_prob_2, meta_prob_2 = compute_problem_starbase_prices(prob_low)
    assert (2.0 * w_prob_2[0]) < w_prob_2[1]
    assert meta_prob_2["hub_metal_reserve_shortfall"] == pytest.approx(1_000_000.0)


def test_kbound_tonight_fixture_vs_71m_idle_pig_and_switch_off() -> None:
    k_st, k_tgt = _kbound_fusion27_scenario(hub_b17=1)
    cfg = StrategyConfig(
        planner_mode="ai_planner", ai_adaptive_execution=True, allow_multi_planet=True, allow_transport=True
    )

    # Before: toggle False + legacy 120m delay -> w_0 == 0, furnaces kept 100% by surplus_smelt.
    cfg_off = replace(cfg, ai_pig_build_value_enabled=False, transport_dispatch_delay_minutes=120.0)
    plan_off = ai_mod.run_ai_planner(
        k_st,
        k_tgt,
        params={**AI_PLANNER_PARAMS, "ai_pig_build_value_enabled": False, "transport_dispatch_delay_minutes": 120.0},
        starbase_config=cfg_off,
    )
    assert plan_off["summary"]["prices"]["pig_iron"] == 0.0
    acts_off, _ = ai_mod.reconcile_live_ai_actions(k_st, plan_off, cfg_off)
    bf_off = plan_ai_blast_furnace_throttles(
        k_st,
        acts_off,
        [],
        cfg_off,
        enable_donor_smelting=True,
        enable_surplus_smelting=True,
        ai_plan_result=plan_off,
        now_ts=k_st.timestamp,
    )
    assert [a for a in bf_off if a.target_level == 0] == []

    # After: toggle True + 30m delay -> w_2 == 1.0, 2*w_0 >= w_1 in plan prices, while furnace-duty ends
    # empire-wide blanket 2*w_0 >= w_1 furnace shutoffs (only steps passing the per-colony 1.5x test pause).
    plan_on = ai_mod.run_ai_planner(
        k_st,
        k_tgt,
        params={**AI_PLANNER_PARAMS, "ai_pig_build_value_enabled": True, "transport_dispatch_delay_minutes": 30.0},
        starbase_config=cfg,
    )
    prices_on = plan_on["summary"]["prices"]
    assert prices_on["kryptonite"] == 1.0
    assert prices_on["pig_iron"] > 0.0
    assert (2.0 * prices_on["pig_iron"]) >= prices_on["metal"]
    acts_on, _ = ai_mod.reconcile_live_ai_actions(k_st, plan_on, cfg)
    bf_on = plan_ai_blast_furnace_throttles(
        k_st,
        acts_on,
        [],
        cfg,
        enable_donor_smelting=True,
        enable_surplus_smelting=True,
        ai_plan_result=plan_on,
        now_ts=k_st.timestamp,
    )
    assert [a for a in bf_on if a.target_level == 0] == []

    # 71M idle Pig still yields w_0 == 0 and 0 b1 upgrades in first 10 steps.
    lg = lategame_five_colonies()
    idle_ps = [
        replace(p, resources=Resources(18_000_000, 500_000, 500_000, 500_000)) if p.planet_type == "normal" else p
        for p in lg.planets
    ]
    idle_st = replace(lg, planets=tuple(idle_ps))
    idle_plan = ai_mod.run_ai_planner(
        idle_st,
        ai_target_config(idle_st),
        params={**AI_PLANNER_PARAMS, "ai_pig_build_value_enabled": True, "transport_dispatch_delay_minutes": 30.0},
        starbase_config=cfg,
    )
    assert idle_plan["summary"]["prices"]["pig_iron"] == 0.0
    assert sum(1 for s in idle_plan["steps"][:10] if s["entity_key"] == "b1") == 0


def test_adaptive_furnace_pig_wait_suppression_and_keep_hours_protection() -> None:
    p1 = _make_colony(901, "02:380:01", "Hub", pig=1_000_000, metal=500_000, b2_pct=100)
    p2 = _make_colony(902, "02:380:02", "WaitCol", pig=200_000, metal=100_000, b2_pct=100)
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="T",
        timestamp=1_700_000_000.0,
        planets=(p1, p2),
        active_planet_id=901,
    )
    cfg = StrategyConfig(
        planner_mode="ai_planner", ai_adaptive_execution=True, allow_multi_planet=True, allow_transport=True
    )
    # Colony 902 waits for BOTH Metal AND Pig iron while 2*w_0 >= w_1 -> furnace must drop to 0%.
    wait_p2 = PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=902,
        planet_coords="02:380:02",
        target_id=5,
        target_name="Fusion plant L27",
        target_level=27,
        cost=Resources(pig_iron=3_200_000, metal=1_500_000, kryptonite=1_500_000, spice=0),
        missing=Resources(pig_iron=3_000_000, metal=1_400_000, kryptonite=1_000_000, spice=0),
        reason="Waiting for Fusion plant 27 Pig iron & Metal",
        executable_now=False,
    )
    ai_unprof = {
        "summary": {
            "valuation": "starbase",
            "prices": {"pig_iron": 0.40, "metal": 0.15, "kryptonite": 1.0, "spice": 0.2},
        },
        "steps": [],
    }
    wait_list = [wait_p2]
    throttles = plan_ai_blast_furnace_throttles(
        st,
        wait_list,
        [],
        cfg,
        enable_donor_smelting=True,
        enable_surplus_smelting=True,
        idle_complete_pids={901},
        ai_plan_result=ai_unprof,
        now_ts=st.timestamp,
    )
    # Under furnace-duty + Commit 3 starvation bound: idle 901 is never blanket-stopped by 2*w0 >= w1;
    # unpriced 902 (t_on > 24h, no transport) pauses ONLY under the 24h starvation bound, and stays ON when funded.
    p1_stops = [a for a in throttles if a.planet_id == 901 and a.target_level == 0]
    p2_stops = [a for a in throttles if a.planet_id == 902 and a.target_level == 0]
    assert p1_stops == []
    assert len(p2_stops) == 1 and "24h starvation bound" in p2_stops[0].reason
    funded_tr = PlannedAction(
        priority="P1",
        kind="TRANSPORT",
        planet_id=901,
        planet_coords="02:380:01",
        target_id=902,
        target_level=None,
        target_name="Transport -> 02:380:02 (WaitCol)",
        cost=Resources(pig_iron=1_000_000),
        missing=Resources(),
        reason="Supply WaitCol [02:380:02] for Fusion plant 27",
        executable_now=True,
    )
    wait_funded = [wait_p2]
    throttles_funded = plan_ai_blast_furnace_throttles(
        st,
        wait_funded,
        [funded_tr],
        cfg,
        enable_donor_smelting=True,
        enable_surplus_smelting=True,
        idle_complete_pids={901},
        ai_plan_result=ai_unprof,
        now_ts=st.timestamp,
    )
    assert [a for a in throttles_funded if a.target_level == 0] == []
    assert "[Furnace stays on:" in wait_funded[0].reason

    # Reserve short (2*w_0 < w_1) AND upcoming merchant_pig_keep_hours protects scheduled Pig need from surplus_smelt.
    ai_prof = {
        "created_ts": st.timestamp,
        "summary": {
            "valuation": "starbase",
            "prices": {"pig_iron": 0.04, "metal": 0.15, "kryptonite": 1.0, "spice": 0.2},
        },
        "steps": [
            {
                "seq": 1,
                "kind": "BUILD",
                "planet_id": 901,
                "planet_coords": "02:380:01",
                "entity_key": "b5",
                "entity_name": "Fusion plant",
                "target_level": 27,
                "start_sec": 3600.0,
                "cost": {"pig_iron": 5_000_000, "metal": 0, "kryptonite": 1_500_000, "spice": 0},
            }
        ],
    }
    p1_idle = replace(p1, economy_rates={"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100})
    st_keep = GameState(
        universe_id=31,
        user_id=1,
        nickname="T",
        timestamp=st.timestamp,
        planets=(p1_idle,),
        active_planet_id=901,
    )
    acts_keep = plan_ai_blast_furnace_throttles(
        st_keep,
        [],
        [],
        replace(cfg, merchant_pig_keep_hours=24.0),
        enable_surplus_smelting=True,
        ai_plan_result=ai_prof,
        now_ts=st.timestamp,
    )
    assert len(acts_keep) == 1 and acts_keep[0].target_level == 0


def test_sim_wait_no_deadlock_with_rate_on_pig_zero_and_exposes_pos0_wait() -> None:
    from backend.planner.ai._sim_transport import TransportScheduler

    # Minimal TransportScheduler check verifying (1) vs (0, 1, 2, 3) smelting event timing.
    data = SimpleNamespace(
        cost=[(100.0, 20.0, 0.0, 0.0)],
        cost_floor=[(100.0, 20.0, 0.0, 0.0)],
        pay_planet=[1],
        planet_count=2,
        model_transport_travel=True,
        pig_build_value_enabled=True,
        research_levels={},
        fallback_distance_units=100.0,
        fallback_time_factor=0.5,
        use_measured_travel_law=False,
        empire_transport_ships={},
        dispatch_delay_hours=0.5,
        initial_arrivals=(),
    )
    sched = object.__new__(TransportScheduler)
    sched._data = data  # type: ignore[assignment]
    sched.in_transit_to = [[0.0, 0.0, 0.0, 0.0], [0.0, 0.0, 0.0, 0.0]]
    sched.max_lead_hours_by_dst = [1.0, 1.0]
    sched.min_lead_hours_by_dst = [1.0, 1.0]

    # When rate_on[0] == 0 while Metal (pos=1) covers in 2h: must return 2h (not PATH_NEVER deadlock!).
    w_nodeadlock = sched.hours_to_stock_event(
        0,
        True,
        [10.0, 0.0, 0.0, 0.0],
        [[10.0, 0.0, 0.0, 0.0], [0.0, 0.0, 0.0, 0.0]],
        (10.0, 0.0, 0.0, 0.0),
        (0.0, 10.0, 0.0, 0.0),
        [(10.0, 0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 0.0)],
        [(0.0, 10.0, 0.0, 0.0), (0.0, 10.0, 0.0, 0.0)],
    )
    assert w_nodeadlock == pytest.approx(1.0)

    # When Metal has huge local_wait (20h) and dispatch_wait=0 while pos=0 needs dispatch wait (1h),
    # exposes 1h instead of sleeping 20h behind positions=(1,).
    w_pig_dispatch = sched.hours_to_stock_event(
        0,
        True,
        [60.0, 50.0, 0.0, 0.0],
        [[60.0, 50.0, 0.0, 0.0], [0.0, 0.0, 0.0, 0.0]],
        (40.0, 0.0, 0.0, 0.0),
        (20.0, 1.0, 0.0, 0.0),
        [(20.0, 0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 0.0)],
        [(20.0, 1.0, 0.0, 0.0), (0.0, 1.0, 0.0, 0.0)],
    )
    assert w_pig_dispatch == pytest.approx(2.0)
    assert w_pig_dispatch < PATH_NEVER


def test_merchant_pig_holds_for_bulk_and_recipe() -> None:
    rates = {"pig_iron": 6.0, "metal": 2.5, "kryptonite": 3.0, "spice": 1.0}
    # w_0 >= max_q(w_q * r_q) halts all Pig swaps; w_0 >= w_1 * r_M halts Pig->Metal only.
    assert merchant_pig_hold_rates((0.60, 0.20, 1.0, 0.30), rates) == (True, True)
    assert merchant_pig_hold_rates((0.30, 0.20, 1.0, 0.30), rates) == (False, True)
    assert merchant_pig_hold_rates((0.05, 0.20, 1.0, 0.30), rates) == (False, False)

    hub = _make_colony(
        1, "02:380:01", "Hub", b9=13, b17=1, pig=40_000_000, metal=10_000_000, kry=200_000, spice=5_000_000
    )
    col = _make_colony(2, "02:380:02", "Col", b9=1, pig=20_000_000, metal=100_000, kry=100_000, spice=500_000)
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="M",
        timestamp=1_700_000_000.0,
        planets=(hub, col),
        active_planet_id=1,
        researches={"r15": 2},
    )
    ms = {
        "active": True,
        "first_seen_ts": st.timestamp,
        "last_seen_ts": st.timestamp,
        "cooldown_until_ts": None,
        "rates": rates,
    }
    cfg = StrategyConfig(merchant_auto=True, planner_valuation="starbase", ai_pig_build_value_enabled=True)

    ai_hold_all = {
        "summary": {
            "valuation": "starbase",
            "prices": {"pig_iron": 0.60, "metal": 0.20, "kryptonite": 1.0, "spice": 0.30},
        },
        "steps": [],
    }
    acts_all = plan_merchant_actions(st, cfg, merchant_status=ms, ai_plan_result=ai_hold_all, now_ts=st.timestamp)
    assert not any(a.cost.pig_iron > 0 for a in acts_all)

    ai_hold_metal = {
        "summary": {
            "valuation": "starbase",
            "prices": {"pig_iron": 0.30, "metal": 0.20, "kryptonite": 1.0, "spice": 0.30},
        },
        "steps": [],
    }
    acts_metal = plan_merchant_actions(st, cfg, merchant_status=ms, ai_plan_result=ai_hold_metal, now_ts=st.timestamp)
    assert any(a.cost.pig_iron > 0 and "Kryptonite" in a.target_name for a in acts_metal)
    assert not any(a.cost.pig_iron > 0 and "Metal" in a.target_name for a in acts_metal)
    assert extract_ai_pig_metal_weights(ai_hold_all, replace(cfg, ai_pig_build_value_enabled=False)) is None
    assert pig_smelting_unprofitable((0.49, 1.0, 1.0, 0.2)) is False
    assert pig_smelting_unprofitable((0.50, 1.0, 1.0, 0.2)) is True


def test_config_drift_keys_and_sync_payback_params(tmp_path: Path) -> None:
    assert "ai_pig_build_value_enabled" in SETTING_SPEC_BY_KEY
    assert "transport_dispatch_delay_minutes" in SETTING_SPEC_BY_KEY
    assert ai_mod.DEFAULT_AI_PLANNER_PARAMS["ai_pig_build_value_enabled"] is True
    assert ai_mod.DEFAULT_AI_PLANNER_PARAMS["transport_dispatch_delay_minutes"] == 30.0
    assert getattr(StrategyConfigData(), "ai_pig_build_value_enabled") is True
    assert getattr(StrategyConfigData(), "transport_dispatch_delay_minutes") == 30.0
    assert validate_config_patch({"ai_pig_build_value_enabled": False, "transport_dispatch_delay_minutes": 120}) is None
    with pytest.raises(ApiRequestError):
        validate_config_patch({"ai_pig_build_value_enabled": "yes"}, strict_bools=True)
    with pytest.raises(ApiRequestError):
        validate_config_patch({"transport_dispatch_delay_minutes": 2000})
    cfg_over = strategy_config_from_dict({"ai_pig_build_value_enabled": False, "transport_dispatch_delay_minutes": 120})
    assert (cfg_over.ai_pig_build_value_enabled, cfg_over.transport_dispatch_delay_minutes) == (False, 120.0)

    # Legacy plan lacking both keys resolves to (False, 120.0) so default live config auto-replans once.
    assert pig_build_value_effective_key(None) is False
    assert pig_build_value_effective_key({}) is False
    assert dispatch_delay_settings_effective_key(None) == 120.0
    assert dispatch_delay_settings_effective_key({}) == 120.0

    cfg_default = StrategyConfig(planner_mode="ai_planner")
    cfg_path = tmp_path / "cfg.json"
    save_strategy_config(cfg_default, cfg_path)
    bridge = GameApiBridge(client_factory=lambda _p: mock.MagicMock(), config_path=cfg_path, db_path=tmp_path / "s.db")
    try:
        p1, p2 = _make_colony(101, "02:380:01", "Hub"), _make_colony(102, "02:380:02", "Col")
        st = GameState(universe_id=31, user_id=1, nickname="D", timestamp=1_700_000_000.0, planets=(p1, p2))
        base_meta = {"planner_valuation": "starbase", "payback_window_days": 14.0, "ai_use_measured_travel_law": True}
        res_missing_pig = {
            "schema_version": 1,
            "meta_parameters": base_meta,
            "attack_telemetry": {"median_loot": {"spice_eq": 0.0}},
            "summary": {"colonies_founded": 2},
            "steps": [],
        }
        rec = {"id": 2, "result": res_missing_pig}
        assert (
            detect_drift_reason(bridge.ctx, bridge.ledgers, st, rec, res_missing_pig, 100.0, 200.0, cfg=cfg_default)
            == "pig_value_config_changed"
        )
        res_old_delay = {
            **res_missing_pig,
            "meta_parameters": {**base_meta, "ai_pig_build_value_enabled": True},
        }
        assert (
            detect_drift_reason(bridge.ctx, bridge.ledgers, st, rec, res_old_delay, 100.0, 200.0, cfg=cfg_default)
            == "dispatch_delay_config_changed"
        )
        res_cur = {
            **res_missing_pig,
            "meta_parameters": {
                **base_meta,
                "ai_pig_build_value_enabled": True,
                "ai_slot_saturation_enabled": True,
                "ai_accelerator_payback_enabled": True,
                "transport_dispatch_delay_minutes": 30.0,
            },
        }
        assert detect_drift_reason(bridge.ctx, bridge.ledgers, st, rec, res_cur, 100.0, 200.0, cfg=cfg_default) is None

        _, _, run_p, pers_p = resolve_ai_job_params(
            {"id": 1, "result": {"schema_version": 1, "planets": [], "planned_research_levels": {}}},
            None,
            params={},
            auto_run_config_if_missing=False,
            override_config_run_id=None,
            override_config_result=None,
            cfg=cfg_over,
        )
        assert (run_p["ai_pig_build_value_enabled"], pers_p["transport_dispatch_delay_minutes"]) == (False, 120.0)
        assert (run_p["ai_pig_build_value_enabled"], run_p["transport_dispatch_delay_minutes"]) == (False, 120.0)
    finally:
        bridge.close()


def test_hub_metal_shortfall_reads_capacity_need_under_binding_mode() -> None:
    st = lategame_five_colonies()
    cols = [p for p in st.planets if p.planet_type == "normal"]
    hub = replace(
        cols[0],
        buildings={**cols[0].buildings, "b9": 13, "b17": 2},
        resources=Resources(pig_iron=6_000_000, metal=1_280_000, kryptonite=17_060_000, spice=25_000_000),
    )
    st_bind = replace(
        st,
        planets=(hub, *cols[1:]),
        speedup_factor=20.0,
        researches={**st.researches, "r15": 8},
        raid_stats={
            "hub_lender_inflow": {
                "loot_by_origin_48h": {
                    str(hub.planet_id): {
                        "pig_iron": 0,
                        "metal": 40_000_000,
                        "kryptonite": 40_000_000,
                        "spice": 20_000_000,
                    }
                },
                "convoy_arrivals_48h": {
                    str(hub.planet_id): {
                        "pig_iron": 0,
                        "metal": 40_000_000,
                        "kryptonite": 10_000_000,
                        "spice": 10_000_000,
                    }
                },
            }
        },
    )
    cfg_bind = StrategyConfig(hub_lender_enabled=True, hub_lender_reserve_mode="binding")
    from backend.planner.heuristics._hub_lender_pool import summarize_hub_lender

    summary = summarize_hub_lender(st_bind, cfg_bind)
    # In binding mode with 24h=0 and 48h=20M/12h, inflow_hi=20M, inflow_lo=0 -> reserve.metal=21.28M (> stock),
    # while capacity_need.metal stays 84M and shortfall is unaffected (neither silenced nor distorted).
    assert summary["horizon_reserve"]["metal"] == 21_280_000
    assert summary["capacity_need"]["metal"] == 84_000_000
    assert summary["inflow_horizon"]["metal"] == 0
    shortfall_no24 = compute_hub_metal_reserve_shortfall(st_bind, cfg_bind)
    assert shortfall_no24 == 84_000_000 - 1_280_000

    # With both 24h and 48h inflows present, shortfall subtracts inflow_horizon.metal (= min(24h,48h) scaled to 12h).
    st_both = replace(
        st_bind,
        raid_stats={
            "hub_lender_inflow": {
                **st_bind.raid_stats["hub_lender_inflow"],
                "loot_by_origin_24h": {
                    str(hub.planet_id): {
                        "pig_iron": 0,
                        "metal": 30_000_000,
                        "kryptonite": 20_000_000,
                        "spice": 10_000_000,
                    }
                },
                "convoy_arrivals_24h": {
                    str(hub.planet_id): {
                        "pig_iron": 0,
                        "metal": 20_000_000,
                        "kryptonite": 5_000_000,
                        "spice": 5_000_000,
                    }
                },
            }
        },
    )
    # 48h rate = 80M/48h -> 20M/12h; 24h rate = 50M/24h -> 25M/12h; lo = 20M -> shortfall = 84M - 1.28M - 20M.
    assert compute_hub_metal_reserve_shortfall(st_both, cfg_bind) == 84_000_000 - 1_280_000 - 20_000_000
