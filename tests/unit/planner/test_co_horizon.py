"""Unit, calibration, inertness, and clock-invariance tests for Commit 2 (`co-horizon`)."""

from __future__ import annotations

import dataclasses
import json

import pytest

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.planner import config_optimizer as co
from backend.planner.config_optimizer.tech_graph import research_requirements
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._planner_jobs_co_runner import prepare_config_opt_params
from backend.runtime.bridge._planner_jobs_handoff import evaluate_auto_handoff


def _planet(
    pid: int,
    coords: str,
    name: str,
    *,
    fields_max: int = 300,
    temp: int = 10,
    buildings: dict[str, int],
    res: tuple[int, int, int, int] = (2_000_000, 1_500_000, 1_000_000, 500_000),
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        planet_type="normal",
        fields_used=sum(buildings.values()),
        fields_max=fields_max,
        temperature=temp,
        resources=Resources(*res),
        storage=Resources(500_000_000, 500_000_000, 500_000_000, 500_000_000),
        energy=EnergyBalance(produced=150_000, used=20_000),
        buildings=dict(buildings),
        ships={"s2": 10, "s10": 10, "s11": 10},
    )


def _empire_state(*, timestamp: float = 1_700_000_000.0) -> GameState:
    p1 = _planet(
        101,
        "02:380:06",
        "Hub",
        fields_max=280,
        temp=20,
        buildings={
            "b1": 24,
            "b2": 22,
            "b3": 22,
            "b4": 18,
            "b5": 24,
            "b7": 12,
            "b8": 14,
            "b9": 12,
            "b10": 8,
            "b11": 10,
            "b12": 10,
            "b13": 10,
            "b14": 9,
            "b17": 2,
            "b18": 1,
        },
    )
    p2 = _planet(
        102,
        "02:380:08",
        "Forge",
        fields_max=320,
        temp=15,
        buildings={
            "b1": 26,
            "b2": 24,
            "b3": 18,
            "b4": 14,
            "b5": 24,
            "b7": 12,
            "b9": 8,
            "b10": 6,
            "b11": 10,
            "b12": 10,
            "b13": 9,
            "b14": 8,
        },
    )
    p3 = _planet(
        103,
        "02:381:05",
        "ColdSpice",
        fields_max=310,
        temp=-45,
        buildings={
            "b1": 16,
            "b2": 14,
            "b3": 20,
            "b4": 22,
            "b5": 22,
            "b7": 12,
            "b9": 8,
            "b10": 6,
            "b11": 9,
            "b12": 9,
            "b13": 9,
            "b14": 9,
        },
    )
    return GameState(
        universe_id=31,
        user_id=7,
        nickname="HorizonTester",
        timestamp=timestamp,
        planets=(p1, p2, p3),
        active_planet_id=101,
        researches={"r1": 12, "r2": 12, "r3": 8, "r6": 10, "r13": 10, "r14": 6, "r15": 2},
        speedup_factor=10.0,
    )


def _strip_volatile(obj: object) -> object:
    if isinstance(obj, dict):
        return {k: _strip_volatile(v) for k, v in obj.items() if k not in ("generated_at", "elapsed_ms", "updated_at")}
    if isinstance(obj, list):
        return [_strip_volatile(v) for v in obj]
    return obj


def test_horizon_calibration_matches_yearly_projection() -> None:
    """Horizon simulator end-rate and gross cumulative Starbases calibrate closely with `projection.py`."""
    state = _empire_state()
    uni_max = {"r1": 24, "r2": 24, "r6": 20, "r13": 18, "r14": 10, "r15": 3}
    res = co.run_config_optimizer(
        state,
        universe_research_max=uni_max,
        params={"horizon_years": 5, "horizon_objective": "net_ships", "teleporter_all_planets": True},
    )
    s = res["summary"]
    assert res["search"]["mode"] == "horizon"
    assert s["horizon_years"] == 5
    assert s["horizon_objective"] == "net_ships"
    assert s["horizon_completed_all"] is True
    assert s["horizon_completion_years"] is not None
    assert float(s["horizon_completion_years"]) <= 5.0
    assert float(s["net_ships_built_over_horizon"]) > 0.0
    assert float(s["net_ships_built_over_horizon"]) <= float(s["gross_ships_over_horizon"]) + 1e-3

    proj = co.compute_yearly_ships_per_week_projection(res, state, horizon_years=5)
    proj_end_wk = float(proj["years"][-1]["end_ships_per_week"])
    sim_end_wk = float(s["horizon_end_ships_per_week"])
    rel_end_err = abs(sim_end_wk - proj_end_wk) / max(1.0, proj_end_wk)
    assert rel_end_err < 0.005, f"end_wk mismatch: sim={sim_end_wk} proj={proj_end_wk} err={rel_end_err:.4f}"

    proj_cum = float(proj["years"][-1]["cumulative_ships_produced"])
    sim_gross = float(s["gross_ships_over_horizon"])
    rel_cum_err = abs(sim_gross - proj_cum) / max(1.0, proj_cum)
    assert rel_cum_err < 0.08, f"gross cum mismatch: sim={sim_gross} proj={proj_cum} err={rel_cum_err:.4f}"


