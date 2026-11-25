"""Tests for the ordered Imperial starbase (s16) program, safety rules, 48h clamp, and metrics."""

from __future__ import annotations

from dataclasses import replace
import unittest
from unittest.mock import MagicMock, patch

from backend.combat.cargo import plan_escape_flight
from backend.combat.raid_fleet import select_raid_fleet
from backend.core.config import StrategyConfig
from backend.core.model import (
    BuildingOffer,
    EnergyBalance,
    GameState,
    PlanetState,
    PlannedAction,
    QueueJob,
    Resources,
    UnitOffer,
)
from backend.core.raid_ships import raid_hulls_docked
from backend.core.ship_timing import clamp_ship_build_quantity, max_ship_order_quantity_48h
from backend.parsing.models import SpyReport
from backend.planner import starbase_program
from backend.planner.ai.live_reconcile import reconcile_live_ai_actions
from backend.planner.heuristics import (
    AI_RAID_CARGO_TAG,
    compute_raid_cargo_target,
    plan_actions,
    plan_fleet_and_attack_actions,
    plan_interplanet_stationing,
)
from backend.planner.plan_eval import build_plan_eval_sample
from backend.planner.provenance import PLAN_TAG_STARBASE_PROGRAM, PLAN_TAGS, classify_plan_reason
from backend.runtime.bridge._plan_helpers import dedupe_and_sort_hybrid_actions, extract_ai_resource_targets
from backend.session.client import GameBrowserClient
from backend.session.executor import ActionExecutor
from backend.session.executor._missions_helpers import select_attack_ships
from scripts.plan_outcomes_report import Period, build_report, format_report

STARBASE_COST = Resources(0, 3_000_000, 2_000_000, 500_000)


def _hub(
    pid: int = 101,
    coords: str = "02:380:12",
    *,
    b7: int = 3,
    b8: int = 10,
    b9: int = 8,
    res: Resources = Resources(500_000, 500_000, 500_000, 500_000),
    ships: dict[str, int] | None = None,
    ship_offers: tuple[UnitOffer, ...] = (),
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"P{pid}",
        coords=coords,
        planet_type="normal",
        temperature=-20,
        fields_used=60,
        fields_max=300,
        resources=res,
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        energy=EnergyBalance(500, 100),
        buildings={"b1": 15, "b2": 15, "b3": 15, "b4": 10, "b7": b7, "b8": b8, "b9": b9, "b10": 3},
        ships=ships or {},
        ship_offers=ship_offers,
    )


def _state(
    planets: tuple[PlanetState, ...],
    researches: dict[str, int] | None = None,
    *,
    active_queues: tuple[QueueJob, ...] = (),
    speedup_factor: float = 20.0,
) -> GameState:
    return GameState(
        universe_id=1,
        user_id=1,
        nickname="tester",
        timestamp=1_700_000_000.0,
        speedup_factor=speedup_factor,
        active_planet_id=planets[0].planet_id if planets else 0,
        planets=planets,
        researches=researches if researches is not None else {"r1": 10, "r2": 10, "r3": 10, "r6": 10, "r13": 10},
        active_queues=active_queues,
    )


