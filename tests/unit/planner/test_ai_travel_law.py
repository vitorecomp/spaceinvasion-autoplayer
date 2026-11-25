"""Unit tests for the measured SpaceInvasion travel law in AI-Planner rollouts, drift, and simulator rebuilds."""

from __future__ import annotations

from pathlib import Path
from unittest import mock

import pytest

from backend.combat.flight import estimate_fleet_flight_seconds
from backend.core.config import StrategyConfig, save_strategy_config, strategy_config_from_dict
from backend.core.model import EnergyBalance, GameState, PlanetState, QueueJob, Resources
from backend.core.settings import SETTING_SPEC_BY_KEY
from backend.planner.ai import (
    DEFAULT_AI_PLANNER_PARAMS,
    EmpirePathSimulator,
    PathStrategy,
    build_path_problem,
    compute_early_transport_needs,
    run_ai_planner,
    travel_law_settings_effective_key,
)
from backend.runtime.api.payloads.strategy_config import StrategyConfigData
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._helpers_validation import validate_config_patch
from backend.runtime.bridge._planner_jobs_ai_runner import resolve_ai_job_params
from backend.runtime.bridge._planner_jobs_telemetry import detect_drift_reason
from tests.goldens.scenarios import AI_PLANNER_PARAMS, ai_target_config, lategame_five_colonies


def _planet(
    pid: int,
    coords: str,
    name: str,
    *,
    buildings: dict[str, int] | None = None,
    resources: Resources | None = None,
    ships: dict[str, int] | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        planet_type="normal",
        temperature=20,
        fields_used=60,
        fields_max=300,
        resources=resources or Resources(0, 0, 0, 0),
        storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        energy=EnergyBalance(5_000, 1_000),
        buildings=dict(
            buildings
            or {"b1": 10, "b2": 6, "b3": 8, "b4": 6, "b5": 10, "b7": 8, "b8": 6, "b11": 8, "b12": 8, "b13": 8, "b14": 8}
        ),
        ships=dict(ships or {}),
    )


def _target(
    entries: list[tuple[int, int, str, str, dict[str, int], bool, bool]],
    *,
    planned_research: dict[str, int] | None = None,
    speedup: float = 1.0,
) -> dict[str, object]:
    res = {f"r{i}": 0 for i in range(1, 16)}
    if planned_research:
        res.update(planned_research)
    planets = []
    for slot, pid, coords, name, bldgs, is_c, pays_r in entries:
        planets.append(
            {
                "slot": slot,
                "slot_index": slot,
                "planet_id": pid,
                "coords": coords,
                "name": name,
                "is_placeholder": False,
                "planet_status": "colonized",
                "is_central_planet": is_c,
                "pays_for_research": pays_r,
                "temperature": 20,
                "temperature_c": 20,
                "fields_max": 300,
                "buildings": [{"key": k, "target_level": v} for k, v in bldgs.items()],
            }
        )
    return {
        "schema_version": 1,
        "generated_at": "2026-11-18T01:00:00+00:00",
        "meta_parameters": {"min_fleet_per_planet": {"s2": 10, "s10": 10, "s11": 10}},
        "inputs": {"universe_speedup_factor": speedup},
        "planned_research_levels": res,
        "summary": {"target_ship": "Imperial starbase", "ships_per_month": 10.0},
        "planets": planets,
    }