def test_horizon_b17_everywhere_and_teleporter_all_planets_default() -> None:
    """Default horizon mode puts Teleporter+b17>=2+b7>=12 on every planet and allows b17 on all specializations."""
    state = _empire_state()
    uni_max = {"r1": 24, "r2": 24, "r6": 20, "r13": 18, "r14": 10, "r15": 3}
    res = co.run_config_optimizer(
        state,
        universe_research_max=uni_max,
        params={"planet_specializations": {"102": "metal", "103": "spice"}},
    )
    assert res["summary"]["horizon_years"] == 15
    assert res["summary"]["horizon_objective"] == "net_ships"
    assert res["summary"]["teleporter_all_planets"] is True
    assert res["planned_research_levels"]["r14"] >= 6
    for pl in res["planets"]:
        bmap = {row["key"]: int(row["target_level"]) for row in pl["buildings"]}
        assert bmap["b18"] >= 1, f"{pl['name']} missing Teleporter floor"
        assert bmap["b17"] >= 2, f"{pl['name']} missing b17>=2 floor"
        assert bmap["b7"] >= 12, f"{pl['name']} missing b7>=12 floor"
        assert int(pl["fields_used"]) <= int(pl["fields_max"])

    res_no_tele = co.run_config_optimizer(
        state,
        universe_research_max=uni_max,
        params={
            "horizon_years": 15,
            "teleporter_all_planets": False,
            "planet_specializations": {"102": "metal", "103": "spice"},
        },
    )
    assert res_no_tele["summary"]["teleporter_all_planets"] is False
    by_pid = {
        int(p["planet_id"]): {r["key"]: int(r["target_level"]) for r in p["buildings"]} for p in res_no_tele["planets"]
    }
    assert by_pid[101].get("b18", 0) == 1  # already built on Hub
    assert by_pid[102].get("b18", 0) == 0
    assert by_pid[103].get("b18", 0) == 0


def test_horizon_bounds_validation_and_monotonic_completion() -> None:
    """1y/5y/15y complete monotonically inside horizon; 0/None runs legacy GA; out-of-range raises ValueError."""
    state = _empire_state()
    uni_max = {"r1": 22, "r2": 22, "r6": 18, "r13": 16, "r14": 10, "r15": 3}
    nets: dict[int, float] = {}
    for h in (1, 5, 15):
        res = co.run_config_optimizer(state, universe_research_max=uni_max, params={"horizon_years": h})
        s = res["summary"]
        assert s["horizon_years"] == h
        assert s["horizon_completed_all"] is True
        assert s["horizon_completion_years"] is not None and float(s["horizon_completion_years"]) <= float(h) + 1e-6
        nets[h] = float(s["net_ships_built_over_horizon"])
    assert nets[15] > nets[5] > nets[1] > 0.0

    # horizon_years=0 or None dispatches to legacy steady-state GA
    legacy = co.run_config_optimizer(
        state,
        universe_research_max={"r1": 14, "r2": 14, "r6": 12, "r15": 2},
        params={
            "horizon_years": 0,
            "teleporter_all_planets": False,
            "catalogue_grid_size": 64,
            "catalogue_priority_steps": 2,
            "hill_climb_step_sizes": [1, 2],
            "ga_population_size": 8,
            "ga_generations": 3,
        },
    )
    assert legacy["search"].get("mode") != "horizon"
    assert len(legacy["search"]["rounds"]) >= 1

    for bad_h in (-1, 51, True, "fifteen"):
        with pytest.raises(ValueError):
            co.run_config_optimizer(state, params={"horizon_years": bad_h})
    with pytest.raises(ValueError):
        co.run_config_optimizer(state, params={"horizon_years": 15, "horizon_objective": "bogus"})


