"""Full-stack HTTP + FakeWebDriver + PG 16 E2E tests for `escape-recall` (#755/#756/#757)."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import unittest

import psycopg

from backend.core.config import StrategyConfig
from tests.e2e.harness import E2ETestHarness, FakeClock, FakeSpaceInvasionServer


def _escape_recall_server(clock: FakeClock) -> FakeSpaceInvasionServer:
    planets = {
        101: {
            "planet_id": 101,
            "name": "StarHub",
            "coords": "02:380:12",
            "planet_type": "normal",
            "temperature": 22,
            "fields_used": 95,
            "fields_max": 310,
            "resources": [1_000_000, 1_000_000, 1_000_000, 300_000],
            "storage": [50_000_000, 50_000_000, 50_000_000, 50_000_000],
            "energy": {"produced": 600, "used": 300},
            "buildings": {"b1": 25, "b2": 22, "b3": 20, "b4": 20, "b5": 10, "b8": 12, "b9": 13, "b10": 13},
            "ships": {"s16": 51},
            "defense": {},
        },
        102: {
            "planet_id": 102,
            "name": "#TG",
            "coords": "02:379:06",
            "planet_type": "normal",
            "temperature": 18,
            "fields_used": 60,
            "fields_max": 280,
            "resources": [500_000, 500_000, 200_000, 100_000],
            "storage": [20_000_000, 20_000_000, 20_000_000, 20_000_000],
            "energy": {"produced": 400, "used": 200},
            "buildings": {"b1": 20, "b2": 18, "b3": 16, "b4": 16, "b5": 6, "b8": 0, "b9": 6, "b10": 5},
            "ships": {"s4": 18, "s11": 20},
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
    srv.render_fleet_actions_table = True
    return srv


class EscapeRecallE2ETests(unittest.TestCase):
    """End-to-end HTTP API + Selenium + PG 16 verification for P0 escape auto-recall and manual `recall_fleet`."""

    def test_e2e_feint_p0_escape_auto_recall_preserves_standing_save_and_logs_event(self) -> None:
        clock = FakeClock(initial=datetime(2026, 11, 26, 4, 0, 0, tzinfo=timezone.utc).timestamp())
        srv = _escape_recall_server(clock)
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

            # 1. Launch standing starbase save on Hub (flight_id 330000101) — must NEVER be auto-recalled.
            tick_sb = h.api.send_command({"command": "tick_once", "dry_run": False})
            self.assertTrue(tick_sb["ok"] and tick_sb["executed"])
            self.assertEqual(len(srv.launched_fleets), 1)
            sb_fid = str(srv.launched_fleets[0]["flight_id"])

            # 2. Inject hostile attack alert on #TG (02:379:06, 600s remaining) via real faData and refresh home.
            srv.enemy_fadata_rows = [
                json.dumps(
                    {
                        "id": 9901,
                        "t": 600,
                        "a": "ATTACK",
                        "start": "[02:378:01] EnemyBase",
                        "dest": "[02:379:06] #TG",
                        "user": [9001, "EnemyOne"],
                        "tt": "100x Battleship",
                    }
                )
            ]
            clock.advance(610.0)
            h.api.send_command({"command": "plan", "refresh": True})

            # 3. Launch P0 escape from #TG -> Hub (flight_id 330000102 captured automatically from confirm_html!).
            tick_esc = h.api.send_command({"command": "tick_once", "dry_run": False})
            self.assertTrue(tick_esc["ok"] and tick_esc["executed"])
            self.assertEqual(len(srv.launched_fleets), 2)
            p0_fid = str(srv.launched_fleets[1]["flight_id"])
            self.assertNotEqual(p0_fid, sb_fid)

            # 4. Attacker recalls! Clear home read #1 (must NOT recall yet!).
            srv.enemy_fadata_rows = []
            clock.advance(40.0)
            plan_c1 = h.api.send_command({"command": "plan", "refresh": True})
            self.assertEqual([a for a in plan_c1["actions"] if a["kind"] == "RECALL_FLEET"], [])

            # 5. Advance +35s (>=30s gap) -> Clear home read #2 -> plan emits P1 RECALL_FLEET ONLY for p0_fid!
            clock.advance(35.0)
            plan_c2 = h.api.send_command({"command": "plan", "refresh": True})
            rec_acts = [a for a in plan_c2["actions"] if a["kind"] == "RECALL_FLEET"]
            self.assertEqual(len(rec_acts), 1)
            self.assertEqual(rec_acts[0]["priority"], "P1")
            self.assertEqual(rec_acts[0]["target_id"], int(p0_fid))
            self.assertTrue(rec_acts[0]["executable_now"])

            # 6. Default recall_fleet command is dry_run=True and inspects without clicking.
            dry_rec = h.api.send_command(
                {
                    "command": "recall_fleet",
                    "flight_id": p0_fid,
                    "expected_mission": "Escape flight",
                    "expected_origin": "02:379:06",
                    "expected_dest": "02:380:12",
                    "expected_ships": {"s4": 18, "s11": 20},
                }
            )
            self.assertTrue(dry_rec["ok"] and dry_rec["dry_run"] and dry_rec["validated"])
            self.assertFalse(dry_rec["executed"])
            self.assertEqual(srv.recalled_flight_ids, [])

            # 7. Execute live auto-recall via tick_once -> clicks ONLY p0_fid, confirms (R), standing save untouched!
            tick_rec = h.api.send_command({"command": "tick_once", "dry_run": False})
            self.assertTrue(tick_rec["ok"] and tick_rec["executed"])
            self.assertEqual(tick_rec["action"]["kind"], "RECALL_FLEET")
            self.assertTrue(tick_rec.get("confirmed_returning"))
            self.assertEqual(srv.recalled_flight_ids, [p0_fid])
            self.assertTrue(srv.launched_fleets[0]["outbound"])
            self.assertFalse(srv.launched_fleets[1]["outbound"])

            # Verify ONE escape_recalled row in PostgreSQL runtime_events.
            pg_url = str(h.bridge.ctx.resolved_postgres_url or "")
            self.assertTrue(pg_url)
            with psycopg.connect(pg_url) as conn, conn.cursor() as cur:
                cur.execute("SELECT details_json FROM runtime_events WHERE kind = 'escape_recalled'")
                rows = cur.fetchall()
            self.assertEqual(len(rows), 1)
            det = rows[0][0]
            self.assertEqual(det["flight_id"], p0_fid)
            self.assertEqual(det["ship_count"], 38)
            self.assertEqual(det["ships"], {"s4": 18, "s11": 20})
            self.assertGreater(float(det["saved_ship_hours_est"]), 70.0)

            # 8. Standing save <60s refusal check, then manual operator recall succeeds with operator_note.
            srv.launched_fleets[0]["remaining_seconds"] = 40
            ref_sb = h.api.send_command({"command": "recall_fleet", "flight_id": sb_fid, "dry_run": False})
            self.assertTrue(ref_sb["ok"])
            self.assertFalse(ref_sb["executed"])
            self.assertEqual(ref_sb["validation_error"], "too_close_to_turnaround")
            self.assertEqual(srv.recalled_flight_ids, [p0_fid])

            srv.launched_fleets[0]["remaining_seconds"] = 5000
            live_sb = h.api.send_command({"command": "recall_fleet", "flight_id": sb_fid, "dry_run": False})
            self.assertTrue(live_sb["ok"] and live_sb["executed"])
            self.assertIn("starbase_standing_save_enabled", str(live_sb.get("operator_note") or ""))
            self.assertEqual(srv.recalled_flight_ids, [p0_fid, sb_fid])
