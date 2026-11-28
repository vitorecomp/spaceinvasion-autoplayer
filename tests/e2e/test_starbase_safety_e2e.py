"""Fake-game E2E tests for ``starbase-safety-1``: hub escape during sweep with 13/14 slots, enemy SPY, dry Step 2, 5m cadence & gate."""

from __future__ import annotations

from datetime import datetime
import json
import os
import threading
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

import psycopg

from backend.core.config import StrategyConfig
from backend.runtime.bridge.operator_alerts import bind_operator_alert_hooks
from tests.e2e.harness import E2ETestHarness, FakeClock, FakeSpaceInvasionServer

_FAKE_NTFY_URL = "https://ntfy.sh/si-starbase-e2e-secret-554433"
_BERLIN = ZoneInfo("Europe/Berlin")


def _two_planet_starbase_server(clock: FakeClock) -> FakeSpaceInvasionServer:
    planets = {
        101: {
            "planet_id": 101,
            "name": "StarHub",
            "coords": "02:380:12",
            "planet_type": "normal",
            "temperature": 20,
            "fields_max": 250,
            "resources": [50_000, 40_000, 30_000, 80_000],
            "storage": [500_000, 500_000, 500_000, 500_000],
            "energy": {"produced": 500, "used": 200},
            "buildings": {"b1": 5, "b5": 7, "b8": 10, "b9": 5, "b10": 13},
            "ships": {"s16": 27, "s3": 10, "s1": 20, "s10": 5, "s11": 2},
            "defense": {},
            "economy_rates": {"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
            "building_queue": [],
        },
        102: {
            "planet_id": 102,
            "name": "ColonyAlpha",
            "coords": "02:380:13",
            "planet_type": "normal",
            "temperature": 25,
            "fields_max": 250,
            "resources": [10_000, 10_000, 10_000, 10_000],
            "storage": [500_000, 500_000, 500_000, 500_000],
            "energy": {"produced": 300, "used": 100},
            "buildings": {"b1": 4, "b5": 5, "b8": 2, "b9": 2, "b10": 4},
            "ships": {"s1": 5},
            "defense": {},
            "economy_rates": {"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
            "building_queue": [],
        },
    }
    srv = FakeSpaceInvasionServer(
        clock=clock,
        planets=planets,
        active_planet_id=102,
        tutorial=None,
        newbie_protection=False,
        deduct_dispatched_ships=True,
    )
    srv.own_fadata_rows = [
        json.dumps(
            {
                "id": 7000 + i,
                "t": 1800,
                "a": "ATTACK",
                "start": "[02:380:12] StarHub",
                "dest": f"[02:381:{i:02d}] Target",
                "tt": "10x Small Transporter",
            }
        )
        for i in range(1, 14)
    ]
    return srv


class StarbaseSafetyE2ETests(unittest.TestCase):
    def test_e2e_starbase_hub_escape_during_sweep_with_13_of_14_slots_used(self) -> None:
        clock = FakeClock(initial=datetime(2026, 11, 25, 12, 0, 0, tzinfo=_BERLIN).timestamp())
        srv = _two_planet_starbase_server(clock)
        phone_calls: list[dict[str, object]] = []

        def _sender(**kwargs: object) -> tuple[bool, str | None]:
            phone_calls.append(dict(kwargs))
            return True, None

        cfg = StrategyConfig(
            allow_fleetsave=True,
            allow_raids=True,
            allow_galaxy_scan=True,
            fleet_save_fuel_reserve_spice=1500,
            operator_alert_repeat_minutes=30,
            operator_alert_idle_minutes=0,
            operator_alert_hostile_mode="all",
        )
        env = {"SPACEINVASION_ALERT_WEBHOOK_URL": _FAKE_NTFY_URL, "SPACEINVASION_UNIVERSE": "RETRO"}
        with patch.dict(os.environ, env, clear=False), E2ETestHarness(server=srv, config=cfg) as h:
            assert h.bridge is not None
            bind_operator_alert_hooks(h.bridge.ctx, sender=_sender, clock=clock.time, sync_dispatch=True)
            # Initial state read from ColonyAlpha (102): confirms 13/14 slots on StarHub (101) with 27x s16.
            h.api.get_state(include_buildings=False)

            # Non-escape attack from StarHub at 13/14 slots is rejected to protect the 14th escape slot.
            blk_atk = h.api.send_command(
                {
                    "command": "attack",
                    "planet_id": 101,
                    "target_coords": "02:381:05",
                    "dry_run": False,
                }
            )
            self.assertFalse(blk_atk.get("executed"))
            self.assertIn("reserved for starbase escape", str(blk_atk.get("message", "")).lower())

            # Inject enemy ATTACK faData row for StarHub while ColonyAlpha is active, then start a sweep.
            srv.enemy_fadata_rows = [
                json.dumps(
                    {
                        "id": 9101,
                        "t": 2700,
                        "a": "ATTACK",
                        "start": "[02:390:04] Warbase",
                        "dest": "[02:380:12] StarHub",
                        "user": [42, "RaiderOne"],
                        "tt": "50x Battleship<br/>100x Small Fighter",
                    }
                )
            ]
            # Start a sweep; force home stale past 5-min window so the running sweep checks internalHome
            # once on schedule and immediately detects + preempts for P0 escape!
            h.bridge.ctx.last_home_at = (h.bridge.ctx.last_home_at or 0.0) - 301.0
            sw_start = h.api.send_command(
                {
                    "command": "galaxy_sweep",
                    "action": "start",
                    "mode": "home",
                    "galaxy": 2,
                    "system": 380,
                    "pages": 12,
                    "dry_run": False,
                }
            )
            self.assertTrue(sw_start.get("ok"))
            deadline = threading.Event()
            for _ in range(100):
                if not h.bridge.ctx.sweep_in_progress and h.bridge.ctx.sweep_done_event.is_set():
                    break
                deadline.wait(0.05)

            self.assertFalse(h.bridge.ctx.sweep_in_progress)
            self.assertEqual(len(phone_calls), 1)
            msg = str(phone_calls[0]["message"])
            self.assertIn("RaiderOne", msg)
            self.assertIn("StarHub [02:380:12]", msg)
            self.assertIn("Europe/Berlin", msg)
            self.assertIn("ATTACK", msg)
            self.assertIn("50x Battleship", msg)

            # Execute commander tick -> switches from ColonyAlpha (102) -> StarHub (101) and evacuates 27x s16.
            tick = h.api.send_command({"command": "tick_once", "dry_run": False})
            self.assertTrue(tick.get("executed"))
            self.assertEqual(tick["action"]["kind"], "ESCAPE_FLIGHT")
            self.assertEqual(tick["action"]["planet_id"], 101)
            self.assertEqual(len(srv.launched_fleets), 1)
            launch = srv.launched_fleets[0]
            self.assertEqual(launch["origin_planet_id"], 101)
            self.assertEqual(launch["target_coords"], "02:380:13")
            self.assertEqual(launch["mission"], "5")
            self.assertEqual(launch["ships"].get("s16"), 27)
            self.assertEqual(
                launch.get("cargo"),
                {"pig_iron": 50_000, "metal": 40_000, "kryptonite": 30_000, "spice": 79_000},
            )

    def test_e2e_harmless_recycle_transport_station_phone_only_unknown_escapes_and_cargo_priority(self) -> None:
        clock = FakeClock(initial=datetime(2026, 11, 25, 12, 0, 0, tzinfo=_BERLIN).timestamp())
        srv = _two_planet_starbase_server(clock)
        # Set constrained fleet capacity (1x s1 + 1x s16) and large stocks so Metal->Kryp->Spice->Pig priority shows.
        srv.planets[101]["ships"] = {"s16": 1, "s1": 1}
        srv.planets[101]["resources"] = [2_000_000, 1_500_000, 2_500_000, 1_500_000]
        srv.own_fadata_rows = []
        phone_calls: list[dict[str, object]] = []

        def _sender(**kwargs: object) -> tuple[bool, str | None]:
            phone_calls.append(dict(kwargs))
            return True, None

        srv.enemy_fadata_rows = [
            json.dumps(
                {
                    "id": 9401 + idx,
                    "t": 300 + idx * 60,
                    "a": mission,
                    "start": "[02:392:05] Visitor",
                    "dest": "[02:380:12] StarHub",
                    "user": [99 + idx, f"Peer{mission}"],
                    "tt": "1x Small transport",
                }
            )
            for idx, mission in enumerate(("RECYCLE", "TRANSPORT", "STATION"))
        ]
        cfg = StrategyConfig(
            allow_fleetsave=True,
            starbase_standing_save_enabled=False,
            operator_alert_repeat_minutes=30,
            operator_alert_idle_minutes=0,
            operator_alert_hostile_mode="all",
        )
        env = {"SPACEINVASION_ALERT_WEBHOOK_URL": _FAKE_NTFY_URL, "SPACEINVASION_UNIVERSE": "RETRO"}
        with patch.dict(os.environ, env, clear=False), E2ETestHarness(server=srv, config=cfg) as h:
            assert h.bridge is not None
            bind_operator_alert_hooks(h.bridge.ctx, sender=_sender, clock=clock.time, sync_dispatch=True)
            h.api.get_state(include_buildings=False)

            self.assertEqual(len(phone_calls), 3)
            for call, m in zip(phone_calls, ("RECYCLE", "TRANSPORT", "STATION"), strict=True):
                self.assertNotIn("HOSTILE", str(call["title"]))
                self.assertIn(m, str(call["message"]))
                self.assertIn("No escape dispatched.", str(call["message"]))

            plan_harmless = h.api.send_command({"command": "plan", "refresh": False})["actions"]
            self.assertFalse(any(a["kind"] in ("ALERT_HOSTILE", "ESCAPE_FLIGHT") for a in plan_harmless))

            # Unknown mission -> counts as attack -> alerts phone + escapes loading Metal first, then Kryptonite.
            srv.enemy_fadata_rows.append(
                json.dumps(
                    {
                        "id": 9499,
                        "t": 300,
                        "a": "RAIDX",
                        "start": "[02:392:09] UnknownFoe",
                        "dest": "[02:380:12] StarHub",
                        "user": [150, "UnkAttacker"],
                        "tt": "5x Battleship",
                    }
                )
            )
            clock.advance(310.0)
            tick = h.api.send_command({"command": "tick_once", "dry_run": False})
            self.assertTrue(tick.get("executed"))
            self.assertEqual(tick["action"]["kind"], "ESCAPE_FLIGHT")
            self.assertEqual(len(srv.launched_fleets), 1)
            cargo = srv.launched_fleets[0].get("cargo", {})
            self.assertEqual(cargo.get("metal"), 1_500_000)
            self.assertEqual(cargo.get("kryptonite"), 2_005_500)
            self.assertEqual(cargo.get("spice", 0), 0)
            self.assertEqual(cargo.get("pig_iron", 0), 0)
            self.assertTrue(any("HOSTILE RAIDX" in str(c["title"]) for c in phone_calls))

    def test_e2e_enemy_spy_no_escape_unparsable_dest_dry_step2_and_tutorial_capture(self) -> None:
        clock = FakeClock(initial=datetime(2026, 11, 25, 12, 0, 0, tzinfo=_BERLIN).timestamp())
        srv = _two_planet_starbase_server(clock)
        phone_calls: list[dict[str, object]] = []

        def _sender(**kwargs: object) -> tuple[bool, str | None]:
            phone_calls.append(dict(kwargs))
            return True, None

        # 1. Tutorial open escape step captures redacted internalHome + var faData into PostgreSQL.
        srv.tutorial = {
            "step": 9,
            "total_steps": 11,
            "displayed": True,
            "tasks": [{"description": "Perform an Escape flight to protect your fleet (0/1)"}],
            "reward_text": "1000 Spice",
            "can_complete": False,
        }
        srv.enemy_fadata_rows = [
            json.dumps(
                {
                    "id": 9201,
                    "t": 300,
                    "a": "SPIONAGE",
                    "start": "[02:391:08] Eye",
                    "dest": "[02:380:12] StarHub",
                    "user": [88, "ScoutFox"],
                    "tt": "3x Spy probe",
                }
            )
        ]
        cfg = StrategyConfig(
            allow_fleetsave=True,
            starbase_standing_save_enabled=False,
            operator_alert_repeat_minutes=15,
            operator_alert_idle_minutes=0,
            operator_alert_hostile_mode="all",
        )
        env = {"SPACEINVASION_ALERT_WEBHOOK_URL": _FAKE_NTFY_URL, "SPACEINVASION_UNIVERSE": "RETRO"}
        with patch.dict(os.environ, env, clear=False), E2ETestHarness(server=srv, config=cfg) as h:
            assert h.bridge is not None and h.bridge.ctx.db is not None
            bind_operator_alert_hooks(h.bridge.ctx, sender=_sender, clock=clock.time, sync_dispatch=True)
            h.api.get_state(include_buildings=False)

            # Tutorial capture persisted & redacted cleanly.
            pg_url = str(h.bridge.ctx.resolved_postgres_url or "")
            self.assertTrue(pg_url)
            with psycopg.connect(pg_url, autocommit=True) as conn:
                row = conn.execute("SELECT value FROM meta WHERE key = 'tutorial_escape_capture'").fetchone()
                ev_cnt = conn.execute(
                    "SELECT COUNT(*) FROM runtime_events WHERE kind = 'tutorial_escape_capture'"
                ).fetchone()
            self.assertIsNotNone(row)
            cap_data = json.loads(str(row[0]))
            self.assertIn("var faData", str(cap_data.get("fadata_js", "")))
            self.assertNotIn("fake-sid", str(cap_data.get("home_html", "")))
            self.assertGreaterEqual(int(ev_cnt[0]), 1)

            # Enemy SPY alerted once, does NOT plan ESCAPE_FLIGHT, and repeats within 6h are suppressed.
            self.assertEqual(len(phone_calls), 1)
            self.assertIn("ScoutFox", str(phone_calls[0]["message"]))
            plan_spy = h.api.send_command({"command": "plan", "refresh": False})["actions"]
            self.assertFalse(any(a["kind"] == "ESCAPE_FLIGHT" for a in plan_spy))

            clock.advance(60 * 60.0)
            h.bridge.get_bot_control()
            self.assertEqual(len(phone_calls), 1)

            # escape_flight dry_run=True walks Step 1 -> Step 2 without launching and returns redacted HTML.
            dry_res = h.api.send_command(
                {
                    "command": "escape_flight",
                    "planet_id": 101,
                    "target_coords": "02:380:13",
                    "dry_run": True,
                }
            )
            self.assertTrue(dry_res.get("ok"))
            self.assertFalse(dry_res.get("executed"))
            self.assertTrue(dry_res.get("validated"))
            self.assertEqual(len(srv.launched_fleets), 0)
            self.assertIn("mission_5", str(dry_res.get("html", "")))
            self.assertIn("sid=REDACTED", str(dry_res.get("html", "")))
            self.assertTrue(dry_res["inspection"]["escape_radio_selected"])
            self.assertTrue(dry_res["inspection"]["launch_button_found"])

            # Unparsable destination enemy row -> escapes StarHub (101) first, then ColonyAlpha (102).
            srv.enemy_fadata_rows.append('{"id": 9202, "weird": "unparsable_enemy_marker"}')
            clock.advance(310.0)
            plan_unk = h.api.send_command({"command": "plan", "refresh": True})["actions"]
            esc_pids = [a["planet_id"] for a in plan_unk if a["kind"] == "ESCAPE_FLIGHT" and a["executable_now"]]
            self.assertEqual(esc_pids, [101, 102])

    def test_e2e_starbase_5min_cadence_no_extra_pages_open_gate_zero_reads_and_last_look(self) -> None:
        clock = FakeClock(initial=datetime(2026, 11, 25, 12, 0, 0, tzinfo=_BERLIN).timestamp())
        srv = _two_planet_starbase_server(clock)
        phone_calls: list[dict[str, object]] = []

        def _sender(**kwargs: object) -> tuple[bool, str | None]:
            phone_calls.append(dict(kwargs))
            return True, None

        cfg = StrategyConfig(
            allow_fleetsave=True,
            operator_alert_repeat_minutes=30,
            operator_alert_idle_minutes=0,
        )
        env = {"SPACEINVASION_ALERT_WEBHOOK_URL": _FAKE_NTFY_URL, "SPACEINVASION_UNIVERSE": "RETRO"}
        with patch.dict(os.environ, env, clear=False), E2ETestHarness(server=srv, config=cfg) as h:
            assert h.bridge is not None
            bind_operator_alert_hooks(h.bridge.ctx, sender=_sender, clock=clock.time, sync_dispatch=True)
            h.api.get_state(include_buildings=False)
            home_reads_1 = sum(1 for v in srv.page_view_log if v["action"] == "internalHome")
            expected_clk = datetime.fromtimestamp(clock.time(), tz=_BERLIN).strftime("%Y-%m-%d %H:%M:%S Europe/Berlin")

            # Without enemy rows, +240s stays strictly below 5m cadence -> zero extra internalHome reads.
            clock.advance(240.0)
            h.api.get_state(include_buildings=False)
            home_reads_2 = sum(1 for v in srv.page_view_log if v["action"] == "internalHome")
            self.assertEqual(home_reads_2, home_reads_1)

            # At +305s (5m cadence) -> reads internalHome once.
            clock.advance(65.0)
            expected_clk = datetime.fromtimestamp(clock.time(), tz=_BERLIN).strftime("%Y-%m-%d %H:%M:%S Europe/Berlin")
            h.api.get_state(include_buildings=False)
            home_reads_3 = sum(1 for v in srv.page_view_log if v["action"] == "internalHome")
            self.assertEqual(home_reads_3, home_reads_1 + 1)

            # Open CAPTCHA gate -> advancing across 35 min does zero page views and appends Berlin Last look.
            srv.inject_antibot = "Verification required"
            views_before_gate = len(srv.page_view_log)
            clock.advance(310.0)
            with self.assertRaises(Exception):
                h.api.get_state(include_buildings=False)
            # Only the single read that hit the gate could run; once blocked, ZERO browser reads happen.
            views_when_blocked = len(srv.page_view_log)
            self.assertLessEqual(views_when_blocked, views_before_gate + 1)

            clock.advance(31 * 60.0)
            h.bridge.get_bot_control()
            self.assertEqual(len(srv.page_view_log), views_when_blocked)
            rem_msgs = [str(c["message"]) for c in phone_calls if "Reminder:" in str(c["message"])]
            self.assertGreaterEqual(len(rem_msgs), 1)
            self.assertIn(f"Last look for attacks: {expected_clk}", rem_msgs[-1])

    def test_e2e_starbase_program_fleet_alert_200_plan_dashboard_and_tick(self) -> None:
        import urllib.request

        clock = FakeClock(initial=datetime(2026, 11, 25, 12, 0, 0, tzinfo=_BERLIN).timestamp())
        srv = _two_planet_starbase_server(clock)
        srv.researches["r15"] = 2
        srv.planets[102]["ships"] = {"s1": 5, "s16": 2}
        srv.own_fadata_rows = []
        srv.enemy_fadata_rows = [
            json.dumps(
                {
                    "id": 9601,
                    "t": 300,
                    "a": "SPY",
                    "start": "[02:392:05] SpyPeer",
                    "dest": "[02:380:12] StarHub",
                    "user": [88, "ScoutPeer"],
                    "tt": "2x Spy probe",
                }
            )
        ]
        cfg = StrategyConfig(
            allow_fleetsave=True,
            allow_transport=True,
            allow_multi_planet=True,
            starbase_program_enabled=True,
            starbase_station_to_hub_enabled=True,
            starbase_standing_save_enabled=False,
            max_planets=2,
        )
        with E2ETestHarness(server=srv, config=cfg) as h:

            def _http_post_cmd(payload: dict[str, object]) -> tuple[int, dict[str, object]]:
                req = urllib.request.Request(
                    f"{h.base_url}/command",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=15) as resp:
                    return int(resp.status), json.loads(resp.read().decode("utf-8"))

            def _http_get_dash() -> tuple[int, dict[str, object]]:
                with urllib.request.urlopen(f"{h.base_url}/dashboard?refresh=0", timeout=15) as resp:
                    return int(resp.status), json.loads(resp.read().decode("utf-8"))

            # 1. Harmless SPY: plan, dashboard, tick return HTTP 200; starbase gather works; zero escape launched.
            h.api.get_state(include_buildings=False)
            st_p, d_p = _http_post_cmd({"command": "plan", "refresh": False})
            st_d, _ = _http_get_dash()
            st_t, d_t = _http_post_cmd({"command": "tick_once", "dry_run": False})
            self.assertEqual((st_p, st_d, st_t), (200, 200, 200))
            self.assertFalse(any(a["kind"] == "ESCAPE_FLIGHT" for a in d_p["actions"]))
            self.assertTrue(any(a["kind"] == "STATION" and a["planet_id"] == 102 for a in d_p["actions"]))
            self.assertNotEqual((d_t.get("action") or {}).get("kind"), "ESCAPE_FLIGHT")

            # 2. Inbound ATTACK with starbase program active + hub starbases: HTTP 200 across plan/dashboard/tick + escape.
            srv.launched_fleets.clear()
            srv.enemy_fadata_rows = [
                json.dumps(
                    {
                        "id": 9602,
                        "t": 300,
                        "a": "ATTACK",
                        "start": "[02:392:09] HostileFoe",
                        "dest": "[02:380:12] StarHub",
                        "user": [91, "AttackerOne"],
                        "tt": "40x Battleship",
                    }
                )
            ]
            clock.advance(310.0)
            st_p2, d_p2 = _http_post_cmd({"command": "plan", "refresh": True})
            st_d2, _ = _http_get_dash()
            st_t2, d_t2 = _http_post_cmd({"command": "tick_once", "dry_run": False})
            self.assertEqual((st_p2, st_d2, st_t2), (200, 200, 200))
            self.assertTrue(any(a["kind"] == "ESCAPE_FLIGHT" and a["executable_now"] for a in d_p2["actions"]))
            self.assertEqual((d_t2.get("action") or {}).get("kind"), "ESCAPE_FLIGHT")
            self.assertTrue(any(f.get("mission") == "5" for f in srv.launched_fleets))

    def test_e2e_tc_colony_escape_first_isolation_reload_starbase_weights_and_post_impact_battle(self) -> None:
        clock = FakeClock(initial=datetime(2026, 11, 25, 21, 31, 0, tzinfo=_BERLIN).timestamp())
        planets = {
            101: {
                "planet_id": 101,
                "name": "#TF",
                "coords": "02:380:12",
                "planet_type": "normal",
                "temperature": 20,
                "fields_max": 300,
                "resources": [1_500_000, 1_500_000, 1_500_000, 500_000],
                "storage": [5_000_000, 5_000_000, 5_000_000, 5_000_000],
                "energy": {"produced": 500, "used": 200},
                "buildings": {"b1": 6, "b2": 2, "b3": 3, "b5": 9, "b8": 5, "b9": 3, "b10": 5},
                "ships": {"s2": 50, "s4": 10, "s10": 5, "s11": 5},
                "defense": {},
                "economy_rates": {"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
                "building_queue": [],
            },
            102: {
                "planet_id": 102,
                "name": "#TC Planet",
                "coords": "02:379:04",
                "planet_type": "normal",
                "temperature": 25,
                "fields_max": 300,
                "resources": [2_482_503, 9_454, 209_616, 244_313],
                "storage": [5_000_000, 5_000_000, 5_000_000, 5_000_000],
                "energy": {"produced": 300, "used": 100},
                "buildings": {"b1": 6, "b2": 1, "b3": 3, "b5": 8, "b8": 2, "b9": 2, "b10": 4},
                "ships": {"s4": 14, "s11": 22},
                "defense": {},
                "economy_rates": {"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
                "building_queue": [],
            },
            103: {
                "planet_id": 103,
                "name": "#GG",
                "coords": "02:381:05",
                "planet_type": "normal",
                "temperature": 15,
                "fields_max": 300,
                "resources": [50_000, 0, 0, 10_000],
                "storage": [5_000_000, 5_000_000, 5_000_000, 5_000_000],
                "energy": {"produced": 300, "used": 100},
                "buildings": {"b1": 5, "b2": 1, "b3": 3, "b5": 8, "b8": 2, "b9": 2, "b10": 4},
                "ships": {"s1": 5, "s8": 1},
                "defense": {},
                "economy_rates": {"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
                "building_queue": [],
            },
        }
        srv = FakeSpaceInvasionServer(
            clock=clock,
            planets=planets,
            active_planet_id=101,
            tutorial=None,
            newbie_protection=False,
            deduct_dispatched_ships=True,
            unread_messages={"total": 0, "spio": 0, "battle": 0},
        )
        srv.enemy_fadata_rows = [
            json.dumps(
                {
                    "id": 1900420474,
                    "t": 660,
                    "a": "ATTACK",
                    "start": "[04:130:09] DS 4",
                    "dest": "[02:379:04] #TC Planet",
                    "user": [3034, "Ferengi__Quark"],
                    "tt": "2.227 Spaceships",
                }
            )
        ]
        phone_calls: list[dict[str, object]] = []

        def _sender(**kwargs: object) -> tuple[bool, str | None]:
            phone_calls.append(dict(kwargs))
            return True, None

        cfg = StrategyConfig(
            allow_fleetsave=True,
            allow_transport=True,
            allow_multi_planet=True,
            allow_raids=True,
            planner_valuation="starbase",
            operator_alert_repeat_minutes=30,
            operator_alert_idle_minutes=0,
            operator_alert_hostile_mode="all",
        )
        env = {"SPACEINVASION_ALERT_WEBHOOK_URL": _FAKE_NTFY_URL, "SPACEINVASION_UNIVERSE": "RETRO"}
        with patch.dict(os.environ, env, clear=False), E2ETestHarness(server=srv, config=cfg) as h:
            assert h.bridge is not None and h.bridge.ctx.db is not None
            bind_operator_alert_hooks(h.bridge.ctx, sender=_sender, clock=clock.time, sync_dispatch=True)
            # Persist active AI-Planner shadow prices so Step 2 ranks M/K/S by starbase value weights (Pig iron last).
            h.bridge.ctx.db.record_ai_planner_run(
                {
                    "status": "completed",
                    "steps": [],
                    "summary": {
                        "prices": {"metal": 1.0, "pig_iron": 0.474687, "kryptonite": 0.312172, "spice": 0.2328}
                    },
                },
                params={"planner_valuation": "starbase"},
                set_active=True,
                ts=clock.time(),
            )

            # 1. Home read observes Ferengi__Quark -> #TC -> phone alert fires; then state rebuilt from
            # non-home action pages (navigate buildings + colonize inspect without returning home) AND a full
            # PostgreSQL reload in between must ALL still carry P0 ESCAPE_FLIGHT ahead of tick_once.
            h.api.get_state(include_buildings=False)
            self.assertTrue(
                any("escape planned: immediate" in str(c["message"]) for c in phone_calls),
                phone_calls,
            )
            clock.advance(5.0)
            h.api.send_command({"command": "navigate", "action": "internalBuildings"})
            inspect_res = h.api.send_command(
                {"command": "colonize", "planet_id": 103, "target_coords": "02:289:08", "inspect": True}
            )
            self.assertTrue(inspect_res.get("ok"))

            plan_res = h.api.send_command({"command": "plan", "refresh": True})
            actions = plan_res["actions"]
            self.assertTrue(
                any(
                    a["priority"] == "P0"
                    and a["kind"] == "ESCAPE_FLIGHT"
                    and a["planet_id"] == 102
                    and a["executable_now"]
                    for a in actions
                ),
                actions,
            )
            self.assertFalse(
                any(
                    a["kind"] in ("TRANSPORT", "STATION", "ATTACK", "SPY", "RECYCLE", "COLONIZE")
                    and (a["planet_id"] == 102 or a.get("target_id") == 102 or "02:379:04" in a["target_name"])
                    for a in actions
                )
            )

            # Reload before escape launch -> P0 ESCAPE_FLIGHT & alert survive PostgreSQL restart.
            pg_url = str(h.bridge.ctx.resolved_postgres_url or "")
            db_dir = h.bridge.ctx.log_dir
            cfg_p = h.bridge.ctx.config_path
            h.bridge.lifecycle.persist_runtime_state()
            pre_reloaded = type(h.bridge)(
                debug_port=0,
                log_dir=db_dir,
                config_path=cfg_p,
                db_backend="postgres",
                db_url=pg_url,
            )
            try:
                assert pre_reloaded.ctx.last_state is not None
                self.assertTrue(any(a.row_id == 1900420474 for a in pre_reloaded.ctx.last_state.fleet_alerts))
                reloaded_pre_plan = pre_reloaded.handle_command({"command": "plan", "refresh": False})["actions"]
                self.assertTrue(
                    any(
                        a["priority"] == "P0"
                        and a["kind"] == "ESCAPE_FLIGHT"
                        and a["planet_id"] == 102
                        and a["executable_now"]
                        for a in reloaded_pre_plan
                    ),
                    reloaded_pre_plan,
                )
            finally:
                pre_reloaded.close()

            tick_res = h.api.send_command({"command": "tick_once", "dry_run": False})
            self.assertEqual((tick_res.get("action") or {}).get("kind"), "ESCAPE_FLIGHT")
            save_launch = next(f for f in srv.launched_fleets if f.get("mission") == "5")
            self.assertEqual(save_launch["origin_coords"], "02:379:04")
            self.assertEqual(save_launch["ships"], {"s4": 14, "s11": 22})
            # Metal (9,454), Kryp (209,616), Spice (243,313, retaining 500 escape_fuel_pad_floor) fill first; Pig iron fills remaining 87,957!
            self.assertEqual(save_launch["cargo"]["metal"], 9_454)
            self.assertEqual(save_launch["cargo"]["kryptonite"], 209_616)
            self.assertEqual(save_launch["cargo"]["spice"], 243_313)
            self.assertEqual(save_launch["cargo"]["pig_iron"], 87_957)

            # 2. Simulate API bridge reload against the same DB mid-attack -> alert & isolation survive reload.
            pg_url = str(h.bridge.ctx.resolved_postgres_url or "")
            db_dir = h.bridge.ctx.log_dir
            cfg_p = h.bridge.ctx.config_path
            h.bridge.lifecycle.persist_runtime_state()
            reloaded = type(h.bridge)(
                debug_port=0,
                log_dir=db_dir,
                config_path=cfg_p,
                db_backend="postgres",
                db_url=pg_url,
            )
            try:
                assert reloaded.ctx.last_state is not None
                self.assertTrue(any(a.row_id == 1900420474 for a in reloaded.ctx.last_state.fleet_alerts))
                reloaded_plan = reloaded.handle_command({"command": "plan", "refresh": False})["actions"]
                self.assertFalse(
                    any(
                        a["kind"] in ("TRANSPORT", "STATION", "ATTACK", "SPY", "RECYCLE", "COLONIZE")
                        and (a["planet_id"] == 102 or a.get("target_id") == 102)
                        for a in reloaded_plan
                    )
                )
            finally:
                reloaded.close()

            # 3. Advance just past arrival (impact at +660s) and add defense battle report.
            srv.enemy_fadata_rows = []
            srv.battle_messages.append(
                "<div class='message-row' data-msg-id='def701'>"
                "<div class='si-expanded-body' data-si-expanded='1' "
                'data-battle-json=\'{"ok":true,"id":701,"winner":2,"rounds":1,'
                '"attacker":{"name":"Ferengi__Quark","lost":125000},'
                '"defender":{"name":"ventkx86","lost":0},"stolen":[],"rubble":[]}\'>'
                "Battle at #TC Planet [02:379:04]"
                "</div></div>"
            )
            srv.unread_messages["battle"] = 1
            srv.unread_messages["total"] = 1
            clock.advance(670.0)
            # One single state fetch post-impact bypasses 5m battle cooldown, logs attack_loss + notice, and resolves alert!
            h.api.get_state(include_buildings=False)
            self.assertEqual(srv.unread_messages["battle"], 0)
            # 0-loot defended report sends no phone message; attack_loss event + console notification stay recorded.
            self.assertFalse(any("Defense battle on" in str(c["title"]) for c in phone_calls), phone_calls)

            # Still locked until arrival + 300s; advances past +300s unlocks cleanly.
            mid_lock_plan = h.api.send_command({"command": "plan", "refresh": False})["actions"]
            self.assertFalse(any(a["kind"] == "TRANSPORT" and a.get("target_id") == 102 for a in mid_lock_plan))

            with psycopg.connect(pg_url, autocommit=True) as conn:
                ev_rows = conn.execute(
                    "SELECT kind, details_json FROM runtime_events "
                    "WHERE kind IN ('hostile_alert_detected', 'hostile_alert_resolved', 'attack_loss') ORDER BY id ASC"
                ).fetchall()
                loss_notifs = int(
                    conn.execute("SELECT COUNT(*) FROM ui_notifications WHERE category = 'attack_loss'").fetchone()[0]
                )
            kinds = [r[0] for r in ev_rows]
            self.assertIn("hostile_alert_detected", kinds)
            self.assertIn("hostile_alert_resolved", kinds)
            self.assertIn("attack_loss", kinds)
            self.assertGreaterEqual(loss_notifs, 1)
            raw_res = [r[1] for r in ev_rows if r[0] == "hostile_alert_resolved"][-1]
            res_det = raw_res if isinstance(raw_res, dict) else json.loads(str(raw_res))
            self.assertEqual(res_det["outcome"], "landed")
            self.assertEqual(res_det["defender_won"], True)
            self.assertEqual(res_det["attacker_lost_spice"], 125_000)
            self.assertGreater(res_det["first_seen_ts"], 0)
            self.assertGreaterEqual(res_det["last_seen_ts"], res_det["first_seen_ts"])

            # Past impact + 300s -> lock clears and normal logistics resume cleanly.
            clock.advance(310.0)
            unlocked_plan = h.api.send_command({"command": "plan", "refresh": False})["actions"]
            self.assertTrue(
                any(a["kind"] in ("TRANSPORT", "ATTACK", "SPY", "RECYCLE") for a in unlocked_plan),
                unlocked_plan,
            )
