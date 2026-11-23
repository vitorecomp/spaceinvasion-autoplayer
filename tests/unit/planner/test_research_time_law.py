"""Unit tests for SpaceInvasion Classic's research time law and 100-day speedup cutoff."""

from __future__ import annotations

import unittest

from backend.core import catalog as game_data
from backend.core.catalog import RESEARCH_SPEEDUP_MAX_BASE_SECONDS, research_seconds
from backend.core.model import EnergyBalance, GameState, PlanetState, QueueJob, Resources
from backend.planner import config_optimizer as co
from backend.planner.ai import (
    EmpirePathSimulator,
    build_path_problem,
    compute_early_transport_needs,
)
from backend.planner.ai._problem_in_progress import compute_in_progress_research_rem_seconds
from backend.planner.ai._transport_helpers import make_base_hours_fn, process_rule_a_actions
from backend.planner.config_optimizer._projection_helpers import _SimCaches, _SimPlanet
from backend.planner.eta import build_buildings_eta, compute_action_eta
from backend.planner.heuristics import PlannedAction


def _make_planet(pid: int = 101, b8: int = 8) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name="LabWorld",
        coords="02:380:12",
        planet_type="normal",
        temperature=20,
        fields_used=40,
        fields_max=250,
        resources=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        storage=Resources(100_000_000, 100_000_000, 100_000_000, 100_000_000),
        energy=EnergyBalance(5_000, 1_000),
        buildings={
            "b1": 15,
            "b2": 10,
            "b3": 12,
            "b4": 10,
            "b5": 15,
            "b7": 8,
            "b8": b8,
            "b11": 10,
            "b12": 10,
            "b13": 10,
            "b14": 10,
        },
    )


def _target_cfg(state: GameState, target_r1: int) -> dict[str, object]:
    p = state.planets[0]
    return {
        "schema_version": 1,
        "inputs": {"universe_speedup_factor": float(state.speedup_factor or 1.0)},
        "planned_research_levels": {
            f"r{i}": (target_r1 if i == 1 else int(state.researches.get(f"r{i}", 0))) for i in range(1, 16)
        },
        "planets": [
            {
                "slot": 1,
                "planet_id": p.planet_id,
                "coords": p.coords,
                "name": p.name,
                "is_central_planet": True,
                "pays_for_research": True,
                "temperature": p.temperature,
                "fields_max": p.fields_max,
                "buildings": [{"key": k, "target_level": v} for k, v in p.buildings.items()],
            }
        ],
    }


