"""End-to-end tests for standing Imperial starbase (`s16`) SAVE flights and `#630` Spy (`r7`) lab sync."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import unittest

from backend.core.config import StrategyConfig
from backend.core.save_cargo import parse_save_reserve_note
from backend.runtime.bridge._state_freshness import home_refresh_cooldown_seconds
from tests.e2e.harness import E2ETestHarness, FakeClock, FakeSpaceInvasionServer


def _standing_save_server(clock: FakeClock, *, hub_s16: int = 6) -> FakeSpaceInvasionServer:
    planets = {
        101: {
            "planet_id": 101,
            "name": "StarHub",
            "coords": "02:380:12",
            "planet_type": "normal",
            "temperature": 22,
            "fields_used": 95,
            "fields_max": 310,
            "resources": [5_000_000, 5_000_000, 5_000_000, 500_000],
            "storage": [50_000_000, 50_000_000, 50_000_000, 50_000_000],
            "energy": {"produced": 600, "used": 300},
            "buildings": {"b1": 25, "b2": 22, "b3": 20, "b4": 20, "b5": 10, "b8": 12, "b9": 13, "b10": 13},
            "ships": {"s16": hub_s16, "s3": 25, "s1": 15},
            "defense": {},
        },
        102: {
            "planet_id": 102,
            "name": "NearCol",
            "coords": "02:380:08",
            "planet_type": "normal",
            "temperature": 18,
            "fields_used": 60,
            "fields_max": 280,
            "resources": [500_000, 500_000, 500_000, 200_000],
            "storage": [20_000_000, 20_000_000, 20_000_000, 20_000_000],
            "energy": {"produced": 400, "used": 200},
            "buildings": {"b1": 20, "b2": 18, "b3": 16, "b4": 16, "b5": 6, "b8": 0, "b9": 6, "b10": 5},
            "ships": {"s3": 5},
            "defense": {},
        },
    }
    srv = FakeSpaceInvasionServer(
        planets=planets,
        active_planet_id=101,
        researches={"r2": 10, "r3": 10, "r6": 10, "r7": 8, "r13": 10, "r14": 6, "r15": 2},
        clock=clock,
        include_planet_switcher=True,
        deduct_dispatched_ships=True,
    )
    srv.fleet_step2_speed_select = True
    return srv


class StandingSaveE2ETests(unittest.TestCase):
    """Full-stack HTTP + FakeWebDriver + PG 16 E2E coverage for standing SAVE and Spy safety research."""

    def test_e2e_deliver_6_starbases_save_only_s16_speed_return_relaunch_and_p0_escape(self) -> None:
        clock = FakeClock(initial=datetime(2026, 11, 25, 16, 0, 0, tzinfo=timezone.utc).timestamp())
        srv = _standing_save_server(clock, hub_s16=6)
        cfg = StrategyConfig(
            allow_fleetsave=True,
            allow_multi_planet=True,
            starbase_standing_save_enabled=True,
            starbase_save_round_trip_hours=8.0,
            operator_quiet_hours_utc="03:30-13:30",
        )
        with E2ETestHarness(server=srv, config=cfg) as h:
            assert h.bridge is not None
            h.api.get_state(include_buildings=False)

            # 1. Dry-run escape_flight shows exact ships subset, chosen speed_pct, speed_selected, and speed_options.
            dry = h.api.send_command(
                {
                    "command": "escape_flight",
                    "planet_id": 101,
                    "target_coords": "02:380:08",
                    "ships": {"s16": 6},
                    "speed_pct": 40,
                    "pack_cargo": False,
                    "dry_run": True,
                }
            )
            self.assertTrue(dry["ok"])
            self.assertFalse(dry["executed"])
            self.assertTrue(dry["dry_run"])
            det = dry["inspection"]
            self.assertEqual(det["ships"], {"s16": 6})
            self.assertEqual(det["speed_pct"], 40)
            self.assertTrue(det["speed_selected"])
            self.assertEqual(det["speed_options"], [100, 90, 80, 70, 60, 50, 40, 30, 20, 10])
            self.assertEqual(srv.launched_fleets, [])

            # 2. Plan emits P1 standing SAVE for the 6 docked s16 at 40% (~8.1h RT); tick_once launches it!
            plan_1 = h.api.send_command({"command": "plan", "refresh": False})["actions"]
            save_act = next(a for a in plan_1 if a["kind"] == "ESCAPE_FLIGHT" and a["planet_id"] == 101)
            self.assertEqual(save_act["priority"], "P1")
            self.assertTrue(save_act["executable_now"])
            self.assertIn("[Ships: 6x s16]", save_act["reason"])
            self.assertIn("[Speed: 40%]", save_act["reason"])

            tick_1 = h.api.send_command({"command": "tick_once", "dry_run": False})
            self.assertTrue(tick_1["ok"])
            self.assertEqual(len(srv.launched_fleets), 1)
            launch_1 = srv.launched_fleets[0]
            self.assertEqual(launch_1["mission"], "5")
            self.assertEqual(launch_1["target_coords"], "02:380:08")
            self.assertEqual(launch_1["ships"], {"s16": 6})
            self.assertEqual(launch_1["speed"], "40")
            # Hub save carries only the surplus above its working reserve (Pig iron never).
            save_reserve = parse_save_reserve_note(save_act["reason"])
            self.assertIsNotNone(save_reserve)
            cargo_1 = launch_1.get("cargo") or {}
            self.assertFalse(cargo_1.get("pig_iron") or cargo_1.get("metal") or cargo_1.get("spice"))
            self.assertLessEqual(int(cargo_1.get("kryptonite", 0)), 5_000_000 - save_reserve.kryptonite)
            self.assertEqual(srv.planets[101]["ships"], {"s16": 0, "s3": 25, "s1": 15})

            # 3. In-flight paired outbound+return SAVE rows: owned == 6 (docked=0, in_flight=6), home cadence -> 10m.
            srv.own_fadata_rows = [
                json.dumps(
                    {
                        "id": 7101,
                        "t": 14_600,
                        "a": "SAVE",
                        "start": "[02:380:12] StarHub",
                        "dest": "[02:380:08] NearCol",
                        "tt": "6x Imperial starbase",
                    }
                ),
                json.dumps(
                    {
                        "id": 7102,
                        "t": 29_200,
                        "a": "SAVE",
                        "return": True,
                        "start": "[02:380:12] StarHub",
                        "dest": "[02:380:08] NearCol",
                        "tt": "6x Imperial starbase",
                    }
                ),
            ]
            clock.advance(610.0)
            h.api.get_state(include_buildings=True)
            assert h.bridge.ctx.last_state is not None
            self.assertEqual(home_refresh_cooldown_seconds(h.bridge.ctx.last_state), 600.0)
            h.bridge.get_dashboard(refresh=False)
            h.bridge.wait_for_snapshot_rebuild()
            dash = h.bridge.get_dashboard(refresh=False)
            sb_sum = (
                (dash.get("plan_eval_sample") or {}).get("empire", {}).get("starbases") or dash.get("starbases") or {}
            )
            self.assertEqual(sb_sum.get("owned"), 6)
            self.assertEqual(sb_sum.get("docked"), 0)
            self.assertEqual(sb_sum.get("in_flight"), 6)

            # 4. Attack alert while 2 newly built starbases are docked: P0 emergency escape still packs all hulls+cargo!
            srv.planets[101]["ships"]["s16"] = 2
            srv.sync_planets_snapshot()
            srv.enemy_fadata_rows = [
                json.dumps(
                    {
                        "id": 9801,
                        "t": 300,
                        "a": "ATTACK",
                        "start": "[02:392:09] HostileFoe",
                        "dest": "[02:380:12] StarHub",
                        "user": [91, "AttackerOne"],
                        "tt": "40x Battleship",
                    }
                )
            ]
            clock.advance(610.0)
            plan_atk = h.api.send_command({"command": "plan", "refresh": True})["actions"]
            esc_atk = [a for a in plan_atk if a["kind"] == "ESCAPE_FLIGHT" and a["planet_id"] == 101]
            self.assertEqual(len(esc_atk), 1)
            self.assertEqual(esc_atk[0]["priority"], "P0")
            self.assertTrue(esc_atk[0]["executable_now"])

            tick_p0 = h.api.send_command({"command": "tick_once", "dry_run": False})
            self.assertTrue(tick_p0["ok"])
            self.assertEqual(len(srv.launched_fleets), 2)
            p0_launch = srv.launched_fleets[1]
            self.assertEqual(p0_launch["mission"], "5")
            self.assertEqual(p0_launch["ships"], {"s16": 2, "s3": 25, "s1": 15})
            self.assertTrue(bool(p0_launch.get("cargo")))  # P0 emergency escape still packs resources!

            # 5. Return of the 6 starbases after attack clears (with accrued fuel) -> immediate relaunch with ONLY 6 s16 at 40%!
            srv.enemy_fadata_rows = []
            srv.own_fadata_rows = []
            srv.planets[101]["ships"] = {"s16": 6, "s3": 25, "s1": 15}
            srv.planets[101]["resources"][3] = 50_000
            srv.sync_planets_snapshot()
            clock.advance(610.0)
            h.api.send_command({"command": "plan", "refresh": True})
            tick_relaunch = h.api.send_command({"command": "tick_once", "dry_run": False})
            self.assertTrue(tick_relaunch["ok"])
            self.assertEqual(len(srv.launched_fleets), 3)
            relaunch = srv.launched_fleets[2]
            self.assertEqual(relaunch["mission"], "5")
            self.assertEqual(relaunch["ships"], {"s16": 6})
            self.assertEqual(relaunch["speed"], "40")
            relaunch_cargo = relaunch.get("cargo") or {}
            self.assertFalse(relaunch_cargo.get("pig_iron") or relaunch_cargo.get("metal"))

    def test_e2e_spy_safety_research_630_lab_planet_read_throttle_and_manual_refresh(self) -> None:
        clock = FakeClock(initial=datetime(2026, 11, 25, 16, 0, 0, tzinfo=timezone.utc).timestamp())
        srv = _standing_save_server(clock, hub_s16=0)
        srv.research_requires_lab = True
        srv.active_planet_id = 102  # Lab-less colony (`b8=0`)!
        srv.own_fadata_rows = [
            json.dumps(
                {
                    "id": 7201,
                    "t": 14_400,
                    "a": "SAVE",
                    "start": "[02:380:12] StarHub",
                    "dest": "[02:380:08] NearCol",
                    "tt": "12x Imperial starbase",
                }
            ),
            json.dumps(
                {
                    "id": 7202,
                    "t": 28_800,
                    "a": "SAVE",
                    "return": True,
                    "start": "[02:380:12] StarHub",
                    "dest": "[02:380:08] NearCol",
                    "tt": "12x Imperial starbase",
                }
            ),
        ]
        cfg = StrategyConfig(
            allow_research=True,
            allow_multi_planet=True,
            allow_fleetsave=True,
            starbase_standing_save_enabled=True,
        )
        with E2ETestHarness(server=srv, config=cfg) as h:
            assert h.bridge is not None
            # Seed cached state on lab-less colony 102 with empty research_offers.
            h.api.get_state(include_buildings=False)
            assert h.bridge.ctx.last_state is not None
            self.assertEqual(h.bridge.ctx.last_state.active_planet_id, 102)
            self.assertEqual(h.bridge.ctx.last_state.research_offers, ())
            res_views_before = sum(1 for v in srv.page_view_log if v.get("action") == "internalResearch")
            self.assertEqual(res_views_before, 0)

            # 1. `/command plan` detects idle lab + >=10 owned starbases + empty research_offers -> reads internalResearch
            #    on lab planet 101 and emits live RESEARCH Spy technology L9 with live action_href!
            plan_resp = h.api.send_command({"command": "plan", "refresh": True})
            self.assertTrue(plan_resp["ok"])
            res_views_after = sum(1 for v in srv.page_view_log if v.get("action") == "internalResearch")
            self.assertGreaterEqual(res_views_after, 1)
            spy_acts = [a for a in plan_resp["actions"] if a["kind"] == "RESEARCH" and a.get("target_id") == 7]
            self.assertEqual(len(spy_acts), 1)
            self.assertEqual(spy_acts[0]["target_level"], 9)
            self.assertEqual(spy_acts[0]["planet_id"], 101)
            self.assertTrue(spy_acts[0]["executable_now"])
            self.assertTrue(bool(spy_acts[0].get("action_href")))

            # 2. Throttle check: even if offers are cleared, another non-forced plan within 10 min does NOT re-read.
            h.bridge.ctx.last_state = h.bridge.ctx.last_state.__class__(
                **{**h.bridge.ctx.last_state.__dict__, "research_offers": ()}
            )
            views_mid = sum(1 for v in srv.page_view_log if v.get("action") == "internalResearch")
            h.api.send_command({"command": "plan"})
            views_after_throttle = sum(1 for v in srv.page_view_log if v.get("action") == "internalResearch")
            self.assertEqual(views_after_throttle, views_mid)

            # 3. Manual `/command research` with `refresh: true` and `dry_run: true` from lab-less colony 102 reads
            #    `internalResearch` on lab planet 101 and validates Spy technology L9 cleanly!
            srv.active_planet_id = 102
            h.bridge.ctx.last_state = h.bridge.ctx.last_state.__class__(
                **{**h.bridge.ctx.last_state.__dict__, "active_planet_id": 102, "research_offers": ()}
            )
            dry_res = h.api.send_command({"command": "research", "research_id": 7, "refresh": True, "dry_run": True})
            self.assertTrue(dry_res["ok"])
            self.assertTrue(dry_res["dry_run"])
            self.assertEqual(dry_res["action"]["target_id"], 7)
            self.assertEqual(dry_res["action"]["target_level"], 9)
            self.assertEqual(dry_res["action"]["planet_id"], 101)
            self.assertTrue(dry_res["action"]["executable_now"])


if __name__ == "__main__":
    unittest.main()
