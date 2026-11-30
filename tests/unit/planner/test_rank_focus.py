"""Unit tests for `economy_focus='rank'` (`rank-focus`): settings, points AI, sink, Merchant, and scoreboard."""

from __future__ import annotations

from dataclasses import replace

import pytest

from backend.core.config import StrategyConfig
from backend.core.economy_focus import (
    ECONOMY_FOCUS_GROWTH,
    ECONOMY_FOCUS_RANK,
    ECONOMY_FOCUS_STARBASES,
    economy_focus_effective_key,
    effective_payback_window_days,
    effective_starbase_sink_enabled,
    format_economy_focus_label,
    hub_lender_withholds_starbase_reserve,
    is_growth_or_rank_economy_focus,
    is_rank_economy_focus,
    normalize_economy_focus,
    uses_demand_driven_furnaces,
)
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.parsing.trade import decode_merchant_target_id
from backend.planner.ai.runner import run_ai_planner
from backend.planner.economy_focus import (
    compute_growth_sink_extra_reserve,
    compute_rank_lender_horizon_reserve,
    evaluate_colony_loan_waits,
    is_rank_sink_paused_for_merchant,
)
from backend.planner.merchant import MERCHANT_MAX_TRADES_PER_CYCLE, plan_merchant_actions
from backend.planner.starbase_program import STARBASE_SHIP_ID, plan_starbase_program_actions
from scripts.mission_scoreboard_economy import Period
from scripts.mission_scoreboard_rank import (
    format_rank_metrics_day_line,
    rank_metrics_for_day,
    unpack_rank_snapshots,
    unpack_spend_actions,
)

NOW_TS: float = 1_795_950_000.0


def _make_hub(
    *,
    pig: int = 10_000_000,
    metal: int = 20_000_000,
    kry: int = 25_000_000,
    spice: int = 12_000_000,
    sto: int = 300_000_000,
) -> PlanetState:
    return PlanetState(
        planet_id=100,
        name="Hub",
        coords="02:380:01",
        planet_type="normal",
        temperature=25,
        fields_used=120,
        fields_max=340,
        resources=Resources(pig_iron=pig, metal=metal, kryptonite=kry, spice=spice),
        storage=Resources(pig_iron=sto, metal=sto, kryptonite=sto, spice=sto),
        energy=EnergyBalance(produced=60_000, used=20_000),
        buildings={
            "b1": 28,
            "b2": 24,
            "b3": 26,
            "b4": 22,
            "b5": 27,
            "b7": 10,
            "b8": 14,
            "b9": 13,
            "b10": 12,
            "b11": 16,
            "b12": 16,
            "b13": 16,
            "b14": 16,
            "b17": 4,
        },
        ships={"s3": 1500, "s11": 300, "s16": 97},
        economy_rates={"resource1": 100, "resource2": 0, "resource3": 100, "resource4": 100},
    )


def _make_colony(
    pid: int,
    coords: str,
    *,
    pig: int = 30_000_000,
    metal: int = 500_000,
    kry: int = 500_000,
    spice: int = 1_500_000,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"Col-{pid}",
        coords=coords,
        planet_type="normal",
        temperature=20,
        fields_used=90,
        fields_max=320,
        resources=Resources(pig_iron=pig, metal=metal, kryptonite=kry, spice=spice),
        storage=Resources(pig_iron=200_000_000, metal=200_000_000, kryptonite=200_000_000, spice=200_000_000),
        energy=EnergyBalance(produced=40_000, used=15_000),
        buildings={
            "b1": 26,
            "b2": 22,
            "b3": 24,
            "b4": 20,
            "b5": 25,
            "b7": 10,
            "b9": 6,
            "b10": 10,
            "b11": 16,
            "b12": 16,
            "b13": 16,
            "b14": 16,
            "b17": 1,
        },
        ships={"s3": 100},
        economy_rates={"resource1": 100, "resource2": 0, "resource3": 100, "resource4": 100},
    )