class ResearchTimeLawTests(unittest.TestCase):
    """Verify `research_seconds` and every planner/projection/ETA caller."""

    def test_three_measured_cases_and_100_day_boundary(self) -> None:
        self.assertEqual(RESEARCH_SPEEDUP_MAX_BASE_SECONDS, 8_640_000.0)
        r1_levels = game_data.RESEARCH_BY_ID["r1"]["levels"]
        self.assertEqual(float(r1_levels[12]["base_time_s"]), 4_266_667.0)
        self.assertEqual(float(r1_levels[13]["base_time_s"]), 8_533_333.0)
        self.assertEqual(float(r1_levels[14]["base_time_s"]), 17_066_667.0)

        self.assertAlmostEqual(research_seconds(4_266_667.0, 8, 20.0), 4_266_667.0 / (8 * 20.0), delta=1e-6)
        self.assertEqual(round(research_seconds(4_266_667.0, 8, 20.0)), 26_667)

        self.assertAlmostEqual(research_seconds(8_533_333.0, 9, 20.0), 8_533_333.0 / (9 * 20.0), delta=1e-6)
        self.assertEqual(round(research_seconds(8_533_333.0, 9, 20.0)), 47_407)

        self.assertAlmostEqual(research_seconds(17_066_667.0, 10, 20.0), 17_066_667.0 / 10.0, delta=1e-6)
        self.assertEqual(round(research_seconds(17_066_667.0, 10, 20.0)), 1_706_667)

        self.assertAlmostEqual(research_seconds(8_640_000.0, 4, 20.0), 8_640_000.0 / 80.0, delta=1e-6)
        self.assertAlmostEqual(research_seconds(8_640_000.1, 4, 20.0), 8_640_000.1 / 4.0, delta=1e-6)
        self.assertAlmostEqual(research_seconds(8_640_001.0, 4, 20.0), 8_640_001.0 / 4.0, delta=1e-6)

    def test_lab_zero_and_invalid_base_time(self) -> None:
        self.assertAlmostEqual(research_seconds(4_266_667.0, 0, 20.0), 4_266_667.0 / 20.0, delta=1e-6)
        self.assertAlmostEqual(research_seconds(4_266_667.0, -3, 20.0), 4_266_667.0 / 20.0, delta=1e-6)
        self.assertAlmostEqual(research_seconds(17_066_667.0, 0, 20.0), 17_066_667.0, delta=1e-6)
        self.assertEqual(research_seconds(0.0, 5, 20.0), 0.0)
        self.assertEqual(research_seconds(-100.0, 5, 20.0), 0.0)
        self.assertEqual(research_seconds(float("nan"), 5, 20.0), 0.0)
        self.assertEqual(research_seconds(float("inf"), 5, 20.0), 0.0)

    def test_config_optimizer_removed_divisor_and_projection_uses_law(self) -> None:
        self.assertFalse(hasattr(co, "research_time_divisor"))
        caches = _SimCaches(
            speedup=20.0,
            b_base_times={},
            r_base_times={"r1": {12: 4_266_667.0, 14: 17_066_667.0}},
            solar_unit_by_temp={},
        )
        sim_p0 = _SimPlanet(
            idx=0,
            planet_id=101,
            is_placeholder=False,
            temperature_c=20,
            fields_max=250,
            solar_cells=0,
            cur={"b8": 0},
            tgt={"b8": 0},
        )
        self.assertAlmostEqual(caches.research_dur_s([sim_p0], "r1", 12), 4_266_667.0 / 20.0, delta=1e-4)

        sim_p10 = _SimPlanet(
            idx=0,
            planet_id=101,
            is_placeholder=False,
            temperature_c=20,
            fields_max=250,
            solar_cells=0,
            cur={"b8": 10},
            tgt={"b8": 10},
        )
        self.assertAlmostEqual(caches.research_dur_s([sim_p10], "r1", 14), 17_066_667.0 / 10.0, delta=1e-4)

    def test_eta_table_and_action_eta_respect_lab_zero_and_100_day_line(self) -> None:
        p0 = _make_planet(b8=0)
        s0 = GameState(
            31,
            1,
            "u",
            1_700_000_000.0,
            (p0,),
            active_planet_id=p0.planet_id,
            researches={"r1": 11, "r2": 4},
            speedup_factor=20.0,
        )
        eta0 = build_buildings_eta(s0, p0)
        self.assertEqual(eta0["planet"]["research_time_divisor"], 20.0)
        r1_row = next(r for r in eta0["researches"] if r["key"] == "r1")
        self.assertAlmostEqual(r1_row["build_time_seconds"], round(4_266_667.0 / 20.0, 1), delta=0.2)

        p10 = _make_planet(b8=10)
        s10 = GameState(
            31,
            1,
            "u",
            1_700_000_000.0,
            (p10,),
            active_planet_id=p10.planet_id,
            researches={"r1": 12, "r2": 4},
            speedup_factor=20.0,
        )
        eta10 = build_buildings_eta(s10, p10)
        self.assertEqual(eta10["planet"]["research_time_divisor"], 200.0)
        r1_l13_row = next(r for r in eta10["researches"] if r["key"] == "r1")
        self.assertAlmostEqual(r1_l13_row["build_time_seconds"], round(8_533_333.0 / 200.0, 1), delta=0.2)
        self.assertEqual(r1_l13_row["horizons"][1]["level"], 14)
        self.assertEqual(r1_l13_row["horizons"][1]["build_time_text"], "19d 18h")

        act14 = PlannedAction(
            "P2", "RESEARCH", p10.planet_id, p10.coords, "Mining technology", "l14", target_id=1, target_level=14
        )
        self.assertAlmostEqual(compute_action_eta(s10, act14)["duration_seconds"], 17_066_667.0 / 10.0, delta=1.0)

    def test_ai_simulator_in_progress_and_transport_helpers_use_100_day_law(self) -> None:
        p10 = _make_planet(b8=10)
        state = GameState(
            31,
            1,
            "u",
            1_700_000_000.0,
            (p10,),
            active_planet_id=p10.planet_id,
            researches={"r1": 12, "r2": 4},
            speedup_factor=20.0,
        )
        problem = build_path_problem(state, _target_cfg(state, target_r1=14))
        sim = EmpirePathSimulator(
            problem,
            {rk: 0.0 for rk in ("pig_iron", "metal", "kryptonite", "spice")},
            reward_weeks=100,
        )
        r13_step = next(i for i, s in enumerate(problem["steps"]) if s["key"] == "r1" and s["level_to"] == 13)
        r14_step = next(i for i, s in enumerate(problem["steps"]) if s["key"] == "r1" and s["level_to"] == 14)
        self.assertAlmostEqual(sim.duration(r13_step), (8_533_333.0 / 200.0) / 3600.0, delta=1e-4)
        self.assertAlmostEqual(sim.duration(r14_step), (17_066_667.0 / 10.0) / 3600.0, delta=1e-4)

        self.assertAlmostEqual(sim.work_research, 8_533_333.0 / 3600.0, delta=1e-4)
        self.assertAlmostEqual(sim.work_research_no_speedup, 17_066_667.0 / 3600.0, delta=1e-4)
        least, slow = sim.queue_work()
        expected_q_hrs = (8_533_333.0 / 200.0 + 17_066_667.0 / 10.0) / 3600.0
        res_q = sim._data.planet_count
        self.assertAlmostEqual(least[res_q], expected_q_hrs, delta=1e-4)
        self.assertAlmostEqual(slow[res_q], expected_q_hrs, delta=1e-4)
        sim._engine.count_work(sim, r14_step, -1.0)
        self.assertAlmostEqual(sim.work_research_no_speedup, 0.0, delta=1e-6)
        least_after, slow_after = sim.queue_work()
        expected_r13_hrs = (8_533_333.0 / 200.0) / 3600.0
        self.assertAlmostEqual(least_after[res_q], expected_r13_hrs, delta=1e-4)
        self.assertAlmostEqual(slow_after[res_q], expected_r13_hrs, delta=1e-4)

        in_prog_state = GameState(
            31,
            1,
            "u",
            1_700_000_000.0,
            (p10,),
            active_planet_id=p10.planet_id,
            researches={"r1": 13, "r2": 4},
            active_queues=(QueueJob("research", "Mining technology", target_level=14, remaining_seconds=None),),
            speedup_factor=20.0,
        )
        self.assertAlmostEqual(compute_in_progress_research_rem_seconds(in_prog_state), 17_066_667.0 / 10.0, delta=1.0)

        p2 = _make_planet(pid=102, b8=0)
        multi = GameState(
            31,
            1,
            "u",
            1_700_000_000.0,
            (p10, p2),
            active_planet_id=p10.planet_id,
            researches={"r1": 13},
            speedup_factor=20.0,
        )
        act_launch = PlannedAction(
            "P1",
            "RESEARCH",
            p10.planet_id,
            p10.coords,
            "Mining technology",
            "r14",
            target_id=1,
            target_level=14,
            cost=Resources(metal=100),
            missing=Resources(),
            executable_now=True,
        )
        eff_res = dict(multi.researches)
        _, _, _, exec_res_dur = process_rule_a_actions(
            [act_launch],
            planets_by_id={p10.planet_id: p10, p2.planet_id: p2},
            normal_planets=[p10, p2],
            empire_ships={"s1": 10},
            researches=multi.researches,
            inbound_cargo_by_pid={},
            eff_buildings_by_pid={p10.planet_id: dict(p10.buildings), p2.planet_id: dict(p2.buildings)},
            eff_researches=eff_res,
            dispatch_delay_sec=0.0,
            speedup=20.0,
            base_hours_fn=make_base_hours_fn(),
        )
        self.assertAlmostEqual(exec_res_dur, 17_066_667.0 / 10.0, delta=1.0)
        self.assertEqual(eff_res.get("r1"), 14)
        self.assertEqual(compute_early_transport_needs(multi, None, []), {})
