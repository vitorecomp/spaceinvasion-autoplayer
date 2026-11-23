"""Unit tests for Commit 2: ordered Research Program in rule-based and AI-Planner modes."""

from __future__ import annotations

import unittest
from unittest import mock

from backend.core.config import StrategyConfig
from backend.core.model import (
    EnergyBalance,
    GameState,
    PlanetState,
    QueueJob,
    ResearchOffer,
    Resources,
)
from backend.planner import research_program
from backend.planner.ai import compute_early_transport_needs, reconcile_live_ai_actions
from backend.planner.heuristics import plan_actions, plan_fleet_and_attack_actions
from backend.planner.heuristics._shipyard_research import _plan_fleet_research_actions
from backend.runtime.bridge._plan_helpers import extract_ai_resource_targets


def _planet(
    pid: int,
    coords: str,
    name: str,
    *,
    b8: int = 0,
    resources: Resources | None = None,
    ships: dict[str, int] | None = None,
    buildings: dict[str, int] | None = None,
    planet_type: str = "normal",
) -> PlanetState:
    base_b = {
        "b1": 16,
        "b2": 10,
        "b3": 14,
        "b4": 12,
        "b5": 18,
        "b7": 10,
        "b8": b8,
        "b9": 6,
        "b10": 4,
        "b11": 12,
        "b12": 12,
        "b13": 12,
        "b14": 12,
    }
    if buildings:
        base_b.update(buildings)
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        planet_type=planet_type,
        temperature=20,
        fields_used=60,
        fields_max=250,
        resources=resources or Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        energy=EnergyBalance(2_000, 500),
        buildings=base_b,
        ships=ships or {},
    )


def _state(
    planets: tuple[PlanetState, ...],
    researches: dict[str, int],
    *,
    active_planet_id: int | None = None,
    active_queues: tuple[QueueJob, ...] = (),
    research_offers: tuple[ResearchOffer, ...] = (),
) -> GameState:
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=1_700_000_000.0,
        planets=planets,
        active_planet_id=active_planet_id if active_planet_id is not None else planets[0].planet_id,
        researches=researches,
        research_offers=research_offers,
        active_queues=active_queues,
        speedup_factor=20.0,
    )