def _reordering_fixture() -> tuple[GameState, dict[str, object]]:
    # Both NearCol (in-system, slightly larger build queue/mine payoff) and FarCol (2 galaxies away)
    # start with zero resources and depend on Hub shipments. Under legacy travel both colonies receive
    # cargo quickly (<0.6h vs >8h) and FarCol builds first; under measured travel FarCol waits ~8.8h
    # one way, so NearCol (0.45h one way) gets delivered and starts well before FarCol.
    hub = _planet(
        101,
        "02:380:01",
        "Hub",
        buildings={
            "b1": 14,
            "b2": 10,
            "b3": 12,
            "b4": 10,
            "b5": 14,
            "b7": 10,
            "b8": 8,
            "b11": 12,
            "b12": 12,
            "b13": 12,
            "b14": 12,
        },
        resources=Resources(500_000, 300_000, 300_000, 150_000),
        ships={"s2": 20},
    )
    near = _planet(
        102,
        "02:380:04",
        "NearColony",
        buildings={"b1": 7, "b5": 10, "b7": 6, "b11": 8, "b12": 8, "b13": 8, "b14": 8},
        resources=Resources(0, 0, 0, 0),
        ships={"s2": 2},
    )
    far = _planet(
        103,
        "04:120:08",
        "FarColony",
        buildings={"b1": 12, "b5": 12, "b7": 8, "b11": 8, "b12": 8, "b13": 8, "b14": 8},
        resources=Resources(0, 0, 0, 0),
        ships={"s2": 2},
    )
    state = GameState(
        universe_id=31,
        user_id=1,
        nickname="LawTest",
        timestamp=1_700_000_000.0,
        planets=(hub, near, far),
        active_planet_id=101,
        researches={"r1": 4, "r2": 6, "r4": 8, "r5": 8},
        speedup_factor=1.0,
    )
    target = _target(
        [
            (1, 101, "02:380:01", "Hub", dict(hub.buildings), True, True),
            (
                2,
                102,
                "02:380:04",
                "NearColony",
                {"b1": 8, "b5": 10, "b7": 6, "b11": 8, "b12": 8, "b13": 8, "b14": 8},
                False,
                False,
            ),
            (
                3,
                103,
                "04:120:08",
                "FarColony",
                {"b1": 13, "b5": 12, "b7": 8, "b11": 8, "b12": 8, "b13": 8, "b14": 8},
                False,
                False,
            ),
        ],
        planned_research={"r1": 4, "r2": 6, "r4": 8, "r5": 8},
        speedup=1.0,
    )
    return state, target


def test_both_travel_laws_change_delivery_times_and_step_order() -> None:
    """Measured travel slows multi-galaxy/system flights vs legacy and reorders step starts."""
    state, target = _reordering_fixture()
    base_params = {
        "reward_weeks": 2,
        "ga_generations": 0,
        "transport_dispatch_delay_minutes": 0.0,
        "planner_valuation": "merchant",
        "payback_window_days": 0.0,
    }
    plan_measured = run_ai_planner(state, target, params={**base_params, "ai_use_measured_travel_law": True})
    plan_legacy = run_ai_planner(state, target, params={**base_params, "ai_use_measured_travel_law": False})

    assert DEFAULT_AI_PLANNER_PARAMS["ai_use_measured_travel_law"] is True
    assert plan_measured["meta_parameters"]["ai_use_measured_travel_law"] is True
    assert plan_legacy["meta_parameters"]["ai_use_measured_travel_law"] is False

    # Pairwise transport matrix matches measured estimate_fleet_flight_seconds vs legacy formula.
    pairs_m = {
        (p["origin_coords"], p["target_coords"]): p["one_way_seconds"]
        for p in plan_measured["transport_matrix"]["pairs"]
    }
    pairs_l = {
        (p["origin_coords"], p["target_coords"]): p["one_way_seconds"] for p in plan_legacy["transport_matrix"]["pairs"]
    }
    expected_near_m = estimate_fleet_flight_seconds(
        "02:380:01", "02:380:04", {"s2": 1}, researches={"r4": 8, "r5": 8}, round_trip=False
    )
    expected_far_m = estimate_fleet_flight_seconds(
        "02:380:01", "04:120:08", {"s2": 1}, researches={"r4": 8, "r5": 8}, round_trip=False
    )
    assert pairs_m[("02:380:01", "02:380:04")] == pytest.approx(expected_near_m, abs=0.01)
    assert pairs_m[("02:380:01", "04:120:08")] == pytest.approx(expected_far_m, abs=0.01)
    assert pairs_m[("02:380:01", "02:380:04")] > pairs_l[("02:380:01", "02:380:04")] * 2.0
    assert pairs_m[("02:380:01", "04:120:08")] > pairs_l[("02:380:01", "04:120:08")] * 1.4

    # Delivery timing slows cross-galaxy builds under measured travel.
    far_m = next(s for s in plan_measured["steps"] if s["planet_id"] == 103)
    far_l = next(s for s in plan_legacy["steps"] if s["planet_id"] == 103)
    assert far_m["transport_travel_sec"] == pytest.approx(expected_far_m, abs=0.01)
    assert far_m["start_sec"] > far_l["start_sec"] + 10_000.0
    assert (
        plan_measured["transport_demand"]["round_trips_per_hour"]
        < plan_legacy["transport_demand"]["round_trips_per_hour"]
    )

    # On the multi-colony lategame fixture, slower cross-system travel reorders build steps and raises target fleet size.
    lg_state = lategame_five_colonies()
    lg_target = ai_target_config(lg_state)
    lg_m = run_ai_planner(lg_state, lg_target, params={**AI_PLANNER_PARAMS, "ai_use_measured_travel_law": True})
    lg_l = run_ai_planner(lg_state, lg_target, params={**AI_PLANNER_PARAMS, "ai_use_measured_travel_law": False})
    order_m = [(s["planet_id"], s["entity_key"], s["target_level"]) for s in lg_m["steps"]]
    order_l = [(s["planet_id"], s["entity_key"], s["target_level"]) for s in lg_l["steps"]]
    assert order_m != order_l
    assert (
        lg_m["transport_demand"]["recommended_large_transports"]
        > lg_l["transport_demand"]["recommended_large_transports"]
    )