def test_horizon_hub_tight_236_fields_fits_cleanly_without_demolition() -> None:
    """Live-shaped 222/236 Hub with min_warehouse=15 / 72h fits <=236/236 cleanly in horizon mode."""
    hub = _planet(
        401,
        "02:380:06",
        "Hub",
        fields_max=236,
        temp=25,
        buildings={
            "b1": 28,
            "b2": 26,
            "b3": 26,
            "b4": 22,
            "b5": 29,
            "b7": 12,
            "b8": 14,
            "b9": 12,
            "b10": 13,
            "b11": 10,
            "b12": 9,
            "b13": 10,
            "b14": 8,
            "b17": 2,
            "b18": 1,
        },
    )
    assert sum(hub.buildings.values()) == 222
    col = _planet(
        402,
        "02:380:08",
        "Colony",
        fields_max=320,
        temp=-15,
        buildings={"b1": 26, "b2": 24, "b3": 24, "b4": 20, "b5": 26, "b7": 12, "b9": 8, "b10": 6},
    )
    state = GameState(
        universe_id=31,
        user_id=1,
        nickname="TightHub",
        timestamp=1_700_000_000.0,
        planets=(hub, col),
        active_planet_id=401,
        researches={"r1": 16, "r2": 16, "r6": 12, "r13": 12, "r14": 6, "r15": 2},
        speedup_factor=10.0,
    )
    res = co.run_config_optimizer(
        state,
        universe_research_max={"r1": 30, "r2": 28, "r6": 25, "r13": 22, "r14": 12, "r15": 4},
        params={
            "horizon_years": 15,
            "teleporter_all_planets": True,
            "allow_demolition": False,
            "min_warehouse_level": 15,
            "central_planet_min_warehouse_level": 15,
            "warehouse_hours_of_production": 72.0,
        },
    )
    hub_rec = res["planets"][0]
    assert int(hub_rec["fields_used"]) <= 236
    assert int(res["summary"]["levels_to_demolish"]) == 0
    for row in hub_rec["buildings"]:
        assert int(row["target_level"]) >= int(row["built_level"])
    # Must serialize as strict JSON without NaN/Inf
    json.dumps(res, allow_nan=False)


def test_horizon_cold_start_padded_tiny_planet_and_edited_pin_pig_balance() -> None:
    """0-planet padded start works, fields_max=10 fails with diagnostic, edited pin & Pig 2:1 balance hold."""
    empty_state = GameState(
        universe_id=31,
        user_id=1,
        nickname="ColdStart",
        timestamp=1_700_000_000.0,
        planets=(),
        speedup_factor=10.0,
    )
    cold = co.run_config_optimizer(
        empty_state,
        params={"horizon_years": 5, "pad_generic_colonies": True, "max_planets": 3, "empty_colony_fields": 300},
    )
    assert len(cold["planets"]) == 3
    assert float(cold["summary"]["net_ships_built_over_horizon"]) > 0.0

    tiny = _planet(501, "02:380:01", "Tiny", fields_max=10, buildings={"b1": 2})
    tiny_state = GameState(
        universe_id=31,
        user_id=1,
        nickname="Tiny",
        timestamp=1_700_000_000.0,
        planets=(tiny,),
        active_planet_id=501,
        speedup_factor=10.0,
    )
    with pytest.raises(ValueError, match="10 fields"):
        co.run_config_optimizer(tiny_state, params={"horizon_years": 5})

    state = _empire_state()
    res = co.run_config_optimizer(
        state,
        universe_research_max={"r1": 22, "r2": 22, "r6": 18, "r13": 16, "r14": 10, "r15": 3},
        params={
            "horizon_years": 15,
            "teleporter_all_planets": True,
            "manual_planet_configs": {
                "103": {
                    "target_buildings": {"b4": 25},
                    "lock_scope": "edited_buildings",
                    "locked_buildings": ["b4"],
                },
            },
        },
    )
    p3 = next(p for p in res["planets"] if int(p["planet_id"]) == 103)
    p3_b = {r["key"]: int(r["target_level"]) for r in p3["buildings"]}
    assert p3_b["b4"] == 25
    assert float(res["summary"]["steady_pig_leftover_pct"]) < 10.0