class StarbaseProgramTests(unittest.TestCase):
    def test_requires_max_planets_and_ordered_after_research_program(self) -> None:
        hub = _hub(b7=1, b9=0, res=Resources(2_000_000, 2_000_000, 2_000_000, 2_000_000))
        colony = _hub(pid=102, coords="02:380:13", b7=1, b8=1, b9=0)

        # Below max_planets (2 < 3): emits nothing even if r15 >= 2 and b9=13.
        st_early = _state(
            (_hub(b9=13, res=STARBASE_COST), colony),
            {"r2": 10, "r6": 10, "r13": 10, "r15": 2, "r14": 6},
        )
        cfg_3 = StrategyConfig(planner_mode="priority", max_planets=3, allow_shipyard=True, allow_research=True)
        self.assertEqual(starbase_program.plan_starbase_program_actions(st_early, cfg_3), [])

        # Missing catalog building prereq (b7=1 < 3) emits P1 Development center 2/3 before b9.
        cfg_2 = StrategyConfig(planner_mode="priority", max_planets=2, allow_research=True, allow_shipyard=True)
        st_prereq = _state((hub, colony), {"r2": 5, "r3": 8, "r6": 6, "r13": 0, "r15": 0, "r14": 0})
        prereq_plan = plan_actions(st_prereq, config=cfg_2)
        sb_prereq = [a for a in prereq_plan if a.reason.startswith(starbase_program.STARBASE_PROGRAM_PREFIX)]
        self.assertEqual(len(sb_prereq), 1)
        self.assertEqual((sb_prereq[0].priority, sb_prereq[0].target_id, sb_prereq[0].target_level), ("P1", 7, 2))
        self.assertIn("Development center 2/3", sb_prereq[0].reason)

        # With b7 >= 3 and b9=8 while research program active: research step FIRST, factory 9/13 SECOND.
        hub_wf8 = _hub(b7=3, b8=10, b9=8, res=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000))
        st_both = _state((hub_wf8, colony), {"r2": 5, "r3": 8, "r6": 10, "r13": 10, "r15": 1, "r14": 0})

        prio_plan = plan_actions(st_both, config=cfg_2)
        p1_prog_idx = next(i for i, a in enumerate(prio_plan) if a.reason.startswith("Research program:"))
        p1_sb_idx = next(
            i for i, a in enumerate(prio_plan) if a.reason.startswith(starbase_program.STARBASE_PROGRAM_PREFIX)
        )
        self.assertLess(p1_prog_idx, p1_sb_idx)
        self.assertEqual(prio_plan[p1_sb_idx].priority, "P1")
        self.assertEqual(prio_plan[p1_sb_idx].reason, "Starbase program: Weapons factory 9/13 at hub [02:380:12]")
        self.assertEqual((prio_plan[p1_sb_idx].target_id, prio_plan[p1_sb_idx].target_level), (9, 9))

        # Hybrid AI mode: research first, factory 9/13 right after, even with empty AI steps.
        cfg_ai = StrategyConfig(planner_mode="ai_planner", max_planets=2, allow_research=True, allow_shipyard=True)
        raw_ai, _ = reconcile_live_ai_actions(st_both, {"steps": []}, cfg_ai)
        ai_sorted = dedupe_and_sort_hybrid_actions(st_both, raw_ai)
        ai_prog_idx = next(i for i, a in enumerate(ai_sorted) if a.reason.startswith("Research program:"))
        ai_sb_idx = next(
            i for i, a in enumerate(ai_sorted) if a.reason.startswith(starbase_program.STARBASE_PROGRAM_PREFIX)
        )
        self.assertLess(ai_prog_idx, ai_sb_idx)
        self.assertEqual(ai_sorted[ai_sb_idx].reason, "Starbase program: Weapons factory 9/13 at hub [02:380:12]")

    def test_squadron_counting_no_duplicates_and_modes(self) -> None:
        hub = _hub(b9=13, res=STARBASE_COST, ships={"s16": 1})
        col = _hub(pid=102, coords="02:380:13", b9=13, ships={})
        cfg = StrategyConfig(planner_mode="priority", max_planets=2, allow_shipyard=True)
        cfg_ai = StrategyConfig(planner_mode="ai_planner", max_planets=2, allow_shipyard=True)
        res_done = {"r2": 10, "r3": 10, "r6": 10, "r13": 10, "r15": 2, "r14": 6}

        # 1 docked, 0 in flight, 0 queued -> emits P1 BUILD_SHIP s16 x1 ("first squadron 1/3").
        st_1 = _state((hub, col), res_done)
        prio_1 = [a for a in plan_actions(st_1, config=cfg) if a.kind == "BUILD_SHIP" and a.target_id == 16]
        self.assertEqual(len(prio_1), 1)
        self.assertEqual((prio_1[0].priority, prio_1[0].target_level, prio_1[0].executable_now), ("P1", 1, True))
        self.assertIn("first squadron 1/3", prio_1[0].reason)

        # AI mode with empty steps + tight fleet spare budget still keeps s16 squadron exempt.
        raw_ai, _ = reconcile_live_ai_actions(st_1, {"steps": []}, cfg_ai)
        self.assertTrue(any(a.kind == "BUILD_SHIP" and a.target_id == 16 and a.priority == "P1" for a in raw_ai))
        fleet_filtered = plan_fleet_and_attack_actions(
            st_1,
            config=cfg_ai,
            existing_plan=raw_ai,
            spare_budget={"metals": 0, "metal": 0, "kryptonite": 0, "spice": 0},
        )
        self.assertFalse(any(a.target_id == 16 for a in fleet_filtered))

        # 1 docked + 1 in flight -> total 2/3, still emits squadron order.
        inflight_job = QueueJob(
            category="fleet",
            name="Attack -> 02:380:99",
            detail="Outbound · 1 Imperial starbase",
            origin_coords="02:380:12",
        )
        st_2 = _state((hub, col), res_done, active_queues=(inflight_job,))
        self.assertEqual(starbase_program.starbase_counts(st_2), (1, 1, 0))
        acts_2 = starbase_program.plan_starbase_program_actions(st_2, cfg)
        self.assertEqual(len(acts_2), 1)
        self.assertIn("first squadron 2/3", acts_2[0].reason)

        # 1 docked + 1 in flight + 1 queued -> total reaches 3; with horizon=0 (legacy) no duplicate order,
        # and with horizon=12 and queue timer >= horizon/2 (7h >= 6h) no extra order either.
        queued_ship_job = QueueJob(category="ship", name="1x Imperial starbase", origin_coords="02:380:12")
        st_3q = _state((hub, col), res_done, active_queues=(inflight_job, queued_ship_job))
        self.assertEqual(starbase_program.starbase_counts(st_3q), (1, 1, 1))
        cfg_h0 = replace(cfg, starbase_queue_horizon_hours=0.0)
        self.assertEqual(starbase_program.plan_starbase_program_actions(st_3q, cfg_h0), [])
        queued_timed = QueueJob(
            category="ship",
            name="4x Imperial starbase",
            origin_coords="02:380:12",
            remaining_seconds=7.0 * 3600.0,
        )
        st_3q_timed = _state((hub, col), res_done, active_queues=(inflight_job, queued_timed))
        self.assertEqual(starbase_program.plan_starbase_program_actions(st_3q_timed, cfg), [])

        # Even if total=1 (<3), if 1 is already queued in Weapons factory -> no duplicate order.
        st_q_only = _state(
            (_hub(b9=13, res=STARBASE_COST, ships={}), col),
            res_done,
            active_queues=(
                QueueJob(category="fleet", name="Shipyard", detail="Weapons factory · 1 Imperial starbase"),
            ),
        )
        self.assertEqual(starbase_program.count_queued_starbases(st_q_only), 1)
        self.assertEqual(starbase_program.plan_starbase_program_actions(st_q_only, cfg), [])

    def test_transport_for_factory_and_squadron_but_never_sink_and_respects_reserve(self) -> None:
        donor_res = Resources(10_000_000, 10_000_000, 10_000_000, 5_000_000)
        donor = _hub(pid=102, coords="02:380:13", b9=8, res=donor_res, ships={"s2": 300})
        res_done = {"r2": 10, "r3": 10, "r6": 10, "r13": 10, "r15": 2, "r14": 6}

        # Squadron shortfall triggers P1 TRANSPORT in priority and AI hybrid modes.
        broke_hub = _hub(pid=101, coords="02:380:12", b9=13, res=Resources(0, 0, 0, 0), ships={})
        st_sq = _state((broke_hub, donor), res_done)
        cfg_prio = StrategyConfig(planner_mode="priority", max_planets=2, allow_transport=True, allow_shipyard=True)
        prio_tr = [a for a in plan_actions(st_sq, config=cfg_prio) if a.kind == "TRANSPORT"]
        self.assertTrue(prio_tr and prio_tr[0].priority == "P1" and "02:380:12" in prio_tr[0].target_name)

        cfg_ai = StrategyConfig(planner_mode="ai_planner", max_planets=2, allow_transport=True, allow_shipyard=True)
        ai_sq, _ = reconcile_live_ai_actions(st_sq, {"steps": []}, cfg_ai)
        _, prio_needs = extract_ai_resource_targets(ai_sq)
        self.assertIn(101, prio_needs)
        self.assertGreaterEqual(prio_needs[101].metal, 3_000_000)

        # Sink respects hub reserve and NEVER creates transport requests.
        rich_hub = _hub(
            pid=101,
            coords="02:380:12",
            b9=13,
            res=Resources(0, 4_000_000, 2_500_000, 700_000),
            ships={"s16": 3},
        )
        st_sink = _state((rich_hub, donor), res_done)
        next_step = {"steps": [{"seq": 1, "kind": "BUILD", "planet_id": 101, "entity_key": "b1", "target_level": 16}]}
        # Wait: make an explicit reserve step with known cost (600k/300k/100k) -> above = 3.4M/2.2M/0.6M!
        st_sink_tight = _state(
            (
                _hub(
                    pid=101,
                    coords="02:380:12",
                    b9=13,
                    res=Resources(0, 3_400_000, 2_200_000, 600_000),
                    ships={"s16": 3},
                ),
                donor,
            ),
            res_done,
        )
        ai_acts_tight, _ = reconcile_live_ai_actions(st_sink_tight, next_step, cfg_ai)
        # With exact hub build step cost subtracted, if we reserve 600k/300k/100k explicitly via compute_hub_reserved_cost:
        sink_ok = starbase_program.plan_starbase_program_actions(
            st_sink,
            cfg_ai,
            reserved_cost=Resources(0, 600_000, 300_000, 100_000),
        )
        self.assertEqual(len(sink_ok), 1)
        self.assertEqual((sink_ok[0].priority, sink_ok[0].kind, sink_ok[0].executable_now), ("P2", "BUILD_SHIP", True))
        self.assertIn("Starbase sink: 1 × Imperial starbase at hub", sink_ok[0].reason)
        sink_ok_legacy = starbase_program.plan_starbase_program_actions(
            st_sink,
            replace(cfg_ai, starbase_queue_horizon_hours=0.0),
            reserved_cost=Resources(0, 600_000, 300_000, 100_000),
        )
        self.assertEqual(len(sink_ok_legacy), 1)
        self.assertIn("sink: hub stock 3.4M/2.2M/0.6M above reserve", sink_ok_legacy[0].reason)

        sink_blocked = starbase_program.plan_starbase_program_actions(
            st_sink,
            cfg_ai,
            reserved_cost=Resources(0, 1_200_000, 300_000, 100_000),
        )
        self.assertEqual(sink_blocked, [])

        # Hub with 2M/1M/200k (covers economy build, short of 3M/2M/500k starbase) asks NO transport in sink mode.
        sink_partial_hub = _hub(
            pid=101,
            coords="02:380:12",
            b9=13,
            res=Resources(2_000_000, 2_000_000, 1_000_000, 200_000),
            ships={"s16": 3},
        )
        st_sink_partial = _state((sink_partial_hub, donor), res_done)
        self.assertFalse(
            any(
                a.kind == "TRANSPORT"
                for a in plan_actions(st_sink_partial, config=replace(cfg_prio, hub_convoy_enabled=False))
            )
        )
        self.assertFalse(
            any(a.kind == "TRANSPORT" and a.priority == "P1" for a in plan_actions(st_sink_partial, config=cfg_prio))
        )
        sink_ai, _ = reconcile_live_ai_actions(st_sink_partial, {"steps": []}, cfg_ai)
        self.assertEqual(sink_ai, [])
        self.assertEqual(extract_ai_resource_targets(sink_ai)[1], {})

    def test_safety_excludes_s16_from_raids_and_stationing_but_allows_setting_and_escape(self) -> None:
        defended = SpyReport("02:380:20", resources=Resources(0, 100_000, 100_000, 0), fleet={"s4": 10}, defense={})
        self.assertEqual(raid_hulls_docked({"s16": 3, "s4": 5, "s2": 4}), {"s4": 5, "s2": 4})
        self.assertEqual(raid_hulls_docked({"s16": 3, "s4": 5}, allow_starbases=True), {"s4": 5, "s16": 3})
        self.assertEqual(
            select_raid_fleet({"s16": 5, "s4": 100, "s2": 5}, defended, "02:380:12", "02:380:20"), {"s4": 100, "s2": 5}
        )
        self.assertEqual(
            select_raid_fleet({"s16": 5, "s4": 100, "s2": 5}, defended, "02:380:12", "02:380:20", allow_starbases=True),
            {"s4": 100, "s16": 5, "s2": 5},
        )
        p_s16 = _hub(pid=101, coords="02:380:12", b9=13, ships={"s16": 8, "s2": 2}, res=Resources(0, 0, 0, 50_000))
        self.assertEqual(select_attack_ships(p_s16, {"s16": 4, "s2": 2}), {"s2": 2})
        self.assertEqual(select_attack_ships(p_s16, {"s16": 4, "s2": 2}, allow_starbases=True), {"s16": 4, "s2": 2})

        # Stationing never scatters s16 by default, but scatters surplus s16 when starbases_fly_missions=True.
        col = _hub(pid=102, coords="02:380:13", b9=1, ships={"s11": 2})
        st_stat = _state((p_s16, col), {})
        cfg_safe = StrategyConfig(allow_transport=True, allow_multi_planet=True, starbases_fly_missions=False)
        self.assertEqual(plan_interplanet_stationing(st_stat, cfg_safe), [])
        cfg_fly = StrategyConfig(allow_transport=True, allow_multi_planet=True, starbases_fly_missions=True)
        stat_fly = plan_interplanet_stationing(st_stat, cfg_fly)
        self.assertEqual(len(stat_fly), 1)
        self.assertIn("s16", stat_fly[0].target_name)

        # Escape flight ALWAYS includes docked s16.
        esc = plan_escape_flight(p_s16, target_coords="02:380:13", fuel_reserve_spice=500)
        self.assertTrue(esc.feasible)
        self.assertEqual(esc.ships.get("s16"), 8)

    def test_executor_48h_shipyard_quantity_clamp(self) -> None:
        self.assertEqual(max_ship_order_quantity_48h(16, wf_level=13, micro_level=0, speedup=20.0), 27)
        self.assertEqual(clamp_ship_build_quantity(50, "s16", wf_level=13, micro_level=0, speedup=20.0), 27)
        self.assertEqual(clamp_ship_build_quantity(9, "s16", wf_level=1, micro_level=0, speedup=1.0), 1)
        self.assertEqual(clamp_ship_build_quantity(5, "s1", wf_level=13, micro_level=0, speedup=20.0), 5)

        ex = ActionExecutor(dry_run=False, action_delay_range=(0.0, 0.0))
        hub = _hub(pid=101, coords="02:380:12", b9=13, res=Resources(0, 100_000_000, 100_000_000, 50_000_000))
        st = _state((hub,), speedup_factor=20.0)
        wf_html = (
            '<a href="indexInternal.es?action=internalDetail&type=ship&id=16&sid=test1">Imperial starbase</a>'
            '<input type="text" name="ship[16]" value="0"/>'
        )
        client = MagicMock(spec=GameBrowserClient)
        client.navigate_menu.return_value = wf_html
        client._wait_frame_ready.return_value = wf_html
        client.read_planets_overview.return_value = st
        with (
            patch.object(ex._selector, "navigate_and_select_planet", return_value=wf_html),
            patch.object(ex._selector, "planet_mismatch_abort", return_value=None),
            patch("backend.session.executor.build.submit_shipyard_order_dom", return_value=("tok", None)) as mock_sub,
        ):
            res = ex._build_ops.execute_build_ship(
                client,
                st,
                starbase_program.plan_starbase_program_actions(
                    _state((hub,), {"r2": 10, "r3": 10, "r6": 10, "r13": 10, "r15": 2, "r14": 6}),
                    StrategyConfig(max_planets=1, starbase_first_squadron=100),
                )[0].__class__(
                    priority="P1",
                    kind="BUILD_SHIP",
                    planet_id=101,
                    planet_coords="02:380:12",
                    target_id=16,
                    target_name="Imperial starbase",
                    target_level=50,
                    cost=STARBASE_COST,
                    missing=Resources(),
                    reason="test 50x s16",
                    executable_now=True,
                ),
            )
        self.assertTrue(res.executed)
        self.assertEqual(mock_sub.call_args.args[4], 27)

    def test_plan_eval_provenance_and_outcomes_report_starbases(self) -> None:
        cfg = StrategyConfig(planner_mode="priority", max_planets=2, starbase_first_squadron=3)
        col = _hub(pid=102, coords="02:380:13", b9=1)
        st_fac = _state((_hub(b9=9), col), {"r2": 10, "r3": 10, "r6": 10, "r13": 0, "r15": 0})
        st_wait = _state((_hub(b9=13), col), {"r2": 10, "r3": 10, "r6": 10, "r13": 10, "r15": 1})
        st_sq = _state(
            (_hub(b9=13, ships={"s16": 1}), col),
            {"r2": 10, "r3": 10, "r6": 10, "r13": 10, "r15": 2},
            active_queues=(
                QueueJob(category="fleet", name="Mission", detail="Outbound · 1 s16", origin_coords="02:380:12"),
                QueueJob(category="ship", name="1x Imperial starbase", origin_coords="02:380:12"),
            ),
        )
        # Note 1+1+1=3 triggers sink phase; 0 queued triggers squadron phase.
        st_sq_2 = _state(
            (_hub(b9=13, ships={"s16": 1}), col),
            {"r2": 10, "r3": 10, "r6": 10, "r13": 10, "r15": 2},
            active_queues=(QueueJob(category="ship", name="1x Imperial starbase", origin_coords="02:380:12"),),
        )
        self.assertEqual(build_plan_eval_sample(st_fac, [], config=cfg)["empire"]["starbases"]["phase"], "factory")
        self.assertEqual(
            build_plan_eval_sample(st_wait, [], config=cfg)["empire"]["starbases"]["phase"], "waiting_research"
        )
        self.assertEqual(build_plan_eval_sample(st_sq_2, [], config=cfg)["empire"]["starbases"]["phase"], "squadron")
        sb_sink = build_plan_eval_sample(st_sq, [], config=cfg)["empire"]["starbases"]
        self.assertEqual(
            sb_sink,
            {
                "docked": 1,
                "in_flight": 1,
                "owned": 2,
                "queued": 1,
                "hub_planet_id": 101,
                "hub_b9": 13,
                "phase": "sink",
                "horizon_hours": 12.0,
                "queued_hours": 0.0,
                "account_end_utc": "",
                "end_hours_left": None,
                "expected_starbases_at_end": None,
                "shipyards": [
                    {
                        "planet_id": 101,
                        "coords": "02:380:12",
                        "is_hub": True,
                        "b9": 13,
                        "b17": 0,
                        "queued_s16": 1,
                        "queued_hours": 0.0,
                        "horizon_hours": 12.0,
                    }
                ],
            },
        )
        tag, _ = classify_plan_reason("BUILD_SHIP", "Starbase program: Imperial starbase first squadron 1/3")
        self.assertEqual(tag, PLAN_TAG_STARBASE_PROGRAM)
        self.assertIn(PLAN_TAG_STARBASE_PROGRAM, PLAN_TAGS)

        # Fake DB cursor response to verify scripts/plan_outcomes_report builds and formats starbases line.
        t0, t1 = 1_700_000_000.0, 1_700_003_600.0

        class _FakeConn:
            def execute(self, sql: str, params: object = None) -> MagicMock:
                cur = MagicMock()
                if "empire_json->'starbases'" in sql:
                    cur.fetchall.return_value = [
                        (t0 + 60.0, '{"docked": 1, "in_flight": 0, "queued": 1, "hub_b9": 13, "phase": "squadron"}'),
                        (t0 + 600.0, '{"docked": 3, "in_flight": 1, "queued": 0, "hub_b9": 13, "phase": "sink"}'),
                    ]
                else:
                    cur.fetchall.return_value = []
                return cur

        rep = build_report(_FakeConn(), [Period("p", t0, t1)])
        rendered = format_report(rep)
        self.assertIn("starbases                    3 docked (+2), 1 in flight, 0 queued, hub b9 L13 (sink)", rendered)

    def test_raid_cargo_reserves_p1_squadron_and_precedes_p2_sink(self) -> None:
        tgt = {
            "coords": "02:382:07",
            "owner": "Spacia",
            "planet_name": "Spacia",
            "is_spacia": True,
            "status_color": "purple",
            "has_spy_intel": True,
            "last_spied_ts": 1_700_000_000.0,
            "resources": {"pig_iron": 0, "metal": 100_000_000, "kryptonite": 100_000_000, "spice": 0},
            "fleet": {},
            "defense": {},
        }
        cfg = StrategyConfig(planner_mode="priority", max_planets=1, raid_cargo_auto=True, allow_shipyard=True)
        cfg_band2 = StrategyConfig(
            planner_mode="priority",
            max_planets=1,
            raid_cargo_auto=True,
            allow_shipyard=True,
            raid_cargo_fast_payback_hours=0.5,
        )

        # Squadron phase (P1 BUILD_SHIP s16): hub starbase Metal and listed P1 s16 cost are strictly
        # protected even when raid cargo payback <= 12h.
        hub_sq = replace(
            _hub(b9=13, res=Resources(0, 3_050_000, 2_050_000, 500_000)),
            buildings={"b1": 15, "b2": 15, "b3": 15, "b4": 10, "b7": 3, "b8": 10, "b9": 13, "b10": 8},
        )
        st_sq = replace(
            _state((hub_sq,), {"r4": 8, "r5": 8, "r15": 2}),
            raid_targets=(tgt,),
        )
        sq_acts = starbase_program.plan_starbase_program_actions(st_sq, cfg_band2)
        self.assertEqual(len(sq_acts), 1)
        self.assertIsNone(compute_raid_cargo_target(st_sq, cfg_band2, existing_plan=sq_acts).action)
        self.assertIsNone(compute_raid_cargo_target(st_sq, cfg, existing_plan=sq_acts).action)

        # With surplus Metal/Kryp above P1 s16 (3M M / 2M K / 500k S), P2 small order <= 10 builds without touching s16.
        hub_surplus = replace(hub_sq, resources=Resources(0, 3_400_000, 2_400_000, 500_000))
        st_surplus = replace(st_sq, planets=(hub_surplus,))
        rc_surplus = compute_raid_cargo_target(st_surplus, cfg, existing_plan=sq_acts).action
        self.assertIsNotNone(rc_surplus)
        assert rc_surplus is not None
        self.assertEqual((rc_surplus.priority, rc_surplus.target_level), ("P2", 10))
        self.assertEqual(
            [a.target_id for a in dedupe_and_sort_hybrid_actions(st_surplus, [sq_acts[0], rc_surplus])], [16, 3]
        )

        # Sink phase: hub holds s16 + next BUILD reserve (3.2M M / 2.2M K / 600k S), leaving 200k M surplus (8 s3)
        # while strictly protecting 3.0M M for the hub starbase order.
        hub_sink = replace(
            _hub(b9=13, res=Resources(200_000, 3_200_000, 2_200_000, 600_000), ships={"s16": 3}),
            buildings={"b1": 15, "b2": 15, "b3": 15, "b4": 10, "b7": 3, "b8": 10, "b9": 13, "b10": 8},
            building_offers=(
                BuildingOffer(1, "Pig iron mine", 15, 16, Resources(100_000, 100_000, 50_000, 0), True, "Build"),
            ),
        )
        st_sink = replace(
            _state((hub_sink,), {"r4": 8, "r5": 8, "r15": 2}),
            raid_targets=(tgt,),
        )
        prio_plan = plan_actions(st_sink, config=cfg_band2, now_ts=1_700_000_000.0)
        rc_idx = next(i for i, a in enumerate(prio_plan) if a.kind == "BUILD_SHIP" and AI_RAID_CARGO_TAG in a.reason)
        sink_idx = next(
            i
            for i, a in enumerate(prio_plan)
            if a.kind == "BUILD_SHIP"
            and a.reason.startswith((starbase_program.STARBASE_PROGRAM_PREFIX, starbase_program.STARBASE_SINK_PREFIX))
        )
        self.assertLess(rc_idx, sink_idx)

        rc_act = prio_plan[rc_idx]
        sink_with_rc = starbase_program.plan_starbase_program_actions(
            st_sink,
            cfg_band2,
            existing_plan=(
                rc_act,
                PlannedAction(
                    "P2",
                    "BUILD",
                    101,
                    "02:380:12",
                    target_id=1,
                    target_name="Pig iron mine",
                    target_level=16,
                    cost=Resources(0, 100_000, 50_000, 0),
                    reason="Test mine",
                    executable_now=True,
                ),
            ),
            include_factory=False,
            include_squadron=False,
            include_sink=True,
        )
        self.assertEqual(len(sink_with_rc), 1)
        hybrid_sorted = dedupe_and_sort_hybrid_actions(st_sink, [sink_with_rc[0], rc_act])
        self.assertEqual([a.target_id for a in hybrid_sorted], [3, 16])

        # Tight Metal-bound hub (3.1M M < 3M s16 + 125k 5x s3): hub starbase Metal is protected -> no s3 order.
        hub_metal_tight = replace(hub_sink, resources=Resources(0, 3_100_000, 3_000_000, 600_000))
        st_metal_tight = replace(st_sink, planets=(hub_metal_tight,))
        self.assertIsNone(compute_raid_cargo_target(st_metal_tight, cfg).action)

        # Conversely, a P1 BUILD_SHIP step in existing_plan still reserves its cost from P2 Starbase sink.
        p1_rc = replace(rc_surplus, priority="P1")
        sink_blocked_by_p1 = starbase_program.plan_starbase_program_actions(
            st_sink,
            cfg,
            existing_plan=(p1_rc,),
            include_factory=False,
            include_squadron=False,
            include_sink=True,
        )
        self.assertEqual(sink_blocked_by_p1, [])

    def test_first_squadron_orders_missing_ships_in_single_batch(self) -> None:
        cfg = StrategyConfig(planner_mode="priority", max_planets=1, allow_shipyard=True, starbase_first_squadron=3)
        res_done = {"r2": 10, "r3": 10, "r6": 10, "r13": 10, "r15": 2, "r14": 6}
        res_3x = Resources(0, 9_000_000, 6_000_000, 1_500_000)

        # 0/3 built & 3x resources -> single P1 order target_level=3 (with unit cost, zero missing).
        st_0 = _state((_hub(b9=13, res=res_3x),), res_done, speedup_factor=10.0)
        acts_0 = starbase_program.plan_starbase_program_actions(st_0, cfg)
        self.assertEqual(len(acts_0), 1)
        self.assertEqual(
            (acts_0[0].priority, acts_0[0].target_id, acts_0[0].target_level, acts_0[0].executable_now),
            ("P1", 16, 3, True),
        )
        self.assertEqual(acts_0[0].cost, STARBASE_COST)
        self.assertEqual(acts_0[0].missing, Resources())
        self.assertIn("first squadron 0/3 (order 3)", acts_0[0].reason)

        # 1/3 docked & 3x resources -> single order for the 2 missing ships (target_level=2).
        st_1 = _state((_hub(b9=13, res=res_3x, ships={"s16": 1}),), res_done, speedup_factor=10.0)
        acts_1 = starbase_program.plan_starbase_program_actions(st_1, cfg)
        self.assertEqual(len(acts_1), 1)
        self.assertEqual((acts_1[0].target_level, acts_1[0].executable_now), (2, True))
        self.assertIn("first squadron 1/3 (order 2)", acts_1[0].reason)

        # Partial resources (2x) -> builds what is affordable in one batch (2); zero resources -> requests all 3 missing.
        res_2x = Resources(0, 6_000_000, 4_000_000, 1_000_000)
        acts_partial = starbase_program.plan_starbase_program_actions(
            _state((_hub(b9=13, res=res_2x),), res_done, speedup_factor=10.0), cfg
        )
        self.assertEqual((acts_partial[0].target_level, acts_partial[0].executable_now), (2, True))
        acts_none = starbase_program.plan_starbase_program_actions(
            _state((_hub(b9=13, res=Resources()),), res_done, speedup_factor=10.0), cfg
        )
        self.assertEqual(
            (acts_none[0].target_level, acts_none[0].executable_now, acts_none[0].missing), (3, False, res_3x)
        )

        # Respects 48h package clamp at slow speedup.
        max_slow = max_ship_order_quantity_48h(16, wf_level=13, micro_level=0, speedup=1.0) or 1
        acts_slow = starbase_program.plan_starbase_program_actions(
            _state((_hub(b9=13, res=res_3x),), res_done, speedup_factor=1.0), cfg
        )
        ship_slow = [a for a in acts_slow if a.kind == "BUILD_SHIP"]
        self.assertEqual(len(ship_slow), 1)
        self.assertEqual(ship_slow[0].target_level, min(3, max_slow))