def _make_state(hub: PlanetState, *colonies: PlanetState) -> GameState:
    return GameState(
        universe_id=31,
        user_id=103603,
        nickname="cmdr",
        timestamp=NOW_TS,
        active_planet_id=hub.planet_id,
        planets=[hub, *colonies],
        researches={"r1": 14, "r2": 14, "r3": 12, "r4": 12, "r5": 10, "r15": 2},
        active_queues=[],
        speedup_factor=1.0,
    )


def test_rank_economy_focus_derives_policy_without_mutating_saved_fields() -> None:
    """`economy_focus='rank'` derives payback=0, lender-first, demand furnaces, without mutating saved fields."""
    base = StrategyConfig(payback_window_days=14.0, planner_valuation="starbase", starbase_sink_enabled=True)
    rank_cfg = replace(base, economy_focus=ECONOMY_FOCUS_RANK)

    assert normalize_economy_focus("RANK") == ECONOMY_FOCUS_RANK
    assert is_rank_economy_focus(rank_cfg) is True
    assert is_growth_or_rank_economy_focus(rank_cfg) is True
    assert uses_demand_driven_furnaces(rank_cfg) is True
    assert uses_demand_driven_furnaces(base) is False
    assert uses_demand_driven_furnaces(replace(base, economy_focus=ECONOMY_FOCUS_GROWTH)) is False
    assert effective_payback_window_days(rank_cfg) == pytest.approx(0.0)
    assert effective_starbase_sink_enabled(rank_cfg) is True
    assert hub_lender_withholds_starbase_reserve(rank_cfg) is False
    assert economy_focus_effective_key(rank_cfg) == (ECONOMY_FOCUS_RANK, 0.0)
    assert format_economy_focus_label(ECONOMY_FOCUS_RANK) == "Rank"

    # Saved settings stay untouched on round-trip switch back.
    assert rank_cfg.payback_window_days == pytest.approx(14.0)
    assert rank_cfg.planner_valuation == "starbase"
    assert rank_cfg.starbase_sink_enabled is True
    restored = replace(rank_cfg, economy_focus=ECONOMY_FOCUS_STARBASES)
    assert effective_payback_window_days(restored) == pytest.approx(14.0)
    assert hub_lender_withholds_starbase_reserve(restored) is True


