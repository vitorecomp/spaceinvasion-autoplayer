"""Hermetic PostgreSQL 16 + bridge tests for `config_optimizer_activate_run` and Quantum Array (`b21`) protections."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.planner import config_optimizer as co_mod
from backend.planner.ai.live_reconcile import reconcile_live_ai_actions
from backend.planner.ai.problem import build_path_problem
from backend.runtime.api.handlers import build_command_registry
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge import GameApiBridge
from tests.pg_harness import get_shared_pg_harness


def _make_two_planet_state(*, gg_b21: int = 0, gg_b17: int = 2, gg_fields_used: int | None = None) -> GameState:
    hub_b = {
        "b1": 24,
        "b2": 22,
        "b3": 24,
        "b4": 18,
        "b5": 25,
        "b6": 0,
        "b7": 12,
        "b8": 12,
        "b9": 13,
        "b10": 12,
        "b11": 10,
        "b12": 10,
        "b13": 10,
        "b14": 8,
        "b17": 2,
        "b18": 1,
        "b21": 0,
    }
    gg_b = {
        "b1": 24,
        "b2": 22,
        "b3": 26,
        "b4": 18,
        "b5": 26,
        "b6": 0,
        "b7": 12,
        "b8": 1,
        "b9": 0,
        "b10": 10,
        "b11": 10,
        "b12": 9,
        "b13": 10,
        "b14": 8,
        "b17": gg_b17,
        "b18": 1,
        "b21": gg_b21,
    }
    cap = Resources(pig_iron=50_000_000, metal=50_000_000, kryptonite=50_000_000, spice=50_000_000)
    hub = PlanetState(
        planet_id=12476,
        name="#PP Planet",
        coords="02:380:12",
        planet_type="normal",
        fields_used=sum(hub_b.values()),
        fields_max=236,
        temperature=20,
        resources=Resources(pig_iron=5_000_000, metal=4_000_000, kryptonite=4_000_000, spice=5_000_000),
        storage=cap,
        energy=EnergyBalance(produced=20_000, used=12_000),
        buildings=hub_b,
        ships={"s2": 100, "s10": 10, "s11": 100},
    )
    gg = PlanetState(
        planet_id=12487,
        name="#GG Planet",
        coords="02:381:07",
        planet_type="normal",
        fields_used=sum(gg_b.values()) if gg_fields_used is None else gg_fields_used,
        fields_max=327,
        temperature=15,
        resources=Resources(pig_iron=2_000_000, metal=2_000_000, kryptonite=2_000_000, spice=2_000_000),
        storage=cap,
        energy=EnergyBalance(produced=20_000, used=12_000),
        buildings=gg_b,
        ships={"s2": 100, "s10": 10, "s11": 100},
    )
    return GameState(
        universe_id=31,
        user_id=9001,
        nickname="tester",
        timestamp=1_795_693_138.0,
        speedup_factor=20.0,
        active_planet_id=12476,
        planets=(hub, gg),
        researches={
            "r1": 13,
            "r2": 11,
            "r3": 8,
            "r4": 8,
            "r5": 8,
            "r6": 10,
            "r7": 10,
            "r9": 4,
            "r10": 5,
            "r13": 10,
            "r14": 6,
            "r15": 2,
        },
    )


def _sample_co_result(*, gg_b3_target: int, horizon_years: int | None = None) -> dict[str, object]:
    summary: dict[str, object] = {"ships_per_month": 5000.0 if horizon_years else 12000.0, "bottleneck": "metal"}
    if horizon_years is not None:
        summary["horizon_years"] = horizon_years
    return {
        "schema_version": 1,
        "generated_at": "2026-11-26T11:38:58+00:00",
        "summary": summary,
        "meta_parameters": {"target_ship_key": "s16", "max_planets": 2},
        "planned_research_levels": {"r1": 18, "r2": 16},
        "planned_research_rows": [
            {"key": "r1", "name": "Mining technology", "own_level": 13, "planned_level": 18},
            {"key": "r2", "name": "Energy technology", "own_level": 11, "planned_level": 16},
        ],
        "planets": [
            {
                "slot_index": 1,
                "planet_id": 12476,
                "coords": "02:380:12",
                "name": "#PP Planet",
                "is_placeholder": False,
                "fields_max": 236,
                "fields_used": 210,
                "buildings": [
                    {"key": "b1", "target_level": 28},
                    {"key": "b2", "target_level": 28},
                    {"key": "b3", "target_level": 28},
                    {"key": "b5", "target_level": 29},
                    {"key": "b7", "target_level": 12},
                    {"key": "b8", "target_level": 12},
                    {"key": "b9", "target_level": 13},
                    {"key": "b11", "target_level": 15},
                    {"key": "b12", "target_level": 15},
                    {"key": "b13", "target_level": 15},
                    {"key": "b14", "target_level": 15},
                    {"key": "b17", "target_level": 2},
                    {"key": "b18", "target_level": 1},
                ],
            },
            {
                "slot_index": 2,
                "planet_id": 12487,
                "coords": "02:381:07",
                "name": "#GG Planet",
                "is_placeholder": False,
                "fields_max": 327,
                "fields_used": 240,
                "buildings": [
                    {"key": "b1", "target_level": 30},
                    {"key": "b2", "target_level": 30},
                    {"key": "b3", "target_level": gg_b3_target},
                    {"key": "b5", "target_level": 32},
                    {"key": "b7", "target_level": 12},
                    {"key": "b9", "target_level": 13},
                    {"key": "b11", "target_level": 15},
                    {"key": "b12", "target_level": 15},
                    {"key": "b13", "target_level": 15},
                    {"key": "b14", "target_level": 15},
                    {"key": "b17", "target_level": 3},
                    {"key": "b18", "target_level": 1},
                    {"key": "b21", "target_level": 6},
                ],
            },
        ],
    }


class TestConfigOptimizerActivateRun(unittest.TestCase):
    """Hermetic PostgreSQL 16 + real GameApiBridge tests for `config_optimizer_activate_run`."""

    def test_command_registered_with_expected_flags(self) -> None:
        reg = build_command_registry()
        spec = reg.get("config_optimizer_activate_run")
        self.assertIsNotNone(spec)
        assert spec is not None
        self.assertFalse(spec.needs_browser)
        self.assertTrue(spec.mutates)

    def test_dry_run_default_and_live_activation_on_postgres_bridge(self) -> None:
        harness = get_shared_pg_harness()
        dsn = harness.create_database(prefix="co_activate", from_template=True)
        state = _make_two_planet_state()
        fake_client = MagicMock()
        fake_client.__enter__.return_value = fake_client
        fake_client.driver = MagicMock(current_url="https://spaceinvasion.bitmeup.com/indexGame.es")
        fake_client.read_full_snapshot.return_value = state

        with tempfile.TemporaryDirectory() as td:
            bridge = GameApiBridge(
                debug_port=19999,
                env_file=Path(td) / "no.env",
                db_path=dsn,
                log_dir=None,
                client_factory=lambda _port: fake_client,
                ensure_session_fn=lambda: None,
            )
            try:
                assert bridge.ctx.db is not None
                bridge.ctx.db.record_full_state_snapshot(state, source="bridge")
                bridge.ctx.last_state = state

                run1_params: dict[str, object] = {
                    "target_ship_key": "s16",
                    "max_planets": 2,
                    "planet_specializations": {"12487": "kryptonite"},
                    "manual_planet_configs": {
                        "12487": {"auto_warehouses": False, "target_buildings": {"b3": 32, "b21": 6}}
                    },
                }
                run1_floors = {"12487": {"b21": 6}}
                run1_id = bridge.ctx.db.record_config_optimizer_run(
                    _sample_co_result(gg_b3_target=32),
                    params=run1_params,
                    reserved_floors=run1_floors,
                    trigger_source="manual_planet_edit",
                    set_active=True,
                )

                run2_params: dict[str, object] = {
                    "target_ship_key": "s16",
                    "max_planets": 2,
                    "horizon_years": 15,
                    "planet_specializations": {},
                    "manual_planet_configs": {},
                }
                run2_id = bridge.ctx.db.record_config_optimizer_run(
                    _sample_co_result(gg_b3_target=29, horizon_years=15),
                    params=run2_params,
                    reserved_floors={},
                    trigger_source="manual",
                    set_active=True,
                )
                bridge.ctx.invalidate_dashboard_cache()

                # Warm building-goals cache on Run 2 before rollback
                eta_before = bridge.handle_command({"command": "buildings_eta", "planet_id": 12487})
                self.assertEqual(eta_before["config_optimizer_goals"]["run_id"], run2_id)
                self.assertEqual(eta_before["config_optimizer_goals"]["by_planet_id"]["12487"]["goals"]["b3"], 29)

                # 1) Default dry_run=True preview: ZERO DB writes, ZERO runtime_events, ZERO AI replan
                dry = bridge.handle_command({"command": "config_optimizer_activate_run", "run_id": run1_id})
                self.assertTrue(dry["ok"])
                self.assertTrue(dry["dry_run"])
                self.assertFalse(dry["activated"])
                self.assertEqual(dry["run_id"], run1_id)
                self.assertEqual(dry["previous_run_id"], run2_id)
                self.assertEqual(dry["pinned_planets_before"], [])
                self.assertEqual(dry["pinned_planets_after"], ["12487"])
                self.assertEqual(dry["reserved_floors_after"], {"12487": {"b21": 6}})
                self.assertTrue(dry["would_replan_ai"])

                co_after_dry = bridge.handle_command({"command": "config_optimizer_get"})
                self.assertEqual(co_after_dry["active"]["run_id"], run2_id)
                self.assertEqual(
                    bridge.ctx.db.get_runtime_events(kinds=("config_optimizer_activate_run",)),
                    [],
                )
                self.assertFalse(bridge.handle_command({"command": "ai_planner_get"})["has_plan"])

                # 2) Live activation dry_run=False with synchronous AI replan
                live = bridge.handle_command(
                    {
                        "command": "config_optimizer_activate_run",
                        "run_id": run1_id,
                        "dry_run": False,
                        "auto_replan_ai": True,
                        "sync": True,
                        "trigger_source": "operator_rollback",
                    }
                )
                self.assertTrue(live["ok"])
                self.assertFalse(live["dry_run"])
                self.assertTrue(live["activated"])
                self.assertTrue(live["runtime_event_recorded"])
                self.assertEqual(live["run_id"], run1_id)
                self.assertEqual(live["previous_run_id"], run2_id)
                self.assertEqual(live["pinned_planets_after"], ["12487"])
                self.assertIsNotNone(live["ai_planner_job"])

                # Active CO, pins, reserved floors, specializations, and cached goals restored to Run 1
                co_after = bridge.handle_command({"command": "config_optimizer_get"})
                self.assertEqual(co_after["active"]["run_id"], run1_id)
                self.assertIn("12487", co_after["active"]["params"]["manual_planet_configs"])
                self.assertEqual(co_after["reserved_floors"], {"12487": {"b21": 6}})
                self.assertEqual(co_after["planet_specializations"], {"12487": "kryptonite"})
                self.assertEqual([r["id"] for r in co_after["runs"]], [run2_id, run1_id])

                eta_after = bridge.handle_command({"command": "buildings_eta", "planet_id": 12487})
                self.assertEqual(eta_after["config_optimizer_goals"]["run_id"], run1_id)
                self.assertEqual(eta_after["config_optimizer_goals"]["by_planet_id"]["12487"]["goals"]["b3"], 32)

                # AI-Planner regenerated against restored Run 1
                ai_after = bridge.handle_command({"command": "ai_planner_get"})
                self.assertTrue(ai_after["has_plan"])
                self.assertEqual(ai_after["runs"][0]["config_run_id"], run1_id)

                # Exactly ONE append-only runtime_events row written
                events = bridge.ctx.db.get_runtime_events(kinds=("config_optimizer_activate_run",))
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]["source"], "operator_rollback")
                self.assertEqual(events[0]["details"]["run_id"], run1_id)
                self.assertEqual(events[0]["details"]["previous_run_id"], run2_id)

                # Missing run_id fails cleanly
                with self.assertRaises(ApiRequestError):
                    bridge.handle_command({"command": "config_optimizer_activate_run", "run_id": 999_999})
            finally:
                bridge.close()


class TestQuantumArrayProtections(unittest.TestCase):
    """Verify Quantum Array (`b21`) fields, `b17 >= 3` floor, and no-demolition protections."""

    def test_co_horizon_and_steady_count_b21_fields_and_enforce_b17_floor(self) -> None:
        state = _make_two_planet_state(gg_b21=0, gg_b17=2)
        for horizon_years, allow_dem in ((None, False), (5, False), (5, True)):
            params: dict[str, object] = {
                "max_planets": 2,
                "pad_generic_colonies": False,
                "allow_demolition": allow_dem,
                "reserved_floors_by_planet": {"12487": {"b21": 6}},
                "catalogue_grid_size": 250,
                "ga_population_size": 12,
                "ga_generations": 8,
            }
            if horizon_years is not None:
                params["horizon_years"] = horizon_years
            res = co_mod.run_config_optimizer(state, params=params)
            gg = next(p for p in res["planets"] if int(p["planet_id"]) == 12487)
            bmap = {str(b["key"]): int(b["target_level"]) for b in gg["buildings"]}
            self.assertEqual(bmap.get("b21"), 6, f"horizon={horizon_years} allow_dem={allow_dem}")
            self.assertGreaterEqual(bmap.get("b17", 0), 3, f"horizon={horizon_years} allow_dem={allow_dem}")
            self.assertGreaterEqual(bmap.get("b7", 0), 12)
            self.assertLessEqual(int(gg["fields_used"]), int(gg["fields_max"]))
            self.assertEqual(int(gg["fields_used"]), sum(bmap.values()))

    def test_live_b21_never_demolished_in_co_or_ai_problem_or_field_conflicts(self) -> None:
        state = _make_two_planet_state(gg_b21=6, gg_b17=3, gg_fields_used=327)
        cfg = StrategyConfig()

        # 1) Live field-conflict reconciliation excludes b21 and b17 <= 3 when b21 > 0
        plan_result = {
            "allow_demolition": True,
            "demolish_targets": {"12487": {"b21": 0, "b17": 0}},
            "steps": [
                {
                    "seq": 1,
                    "kind": "BUILD",
                    "planet_id": 12487,
                    "planet_coords": "02:381:07",
                    "entity_key": "b1",
                    "entity_name": "Pig iron mine",
                    "from_level": 24,
                    "target_level": 25,
                }
            ],
        }
        actions, conflicts = reconcile_live_ai_actions(state, plan_result, cfg)
        self.assertFalse(any(a.kind == "DEMOLISH_BUILDING" and a.target_id in (17, 21) for a in actions))
        self.assertEqual(len(conflicts), 1)
        cand_keys = [str(c["building_key"]) for c in conflicts[0]["candidates"]]
        self.assertNotIn("b21", cand_keys)
        self.assertNotIn("b17", cand_keys)

        # 2) With b17=4 and b21=6, AI problem never emits demolish for b21 and never drops b17 below 3
        state_b17_4 = _make_two_planet_state(gg_b21=6, gg_b17=4)
        bogus_target = _sample_co_result(gg_b3_target=26)
        bogus_target["allow_demolition"] = True
        bogus_target["meta_parameters"] = {"allow_demolition": True, "max_planets": 2}
        for p_rec in bogus_target["planets"]:
            if p_rec["planet_id"] == 12487:
                for brow in p_rec["buildings"]:
                    if brow["key"] in ("b17", "b21"):
                        brow["target_level"] = 0
        problem = build_path_problem(state_b17_4, bogus_target, expand_economy_beyond_targets=False)
        dem_steps = [s for s in problem["steps"] if s["kind"] == "demolish" and s["planet"] == 1]
        self.assertFalse(any(s["key"] == "b21" for s in dem_steps))
        b17_dems = [s for s in dem_steps if s["key"] == "b17"]
        self.assertTrue(all(int(s["level_to"]) >= 3 for s in b17_dems))


if __name__ == "__main__":
    unittest.main()