class ResearchProgramTests(unittest.TestCase):
    """Verify order, prerequisites, blocking, transport delivery, and rule-off switch."""

    def test_program_order_and_target_levels_across_both_modes(self) -> None:
        self.assertEqual(
            research_program.RESEARCH_PROGRAM_TARGETS,
            (("r6", 10), ("r13", 10), ("r15", 2), ("r14", 6)),
        )
        lab = _planet(101, "02:380:12", "Lab", b8=12)
        ai_plan = {"steps": [{"seq": 1, "kind": "RESEARCH", "entity_key": "r1", "target_level": 11}]}
        cases = [
            ({"r2": 10, "r3": 10, "r6": 8, "r13": 0, "r15": 0, "r14": 0}, 6, 9),
            ({"r2": 10, "r3": 10, "r6": 10, "r13": 4, "r15": 0, "r14": 0}, 13, 5),
            ({"r2": 10, "r3": 10, "r6": 10, "r13": 10, "r15": 1, "r14": 0}, 15, 2),
            ({"r2": 10, "r3": 10, "r6": 10, "r13": 10, "r15": 2, "r14": 5}, 14, 6),
        ]
        for res_map, expected_id, expected_lvl in cases:
            st = _state((lab,), res_map)
            heu_acts = plan_actions(st, config=StrategyConfig(planner_mode="priority"))
            ai_acts, _ = reconcile_live_ai_actions(st, ai_plan, StrategyConfig(planner_mode="ai_planner"))
            for mode_name, acts in (("priority", heu_acts), ("ai_planner", ai_acts)):
                prog = [a for a in acts if a.kind == "RESEARCH"]
                self.assertEqual(len(prog), 1, f"{mode_name} failed on {res_map}")
                self.assertEqual(prog[0].priority, "P1")
                self.assertEqual((prog[0].target_id, prog[0].target_level), (expected_id, expected_lvl))
                self.assertTrue(prog[0].reason.startswith("Research program:"))
                self.assertTrue(prog[0].executable_now)

    def test_catalog_requirements_respected_and_highest_b8_selected(self) -> None:
        # Active colony has b8=1 (unusable), raid has bogus b8=99 (ignored), LabColony has b8=6.
        # b8=6 & r3=4 means r6 (requires b8>=8, r3>=8) is locked; skips to r13 (requires b8>=2, r2>=2).
        active_col = _planet(101, "02:380:12", "ActiveCol", b8=1)
        raid_p = _planet(102, "02:380:13", "Raid", b8=99, planet_type="raid")
        lab_col = _planet(103, "02:380:14", "LabCol", b8=6)
        st = _state(
            (active_col, raid_p, lab_col),
            {"r1": 5, "r2": 4, "r3": 4, "r6": 3, "r13": 0, "r15": 0, "r14": 0},
            active_planet_id=101,
        )
        acts = plan_actions(st, config=StrategyConfig(planner_mode="priority", allow_multi_planet=True))
        res_acts = [a for a in acts if a.kind == "RESEARCH"]
        self.assertEqual(len(res_acts), 1)
        self.assertEqual(res_acts[0].planet_id, 103)
        self.assertEqual((res_acts[0].target_id, res_acts[0].target_level), (13, 1))
        self.assertEqual(res_acts[0].priority, "P1")
        self.assertTrue(res_acts[0].reason.startswith("Research program:"))
        self.assertTrue(res_acts[0].executable_now)

    def test_non_program_research_blocked_while_incomplete_running_untouched_and_allowed_after(self) -> None:
        lab = _planet(101, "02:380:12", "Lab", b8=9)
        base_res = {"r1": 5, "r2": 1, "r3": 4, "r6": 10, "r13": 10, "r15": 2, "r14": 5}
        # r14 requires b8>=10, so b8=9 blocks r14 AND program stays incomplete -> r1 blocked!
        st_inc = _state(
            (lab,),
            base_res,
            research_offers=(
                ResearchOffer(1, "r1", "Mining technology", 5, 6, Resources(0, 1000, 1000, 0), True, "OK", "?r=1"),
            ),
        )
        ai_plan = {"steps": [{"seq": 1, "kind": "RESEARCH", "entity_key": "r1", "target_level": 6}]}
        self.assertEqual([a for a in plan_actions(st_inc) if a.kind == "RESEARCH"], [])
        self.assertEqual(_plan_fleet_research_actions(st_inc, StrategyConfig()), [])
        ai_acts_inc, _ = reconcile_live_ai_actions(st_inc, ai_plan, StrategyConfig(planner_mode="ai_planner"))
        self.assertEqual([a for a in ai_acts_inc if a.kind == "RESEARCH"], [])

        # An already-running non-program research leaves no new RESEARCH actions started and stays untouched.
        st_busy = _state(
            (lab,),
            {**base_res, "r2": 6},
            active_queues=(QueueJob("research", "Mining technology", target_level=6, remaining_seconds=3600.0),),
        )
        lab_10 = _planet(101, "02:380:12", "Lab", b8=10)
        st_busy_ready = _state(
            (lab_10,),
            {**base_res, "r2": 6},
            active_queues=(QueueJob("research", "Mining technology", target_level=6, remaining_seconds=3600.0),),
        )
        self.assertFalse(any(a.kind == "RESEARCH" and a.executable_now for a in plan_actions(st_busy_ready)))
        ai_busy, _ = reconcile_live_ai_actions(st_busy, ai_plan, StrategyConfig(planner_mode="ai_planner"))
        self.assertEqual(ai_busy, [])

        # Once program is complete (r6=10, r13=10, r15=2, r14=6), non-program research starts normally!
        st_done = _state(
            (lab_10,),
            {"r1": 5, "r2": 6, "r3": 8, "r6": 10, "r13": 10, "r15": 2, "r14": 6},
            research_offers=(
                ResearchOffer(1, "r1", "Mining technology", 5, 6, Resources(0, 1000, 1000, 0), True, "OK", "?r=1"),
            ),
        )
        heu_done = [a for a in plan_actions(st_done) if a.kind == "RESEARCH"]
        ai_done, _ = reconcile_live_ai_actions(st_done, ai_plan, StrategyConfig(planner_mode="ai_planner"))
        self.assertTrue(any(a.target_id == 1 and a.executable_now for a in heu_done))
        self.assertFalse(any(a.reason.startswith("Research program:") for a in heu_done))
        self.assertTrue(any(a.kind == "RESEARCH" and a.target_id == 1 and a.executable_now for a in ai_done))
        self.assertFalse(any(a.reason.startswith("Research program:") for a in ai_done))

    def test_delivery_request_emitted_when_lab_planet_short_in_both_modes(self) -> None:
        # r6 L10 costs 0 Pig, 2_560_000 Metal, 1_024_000 Kryp, 512_000 Spice.
        lab = _planet(
            101,
            "02:380:12",
            "Lab",
            b8=10,
            resources=Resources(100_000, 560_000, 1_500_000, 800_000),
            buildings={"b11": 15, "b12": 15, "b13": 15, "b14": 15},
        )
        donor = _planet(
            102,
            "02:380:15",
            "Donor",
            b8=0,
            resources=Resources(500_000, 4_000_000, 500_000, 500_000),
            ships={"s2": 120},
        )
        st = _state((lab, donor), {"r1": 8, "r2": 8, "r3": 8, "r6": 9, "r13": 0, "r15": 0, "r14": 0})
        cfg = StrategyConfig(planner_mode="priority", allow_transport=True, allow_multi_planet=True)

        # Rule-based mode plans waiting P1 RESEARCH + P1 TRANSPORT to Lab for 2_000_000 Metal.
        prio_acts = plan_actions(st, config=cfg)
        prog_r = next(a for a in prio_acts if a.kind == "RESEARCH")
        self.assertEqual((prog_r.priority, prog_r.target_id, prog_r.executable_now), ("P1", 6, False))
        self.assertEqual(prog_r.missing.metal, 2_000_000)
        prio_tr = [a for a in prio_acts if a.kind == "TRANSPORT" and a.planet_coords == "02:380:15"]
        self.assertTrue(prio_tr and prio_tr[0].cost.metal == 2_000_000 and prio_tr[0].executable_now)

        # AI-Planner mode reconciles waiting P1 RESEARCH, feeds transport_needs, and dispatches TRANSPORT.
        ai_plan = {"steps": [{"seq": 1, "kind": "RESEARCH", "entity_key": "r1", "target_level": 9}]}
        ai_acts, _ = reconcile_live_ai_actions(
            st, ai_plan, StrategyConfig(planner_mode="ai_planner", allow_transport=True)
        )
        ai_prog = next(a for a in ai_acts if a.kind == "RESEARCH")
        self.assertEqual((ai_prog.priority, ai_prog.target_id, ai_prog.executable_now), ("P1", 6, False))
        self.assertEqual(ai_prog.missing.metal, 2_000_000)

        reserved, prio_needs = extract_ai_resource_targets(ai_acts)
        self.assertEqual(reserved.metal, 2_560_000)
        self.assertEqual(prio_needs[101].metal, 2_000_000)
        early_with_acts = compute_early_transport_needs(st, ai_plan, ai_acts)
        early_empty_acts = compute_early_transport_needs(st, ai_plan, [])
        self.assertEqual(early_with_acts[101]["metal"], 2_000_000)
        self.assertEqual(early_empty_acts[101]["metal"], 2_000_000)

        ai_fleet = plan_fleet_and_attack_actions(
            st,
            config=StrategyConfig(planner_mode="ai_planner", allow_transport=True, allow_multi_planet=True),
            existing_plan=ai_acts,
            priority_resource_need=prio_needs,
        )
        ai_tr = [a for a in ai_fleet if a.kind == "TRANSPORT"]
        self.assertTrue(ai_tr and ai_tr[0].cost.metal == 2_000_000 and ai_tr[0].executable_now)

    def test_module_constant_turns_rule_off(self) -> None:
        lab = _planet(101, "02:380:12", "Lab", b8=10)
        st = _state(
            (lab,),
            {"r1": 5, "r2": 6, "r3": 8, "r6": 3, "r13": 0, "r15": 0, "r14": 0},
            research_offers=(
                ResearchOffer(1, "r1", "Mining technology", 5, 6, Resources(0, 1000, 1000, 0), True, "OK", "?r=1"),
            ),
        )
        ai_plan = {"steps": [{"seq": 1, "kind": "RESEARCH", "entity_key": "r1", "target_level": 6}]}
        with mock.patch.object(research_program, "RESEARCH_PROGRAM_ENABLED", False):
            heu_acts = [a for a in plan_actions(st) if a.kind == "RESEARCH"]
            ai_acts, _ = reconcile_live_ai_actions(st, ai_plan, StrategyConfig(planner_mode="ai_planner"))
        self.assertFalse(any(a.reason.startswith("Research program:") for a in heu_acts))
        self.assertTrue(any(a.target_id == 1 and a.executable_now for a in heu_acts))
        self.assertEqual(len([a for a in ai_acts if a.kind == "RESEARCH" and a.target_id == 1]), 1)