def test_rank_ai_planner_uses_points_1_1_1_valuation_defers_b2_b4_and_caps_co_goals() -> None:
    """`run_ai_planner` under `rank` uses `points` (1:1:1:0 vs active Merchant w_spice), caps CO, defers b2/b4."""
    hub = _make_hub(pig=50_000_000, metal=20_000_000, kry=30_000_000, spice=10_000_000)
    col = _make_colony(201, "02:380:05", pig=40_000_000, metal=10_000_000, kry=25_000_000, spice=5_000_000)
    state = replace(_make_state(hub, col), speedup_factor=20.0)
    hub_co = {
        "b1": 29,
        "b2": 25,
        "b3": 27,
        "b4": 23,
        "b5": 30,
        "b7": 12,
        "b9": 13,
        "b11": 16,
        "b12": 16,
        "b13": 16,
        "b14": 16,
        "b17": 5,
    }
    col_co = {
        "b1": 28,
        "b2": 24,
        "b3": 26,
        "b4": 22,
        "b5": 30,
        "b7": 12,
        "b9": 8,
        "b11": 16,
        "b12": 16,
        "b13": 16,
        "b14": 16,
        "b17": 2,
    }
    co_by_pid = {100: hub_co, 201: col_co}
    co_target: dict[str, object] = {
        "schema_version": 1,
        "generated_at": "2026-11-29T00:00:00Z",
        "planned_research_levels": {"r1": 15, "r2": 15, "r15": 2},
        "planets": [
            {
                "planet_id": 100,
                "coords": "02:380:01",
                "name": "Hub",
                "temperature_c": 25,
                "fields_max": 340,
                "is_central_planet": True,
                "pays_for_research": True,
                "buildings": [{"key": k, "target_level": v} for k, v in hub_co.items()],
            },
            {
                "planet_id": 201,
                "coords": "02:380:05",
                "name": "Col-201",
                "temperature_c": 20,
                "fields_max": 320,
                "buildings": [{"key": k, "target_level": v} for k, v in col_co.items()],
            },
        ],
    }
    cfg = StrategyConfig(
        planner_mode="ai_planner",
        planner_valuation="starbase",
        payback_window_days=14.0,
        economy_focus=ECONOMY_FOCUS_RANK,
        starbase_program_enabled=True,
        max_planets=2,
    )
    res_no_merch = run_ai_planner(
        state,
        co_target,
        params={"economy_focus": ECONOMY_FOCUS_RANK, "reward_weeks": 26},
        starbase_config=cfg,
    )
    summary = res_no_merch["summary"]
    meta_p = res_no_merch["meta_parameters"]
    assert isinstance(summary, dict) and isinstance(meta_p, dict)
    pb_info = summary["payback"]
    assert isinstance(pb_info, dict)
    assert pb_info["valuation"] == "points"
    assert summary["prices"] == {"pig_iron": 1.0, "metal": 1.0, "kryptonite": 1.0, "spice": 0.0}
    assert pb_info["rejected"] == 0
    # GA defaults bounded to <= 3 generations and <= 6 population in rank mode.
    assert int(meta_p["ga_generations"]) <= 3
    assert int(meta_p["ga_population_size"]) <= 6
    assert meta_p["economy_focus"] == ECONOMY_FOCUS_RANK
    # Buildings stay capped at CO goals; b2/b4 defer behind mines/accelerators and still complete in the tail!
    steps = [s for s in res_no_merch["steps"] if isinstance(s, dict)]
    build_steps = [s for s in steps if s.get("kind") == "BUILD"]
    for stp in build_steps:
        pid = int(stp["planet_id"])
        ek = str(stp["entity_key"])
        lvl = int(stp["target_level"])
        p_co = co_by_pid.get(pid, {})
        if ek in p_co:
            assert lvl <= p_co[ek]
    # On colony 201, every b1/b3/b17 step must precede colony 201's b2 and b4 steps!
    c201_steps = [s for s in build_steps if int(s["planet_id"]) == 201]
    growth_idxs = [i for i, s in enumerate(c201_steps) if s["entity_key"] in ("b1", "b3", "b17")]
    tail_idxs = [i for i, s in enumerate(c201_steps) if s["entity_key"] in ("b2", "b4")]
    assert growth_idxs and tail_idxs
    assert max(growth_idxs) < min(tail_idxs)

    # With an active 24h Merchant window inside a 4-week (672h) horizon, w_spice = 6.0 * (24 / 672) > 0!
    res_merch = run_ai_planner(
        state,
        co_target,
        params={
            "economy_focus": ECONOMY_FOCUS_RANK,
            "reward_weeks": 4,
            "ga_generations": 0,
            "merchant_status": {"active": True, "ends_ts_estimate": NOW_TS + 86_400.0},
        },
        starbase_config=cfg,
    )
    merch_prices = res_merch["summary"]["prices"]
    assert merch_prices["pig_iron"] == pytest.approx(1.0)
    assert merch_prices["metal"] == pytest.approx(1.0)
    assert merch_prices["kryptonite"] == pytest.approx(1.0)
    assert merch_prices["spice"] == pytest.approx(6.0 * (24.0 / 672.0), rel=1e-4)