def test_engine_research_completion_rebuilds_travel_matrix_for_both_laws() -> None:
    """Completing r4 (and in-progress r4) during simulation rebuilds travel_hours with new speeds."""
    hub = _planet(
        101,
        "02:380:01",
        "Hub",
        buildings={
            "b1": 12,
            "b2": 6,
            "b3": 8,
            "b4": 6,
            "b5": 12,
            "b7": 8,
            "b8": 8,
            "b11": 8,
            "b12": 8,
            "b13": 8,
            "b14": 8,
        },
        resources=Resources(2_000_000, 2_000_000, 2_000_000, 2_000_000),
        ships={"s2": 10},
    )
    col = _planet(
        102,
        "02:381:08",
        "Col",
        buildings={"b1": 8, "b7": 6, "b11": 8, "b12": 8, "b13": 8, "b14": 8},
        resources=Resources(0, 0, 0, 0),
        ships={"s2": 5},
    )
    state = GameState(
        universe_id=31,
        user_id=1,
        nickname="EngRebuild",
        timestamp=1_700_000_000.0,
        planets=(hub, col),
        active_planet_id=101,
        researches={"r3": 6, "r4": 4, "r5": 4},
        speedup_factor=1.0,
    )
    target = _target(
        [
            (1, 101, "02:380:01", "Hub", dict(hub.buildings), True, True),
            (2, 102, "02:381:08", "Col", dict(col.buildings), False, False),
        ],
        planned_research={"r3": 6, "r4": 5, "r5": 4},
    )

    prob_m = build_path_problem(state, target, use_measured_travel_law=True)
    zero_atk = {"pig_iron": 0.0, "metal": 0.0, "kryptonite": 0.0, "spice": 0.0}
    sim_m = EmpirePathSimulator(prob_m, zero_atk, reward_weeks=2)
    initial_ow_m = sim_m.travel_hours[0][1]
    expected_before_m = (
        estimate_fleet_flight_seconds(
            "02:380:01", "02:381:08", {"s2": 1}, researches={"r4": 4, "r5": 4}, round_trip=False
        )
        / 3600.0
    )
    assert initial_ow_m == pytest.approx(expected_before_m, rel=1e-4)

    sim_m.run(PathStrategy("measured", rule="payback"))
    assert sim_m.research["r4"] == 5
    expected_after_m = (
        estimate_fleet_flight_seconds(
            "02:380:01", "02:381:08", {"s2": 1}, researches={"r4": 5, "r5": 4}, round_trip=False
        )
        / 3600.0
    )
    assert sim_m.travel_hours[0][1] == pytest.approx(expected_after_m, rel=1e-4)
    assert sim_m.travel_hours[0][1] < initial_ow_m
    assert sim_m.lead_hours[0][1] == pytest.approx(sim_m.dispatch_delay_hours + expected_after_m, rel=1e-4)

    # Toggling use_measured_travel_law=False on the same problem recomputes legacy matrix and also rebuilds on r4.
    sim_l = EmpirePathSimulator(prob_m, zero_atk, reward_weeks=2, use_measured_travel_law=False)
    before_l = sim_l.travel_hours[0][1]
    assert before_l < initial_ow_m * 0.4
    sim_l.run(PathStrategy("legacy", rule="payback"))
    assert sim_l.research["r4"] == 5
    assert sim_l.travel_hours[0][1] < before_l

    # Pre-loaded live in-progress r4 job also rebuilds the travel matrix on completion.
    st_inprog = GameState(
        universe_id=31,
        user_id=1,
        nickname="EngInProg",
        timestamp=1_700_000_000.0,
        planets=(hub, col),
        active_planet_id=101,
        researches={"r3": 6, "r4": 4, "r5": 4},
        active_queues=(
            QueueJob(
                category="research",
                name="Rocket engine (Level 5)",
                target_level=5,
                origin_coords="02:380:01",
                remaining_seconds=3600.0,
            ),
        ),
        speedup_factor=1.0,
    )
    prob_ip = build_path_problem(st_inprog, target, use_measured_travel_law=True)
    sim_ip = EmpirePathSimulator(prob_ip, zero_atk, reward_weeks=2)
    assert sim_ip.travel_hours[0][1] == pytest.approx(expected_before_m, rel=1e-4)
    sim_ip.run(PathStrategy("inprog", rule="payback"))
    assert sim_ip.research["r4"] == 5
    assert sim_ip.travel_hours[0][1] == pytest.approx(expected_after_m, rel=1e-4)