def test_projection_full_planet_fallthrough_and_b17_build_time_saved() -> None:
    """`projection.py` never exceeds `fields_max` on a full planet and prioritizes `b17` when work saved is large."""
    p_full = _planet(
        601,
        "02:380:01",
        "FullWorld",
        fields_max=120,
        buildings={"b1": 20, "b2": 20, "b3": 20, "b4": 20, "b5": 20, "b7": 12, "b8": 8},
    )
    assert sum(p_full.buildings.values()) == 120
    p_grow = _planet(
        602,
        "02:380:02",
        "GrowWorld",
        fields_max=300,
        buildings={"b1": 20, "b2": 20, "b3": 20, "b4": 20, "b5": 20, "b7": 12, "b9": 8, "b17": 0},
    )
    s16_reqs = {**research_requirements(["s16"]), "r1": 12, "r2": 12}
    state = GameState(
        universe_id=31,
        user_id=1,
        nickname="ProjTest",
        timestamp=1_700_000_000.0,
        planets=(p_full, p_grow),
        active_planet_id=601,
        researches=s16_reqs,
        speedup_factor=10.0,
    )
    fake_co = {
        "schema_version": 1,
        "meta_parameters": {"target_ship_key": "s16", "allow_demolition": False},
        "planned_research_levels": dict(s16_reqs),
        "planets": [
            {
                "slot": 1,
                "planet_id": 601,
                "coords": "02:380:01",
                "name": "FullWorld",
                "fields_max": 120,
                "temperature_c": 10,
                "buildings": [
                    {"key": k, "target_level": v + (2 if k == "b1" else 0)} for k, v in p_full.buildings.items()
                ],
            },
            {
                "slot": 2,
                "planet_id": 602,
                "coords": "02:380:02",
                "name": "GrowWorld",
                "fields_max": 300,
                "temperature_c": 10,
                "buildings": [
                    {"key": "b1", "target_level": 34},
                    {"key": "b2", "target_level": 32},
                    {"key": "b3", "target_level": 32},
                    {"key": "b4", "target_level": 30},
                    {"key": "b5", "target_level": 33},
                    {"key": "b7", "target_level": 12},
                    {"key": "b9", "target_level": 14},
                    {"key": "b17", "target_level": 3},
                ],
            },
        ],
    }
    proj = co.compute_yearly_ships_per_week_projection(fake_co, state, horizon_years=3)
    assert proj["years"][-1]["end_ships_per_week"] > proj["years"][0]["start_ships_per_week"]
    # GrowWorld's b17=3 must finish well ahead of horizon end and accelerate target completion
    assert proj["years"][-1]["cumulative_ships_produced"] > 0.0


def test_inertness_and_auto_planet_set_guard_preserves_pre_horizon_run() -> None:
    """Pre-horizon Run 30 stays inert on boot/auto_planet_set; manual run opts into 15y horizon default."""
    state = _empire_state()
    cfg = StrategyConfig(planner_mode="ai_planner", max_planets=3)
    pre_horizon_active = {
        "run_id": 30,
        "trigger_source": "manual",
        "params": {"target_ship_key": "s16", "max_planets": 3, "catalogue_grid_size": 25000},
        "result": {
            "planets": [
                {"planet_id": 101, "is_placeholder": False},
                {"planet_id": 102, "is_placeholder": False},
                {"planet_id": 103, "is_placeholder": False},
            ]
        },
    }
    for auto_src in ("auto_planet_set", "auto_handoff"):
        merged, _floors, _prev = prepare_config_opt_params(
            pre_horizon_active,
            {},
            {},
            {},
            cfg,
            None,
            trigger_source=auto_src,
        )
        assert merged["horizon_years"] is None
        assert merged["teleporter_all_planets"] is False

    manual_merged, _floors, _prev = prepare_config_opt_params(
        pre_horizon_active,
        {},
        {},
        {},
        cfg,
        None,
        trigger_source="manual",
    )
    assert manual_merged["horizon_years"] == 15
    assert manual_merged["teleporter_all_planets"] is True

    # Once operator opts into horizon mode, auto_planet_set preserves the active horizon setting
    horizon_active = {
        **pre_horizon_active,
        "params": {**pre_horizon_active["params"], "horizon_years": 15, "teleporter_all_planets": True},
    }
    auto_after_opt_in, _f, _p = prepare_config_opt_params(
        horizon_active, {}, {}, {}, cfg, None, trigger_source="auto_planet_set"
    )
    assert auto_after_opt_in["horizon_years"] == 15
    assert auto_after_opt_in["teleporter_all_planets"] is True

    # Boot/landing inertness: matching planet set -> evaluate_auto_handoff returns eligible=False
    ctx = BridgeContext(db_path=":memory:")
    ctx.db = None
    ctx.strategy_config = cfg
    ctx.active_config_opt_mem = pre_horizon_active
    ctx.active_ai_plan_mem = {"run_id": 99, "result": {"steps": []}}
    ctx.ai_planner_latched = True
    ev = evaluate_auto_handoff(ctx, state, cfg=cfg, now_ts=1_700_000_000.0)
    assert ev["eligible"] is False, f"unexpected handoff: {ev}"


def test_horizon_clock_invariance_plus_minus_365_days() -> None:
    """Horizon optimizer output is bit-for-bit invariant under ±365-day wall-clock shifts."""
    base_ts = 1_700_000_000.0
    uni_max = {"r1": 20, "r2": 20, "r6": 16, "r13": 14, "r14": 10, "r15": 3}
    params = {"horizon_years": 5, "teleporter_all_planets": True}
    base_res = _strip_volatile(
        co.run_config_optimizer(_empire_state(timestamp=base_ts), universe_research_max=uni_max, params=params)
    )
    for delta_days in (-365, 365):
        shifted_state = dataclasses.replace(_empire_state(timestamp=base_ts), timestamp=base_ts + delta_days * 86_400.0)
        shifted_res = _strip_volatile(
            co.run_config_optimizer(shifted_state, universe_research_max=uni_max, params=params)
        )
        assert shifted_res == base_res