def test_rank_leftover_starbase_sink_reserves_all_colony_horizon_steps_and_pauses_during_merchant() -> None:
    """In `rank`, leftover s16 sink reserves ALL funded colony M/K/S steps inside horizon and pauses for Merchant."""
    hub = _make_hub(metal=10_000_000, kry=10_000_000, spice=5_000_000)
    c1 = _make_colony(201, "02:380:05", pig=30_000_000, metal=500_000, kry=500_000)
    c2 = _make_colony(202, "02:380:08", pig=30_000_000, metal=500_000, kry=500_000)
    state = _make_state(hub, c1, c2)
    cfg = StrategyConfig(
        economy_focus=ECONOMY_FOCUS_RANK,
        starbase_program_enabled=True,
        starbase_sink_enabled=True,
        hub_lender_enabled=True,
        allow_multi_planet=True,
        allow_transport=True,
        max_planets=3,
    )
    plan = [
        PlannedAction(
            priority="P1",
            kind="WAIT_RESOURCES",
            planet_id=201,
            planet_coords="02:380:05",
            target_id=3,
            target_name="Kryptonite mine",
            target_level=25,
            cost=Resources(pig_iron=10_000_000, metal=4_000_000, kryptonite=4_000_000),
            missing=Resources(pig_iron=0, metal=3_500_000, kryptonite=3_500_000),
            reason="AI-Planner #1: Kryptonite mine L25",
            executable_now=False,
        ),
        PlannedAction(
            priority="P1",
            kind="WAIT_RESOURCES",
            planet_id=202,
            planet_coords="02:380:08",
            target_id=5,
            target_name="Fusion plant",
            target_level=26,
            cost=Resources(pig_iron=10_000_000, metal=5_000_000, kryptonite=5_000_000),
            missing=Resources(pig_iron=0, metal=4_500_000, kryptonite=4_500_000),
            reason="AI-Planner #2: Fusion plant L26",
            executable_now=False,
        ),
    ]
    wait_snap = evaluate_colony_loan_waits(state, plan, cfg, now_ts=NOW_TS)
    assert len(wait_snap.entries) == 2
    rank_res = compute_rank_lender_horizon_reserve(wait_snap)
    # Reserves BOTH colonies' M/K/S shortfalls (+3% loan buffer), leaving < 3M Metal -> ZERO s16 sink!
    assert rank_res.metal >= 8_000_000 and rank_res.kryptonite >= 8_000_000
    eff_res, _ = compute_growth_sink_extra_reserve(state, plan, cfg, now_ts=NOW_TS)
    assert eff_res.metal >= rank_res.metal
    sink_blocked = plan_starbase_program_actions(
        state,
        cfg,
        existing_plan=plan,
        reserved_cost=eff_res,
        include_factory=False,
        include_squadron=False,
        include_sink=True,
        now_ts=NOW_TS,
    )
    assert [a for a in sink_blocked if a.kind == "BUILD_SHIP" and a.target_id == STARBASE_SHIP_ID] == []

    # With plenty of leftover loot Metal/Kry/Spice above both colonies' reserves -> leftover s16 builds!
    rich_state = _make_state(_make_hub(metal=25_000_000, kry=25_000_000, spice=10_000_000), c1, c2)
    sink_ok = plan_starbase_program_actions(
        rich_state,
        cfg,
        existing_plan=plan,
        reserved_cost=eff_res,
        include_factory=False,
        include_squadron=False,
        include_sink=True,
        now_ts=NOW_TS,
    )
    assert any(a.kind == "BUILD_SHIP" and a.target_id == STARBASE_SHIP_ID for a in sink_ok)

    # Merchant active pause gate: True only in `rank` while Merchant window is active and open.
    m_open = {"active": True, "ends_ts_estimate": NOW_TS + 3600.0}
    m_closed = {"active": True, "ends_ts_estimate": NOW_TS - 10.0}
    assert is_rank_sink_paused_for_merchant(cfg, m_open, now_ts=NOW_TS) is True
    assert is_rank_sink_paused_for_merchant(cfg, m_closed, now_ts=NOW_TS) is False
    assert (
        is_rank_sink_paused_for_merchant(replace(cfg, economy_focus=ECONOMY_FOCUS_GROWTH), m_open, now_ts=NOW_TS)
        is False
    )


