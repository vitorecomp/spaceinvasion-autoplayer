"""Unit tests for the ordered Research Program (phase, prerequisites, blocking, transport, and switch)."""

from __future__ import annotations

import unittest
from unittest import mock

from backend.core.config import StrategyConfig
from backend.core.model import (
    BuildingOffer,
    EnergyBalance,
    GameState,
    PlanetState,
    QueueJob,
    ResearchOffer,
    Resources,
    TutorialStatus,
    TutorialTask,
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
    building_offers: tuple[BuildingOffer, ...] = (),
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
    if buildings is not None:
        base_b = dict(buildings)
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
        building_offers=building_offers,
    )


def _state(
    planets: tuple[PlanetState, ...],
    researches: dict[str, int],
    *,
    active_planet_id: int | None = None,
    active_queues: tuple[QueueJob, ...] = (),
    research_offers: tuple[ResearchOffer, ...] = (),
    tutorial: TutorialStatus | None = None,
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
        tutorial=tutorial,
        speedup_factor=20.0,
    )


def _empire_planets(
    normal_count: int, *, lab_b8: int = 10, include_non_normal: bool = False
) -> tuple[PlanetState, ...]:
    planets: list[PlanetState] = []
    for idx in range(normal_count):
        planets.append(_planet(101 + idx, f"02:380:{idx + 1:02d}", f"Col{idx + 1}", b8=lab_b8 if idx == 0 else 0))
    if include_non_normal:
        planets.append(_planet(901, "02:381:01", "Ast1", b8=0, planet_type="asteroid"))
        planets.append(_planet(902, "02:381:02", "Raid1", b8=99, planet_type="raid"))
    return tuple(planets)


