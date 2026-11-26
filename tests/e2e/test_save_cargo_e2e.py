"""Full-stack HTTP + FakeWebDriver + PG 16 E2E tests for `save-cargo` (#771/#776)."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import unittest

import psycopg

from backend.core.config import StrategyConfig
from backend.core.model import Resources
from backend.core.save_cargo import pack_save_surplus_cargo, parse_save_reserve_note
from tests.e2e.harness import E2ETestHarness, FakeClock, FakeSpaceInvasionServer


def _hub_server(clock: FakeClock) -> FakeSpaceInvasionServer:
    planets = {
        101: {
            "planet_id": 101,
            "name": "StarHub",
            "coords": "02:380:12",
            "planet_type": "normal",
            "temperature": 22,
            "fields_used": 95,
            "fields_max": 310,
            "resources": [6_000_000, 10_000_000, 4_500_000, 60_000_000],
            "storage": [90_000_000, 90_000_000, 90_000_000, 90_000_000],
            "energy": {"produced": 600, "used": 300},
            "buildings": {"b1": 25, "b2": 22, "b3": 20, "b4": 20, "b5": 10, "b8": 12, "b9": 13, "b10": 13},
            "ships": {"s16": 7, "s3": 10},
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
            "ships": {},
            "defense": {},
        },
    }
    srv = FakeSpaceInvasionServer(
        planets=planets,
        active_planet_id=101,
        researches={"r1": 12, "r2": 10, "r3": 10, "r6": 10, "r7": 8, "r13": 10, "r14": 6, "r15": 2},
        clock=clock,
        include_planet_switcher=True,
        deduct_dispatched_ships=True,
    )
    srv.fleet_step2_speed_select = True
    return srv


class SaveCargoE2ETests(unittest.TestCase):
    """The hub's standing save carries its surplus; a later P0 escape logs what it left behind."""

    def test_e2e_hub_save_lifts_spice_surplus_keeps_reserve_and_p0_logs_left_behind(self) -> None:
        clock = FakeClock(initial=datetime(2026, 11, 26, 10, 0, 0, tzinfo=timezone.utc).timestamp())
        srv = _hub_server(clock)
        cfg = StrategyConfig(
            allow_fleetsave=True,
            allow_multi_planet=True,
            starbase_standing_save_enabled=True,
            starbase_save_round_trip_hours=8.0,
        )
        with E2ETestHarness(server=srv, config=cfg) as h:
            assert h.bridge is not None
            h.api.get_state(include_buildings=False)
            plan = h.api.send_command({"command": "plan", "refresh": False})["actions"]
            save_act = next(a for a in plan if a["kind"] == "ESCAPE_FLIGHT" and a["planet_id"] == 101)
            reserve = parse_save_reserve_note(save_act["reason"])
            assert reserve is not None
            self.assertIn("hub surplus above reserve", save_act["reason"])
            tick = h.api.send_command({"command": "tick_once", "dry_run": False})
            self.assertTrue(tick["ok"] and tick["executed"])
            self.assertEqual(len(srv.launched_fleets), 1)
            launch = srv.launched_fleets[0]
            self.assertEqual(launch["mission"], "5")
            self.assertEqual(launch["ships"], {"s16": 7})  # only starbases, never raid hulls
            esc = tick["inspection"]["escape_cargo"]
            self.assertEqual(esc["mode"], "surplus")
            reserve = parse_save_reserve_note(tick["action"]["reason"])  # the executed action's own reserve
            assert reserve is not None
            self.assertEqual(esc["reserve"]["metal"], reserve.metal)
            stock = esc["stock_before"]
            want = pack_save_surplus_cargo(
                Resources(stock["pig_iron"], stock["metal"], stock["kryptonite"], stock["spice"]),
                reserve,
                int(esc["capacity"]),
                fuel_spice=int(esc["fuel"]),
            )
            cargo = launch.get("cargo") or {}
            got = Resources(
                int(cargo.get("pig_iron", 0)),
                int(cargo.get("metal", 0)),
                int(cargo.get("kryptonite", 0)),
                int(cargo.get("spice", 0)),
            )
            self.assertEqual(got, want)
            self.assertEqual(got.pig_iron, 0)
            self.assertGreater(got.spice, 15_000_000)
            # The hub keeps at least its working reserve of every resource, and all its Pig iron.
            hub_res = srv.planets[101]["resources"]
            self.assertEqual(hub_res[0], 6_000_000)
            self.assertGreaterEqual(hub_res[1], min(10_000_000, reserve.metal))
            self.assertGreaterEqual(hub_res[2], min(4_500_000, reserve.kryptonite))
            self.assertGreaterEqual(hub_res[3], reserve.spice)

            # P0 escape of the hub's remaining hulls (10 Transmitters) under attack -> one escape_left_behind row.
            srv.enemy_fadata_rows = [
                json.dumps(
                    {
                        "id": 9811,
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
            h.api.send_command({"command": "plan", "refresh": True})
            tick_p0 = h.api.send_command({"command": "tick_once", "dry_run": False})
            self.assertTrue(tick_p0["ok"] and tick_p0["executed"])
            self.assertEqual(srv.launched_fleets[1]["ships"], {"s3": 10})
            pg_url = str(h.bridge.ctx.resolved_postgres_url or "")
            with psycopg.connect(pg_url) as conn, conn.cursor() as cur:
                cur.execute("SELECT details_json FROM runtime_events WHERE kind = 'escape_left_behind'")
                rows = cur.fetchall()
            self.assertEqual(len(rows), 1)
            det = rows[0][0]
            self.assertEqual(det["planet_id"], 101)
            left = det["left_behind"]
            self.assertEqual(set(left), {"pig_iron", "metal", "kryptonite", "spice"})
            self.assertEqual(det["left_behind_mks"], left["metal"] + left["kryptonite"] + left["spice"])
            self.assertGreater(det["left_behind_mks"], 0)  # 2.5M of hold cannot lift ~25M of working stock