def test_rank_merchant_rebalances_spice_metal_and_excess_kry_to_pig_and_never_sells_pig() -> None:
    """In `rank`, Merchant converts surplus Spice, Metal, & excess Kry (1 K -> 2 P) into Pig:Kry; never sells Pig."""
    # Hub has low Pig, high Kry (excess K > P / 2.16), surplus Spice & Metal.
    hub = _make_hub(pig=2_000_000, metal=10_000_000, kry=20_000_000, spice=8_000_000, sto=400_000_000)
    col = _make_colony(201, "02:380:05", pig=30_000_000, metal=500_000, kry=500_000, spice=100_000)
    state = _make_state(hub, col)
    cfg = StrategyConfig(
        economy_focus=ECONOMY_FOCUS_RANK,
        merchant_auto=True,
        merchant_recipe_balance=True,
        merchant_spice_reserve=1_000_000,
        merchant_min_trade=100_000,
        allow_multi_planet=True,
        starbase_program_enabled=True,
        hub_lender_enabled=True,
    )
    ai_plan = {
        "steps": [
            {
                "kind": "BUILD",
                "planet_id": 100,
                "planet_coords": "02:380:01",
                "entity_key": "b1",
                "target_level": 29,
                "cost": {"pig_iron": 25_000_000, "metal": 0, "kryptonite": 10_000_000, "spice": 0},
            }
        ]
    }
    # Colony 201 has a funded step needing 3M Metal -> Hub must keep >= 3M Metal for colony before converting surplus!
    funded_col_step = PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=201,
        planet_coords="02:380:05",
        target_id=5,
        target_name="Fusion plant",
        target_level=26,
        cost=Resources(pig_iron=10_000_000, metal=3_500_000, kryptonite=500_000),
        missing=Resources(pig_iron=0, metal=3_000_000, kryptonite=0),
        reason="AI-Planner #1: Fusion plant L26",
        executable_now=False,
    )
    m_status = {
        "active": True,
        "ends_ts_estimate": NOW_TS + 7200.0,
        "over_cap_trades_honored": True,
        "rates": {"pig_iron": 6.0, "metal": 2.5, "kryptonite": 3.0, "spice": 1.0},
    }
    acts = plan_merchant_actions(
        state,
        cfg,
        existing_plan=[funded_col_step],
        merchant_status=m_status,
        ai_plan_result=ai_plan,
        now_ts=NOW_TS,
    )
    assert 0 < len(acts) <= MERCHANT_MAX_TRADES_PER_CYCLE
    pairs = [decode_merchant_target_id(int(a.target_id or 0)) for a in acts]
    # ZERO trades sell Pig iron (`from_id == 1`)!
    assert all(p is not None and p[0] != 1 for p in pairs)
    # Spice -> Pig (4->1) and Metal -> Pig (2->1) must fire; Metal given respects colony's 3M (+3%) Metal reserve!
    assert (4, 1) in pairs
    metal_given = sum(int(a.target_level or 0) for a, p in zip(acts, pairs, strict=True) if p and p[0] == 2)
    assert 0 < metal_given <= (10_000_000 - 3_090_000)

    # Excess Kryptonite -> Pig (3 -> 1) when K > P / target_pk and Spice/Metal are already at floors!
    kry_heavy_hub = _make_hub(pig=1_000_000, metal=0, kry=20_000_000, spice=1_000_000, sto=400_000_000)
    acts_kp = plan_merchant_actions(
        _make_state(kry_heavy_hub),
        cfg,
        existing_plan=[],
        merchant_status=m_status,
        ai_plan_result=ai_plan,
        now_ts=NOW_TS,
    )
    kp_pairs = [decode_merchant_target_id(int(a.target_id or 0)) for a in acts_kp]
    assert kp_pairs == [(3, 1)]
    # Target ratio from ai_plan is 25M/10M = 2.5:1; g_k = (2.5*20M - 1M) / (2.5 + 2.0) = 10,888,888
    assert int(acts_kp[0].target_level or 0) == pytest.approx(10_888_888, abs=5)

    # Even on P1 unblock needing Metal when only Pig iron is spare, rank NEVER sells Pig iron -> Metal!
    pig_only_hub = _make_hub(pig=40_000_000, metal=0, kry=0, spice=500_000, sto=400_000_000)
    unblock_metal_act = PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=100,
        planet_coords="02:380:01",
        target_id=5,
        target_name="Fusion plant",
        target_level=28,
        cost=Resources(metal=1_000_000),
        missing=Resources(metal=1_000_000),
        reason="AI-Planner #1: Fusion plant L28",
        executable_now=False,
    )
    acts_no_p2m = plan_merchant_actions(
        _make_state(pig_only_hub),
        cfg,
        existing_plan=[unblock_metal_act],
        merchant_status=m_status,
        ai_plan_result=ai_plan,
        now_ts=NOW_TS,
    )
    assert all(decode_merchant_target_id(int(a.target_id or 0)) != (1, 2) for a in acts_no_p2m)

    # Guard check: merchant_auto=False and closed window emit nothing.
    assert (
        plan_merchant_actions(state, replace(cfg, merchant_auto=False), merchant_status=m_status, now_ts=NOW_TS) == []
    )
    assert (
        plan_merchant_actions(state, cfg, merchant_status={**m_status, "ends_ts_estimate": NOW_TS - 1.0}, now_ts=NOW_TS)
        == []
    )

    # Rank P1 unblock protects colony Spice floor and prefers Spice/Metal before Pig iron.
    col_unblock = _make_colony(
        201,
        "02:380:05",
        pig=60_000_000,
        metal=10_000_000,
        kry=500_000,
        spice=2_000_000,
    )
    p1_kry_step = PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=201,
        planet_coords="02:380:05",
        target_id=3,
        target_name="Kryptonite mine",
        target_level=25,
        cost=Resources(pig_iron=1_000_000, metal=0, kryptonite=1_500_000, spice=0),
        missing=Resources(kryptonite=1_000_000),
        reason="AI-Planner #1: Kryptonite mine L25",
        executable_now=False,
    )
    acts_unblk = plan_merchant_actions(
        _make_state(col_unblock),
        replace(cfg, allow_multi_planet=False, merchant_spice_reserve=2_000_000),
        existing_plan=[p1_kry_step],
        merchant_status=m_status,
        ai_plan_result=ai_plan,
        now_ts=NOW_TS,
    )
    p1_unblk_trades = [a for a in acts_unblk if a.priority == "P1" and "(Kryptonite mine" in a.target_name]
    assert p1_unblk_trades
    # Must spend Metal (id=2 -> Kry id=3), NOT Pig iron (id=1) and NOT protected Spice (at 2M reserve)!
    assert decode_merchant_target_id(int(p1_unblk_trades[0].target_id or 0)) == (2, 3)