def test_drift_key_param_sync_and_live_early_needs(tmp_path: Path) -> None:
    """Config flag validates cleanly, syncs into AI job params, triggers drift, and steers early needs."""
    assert "ai_use_measured_travel_law" in SETTING_SPEC_BY_KEY
    assert validate_config_patch({"ai_use_measured_travel_law": False}) is None
    with pytest.raises(ApiRequestError):
        validate_config_patch({"ai_use_measured_travel_law": "nope"}, strict_bools=True)
    cfg_false = strategy_config_from_dict({"ai_use_measured_travel_law": False})
    assert cfg_false.ai_use_measured_travel_law is False
    assert getattr(StrategyConfigData(), "ai_use_measured_travel_law") is True

    assert travel_law_settings_effective_key(None) is False
    assert travel_law_settings_effective_key({}) is False
    assert travel_law_settings_effective_key({"scarcity_focus": 1.0}) is False
    assert travel_law_settings_effective_key(StrategyConfig()) is True
    assert travel_law_settings_effective_key(StrategyConfig(ai_use_measured_travel_law=False)) is False
    assert travel_law_settings_effective_key({"ai_use_measured_travel_law": True}) is True
    assert travel_law_settings_effective_key({"ai_use_measured_travel_law": False}) is False

    cfg = StrategyConfig(planner_mode="ai_planner", ai_use_measured_travel_law=True)
    cfg_path = tmp_path / "cfg.json"
    save_strategy_config(cfg, cfg_path)
    bridge = GameApiBridge(
        client_factory=lambda _p: mock.MagicMock(),
        config_path=cfg_path,
        db_path=tmp_path / "state.db",
    )
    try:
        p1 = _planet(101, "02:380:01", "Hub")
        p2 = _planet(102, "04:120:08", "FarCol")
        st = GameState(universe_id=31, user_id=1, nickname="DriftTest", timestamp=1_700_000_000.0, planets=(p1, p2))
        active_co = {"id": 1, "result": {"schema_version": 1, "planets": [], "planned_research_levels": {}}}
        legacy_ai = {
            "id": 2,
            "result": {
                "schema_version": 1,
                "meta_parameters": {
                    "planner_valuation": "starbase",
                    "payback_window_days": 14.0,
                    "ai_pig_build_value_enabled": True,
                    "ai_slot_saturation_enabled": True,
                    "ai_accelerator_payback_enabled": True,
                    "transport_dispatch_delay_minutes": 30.0,
                },
                "attack_telemetry": {"median_loot": {"spice_eq": 0.0}},
                "summary": {"colonies_founded": 2},
                "steps": [],
            },
        }
        # Legacy plan lacking ai_use_measured_travel_law triggers auto-replan once after landing.
        assert (
            detect_drift_reason(bridge.ctx, bridge.ledgers, st, legacy_ai, legacy_ai["result"], 100.0, 200.0, cfg=cfg)
            == "travel_law_config_changed"
        )
        # Disabling the flag stops drift against legacy meta_parameters and triggers drift when switching off.
        cfg_legacy = StrategyConfig(planner_mode="ai_planner", ai_use_measured_travel_law=False)
        assert (
            detect_drift_reason(
                bridge.ctx, bridge.ledgers, st, legacy_ai, legacy_ai["result"], 100.0, 200.0, cfg=cfg_legacy
            )
            is None
        )
        measured_ai_res = {
            **legacy_ai["result"],
            "meta_parameters": {**legacy_ai["result"]["meta_parameters"], "ai_use_measured_travel_law": True},
        }
        assert (
            detect_drift_reason(
                bridge.ctx, bridge.ledgers, st, legacy_ai, measured_ai_res, 100.0, 200.0, cfg=cfg_legacy
            )
            == "travel_law_config_changed"
        )
        _, _, run_params, persisted = resolve_ai_job_params(
            active_co,
            legacy_ai,
            params={},
            auto_run_config_if_missing=False,
            override_config_run_id=None,
            override_config_result=None,
            cfg=cfg_legacy,
        )
        assert run_params["ai_use_measured_travel_law"] is False
        assert persisted["ai_use_measured_travel_law"] is False

        # compute_early_transport_needs lead window: 1 system apart gives measured 9888s vs legacy 7832s -> 9000s only ships on measured.
        st_early = GameState(
            universe_id=31,
            user_id=1,
            nickname="EarlyLaw",
            timestamp=1_700_000_000.0,
            planets=(
                _planet(
                    101,
                    "02:380:01",
                    "Hub",
                    resources=Resources(500_000, 500_000, 500_000, 500_000),
                    ships={"s2": 5},
                ),
                _planet(
                    102,
                    "02:381:08",
                    "NearSysCol",
                    buildings={"b1": 14, "b5": 18, "b7": 10},
                    resources=Resources(0, 0, 0, 0),
                ),
            ),
            active_planet_id=101,
            researches={"r4": 8, "r5": 8},
            active_queues=(
                QueueJob(
                    category="building",
                    name="Pig iron mine (Level 15)",
                    building_id=1,
                    target_level=15,
                    origin_coords="02:381:08",
                    remaining_seconds=9_000.0,
                ),
            ),
        )
        plan_res = {
            "meta_parameters": {"transport_dispatch_delay_minutes": 120.0},
            "steps": [
                {
                    "seq": 1,
                    "kind": "BUILD",
                    "planet_id": 102,
                    "planet_coords": "02:381:08",
                    "entity_key": "b1",
                    "entity_name": "Pig iron mine",
                    "target_level": 16,
                }
            ],
        }
        assert 102 in compute_early_transport_needs(st_early, plan_res, (), config=cfg)
        assert 102 not in compute_early_transport_needs(st_early, plan_res, (), config=cfg_legacy)
    finally:
        bridge.close()
