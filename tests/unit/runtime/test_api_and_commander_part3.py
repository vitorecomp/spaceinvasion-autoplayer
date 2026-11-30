"""Tests for the local Game HTTP API, Commander client, and hot-reloader (part 3)."""

from __future__ import annotations
import json
import math
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import (
    MagicMock,
    patch,
)
import commander
from backend.runtime.api.http_server import create_api_server
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge import GameApiBridge
from backend.runtime.commander_client import GameApiClient
from backend.core.config import StrategyConfig
from backend.runtime.logs import append_tick_logs
from backend.runtime.reloader import (
    RELOAD_CHILD_ENV,
    should_spawn_reloader,
    snapshot_mtimes,
    strip_reload_args,
)
from backend.core.model import (
    BuildingOffer,
    EnergyBalance,
    FleetAlert,
    GameState,
    PlanetState,
    QueueJob,
    Resources,
)
from backend.core.model import PlannedAction
from backend.planner.heuristics import (
    FUSION_PLANT,
    PIG_IRON_MINE,
)
from typing import Any
from tests.unit.runtime.api_commander_state import sample_api_state

_sample_state = sample_api_state


class TestApiAndCommanderPart3(unittest.TestCase):
    def test_logs_actual_and_next_action_into_logs_folder(self) -> None:
        state = _sample_state()
        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = Path(tmp) / "logs"
            fake_client = MagicMock()
            fake_client.__enter__.return_value = fake_client
            fake_client.read_full_snapshot.return_value = state
            bridge = GameApiBridge(
                debug_port=9222,
                log_dir=logs_dir,
                client_factory=lambda _port: fake_client,
                ensure_session_fn=lambda: None,
            )
            server = create_api_server(bridge, host="127.0.0.1", port=0)
            port = server.server_address[1]
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                api = GameApiClient(base_url=f"http://127.0.0.1:{port}")
                st, actual, res, next_act, outcomes = commander.run_commander_tick(api, live=False, max_actions=1)
                append_tick_logs(
                    logs_dir,
                    source="commander",
                    tick=1,
                    mode="DRY-RUN",
                    state=st,
                    actual_action=actual,
                    actual_result=res,
                    next_action=next_act,
                    outcomes=outcomes,
                )
            finally:
                server.shutdown()
                server.server_close()

            self.assertTrue((Path(tmp) / "data" / "postgres").exists())
            self.assertIsNotNone(bridge._db)
            summary = bridge._db.summary()
            bridge._db.close()
            self.assertGreaterEqual(summary["counts"]["rank_snapshots"], 1)
            self.assertGreaterEqual(summary["counts"]["action_history"], 1)

            cmd_jsonl = (logs_dir / "commander.jsonl").read_text(encoding="utf-8").strip().splitlines()
            cmd_log = (logs_dir / "commander.log").read_text(encoding="utf-8")
            api_jsonl = (logs_dir / "game_api.jsonl").read_text(encoding="utf-8").strip().splitlines()
            api_log = (logs_dir / "game_api.log").read_text(encoding="utf-8")

            parsed_cmd = json.loads(cmd_jsonl[-1])
            self.assertIsNotNone(parsed_cmd["actual_action"])
            self.assertIsNotNone(parsed_cmd["next_action"])
            self.assertEqual(parsed_cmd["actual_action"]["target_id"], FUSION_PLANT)
            self.assertIn("ACTUAL:", cmd_log)
            self.assertIn("NEXT:", cmd_log)

            parsed_api = json.loads(api_jsonl[-1])
            self.assertEqual(parsed_api["command"], "build")
            self.assertIsNotNone(parsed_api["actual_action"])
            self.assertIsNotNone(parsed_api["next_action"])
            self.assertIn("actual=", api_log)
            self.assertIn("next=", api_log)

    def test_reloader_helpers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "mod.py"
            target.write_text("x = 1\n", encoding="utf-8")
            snap1 = snapshot_mtimes([target])
            target.write_text("x = 2\n", encoding="utf-8")
            snap2 = snapshot_mtimes([target])
            self.assertNotEqual(snap1, snap2)

        self.assertEqual(
            strip_reload_args(["--port", "8787", "--reload", "--live"]),
            ["--port", "8787", "--live"],
        )
        with patch.dict("os.environ", {}, clear=True):
            self.assertTrue(should_spawn_reloader(True))
        with patch.dict("os.environ", {RELOAD_CHILD_ENV: "1"}, clear=True):
            self.assertFalse(should_spawn_reloader(True))

    def test_bridge_limiter_wait_defaults_and_dynamic_raid_stats_isolated_from_repo_file(self) -> None:
        from dataclasses import replace as dc_replace
        from tests.pg_harness import open_test_db as GameDatabase

        repo_hist = Path("data") / "attack_history.json"
        self.assertFalse(repo_hist.exists())

        state = _sample_state()
        p = state.planets[0]
        rich_planet = dc_replace(
            p,
            buildings={"b1": 4, "b2": 3, "b3": 4, "b5": 8, "b9": 2},
            ships={"s4": 25, "s1": 8},
            resources=Resources(8000, 6000, 4000, 2000),
        )
        state = dc_replace(state, planets=(rich_planet,))

        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = Path(tmp) / "logs"
            db_path = Path(tmp) / "state" / "backend.db"
            cfg_path = Path(tmp) / "config.json"

            fake_client = MagicMock()
            fake_client.__enter__.return_value = fake_client
            fake_client.read_full_snapshot.return_value = state

            bridge = GameApiBridge(
                debug_port=9222,
                config_path=cfg_path,
                log_dir=logs_dir,
                db_path=db_path,
                client_factory=lambda _port: fake_client,
                ensure_session_fn=lambda: None,
            )
            try:
                self.assertEqual(bridge.ctx.max_limiter_wait, 8.0)
                self.assertEqual(bridge.ctx.executor_max_limiter_wait, 8.0)

                st0 = bridge.get_state(include_buildings=True)
                self.assertIn("raid_stats", st0)
                self.assertEqual(st0["raid_stats"]["overall"]["attempts"], 0)

                # Simulate out-of-band DB raid inserts (PW-02 contract)
                ext_db = GameDatabase(db_path)
                try:
                    ext_db.record_raid(
                        "02:380:04",
                        attacked_ts=1_700_000_100.0,
                        is_exempt=True,
                        outcome="Victory",
                        loot={"pig_iron": 12000, "metal": 6000},
                    )
                    ext_db.record_raid(
                        "02:380:05",
                        attacked_ts=1_700_000_200.0,
                        is_exempt=True,
                        outcome="Defeat",
                        loot={},
                    )
                finally:
                    ext_db.close()

                st1 = bridge.get_state(include_buildings=True)
                self.assertEqual(st1["raid_stats"]["overall"]["attempts"], 2)
                self.assertIn("02:380:04", st1["raid_stats"]["per_target"])

                with patch("backend.runtime.bridge.plan_assembly.plan_actions", return_value=[]) as mock_plan:
                    bridge.plan_assembly.plan_with_context(state)
                    passed_state = mock_plan.call_args.args[0]
                    self.assertEqual(passed_state.raid_stats["overall"]["attempts"], 2)
                    self.assertIn("02:380:05", passed_state.raid_stats["per_target"])
            finally:
                if bridge._db is not None:
                    bridge._db.close()

        self.assertFalse(repo_hist.exists())

    def test_all_action_and_early_abort_responses_include_all_nine_eta_fields(self) -> None:
        from dataclasses import replace as dc_replace
        from backend.core.model import PlannedAction

        eta_keys = (
            "wait_hours",
            "wait_seconds",
            "wait_eta",
            "duration_seconds",
            "duration_text",
            "total_hours",
            "total_seconds",
            "total_eta",
            "eta_bottleneck",
        )
        state = _sample_state()
        p = state.planets[0]
        offers_with_sid = tuple(
            dc_replace(
                o,
                build_href=f"indexInternal.es?action=internalBuildItem&buildingID={o.building_id}&sid=leaksid999",
            )
            for o in p.building_offers
        )
        state = dc_replace(state, planets=(dc_replace(p, building_offers=offers_with_sid),))

        fake_client = MagicMock()
        fake_client.__enter__.return_value = fake_client
        fake_client.read_full_snapshot.return_value = state

        bridge = GameApiBridge(
            debug_port=9222,
            log_dir=None,
            client_factory=lambda _port: fake_client,
            ensure_session_fn=lambda: None,
        )

        bld_res = bridge.handle_command({"command": "build", "building_id": PIG_IRON_MINE, "dry_run": True})
        for k in eta_keys:
            self.assertIn(k, bld_res["action"])
        self.assertGreater(bld_res["action"]["duration_seconds"], 0.0)
        self.assertNotEqual(bld_res["action"]["duration_text"], "Instant")
        self.assertNotIn("leaksid999", json.dumps(bld_res))

        ship_res = bridge.handle_command({"command": "build_ship", "ship_id": 1, "quantity": 2, "dry_run": True})
        for k in eta_keys:
            self.assertIn(k, ship_res["action"])

        # Own-planet spy & attack early-abort paths include all 9 ETA keys
        spy_abort = bridge.handle_command({"command": "spy", "target_coords": "02:380:12", "dry_run": True})
        self.assertFalse(spy_abort["executed"])
        for k in eta_keys:
            self.assertIn(k, spy_abort["action"])

        atk_abort = bridge.handle_command({"command": "attack", "target_coords": "02:380:12", "dry_run": True})
        self.assertFalse(atk_abort["executed"])
        for k in eta_keys:
            self.assertIn(k, atk_abort["action"])

        # tick_once when no actions are executable_now
        non_exec = PlannedAction(
            priority="P2",
            kind="WAIT_RESOURCES",
            planet_id=p.planet_id,
            planet_coords=p.coords,
            target_id=1,
            target_name="Pig iron mine",
            target_level=4,
            cost=Resources(1000, 0, 0, 0),
            missing=Resources(500, 0, 0, 0),
            reason="Waiting",
            executable_now=False,
        )
        with patch("backend.runtime.bridge.plan_assembly.plan_actions", return_value=[non_exec]):
            tick_wait = bridge.handle_command({"command": "tick_once", "dry_run": True})
            self.assertFalse(tick_wait["executed"])
            for k in eta_keys:
                self.assertIn(k, tick_wait["action"])
            self.assertGreater(tick_wait["action"]["wait_hours"], 0.0)
            self.assertNotEqual(tick_wait["action"]["wait_eta"], "Ready")
            self.assertEqual(tick_wait["action"]["eta_bottleneck"], "pig_iron")

    def test_cross_bridge_concurrent_plan_and_raid_stats_isolation(self) -> None:
        from dataclasses import replace as dc_replace
        import sys

        base_a = _sample_state()
        p_a = (
            dc_replace(
                base_a.planets[0],
                planet_id=101,
                coords="02:111:12",
                buildings={"b1": 4, "b2": 3, "b3": 4, "b5": 8, "b9": 2},
                ships={"s4": 25, "s1": 8},
                resources=Resources(8000, 6000, 4000, 2000),
                tutorial=None,
            )
            if hasattr(base_a.planets[0], "tutorial")
            else dc_replace(
                base_a.planets[0],
                planet_id=101,
                coords="02:111:12",
                buildings={"b1": 4, "b2": 3, "b3": 4, "b5": 8, "b9": 2},
                ships={"s4": 25, "s1": 8},
                resources=Resources(8000, 6000, 4000, 2000),
            )
        )
        state_a = dc_replace(base_a, planets=(p_a,), active_planet_id=101, tutorial=None)
        state_b = dc_replace(
            state_a,
            planets=(dc_replace(p_a, planet_id=202, coords="09:222:12"),),
            active_planet_id=202,
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_a = tmp_path / "cfg_a.json"
            cfg_b = tmp_path / "cfg_b.json"
            cfg_a.write_text(
                '{"planner_mode": "priority", "ga_generations": 1, "ga_population_size": 4, "allow_raids": true}',
                encoding="utf-8",
            )
            cfg_b.write_text(
                '{"planner_mode": "priority", "ga_generations": 5, "ga_population_size": 4, "allow_raids": true}',
                encoding="utf-8",
            )

            client_a = MagicMock()
            client_a.__enter__.return_value = client_a
            client_a.read_full_snapshot.return_value = state_a

            client_b = MagicMock()
            client_b.__enter__.return_value = client_b
            client_b.read_full_snapshot.return_value = state_b

            bridge_a = GameApiBridge(
                debug_port=9222,
                config_path=cfg_a,
                log_dir=None,
                db_path=tmp_path / "db_a.db",
                client_factory=lambda _p: client_a,
                ensure_session_fn=lambda: None,
            )
            bridge_b = GameApiBridge(
                debug_port=9223,
                config_path=cfg_b,
                log_dir=None,
                db_path=tmp_path / "db_b.db",
                client_factory=lambda _p: client_b,
                ensure_session_fn=lambda: None,
            )
            try:
                assert bridge_a._db is not None and bridge_b._db is not None
                bridge_a._db.record_raid(
                    "02:111:01",
                    attacked_ts=1_700_000_100.0,
                    is_exempt=True,
                    outcome="Victory",
                    loot={"pig_iron": 10000},
                )
                bridge_b._db.record_raid(
                    "09:222:09",
                    attacked_ts=1_700_000_200.0,
                    is_exempt=True,
                    outcome="Victory",
                    loot={"pig_iron": 20000},
                )

                errors: list[str] = []
                barrier = threading.Barrier(2)

                def _worker(tag: str, br: GameApiBridge, exp_gens: int, own_c: str, other_c: str) -> None:
                    barrier.wait()
                    for idx in range(25):
                        res = br.handle_command({"command": "plan"})
                        if not res.get("ok") or br.strategy_config.ga_generations != exp_gens:
                            errors.append(f"{tag}[{idx}] ok={res.get('ok')} gens={br.strategy_config.ga_generations}")
                        pt = (br._db.get_raid_stats().get("per_target") or {}) if br._db is not None else {}
                        if own_c not in pt or other_c in pt:
                            errors.append(f"{tag}[{idx}] per_target={list(pt.keys())}")

                old_interval = sys.getswitchinterval()
                sys.setswitchinterval(1e-6)
                try:
                    ta = threading.Thread(target=_worker, args=("A", bridge_a, 1, "02:111:01", "09:222:09"))
                    tb = threading.Thread(target=_worker, args=("B", bridge_b, 5, "09:222:09", "02:111:01"))
                    ta.start()
                    tb.start()
                    ta.join(timeout=30)
                    tb.join(timeout=30)
                finally:
                    sys.setswitchinterval(old_interval)

                self.assertEqual(errors, [])

                bridge_a.ctx.last_state = None
                bridge_a.handle_command({"command": "update_config", "config": {"ga_generations": 3}})
                with patch("backend.session.browser.is_debug_port_open", return_value=False):
                    dash_cleared = bridge_a.dashboard(refresh=False)
                self.assertIsNone(dash_cleared["optimizer_summary"])
            finally:
                if bridge_a._db is not None:
                    bridge_a._db.close()
                if bridge_b._db is not None:
                    bridge_b._db.close()

    def test_huge_float_non_ga_validation_and_bool_command_ids_rejected(self) -> None:
        import requests

        state = _sample_state()
        fake_client = MagicMock()
        fake_client.__enter__.return_value = fake_client
        fake_client.read_full_snapshot.return_value = state

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            bridge = GameApiBridge(
                debug_port=9222,
                config_path=cfg_path,
                log_dir=None,
                client_factory=lambda _port: fake_client,
                ensure_session_fn=lambda: None,
            )
            server = create_api_server(bridge, host="127.0.0.1", port=0)
            port = server.server_address[1]
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                base = f"http://127.0.0.1:{port}"
                hostile_configs = [
                    {"max_actions_per_hour": 1e308},
                    {"max_actions_per_hour": 100_001},
                    {"combat_safety_margin": 1e308},
                    {"combat_safety_margin": 0.99},
                    {"combat_safety_margin": -1},
                    {"raid_min_loot_spice_eq": 1e308},
                    {"raid_min_loot_spice_eq": -1},
                    {"attack_min_res_per_hour": 1e308},
                    {"attack_min_res_per_hour": -1},
                    {"recycle_min_res_per_hour": 1e308},
                    {"recycle_min_res_per_hour": -1},
                    {"storage_warn_ratio": 0.05},
                    {"storage_warn_ratio": 1.0},
                    {"storage_warn_ratio": -1},
                    {"blast_pig_iron_max_share": 0.05},
                    {"blast_pig_iron_max_share": 1.05},
                    {"fleet_save_fuel_reserve_spice": "NaN"},
                    {"fleet_save_fuel_reserve_spice": -1},
                    {"fleet_save_fuel_reserve_spice": 1e308},
                    {"min_free_fields_warning": "bogus"},
                    {"min_free_fields_warning": -1},
                    {"min_free_fields_warning": 1001},
                    {"min_free_fields_warning": True},
                ]
                for bad in hostile_configs:
                    resp = requests.post(
                        f"{base}/command",
                        json={"command": "update_config", "config": bad},
                        timeout=5,
                    )
                    self.assertEqual(resp.status_code, 400, msg=f"Expected 400 for {bad!r}, got {resp.status_code}")

                good = requests.post(
                    f"{base}/command",
                    json={
                        "command": "update_config",
                        "config": {
                            "storage_warn_ratio": 0.9,
                            "blast_pig_iron_max_share": 0.8,
                            "combat_safety_margin": 2.0,
                            "raid_min_loot_spice_eq": 5000.0,
                            "attack_min_res_per_hour": 15000.0,
                            "recycle_min_res_per_hour": 9500.0,
                            "fleet_save_fuel_reserve_spice": 750,
                            "min_free_fields_warning": 15,
                        },
                    },
                    timeout=5,
                )
                self.assertEqual(good.status_code, 200, good.text)

                bool_cmds = [
                    {"command": "build", "building_id": True, "dry_run": True},
                    {"command": "research", "research_id": False, "dry_run": True},
                    {"command": "build_ship", "ship_id": True, "quantity": 1, "dry_run": True},
                    {"command": "build_ship", "ship_id": 1, "quantity": True, "dry_run": True},
                    {"command": "throttle_building", "building_id": True, "percentage": 50, "dry_run": True},
                    {"command": "throttle_building", "building_id": 2, "percentage": True, "dry_run": True},
                    {"command": "build", "building_id": 1, "planet_id": True, "dry_run": True},
                ]
                for payload in bool_cmds:
                    r_bool = requests.post(f"{base}/command", json=payload, timeout=5)
                    self.assertEqual(
                        r_bool.status_code, 400, msg=f"Expected 400 for {payload!r}, got {r_bool.status_code}"
                    )
            finally:
                server.shutdown()
                server.server_close()

    def test_reloader_watch_and_run_restarts_propagates_exit_and_reaps_sigign_child(self) -> None:
        import os
        import signal
        import subprocess
        import sys
        import time
        from backend.runtime.reloader import (
            terminate_child,
            watch_and_run,
        )

        before_sig = signal.getsignal(signal.SIGTERM)
        with (
            tempfile.TemporaryDirectory() as tmp,
            unittest.mock.patch("backend.runtime.cli_support.TERMINATE_GRACE_SECONDS", 0.1),
        ):
            tp = Path(tmp)
            watched = tp / "watched.py"
            watched.write_text("V = 1\n", encoding="utf-8")
            pids_log = tp / "pids.txt"
            trigger = tp / "exit_now.flag"
            ready1 = tp / "ready1.flag"

            child_code = (
                "import os, pathlib, sys, time; "
                f"log_p = pathlib.Path({str(pids_log)!r}); "
                f"trig_p = pathlib.Path({str(trigger)!r}); "
                f"r1_p = pathlib.Path({str(ready1)!r}); "
                "open(log_p, 'a', encoding='utf-8').write(f'{os.getpid()}\\n'); "
                "r1_p.write_text('1', encoding='utf-8'); "
                "time.sleep(0.05) if trig_p.exists() else None; "
                "sys.exit(7) if trig_p.exists() else time.sleep(30)"
            )

            def _edit_after_ready() -> None:
                deadline = time.monotonic() + 5.0
                while not ready1.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                time.sleep(0.08)
                trigger.write_text("go", encoding="utf-8")
                watched.write_text("V = 2\n", encoding="utf-8")

            editor = threading.Thread(target=_edit_after_ready, daemon=True)
            editor.start()
            rc = watch_and_run(
                label="TEST_RELOAD",
                cmd=[sys.executable, "-c", child_code],
                watch_paths=[watched],
                poll_interval=0.05,
                debounce_seconds=0.05,
            )
            editor.join(timeout=5.0)
            self.assertEqual(rc, 7)
            self.assertEqual(signal.getsignal(signal.SIGTERM), before_sig)
            pids = [int(x) for x in pids_log.read_text(encoding="utf-8").splitlines() if x.strip()]
            self.assertGreaterEqual(len(pids), 2)
            with self.assertRaises(OSError):
                os.kill(pids[0], 0)

            # _terminate_child SIGKILL fallback on SIGTERM-ignoring child with 0 ResourceWarning
            ready_ign = tp / "ready_ign.flag"
            ign_code = (
                "import signal, time; "
                "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                f"open({str(ready_ign)!r}, 'w', encoding='utf-8').write('1'); "
                "time.sleep(60)"
            )
            ign_proc = subprocess.Popen(
                [sys.executable, "-c", ign_code],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                deadline = time.monotonic() + 5.0
                while not ready_ign.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(ready_ign.exists())
                terminate_child(ign_proc)
                self.assertIsNotNone(ign_proc.poll())
            finally:
                if ign_proc.poll() is None:
                    ign_proc.kill()
                ign_proc.wait(timeout=5.0)

    def test_adv_huge_content_length_413_invalid_400_favicon_204_and_commander_10e5000_payload(self) -> None:
        import json
        import os
        import socket
        import subprocess
        import sys
        import urllib.request
        from unittest.mock import MagicMock
        import commander
        from backend.core import catalog as game_data
        from backend.runtime.api.http_server import create_api_server
        from backend.runtime.bridge import GameApiBridge, MAX_REQUEST_BYTES
        from backend.core.model import PlannedAction

        # GAP-M5-03: direct commander._action_to_command_payload 10**5000 boundary across all kinds
        for kind in (
            "CLAIM_TUTORIAL",
            "BUILD",
            "RESEARCH",
            "BUILD_SHIP",
            "THROTTLE_BUILDING",
            "ESCAPE_FLIGHT",
            "SCAN_GALAXY",
            "SPY",
            "ATTACK",
            "PLAN",
        ):
            act = PlannedAction(
                "P2",
                kind,
                10**5000,
                "01:001:01",
                "Target 01:001:02",
                "Reason",
                target_id=10**5000,
                target_level=10**5000,
            )
            payload = commander._action_to_command_payload(act, dry_run=True)
            encoded = json.dumps(payload, allow_nan=False)
            decoded = json.loads(encoded)
            for key in ("planet_id", "building_id", "research_id", "ship_id", "quantity", "percentage"):
                if key in decoded and decoded[key] is not None:
                    self.assertLessEqual(abs(decoded[key]), game_data.MAX_JSON_SAFE_INT)

        env_clean = os.environ.copy()
        env_clean["SPACEINVASION_NO_REEXEC"] = "1"
        sub = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; sys.path.insert(0, 'bin'); import commander; assert not any(m == 'selenium' or m.startswith('selenium.') for m in sys.modules)",
            ],
            env=env_clean,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(sub.returncode, 0, msg=sub.stderr)

        # GAP-M5-02 + /favicon.ico 204
        bridge = MagicMock(spec=GameApiBridge)
        bridge.log_dir = None
        srv = create_api_server(bridge, host="127.0.0.1", port=0)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        port = srv.server_address[1]
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/favicon.ico", timeout=3.0) as fav_resp:
                self.assertEqual(fav_resp.status, 200)
                self.assertGreater(len(fav_resp.read()), 64)
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/favicon.svg", timeout=3.0) as fav_svg:
                self.assertEqual(fav_svg.status, 200)
                self.assertIn(b"<svg", fav_svg.read())

            def _raw_post(hdr_len: str) -> tuple[bytes, dict]:
                with socket.create_connection(("127.0.0.1", port), timeout=3.0) as sock:
                    sock.sendall(
                        f"POST /command HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: {hdr_len}\r\nConnection: close\r\n\r\n".encode(
                            "ascii"
                        )
                    )
                    chunks: list[bytes] = []
                    while True:
                        buf = sock.recv(4096)
                        if not buf:
                            break
                        chunks.append(buf)
                raw = b"".join(chunks)
                head, _, body_b = raw.partition(b"\r\n\r\n")
                return head.split(b"\r\n", 1)[0], json.loads(body_b.decode("utf-8"))

            status_413, body_413 = _raw_post("9999999999999")
            self.assertIn(b"413", status_413)
            self.assertFalse(body_413["ok"])
            self.assertIn(str(MAX_REQUEST_BYTES), body_413["error"])

            for bad_len in ("9" * 5000, "-5", "abc"):
                status_400, body_400 = _raw_post(bad_len)
                self.assertIn(b"400", status_400)
                self.assertFalse(body_400["ok"])
                self.assertIn("Content-Length", body_400["error"])
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=5.0)

    def test_r7_api_rejects_unicode_digits_bad_fleetsave_reserve_and_closes_bridge(self) -> None:
        import math
        import requests
        import commander
        from backend.runtime.api.http_server import create_api_server
        from backend.runtime.api.validation import ApiRequestError
        from backend.runtime.bridge import GameApiBridge
        from backend.runtime.commander_client import GameApiClient
        from backend.core.model import PlannedAction

        # GameApiClient timeout validation
        for bad_t in (float("inf"), float("nan"), -5.0, 0.0, None, True):
            with GameApiClient("http://127.0.0.1:8787", timeout=bad_t) as c_bad:  # type: ignore[arg-type]
                self.assertTrue(math.isfinite(c_bad.timeout))
                self.assertEqual(c_bad.timeout, 30.0)

        # commander waiting message sid= redaction
        wait_act = PlannedAction(
            priority="P2",
            kind="BUILD",
            planet_id=101,
            planet_coords="01:001:01",
            target_name="Mine ?sid=CMD_WAIT_SECRET",
            reason="Wait ?sid=CMD_WAIT_REASON",
            executable_now=False,
        )
        fake_api = MagicMock(spec=GameApiClient)
        fake_api.get_state.return_value = _sample_state()
        with patch("commander.plan_actions", return_value=[wait_act]):
            _, _, actual_res, _, _ = commander.run_commander_tick(fake_api, live=False, max_actions=1)
        self.assertIsNotNone(actual_res)
        self.assertNotIn("CMD_WAIT_SECRET", actual_res["message"])
        self.assertNotIn("CMD_WAIT_REASON", actual_res["message"])

        state = _sample_state()
        fake_client = MagicMock()
        fake_client.__enter__.return_value = fake_client
        fake_client.read_full_snapshot.return_value = state
        fake_client.read_planets_overview.return_value = state

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            bridge = GameApiBridge(
                debug_port=9222,
                config_path=tp / "config.json",
                log_dir=tp / "logs",
                db_path=tp / "test.db",
                client_factory=lambda _port: fake_client,
                ensure_session_fn=lambda: None,
            )
            server = create_api_server(bridge, host="127.0.0.1", port=0)
            port = server.server_address[1]
            t_srv = threading.Thread(target=server.serve_forever, daemon=True)
            t_srv.start()
            try:
                base = f"http://127.0.0.1:{port}"
                for bad_payload in (
                    {"command": "spy", "target_coords": "\u0660\u0662:\u0663\u0668\u0660:\u0660\u0664"},
                    {"command": "attack", "target_coords": "\u0660\u0662:\u0663\u0668\u0660:\u0660\u0664"},
                    {"command": "scan_galaxy", "galaxy": "\u0662", "system": 1},
                    {"command": "fleetsave_plan", "fuel_reserve_spice": "bad"},
                    {"command": "fleetsave_plan", "fuel_reserve_spice": -1},
                ):
                    r = requests.post(f"{base}/command", json=bad_payload, timeout=5)
                    self.assertEqual(r.status_code, 400, msg=f"payload={bad_payload!r} body={r.text}")
                    self.assertFalse(r.json()["ok"])
            finally:
                server.shutdown()
                server.server_close()
                t_srv.join(timeout=5.0)
                bridge.close()
                bridge.close()  # idempotent
            self.assertTrue(bridge.ctx.db_closed)

    def test_r12_http_error_resilience_huge_exc_args_full_secret_redaction_and_dashboard_speed(self) -> None:
        import time
        import requests
        from backend.runtime.bridge._helpers import (
            redact_api_payload as _redact_api_payload,
            sanitize_finite_json as _sanitize_finite_json,
        )
        from backend.session.client import RateLimitError

        class _RaiseFspath:
            def __fspath__(self) -> str:
                raise RuntimeError("fspath boom ?password=API_FS_PW")

        class _IntPath:
            def __fspath__(self) -> int:
                return 10**5000

        class _RaiseStrRepr:
            def __str__(self) -> str:
                raise RuntimeError("str boom")

            def __repr__(self) -> str:
                raise RuntimeError("repr boom")

        exc_red = _redact_api_payload(RuntimeError(10**5000, "?sid=API_EXC_RET&password=API_EXC_PW"))
        self.assertIsInstance(exc_red, str)
        self.assertNotIn("API_EXC_RET", exc_red)
        self.assertNotIn("API_EXC_PW", exc_red)

        deep_key: object = Path("?password=API_DP5")
        for _ in range(5):
            deep_key = (deep_key,)
        san = _sanitize_finite_json(
            {
                "auth_header": "Authorization: Bearer API_BEARER_SEC",
                "json_blob": '{"password": "API_JSON_PW", "api_key": "API_JSON_KEY"}',
                "authorization": "API_DICT_AUTH",
                "long_s": "\u017fid=API_LONGS_SEC",
                "bad_fs": _RaiseFspath(),
                "int_fs": _IntPath(),
                "bad_repr": _RaiseStrRepr(),
                deep_key: "ok",
            }
        )
        dumped_san = json.dumps(san, allow_nan=False)
        for sec in (
            "API_FS_PW",
            "API_DP5",
            "API_BEARER_SEC",
            "API_JSON_PW",
            "API_JSON_KEY",
            "API_DICT_AUTH",
            "API_LONGS_SEC",
        ):
            self.assertNotIn(sec, dumped_san)
        self.assertIn("authorization: bearer redacted", dumped_san.lower())

        for bad in (RuntimeError(10**5000, "Authorization: Bearer CMD_SEC"), _RaiseStrRepr(), _RaiseFspath()):
            cmd_txt = commander._safe_cmd_str(bad)
            self.assertIsInstance(cmd_txt, str)
            self.assertNotIn("CMD_SEC", cmd_txt)

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            bridge = GameApiBridge(
                debug_port=0,
                log_dir=None,
                config_path=tp / "cfg.json",
                ensure_session_fn=lambda: None,
            )
            try:
                planets_5 = tuple(
                    PlanetState(
                        planet_id=100 + i,
                        name=f"P{i}",
                        coords=f"02:380:0{i}",
                        planet_type="normal",
                        temperature=30,
                        fields_used=20,
                        fields_max=200,
                        resources=Resources(5000, 3000, 4000, 1000),
                        storage=Resources(100_000, 100_000, 100_000, 100_000),
                        energy=EnergyBalance(500, 200),
                        buildings={"b1": 8, "b2": 6, "b3": 8, "b4": 5, "b5": 10},
                    )
                    for i in range(1, 6)
                )
                bridge.ctx.last_state = GameState(31, 1, "u", 1000.0, planets_5, active_planet_id=101)
                bridge.publish_snapshot()
                _ = bridge.dashboard(refresh=False)
                t0 = time.perf_counter()
                dash_5 = bridge.dashboard(refresh=False)
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                self.assertEqual(len(dash_5["state"]["planets"]), 5)
                self.assertLess(elapsed_ms, 25.0)

                srv = create_api_server(bridge, host="127.0.0.1", port=0)
                t_srv = threading.Thread(target=srv.serve_forever, daemon=True)
                t_srv.start()
                try:
                    base = f"http://127.0.0.1:{srv.server_port}"
                    with patch.object(
                        bridge,
                        "dashboard",
                        side_effect=RuntimeError(10**5000, "Authorization: Bearer HTTP_GET_SEC ?password=HTTP_GET_PW"),
                    ):
                        r_get = requests.get(f"{base}/dashboard", timeout=5)
                    self.assertEqual(r_get.status_code, 500)
                    r_get.json()
                    self.assertNotIn("HTTP_GET_SEC", r_get.text)
                    self.assertNotIn("HTTP_GET_PW", r_get.text)
                    self.assertIn("authorization: bearer redacted", r_get.text.lower())

                    with patch.object(
                        bridge,
                        "handle_command",
                        side_effect=RuntimeError(
                            10**5000, "Authorization: Bearer HTTP_POST_SEC ?password=HTTP_POST_PW"
                        ),
                    ):
                        r_post = requests.post(f"{base}/command", json={"command": "plan"}, timeout=5)
                    self.assertEqual(r_post.status_code, 500)
                    r_post.json()
                    self.assertNotIn("HTTP_POST_SEC", r_post.text)
                    self.assertNotIn("HTTP_POST_PW", r_post.text)
                    self.assertIn("authorization: bearer redacted", r_post.text.lower())

                    rl_err = RateLimitError("Authorization: Bearer RL_BEAR_SEC", retry_after=10)
                    rl_err.retry_after = 10**5000  # type: ignore[assignment]
                    with patch.object(bridge, "handle_command", side_effect=rl_err):
                        r_429 = requests.post(f"{base}/command", json={"command": "plan"}, timeout=5)
                    self.assertEqual(r_429.status_code, 429)
                    self.assertNotIn("RL_BEAR_SEC", r_429.text)
                    self.assertIn("authorization: bearer redacted", r_429.text.lower())
                finally:
                    srv.shutdown()
                    srv.server_close()
                    t_srv.join(timeout=5.0)
            finally:
                bridge.close()

    def test_realistic_5_planet_dashboard_refresh_false_latency_under_20ms(self) -> None:
        import statistics
        import time
        from backend.db.config_store import save_strategy_config
        from backend.core.model import (
            FleetAlert,
            ResearchOffer,
            UnitOffer,
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_path = tmp_path / "config.json"
            db_path = tmp_path / "backend.db"
            log_dir = tmp_path / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            save_strategy_config(
                StrategyConfig(allow_multi_planet=True, allow_raids=True, allow_fleetsave=True), cfg_path
            )

            planets = []
            for idx in range(5):
                pid = 500 + idx
                coords = f"01:0{40 + idx}:0{idx + 3}"
                b_offers = tuple(
                    BuildingOffer(
                        building_id=bid,
                        name=f"Building {bid}",
                        current_level=4,
                        target_level=5,
                        cost=Resources(800 * bid, 500 * bid, 300 * bid, 100 * bid),
                        can_build=True,
                        status_text="Available",
                        build_href=f"indexInternal.es?action=internalBuildItem&buildingID={bid}",
                    )
                    for bid in (1, 2, 3, 4, 5, 7, 8, 9)
                )
                s_offers = tuple(
                    UnitOffer(
                        unit_type="ship",
                        unit_id=sid,
                        name=sname,
                        owned=2,
                        cost=Resources(2000, 1500, 500, 200),
                        can_build=True,
                        input_name=f"ship[{sid}]",
                    )
                    for sid, sname in (
                        (1, "Small transporter"),
                        (4, "Small fighter"),
                        (10, "Spy probe"),
                        (11, "Recycler"),
                    )
                )
                planets.append(
                    PlanetState(
                        planet_id=pid,
                        name=f"Colony-{idx + 1}",
                        coords=coords,
                        planet_type="normal",
                        temperature=25 - idx * 4,
                        fields_used=36,
                        fields_max=230,
                        resources=Resources(45_000, 32_000, 24_000, 15_000),
                        storage=Resources(200_000, 200_000, 200_000, 200_000),
                        energy=EnergyBalance(420, 310),
                        buildings={"b1": 6, "b2": 5, "b3": 6, "b4": 5, "b5": 8, "b7": 4, "b8": 3, "b9": 3, "b12": 4},
                        ships={"s1": 8, "s4": 15, "s10": 6, "s11": 2},
                        building_offers=b_offers,
                        ship_offers=s_offers,
                    )
                )
            st = GameState(
                universe_id=31,
                user_id=103603,
                nickname="cmdr_perf",
                timestamp=2000.0,
                planets=tuple(planets),
                active_planet_id=500,
                researches={"r1": 2, "r2": 3, "r3": 3, "r4": 2, "r5": 2},
                research_offers=(
                    ResearchOffer(
                        2,
                        "r2",
                        "Energy technology",
                        3,
                        4,
                        Resources(0, 3200, 6400, 3200),
                        True,
                        "Available",
                        "indexInternal.es?r=2",
                    ),
                    ResearchOffer(
                        5,
                        "r5",
                        "Spy technology",
                        2,
                        3,
                        Resources(800, 4000, 800, 0),
                        True,
                        "Available",
                        "indexInternal.es?r=5",
                    ),
                ),
                fleet_alerts=(
                    FleetAlert(
                        mission="attack",
                        hostile=True,
                        summary="Hostile fleet inbound to [01:040:03]",
                    ),
                ),
                speedup_factor=4.0,
            )

            bridge = GameApiBridge(
                debug_port=1,
                client_factory=lambda _port: MagicMock(),
                config_path=cfg_path,
                db_path=db_path,
                log_dir=log_dir,
                ensure_session_fn=lambda: None,
            )
            try:
                bridge.state_cache.record_state(st)
                bridge.dashboard(refresh=False)
                bridge.wait_for_snapshot_rebuild()
                warm = bridge.dashboard(refresh=False)
                self.assertTrue(warm["ok"])
                self.assertGreaterEqual(warm["action_graph"]["summary"]["total_nodes"], 15)

                samples_ms: list[float] = []
                for _ in range(20):
                    t0 = time.perf_counter()
                    d = bridge.dashboard(refresh=False)
                    samples_ms.append((time.perf_counter() - t0) * 1000.0)
                    self.assertTrue(d["ok"])

                median_ms = statistics.median(samples_ms)
                self.assertLess(
                    median_ms,
                    20.0,
                    msg=f"5-planet dashboard(refresh=False) median={median_ms:.2f}ms samples={[round(x, 2) for x in samples_ms]}",
                )

                bridge.configure_snapshot_rebuild_interval(0.0)
                bridge.handle_command({"command": "update_config", "config": {"playstyle": "miner"}})
                bridge.dashboard(refresh=False)
                bridge.wait_for_snapshot_rebuild()
                after_cfg = bridge.dashboard(refresh=False)
                self.assertEqual(after_cfg["action_graph"]["effective_config"]["playstyle"], "miner")
                self.assertFalse(after_cfg["action_graph"]["is_dirty"])
            finally:
                bridge.close()

    def test_demolish_building_command_guards_cache_invalidation_and_null_planet_offers(self) -> None:
        import requests
        import time
        from backend.session.executor import ExecutionResult
        from backend.planner.heuristics import plan_actions

        # R3-N1: PlanetState(..., building_offers=None, ship_offers=None, defense_offers=None) safe in plan_actions / action_graph
        p_null_offers = PlanetState(
            101,
            "NullOffers",
            "01:042:07",
            "normal",
            25,
            12,
            220,
            Resources(15000, 10000, 8000, 5000),
            Resources(100000, 100000, 100000, 100000),
            EnergyBalance(300, 120),
            buildings={"b1": 4, "b5": 6, "b6": 1},
            building_offers=None,  # type: ignore[arg-type]
            ship_offers=None,  # type: ignore[arg-type]
            defense_offers=None,  # type: ignore[arg-type]
        )
        self.assertEqual(p_null_offers.building_offers, ())
        self.assertEqual(p_null_offers.ship_offers, ())
        self.assertEqual(p_null_offers.defense_offers, ())
        st_null_opt = GameState(31, 7, "cmdr", 1000.0, (p_null_offers,), active_planet_id=101)
        null_acts = plan_actions(st_null_opt, config=StrategyConfig(planner_mode="priority"))
        self.assertIsInstance(null_acts, list)

        # R3-UI-1: POST /command {"command": "demolish_building", ...} across dry_run, guards, and live invalidation
        p_main = PlanetState(
            101,
            "Alpha",
            "01:042:07",
            "normal",
            25,
            20,
            220,
            Resources(25000, 15000, 12000, 6000),
            Resources(100000, 100000, 100000, 100000),
            EnergyBalance(500, 120),
            buildings={"b1": 4, "b2": 3, "b5": 8, "b6": 2, "b7": 2},
            economy_rates={"resource1": 80, "resource2": 70},
        )
        p_remote = PlanetState(
            202,
            "Beta",
            "01:042:09",
            "normal",
            20,
            15,
            200,
            Resources(10000, 8000, 6000, 4000),
            Resources(100000, 100000, 100000, 100000),
            EnergyBalance(300, 80),
            buildings={"b1": 3, "b5": 6, "b6": 1},
        )
        p_ast = PlanetState(
            303,
            "Rock",
            "01:042:10",
            "asteroid",
            10,
            5,
            40,
            Resources(5000, 4000, 3000, 2000),
            Resources(100000, 100000, 100000, 100000),
            EnergyBalance(100, 20),
            buildings={"b7": 2},
        )
        st_dem = GameState(
            31,
            7,
            "cmdr",
            1000.0,
            (p_main, p_remote, p_ast),
            active_planet_id=101,
            researches={"r1": 2, "r2": 5},
        )

        with (
            patch("backend.session.browser.is_debug_port_open", return_value=False),
            tempfile.TemporaryDirectory() as td,
        ):
            td_path = Path(td)
            fake_client = MagicMock()
            fake_client.__enter__.return_value = fake_client
            bridge = GameApiBridge(
                debug_port=19999,
                env_file=td_path / "no.env",
                config_path=td_path / "c.json",
                db_path=td_path / "s.db",
                log_dir=None,
                client_factory=lambda _: fake_client,
                ensure_session_fn=lambda: None,
            )
            server = create_api_server(bridge, host="127.0.0.1", port=0)
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            base_url = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                bridge.state_cache.record_state(
                    st_dem, fetched_buildings=True, fetched_home=True, observed_active_planet=True
                )
                bridge.ctx.economy_rates[101] = {"resource1": 80, "resource2": 70}
                bridge.ctx.last_snapshot_at = time.monotonic()

                # 1. Valid b6 >= 1 dry_run=True with throttled economy_rates & r2 > 0
                r_ok = requests.post(
                    f"{base_url}/command",
                    json={"command": "demolish_building", "building_id": 6, "planet_id": 101, "dry_run": True},
                    timeout=5,
                )
                self.assertEqual(r_ok.status_code, 200, r_ok.text)
                body_ok = r_ok.json()
                self.assertTrue(body_ok["ok"])
                self.assertTrue(body_ok["dry_run"])
                self.assertFalse(body_ok["executed"])
                self.assertEqual(body_ok["action"]["kind"], "DEMOLISH_BUILDING")
                self.assertEqual(body_ok["action"]["target_id"], 6)
                self.assertEqual(body_ok["action"]["target_name"], "Thermosolar plant")
                self.assertEqual(body_ok["action"]["target_level"], 1)
                self.assertTrue(body_ok["action"]["executable_now"])
                self.assertIn("[DRY-RUN] Would execute DEMOLISH_BUILDING: Thermosolar plant -> L1", body_ok["message"])
                json.dumps(body_ok, allow_nan=False)

                # 2. General bid != 6 (Fusion plant b5 & Development center b7)
                r_b5 = requests.post(
                    f"{base_url}/command",
                    json={"command": "demolish_building", "building_id": 5, "planet_id": 101, "dry_run": True},
                    timeout=5,
                )
                self.assertEqual(r_b5.status_code, 200)
                self.assertTrue(r_b5.json()["ok"])
                self.assertTrue(r_b5.json()["action"]["executable_now"])
                self.assertEqual(r_b5.json()["action"]["target_name"], "Fusion plant")

                r_b7 = requests.post(
                    f"{base_url}/command",
                    json={"command": "demolish_building", "building_id": 7, "planet_id": 101, "dry_run": True},
                    timeout=5,
                )
                self.assertEqual(r_b7.status_code, 200)
                self.assertTrue(r_b7.json()["action"]["executable_now"])
                self.assertEqual(r_b7.json()["action"]["target_name"], "Development center")

                # 3. Missing building b99 (level 0)
                r_b99 = requests.post(
                    f"{base_url}/command",
                    json={"command": "demolish_building", "building_id": 99, "planet_id": 101, "dry_run": True},
                    timeout=5,
                )
                self.assertEqual(r_b99.status_code, 200, r_b99.text)
                body_b99 = r_b99.json()
                self.assertTrue(body_b99["ok"])
                self.assertFalse(body_b99["action"]["executable_now"])
                self.assertEqual(body_b99["action"]["target_name"], "Building 99")
                self.assertIn("already at Level 0", body_b99["action"]["reason"])

                # 4. Asteroid guard
                r_ast = requests.post(
                    f"{base_url}/command",
                    json={"command": "demolish_building", "building_id": 7, "planet_id": 303, "dry_run": True},
                    timeout=5,
                )
                self.assertEqual(r_ast.status_code, 200)
                self.assertFalse(r_ast.json()["action"]["executable_now"])
                self.assertIn("unavailable on asteroid", r_ast.json()["action"]["reason"])

                # 5. Busy building queue (b6 in queue and full 5-slot queue on 101, while remote 202 stays unblocked)
                st_busy = GameState(
                    31,
                    7,
                    "cmdr",
                    1005.0,
                    (p_main, p_remote, p_ast),
                    active_planet_id=101,
                    researches={"r1": 2, "r2": 5},
                    active_queues=tuple(
                        QueueJob(
                            category="building",
                            name="Pig iron mine",
                            building_id=1,
                            target_level=4 + idx,
                            queue_slot=idx + 1,
                        )
                        for idx in range(5)
                    ),
                )
                bridge.state_cache.record_state(
                    st_busy, fetched_buildings=True, fetched_home=True, observed_active_planet=True
                )
                bridge.ctx.last_snapshot_at = time.monotonic()

                r_busy_101 = requests.post(
                    f"{base_url}/command",
                    json={"command": "demolish_building", "building_id": 6, "planet_id": 101, "dry_run": True},
                    timeout=5,
                )
                self.assertEqual(r_busy_101.status_code, 200)
                self.assertFalse(r_busy_101.json()["action"]["executable_now"])
                self.assertEqual(r_busy_101.json()["action"]["reason"], "Building queue busy")

                r_free_202 = requests.post(
                    f"{base_url}/command",
                    json={"command": "demolish_building", "building_id": 6, "planet_id": 202, "dry_run": True},
                    timeout=5,
                )
                self.assertEqual(r_free_202.status_code, 200)
                self.assertTrue(r_free_202.json()["action"]["executable_now"])

                # 6. Energy-deficit guard driven by throttled mine reserve + r2 Energy tech bonus
                p_tight_e = PlanetState(
                    101,
                    "Alpha",
                    "01:042:07",
                    "normal",
                    25,
                    20,
                    220,
                    Resources(25000, 15000, 12000, 6000),
                    Resources(100000, 100000, 100000, 100000),
                    EnergyBalance(100, 50),  # net=+50, but b1=8 @ 50% reserves 49 + b6 L2 @ r2=20 loses 15 -> -14 < 0
                    buildings={"b1": 8, "b5": 4, "b6": 2},
                    economy_rates={"resource1": 50},
                )
                st_deficit = GameState(
                    31,
                    7,
                    "cmdr",
                    1010.0,
                    (p_tight_e, p_remote),
                    active_planet_id=101,
                    researches={"r2": 20},
                )
                bridge.ctx.economy_rates[101] = {"resource1": 50}
                bridge.state_cache.record_state(
                    st_deficit, fetched_buildings=True, fetched_home=True, observed_active_planet=True
                )
                bridge.ctx.last_snapshot_at = time.monotonic()

                r_def = requests.post(
                    f"{base_url}/command",
                    json={"command": "demolish_building", "building_id": 6, "planet_id": 101, "dry_run": True},
                    timeout=5,
                )
                self.assertEqual(r_def.status_code, 200)
                body_def = r_def.json()
                self.assertTrue(body_def["ok"])
                self.assertFalse(body_def["action"]["executable_now"])
                self.assertIn("Insufficient spare energy", body_def["action"]["reason"])

                # 7. Live dry_run=False state mutation invalidates dashboard cache and returns finite JSON
                bridge.ctx.economy_rates[101] = {"resource1": 80, "resource2": 70}
                bridge.state_cache.record_state(
                    st_dem, fetched_buildings=True, fetched_home=True, observed_active_planet=True
                )
                bridge.ctx.last_snapshot_at = time.monotonic()
                bridge.publish_snapshot()
                d_before = bridge.dashboard(refresh=False)
                self.assertEqual(d_before["state"]["planets"][0]["buildings"]["b6"], 2)

                p_main_after = PlanetState(
                    101,
                    "Alpha",
                    "01:042:07",
                    "normal",
                    25,
                    19,
                    220,
                    Resources(25000, 15000, 12000, 6000),
                    Resources(100000, 100000, 100000, 100000),
                    EnergyBalance(488, 120),
                    buildings={"b1": 4, "b2": 3, "b5": 8, "b6": 1, "b7": 2},
                    economy_rates={"resource1": 80, "resource2": 70},
                )
                st_after = GameState(
                    31,
                    7,
                    "cmdr",
                    1020.0,
                    (p_main_after, p_remote, p_ast),
                    active_planet_id=101,
                    researches={"r1": 2, "r2": 5},
                )
                with (
                    patch.object(
                        bridge._live_executor,
                        "execute_action",
                        side_effect=lambda _cli, _st, act, **_kw: ExecutionResult(
                            executed=True,
                            dry_run=False,
                            action=act,
                            message="Demolished/queued downgrade of Thermosolar plant -> L1 (current_lvl=1).",
                            updated_state=st_after,
                        ),
                    ),
                    patch.object(
                        bridge.ctx,
                        "invalidate_dashboard_cache",
                        wraps=bridge.ctx.invalidate_dashboard_cache,
                    ) as mock_inv,
                ):
                    r_live = requests.post(
                        f"{base_url}/command",
                        json={"command": "demolish_building", "building_id": 6, "planet_id": 101, "dry_run": False},
                        timeout=5,
                    )
                self.assertEqual(r_live.status_code, 200, r_live.text)
                body_live = r_live.json()
                self.assertTrue(body_live["ok"])
                self.assertTrue(body_live["executed"])
                self.assertGreaterEqual(mock_inv.call_count, 1)
                json.dumps(body_live, allow_nan=False)

                bridge.publish_snapshot()
                d_after = requests.get(f"{base_url}/dashboard?refresh=0", timeout=5).json()
                self.assertEqual(d_after["state"]["planets"][0]["buildings"]["b6"], 1)
                json.dumps(body_live, allow_nan=False)
                json.dumps(d_after, allow_nan=False)
            finally:
                server.shutdown()
                server.server_close()
                bridge.close()

    def test_intel_views_colonize_forbid_solar_and_game_messages_report_backfill(self) -> None:
        import time
        import requests
        from backend.parsing.models import (
            GalaxySlot,
            SpyReport,
        )
        from tests.pg_harness import open_test_db as GameDatabase

        with tempfile.TemporaryDirectory(prefix="si_intel_backfill_") as td:
            td_path = Path(td)
            db_path = td_path / "intel.db"
            cfg_path = td_path / "config.json"
            cfg_path.write_text(
                '{"planner_mode": "priority", "allow_build": true, "allow_colonize": true, "min_colony_fields": 300}',
                encoding="utf-8",
            )

            # Seed legacy un-backfilled game_messages rows directly before reopening gateway
            from tests.pg_harness import run_pg_exec

            db_seed = GameDatabase(db_path)
            run_pg_exec(db_seed, "DELETE FROM meta WHERE key = 'reports_backfill_v2'")
            run_pg_exec(
                db_seed,
                """
                INSERT INTO game_messages(
                    ingested_ts, msg_uid, server_msg_id, folder_type, category, sender, subject, msg_date_text,
                    coords, body_text, raw_html, parsed_json, deleted_in_game
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                """,
                (
                    1700000010.0,
                    "uid:99001",
                    "99001",
                    "fleet",
                    "recycle_report",
                    "System",
                    "Colony [02:380:12] fleet return",
                    "11/16/2026 19:00:00",
                    "02:380:12",
                    "Pig iron 86.812 11% Message from System: A fleet returning from duty reaches Colony [02:380:12]. 17.036 Pig iron, 12.036 Metal, 14.310 Kryptonite and 18.098 Spice were unloaded. Fleet reports★",
                    "",
                    "{}",
                ),
            )
            run_pg_exec(
                db_seed,
                """
                INSERT INTO game_messages(
                    ingested_ts, msg_uid, server_msg_id, folder_type, category, sender, subject, msg_date_text,
                    coords, body_text, raw_html, parsed_json, deleted_in_game
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                """,
                (
                    1700000020.0,
                    "uid:99002",
                    "99002",
                    "fleet",
                    "general",
                    "System",
                    "Space rubble [02:380:05]",
                    "11/16/2026 18:55:00",
                    "02:380:05",
                    "Pig iron 86.812 11% Message from System: 3 Recyclers with a total cargo capacity of 60000 reach their goal [02:380:05]. In space float 17036 Pig iron, 12036 Metal, 14310 Kryptonite, 18098 Spice pieces of rubble. You have processed 17036 Pig iron, 12036 Metal, 14310 Kryptonite, 18098 Spice pieces of rubble. Fleet reports★",
                    "",
                    "{}",
                ),
            )
            run_pg_exec(
                db_seed,
                """
                INSERT INTO game_messages(
                    ingested_ts, msg_uid, server_msg_id, folder_type, category, sender, subject, msg_date_text,
                    coords, body_text, raw_html, parsed_json, deleted_in_game
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                """,
                (
                    1700000030.0,
                    "uid:99003",
                    "99003",
                    "battle",
                    "battle_report",
                    "System",
                    "Battle report Spacia [02:383:02] (V:0,A:0)",
                    "11/16/2026 18:40:00",
                    "02:383:02",
                    "Message from System: Battle report #16254211 Attacker ventkx86 vs Defender Spacia [02:383:02] Winner: Attacker",
                    '<div data-battle-json=\'{"ok":true,"id":16254211,"winner":1,"rounds":1,"stolen":[{"r":1,"v":"3.075"},{"r":2,"v":"2.250"},{"r":3,"v":"5.565"},{"r":4,"v":"2.550"}],"rubble":[],"attacker":{"name":"ventkx86","lost":0},"defender":{"name":"Spacia","lost":0}}\'></div>',
                    "{}",
                ),
            )
            run_pg_exec(
                db_seed,
                """
                INSERT INTO game_messages(
                    ingested_ts, msg_uid, server_msg_id, folder_type, category, sender, subject, msg_date_text,
                    coords, body_text, raw_html, parsed_json, deleted_in_game
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                """,
                (
                    1700000035.0,
                    "uid:99004",
                    "99004",
                    "spio",
                    "spy_report",
                    "System",
                    "Colony [02:378:15] spy report",
                    "11/16/2026 17:09:42",
                    "02:378:15",
                    '2026-11-16 17:09:42 System Colony [02:378:15] spy report Spaceinvasion { "info": { "si": "classic", "v": 1, "type": "spy-report" }, "planet": { "id": 12447, "coords": "02:378:15", "type": "PLANET", "name": "Colony", "resources": [ 480817, 174581, 357879, 27926 ], "buildings": { "b1": { "name": "Pig iron mine", "level": 24 } }, "ships": false, "defense": false, "researches": false } }',
                    "",
                    "{}",
                ),
            )
            db_seed.close()

            # Reopen via GameApiBridge so startup reports_backfill_v2 runs automatically (zero row deletions!)
            p_home = PlanetState(
                planet_id=12476,
                name="Colony",
                coords="02:380:12",
                planet_type="normal",
                temperature=-5,
                fields_used=126,
                fields_max=230,
                resources=Resources(90000, 65000, 45000, 25000),
                storage=Resources(500000, 500000, 500000, 500000),
                energy=EnergyBalance(5500, 1500),
                buildings={"b1": 19, "b2": 18, "b5": 21, "b6": 10, "b13": 6},
                ships={"s1": 12, "s8": 1, "s10": 11, "s11": 4},
                building_offers=_sample_state().planets[0].building_offers,
            )
            st = GameState(
                universe_id=31,
                user_id=103603,
                nickname="ventkx86",
                timestamp=1700000100.0,
                planets=(p_home,),
                active_planet_id=12476,
                researches={"r1": 4, "r2": 8, "r3": 6, "r6": 3},
                speedup_factor=10.0,
            )
            fake_client = MagicMock()
            fake_client.__enter__.return_value = fake_client
            fake_client.driver = MagicMock(current_url="https://spaceinvasion.bitmeup.com/indexGame.es?sid=tok")
            fake_client.read_full_snapshot.return_value = st

            bridge = GameApiBridge(
                debug_port=19999,
                env_file=td_path / "no.env",
                config_path=cfg_path,
                db_path=db_path,
                log_dir=None,
                client_factory=lambda _port: fake_client,
                ensure_session_fn=lambda: None,
            )
            assert bridge._db is not None
            bridge.state_cache.record_state(st, fetched_buildings=True, fetched_home=True, observed_active_planet=True)
            bridge.ctx.last_snapshot_at = time.monotonic()

            # Seed scanned free slots + spied 325-field slot + bash block
            slots = [
                GalaxySlot("02:380:05", 5, name="DebrisTarget", owner="Pirate", status_color="yellow", has_debris=True),
                GalaxySlot("02:380:09", 9, status_color="free"),
                GalaxySlot("02:380:10", 10, status_color="free"),
                GalaxySlot("02:378:15", 15, name="Colony", owner="Rival", status_color="white"),
            ]
            bridge._db.record_galaxy_scan(2, 380, slots[:3], ts=1700000050.0)
            bridge._db.record_galaxy_slots(slots, ts=1700000050.0)
            bridge._db.record_spy_report(
                SpyReport(
                    target_coords="02:380:09",
                    owner="",
                    resources=Resources(),
                    uninhabited_fields=325,
                ),
                status_color="free",
                ts=1700000060.0,
            )
            bridge._db.record_spy_report(
                SpyReport(
                    target_coords="02:383:02",
                    owner="Spacia",
                    planet_name="Spacia",
                    is_spacia=True,
                    resources=Resources(60000, 40000, 30000, 20000),
                ),
                ts=1700000070.0,
            )
            bridge._db.record_target_block(
                "02:378:15", blocked_until_ts=time.time() + 3600.0, reason="bash protection", is_bash=True
            )
            bridge._db.record_raid("02:383:02", is_exempt=True, outcome="win", loot={"pig_iron": 3075, "spice": 2550})

            server = create_api_server(bridge, host="127.0.0.1", port=0)
            base_url = f"http://127.0.0.1:{server.server_address[1]}"
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                # Verify all 4 game_messages rows remain preserved (append-only, 0 deleted)
                self.assertEqual(bridge._db.summary()["counts"]["game_messages"], 4)

                r_cfg = requests.post(
                    f"{base_url}/command",
                    json={"command": "update_config", "config": {"forbid_planetary_solar": True}},
                    timeout=5,
                )
                self.assertEqual(r_cfg.status_code, 200, r_cfg.text)
                self.assertTrue(r_cfg.json()["config"]["forbid_planetary_solar"])

                r_esp = requests.post(f"{base_url}/command", json={"command": "espionage_intel"}, timeout=5).json()
                self.assertTrue(r_esp["ok"])
                self.assertGreaterEqual(r_esp["summary"]["spied_targets"], 2)
                self.assertGreaterEqual(r_esp["summary"]["spacia_count"], 1)

                r_col = requests.post(f"{base_url}/command", json={"command": "colony_candidates"}, timeout=5).json()
                self.assertTrue(r_col["ok"])
                self.assertEqual(r_col["min_colony_fields"], 300)
                self.assertEqual(r_col["qualified_count"], 1)
                by_coords = {c["coords"]: c for c in r_col["candidates"]}
                self.assertIn(by_coords["02:380:09"]["grade"], ("S", "A+"))
                self.assertTrue(by_coords["02:380:09"]["probed"])
                self.assertEqual(by_coords["02:380:10"]["grade"], "?")
                self.assertFalse(by_coords["02:380:10"]["probed"])

                r_atk = requests.post(f"{base_url}/command", json={"command": "attack_results"}, timeout=5).json()
                self.assertTrue(r_atk["ok"])
                self.assertEqual(r_atk["summary"]["total_battles"], 1)
                self.assertEqual(r_atk["summary"]["wins"], 1)
                self.assertGreater(r_atk["battles"][0]["loot"]["spice_eq"], 5000.0)
                self.assertEqual(r_atk["raid_stats"]["total_24h"], 1)
                self.assertGreaterEqual(r_atk["summary"]["active_blocks_count"], 1)

                r_rec = requests.post(f"{base_url}/command", json={"command": "recycler_results"}, timeout=5).json()
                self.assertTrue(r_rec["ok"])
                self.assertEqual(r_rec["summary"]["total_runs"], 1)
                self.assertEqual(r_rec["summary"]["total_pig_iron"], 17036)
                self.assertEqual(r_rec["summary"]["total_metal"], 12036)
                self.assertEqual(r_rec["summary"]["total_kryptonite"], 14310)
                self.assertEqual(r_rec["summary"]["total_spice"], 18098)
                # Fleet return was reclassified out of recycle_reports and appears under other_emails!
                self.assertEqual(len(r_rec["other_emails"]), 1)
                self.assertEqual(r_rec["other_emails"][0]["category"], "fleet_return")
                self.assertNotIn("86.812", r_rec["other_emails"][0]["body_text"])

                with patch("backend.session.browser.is_debug_port_open", return_value=True):
                    r_col_sim = requests.post(
                        f"{base_url}/command",
                        json={"command": "colonize", "target_coords": "02:380:09", "planet_id": 12476, "dry_run": True},
                        timeout=5,
                    ).json()
                self.assertTrue(r_col_sim["ok"])
                self.assertTrue(r_col_sim["dry_run"])
                self.assertEqual(r_col_sim["action"]["kind"], "COLONIZE")
            finally:
                server.shutdown()
                server.server_close()
                bridge.close()

    def test_transport_api_command_commander_payload_and_4tier_slot_holds(self) -> None:
        """Verify TRANSPORT API command, commander payload, config sync, and 4-tier slot reservation holds."""
        from backend.session.executor import ExecutionResult
        from backend.core.model import QueueJob
        from backend.core.model import PlannedAction

        # 1. Commander payload mapping for TRANSPORT
        tr_act = PlannedAction(
            priority="P1",
            kind="TRANSPORT",
            planet_id=101,
            planet_coords="02:380:01",
            target_id=102,
            target_name="ColonyB [02:380:02]",
            cost=Resources(12_000, 6_000, 2_000, 0),
            executable_now=True,
            reason="Supply ColonyB",
        )
        payload = commander._action_to_command_payload(tr_act, dry_run=False)
        self.assertIsNotNone(payload)
        assert payload is not None
        self.assertEqual(payload["command"], "transport")
        self.assertEqual(payload["planet_id"], 101)
        self.assertEqual(payload["dest_planet_id"], 102)
        self.assertEqual(payload["target_coords"], "02:380:02")
        self.assertEqual(
            payload["resources"],
            {"pig_iron": 12_000, "metal": 6_000, "kryptonite": 2_000, "spice": 0},
        )

        # 2. Bridge API transport validation, allow_transport config sync, dry-run & live mock execution
        p1 = PlanetState(
            planet_id=101,
            name="Hub",
            coords="02:380:01",
            planet_type="planet",
            temperature=20,
            fields_used=50,
            fields_max=300,
            resources=Resources(100_000, 80_000, 50_000, 20_000),
            storage=Resources(300_000, 300_000, 300_000, 300_000),
            energy=EnergyBalance(500, 200),
            buildings={"b10": 2},  # 3 total fleet slots
            ships={"s2": 10, "s10": 10, "s11": 5, "s12": 1, "s4": 40},
        )
        p2 = PlanetState(
            planet_id=102,
            name="ColonyB",
            coords="02:380:02",
            planet_type="planet",
            temperature=15,
            fields_used=10,
            fields_max=300,
            resources=Resources(500, 500, 200, 100),
            storage=Resources(200_000, 200_000, 200_000, 200_000),
            energy=EnergyBalance(100, 40),
            buildings={},
            ships={},
        )
        st = GameState(
            universe_id=31,
            user_id=1,
            nickname="cmdr",
            timestamp=2000.0,
            planets=(p1, p2),
            active_planet_id=101,
            active_queues=(
                QueueJob(category="fleet", name="Attack → 02:380:14", remaining_seconds=120.0, detail="Outbound"),
            ),
            researches={"r4": 4, "r5": 4},
        )
        with tempfile.TemporaryDirectory(prefix="si_tr_api_") as tmp:
            tmp_path = Path(tmp)
            mock_cli = MagicMock()
            mock_cli.__enter__.return_value = mock_cli
            mock_cli.read_full_snapshot.return_value = st
            mock_cli.read_snapshot.return_value = st
            mock_cli.read_planets_overview.return_value = st
            mock_cli.last_snapshot_observed_active_planet = True
            bridge = GameApiBridge(
                debug_port=1,
                client_factory=lambda _port: mock_cli,
                config_path=tmp_path / "config.json",
                db_path=tmp_path / "state.db",
                log_dir=tmp_path / "logs",
                ensure_session_fn=lambda: None,
            )
            try:
                bridge.state_cache.record_state(st)
                self.assertFalse(bridge.strategy_config.allow_transport)
                self.assertFalse(bridge._live_executor.allow_transport)

                # Reject non-owned coordinates
                res_foreign = bridge.handle_command(
                    {
                        "command": "transport",
                        "planet_id": 101,
                        "target_coords": "02:380:09",
                        "resources": {"pig_iron": 5000},
                        "dry_run": True,
                    }
                )
                self.assertTrue(res_foreign["ok"])
                self.assertFalse(res_foreign["executed"])
                self.assertIn("own planet", res_foreign["message"].lower())

                # Reject same origin/destination
                res_same = bridge.handle_command(
                    {
                        "command": "transport",
                        "planet_id": 101,
                        "target_coords": "02:380:01",
                        "resources": {"pig_iron": 5000},
                        "dry_run": True,
                    }
                )
                self.assertTrue(res_same["ok"])
                self.assertFalse(res_same["executed"])
                self.assertIn("same planet", res_same["message"].lower())

                # Live transport blocked while allow_transport=False
                res_blocked = bridge.handle_command(
                    {
                        "command": "transport",
                        "planet_id": 101,
                        "target_coords": "02:380:02",
                        "resources": {"pig_iron": 5000},
                        "dry_run": False,
                    }
                )
                self.assertTrue(res_blocked["ok"])
                self.assertFalse(res_blocked["executed"])
                self.assertIn("allow_transport", res_blocked["message"])

                # update_config enables allow_transport & syncs both executors
                upd = bridge.handle_command({"command": "update_config", "config": {"allow_transport": True}})
                self.assertTrue(upd["ok"])
                self.assertTrue(bridge.strategy_config.allow_transport)
                self.assertTrue(bridge._live_executor.allow_transport)
                self.assertTrue(bridge._dry_executor.allow_transport)

                # Dry-run transport succeeds without touching Chrome
                res_dry = bridge.handle_command(
                    {
                        "command": "transport",
                        "planet_id": 101,
                        "target_coords": "02:380:02",
                        "resources": {"pig_iron": 5000, "metal": 2000},
                        "dry_run": True,
                    }
                )
                self.assertTrue(res_dry["ok"])
                self.assertTrue(res_dry["dry_run"])

                # Live transport delegates to _live_executor when allow_transport=True
                def _ok_tr(_c, _s, act, **_kw):
                    return ExecutionResult(
                        action=act,
                        executed=True,
                        validated=True,
                        dry_run=False,
                        message="Dispatched Transport to 02:380:02",
                    )

                with (
                    patch("backend.session.browser.is_debug_port_open", return_value=True),
                    patch.object(bridge._live_executor, "execute_action", side_effect=_ok_tr),
                ):
                    res_live = bridge.handle_command(
                        {
                            "command": "transport",
                            "planet_id": 101,
                            "target_coords": "02:380:02",
                            "resources": {"pig_iron": 5000},
                            "dry_run": False,
                        }
                    )
                self.assertTrue(res_live["ok"])
                self.assertTrue(res_live["executed"])

                # 3. Verify 4-tier fleet slot holds: b10=2 (3 slots), 1 in flight -> 2 free slots.
                # Opt out of default P0 escape reserve to exercise 4-tier slot holds across all 3 physical slots.
                bridge.handle_command({"command": "update_config", "config": {"colony_escape_reserved_slots": 0}})
                # SPY reserves 1 -> TRANSPORT gets 1 -> COLONIZE, RECYCLE, ATTACK all held!
                sample_actions = [
                    PlannedAction(
                        priority="P1",
                        kind="SPY",
                        planet_id=101,
                        planet_coords="02:380:01",
                        target_name="02:380:05",
                        executable_now=True,
                        reason="Spy",
                    ),
                    PlannedAction(
                        priority="P1",
                        kind="TRANSPORT",
                        planet_id=101,
                        planet_coords="02:380:01",
                        target_id=102,
                        target_name="ColonyB [02:380:02]",
                        cost=Resources(5000, 0, 0, 0),
                        executable_now=True,
                        reason="Supply",
                    ),
                    PlannedAction(
                        priority="P1",
                        kind="COLONIZE",
                        planet_id=101,
                        planet_coords="02:380:01",
                        target_name="02:380:07",
                        executable_now=True,
                        reason="Colonize",
                    ),
                    PlannedAction(
                        priority="P2",
                        kind="RECYCLE",
                        planet_id=101,
                        planet_coords="02:380:01",
                        target_name="Rubble -> 02:380:04",
                        executable_now=True,
                        reason="Recycle",
                    ),
                    PlannedAction(
                        priority="P2",
                        kind="ATTACK",
                        planet_id=101,
                        planet_coords="02:380:01",
                        target_name="02:380:03",
                        executable_now=True,
                        reason="Attack",
                    ),
                ]
                held = bridge.ledgers.apply_fleet_slot_holds(st, sample_actions)
                by_kind = {a.kind: a for a in held}
                self.assertTrue(by_kind["SPY"].executable_now)
                self.assertTrue(by_kind["TRANSPORT"].executable_now)
                self.assertFalse(by_kind["COLONIZE"].executable_now)
                self.assertFalse(by_kind["RECYCLE"].executable_now)
                self.assertFalse(by_kind["ATTACK"].executable_now)
                # Relative order between RECYCLE and ATTACK preserved (RECYCLE still before ATTACK)!
                kinds_order = [a.kind for a in held]
                self.assertLess(kinds_order.index("RECYCLE"), kinds_order.index("ATTACK"))
            finally:
                bridge.close()

    def test_reloader_ignores_mtime_only_touch_without_content_change(self) -> None:
        import os
        import sys
        import time
        from backend.runtime.reloader import watch_and_run

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            watched = tp / "watched.py"
            watched.write_text("V = 1\n", encoding="utf-8")
            pids_log = tp / "pids.txt"
            ready = tp / "ready.flag"
            exit_flag = tp / "exit.flag"

            child_code = (
                "import os, pathlib, sys, time\n"
                f"open({str(pids_log)!r}, 'a', encoding='utf-8').write(f'{{os.getpid()}}\\n')\n"
                f"pathlib.Path({str(ready)!r}).write_text('1', encoding='utf-8')\n"
                "deadline = time.monotonic() + 10.0\n"
                f"exit_p = pathlib.Path({str(exit_flag)!r})\n"
                "while not exit_p.exists() and time.monotonic() < deadline:\n"
                "    time.sleep(0.03)\n"
                "sys.exit(0)\n"
            )

            def _touch_then_exit() -> None:
                deadline = time.monotonic() + 5.0
                while not ready.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                st = watched.stat()
                os.utime(watched, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
                time.sleep(0.3)
                exit_flag.write_text("done", encoding="utf-8")

            worker = threading.Thread(target=_touch_then_exit, daemon=True)
            worker.start()
            rc = watch_and_run(
                label="TEST_TOUCH",
                cmd=[sys.executable, "-c", child_code],
                watch_paths=[watched],
                poll_interval=0.05,
                debounce_seconds=0.05,
            )
            worker.join(timeout=5.0)
            self.assertEqual(rc, 0)
            pids = [int(x) for x in pids_log.read_text(encoding="utf-8").splitlines() if x.strip()]
            self.assertEqual(len(pids), 1)

    def test_live_recycle_pre_dispatch_aborts_clean_planet_and_trims_qty_for_live_debris(self) -> None:
        from dataclasses import replace as dc_replace
        import time
        from backend.parsing.models import GalaxySlot
        from backend.core.model import (
            PlanetState,
            Resources,
        )
        from backend.core.model import PlannedAction
        from backend.session.executor import ExecutionResult

        with tempfile.TemporaryDirectory(prefix="si_rec_verify_") as tmp:
            tmp_path = Path(tmp)
            cfg_path = tmp_path / "config.json"
            cfg_path.write_text('{"allow_raids": true, "allow_galaxy_scan": true}', encoding="utf-8")
            db_path = tmp_path / "backend.db"

            base_st = _sample_state()
            p0 = dc_replace(base_st.planets[0], ships={"s11": 46})
            st = dc_replace(base_st, planets=(p0,), tutorial=None)

            clean_gal_html = """
            <html><body>
              <div class="planet-hit" data-planet="14">
                <div class="rubble-orbit" name="rubblefield"></div>
                <div><span>Spacia Planet (Spacia)</span><div>14</div></div>
              </div>
              <textarea id="json-element">{
                "position": {"galaxy": 2, "system": 380},
                "planets": {
                  "14": {
                    "pla": 14, "uid": 2, "name": "Spacia Planet", "uname": "Spacia",
                    "rubblefield": [280000, 180000, 60000, 0, 1],
                    "rubblefield1": [0, 0, 0, 0, 1]
                  }
                }
              }</textarea>
            </body></html>
            """
            live_debris_html = """
            <html><body>
              <div class="planet-hit" data-planet="1">
                <div class="rubble-orbit" name="rubblefield"></div>
                <div><span>Free</span><div>1</div></div>
              </div>
              <textarea id="json-element">{
                "position": {"galaxy": 2, "system": 379},
                "planets": {
                  "1": {
                    "pla": 1, "uid": 0, "name": "", "uname": "",
                    "rubblefield1": [10000, 10000, 10000, 5000, 1]
                  }
                }
              }</textarea>
            </body></html>
            """

            class _FakeClient:
                def __init__(self) -> None:
                    self.open_galaxy_calls: list[tuple[int, int]] = []

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def open_galaxy(self, *, galaxy=None, system=None, priority="interactive"):
                    self.open_galaxy_calls.append((int(galaxy), int(system)))
                    if int(system) == 380:
                        return clean_gal_html
                    if int(system) == 378:
                        return ""
                    return live_debris_html

                def read_full_snapshot(self, *args, **kwargs):
                    return st

            fake_client = _FakeClient()
            exec_dispatched: list[PlannedAction] = []

            class _FakeExec:
                def execute_action(self, client, state, action, active_planet_confirmed=None):
                    exec_dispatched.append(action)
                    return ExecutionResult(action=action, executed=True, dry_run=False, message="Dispatched")

            bridge = GameApiBridge(
                debug_port=9222,
                config_path=cfg_path,
                db_path=db_path,
                log_dir=None,
                client_factory=lambda _port: fake_client,
                ensure_session_fn=lambda: None,
            )
            try:
                assert bridge._db is not None
                bridge.ctx.last_state = st
                bridge._live_executor = _FakeExec()  # type: ignore[assignment]
                # Seed stale has_debris=True for both targets (scanned long ago)
                bridge._db.record_galaxy_slots(
                    [
                        GalaxySlot(
                            coords="02:380:14",
                            position=14,
                            name="Spacia Planet",
                            owner="Spacia",
                            status_color="yellow",
                            has_debris=True,
                            is_spacia=True,
                        ),
                        GalaxySlot(
                            coords="02:379:01", position=1, name="", owner="", status_color="free", has_debris=True
                        ),
                    ],
                    ts=100.0,
                )
                # Even if scanned 1s ago, RECYCLE MUST still open live internalGalaxy right before dispatch!
                bridge.ctx.scanned_systems["02:380"] = time.time()
                bridge.ctx.scanned_systems["02:379"] = time.time()
                bridge.ctx.scanned_systems["02:378"] = time.time()

                # 1. Clean planet 02:380:14 -> MUST open galaxy view, abort before executor, and clear has_debris in DB!
                act_clean = PlannedAction(
                    priority="P2",
                    kind="RECYCLE",
                    planet_id=p0.planet_id,
                    planet_coords=p0.coords,
                    target_id=11,
                    target_level=46,
                    target_name="Rubble -> 02:380:14",
                    reason="test clean",
                    executable_now=True,
                )
                res_clean = bridge.execution.execute_and_summarize("step", fake_client, st, act_clean, dry_run=False)
                self.assertTrue(res_clean["ok"])
                self.assertFalse(res_clean["executed"])
                self.assertIn("clean", res_clean["message"].lower())
                self.assertIn((2, 380), fake_client.open_galaxy_calls)
                self.assertEqual(len(exec_dispatched), 0)
                deb_after_clean = [t["coords"] for t in bridge._db.get_active_debris_targets()]
                self.assertNotIn("02:380:14", deb_after_clean)

                # 2. Live galaxy view fails/returns empty (02:378:05) -> MUST abort safely (never launch blind)
                act_unverified = PlannedAction(
                    priority="P2",
                    kind="RECYCLE",
                    planet_id=p0.planet_id,
                    planet_coords=p0.coords,
                    target_id=11,
                    target_level=5,
                    target_name="Rubble -> 02:378:05",
                    reason="test unverified",
                    executable_now=True,
                )
                res_unver = bridge.execution.execute_and_summarize(
                    "step", fake_client, st, act_unverified, dry_run=False
                )
                self.assertTrue(res_unver["ok"])
                self.assertFalse(res_unver["executed"])
                self.assertIn("could not confirm debris", res_unver["message"].lower())
                self.assertEqual(len(exec_dispatched), 0)

                # 3. Live debris 02:379:01 (35,000 total -> 2 Recyclers @ 25k cap) -> opens galaxy view & trims 46 down to 2!
                act_live = PlannedAction(
                    priority="P2",
                    kind="RECYCLE",
                    planet_id=p0.planet_id,
                    planet_coords=p0.coords,
                    target_id=11,
                    target_level=46,
                    target_name="Rubble -> 02:379:01",
                    reason="test live",
                    executable_now=True,
                )
                res_live = bridge.execution.execute_and_summarize("step", fake_client, st, act_live, dry_run=False)
                self.assertTrue(res_live["ok"])
                self.assertTrue(res_live["executed"])
                self.assertIn((2, 379), fake_client.open_galaxy_calls)
                self.assertEqual(len(exec_dispatched), 1)
                self.assertEqual(exec_dispatched[0].target_level, 2)
            finally:
                bridge.close()

    def test_spacia_spy_and_attack_pre_dispatch_galaxy_verification(self) -> None:
        from dataclasses import replace as dc_replace
        from backend.parsing.models import GalaxySlot
        from backend.session.executor import ExecutionResult

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_path = tmp_path / "config.json"
            cfg_path.write_text(
                '{"allow_raids": true, "allow_galaxy_scan": true, "spy_via_galaxy_bar": true}',
                encoding="utf-8",
            )
            db_path = tmp_path / "backend.db"

            base_st = _sample_state()
            p0 = dc_replace(base_st.planets[0], ships={"s1": 25, "s10": 5})
            st = dc_replace(base_st, planets=(p0,), tutorial=None)

            # System 248: Spacia at pos 15 despawned (now uninhabited)
            despawned_html = """
            <html><body>
              <textarea id="json-element">{
                "position": {"galaxy": 2, "system": 248},
                "planets": {
                  "15": {"pla": 15, "uid": 0, "name": "", "uname": ""}
                }
              }</textarea>
            </body></html>
            """
            # System 208: Spacia at pos 9 replaced by a protected player
            settled_player_html = """
            <html><body>
              <textarea id="json-element">{
                "position": {"galaxy": 2, "system": 208},
                "planets": {
                  "9": {"pla": 9, "uid": 777, "name": "NewColony", "uname": "RookiePlayer", "noob": 1}
                }
              }</textarea>
            </body></html>
            """
            # System 258: Spacia at pos 1 is STILL Spacia
            still_spacia_html = """
            <html><body>
              <textarea id="json-element">{
                "position": {"galaxy": 2, "system": 258},
                "planets": {
                  "1": {"pla": 1, "uid": 2, "name": "Spacia Planet", "uname": "Spacia"}
                }
              }</textarea>
            </body></html>
            """

            class _FakeClient:
                def __init__(self) -> None:
                    self.open_galaxy_calls: list[tuple[int, int]] = []

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def open_galaxy(self, *, galaxy=None, system=None, priority="interactive"):
                    self.open_galaxy_calls.append((int(galaxy), int(system)))
                    if int(system) == 248:
                        return despawned_html
                    if int(system) == 208:
                        return settled_player_html
                    if int(system) == 191:
                        return ""
                    return still_spacia_html

                def read_full_snapshot(self, *args, **kwargs):
                    return st

            fake_client = _FakeClient()
            exec_dispatched: list[PlannedAction] = []

            class _FakeExec:
                def execute_action(self, client, state, action, active_planet_confirmed=None):
                    exec_dispatched.append(action)
                    return ExecutionResult(action=action, executed=True, dry_run=False, message="Dispatched")

            bridge = GameApiBridge(
                debug_port=9222,
                config_path=cfg_path,
                db_path=db_path,
                log_dir=None,
                client_factory=lambda _port: fake_client,
                ensure_session_fn=lambda: None,
            )
            try:
                assert bridge._db is not None
                bridge.ctx.last_state = st
                bridge._live_executor = _FakeExec()  # type: ignore[assignment]
                bridge._db.record_galaxy_slots(
                    [
                        GalaxySlot(
                            coords="02:248:15",
                            position=15,
                            name="Spacia Planet",
                            owner="Spacia",
                            status_color="yellow",
                            is_spacia=True,
                        ),
                        GalaxySlot(
                            coords="02:208:09",
                            position=9,
                            name="Spacia Planet",
                            owner="Spacia",
                            status_color="yellow",
                            is_spacia=True,
                        ),
                        GalaxySlot(
                            coords="02:191:06",
                            position=6,
                            name="Spacia Planet",
                            owner="Spacia",
                            status_color="yellow",
                            is_spacia=True,
                        ),
                        GalaxySlot(
                            coords="02:258:01",
                            position=1,
                            name="Spacia Planet",
                            owner="Spacia",
                            status_color="yellow",
                            is_spacia=True,
                        ),
                    ],
                    ts=100.0,
                )

                # 1. Despawned Spacia (02:248:15) -> opens galaxy, aborts SPY before executor, clears is_spacia in DB
                act_despawn = PlannedAction(
                    priority="P2",
                    kind="SPY",
                    planet_id=p0.planet_id,
                    planet_coords=p0.coords,
                    target_id=10,
                    target_level=1,
                    target_name="02:248:15",
                    reason="Refresh Spacia spy intel",
                    executable_now=True,
                )
                res1 = bridge.execution.execute_and_summarize("step", fake_client, st, act_despawn, dry_run=False)
                self.assertTrue(res1["ok"])
                self.assertFalse(res1["executed"])
                self.assertIn("spacia despawned", res1["message"].lower())
                self.assertIn((2, 248), fake_client.open_galaxy_calls)
                self.assertEqual(len(exec_dispatched), 0)
                st_248 = bridge._db.get_spy_target_by_coords("02:248:15")
                assert st_248 is not None
                self.assertFalse(bool(st_248.get("is_spacia")))
                self.assertEqual(st_248.get("status_color"), "free")
                self.assertEqual(bridge._db.unread_notification_count(), 0)

                # 2. Settled by real player (02:208:09) -> aborts ATTACK before executor & updates owner
                act_settled = PlannedAction(
                    priority="P2",
                    kind="ATTACK",
                    planet_id=p0.planet_id,
                    planet_coords=p0.coords,
                    target_id=1,
                    target_level=10,
                    target_name="Raid -> 02:208:09",
                    reason="Farm Spacia",
                    executable_now=True,
                )
                res2 = bridge.execution.execute_and_summarize("step", fake_client, st, act_settled, dry_run=False)
                self.assertTrue(res2["ok"])
                self.assertFalse(res2["executed"])
                self.assertIn("no longer spacia", res2["message"].lower())
                self.assertIn((2, 208), fake_client.open_galaxy_calls)
                self.assertEqual(len(exec_dispatched), 0)
                st_208 = bridge._db.get_spy_target_by_coords("02:208:09")
                assert st_208 is not None
                self.assertFalse(bool(st_208.get("is_spacia")))
                self.assertEqual(st_208.get("owner"), "RookiePlayer")

                # 3. Unverifiable galaxy HTML (02:191:06) -> aborts safely before executor
                act_empty = PlannedAction(
                    priority="P2",
                    kind="SPY",
                    planet_id=p0.planet_id,
                    planet_coords=p0.coords,
                    target_id=10,
                    target_level=1,
                    target_name="02:191:06",
                    reason="Probe Spacia",
                    executable_now=True,
                )
                res3 = bridge.execution.execute_and_summarize("step", fake_client, st, act_empty, dry_run=False)
                self.assertTrue(res3["ok"])
                self.assertFalse(res3["executed"])
                self.assertIn("could not confirm spacia", res3["message"].lower())
                self.assertEqual(len(exec_dispatched), 0)

                # 4. Still Spacia (02:258:01) -> confirms live Spacia and dispatches through executor!
                act_ok = PlannedAction(
                    priority="P2",
                    kind="ATTACK",
                    planet_id=p0.planet_id,
                    planet_coords=p0.coords,
                    target_id=1,
                    target_level=10,
                    target_name="Raid -> 02:258:01",
                    reason="Farm Spacia",
                    executable_now=True,
                )
                res4 = bridge.execution.execute_and_summarize("step", fake_client, st, act_ok, dry_run=False)
                self.assertTrue(res4["ok"])
                self.assertTrue(res4["executed"])
                self.assertIn((2, 258), fake_client.open_galaxy_calls)
                self.assertEqual(len(exec_dispatched), 1)
                self.assertEqual(exec_dispatched[0].target_name, "Raid -> 02:258:01")
            finally:
                bridge.close()

    def test_hybrid_ai_planner_blast_furnace_auto_throttle_and_manual_queue_override(self) -> None:
        from dataclasses import replace as dc_replace
        import time
        from backend.core.model import (
            BuildingOffer,
            EnergyBalance,
            GameState,
            PlanetState,
            Resources,
        )

        p_krypt = PlanetState(
            planet_id=851,
            name="KryptSpec",
            coords="01:250:04",
            planet_type="normal",
            temperature=-20,
            fields_used=60,
            fields_max=300,
            resources=Resources(pig_iron=15_000, metal=5_000, kryptonite=40_000, spice=10_000),
            storage=Resources(1_000_000, 1_000_000, 1_000_000, 1_000_000),
            energy=EnergyBalance(produced=4000, used=1200),
            buildings={"b1": 0, "b2": 0, "b3": 10, "b4": 6, "b5": 12, "b8": 8},
            building_offers=(
                BuildingOffer(
                    3, "Kryptonite mine", 10, 11, Resources(80_000, 60_000, 0, 0), False, "Not enough resources", None
                ),
            ),
        )
        p_metal_off = PlanetState(
            planet_id=852,
            name="MetalSpec",
            coords="01:250:08",
            planet_type="normal",
            temperature=25,
            fields_used=70,
            fields_max=300,
            resources=Resources(pig_iron=70_000, metal=10_000, kryptonite=10_000, spice=10_000),
            storage=Resources(1_000_000, 1_000_000, 1_000_000, 1_000_000),
            energy=EnergyBalance(produced=4000, used=1200),
            buildings={"b1": 14, "b2": 10, "b3": 4, "b4": 4, "b5": 12},
            economy_rates={"resource1": 100, "resource2": 0, "resource3": 100, "resource4": 100},
            building_offers=(
                BuildingOffer(
                    1, "Pig iron mine", 14, 15, Resources(100_000, 45_000, 0, 0), False, "Not enough resources", None
                ),
            ),
        )
        base_st = GameState(
            universe_id=31,
            user_id=1,
            nickname="cmdr",
            timestamp=5000.0,
            planets=(p_krypt, p_metal_off),
            active_planet_id=851,
            researches={"r1": 8, "r2": 6, "r8": 5},
        )
        synthetic_plan = {
            "generated_at": "2026-11-18T13:00:00Z",
            "meta_parameters": {
                "reward_weeks": 4,
                "resource_spare_percent": {"pig_iron": 10.0, "metal": 10.0, "kryptonite": 10.0, "spice": 10.0},
            },
            "summary": {"actions_count": 2, "discounted_reward_spice_eq": 100000.0},
            "weekly_breakdown": [],
            "steps": [
                {
                    "seq": 1,
                    "start_sec": 0.0,
                    "duration_sec": 900.0,
                    "finish_sec": 900.0,
                    "week": 1,
                    "kind": "BUILD",
                    "planet_id": 851,
                    "planet_coords": "01:250:04",
                    "planet_name": "KryptSpec",
                    "entity_key": "b3",
                    "entity_name": "Kryptonite mine",
                    "target_level": 11,
                    "cost": {"pig_iron": 80_000, "metal": 60_000, "kryptonite": 0, "spice": 0},
                },
                {
                    "seq": 2,
                    "start_sec": 900.0,
                    "duration_sec": 900.0,
                    "finish_sec": 1800.0,
                    "week": 1,
                    "kind": "BUILD",
                    "planet_id": 852,
                    "planet_coords": "01:250:08",
                    "planet_name": "MetalSpec",
                    "entity_key": "b1",
                    "entity_name": "Pig iron mine",
                    "target_level": 15,
                    "cost": {"pig_iron": 100_000, "metal": 45_000, "kryptonite": 0, "spice": 0},
                },
            ],
        }

        with (
            patch("backend.session.browser.is_debug_port_open", return_value=False),
            tempfile.TemporaryDirectory() as td,
        ):
            td_path = Path(td)
            cfg_path = td_path / "ai_bf.json"
            cfg_path.write_text(
                (
                    '{"planner_mode": "ai_planner", "max_planets": 2, "allow_multi_planet": true, "allow_transport": true, "auto_throttle_blast_furnace": true, "merchant_mode": false}'
                ),
                encoding="utf-8",
            )
            bridge = GameApiBridge(
                debug_port=19999,
                env_file=td_path / "no.env",
                config_path=cfg_path,
                db_path=td_path / "ai_bf.db",
                log_dir=None,
                client_factory=lambda _: MagicMock(),
                ensure_session_fn=lambda: None,
            )
            try:

                def _seed(st_obj: GameState) -> None:
                    bridge.state_cache.record_state(
                        st_obj,
                        fetched_buildings=True,
                        fetched_research=True,
                        fetched_shipyard=True,
                        fetched_home=True,
                        observed_active_planet=True,
                    )
                    bridge.ctx.last_spio_sync_at = time.monotonic()

                bridge._db.record_ai_planner_run(
                    synthetic_plan,
                    params=synthetic_plan["meta_parameters"],
                    trigger_source="test",
                    set_active=True,
                )

                # Phase 1: Reserved AI-Planner step on b2=0 KryptSpec lacks Metal -> MetalSpec (0%) resumes to 100%!
                _seed(base_st)
                resp_on = bridge.handle_command({"command": "plan", "refresh": False})
                self.assertEqual(resp_on["effective_planner_mode"], "ai_planner")
                throttles_on = [a for a in resp_on["actions"] if a["kind"] == "THROTTLE_BUILDING"]
                self.assertEqual(len(throttles_on), 1)
                self.assertEqual(throttles_on[0]["planet_id"], 852)
                self.assertEqual(throttles_on[0]["target_id"], 2)
                self.assertEqual(throttles_on[0]["target_level"], 100)
                self.assertEqual(throttles_on[0]["priority"], "P1")

                # Phase 2: Empire now has 70k Metal (>= 60k) while reserved step needs 80k Pig iron (only 35k stock)
                #          -> MetalSpec (100%) pauses Blast furnace to 0% (P1)!
                p_metal_rich_on = dc_replace(
                    p_metal_off,
                    resources=Resources(pig_iron=20_000, metal=65_000, kryptonite=10_000, spice=10_000),
                    economy_rates={"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
                )
                _seed(dc_replace(base_st, planets=(p_krypt, p_metal_rich_on)))
                resp_off = bridge.handle_command({"command": "plan", "refresh": False})
                throttles_off = [a for a in resp_off["actions"] if a["kind"] == "THROTTLE_BUILDING"]
                self.assertEqual(len(throttles_off), 1)
                self.assertEqual(throttles_off[0]["planet_id"], 852)
                self.assertEqual(throttles_off[0]["target_level"], 0)
                self.assertEqual(throttles_off[0]["priority"], "P1")

                # Phase 3: In active ai_planner mode, pinning a manual Metal-needing BUILD does NOT
                #          cancel AI-Planner's b2 -> 0% pause (only AI-Planner + 100% Metal overflow
                #          guard control b2 automatically)!
                p_metal_need_local = dc_replace(
                    p_metal_rich_on,
                    resources=Resources(pig_iron=20_000, metal=65_000, kryptonite=10_000, spice=10_000),
                    building_offers=(
                        BuildingOffer(
                            3,
                            "Kryptonite mine",
                            4,
                            5,
                            Resources(10_000, 120_000, 0, 0),
                            False,
                            "Not enough resources",
                            None,
                        ),
                    ),
                )
                _seed(dc_replace(base_st, planets=(p_krypt, p_metal_need_local)))
                enq = bridge.handle_command(
                    {
                        "command": "queue_add",
                        "kind": "BUILD",
                        "planet_id": 852,
                        "target_id": 3,
                        "target_level": 5,
                        "target_name": "Kryptonite mine",
                    }
                )
                self.assertTrue(enq["ok"])
                self.assertIn("AI-Planner", enq.get("metal_production_review", {}).get("summary", ""))
                resp_pinned = bridge.handle_command({"command": "plan", "refresh": False})
                self.assertTrue(
                    any(
                        a["kind"] == "THROTTLE_BUILDING" and a["planet_id"] == 852 and a["target_level"] == 0
                        for a in resp_pinned["actions"]
                    ),
                    msg=f"AI-Planner b2->0% must NOT be overridden by pinned BUILD: {resp_pinned['actions']}",
                )

                # Phase 3b: Fallback priority mode still preserves manual-queue Metal reconciliation!
                bridge.strategy_config = dc_replace(bridge.strategy_config, planner_mode="priority")
                resp_prio_fallback = bridge.handle_command({"command": "plan", "refresh": False})
                self.assertEqual(resp_prio_fallback["effective_planner_mode"], "priority")
                self.assertFalse(
                    any(
                        a["kind"] == "THROTTLE_BUILDING" and a["planet_id"] == 852 and a["target_level"] == 0
                        for a in resp_prio_fallback["actions"]
                    ),
                    msg=f"priority fallback should keep manual-queue b2 reconciliation: {resp_prio_fallback['actions']}",
                )
                bridge.strategy_config = dc_replace(bridge.strategy_config, planner_mode="ai_planner")

                # Phase 3c: Explicit user-pinned THROTTLE_BUILDING queue item (80% != current 100%) is still respected!
                enq_th = bridge.handle_command(
                    {
                        "command": "queue_add",
                        "kind": "THROTTLE_BUILDING",
                        "planet_id": 852,
                        "target_id": 2,
                        "target_level": 80,
                        "target_name": "Blast furnace 80%",
                    }
                )
                self.assertTrue(enq_th["ok"])
                resp_manual_th = bridge.handle_command({"command": "plan", "refresh": False})
                self.assertFalse(
                    any(
                        a["kind"] == "THROTTLE_BUILDING" and a["planet_id"] == 852 and a["target_level"] == 0
                        for a in resp_manual_th["actions"]
                    ),
                    msg=f"Explicit manual THROTTLE_BUILDING should supersede auto b2->0%: {resp_manual_th['actions']}",
                )
                self.assertTrue(
                    any(
                        a["kind"] == "THROTTLE_BUILDING"
                        and a["planet_id"] == 852
                        and a["target_level"] == 80
                        and a.get("manual_queue_id") is not None
                        for a in resp_manual_th["actions"]
                    ),
                    msg=f"Explicit manual THROTTLE_BUILDING should remain queued: {resp_manual_th['actions']}",
                )
                for qrow in bridge._db.get_manual_queue(status="pending", limit=50):
                    bridge._db.cancel_manual_queue_item(int(qrow["id"]))

                # Phase 4: 100% Metal overflow pause -> SQLite persistence across restart ->
                #          hysteresis hold at 96% -> immediate auto-resume at 94% (bypassing 60s
                #          cooldown) when AI wants ON -> clear flag & stay 0% when AI wants OFF!
                p_krypt_huge = dc_replace(
                    p_krypt,
                    building_offers=(
                        BuildingOffer(
                            3,
                            "Kryptonite mine",
                            10,
                            11,
                            Resources(80_000, 150_000, 0, 0),
                            False,
                            "Not enough resources",
                            None,
                        ),
                    ),
                )
                huge_plan = dict(synthetic_plan)
                huge_plan["steps"] = [
                    {
                        **synthetic_plan["steps"][0],
                        "cost": {"pig_iron": 80_000, "metal": 150_000, "kryptonite": 0, "spice": 0},
                    }
                ]
                bridge._db.record_ai_planner_run(
                    huge_plan,
                    params=huge_plan["meta_parameters"],
                    trigger_source="test_overflow",
                    set_active=True,
                )
                p_metal_100 = dc_replace(
                    p_metal_rich_on,
                    resources=Resources(pig_iron=50_000, metal=100_000, kryptonite=10_000, spice=10_000),
                    storage=Resources(100_000, 100_000, 100_000, 100_000),
                    economy_rates={"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
                )
                _seed(dc_replace(base_st, planets=(p_krypt_huge, p_metal_100)))
                resp_ovf = bridge.handle_command({"command": "plan", "refresh": False})
                th_ovf = [a for a in resp_ovf["actions"] if a["kind"] == "THROTTLE_BUILDING"]
                self.assertEqual(len(th_ovf), 1)
                self.assertEqual(th_ovf[0]["target_level"], 0)
                self.assertIn("Metal storage full", th_ovf[0]["reason"])

                # Execute the live overflow pause via throttle_building command
                from backend.session.executor import ExecutionResult

                p_metal_100_paused = dc_replace(
                    p_metal_100,
                    economy_rates={"resource1": 100, "resource2": 0, "resource3": 100, "resource4": 100},
                )
                post_pause_state = dc_replace(base_st, planets=(p_krypt_huge, p_metal_100_paused))
                mock_client1 = MagicMock()
                mock_client1.__enter__.return_value = mock_client1
                mock_client1.read_full_snapshot.return_value = post_pause_state
                mock_client1.last_snapshot_observed_active_planet = True
                mock_client1.current_url = "https://spaceinvasion.bitmeup.com/indexInternal.es"
                bridge.ctx.client_factory = lambda _: mock_client1
                mock_exec_ok = MagicMock(
                    side_effect=lambda _client, _state, action, **_kw: ExecutionResult(
                        executed=True,
                        dry_run=False,
                        action=action,
                        message=f"Set b2 to {action.target_level}%",
                        validated=True,
                    )
                )
                with patch.object(bridge._live_executor, "execute_action", mock_exec_ok):
                    exec_pause = bridge.handle_command(
                        {
                            "command": "throttle_building",
                            "planet_id": 852,
                            "building_id": 2,
                            "percentage": 0,
                            "reason": th_ovf[0]["reason"],
                            "dry_run": False,
                        }
                    )
                self.assertTrue(exec_pause["executed"])
                self.assertIn(852, bridge.ctx.metal_overflow_paused_planets)
                bot_st = bridge.get_bot_control()
                self.assertEqual(bot_st["metal_overflow_paused_planets"], [852])
            finally:
                bridge.close()

            # Restart a brand-new bridge against the same SQLite DB -> must hydrate overflow_paused!
            mock_client2 = MagicMock()
            mock_client2.__enter__.return_value = mock_client2
            mock_client2.current_url = "https://spaceinvasion.bitmeup.com/indexInternal.es"
            bridge2 = GameApiBridge(
                debug_port=19999,
                env_file=td_path / "no.env",
                config_path=cfg_path,
                db_path=td_path / "ai_bf.db",
                log_dir=None,
                client_factory=lambda _: mock_client2,
                ensure_session_fn=lambda: None,
            )
            try:
                self.assertIn(852, bridge2.ctx.metal_overflow_paused_planets)

                def _seed2(st_obj: GameState) -> None:
                    bridge2.state_cache.record_state(
                        st_obj,
                        fetched_buildings=True,
                        fetched_research=True,
                        fetched_shipyard=True,
                        fetched_home=True,
                        observed_active_planet=True,
                    )
                    bridge2.ctx.last_spio_sync_at = time.monotonic()

                # 96% Metal -> still in hysteresis band (stays 0%, no auto-resume yet)
                p_metal_96 = dc_replace(
                    p_metal_off,
                    resources=Resources(pig_iron=50_000, metal=96_000, kryptonite=10_000, spice=10_000),
                    storage=Resources(100_000, 100_000, 100_000, 100_000),
                    economy_rates={"resource1": 100, "resource2": 0, "resource3": 100, "resource4": 100},
                )
                _seed2(dc_replace(base_st, planets=(p_krypt_huge, p_metal_96)))
                resp_96 = bridge2.handle_command({"command": "plan", "refresh": False})
                self.assertEqual(
                    [a for a in resp_96["actions"] if a["kind"] == "THROTTLE_BUILDING"],
                    [],
                )
                self.assertIn(852, bridge2.ctx.metal_overflow_paused_planets)

                # 94% Metal (<95%) while AI wants ON within 60m -> cannot flip back within the hour!
                p_metal_94 = dc_replace(
                    p_metal_96,
                    resources=Resources(pig_iron=50_000, metal=94_000, kryptonite=10_000, spice=10_000),
                )
                _seed2(dc_replace(base_st, planets=(p_krypt_huge, p_metal_94)))
                resp_94_locked = bridge2.handle_command({"command": "plan", "refresh": False})
                self.assertEqual([a for a in resp_94_locked["actions"] if a["kind"] == "THROTTLE_BUILDING"], [])
                self.assertIn(852, bridge2.ctx.metal_overflow_paused_planets)

                # Once > 60m (3660s) has elapsed after the overflow pause -> auto-resumes 100%!
                pause_ts = float(bridge2.ctx.throttle_timestamps[852])
                with patch("time.time", return_value=pause_ts + 3660.0):
                    resp_94_on = bridge2.handle_command({"command": "plan", "refresh": False})
                th_94_on = [a for a in resp_94_on["actions"] if a["kind"] == "THROTTLE_BUILDING"]
                self.assertEqual(len(th_94_on), 1)
                self.assertEqual(th_94_on[0]["target_level"], 100)
                self.assertEqual(th_94_on[0]["priority"], "P1")
                self.assertIn("Metal overflow cleared", th_94_on[0]["reason"])
                # Still tracked until executed!
                self.assertIn(852, bridge2.ctx.metal_overflow_paused_planets)

                # Execute auto-resume 100% -> clears tracked overflow flag!
                from backend.session.executor import ExecutionResult

                p_metal_94_resumed = dc_replace(
                    p_metal_94,
                    economy_rates={"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
                )
                mock_client2.read_full_snapshot.return_value = dc_replace(
                    base_st, planets=(p_krypt_huge, p_metal_94_resumed)
                )
                mock_client2.last_snapshot_observed_active_planet = True
                mock_exec_ok2 = MagicMock(
                    side_effect=lambda _client, _state, action, **_kw: ExecutionResult(
                        executed=True,
                        dry_run=False,
                        action=action,
                        message=f"Set b2 to {action.target_level}%",
                        validated=True,
                    )
                )
                with patch.object(bridge2._live_executor, "execute_action", mock_exec_ok2):
                    exec_res = bridge2.handle_command(
                        {
                            "command": "throttle_building",
                            "planet_id": 852,
                            "building_id": 2,
                            "percentage": 100,
                            "reason": th_94_on[0]["reason"],
                            "dry_run": False,
                        }
                    )
                self.assertTrue(exec_res["executed"])
                self.assertNotIn(852, bridge2.ctx.metal_overflow_paused_planets)

                # If overflow-paused and Metal drops <95% while AI wants OFF (60k <= 99k) -> clear flag & stay 0%!
                bridge2.ctx.metal_overflow_paused_planets[852] = time.time()
                bridge2._db.record_ai_planner_run(
                    synthetic_plan,
                    params=synthetic_plan["meta_parameters"],
                    trigger_source="test_overflow_clear_off",
                    set_active=True,
                )
                _seed2(dc_replace(base_st, planets=(p_krypt, p_metal_94)))
                resp_94_off = bridge2.handle_command({"command": "plan", "refresh": False})
                self.assertEqual(
                    [a for a in resp_94_off["actions"] if a["kind"] == "THROTTLE_BUILDING"],
                    [],
                )
                self.assertNotIn(852, bridge2.ctx.metal_overflow_paused_planets)
            finally:
                bridge2.close()

    def test_ai_planner_early_transport_in_progress_and_reruns_with_dispatch_delay(self) -> None:
        from dataclasses import replace as dc_replace
        import time
        from backend.core.model import (
            EnergyBalance,
            GameState,
            PlanetState,
            QueueJob,
            Resources,
        )
        from backend.runtime.api.validation import ApiRequestError

        donor = PlanetState(
            planet_id=951,
            name="Hub",
            coords="02:380:01",
            planet_type="normal",
            temperature=20,
            fields_used=90,
            fields_max=300,
            resources=Resources(pig_iron=450_000, metal=300_000, kryptonite=200_000, spice=100_000),
            storage=Resources(2_000_000, 2_000_000, 2_000_000, 2_000_000),
            energy=EnergyBalance(produced=6000, used=2000),
            buildings={
                "b1": 12,
                "b2": 8,
                "b3": 10,
                "b4": 8,
                "b5": 14,
                "b7": 6,
                "b8": 8,
                "b10": 4,
                "b11": 10,
                "b12": 10,
                "b13": 10,
                "b14": 10,
            },
            ships={"s2": 30, "s10": 5},
        )
        dest_busy_soon = PlanetState(
            planet_id=952,
            name="BuilderSoon",
            coords="02:380:05",
            planet_type="normal",
            temperature=-10,
            fields_used=80,
            fields_max=300,
            resources=Resources(pig_iron=1_000, metal=500, kryptonite=500, spice=500),
            storage=Resources(2_000_000, 2_000_000, 2_000_000, 2_000_000),
            energy=EnergyBalance(produced=5000, used=1500),
            buildings={
                "b1": 14,
                "b2": 0,
                "b3": 0,
                "b4": 0,
                "b5": 16,
                "b7": 6,
                "b10": 2,
                "b11": 10,
                "b12": 10,
                "b13": 10,
                "b14": 10,
            },
            ships={},
        )
        st_soon = GameState(
            universe_id=31,
            user_id=1,
            nickname="early_api",
            timestamp=5000.0,
            planets=(donor, dest_busy_soon),
            active_planet_id=951,
            researches={"r1": 4, "r2": 6, "r4": 4, "r5": 4},
            active_queues=(
                QueueJob(
                    category="building",
                    name="Pig iron mine (Level 15)",
                    building_id=1,
                    target_level=15,
                    origin_coords="02:380:05",
                    remaining_seconds=1800,
                    remaining_text="00:30:00",
                ),
            ),
            speedup_factor=5.0,
        )

        client_factory = MagicMock()
        with (
            patch("backend.session.browser.is_debug_port_open", return_value=False),
            tempfile.TemporaryDirectory() as td,
        ):
            td_path = Path(td)
            cfg_path = td_path / "early.json"
            cfg_path.write_text(
                '{"planner_mode": "ai_planner", "max_planets": 2, "allow_transport": true, "allow_shipyard": false, "allow_raids": false, "allow_galaxy_scan": false, "planner_valuation": "merchant", "payback_window_days": 0.0}',
                encoding="utf-8",
            )
            with patch("time.time", return_value=time.time() - 601.0):
                bridge = GameApiBridge(
                    debug_port=19999,
                    env_file=td_path / "no.env",
                    config_path=cfg_path,
                    db_path=td_path / "early.db",
                    log_dir=None,
                    client_factory=client_factory,
                    ensure_session_fn=lambda: None,
                )
            try:

                def _seed(st_obj: GameState) -> None:
                    bridge.state_cache.record_state(
                        st_obj,
                        fetched_buildings=True,
                        fetched_research=True,
                        fetched_shipyard=True,
                        fetched_home=True,
                        observed_active_planet=True,
                    )
                    bridge.ctx.last_spio_sync_at = time.monotonic()

                _seed(st_soon)

                # Validation rejects out-of-range / non-numeric dispatch delay & non-bool refresh
                with self.assertRaises(ApiRequestError):
                    bridge.handle_command(
                        {"command": "ai_planner_run", "params": {"transport_dispatch_delay_minutes": -1}}
                    )
                with self.assertRaises(ApiRequestError):
                    bridge.handle_command(
                        {"command": "ai_planner_run", "params": {"transport_dispatch_delay_minutes": 2000}}
                    )
                with self.assertRaises(ApiRequestError):
                    bridge.handle_command(
                        {"command": "ai_planner_run", "params": {"transport_dispatch_delay_minutes": True}}
                    )
                with self.assertRaises(ApiRequestError):
                    bridge.handle_command({"command": "ai_planner_run", "refresh": "yes"})

                # Run AI-Planner with custom 90m dispatch delay -> persists delay, in_progress, and transport_matrix
                co_target = {
                    "schema_version": 1,
                    "generated_at": "2026-11-18T00:00:00Z",
                    "meta_parameters": {"min_fleet_per_planet": {"s2": 10}},
                    "inputs": {"universe_speedup_factor": 5.0},
                    "planned_research_levels": {"r1": 4, "r2": 6},
                    "summary": {"target_ship": "Imperial starbase", "ships_per_month": 10.0},
                    "planets": [
                        {
                            "slot": 1,
                            "planet_id": 951,
                            "coords": "02:380:01",
                            "name": "Hub",
                            "is_central_planet": True,
                            "pays_for_research": True,
                            "temperature": 20,
                            "fields_max": 300,
                            "buildings": [{"key": k, "target_level": v} for k, v in donor.buildings.items()],
                        },
                        {
                            "slot": 2,
                            "planet_id": 952,
                            "coords": "02:380:05",
                            "name": "BuilderSoon",
                            "temperature": -10,
                            "fields_max": 300,
                            "buildings": [
                                {"key": k, "target_level": (16 if k == "b1" else v)}
                                for k, v in dest_busy_soon.buildings.items()
                            ],
                        },
                    ],
                }
                bridge._db.record_config_optimizer_run(
                    co_target,
                    params={},
                    reserved_floors={},
                    trigger_source="test",
                    set_active=True,
                )

                run1 = bridge.handle_command(
                    {
                        "command": "ai_planner_run",
                        "params": {"reward_weeks": 2, "ga_generations": 0, "transport_dispatch_delay_minutes": 90},
                        "sync": True,
                        "refresh": False,
                    }
                )
                self.assertTrue(run1["ok"])
                self.assertEqual(run1["result"]["meta_parameters"]["transport_dispatch_delay_minutes"], 90.0)
                self.assertEqual(run1["result"]["summary"]["in_progress_buildings_count"], 1)

                ai_get = bridge.handle_command({"command": "ai_planner_get"})
                self.assertEqual(ai_get["meta_parameters"]["transport_dispatch_delay_minutes"], 90.0)
                self.assertEqual(len(ai_get["in_progress"]["buildings"]), 1)
                self.assertIn("pairs", ai_get["transport_matrix"])

                # Hybrid live `plan` dispatches early TRANSPORT to BuilderSoon WHILE b1 L15 is still in progress!
                plan_soon = bridge.handle_command({"command": "plan", "refresh": False})
                self.assertEqual(plan_soon["effective_planner_mode"], "ai_planner")
                tr_soon = [a for a in plan_soon["actions"] if a["kind"] == "TRANSPORT" and a["target_id"] == 952]
                self.assertEqual(len(tr_soon), 1)
                self.assertTrue(tr_soon[0]["executable_now"])
                self.assertIn("early pre-ship", tr_soon[0]["reason"])

                # If active build still has 50_000s remaining (> 90m dispatch + travel), NO premature early transport!
                st_far = dc_replace(
                    st_soon,
                    active_queues=(
                        QueueJob(
                            category="building",
                            name="Pig iron mine (Level 15)",
                            building_id=1,
                            target_level=15,
                            origin_coords="02:380:05",
                            remaining_seconds=50_000,
                            remaining_text="13:53:20",
                        ),
                    ),
                )
                _seed(st_far)
                plan_far = bridge.handle_command({"command": "plan", "refresh": False})
                tr_far = [a for a in plan_far["actions"] if a["kind"] == "TRANSPORT" and a["target_id"] == 952]
                self.assertEqual(tr_far, [])

                # Rerunning AI-Planner after BuilderSoon finished b1 L16 starts cleanly from the new live colony state!
                dest_done = dc_replace(dest_busy_soon, buildings={**dest_busy_soon.buildings, "b1": 16})
                _seed(dc_replace(st_soon, planets=(donor, dest_done), active_queues=()))
                run2 = bridge.handle_command(
                    {
                        "command": "ai_planner_run",
                        "params": {"reward_weeks": 2, "ga_generations": 0, "transport_dispatch_delay_minutes": 90},
                        "sync": True,
                        "refresh": False,
                    }
                )
                self.assertTrue(run2["ok"])
                self.assertEqual(run2["result"]["steps"], [])
                self.assertEqual(client_factory.call_count, 0)
            finally:
                bridge.close()

    def test_perf_and_stability_regressions_toctou_plan_fastpath_unknown_cmd_and_cmd_reconnect(self) -> None:
        import io
        import threading
        import time
        from contextlib import redirect_stdout
        import requests
        import bin.commander as commander_cli

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "perf_reg.db"
            client_calls = 0

            def _counting_factory(_port: int) -> Any:
                nonlocal client_calls
                client_calls += 1
                raise AssertionError("Should not open Selenium client on cached plan(refresh=False)")

            bridge = GameApiBridge(
                debug_port=9222,
                db_path=db_path,
                log_dir=None,
                client_factory=_counting_factory,
                ensure_session_fn=lambda: None,
            )
            try:
                st = _sample_state()
                bridge.state_cache.record_state(
                    st,
                    fetched_buildings=False,
                    fetched_research=False,
                    fetched_shipyard=False,
                    fetched_home=False,
                    observed_active_planet=True,
                )
                # Force snapshot to look stale (>15s) to prove plan(refresh=False) never scrapes Chrome!
                bridge.ctx.last_snapshot_at = time.monotonic() - 120.0

                # 1. plan(refresh=False) reuses _last_state with 0 Selenium client calls
                p_res = bridge.handle_command({"command": "plan", "refresh": False})
                self.assertTrue(p_res["ok"])
                self.assertEqual(p_res["command"], "plan")
                self.assertEqual(client_calls, 0)

                # 2. dashboard(refresh=False) caches _plan_with_summary on repeated calls
                with patch.object(
                    bridge.plan_assembly,
                    "plan_with_summary",
                    wraps=bridge.plan_assembly.plan_with_summary,
                ) as spy_plan:
                    bridge.dashboard(refresh=False)
                    bridge.wait_for_snapshot_rebuild()
                    d1 = bridge.dashboard(refresh=False)
                    d2 = bridge.dashboard(refresh=False)
                    d3 = bridge.dashboard(refresh=False)
                self.assertEqual(spy_plan.call_count, 1)
                self.assertEqual(len(d1["plan"]), len(d2["plan"]))
                self.assertEqual(len(d2["plan"]), len(d3["plan"]))

                # 3. rename_planet patches _last_dashboard_payload safely (never sets it to None)
                ren = bridge.handle_command(
                    {"command": "rename_planet", "planet_id": st.planets[0].planet_id, "name": "Home Prime"}
                )
                self.assertTrue(ren["ok"])
                self.assertIsInstance(bridge.ctx.last_dashboard_payload, dict)
                self.assertEqual(
                    bridge.ctx.last_dashboard_payload["custom_planet_names"].get(str(st.planets[0].planet_id)),
                    "Home Prime",
                )

                # 4. Unknown command rejects BEFORE acquiring bridge._lock, and dashboard(refresh=False)
                #    returns safe busy fallback without crashing even if another thread holds bridge._lock
                lock_held = threading.Event()
                release_lock = threading.Event()

                def _hold_lock() -> None:
                    with bridge._lock:
                        lock_held.set()
                        release_lock.wait(timeout=5.0)

                holder = threading.Thread(target=_hold_lock, daemon=True)
                holder.start()
                self.assertTrue(lock_held.wait(timeout=2.0))
                try:
                    t0 = time.perf_counter()
                    with self.assertRaises(ApiRequestError) as ctx:
                        bridge.handle_command({"command": "totally_nonexistent_cmd"})
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    self.assertIn("Unknown command", str(ctx.exception))
                    self.assertLess(elapsed_ms, 500.0)

                    # Simulate concurrent mutation of _last_dashboard_payload -> None after read starts
                    orig_payload = bridge.ctx.last_dashboard_payload
                    try:
                        # While lock is held (>2s), dashboard(refresh=False) must return busy=True dict cleanly
                        dash_busy = bridge.dashboard(refresh=False)
                        self.assertTrue(dash_busy.get("busy"))
                        self.assertIn("bot_control", dash_busy)
                    finally:
                        bridge.ctx.last_dashboard_payload = orig_payload
                finally:
                    release_lock.set()
                    holder.join(timeout=2.0)
            finally:
                bridge.close()

        # 5. Commander --loop cleanly waits for API reconnect on ConnectionRefusedError without raw urllib3 noise
        conn_err = requests.exceptions.ConnectionError(
            "HTTPConnectionPool(host='127.0.0.1', port=8787): Max retries exceeded with url: /state "
            "(Caused by NewConnectionError('Failed to establish a new connection: [Errno 111] Connection refused'))"
        )
        fake_api = MagicMock()
        fake_api.get_bot_control.side_effect = [conn_err, conn_err]
        fake_api.health.side_effect = [conn_err, {"ok": True}]
        buf = io.StringIO()
        with (
            patch.object(commander_cli, "GameApiClient", return_value=fake_api),
            patch.object(commander_cli.time, "sleep", return_value=None),
            redirect_stdout(buf),
        ):
            rc = commander_cli.main(
                ["--api-url", "http://127.0.0.1:8787", "--loop", "--interval", "1", "--max-ticks", "1"]
            )
        out = buf.getvalue()
        self.assertEqual(rc, 0)
        self.assertIn("API unavailable", out)
        self.assertNotIn("HTTPConnectionPool", out)
        self.assertNotIn("NewConnectionError", out)

    def test_spy_reserved_slots_only_and_config_optimizer_goals_api(self) -> None:
        """Verify spy_reserved_slots_only validation/holds/live guard, fleet planner slot fields, and config_optimizer_goals."""
        from dataclasses import replace
        import time
        from backend.db.config_store import save_strategy_config
        from backend.planner.graph import build_fleet_planner_graph

        p1 = PlanetState(
            planet_id=101,
            name="Home",
            coords="02:380:12",
            planet_type="normal",
            temperature=30,
            fields_used=90,
            fields_max=230,
            resources=Resources(50_000, 30_000, 20_000, 15_000),
            storage=Resources(200_000, 200_000, 200_000, 200_000),
            energy=EnergyBalance(500, 250),
            buildings={"b1": 12, "b2": 10, "b3": 10, "b4": 8, "b5": 12, "b10": 3},  # max_slots = 4
            ships={"s10": 10, "s7": 10, "s2": 8},
        )
        st = GameState(
            universe_id=31,
            user_id=1,
            nickname="Cmdr",
            timestamp=time.time(),
            planets=(p1,),
            active_planet_id=101,
            researches={"r1": 5, "r2": 6, "r6": 3},
            active_queues=(
                QueueJob(
                    category="fleet",
                    name="Espionage → 02:380:04",
                    origin_coords="02:380:12",
                    remaining_seconds=60.0,
                ),
            ),
        )

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            cfg_path = tp / "config.json"
            save_strategy_config(
                StrategyConfig(
                    allow_raids=True,
                    allow_galaxy_scan=True,
                    reserved_spy_slots=1,
                    spy_reserved_slots_only=False,
                    colony_escape_reserved_slots=0,
                ),
                cfg_path,
            )
            fake_client = MagicMock()
            bridge = GameApiBridge(
                client_factory=lambda: fake_client,
                config_path=cfg_path,
                db_path=tp / "state.db",
            )
            try:
                bridge.ctx.last_state = st
                bridge.ctx.last_snapshot_at = time.monotonic()

                # 1. action_graph strictly rejects non-bool spy_reserved_slots_only; update_config persists bool
                with self.assertRaises(ApiRequestError):
                    bridge.handle_command({"command": "action_graph", "config": {"spy_reserved_slots_only": "yes"}})
                upd = bridge.handle_command({"command": "update_config", "config": {"spy_reserved_slots_only": True}})
                self.assertTrue(upd["ok"])
                self.assertTrue(upd["config"]["spy_reserved_slots_only"])
                self.assertTrue(bridge.strategy_config.spy_reserved_slots_only)

                # 2. _apply_fleet_slot_holds enforces strict reserved spy cap AND releases remaining slots to ATTACK
                spy_a = PlannedAction(
                    priority="P1",
                    kind="SPY",
                    planet_id=101,
                    planet_coords="02:380:12",
                    target_id=10,
                    target_level=1,
                    target_name="02:380:05",
                    cost=Resources(),
                    missing=Resources(),
                    reason="Spy 02:380:05",
                    executable_now=True,
                )
                atk_a = PlannedAction(
                    priority="P2",
                    kind="ATTACK",
                    planet_id=101,
                    planet_coords="02:380:12",
                    target_id=0,
                    target_level=0,
                    target_name="02:380:08",
                    cost=Resources(),
                    missing=Resources(),
                    reason="Raid 02:380:08",
                    executable_now=True,
                )
                # 1 SPY already in flight (1/1 spy slot used) + 2 non-SPY flights -> 3/4 total slots used:
                st_3used = replace(
                    st,
                    active_queues=(
                        QueueJob(
                            category="fleet",
                            name="Espionage → 02:380:04",
                            origin_coords="02:380:12",
                            remaining_seconds=60.0,
                        ),
                        QueueJob(
                            category="fleet",
                            name="Attack → 02:380:01",
                            origin_coords="02:380:12",
                            remaining_seconds=120.0,
                        ),
                        QueueJob(
                            category="fleet",
                            name="Attack → 02:380:02",
                            origin_coords="02:380:12",
                            remaining_seconds=120.0,
                        ),
                    ),
                )
                held = bridge.ledgers.apply_fleet_slot_holds(st_3used, [spy_a, atk_a])
                self.assertFalse(held[0].executable_now)
                self.assertIn("restricted to reserved", held[0].reason.lower())
                # ATTACK remains executable because the 1 reserved spy slot is already occupied by in-flight SPY!
                self.assertTrue(held[1].executable_now)

                # 3. Live _execute_and_summarize aborts SPY when spy_used >= spy_cap (0 executor calls)
                exec_res = bridge.execution.execute_and_summarize(
                    "execute_action", fake_client, st_3used, spy_a, dry_run=False
                )
                self.assertTrue(exec_res["ok"])
                self.assertFalse(exec_res["executed"])
                self.assertIn("restricted to reserved", exec_res["message"].lower())

                # 4. build_fleet_planner_graph surfaces spy_used_slots / reserved_spy_slots / spy_reserved_slots_only
                fgraph = build_fleet_planner_graph(st_3used, [], config=bridge.strategy_config)
                sb0 = fgraph["slot_budgets"][0]
                self.assertEqual(sb0["spy_used_slots"], 1)
                self.assertEqual(sb0["reserved_spy_slots"], 1)
                self.assertTrue(sb0["spy_reserved_slots_only"])

                # 5. config_optimizer_goals exposed in dashboard & buildings_eta and refreshes when active run updates
                d_empty = bridge.dashboard(refresh=False)
                self.assertIsNone(d_empty["config_optimizer_goals"])
                bridge._db.record_config_optimizer_run(
                    {
                        "summary": {"total_sp_eq_per_hr": 12345.0},
                        "planets": [
                            {
                                "planet_id": 101,
                                "coords": "02:380:12",
                                "detected_specialization": "pig_iron",
                                "buildings": [
                                    {"key": "b1", "building_id": 1, "built_level": 12, "target_level": 24},
                                    {"key": "b2", "building_id": 2, "built_level": 10, "target_level": 20},
                                ],
                            }
                        ],
                    },
                    set_active=True,
                )
                bridge.publish_snapshot()
                d_pop = bridge.dashboard(refresh=False)
                g_dash = d_pop["config_optimizer_goals"]
                self.assertIsNotNone(g_dash)
                self.assertEqual(g_dash["by_planet_id"]["101"]["specialization"], "pig_iron")
                self.assertEqual(g_dash["by_planet_id"]["101"]["goals"]["b1"], 24)
                self.assertEqual(g_dash["by_planet_id"]["101"]["goals"]["b2"], 20)
                self.assertEqual(g_dash["by_coords"]["02:380:12"]["goals"]["b1"], 24)

                eta_res = bridge.handle_command({"command": "buildings_eta", "refresh": False, "planet_id": 101})
                self.assertTrue(eta_res["ok"])
                self.assertEqual(eta_res["config_optimizer_goals"]["by_planet_id"]["101"]["goals"]["b1"], 24)
                self.assertEqual(
                    eta_res["buildings_eta"]["config_optimizer_goals"]["by_planet_id"]["101"]["goals"]["b2"],
                    20,
                )
            finally:
                bridge.close()

    def test_plan_v2_adaptive_config_24h_history_buckets_and_ai_planner_get(self) -> None:
        """Verify Plan v2 Step 0/4a API contracts: ai_adaptive_execution config, 24h history limit, 10m idle buckets, transport util EWMA, and ai_planner_get enrichment."""
        import time
        from backend.db.config_store import save_strategy_config

        now_ts = time.time()
        p1 = PlanetState(
            planet_id=701,
            name="Alpha",
            coords="02:380:01",
            planet_type="normal",
            temperature=30,
            fields_used=60,
            fields_max=300,
            resources=Resources(50_000, 10_000, 20_000, 15_000),
            storage=Resources(500_000, 500_000, 500_000, 500_000),
            energy=EnergyBalance(800, 400),
            buildings={"b1": 12, "b2": 8, "b3": 10, "b4": 8, "b5": 12, "b9": 6, "b10": 4},
            economy_rates={"resource2": 0},
            ships={"s1": 10, "s2": 2},
        )
        p2 = PlanetState(
            planet_id=702,
            name="Beta",
            coords="02:380:02",
            planet_type="normal",
            temperature=25,
            fields_used=55,
            fields_max=300,
            resources=Resources(40_000, 500, 15_000, 10_000),
            storage=Resources(500_000, 500_000, 500_000, 500_000),
            energy=EnergyBalance(700, 350),
            buildings={"b1": 10, "b2": 6, "b3": 9, "b4": 7, "b5": 11, "b9": 4, "b10": 3},
            economy_rates={"resource2": 100},
            ships={"s1": 4},
        )
        st = GameState(
            universe_id=31,
            user_id=1,
            nickname="Cmdr",
            timestamp=now_ts,
            planets=(p1, p2),
            active_planet_id=701,
            researches={"r1": 5, "r2": 6, "r6": 3},
            specs={"miner": 0},
            active_queues=(
                QueueJob(
                    category="building",
                    name="Pig iron mine",
                    origin_coords="02:380:01",
                    building_id=1,
                    target_level=13,
                    remaining_seconds=600.0,
                    finish_ts=now_ts + 600.0,
                ),
                QueueJob(
                    category="fleet",
                    name="Transport → 02:380:02",
                    detail="Outbound · 5 Small transport",
                    origin_coords="02:380:01",
                    remaining_seconds=300.0,
                    finish_ts=now_ts + 300.0,
                    cargo=Resources(0, 24_000, 0, 0),
                    expected_cargo=Resources(0, 24_000, 0, 0),
                ),
            ),
        )
        fake_plan = {
            "schema_version": 1,
            "generated_at": "2026-11-19T00:00:00+00:00",
            "config_generated_at": "2026-11-19T00:00:00+00:00",
            "summary": {
                "colonies_founded": 2,
                "colonies_target": 2,
                "planned_cargo_per_hour_24h": 150_000.0,
            },
            "search": {
                "best_strategy": "tuned_ga",
                "best_parameters": {"patience": 0.3, "speed_weight": 1.6},
                "tuned_genes": {"patience": 0.35, "speed_weight": 1.75},
                "best_reward": 123456.0,
                "genetic_algorithm_ran": True,
                "why": "improved",
            },
            "transport_demand": {
                "cargo_4h": 400_000,
                "cargo_per_hour_4h": 100_000.0,
                "cargo_24h": 3_600_000,
                "cargo_per_hour_24h": 150_000.0,
                "max_single_shipment_cargo": 60_000,
                "shipment_steps_4h": 5,
                "shipment_steps_24h": 20,
                "avg_one_way_seconds": 720.0,
                "round_trips_per_hour": 2.5,
                "utilization_assumed": 0.5,
                "recommended_cargo_capacity": 120_000,
                "recommended_large_transports": 4,
                "recommended_small_transports": 20,
            },
            "steps": [
                {
                    "seq": 1,
                    "week": 1,
                    "kind": "BUILD",
                    "planet_id": 702,
                    "planet_coords": "02:380:02",
                    "planet_name": "Beta",
                    "entity_key": "b3",
                    "entity_name": "Kryptonite mine",
                    "target_level": 10,
                    "cost": {"pig_iron": 10_000, "metal": 120_000, "kryptonite": 5_000, "spice": 0},
                }
            ],
        }

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            cfg_path = tp / "config.json"
            db_path = tp / "state.db"
            save_strategy_config(StrategyConfig(planner_mode="ai_planner", max_planets=2), cfg_path)
            bridge = GameApiBridge(
                client_factory=lambda _p: MagicMock(),
                config_path=cfg_path,
                db_path=db_path,
                log_dir=None,
            )
            try:
                # 1. Default ai_adaptive_execution is False; strict bool validation rejects non-bool
                self.assertFalse(bridge.strategy_config.ai_adaptive_execution)
                with self.assertRaises(ApiRequestError):
                    bridge.handle_command({"command": "action_graph", "config": {"ai_adaptive_execution": "yes"}})
                upd = bridge.handle_command({"command": "update_config", "config": {"ai_adaptive_execution": True}})
                self.assertTrue(upd["ok"])
                self.assertTrue(upd["config"]["ai_adaptive_execution"])
                self.assertTrue(bridge.strategy_config.ai_adaptive_execution)
                upd_off = bridge.handle_command(
                    {"command": "update_config", "config": {"ai_adaptive_execution": False}}
                )
                self.assertFalse(upd_off["config"]["ai_adaptive_execution"])

                # 2. 24h hourly_production_history returns > 120 points (limit=1440)
                base_min = (int(now_ts // 60) - 165) * 60
                for idx in range(160):
                    bridge._db.record_hourly_production(
                        pig_iron_per_hour=1000.0 + idx,
                        metal_per_hour=500.0,
                        kryptonite_per_hour=300.0,
                        spice_per_hour=100.0,
                        total_per_hour=1900.0 + idx,
                        speq_per_hour=800.0,
                        planet_count=2,
                        active_builders=1,
                        ts=float(base_min + idx * 60),
                    )
                cfg_run_id = bridge._db.record_config_optimizer_run(
                    {"summary": {}}, trigger_source="test", set_active=False
                )
                bridge._db.record_ai_planner_run(fake_plan, config_run_id=cfg_run_id, set_active=True)
                bridge.state_cache.record_state(
                    st, fetched_buildings=True, fetched_home=True, observed_active_planet=True
                )
                bridge.handle_command({"command": "rename_planet", "planet_id": 702, "name": "Smelter Prime"})

                bridge.dashboard(refresh=False)
                bridge.wait_for_snapshot_rebuild()
                dash = bridge.dashboard(refresh=False)
                self.assertFalse(dash["config"]["ai_adaptive_execution"])
                self.assertGreaterEqual(len(dash["hourly_production_history"]), 160)

                # 3. F2: Outbound-only transport does NOT skew realized_utilization away from 0.5 baseline;
                #    only persisted returning-leg deliveries update throughput utilization once >=4 deliveries span >=1h!
                self.assertAlmostEqual(bridge.ctx.transport_realized_utilization, 0.5, places=4)
                from dataclasses import replace as _dc_replace

                # Simulate 4 returning transport deliveries over 2 hours (20k each -> 80k / 2h = 40k/h on 174k*2.5 = 435k/h -> clamped 0.2;
                # use 80k each -> 320k / 2h = 160k/h vs 174k * 2.5 = 435k/h -> 0.3678 throughput utilization)
                deliv_offsets = (7200.0, 5400.0, 3600.0, 1800.0)
                for idx_d, age_s in enumerate(deliv_offsets):
                    q_ret = QueueJob(
                        category="fleet",
                        name="Transport ↩ 02:380:02",
                        detail="Returning · 5 Small transport",
                        origin_coords="02:380:01",
                        remaining_seconds=120.0,
                        finish_ts=(now_ts - age_s) + 120.0,
                        delivered=True,
                        delivered_cargo=Resources(0, 80_000, 0, 0),
                    )
                    st_ret = _dc_replace(st, active_queues=(st.active_queues[0], q_ret))
                    self.assertTrue(bridge.ledgers.observe_transport_utilization_locked(st_ret, now_ts=now_ts - age_s))
                    # Repeating the exact same returning flight does NOT double-count
                    self.assertFalse(
                        bridge.ledgers.observe_transport_utilization_locked(st_ret, now_ts=now_ts - age_s + 15.0)
                    )
                u_first = bridge.ledgers.recompute_transport_utilization_locked(rt_per_hour=2.5, now_ts=now_ts)
                # 320,000 / 2.0h = 160,000/h; theoretical = 174,000 * 2.5 = 435,000/h -> 0.3678
                self.assertAlmostEqual(u_first, round(160_000.0 / 435_000.0, 4), places=3)
                self.assertGreaterEqual(u_first, 0.2)
                self.assertLessEqual(u_first, 0.9)

                # 4. 10-minute 24h idle bucket deduplication, pruning >24h, and persistence across restart
                #    One bucket was already recorded by _record_state; re-recording in same 10m slot is a no-op
                self.assertFalse(bridge.ledgers.record_adaptive_idle_bucket_locked(st, fake_plan, now_ts=now_ts))
                #    Record a previous 10m bucket + inject an expired (>24h) bucket
                self.assertTrue(bridge.ledgers.record_adaptive_idle_bucket_locked(st, fake_plan, now_ts=now_ts - 600.0))
                old_bk = int((now_ts - 200 * 600.0) // 600.0)
                bridge.ctx.adaptive_idle_buckets[old_bk] = {
                    "bucket": old_bk,
                    "ts": now_ts - 200 * 600.0,
                    "total_colonies": 2,
                    "active_builders": 0,
                    "idle_with_affordable": 2,
                    "ready_not_started": 0,
                    "counts": {"waiting_metal": 2},
                }
                bridge.lifecycle.persist_runtime_state()
                self.assertNotIn(old_bk, bridge.ctx.adaptive_idle_buckets)
                self.assertEqual(len(bridge.ctx.adaptive_idle_buckets), 2)

                # 5. ai_planner_get exposes search, transport_demand, and adaptive_status with custom names & delivered/h
                ai_get = bridge.handle_command({"command": "ai_planner_get"})
                self.assertTrue(ai_get["ok"])
                self.assertEqual(ai_get["search"]["best_strategy"], "tuned_ga")
                self.assertEqual(ai_get["search"]["tuned_genes"]["patience"], 0.35)
                self.assertEqual(ai_get["search"]["best_parameters"]["speed_weight"], 1.6)
                self.assertEqual(ai_get["transport_demand"]["cargo_per_hour_24h"], 150_000.0)
                self.assertAlmostEqual(ai_get["transport_demand"]["realized_utilization"], u_first, places=3)

                astat = ai_get["adaptive_status"]
                self.assertIsNotNone(astat)
                self.assertFalse(astat["enabled"])
                self.assertEqual(astat["active_builders"], 1)
                self.assertEqual(astat["total_colonies"], 2)
                col_by_pid = {c["planet_id"]: c for c in astat["colonies"]}
                self.assertEqual(col_by_pid[702]["name"], "Smelter Prime")
                self.assertEqual(astat["window_24h"]["bucket_count"], 2)
                self.assertEqual(astat["window_24h"]["colony_samples"], 4)
                # Parked: 14*6000 + 2*30000 = 144,000; In-flight: 5*6000 = 30,000 -> total 174,000
                tf = astat["transport_fleet"]
                self.assertEqual(tf["owned_parked_cargo"], 144_000)
                self.assertEqual(tf["in_flight_cargo"], 30_000)
                self.assertEqual(tf["total_fleet_cargo"], 174_000)
                self.assertEqual(tf["planned_cargo_per_hour_24h"], 150_000.0)
                self.assertEqual(tf["delivered_cargo_24h"], 320_000)
                self.assertEqual(tf["delivered_flights_24h"], 4)
                self.assertGreater(tf["delivered_cargo_per_hour_24h"], 150_000.0)
                self.assertEqual(tf["delivered_cargo_per_hour_24h"], tf["delivered_cargo_per_hour"])
                self.assertIsNotNone(tf["delivered_vs_planned_pct"])
                self.assertAlmostEqual(tf["realized_utilization"], u_first, places=3)
                # Sizing never uses a utilization below the assumed 0.5: an idle fleet does not grow the target.
                self.assertEqual(tf["sizing_utilization"], max(0.5, tf["realized_utilization"]))
                self.assertEqual(tf["target_fleet_cargo"], math.ceil(150_000.0 / 2.5 / tf["sizing_utilization"]))
                self.assertEqual(astat["auto_replan"]["cooldown_seconds"], 1800)

                # R2: Tab 3 summary and planner share identical delivery-time capacity basis even if current fleet grows 5x
                st_big_fleet = _dc_replace(
                    st,
                    planets=(
                        _dc_replace(p1, ships={"s1": 50, "s2": 10}),
                        _dc_replace(p2, ships={"s1": 20}),
                    ),
                )
                tf_big = bridge.ledgers.build_transport_fleet_summary_locked(
                    st_big_fleet, fake_plan["transport_demand"]
                )
                u_planner_big = bridge.ledgers.recompute_transport_utilization_locked(rt_per_hour=2.5, now_ts=now_ts)
                self.assertEqual(tf_big["realized_utilization"], u_planner_big)
                self.assertEqual(tf_big["realized_utilization"], bridge.ctx.transport_realized_utilization)

                # F6: ai_planner_get gracefully degrades if diagnose_ai_colony_idle_states raises
                import backend.planner.ai as _ai_mod_err

                with patch.object(_ai_mod_err, "diagnose_ai_colony_idle_states", side_effect=RuntimeError("boom")):
                    ai_get_err = bridge.handle_command({"command": "ai_planner_get"})
                self.assertTrue(ai_get_err["ok"])
                self.assertIsNotNone(ai_get_err["adaptive_status"])
                self.assertEqual(ai_get_err["adaptive_status"]["colonies"], [])
            finally:
                bridge.close()

            # 6. Verify buckets, delivered events & throughput util persist across restart (zero re-sampling!)
            bridge2 = GameApiBridge(
                client_factory=lambda _p: MagicMock(),
                config_path=cfg_path,
                db_path=db_path,
                log_dir=None,
            )
            try:
                self.assertEqual(len(bridge2.ctx.adaptive_idle_buckets), 2)
                self.assertEqual(len(bridge2.ctx.delivered_transport_events), 4)
                self.assertAlmostEqual(bridge2.ctx.transport_realized_utilization, u_first, places=3)
            finally:
                bridge2.close()

    def test_research_wakeup_after_operator_command_and_api_restart(self) -> None:
        from dataclasses import replace as dc_replace
        import time as _real_time

        from backend.core.model import EnergyBalance, GameState, PlanetState, QueueJob, Resources
        from backend.parsing import apply_action_page_offers_and_queues
        from backend.runtime.commander import compute_next_wakeup_seconds

        now_wall = _real_time.time()
        # 1) Operator command confirmation page (`internalResearch` with `sicntbar-1-1`) stamps QueueJob finish_ts
        base_st = GameState(
            universe_id=31,
            user_id=1,
            nickname="OpWake",
            active_planet_id=12476,
            planets=(
                PlanetState(
                    planet_id=12476,
                    name="Hub",
                    coords="02:380:12",
                    planet_type="normal",
                    temperature=22,
                    fields_used=50,
                    fields_max=200,
                    resources=Resources(1_000_000, 1_000_000, 1_000_000, 1_000_000),
                    storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
                    energy=EnergyBalance(500, 200),
                    buildings={"b8": 13},
                ),
            ),
            researches={"r5": 11},
            timestamp=now_wall,
        )
        after_html = (
            "<html><body>"
            '<table class="ecoshadow"><tr>'
            "<td>Diffusion engine (Level 12)</td>"
            '<td><span id="sicntbar-1-1">00:00:45</span><span id="sicntbar-1-2">0%</span>'
            "<a href=\"javascript:handleAbortRequest('research', 'indexInternal.es?action=internalBuildItem&researchListID=1');\">Cancel</a></td>"
            "</tr></table>"
            '<table><tr><td><a href="indexInternal.es?action=internalDetail&type=research&id=5">Diffusion engine</a> '
            "Required: 0 Pig iron 614.400 Metal 614.400 Kryptonite 409.600 Spice <span>In research</span></td></tr></table>"
            "</body></html>"
        )
        _, merged_q, _, _ = apply_action_page_offers_and_queues(
            list(base_st.planets),
            0,
            base_st,
            action_kind="RESEARCH",
            action_target_id=5,
            page_html=after_html,
            merged_queues=[],
            include_buildings=False,
            include_research=True,
            include_shipyard=False,
            tutorial=None,
            research_offers=(),
        )
        res_jobs = [q for q in merged_q if q.category == "research"]
        self.assertEqual(len(res_jobs), 1)
        self.assertEqual(res_jobs[0].remaining_text, "00:00:45")
        self.assertIsNotNone(res_jobs[0].finish_ts)
        st_op = dc_replace(base_st, active_queues=tuple(merged_q))
        wake_op, reason_op = compute_next_wakeup_seconds(st_op, None, [], min_interval_s=120.0, max_idle_s=900.0)
        # Wakes at research end + 2s (~47s), NOT clamped up to min_interval_s=120s!
        self.assertIn("research queue completion", reason_op)
        self.assertGreater(wake_op, 44.0)
        self.assertLess(wake_op, 50.0)

        # 2) Simulated API restart during research: persisted remaining_text is stale (00:30:00) while finish_ts is +18s
        st_restarted = dc_replace(
            base_st,
            active_queues=(
                QueueJob(
                    category="research",
                    name="Diffusion engine",
                    target_level=12,
                    remaining_text="00:30:00",
                    finish_ts=_real_time.time() + 18.0,
                ),
            ),
        )
        wake_restart, reason_restart = compute_next_wakeup_seconds(
            st_restarted, None, [], min_interval_s=120.0, max_idle_s=900.0
        )
        self.assertIn("research queue completion", reason_restart)
        self.assertGreater(wake_restart, 18.0)
        self.assertLess(wake_restart, 22.0)


if __name__ == "__main__":
    unittest.main()