def test_rank_ai_planner_ignores_historical_starbase_baseline_furnace_duty() -> None:
    """`rank` (`points`) ignores historical `realized_furnace_duty` from `value_plan_context`."""
    from backend.planner.ai.problem import build_path_problem
    from backend.planner.ai.simulator import EmpirePathSimulator

    hub = _make_hub(pig=20_000_000, metal=5_000_000, kry=10_000_000, spice=5_000_000)
    state = replace(_make_state(hub), speedup_factor=20.0)
    co_target: dict[str, object] = {
        "schema_version": 1,
        "generated_at": "2026-11-29T00:00:00Z",
        "planned_research_levels": {"r1": 14, "r2": 14, "r15": 2},
        "planets": [
            {
                "planet_id": 100,
                "coords": "02:380:01",
                "name": "Hub",
                "temperature_c": 25,
                "fields_max": 340,
                "is_central_planet": True,
                "pays_for_research": True,
                "buildings": [{"key": "b1", "target_level": 29}],
            }
        ],
    }
    problem = build_path_problem(state, co_target)
    problem["baseline_furnace_duty"] = 0.90
    sim_pts = EmpirePathSimulator(
        problem,
        {"pig_iron": 0.0, "metal": 0.0, "kryptonite": 0.0, "spice": 0.0},
        valuation_mode="points",
        starbase_prices=(1.0, 1.0, 1.0, 0.0),
    )
    sim_sb = EmpirePathSimulator(
        problem,
        {"pig_iron": 0.0, "metal": 0.0, "kryptonite": 0.0, "spice": 0.0},
        valuation_mode="starbase",
    )
    # Under points valuation, `rate_off` MUST have ZERO furnace Metal smelting (duty forced to 0.0),
    # whereas starbase valuation honors the 90% baseline furnace duty!
    assert sim_pts.rate_off[1] == pytest.approx(0.0)
    assert sim_sb.rate_off[1] > 0.0


