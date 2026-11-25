"""Unit & integration tests for measured accelerator payback (b17 & b7), expansion, exemptions, and drift."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from unittest import mock

import pytest

from backend.core.config import StrategyConfig, save_strategy_config, strategy_config_from_dict
from backend.core.model import EnergyBalance, GameState, PlanetState, QueueJob, Resources
from backend.core.settings import SETTING_SPEC_BY_KEY
from backend.planner import ai as ai_mod
from backend.planner._accelerator_payback import (
    accelerator_payback_settings_effective_key,
    compute_shipyard_ledger_b17_gain,
    compute_teleporter_b17_prereq_levels,
    evaluate_accelerator_builder_payback,
    resolve_accelerator_payback_enabled,
)
from backend.planner.config_optimizer.projection import compute_yearly_ships_per_week_projection
from backend.runtime.api.payloads.strategy_config import StrategyConfigData
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge._helpers_validation import validate_config_patch
from backend.runtime.bridge._planner_jobs_ai_runner import resolve_ai_job_params
from backend.runtime.bridge._planner_jobs_telemetry import detect_ai_config_drift, detect_drift_reason
from backend.runtime.bridge.bridge import ModularGameApiBridge as GameApiBridge


def _planet(
    pid: int,
    coords: str,
    name: str,
    *,
    b1: int = 2,
    b2: int = 12,
    b3: int = 2,
    b4: int = 0,
    b5: int = 14,
    b7: int = 6,
    b8: int = 8,
    b9: int = 1,
    b10: int = 4,
    b11: int = 18,
    b12: int = 18,
    b13: int = 18,
    b14: int = 18,
    b17: int = 0,
    b18: int = 0,
    temp: int = 5,
    fields_used: int = 90,
    fields_max: int = 315,
    pig: int = 1_000_000,
    metal: int = 1_000_000,
    kry: int = 1_000_000,
    spice: int = 500_000,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        planet_type="normal",
        temperature=temp,
        fields_used=fields_used,
        fields_max=fields_max,
        resources=Resources(pig, metal, kry, spice),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        energy=EnergyBalance(50_000, 10_000),
        buildings={
            "b1": b1,
            "b2": b2,
            "b3": b3,
            "b4": b4,
            "b5": b5,
            "b7": b7,
            "b8": b8,
            "b9": b9,
            "b10": b10,
            "b11": b11,
            "b12": b12,
            "b13": b13,
            "b14": b14,
            "b17": b17,
            "b18": b18,
        },
        economy_rates={"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
        ships={"s1": 50, "s16": 2},
    )


def test_ledger_binding_shipyard_b17_gain() -> None:
    now = 1_700_000_000.0
    hub = _planet(
        101,
        "02:380:01",
        "Hub",
        b1=45,
        b2=45,
        b3=42,
        b4=38,
        b5=45,
        b7=12,
        b9=13,
        b17=1,
        pig=0,
        metal=800_000_000,
        kry=800_000_000,
        spice=400_000_000,
    )
    col_low_income = _planet(
        102,
        "02:380:02",
        "Quiet",
        b1=1,
        b2=1,
        b3=1,
        b4=1,
        b5=5,
        b7=12,
        b9=13,
        b17=1,
        pig=0,
        metal=100,
        kry=100,
        spice=100,
    )
    cfg = StrategyConfig(starbase_queue_horizon_hours=12.0, starbase_min_weapons_factory_level=13)

    idle_state = GameState(
        universe_id=31,
        user_id=1,
        nickname="S",
        timestamp=now,
        speedup_factor=1.0,
        planets=(hub,),
        researches={"r1": 10, "r2": 10, "r15": 2},
    )
    assert compute_shipyard_ledger_b17_gain(idle_state, cfg, planet=hub, from_b17=1, to_b17=2) == (
        0.0,
        0.0,
        0.0,
        0.0,
    )

    low_inc_busy = GameState(
        universe_id=31,
        user_id=1,
        nickname="S",
        timestamp=now,
        speedup_factor=1.0,
        planets=(col_low_income,),
        active_queues=(
            QueueJob(
                category="shipyard",
                name="Imperial Starbase",
                building_id=16,
                target_level=2,
                remaining_seconds=10.0 * 3600.0,
                finish_ts=now + 10.0 * 3600.0,
                origin_coords=col_low_income.coords,
            ),
        ),
        researches={"r1": 10, "r2": 10, "r15": 2},
    )
    assert compute_shipyard_ledger_b17_gain(low_inc_busy, cfg, planet=col_low_income, from_b17=1, to_b17=2) == (
        0.0,
        0.0,
        0.0,
        0.0,
    )

    busy_state = GameState(
        universe_id=31,
        user_id=1,
        nickname="S",
        timestamp=now,
        speedup_factor=1.0,
        planets=(
            hub,
            _planet(102, "02:380:02", "Col1", b1=45, b2=45, b3=42, b4=38, b5=45),
        ),
        active_queues=(
            QueueJob(
                category="shipyard",
                name="Imperial Starbase",
                building_id=16,
                target_level=2,
                remaining_seconds=10.0 * 3600.0,
                finish_ts=now + 10.0 * 3600.0,
                origin_coords=hub.coords,
            ),
        ),
        researches={"r1": 10, "r2": 10, "r15": 2},
    )
    gain = compute_shipyard_ledger_b17_gain(busy_state, cfg, planet=busy_state.planets[0], from_b17=1, to_b17=2)
    assert gain[0] == 0.0
    assert gain[1] > 0.0 and gain[2] > 0.0 and gain[3] > 0.0


def test_builder_speed_payback_pacing_and_b7_and_b17() -> None:
    pw = (0.35, 1.0, 0.30, 0.25)
    # Slow colony with long builder queue and sufficient per-planet funding passes for b17 and b7.
    viable_slow = [(12.0, (0.0, 20_000.0, 4_000.0, 1_000.0), 1_000_000.0) for _ in range(30)]
    gain_b17 = evaluate_accelerator_builder_payback(
        viable_slow,
        faster=2.0,
        acc_hours=2.0,
        acc_price=900_000.0,
        price_weights=pw,
        window_hours=336.0,
        share_rate_w=800_000.0,
        stock_share_w=2_000_000.0,
    )
    assert sum(pw[i] * gain_b17[i] for i in range(4)) > 900_000.0 / 334.0

    gain_b7 = evaluate_accelerator_builder_payback(
        viable_slow,
        faster=8.0 / 7.0,
        acc_hours=0.2,
        acc_price=50_000.0,
        price_weights=pw,
        window_hours=336.0,
        share_rate_w=800_000.0,
        stock_share_w=2_000_000.0,
    )
    assert sum(pw[i] * gain_b7[i] for i in range(4)) > 50_000.0 / 335.8

    # Funding-bottlenecked colony cannot finish faster than resources arrive -> zero builder gain.
    gain_funding_blocked = evaluate_accelerator_builder_payback(
        viable_slow,
        faster=2.0,
        acc_hours=2.0,
        acc_price=3_500_000.0,
        price_weights=pw,
        window_hours=336.0,
        share_rate_w=40_000.0,
        stock_share_w=0.0,
    )
    assert gain_funding_blocked == (0.0, 0.0, 0.0, 0.0)

    # Mature colony with no viable steps gets zero builder gain.
    assert evaluate_accelerator_builder_payback(
        (),
        faster=2.0,
        acc_hours=2.0,
        acc_price=1_000_000.0,
        price_weights=pw,
        window_hours=336.0,
        share_rate_w=500_000.0,
    ) == (0.0, 0.0, 0.0, 0.0)


def test_simulator_gates_mature_b17_expands_colony_l0_to_2_and_builds_b7() -> None:
    hub = _planet(
        101,
        "02:380:01",
        "Hub",
        b1=25,
        b2=26,
        b3=26,
        b4=21,
        b5=27,
        b7=12,
        b8=10,
        b9=13,
        b10=10,
        b17=2,
        temp=31,
        fields_used=210,
        fields_max=315,
        pig=5_000_000,
        metal=5_000_000,
        kry=5_000_000,
        spice=3_000_000,
    )
    mature = _planet(
        102,
        "02:380:02",
        "Mature",
        b1=24,
        b2=25,
        b3=28,
        b4=21,
        b5=27,
        b7=12,
        b8=5,
        b9=7,
        b10=10,
        b17=2,
        temp=1,
        fields_used=205,
        fields_max=320,
    )
    slow_col = _planet(
        103,
        "02:380:03",
        "SlowCol",
        b1=2,
        b2=16,
        b3=2,
        b4=0,
        b5=11,
        b7=6,
        b8=0,
        b9=1,
        b10=4,
        b17=0,
        temp=-9,
        fields_used=55,
        fields_max=315,
    )
    state = GameState(
        universe_id=31,
        user_id=1,
        nickname="T",
        timestamp=1_700_000_000.0,
        speedup_factor=20.0,
        planets=(hub, mature, slow_col),
        active_planet_id=101,
        researches={"r1": 10, "r2": 10, "r3": 8, "r15": 2},
    )
    target_cfg = {
        "schema_version": 1,
        "planets": [
            {"planet_id": 101, "buildings": {"b1": 25, "b2": 26, "b5": 28, "b7": 12, "b9": 13, "b17": 2}},
            {"planet_id": 102, "buildings": {"b1": 24, "b2": 25, "b3": 30, "b5": 28, "b7": 12, "b17": 7}},
            {
                "planet_id": 103,
                "buildings": {
                    "b1": 50,
                    "b2": 50,
                    "b3": 14,
                    "b4": 10,
                    "b5": 45,
                    "b7": 12,
                    "b10": 6,
                    "b17": 0,
                },
            },
        ],
        "planned_research_levels": {"r1": 10, "r2": 10, "r3": 8},
    }
    sb_cfg = StrategyConfig(
        planner_mode="ai_planner",
        planner_valuation="starbase",
        payback_window_days=14.0,
        teleporter_pair_auto=False,
        starbase_program_enabled=False,
        ai_accelerator_payback_enabled=True,
    )
    prob = ai_mod.build_path_problem(
        state,
        target_cfg,
        expand_economy_beyond_targets=True,
        starbase_config=sb_cfg,
        slot_saturation_enabled=False,
        accelerator_payback_enabled=True,
    )
    col_steps_b17 = [s for s in prob["steps"] if s["planet"] == 2 and s["key"] == "b17"]
    assert [s["level_to"] for s in col_steps_b17] == [1, 2]
    assert all(bool(s.get("is_payback_extra")) for s in col_steps_b17)

    sim = ai_mod.EmpirePathSimulator(
        prob,
        {"pig_iron": 0.0, "metal": 1_500_000.0, "kryptonite": 1_500_000.0, "spice": 500_000.0},
        valuation_mode="starbase",
        payback_window_hours=336.0,
        starbase_prices=(0.35, 1.0, 0.30, 0.23),
    )
    run = sim.run(ai_mod.PathStrategy("pb", rule="payback"))
    built = [(sim.step_planet[s], sim.key[s], sim.level_to[s]) for s in run["order"]]
    assert all(lvl <= 2 for pl, k, lvl in built if pl == 1 and k == "b17")
    assert any(pl == 2 and k == "b17" and lvl == 1 for pl, k, lvl in built)
    assert any(pl == 2 and k == "b7" for pl, k, _ in built)


def test_teleporter_and_starbase_capacity_prereqs_exempt() -> None:
    p1 = _planet(
        201,
        "02:380:01",
        "Hub",
        b7=12,
        b9=12,
        b17=0,
        fields_used=120,
        fields_max=300,
        metal=5_000_000,
        kry=5_000_000,
        spice=2_000_000,
    )
    p2 = _planet(
        202,
        "02:380:02",
        "Pair",
        b7=12,
        b9=6,
        b17=0,
        fields_used=120,
        fields_max=300,
        metal=5_000_000,
        kry=5_000_000,
        spice=2_000_000,
    )
    p3 = _planet(203, "02:380:03", "Third", b7=12, b9=6, b17=0, fields_used=120, fields_max=300)
    state = GameState(
        universe_id=31,
        user_id=1,
        nickname="TP",
        timestamp=1_700_000_000.0,
        planets=(p1, p2, p3),
        active_planet_id=201,
        researches={"r2": 10},
    )
    cfg = StrategyConfig(teleporter_pair_auto=True, ai_accelerator_payback_enabled=True)
    prereqs = compute_teleporter_b17_prereq_levels(state, cfg)
    assert prereqs == {201: 2, 202: 2}

    prob = ai_mod.build_path_problem(
        state,
        {
            "schema_version": 1,
            "planets": [
                {"planet_id": 201, "buildings": {"b17": 2}},
                {"planet_id": 202, "buildings": {"b17": 2}},
            ],
            "planned_research_levels": {"r2": 10},
        },
        expand_economy_beyond_targets=False,
        starbase_config=cfg,
        accelerator_payback_enabled=True,
    )
    tp_flags = [
        (s["planet"], s["level_to"], bool(s.get("is_teleporter_prereq"))) for s in prob["steps"] if s["key"] == "b17"
    ]
    assert tp_flags == [(0, 1, True), (0, 2, True), (1, 1, True), (1, 2, True)]

    # Even with zero mines to speed up, teleporter prereq b17 0->2 still builds.
    sim = ai_mod.EmpirePathSimulator(
        prob,
        {"pig_iron": 0.0, "metal": 0.0, "kryptonite": 0.0, "spice": 0.0},
        valuation_mode="starbase",
        payback_window_hours=336.0,
    )
    run = sim.run(ai_mod.PathStrategy("pb", rule="payback"))
    built_b17 = [(sim.step_planet[s], sim.level_to[s]) for s in run["order"] if sim.key[s] == "b17"]
    assert sorted(built_b17) == [(0, 1), (0, 2), (1, 1), (1, 2)]


def test_config_optimizer_projection_downweights_non_bottleneck_b17() -> None:
    p_base = _planet(301, "02:380:01", "Hub", b1=20, b2=18, b3=15, b4=12, b5=22, b7=10, b8=10, b9=14, b17=0)
    state = GameState(
        universe_id=31,
        user_id=1,
        nickname="CO",
        timestamp=1_700_000_000.0,
        planets=(p_base,),
        active_planet_id=301,
        researches={"r1": 8, "r2": 10, "r15": 2},
    )
    base_result = {
        "schema_version": 1,
        "target_ship_key": "s16",
        "target_ship": "Imperial Starbase",
        "bottleneck": "kryptonite",
        "summary": {"ships_per_month": 300.0},
        "inputs": {"speedup_factor": 1.0, "own_research_levels": {"r1": 8, "r2": 10, "r15": 2}},
        "planets": [
            {
                "planet_id": 301,
                "planet_index": 0,
                "name": "Hub",
                "coords": "02:380:01",
                "temperature_c": 5,
                "fields_max": 315,
                "current_buildings": dict(p_base.buildings),
                "planned_buildings": {
                    **p_base.buildings,
                    "b1": 28,
                    "b2": 28,
                    "b3": 35,
                    "b5": 32,
                    "b17": 8,
                },
            }
        ],
        "planned_research_levels": {"r1": 8, "r2": 10, "r15": 2},
    }
    proj_off = compute_yearly_ships_per_week_projection(
        {**base_result, "params": {"ai_accelerator_payback_enabled": False}},
        state,
        horizon_years=1,
    )
    proj_on = compute_yearly_ships_per_week_projection(
        {**base_result, "params": {"ai_accelerator_payback_enabled": True}},
        state,
        horizon_years=1,
    )
    # Downweighting non-shipyard b17 lets resource mines compound sooner in early weeks.
    assert proj_on["years"][0]["end_ships_per_week"] >= proj_off["years"][0]["end_ships_per_week"]


def test_config_spec_drift_key_and_params_sync(tmp_path: Path) -> None:
    assert "ai_accelerator_payback_enabled" in SETTING_SPEC_BY_KEY
    assert ai_mod.DEFAULT_AI_PLANNER_PARAMS["ai_accelerator_payback_enabled"] is True
    assert getattr(StrategyConfigData(), "ai_accelerator_payback_enabled") is True
    assert resolve_accelerator_payback_enabled({"ai_accelerator_payback_enabled": False}) is False
    assert accelerator_payback_settings_effective_key(None) is False
    assert accelerator_payback_settings_effective_key({}) is False
    assert accelerator_payback_settings_effective_key({"ai_accelerator_payback_enabled": True}) is True
    assert validate_config_patch({"ai_accelerator_payback_enabled": False}, strict_bools=True) is None
    with pytest.raises(ApiRequestError):
        validate_config_patch({"ai_accelerator_payback_enabled": "yes"}, strict_bools=True)
    cfg_over = strategy_config_from_dict({"ai_accelerator_payback_enabled": False})
    assert cfg_over.ai_accelerator_payback_enabled is False

    cfg_default = StrategyConfig(planner_mode="ai_planner")
    legacy_meta = {
        "planner_valuation": "starbase",
        "payback_window_days": 14.0,
        "ai_use_measured_travel_law": True,
        "ai_pig_build_value_enabled": True,
        "ai_slot_saturation_enabled": True,
        "transport_dispatch_delay_minutes": 30.0,
    }
    assert detect_ai_config_drift(cfg_default, legacy_meta) == "accelerator_payback_config_changed"
    assert detect_ai_config_drift(replace(cfg_default, ai_accelerator_payback_enabled=False), legacy_meta) is None

    cfg_path = tmp_path / "cfg.json"
    save_strategy_config(cfg_default, cfg_path)
    bridge = GameApiBridge(client_factory=lambda _p: mock.MagicMock(), config_path=cfg_path, db_path=tmp_path / "s.db")
    try:
        p1 = _planet(101, "02:380:01", "Hub")
        st = GameState(universe_id=31, user_id=1, nickname="D", timestamp=1_700_000_000.0, planets=(p1,))
        res_old = {
            "schema_version": 1,
            "meta_parameters": legacy_meta,
            "attack_telemetry": {"median_loot": {"spice_eq": 0.0}},
            "summary": {"colonies_founded": 1},
            "steps": [],
        }
        assert (
            detect_drift_reason(
                bridge.ctx, bridge.ledgers, st, {"id": 2, "result": res_old}, res_old, 100.0, 200.0, cfg=cfg_default
            )
            == "accelerator_payback_config_changed"
        )
        _, _, run_p, pers_p = resolve_ai_job_params(
            {"id": 1, "result": {"schema_version": 1, "planets": [], "planned_research_levels": {}}},
            None,
            params={},
            auto_run_config_if_missing=False,
            override_config_run_id=None,
            override_config_result=None,
            cfg=cfg_over,
        )
        assert run_p["ai_accelerator_payback_enabled"] is False
        assert pers_p["ai_accelerator_payback_enabled"] is False
    finally:
        bridge.close()