class ResearchProgramTests(unittest.TestCase):
    """Verify phase, order, prerequisites, building skips, blocking, transport delivery, and switch."""

    def test_fresh_game_no_lab_nothing_blocked_identical_to_switch_off(self) -> None:
        fresh_p = _planet(
            101,
            "02:380:01",
            "Homeworld",
            resources=Resources(5_000, 5_000, 5_000, 5_000),
            buildings={"b1": 2, "b3": 2, "b5": 4, "b7": 1, "b8": 0},
            building_offers=(
                BuildingOffer(8, "Research lab", 0, 1, Resources(200, 0, 400, 200), True, "Build", "?b=8"),
            ),
        )
        tut = TutorialStatus(
            4, 11, (TutorialTask("Upgrade Energy technology 0/1", "Energy technology", None, 0, 1, "research", "r2"),)
        )
        r2_offer = ResearchOffer(
            2, "r2", "Energy technology", 0, 1, Resources(0, 400, 800, 400), True, "Research", "?r=2"
        )
        st_fresh = _state((fresh_p,), {"r1": 0, "r2": 0}, research_offers=(r2_offer,), tutorial=tut)
        cfg = StrategyConfig(planner_mode="priority", allow_research=True)

        self.assertFalse(research_program.program_blocks_other_research(st_fresh, cfg))
        acts_on = plan_actions(st_fresh, config=cfg)
        with mock.patch.object(research_program, "RESEARCH_PROGRAM_ENABLED", False):
            acts_off = plan_actions(st_fresh, config=cfg)
        self.assertEqual(acts_on, acts_off)
        self.assertFalse(any(a.reason.startswith("Research program:") for a in acts_on))

    def test_phase_boundary_10_vs_11_normal_planets(self) -> None:
        # 10 normal planets (+ asteroid + raid so total planets > 10, normal == 10) -> NOT active.
        r1_offer = ResearchOffer(1, "r1", "Mining technology", 5, 6, Resources(200, 100, 100, 0), True, "OK", "?r=1")
        ai_plan = {"steps": [{"seq": 1, "kind": "RESEARCH", "entity_key": "r1", "target_level": 6}]}
        res_map = {"r1": 5, "r2": 8, "r3": 8, "r6": 8, "r13": 0, "r15": 0, "r14": 0}
        cfg_prio = StrategyConfig(planner_mode="priority", allow_research=True, max_planets=11)
        cfg_ai = StrategyConfig(planner_mode="ai_planner", allow_research=True, max_planets=11)

        st_10 = _state(_empire_planets(10, include_non_normal=True), res_map, research_offers=(r1_offer,))
        self.assertFalse(research_program.program_blocks_other_research(st_10, cfg_prio))
        heu_10 = [a for a in plan_actions(st_10, config=cfg_prio) if a.kind == "RESEARCH"]
        ai_10, _ = reconcile_live_ai_actions(st_10, ai_plan, cfg_ai)
        self.assertFalse(any(a.reason.startswith("Research program:") for a in heu_10))
        self.assertTrue(any(a.target_id == 1 and a.executable_now for a in ai_10))

        # 11 normal planets -> active in both modes, r6 L9/10 planned and r1 blocked.
        st_11 = _state(_empire_planets(11), res_map, research_offers=(r1_offer,))
        self.assertTrue(research_program.program_blocks_other_research(st_11, cfg_prio))
        heu_11 = [a for a in plan_actions(st_11, config=cfg_prio) if a.kind == "RESEARCH"]
        ai_11, _ = reconcile_live_ai_actions(st_11, ai_plan, cfg_ai)
        for acts in (heu_11, ai_11):
            res_acts = [a for a in acts if a.kind == "RESEARCH"]
            self.assertEqual(len(res_acts), 1)
            self.assertEqual((res_acts[0].priority, res_acts[0].target_id, res_acts[0].target_level), ("P1", 6, 9))
            self.assertTrue(res_acts[0].reason.startswith("Research program:"))

    def test_program_order_and_target_levels_across_both_modes(self) -> None:
        self.assertEqual(
            research_program.RESEARCH_PROGRAM_TARGETS,
            (("r6", 10), ("r13", 10), ("r15", 2), ("r14", 6)),
        )
        lab = _planet(101, "02:380:12", "Lab", b8=12)
        ai_plan = {"steps": [{"seq": 1, "kind": "RESEARCH", "entity_key": "r1", "target_level": 11}]}
        cfg_prio = StrategyConfig(planner_mode="priority", max_planets=1)
        cfg_ai = StrategyConfig(planner_mode="ai_planner", max_planets=1)
        cases = [
            ({"r2": 10, "r3": 10, "r6": 8, "r13": 0, "r15": 0, "r14": 0}, 6, 9),
            ({"r2": 10, "r3": 10, "r6": 10, "r13": 4, "r15": 0, "r14": 0}, 13, 5),
            ({"r2": 10, "r3": 10, "r6": 10, "r13": 10, "r15": 1, "r14": 0}, 15, 2),
            ({"r2": 10, "r3": 10, "r6": 10, "r13": 10, "r15": 2, "r14": 5}, 14, 6),
        ]
        for res_map, expected_id, expected_lvl in cases:
            st = _state((lab,), res_map)
            heu_acts = plan_actions(st, config=cfg_prio)
            ai_acts, _ = reconcile_live_ai_actions(st, ai_plan, cfg_ai)
            for mode_name, acts in (("priority", heu_acts), ("ai_planner", ai_acts)):
                prog = [a for a in acts if a.kind == "RESEARCH"]
                self.assertEqual(len(prog), 1, f"{mode_name} failed on {res_map}")
                self.assertEqual(prog[0].priority, "P1")
                self.assertEqual((prog[0].target_id, prog[0].target_level), (expected_id, expected_lvl))
                self.assertTrue(prog[0].reason.startswith("Research program:"))
                self.assertTrue(prog[0].executable_now)

    def test_research_prerequisites_are_part_of_program_and_deepest_first(self) -> None:
        lab = _planet(101, "02:380:12", "Lab", b8=10)
        cfg_prio = StrategyConfig(planner_mode="priority", max_planets=1)
        cfg_ai = StrategyConfig(planner_mode="ai_planner", max_planets=1)
        ai_plan = {"steps": [{"seq": 1, "kind": "RESEARCH", "entity_key": "r1", "target_level": 6}]}

        # Engine research 6 with Warp engine 6 -> Engine research 7, then 8, then Warp engine 7.
        expected_chain = [
            (6, {"r3": 6, "r6": 6, "r2": 2}, 3, 7, "Research program: Engine research L7/8 (needed for Warp engine)"),
            (7, {"r3": 7, "r6": 6, "r2": 2}, 3, 8, "Research program: Engine research L8/8 (needed for Warp engine)"),
            (6, {"r3": 8, "r6": 6, "r2": 2}, 6, 7, "Research program: Warp engine L7/10"),
        ]
        for _cur, res_map, exp_id, exp_lvl, exp_reason in expected_chain:
            st = _state((lab,), res_map)
            self.assertTrue(research_program.program_blocks_other_research(st, cfg_prio))
            for acts in (plan_actions(st, config=cfg_prio), reconcile_live_ai_actions(st, ai_plan, cfg_ai)[0]):
                prog = [a for a in acts if a.kind == "RESEARCH"]
                self.assertEqual(len(prog), 1)
                self.assertEqual((prog[0].priority, prog[0].target_id, prog[0].target_level), ("P1", exp_id, exp_lvl))
                self.assertEqual(prog[0].reason, exp_reason)
                self.assertTrue(prog[0].executable_now)

        # Recursive deepest-first check: r15 -> r6 (cur 9/10) -> r3 (cur 6/8) selects deepest missing r3 L7/8 first.
        st_deep = _state((lab,), {"r3": 6, "r6": 9, "r13": 10, "r15": 0})
        with mock.patch.object(research_program, "RESEARCH_PROGRAM_TARGETS", (("r15", 2),)):
            deep_step = research_program.select_next_program_step(st_deep, lab)
        assert deep_step is not None
        self.assertEqual((deep_step.key, deep_step.next_level, deep_step.target_level), ("r3", 7, 8))
        self.assertEqual(deep_step.reason, "Research program: Engine research L7/8 (needed for Black hole research)")

    def test_building_held_entries_skip_and_no_step_allows_other_research(self) -> None:
        # Highest b8 (6) selected over active colony (b8=1) and bogus raid (b8=99).
        active_col = _planet(101, "02:380:12", "ActiveCol", b8=1)
        raid_p = _planet(102, "02:380:13", "Raid", b8=99, planet_type="raid")
        lab_col = _planet(103, "02:380:14", "LabCol", b8=6)
        cfg_multi = StrategyConfig(planner_mode="priority", allow_multi_planet=True, max_planets=2)
        st_remote = _state(
            (active_col, raid_p, lab_col),
            {"r1": 5, "r2": 4, "r3": 8, "r6": 3, "r13": 0, "r15": 0, "r14": 0},
            active_planet_id=101,
        )
        remote_res = [a for a in plan_actions(st_remote, config=cfg_multi) if a.kind == "RESEARCH"]
        self.assertEqual(len(remote_res), 1)
        self.assertEqual((remote_res[0].planet_id, remote_res[0].target_id, remote_res[0].target_level), (103, 13, 1))
        self.assertTrue(remote_res[0].executable_now)

        # Lab b8=7 (Warp needs b8=8) -> skips to Graviton technology.
        lab_7 = _planet(101, "02:380:12", "Lab7", b8=7)
        cfg = StrategyConfig(planner_mode="priority", allow_research=True, max_planets=1)
        cfg_ai = StrategyConfig(planner_mode="ai_planner", allow_research=True, max_planets=1)
        r1_offer = ResearchOffer(1, "r1", "Mining technology", 5, 6, Resources(0, 1000, 1000, 0), True, "OK", "?r=1")
        ai_plan = {"steps": [{"seq": 1, "kind": "RESEARCH", "entity_key": "r1", "target_level": 6}]}

        st_b7_grav = _state(
            (lab_7,), {"r1": 5, "r2": 2, "r3": 8, "r6": 6, "r13": 0, "r15": 0, "r14": 0}, research_offers=(r1_offer,)
        )
        self.assertTrue(research_program.program_blocks_other_research(st_b7_grav, cfg))
        grav_acts = [a for a in plan_actions(st_b7_grav, config=cfg) if a.kind == "RESEARCH"]
        self.assertEqual([(a.target_id, a.target_level) for a in grav_acts], [(13, 1)])

        # With Graviton at 10 as well and Black hole research waiting for Warp (b8=7<8), Teleportation needs b8=10:
        # no program step can be chosen -> other research IS allowed!
        st_b7_blocked = _state(
            (lab_7,), {"r1": 5, "r2": 4, "r3": 8, "r6": 6, "r13": 10, "r15": 0, "r14": 0}, research_offers=(r1_offer,)
        )
        self.assertFalse(research_program.program_blocks_other_research(st_b7_blocked, cfg))
        heu_other = [a for a in plan_actions(st_b7_blocked, config=cfg) if a.kind == "RESEARCH"]
        ai_other, _ = reconcile_live_ai_actions(st_b7_blocked, ai_plan, cfg_ai)
        self.assertTrue(any(a.target_id == 1 and a.executable_now for a in heu_other))
        self.assertFalse(any(a.reason.startswith("Research program:") for a in heu_other))
        self.assertTrue(any(a.kind == "RESEARCH" and a.target_id == 1 and a.executable_now for a in ai_other))

    def test_non_program_research_blocked_running_untouched_and_allowed_after(self) -> None:
        lab_10 = _planet(101, "02:380:12", "Lab10", b8=10)
        cfg = StrategyConfig(planner_mode="priority", allow_research=True, max_planets=1)
        cfg_ai = StrategyConfig(planner_mode="ai_planner", allow_research=True, max_planets=1)
        r1_offer = ResearchOffer(1, "r1", "Mining technology", 5, 6, Resources(0, 1000, 1000, 0), True, "OK", "?r=1")
        ai_plan = {"steps": [{"seq": 1, "kind": "RESEARCH", "entity_key": "r1", "target_level": 6}]}

        # r14=5 with b8=10 -> program step r14 L6/6 active -> non-program research blocked.
        st_inc = _state(
            (lab_10,), {"r1": 5, "r2": 6, "r3": 8, "r6": 10, "r13": 10, "r15": 2, "r14": 5}, research_offers=(r1_offer,)
        )
        self.assertTrue(research_program.program_blocks_other_research(st_inc, cfg))
        self.assertEqual([a.target_id for a in plan_actions(st_inc, config=cfg) if a.kind == "RESEARCH"], [14])
        self.assertEqual(_plan_fleet_research_actions(st_inc, cfg), [])
        ai_inc, _ = reconcile_live_ai_actions(st_inc, ai_plan, cfg_ai)
        self.assertEqual([(a.target_id, a.target_level) for a in ai_inc if a.kind == "RESEARCH"], [(14, 6)])

        # Running non-program research stays untouched (no new RESEARCH started).
        st_busy = _state(
            (lab_10,),
            {"r1": 5, "r2": 6, "r3": 8, "r6": 10, "r13": 10, "r15": 2, "r14": 5},
            active_queues=(QueueJob("research", "Mining technology", target_level=6, remaining_seconds=3600.0),),
        )
        self.assertFalse(any(a.kind == "RESEARCH" and a.executable_now for a in plan_actions(st_busy, config=cfg)))
        cfg_ai_no_sb = StrategyConfig(
            planner_mode="ai_planner", allow_research=True, max_planets=1, starbase_program_enabled=False
        )
        self.assertEqual(reconcile_live_ai_actions(st_busy, ai_plan, cfg_ai_no_sb)[0], [])

        # Completed program -> non-program research runs normally in both modes.
        st_done = _state(
            (lab_10,), {"r1": 5, "r2": 6, "r3": 8, "r6": 10, "r13": 10, "r15": 2, "r14": 6}, research_offers=(r1_offer,)
        )
        self.assertFalse(research_program.program_blocks_other_research(st_done, cfg))
        heu_done = [a for a in plan_actions(st_done, config=cfg) if a.kind == "RESEARCH"]
        ai_done, _ = reconcile_live_ai_actions(st_done, ai_plan, cfg_ai)
        self.assertTrue(any(a.target_id == 1 and a.executable_now for a in heu_done))
        self.assertTrue(any(a.kind == "RESEARCH" and a.target_id == 1 and a.executable_now for a in ai_done))

    def test_delivery_request_for_program_and_prerequisite_step(self) -> None:
        # 1) Direct program step (r6 L10: 2_560_000 Metal, 1_024_000 Kryp, 512_000 Spice -> 2_000_000 Metal short).
        lab_direct = _planet(
            101,
            "02:380:12",
            "Lab",
            b8=10,
            resources=Resources(100_000, 560_000, 1_500_000, 800_000),
        )
        donor = _planet(
            102,
            "02:380:15",
            "Donor",
            b8=0,
            resources=Resources(500_000, 4_000_000, 500_000, 500_000),
            ships={"s2": 120},
        )
        st_direct = _state((lab_direct, donor), {"r1": 8, "r2": 8, "r3": 8, "r6": 9, "r13": 0, "r15": 0, "r14": 0})
        cfg_prio = StrategyConfig(planner_mode="priority", allow_transport=True, allow_multi_planet=True, max_planets=2)
        cfg_ai = StrategyConfig(planner_mode="ai_planner", allow_transport=True, allow_multi_planet=True, max_planets=2)

        prio_acts = plan_actions(st_direct, config=cfg_prio)
        prog_r = next(a for a in prio_acts if a.kind == "RESEARCH")
        self.assertEqual(
            (prog_r.priority, prog_r.target_id, prog_r.missing.metal, prog_r.executable_now),
            ("P1", 6, 2_000_000, False),
        )
        prio_tr = [a for a in prio_acts if a.kind == "TRANSPORT" and a.planet_coords == "02:380:15"]
        self.assertTrue(prio_tr and prio_tr[0].cost.metal == 2_000_000 and prio_tr[0].executable_now)

        # 2) Prerequisite step (r3 L7 needed for Warp engine: 0 Metal on Lab -> Metal delivery requested in both modes).
        lab_prereq = _planet(101, "02:380:12", "Lab", b8=10, resources=Resources(0, 0, 500_000, 500_000))
        st_prereq = _state((lab_prereq, donor), {"r1": 8, "r2": 8, "r3": 6, "r6": 6, "r13": 0, "r15": 0, "r14": 0})
        r3_l7_cost = research_program.research_wiki_cost("r3", 7)
        self.assertGreater(r3_l7_cost.metal, 0)

        prereq_prio = plan_actions(st_prereq, config=cfg_prio)
        prereq_r = next(a for a in prereq_prio if a.kind == "RESEARCH")
        self.assertEqual(
            (prereq_r.priority, prereq_r.target_id, prereq_r.target_level, prereq_r.executable_now), ("P1", 3, 7, False)
        )
        self.assertEqual(prereq_r.missing.metal, r3_l7_cost.metal)
        self.assertTrue(
            any(
                a.kind == "TRANSPORT"
                and a.cost.metal >= r3_l7_cost.metal
                and "Engine research" in a.reason
                and a.executable_now
                for a in prereq_prio
            )
        )

        ai_plan = {"steps": [{"seq": 1, "kind": "RESEARCH", "entity_key": "r1", "target_level": 9}]}
        ai_acts, _ = reconcile_live_ai_actions(st_prereq, ai_plan, cfg_ai)
        ai_prog = next(a for a in ai_acts if a.kind == "RESEARCH")
        self.assertEqual((ai_prog.priority, ai_prog.target_id, ai_prog.target_level), ("P1", 3, 7))

        reserved, prio_needs = extract_ai_resource_targets(ai_acts)
        self.assertEqual(reserved.metal, r3_l7_cost.metal)
        self.assertEqual(prio_needs[101].metal, r3_l7_cost.metal)
        self.assertEqual(
            compute_early_transport_needs(st_prereq, ai_plan, ai_acts, config=cfg_ai)[101]["metal"], r3_l7_cost.metal
        )
        self.assertEqual(
            compute_early_transport_needs(st_prereq, ai_plan, [], config=cfg_ai)[101]["metal"], r3_l7_cost.metal
        )

        ai_fleet = plan_fleet_and_attack_actions(
            st_prereq, config=cfg_ai, existing_plan=ai_acts, priority_resource_need=prio_needs
        )
        ai_tr = [a for a in ai_fleet if a.kind == "TRANSPORT"]
        self.assertTrue(
            ai_tr
            and ai_tr[0].cost.metal >= r3_l7_cost.metal
            and "Engine research" in ai_tr[0].reason
            and ai_tr[0].executable_now
        )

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
        cfg_prio = StrategyConfig(planner_mode="priority", max_planets=1)
        cfg_ai = StrategyConfig(planner_mode="ai_planner", max_planets=1)
        with mock.patch.object(research_program, "RESEARCH_PROGRAM_ENABLED", False):
            self.assertFalse(research_program.program_blocks_other_research(st, cfg_prio))
            heu_acts = [a for a in plan_actions(st, config=cfg_prio) if a.kind == "RESEARCH"]
            ai_acts, _ = reconcile_live_ai_actions(st, ai_plan, cfg_ai)
        self.assertFalse(any(a.reason.startswith("Research program:") for a in heu_acts))
        self.assertTrue(any(a.target_id == 1 and a.executable_now for a in heu_acts))
        self.assertEqual(len([a for a in ai_acts if a.kind == "RESEARCH" and a.target_id == 1]), 1)