def test_scoreboard_rank_metrics_points_pig_smelted_and_pmk_by_sink() -> None:
    """Scoreboard reports daily server_points delta, fallback PMK/2000, idle Pig smelted=0, and PMK by sink."""
    day = Period("2026-11-30", 1_796_000_000.0, 1_796_086_400.0)
    snaps = unpack_rank_snapshots(
        [
            (day.start - 600.0, 2_270_000, 2_269_500.0),
            (day.start + 43_200.0, 2_310_000, 2_309_000.0),
            (day.end - 300.0, 2_350_000, 2_349_000.0),
        ]
    )
    # Idle furnaces (`metal_per_hour == 0` even though `furnace_capacity_per_hour == 500k`) -> 0.0 Pig smelted!
    idle_furn = [
        (day.start + 1800.0, 0.0, 500_000.0, 0.0),
        (day.start + 43_200.0, 0.0, 500_000.0, 0.0),
        (day.end - 1800.0, 0.0, 500_000.0, 0.0),
    ]
    series = [
        (day.start + 3600.0, 10, 4_000_000.0, 0.0, 2_000_000.0, 500_000.0),
        (day.start + 43_200.0, 10, 4_000_000.0, 0.0, 2_000_000.0, 500_000.0),
    ]
    # Executed actions: 1 BUILD (100M Pig + 50M Kry), 1 RESEARCH (20M Kry + 10M Metal), 1 s16 Starbase (3M M + 2M K + 0.5M S)
    spend = unpack_spend_actions(
        [
            (
                day.start + 7200.0,
                "BUILD",
                100,
                "02:380:01",
                1,
                31,
                "Pig iron mine",
                "AI-Planner",
                '{"cost": {"pig_iron": 100000000, "metal": 0, "kryptonite": 50000000, "spice": 0}}',
            ),
            (
                day.start + 14_400.0,
                "RESEARCH",
                100,
                "02:380:01",
                1,
                15,
                "Mining technology",
                "AI-Planner",
                '{"cost": {"pig_iron": 0, "metal": 10000000, "kryptonite": 20000000, "spice": 0}}',
            ),
            (
                day.start + 21_600.0,
                "BUILD_SHIP",
                100,
                "02:380:01",
                16,
                2,
                "Imperial starbase",
                "Starbase sink",
                '{"ship_id": 16, "quantity": 2}',
            ),
        ]
    )
    rm = rank_metrics_for_day(snaps, idle_furn, series, spend, day)
    assert rm["points_source"] == "rank_snapshots"
    assert rm["points_gained"] == pytest.approx(80_000.0)
    assert rm["pig_smelted"] == pytest.approx(0.0)
    assert rm["smelting_points_lost"] == pytest.approx(0.0)
    pmk = rm["pmk_spent"]
    assert isinstance(pmk, dict)
    assert pmk["buildings"] == pytest.approx(150_000_000.0)
    assert pmk["research"] == pytest.approx(30_000_000.0)
    assert pmk["starbases"] == pytest.approx(10_000_000.0)  # 2 * (3M M + 2M K); Spice=0 PMK
    assert pmk["total"] == pytest.approx(190_000_000.0)
    rendered = format_rank_metrics_day_line(rm)
    assert "+80,000 pts" in rendered
    assert "Pig smelted 0.00M" in rendered
    assert "buildings 150.00M" in rendered
    assert "starbases 10.00M" in rendered

    # Fallback when `rank_snapshots` is empty: uses `PMK / 2000.0` + active smelting integrates `2 * metal_per_hour dt`.
    active_furn = [
        (day.start, 14.0, 500_000.0, 500_000.0),
        (day.end - 1.0, 14.0, 500_000.0, 500_000.0),
    ]
    rm_fb = rank_metrics_for_day([], active_furn, series, spend, day)
    assert rm_fb["points_source"] == "pmk_spend_fallback"
    assert rm_fb["points_gained"] == pytest.approx(190_000_000.0 / 2000.0)
    assert rm_fb["pig_smelted"] == pytest.approx(24.0 * 1_000_000.0, rel=1e-3)
    assert rm_fb["smelting_points_lost"] == pytest.approx(6_000.0, rel=1e-3)
    assert "[PMK/2000 est]" in format_rank_metrics_day_line(rm_fb)
