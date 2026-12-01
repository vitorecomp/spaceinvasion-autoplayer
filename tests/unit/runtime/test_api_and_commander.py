"""Tests for the local Game HTTP API, Commander client, and hot-reloader (part 1)."""

from __future__ import annotations
from dataclasses import asdict
import json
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
from backend.runtime.commander_client import (
    GameApiClient,
    GameApiError,
)
from backend.core.config import StrategyConfig
from backend.core.redaction import redact_sensitive
from backend.core.model import (
    BuildingOffer,
    EnergyBalance,
    FleetAlert,
    GameState,
    PlanetState,
    QueueJob,
    Resources,
    game_state_from_dict,
)
from backend.core.model import PlannedAction
from backend.planner.heuristics import FUSION_PLANT
from typing import Any
from tests.unit.runtime.api_commander_state import sample_api_state

_sample_state = sample_api_state


class TestApiAndCommander(unittest.TestCase):
    def test_game_state_roundtrip_via_dict(self) -> None:
        original = _sample_state()
        rebuilt = game_state_from_dict(asdict(original))
        self.assertEqual(rebuilt, original)

    def test_http_api_and_commander_tick_end_to_end(self) -> None:
        state = _sample_state()
        fake_client = MagicMock()
        fake_client.__enter__.return_value = fake_client
        fake_client.driver = MagicMock(current_url="https://spaceinvasion.bitmeup.com/indexGame.es?sid=abc")
        fake_client.read_full_snapshot.return_value = state
        fake_client.navigate_menu.return_value = "<html>ok</html>"

        from backend.runtime.bridge import UI_DIR

        ui_tmp: tempfile.TemporaryDirectory[str] | None = None
        ui_dir_override: Path | None = None
        if not (UI_DIR / "index.html").is_file():
            ui_tmp = tempfile.TemporaryDirectory(prefix="si_test_ui_")
            ui_dir_override = Path(ui_tmp.name)
            (ui_dir_override / "index.html").write_text(
                "<!doctype html><html><title>SpaceInvasion Control</title><body></body></html>",
                encoding="utf-8",
            )
            (ui_dir_override / "styles.css").write_text("body { margin: 0; }\n", encoding="utf-8")
            (ui_dir_override / "app.js").write_text("console.log('test');\n", encoding="utf-8")

        bridge = GameApiBridge(
            debug_port=9222,
            log_dir=None,
            client_factory=lambda _port: fake_client,
            ensure_session_fn=lambda: None,
        )
        server = create_api_server(bridge, host="127.0.0.1", port=0, ui_dir=ui_dir_override)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        try:
            api = GameApiClient(base_url=f"http://127.0.0.1:{port}")
            with patch("backend.session.browser.is_debug_port_open", return_value=True):
                h = api.health()
            self.assertTrue(h["ok"])
            self.assertTrue(h["in_game"])

            got_state = api.get_state()
            self.assertEqual(got_state.planets[0].coords, "02:380:12")

            plan_res = api.send_command({"command": "plan"})
            self.assertTrue(plan_res["ok"])
            self.assertEqual(plan_res["actions"][0]["target_id"], FUSION_PLANT)

            nav_res = api.send_command({"command": "navigate", "action": "internalResearch"})
            self.assertEqual(nav_res["action"], "internalResearch")

            cfg_res = api.send_command({"command": "config"})
            self.assertTrue(cfg_res["ok"])
            self.assertIn("allow_research", cfg_res["config"])

            fs_res = api.send_command({"command": "fleetsave_plan"})
            self.assertTrue(fs_res["ok"])
            self.assertIn("escape_plan", fs_res)

            res_cmd = api.send_command({"command": "research", "research_id": 2, "dry_run": True})
            self.assertTrue(res_cmd["ok"])
            self.assertTrue(res_cmd["dry_run"])

            # Control UI static assets & /dashboard + bot_control + update_config
            import requests

            ui_html = requests.get(f"http://127.0.0.1:{port}/", timeout=5)
            self.assertEqual(ui_html.status_code, 200)
            self.assertIn("SpaceInvasion Control", ui_html.text)
            ui_css = requests.get(f"http://127.0.0.1:{port}/styles.css", timeout=5)
            self.assertEqual(ui_css.status_code, 200)
            ui_js = requests.get(f"http://127.0.0.1:{port}/app.js", timeout=5)
            self.assertEqual(ui_js.status_code, 200)
            self.assertIn("no-store", ui_html.headers.get("Cache-Control", ""))

            ver = requests.get(f"http://127.0.0.1:{port}/ui-version", timeout=5).json()
            self.assertTrue(ver["ok"])
            self.assertTrue(ver["ui_version"])
            self.assertTrue(ver["code_version"])
            self.assertTrue(ver["css_version"])
            self.assertTrue(ver["server_boot_id"])

            ctrl = api.send_command({"command": "bot_control", "paused": True, "mode_override": "dry-run"})
            self.assertTrue(ctrl["bot_control"]["paused"])
            self.assertEqual(ctrl["bot_control"]["mode_override"], "dry-run")
            self.assertTrue(api.get_bot_control()["paused"])

            tick_res = api.send_command({"command": "tick_once", "dry_run": True})
            self.assertTrue(tick_res["ok"])
            self.assertTrue(tick_res["dry_run"])

            with patch("backend.session.browser.is_debug_port_open", return_value=True):
                requests.get(f"http://127.0.0.1:{port}/dashboard?refresh=0", timeout=5)
                bridge.wait_for_snapshot_rebuild()
                dash = requests.get(f"http://127.0.0.1:{port}/dashboard?refresh=0", timeout=5).json()
            self.assertTrue(dash["ok"])
            self.assertTrue(dash["bot_control"]["paused"])
            self.assertIsNotNone(dash["state"])
            self.assertGreaterEqual(len(dash["plan"]), 1)
            self.assertIn("ranking", dash)
            self.assertIn("buildings_eta", dash)
            self.assertIn("combat", dash)
            self.assertIn("db_summary", dash)
            self.assertEqual(len(dash["buildings_eta"]["buildings"]), 21)
            self.assertEqual(len(dash["ranking"]["horizons"]), 5)

            eta_cmd = api.send_command({"command": "buildings_eta"})
            self.assertTrue(eta_cmd["ok"])
            self.assertEqual(len(eta_cmd["buildings_eta"]["researches"]), 15)

            sim_cmd = api.send_command(
                {
                    "command": "simulate_combat",
                    "attacker_ships": {"s4": 20, "s1": 4},
                    "defender_defense": {"d1": 2},
                    "target_resources": {"pig_iron": 10000, "metal": 10000},
                }
            )
            self.assertTrue(sim_cmd["ok"])
            self.assertTrue(sim_cmd["simulation"]["safe_to_attack"])

            self.assertIn("current", dash["ranking"])
            self.assertGreater(dash["ranking"]["current"]["estimated_points"], 0)

            with tempfile.TemporaryDirectory() as tmp_cfg:
                bridge.config_path = Path(tmp_cfg) / "config.json"
                upd = api.send_command({"command": "update_config", "config": {"merchant_mode": True}})
                self.assertTrue(upd["config"]["merchant_mode"])
                self.assertTrue(bridge.config_path.exists())

            with self.assertRaises(GameApiError):
                api.send_command({"command": "navigate", "action": "invalidAction"})

            with self.assertRaises(GameApiError):
                api.send_command({"command": "unknown_cmd"})

            # Commander tick over HTTP in dry-run mode
            cmd_state, actual, actual_res, next_act, outcomes = commander.run_commander_tick(
                api, live=False, max_actions=1
            )
            self.assertEqual(cmd_state.universe_id, 31)
            self.assertIsNotNone(actual)
            self.assertEqual(actual.target_id, FUSION_PLANT)
            self.assertTrue(outcomes[0]["dry_run"])
            self.assertFalse(outcomes[0]["executed"])
            self.assertIn("[DRY-RUN]", actual_res["message"])
            self.assertIsNotNone(next_act)
        finally:
            server.shutdown()
            server.server_close()
            if ui_tmp is not None:
                ui_tmp.cleanup()

    def test_redact_sensitive_masks_sid_tokens(self) -> None:
        raw = {"action_href": "indexInternal.es?action=internalBuildItem&buildingID=1&sid=3efba2684bd7f4dc"}
        sanitized = redact_sensitive(raw)
        self.assertEqual(
            sanitized["action_href"],
            "indexInternal.es?action=internalBuildItem&buildingID=1&sid=REDACTED",
        )

    def test_commander_maps_throttle_building_command_payload(self) -> None:
        from backend.core.model import PlannedAction

        act = PlannedAction(
            priority="P1",
            kind="THROTTLE_BUILDING",
            planet_id=12476,
            planet_coords="02:380:12",
            target_id=2,
            target_name="Blast furnace 0%",
            target_level=0,
            reason="Pause Blast furnace to boost Pig iron",
            executable_now=True,
        )
        payload = commander._action_to_command_payload(act, dry_run=False)
        self.assertEqual(payload["command"], "throttle_building")
        self.assertEqual(payload["building_id"], 2)
        self.assertEqual(payload["percentage"], 0)
        self.assertFalse(payload["dry_run"])

        scan_act = PlannedAction(
            priority="P2",
            kind="SCAN_GALAXY",
            planet_id=12476,
            planet_coords="02:380:12",
            target_name="Galaxy [02:380]",
            reason="Scan system",
            executable_now=True,
        )
        scan_payload = commander._action_to_command_payload(scan_act, dry_run=False)
        self.assertEqual(scan_payload["command"], "scan_galaxy")
        self.assertEqual(scan_payload["galaxy"], 2)
        self.assertEqual(scan_payload["system"], 380)

        atk_act = PlannedAction(
            priority="P2",
            kind="ATTACK",
            planet_id=12476,
            planet_coords="02:380:12",
            target_name="02:380:04 (Sleepy)",
            reason="Raid inactive",
            executable_now=True,
        )
        atk_payload = commander._action_to_command_payload(atk_act, dry_run=True)
        self.assertEqual(atk_payload["command"], "attack")
        self.assertEqual(atk_payload["target_coords"], "02:380:04")
        self.assertTrue(atk_payload["dry_run"])

    def test_scan_galaxy_and_attack_api_commands(self) -> None:
        state = _sample_state()
        gal_html = '<table><tr><td>4</td><td><span class="galaxy_yellow">Idle</span></td><td>Sleeper</td></tr></table>'
        fake_client = MagicMock()
        fake_client.__enter__.return_value = fake_client
        fake_client.driver = MagicMock(current_url="https://spaceinvasion.bitmeup.com/indexGame.es?sid=abc")
        fake_client.read_full_snapshot.return_value = state
        fake_client.open_galaxy.return_value = gal_html
        fake_client.navigate_menu.return_value = gal_html

        bridge = GameApiBridge(
            debug_port=9222,
            log_dir=None,
            client_factory=lambda _port: fake_client,
            ensure_session_fn=lambda: None,
        )
        scan_res = bridge.handle_command({"command": "scan_galaxy", "dry_run": False})
        self.assertTrue(scan_res["executed"])
        self.assertIn("02:380", scan_res["message"])
        self.assertTrue(any(t["coords"] == "02:380:04" for t in bridge.ctx.raid_targets))

        atk_res = bridge.handle_command({"command": "attack", "target_coords": "02:380:04", "dry_run": False})
        self.assertFalse(atk_res["executed"])
        self.assertIn("allow_raids", atk_res["message"])

    def test_ui_version_detects_css_and_code_changes(self) -> None:
        from backend.runtime.bridge import compute_ui_assets_state

        with tempfile.TemporaryDirectory() as tmp:
            ui_dir = Path(tmp)
            (ui_dir / "index.html").write_text("<html>v1</html>", encoding="utf-8")
            (ui_dir / "app.js").write_text("console.log(1);", encoding="utf-8")
            (ui_dir / "styles.css").write_text("body{color:#fff;}", encoding="utf-8")

            s1 = compute_ui_assets_state(ui_dir)
            (ui_dir / "styles.css").write_text("body{color:#16ec98;background:#000;}", encoding="utf-8")
            s2 = compute_ui_assets_state(ui_dir)
            self.assertEqual(s1["code_version"], s2["code_version"])
            self.assertNotEqual(s1["css_version"], s2["css_version"])
            self.assertNotEqual(s1["ui_version"], s2["ui_version"])

            (ui_dir / "app.js").write_text("console.log('reloaded');", encoding="utf-8")
            s3 = compute_ui_assets_state(ui_dir)
            self.assertNotEqual(s2["code_version"], s3["code_version"])

    def test_update_config_validation_and_executor_sync(self) -> None:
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
                invalid_patches = [
                    {"planner_mode": "bogus"},
                    {"planner_mode": ""},
                    {"planner_mode": "   "},
                    {"planner_mode": None},
                    {"planner_mode": False},
                    {"planner_mode": 123},
                    {"ga_population_size": 3},
                    {"ga_population_size": 201},
                    {"ga_population_size": True},
                    {"ga_population_size": 12.5},
                    {"ga_population_size": "abc"},
                    {"ga_generations": 0},
                    {"ga_generations": 201},
                    {"ga_generations": False},
                    {"ga_generations": 2.5},
                    {"ga_mutation_rate": -0.01},
                    {"ga_mutation_rate": 1.01},
                    {"ga_mutation_rate": True},
                    {"ga_mutation_rate": "bad"},
                    {"max_actions_per_hour": 0},
                    {"max_actions_per_hour": -5},
                    {"max_actions_per_hour": True},
                    {"max_actions_per_hour": 3.5},
                ]
                for bad in invalid_patches:
                    resp = requests.post(
                        f"{base}/command",
                        json={"command": "update_config", "config": bad},
                        timeout=5,
                    )
                    self.assertEqual(resp.status_code, 400, msg=f"Expected 400 for {bad!r}, got {resp.status_code}")
                    self.assertFalse(resp.json()["ok"])
                    self.assertEqual(bridge.strategy_config.planner_mode, "priority")
                    self.assertEqual(bridge._live_executor.max_actions_per_hour, 60)
                    self.assertEqual(bridge._dry_executor.max_actions_per_hour, 60)

                # NaN rejected when sent as string or float
                resp_nan = requests.post(
                    f"{base}/command",
                    json={"command": "update_config", "config": {"ga_mutation_rate": "NaN"}},
                    timeout=5,
                )
                self.assertEqual(resp_nan.status_code, 400)

                # Invalid per-request planner_mode on plan rejected with 400
                for bad_mode in ("bogus", "", "   ", 123, False):
                    r_bad_plan = requests.post(
                        f"{base}/command",
                        json={"command": "plan", "planner_mode": bad_mode},
                        timeout=5,
                    )
                    self.assertEqual(r_bad_plan.status_code, 400, msg=f"bad_mode={bad_mode!r}")

                # Valid update_config persists & syncs both live and dry executors
                good_resp = requests.post(
                    f"{base}/command",
                    json={
                        "command": "update_config",
                        "config": {
                            "planner_mode": "ai_planner",
                            "ga_population_size": 16,
                            "ga_generations": 4,
                            "ga_mutation_rate": 0.2,
                            "max_actions_per_hour": 12,
                            "allow_raids": True,
                            "allow_fleetsave": True,
                        },
                    },
                    timeout=5,
                )
                self.assertEqual(good_resp.status_code, 200, good_resp.text)
                cfg_out = good_resp.json()["config"]
                self.assertEqual(cfg_out["planner_mode"], "ai_planner")
                self.assertEqual(cfg_out["ga_population_size"], 16)
                self.assertEqual(cfg_out["ga_generations"], 4)
                self.assertEqual(cfg_out["max_actions_per_hour"], 12)
                self.assertEqual(bridge._live_executor.max_actions_per_hour, 12)
                self.assertEqual(bridge._dry_executor.max_actions_per_hour, 12)
                self.assertTrue(bridge._live_executor.allow_raids)
                self.assertTrue(bridge._dry_executor.allow_raids)
                self.assertTrue(bridge._live_executor.allow_fleetsave)
                self.assertTrue(bridge._dry_executor.allow_fleetsave)
            finally:
                server.shutdown()
                server.server_close()

    def test_iteration3_config_parity_simulate_combat_command_bounds_and_sid_redaction(self) -> None:
        import requests
        from backend.session.auth import SpaceInvasionAuthError
        from backend.session.client import RateLimitError

        secret_plain = "rawToken_ABC987"
        secret_enc = "encTok_999"
        state = _sample_state()
        nav_html = (
            f"<html><body>"
            f'<a href="indexInternal.es?action=internalHome&next=foo%3Fsid%3D{secret_enc}%26bar%3D1">Home</a>'
            f'<a href="indexInternal.es?sid%3D{secret_enc}&action=internalBuildings">Bld</a>'
            f'<a href="indexInternal.es?action=internalResearch&SID={secret_plain}">Res</a>'
            f"</body></html>"
        )
        fake_client = MagicMock()
        fake_client.__enter__.return_value = fake_client
        fake_client.driver = MagicMock(
            current_url=f"https://spaceinvasion.bitmeup.com/indexGame.es?sid={secret_plain}",
            page_source=nav_html,
        )
        fake_client.read_full_snapshot.return_value = state
        fake_client.navigate_menu.return_value = nav_html

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_path = tmp_path / "config.json"
            logs_dir = tmp_path / "logs"
            db_path = tmp_path / "state" / "backend.db"
            bridge = GameApiBridge(
                debug_port=9222,
                config_path=cfg_path,
                log_dir=logs_dir,
                db_path=db_path,
                client_factory=lambda _port: fake_client,
                ensure_session_fn=lambda: None,
            )
            server = create_api_server(bridge, host="127.0.0.1", port=0)
            port = server.server_address[1]
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                base = f"http://127.0.0.1:{port}"

                # 1) Config parity: fleet_save_fuel_reserve_spice int-only + min_free_fields_warning >= 1
                r_set = requests.post(
                    f"{base}/command",
                    json={"command": "update_config", "config": {"fleet_save_fuel_reserve_spice": 750}},
                    timeout=5,
                )
                self.assertEqual(r_set.status_code, 200)
                self.assertEqual(r_set.json()["config"]["fleet_save_fuel_reserve_spice"], 750)

                for bad_cfg in (
                    {"fleet_save_fuel_reserve_spice": "100.5"},
                    {"fleet_save_fuel_reserve_spice": 100.9},
                    {"min_free_fields_warning": 0},
                ):
                    r_bad = requests.post(
                        f"{base}/command",
                        json={"command": "update_config", "config": bad_cfg},
                        timeout=5,
                    )
                    self.assertEqual(r_bad.status_code, 400, msg=f"bad_cfg={bad_cfg!r}: {r_bad.text}")
                    self.assertEqual(bridge.strategy_config.fleet_save_fuel_reserve_spice, 750)

                # 2) simulate_combat malformed types & non-finite safety_margin -> 400 (no 500 or Infinity JSON)
                bad_sims = [
                    {"command": "simulate_combat", "attacker_ships": [1]},
                    {"command": "simulate_combat", "attacker_ships": []},
                    {"command": "simulate_combat", "attacker_ships": {"s4": [1]}},
                    {"command": "simulate_combat", "defender_ships": {"s4": -1}},
                    {"command": "simulate_combat", "defender_defense": {"d1": True}},
                    {"command": "simulate_combat", "defender_researches": "r8"},
                    {"command": "simulate_combat", "target_resources": {"pig_iron": 1.5}},
                    {"command": "simulate_combat", "attacker_ships": {"s4": 10}, "safety_margin": None},
                    {"command": "simulate_combat", "attacker_ships": {"s4": 10}, "safety_margin": "Inf"},
                    {"command": "simulate_combat", "attacker_ships": {"s4": 10}, "safety_margin": "NaN"},
                    {"command": "simulate_combat", "attacker_ships": {"s4": 10}, "safety_margin": 1e308},
                ]
                for bad_sim in bad_sims:
                    r_sim = requests.post(f"{base}/command", json=bad_sim, timeout=5)
                    self.assertEqual(r_sim.status_code, 400, msg=f"bad_sim={bad_sim!r}: {r_sim.text}")

                def _forbid_nonfinite(tok: str) -> None:
                    raise AssertionError(f"Non-finite JSON constant emitted: {tok}")

                r_sim_ok = requests.post(
                    f"{base}/command",
                    json={"command": "simulate_combat", "attacker_ships": {"s4": 20}},
                    timeout=5,
                )
                self.assertEqual(r_sim_ok.status_code, 200)
                parsed_ok = json.loads(r_sim_ok.text, parse_constant=_forbid_nonfinite)
                self.assertTrue(parsed_ok["ok"])

                # 3) Command ID/quantity bounds -> 400 (no 2**63 SQLite 500, no negative silent clamping)
                bad_cmds = [
                    {"command": "build_ship", "ship_id": 1, "quantity": 2**63, "dry_run": True},
                    {"command": "build_ship", "ship_id": -1, "quantity": 1, "dry_run": True},
                    {"command": "build_ship", "ship_id": 1, "quantity": 0, "dry_run": True},
                    {"command": "build_ship", "ship_id": 1, "quantity": -5, "dry_run": True},
                    {"command": "build", "building_id": -5, "dry_run": True},
                    {"command": "build", "building_id": 0, "dry_run": True},
                    {"command": "build", "building_id": 1, "planet_id": 0, "dry_run": True},
                    {"command": "build", "building_id": 1, "planet_id": 2**63, "dry_run": True},
                    {"command": "research", "research_id": -1, "dry_run": True},
                    {"command": "spy", "target_coords": "02:380:04", "quantity": -5, "dry_run": True},
                    {"command": "spy", "target_coords": "02:380:04", "quantity": 0, "dry_run": True},
                    {"command": "throttle_building", "building_id": -1, "percentage": 50, "dry_run": True},
                    {"command": "throttle_building", "building_id": 2, "percentage": -50, "dry_run": True},
                    {"command": "throttle_building", "building_id": 2, "percentage": 110, "dry_run": True},
                    {"command": "navigate", "action": "internalGalaxy", "galaxy": 1001},
                    {"command": "scan_galaxy", "system": 1001, "dry_run": True},
                ]
                for bad_cmd in bad_cmds:
                    r_cmd = requests.post(f"{base}/command", json=bad_cmd, timeout=5)
                    self.assertEqual(r_cmd.status_code, 400, msg=f"bad_cmd={bad_cmd!r}: {r_cmd.text}")

                # 4) Remaining sid leak vectors: navigate(include_html=True), URL-encoded sid%3D in menu, & HTTP error strings
                r_nav = requests.post(
                    f"{base}/command",
                    json={"command": "navigate", "action": "internalHome", "include_html": True},
                    timeout=5,
                )
                self.assertEqual(r_nav.status_code, 200)
                self.assertNotIn(secret_plain, r_nav.text)
                self.assertNotIn(secret_enc, r_nav.text)
                self.assertIn("sid%3DREDACTED", r_nav.json()["html"])

                # HTTP 429, 503, 500 error strings scrubbed across GET & POST + logs
                with patch.object(
                    bridge,
                    "handle_command",
                    side_effect=RateLimitError(
                        f"Throttled at https://spaceinvasion.bitmeup.com/indexGame.es?SID={secret_plain}&next=a%3Fsid%3D{secret_enc}",
                        retry_after=12.0,
                    ),
                ):
                    r_429 = requests.post(f"{base}/command", json={"command": "plan"}, timeout=5)
                self.assertEqual(r_429.status_code, 429)
                self.assertNotIn(secret_plain, r_429.text)
                self.assertNotIn(secret_enc, r_429.text)

                with patch.object(
                    bridge,
                    "handle_command",
                    side_effect=SpaceInvasionAuthError(
                        f"Session lost at https://spaceinvasion.bitmeup.com/indexGame.es?sid={secret_plain}"
                    ),
                ):
                    r_503 = requests.post(f"{base}/command", json={"command": "plan"}, timeout=5)
                self.assertEqual(r_503.status_code, 503)
                self.assertNotIn(secret_plain, r_503.text)
                self.assertIn("sid=REDACTED", r_503.json()["error"])

                with patch.object(
                    bridge,
                    "handle_command",
                    side_effect=RuntimeError(f"Unexpected err ?sid%3D{secret_enc}"),
                ):
                    r_500 = requests.post(f"{base}/command", json={"command": "plan"}, timeout=5)
                self.assertEqual(r_500.status_code, 500)
                self.assertNotIn(secret_enc, r_500.text)

                with patch.object(
                    bridge,
                    "dashboard",
                    side_effect=SpaceInvasionAuthError(f"Auth expired ?SID={secret_plain}"),
                ):
                    r_get_503 = requests.get(f"{base}/dashboard", timeout=5)
                self.assertEqual(r_get_503.status_code, 503)
                self.assertNotIn(secret_plain, r_get_503.text)

                for log_file in logs_dir.glob("game_api.*"):
                    log_txt = log_file.read_text(encoding="utf-8")
                    self.assertNotIn(secret_plain, log_txt)
                    self.assertNotIn(secret_enc, log_txt)
            finally:
                server.shutdown()
                server.server_close()
                if bridge._db is not None:
                    bridge._db.close()

    def test_unnormalized_coords_api_guards_external_research_cancel_and_deep_sid_redaction(self) -> None:
        from backend.runtime.bridge._helpers import redact_api_payload as _redact_api_payload
        from backend.core.model import ResearchOffer
        from dataclasses import replace
        from backend.planner.heuristics import plan_actions

        # 1. BUG-08: Multi-encoded sid%253D, JSON "sid": "...", and dict/Mapping "sid"/"SID" redaction
        sec_enc = "DOUBLE_ENC_SECRET_991"
        sec_json = "JSON_KEY_SECRET_992"
        sec_dict = "DICT_SECRET_993"
        for fn in (redact_sensitive, _redact_api_payload):
            out = fn(
                {
                    "sid": sec_dict,
                    "SID": sec_dict,
                    "url": f"https://uni1.test/index.php?sid%253D{sec_enc}",
                    "json_txt": json.dumps({"sid": sec_json, "token": "ok"}),
                    "single_q": f"{{'sid': '{sec_json}'}}",
                }
            )
            dumped = json.dumps(out)
            self.assertNotIn(sec_enc, dumped)
            self.assertNotIn(sec_json, dumped)
            self.assertNotIn(sec_dict, dumped)
            self.assertEqual(out["sid"], "REDACTED")
            self.assertEqual(out["SID"], "REDACTED")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_p = tmp_path / "cfg.json"
            cfg_p.write_text('{"allow_raids": true, "allow_pvp_in_az": false}', encoding="utf-8")
            p_own = PlanetState(
                planet_id=101,
                name="Home",
                coords="02:380:04",
                planet_type="normal",
                temperature=20,
                fields_used=20,
                fields_max=200,
                resources=Resources(200_000, 200_000, 200_000, 200_000),
                storage=Resources(500_000, 500_000, 500_000, 500_000),
                energy=EnergyBalance(500, 100),
                buildings={"b1": 4, "b8": 4, "b9": 2},
                ships={"s4": 20, "s1": 10, "s10": 5},
            )
            st0 = GameState(
                31,
                1,
                "u",
                1000.0,
                (p_own,),
                active_planet_id=101,
                researches={"r1": 1, "r2": 4, "r3": 2, "r4": 2},
            )
            fake_client = MagicMock()
            fake_client.__enter__.return_value = fake_client
            fake_client.read_full_snapshot.return_value = st0
            fake_client.read_planets_overview.return_value = st0
            fake_client.read_menu_status.return_value = ({}, None, None)

            bridge = GameApiBridge(
                client_factory=lambda _port: fake_client,
                config_path=cfg_p,
                db_path=tmp_path / "api.db",
                log_dir=tmp_path / "logs",
                ensure_session_fn=lambda: None,
            )
            try:
                assert bridge._db is not None
                # 2. BUG-01: Unnormalized "2:380:4" blocked on own planet, "2:380:9" blocked on blue, "2:380:11" exempt
                from backend.parsing.models import GalaxySlot

                bridge._db.record_galaxy_slots(
                    [
                        GalaxySlot("02:380:09", 9, "BlueTarget", "VacOwner", "blue"),
                        GalaxySlot("02:380:11", 11, "IdleTarget", "Sleeper", "yellow"),
                    ],
                    ts=1000.0,
                )
                bridge.ctx.raid_targets = bridge.state_cache.enrich_raid_targets(bridge._db.get_spy_targets(limit=100))
                bridge.ctx.last_state = st0
                bridge.ctx.last_snapshot_at = 1e12

                own_spy = bridge.handle_command({"command": "spy", "target_coords": "2:380:4", "dry_run": False})
                self.assertFalse(own_spy["executed"])
                self.assertIn("own planets", own_spy["message"])

                own_atk = bridge.handle_command({"command": "attack", "target_coords": "2:380:4", "dry_run": False})
                self.assertFalse(own_atk["executed"])
                self.assertIn("own planets", own_atk["message"])

                blue_atk = bridge.handle_command({"command": "attack", "target_coords": "2:380:9", "dry_run": False})
                self.assertFalse(blue_atk["executed"])
                self.assertIn("protected", blue_atk["message"].lower())

                # 3. BUG-04: External research cancel clears active AND restores can_research on unlocked affordable offers
                r2_active = ResearchOffer(
                    2,
                    "r2",
                    "Energy technology",
                    4,
                    5,
                    Resources(0, 6400, 12800, 6400),
                    False,
                    "In research (Cancel)",
                    None,
                    active=True,
                )
                r1_busy = ResearchOffer(
                    1,
                    "r1",
                    "Mining technology",
                    1,
                    2,
                    Resources(400, 200, 0, 0),
                    False,
                    "Research queue busy",
                    None,
                    active=False,
                )
                r11_locked = ResearchOffer(
                    11,
                    "r11",
                    "Particle technology",
                    0,
                    1,
                    Resources(1000, 1000, 1000, 0),
                    False,
                    "Unavailable",
                    None,
                    active=False,
                )
                r4_busy = ResearchOffer(
                    4,
                    "r4",
                    "Rocket engine",
                    2,
                    3,
                    Resources(2000, 1000, 500, 0),
                    False,
                    "Research queue busy",
                    None,
                    active=False,
                )
                bridge.ctx.last_state = replace(st0, research_offers=(r2_active, r1_busy, r11_locked, r4_busy))
                merged = bridge.state_cache.merge_cached_offers(replace(st0, research_offers=(), active_queues=()))
                by_rid = {o.research_id: o for o in merged.research_offers}
                self.assertFalse(by_rid[2].active)
                self.assertTrue(by_rid[2].can_research)
                self.assertTrue(by_rid[1].can_research)
                self.assertTrue(by_rid[4].can_research)
                self.assertFalse(by_rid[11].can_research)
                self.assertTrue(
                    bridge.plan_assembly.find_research_action(merged, 2, 101, allow_live_verify=True).executable_now
                )
                self.assertFalse(
                    any(a.kind == "RESEARCH" and a.executable_now for a in plan_actions(bridge.ctx.last_state))
                )
                acts_after_cancel = plan_actions(merged)
                self.assertTrue(
                    any(a.kind == "RESEARCH" and a.executable_now and a.target_id == 4 for a in acts_after_cancel)
                )

                # GAP-01 & GAP-03: Attack target ranked past top-100 _raid_targets still blocked via DB lookup,
                # corrupt DB JSON fields do not crash attack, and externally canceled zero-cost ResearchOffer
                # restores real catalog cost for both affordable and unaffordable offers.
                many_yellow = [
                    GalaxySlot(f"05:{idx:03d}:01", 1, f"Farm{idx}", f"Idle{idx}", "yellow") for idx in range(1, 106)
                ]
                many_yellow.append(GalaxySlot("09:009:09", 9, "DeepBlue", "VacDeep", "blue"))
                bridge._db.record_galaxy_slots(many_yellow, ts=2000.0)
                from tests.pg_harness import run_pg_exec

                run_pg_exec(
                    bridge._db,
                    "UPDATE spy_targets SET pig_iron=0, spice=100, "
                    'fleet_json=\'{"s1": "bad"}\', defense_json=\'{"d1": "bad"}\' '
                    "WHERE coords='05:001:01'",
                )
                bridge.ctx.raid_targets = bridge.state_cache.enrich_raid_targets(bridge._db.get_spy_targets(limit=100))
                self.assertFalse(any(r.get("coords") == "09:009:09" for r in bridge.ctx.raid_targets))
                deep_blue_atk = bridge.handle_command({"command": "attack", "target_coords": "9:9:9", "dry_run": False})
                self.assertFalse(deep_blue_atk["executed"])
                self.assertIn("protected", deep_blue_atk["message"].lower())
                corrupt_dry_atk = bridge.handle_command(
                    {"command": "attack", "target_coords": "5:1:1", "dry_run": True}
                )
                self.assertFalse(corrupt_dry_atk["executed"])

                # GAP-03: Zero-cost active ResearchOffer after external cancel restores true catalog cost
                from backend.planner.eta import compute_action_eta
                from backend.core.model import ResearchOffer

                p_lab = replace(
                    st0.planets[0],
                    buildings={**st0.planets[0].buildings, "b8": 2},
                    resources=Resources(3000, 1000, 2000, 500),
                )
                st_lab = replace(st0, planets=(p_lab,), researches={"r1": 1, "r2": 4})
                r1_zero_active = ResearchOffer(
                    1, "r1", "Mining technology", 1, 2, Resources(), False, "In research (Cancel)", None, active=True
                )
                r2_zero_unaffordable = ResearchOffer(
                    2, "r2", "Energy technology", 4, 5, Resources(), False, "Research queue busy", None, active=False
                )
                bridge.ctx.last_state = replace(st_lab, research_offers=(r1_zero_active, r2_zero_unaffordable))
                merged_cost = bridge.state_cache.merge_cached_offers(
                    replace(st_lab, research_offers=(), active_queues=())
                )
                by_id_cost = {o.research_id: o for o in merged_cost.research_offers}
                self.assertFalse(by_id_cost[1].cost.is_zero())
                self.assertTrue(by_id_cost[1].can_research)
                self.assertFalse(by_id_cost[2].cost.is_zero())
                self.assertFalse(by_id_cost[2].can_research)
                self.assertEqual(by_id_cost[2].status_text, "Not enough resources")
                eta_unaff = compute_action_eta(
                    merged_cost,
                    {
                        "kind": "RESEARCH",
                        "planet_id": p_lab.planet_id,
                        "target_id": 2,
                        "target_name": "Energy technology",
                        "target_level": 5,
                        "cost": by_id_cost[2].cost,
                    },
                )
                self.assertNotEqual(eta_unaff["wait_eta"], "Ready")
                self.assertIn(eta_unaff["eta_bottleneck"], ("metal", "kryptonite", "spice"))
            finally:
                bridge._db.close()

    def test_r8_client_keepalive_commander_action_redaction_and_api_float_huge_int_guards(self) -> None:
        from http.server import BaseHTTPRequestHandler, HTTPServer
        import json
        import requests
        import commander
        from backend.runtime.api.http_server import create_api_server
        from backend.runtime.api.validation import ApiRequestError
        from backend.runtime.bridge import GameApiBridge
        from backend.runtime.commander_client import (
            GameApiClient,
            GameApiError,
        )
        from backend.core.model import PlannedAction

        # 1. GameApiClient held-exception Keep-Alive HTTP/1.1 shutdown check
        class _ApiErrKeepAlive(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:
                return

            def do_GET(self) -> None:
                body = json.dumps({"ok": False, "error": "boom"}, allow_nan=False).encode("utf-8")
                self.send_response(500)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(body)

        ka_srv = HTTPServer(("127.0.0.1", 0), _ApiErrKeepAlive)
        ka_thread = threading.Thread(target=ka_srv.serve_forever, daemon=True)
        ka_thread.start()
        held_api_exc: Exception | None = None
        try:
            try:
                with GameApiClient(base_url=f"http://127.0.0.1:{ka_srv.server_address[1]}") as cli:
                    cli.health()
                self.fail("Expected GameApiError")
            except GameApiError as exc:
                held_api_exc = exc

            sd_th = threading.Thread(target=ka_srv.shutdown, daemon=True)
            sd_th.start()
            sd_th.join(timeout=1.5)
            self.assertFalse(sd_th.is_alive(), "HTTPServer.shutdown() deadlocked while GameApiError retained")
            self.assertIsNotNone(held_api_exc)
        finally:
            held_api_exc = None
            ka_srv.shutdown()
            ka_srv.server_close()
            ka_thread.join(timeout=2.0)

        # 2. commander.run_commander_tick waiting fallback must redact action dict (incl. reason/action_href/target_name)
        wait_act = PlannedAction(
            priority="P2",
            kind="BUILD",
            planet_id=101,
            planet_coords="01:001:01",
            target_name="Mine ?sid=R8_WAIT_NAME",
            reason="Wait ?sid=R8_WAIT_REASON",
            action_href="indexInternal.es?action=internalBuildings&sid=R8_WAIT_HREF",
            executable_now=False,
        )
        fake_api = MagicMock(spec=GameApiClient)
        fake_api.get_state.return_value = _sample_state()
        with patch("commander.plan_actions", return_value=[wait_act]):
            _, _, actual_res, _, outcomes = commander.run_commander_tick(fake_api, live=False, max_actions=1)
        self.assertIsNotNone(actual_res)
        assert actual_res is not None
        serialized = json.dumps(actual_res, allow_nan=False)
        for secret_tok in ("R8_WAIT_NAME", "R8_WAIT_REASON", "R8_WAIT_HREF"):
            self.assertNotIn(secret_tok, serialized)
        self.assertIn("REDACTED", actual_res["action"]["reason"])
        self.assertIn("REDACTED", actual_res["action"]["action_href"])
        self.assertEqual(outcomes[0]["action"], actual_res["action"])

        # 3. API HTTP Arabic-Indic float 400 + direct handle_command 10**5000 ApiRequestError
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
                for bad_float_cmd in (
                    {"command": "update_config", "config": {"storage_warn_ratio": "\u0660.\u0665"}},
                    {"command": "simulate_combat", "attacker_ships": {"s4": 1}, "safety_margin": "\u0662"},
                ):
                    resp = requests.post(f"{base}/command", json=bad_float_cmd, timeout=5)
                    self.assertEqual(resp.status_code, 400, msg=resp.text)
                    self.assertFalse(resp.json()["ok"])

                for huge_cmd in (
                    {"command": 10**5000},
                    {"command": "plan", "planner_mode": 10**5000},
                    {"command": "navigate", "action": 10**5000},
                    {"command": "spy", "target_coords": 10**5000},
                    {"command": "attack", "target_coords": 10**5000},
                    {"command": "fleetsave_plan", "target_coords": 10**5000},
                ):
                    with self.assertRaises(ApiRequestError):
                        bridge.handle_command(huge_cmd)

                fs_ok = bridge.handle_command({"command": "fleetsave_plan", "target_coords": None})
                self.assertTrue(fs_ok["ok"])
            finally:
                server.shutdown()
                server.server_close()
                t_srv.join(timeout=5.0)
                bridge.close()

    def test_r10_bridge_ports_budgets_health_control_redaction_and_retry_after(self) -> None:
        import ast
        import tempfile
        import threading
        import requests
        from pathlib import Path
        from backend.runtime.api.http_server import create_api_server
        from backend.runtime.api.validation import ApiRequestError
        from backend.runtime.bridge import GameApiBridge
        from backend.session.client import RateLimitError
        import commander

        # Verify commander.py and backend/runtime/commander_client.py remain 100% selenium-free
        for fname in ("bin/commander.py", "backend/runtime/commander_client.py"):
            tree = ast.parse(Path(fname).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    self.assertFalse(any("selenium" in a.name for a in node.names), fname)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    self.assertNotIn("selenium", node.module, fname)

        self.assertEqual(commander.compute_rate_limit_backoff("retry after \u0669\u0660s"), 45.0)
        self.assertIsNone(commander.compute_rate_limit_backoff("\u0669\u0660s"))

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            b_zero = GameApiBridge(
                debug_port=0,
                max_actions_per_hour=0,
                log_dir=None,
                config_path=tp / "cfg0.json",
            )
            b_huge = GameApiBridge(
                debug_port=10**5000,
                max_actions_per_hour=10**5000,
                log_dir=None,
                config_path=tp / "cfg1.json",
            )
            try:
                self.assertEqual(b_zero.debug_port, 0)
                h0 = b_zero.health()
                self.assertEqual(h0["debug_port"], 0)
                self.assertEqual(h0["remaining_hourly_actions"], 0)
                self.assertEqual(b_huge.debug_port, 65535)
                self.assertLessEqual(b_huge.health()["remaining_hourly_actions"], 1_000_000)

                b_zero.ctx.last_url = "https://uni/?sid=HEALTH_SECRET_1"
                b_zero.ctx.bot_control["password"] = b"HEALTH_PW_2"
                b_zero.ctx.scanned_systems["01:001"] = float("nan")
                b_zero.ctx.throttle_timestamps[10**5000] = float("inf")
                h_sec = b_zero.health()
                c_sec = b_zero.get_bot_control()
                cmd_ctrl = b_zero.handle_command({"command": "bot_control"})
                for payload in (h_sec, c_sec, cmd_ctrl):
                    dumped = json.dumps(payload, allow_nan=False)
                    self.assertNotIn("HEALTH_SECRET_1", dumped)
                    self.assertNotIn("HEALTH_PW_2", dumped)
            finally:
                b_zero.close()
                b_huge.close()

            class _RateLimitedClient:
                def __init__(self, _port: int) -> None:
                    self.driver = type("_Drv", (), {"current_url": "https://uni/?sid=RL_URL_SEC"})()

                def __enter__(self) -> "_RateLimitedClient":
                    return self

                def __exit__(self, *_a: object) -> None:
                    return None

                def ensure_in_game(self, **_kw: object) -> None:
                    err = RateLimitError("throttle ?sid=RL_ERR_SEC", retry_after=10)
                    err.retry_after = 10**5000  # type: ignore[assignment]
                    raise err

                def read_full_snapshot(self, **_kw: object) -> object:
                    err = RateLimitError("throttle ?sid=RL_ERR_SEC", retry_after=10)
                    err.retry_after = 10**5000  # type: ignore[assignment]
                    raise err

            b_rl = GameApiBridge(
                debug_port=0,
                log_dir=None,
                config_path=tp / "cfgrl.json",
                client_factory=_RateLimitedClient,
                ensure_session_fn=lambda: None,
            )
            srv = create_api_server(b_rl, host="127.0.0.1", port=0)
            t_srv = threading.Thread(target=srv.serve_forever, daemon=True)
            t_srv.start()
            try:
                base = f"http://127.0.0.1:{srv.server_port}"
                r429 = requests.post(f"{base}/command", json={"command": "plan"}, timeout=5)
                self.assertEqual(r429.status_code, 429)
                self.assertEqual(r429.headers.get("Retry-After"), "3600")
                body = r429.json()
                self.assertEqual(body["retry_after"], 3600.0)
                self.assertNotIn("RL_ERR_SEC", json.dumps(body, allow_nan=False))
            finally:
                srv.shutdown()
                srv.server_close()
                t_srv.join(timeout=5.0)
                b_rl.close()

    def test_r13_client_redaction_pathlike_compound_secrets_and_commander_nested_exc(self) -> None:
        import os
        import subprocess
        import sys
        from types import SimpleNamespace
        from backend.core.redaction import redact_sensitive
        from backend.runtime import commander_client as cc
        import backend.runtime.bridge._helpers as api_mod
        from backend.runtime.cli_support import safe_cli_str

        class _RaiseFspath:
            def __fspath__(self) -> str:
                raise RuntimeError("fspath boom ?password=CC_FS_PW")

        class _SelfPath:
            def __fspath__(self) -> "_SelfPath":
                return self

        self.assertNotIn("CC_PATH_SID", safe_cli_str(Path("/tmp/?sid=CC_PATH_SID"), redact_fn=redact_sensitive))
        self.assertEqual(safe_cli_str(_RaiseFspath(), "fallback", redact_fn=redact_sensitive), "fallback")
        self.assertEqual(safe_cli_str(_SelfPath(), "fallback", redact_fn=redact_sensitive), "fallback")

        exc_300 = RuntimeError(10**5000, {"client_secret": "CC_300_" + ("X" * 300)})
        out_cc_exc = safe_cli_str(exc_300, redact_fn=redact_sensitive)
        self.assertNotIn("CC_300_", out_cc_exc)

        exc_1100 = RuntimeError(10**5000, {"password": "CMD_1100_" + ("X" * 1100)})
        out_cmd_exc = commander._safe_cmd_str(exc_1100)
        self.assertNotIn("CMD_1100_", out_cmd_exc)
        self.assertIn("REDACTED", out_cmd_exc)

        cyc = RuntimeError("cyc")
        cyc.args = (10**5000, cyc)
        self.assertIsInstance(safe_cli_str(cyc, redact_fn=redact_sensitive), str)
        self.assertIsInstance(commander._safe_cmd_str(cyc), str)
        self.assertIsInstance(api_mod.format_api_exception(cyc), str)

        with cc.GameApiClient() as cli:
            non_json_body = ("A" * 195) + "?sid=DECODE_TAIL_SID&client_secret=DECODE_CSEC&password=DECODE_PW"
            with self.assertRaises(cc.GameApiError) as ctx_500:
                cli._decode(
                    SimpleNamespace(
                        status_code=500,
                        text=non_json_body,
                        json=lambda: (_ for _ in ()).throw(ValueError("not json")),
                    )
                )
            for sec in ("DECODE_TAIL_SID", "DECODE_CSEC", "DECODE_PW"):
                self.assertNotIn(sec, str(ctx_500.exception))

            with self.assertRaises(cc.GameApiError) as ctx_400:
                cli._decode(
                    SimpleNamespace(
                        status_code=400,
                        text="",
                        json=lambda: {
                            "ok": False,
                            "error": 'Auth fail ?sid=JSON_ERR_SID&user_password=JSON_ERR_UPW Authorization: Bearer "JSON_Q_BEAR"',
                        },
                    )
                )
            for sec in ("JSON_ERR_SID", "JSON_ERR_UPW", "JSON_Q_BEAR"):
                self.assertNotIn(sec, str(ctx_400.exception))
            self.assertIn("REDACTED", str(ctx_400.exception))

        # Selenium-free import DAG invariant across commander, commander_client, logging_utils
        env = dict(os.environ)
        env["SPACEINVASION_NO_REEXEC"] = "1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; sys.path.insert(0, 'bin'); import commander, backend.runtime.commander_client, backend.runtime.logs; "
                "assert not any(m == 'selenium' or m.startswith('selenium.') for m in sys.modules)",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

        # api_server compound, Unicode, quoted/bracketed Bearer + zero false positives
        self.assertEqual(api_mod.scrub_api_str('Authorization: Bearer "SECRET"'), 'Authorization: Bearer "REDACTED"')
        self.assertEqual(api_mod.scrub_api_str("Authorization: Bearer [SECRET]"), "Authorization: Bearer [REDACTED]")
        self.assertEqual(api_mod.scrub_api_str("Bearer <SECRET>"), "Bearer <REDACTED>")
        self.assertEqual(
            api_mod.scrub_api_str("?s\u0130d=TURK_SID&?cook\u0130e=TURK_CK&?ap\u0131_key=TURK_AK"),
            "?s\u0130d=REDACTED&?cook\u0130e=REDACTED&?ap\u0131_key=REDACTED",
        )
        benign = "has_sid=false&has_password=true&no_secret=false&cookie_path=/tmp/c&token=abc&bsid=123"
        self.assertEqual(api_mod.scrub_api_str(benign), benign)

        red_payload = api_mod.redact_api_payload(
            {
                "client_secret": "API_CSEC",
                "user_password": "API_UPW",
                "bot_api_key": "API_BKEY",
                "session_cookie": "API_SCK",
                "session_sid": "API_SSID",
                "X-API-Key": "API_XAPI",
                "has_sid": False,
                "cookie_path": "/tmp/cookies.json",
                "token": "benign_tok",
            }
        )
        self.assertEqual(red_payload["has_sid"], False)
        self.assertEqual(red_payload["cookie_path"], "/tmp/cookies.json")
        self.assertEqual(red_payload["token"], "benign_tok")
        dumped_payload = json.dumps(red_payload, allow_nan=False)
        for sec in ("API_CSEC", "API_UPW", "API_BKEY", "API_SCK", "API_SSID", "API_XAPI"):
            self.assertNotIn(sec, dumped_payload)

    def test_r14_api_raid_throttle_stale_dry_run_lazy_offline_spio_and_cycles(self) -> None:
        import time
        from pathlib import Path
        from unittest.mock import patch
        import backend.runtime.bridge._helpers as api_mod
        from backend.session.auth import SpaceInvasionAuthError
        from backend.session.client import RateLimitError
        from backend.core.model import (
            BuildingOffer,
            EnergyBalance,
            GameState,
            PlanetState,
            ResearchOffer,
            Resources,
            UnitOffer,
        )

        # 1. api_server cycle/dag20/redaction/NaN/PathLike hardening
        cyc: list[object] = []
        cyc.append(cyc)
        self.assertEqual(api_mod.sanitize_finite_json(cyc), ["[Cycle]"])
        self.assertEqual(api_mod.sanitize_finite_json(float("nan")), 0.0)

        class _BoomPath:
            def __fspath__(self) -> str:
                raise RuntimeError("boom path")

        self.assertEqual(api_mod.sanitize_finite_json(_BoomPath()), "<unprintable>")

        dag_exc: BaseException = RuntimeError("Bearer API_DAG_SEC")
        for _ in range(20):
            dag_exc = RuntimeError(dag_exc, dag_exc, dag_exc, dag_exc)
        t0 = time.perf_counter()
        formatted = api_mod.format_api_exception(dag_exc)
        self.assertNotIn("API_DAG_SEC", formatted)
        self.assertLess((time.perf_counter() - t0) * 1000.0, 50.0)
        self.assertNotIn("API_UE_PW", api_mod.scrub_api_str("%22password%22%3A%22API_UE_PW%22"))
        self.assertNotIn("API_ESC_PW", api_mod.scrub_api_str('\\"password\\":\\"API_ESC_PW\\"'))

        # 2. _find_research_action / _find_ship_action reject raid + unknown ship; _find_build_action rejects stale offer even in live verify
        raid_p = PlanetState(
            planet_id=920,
            name="Raid",
            coords="02:380:20",
            planet_type="raid",
            temperature=10,
            fields_used=0,
            fields_max=50,
            resources=Resources(50_000, 50_000, 50_000, 50_000),
            storage=Resources(100_000, 100_000, 100_000, 100_000),
            energy=EnergyBalance(500, 100),
            buildings={"b8": 5, "b9": 5},
            ship_offers=(UnitOffer("ship", 4, "Small fighter", 0, Resources(3000, 1000, 0, 0), True, "ship[4]"),),
        )
        norm_p = PlanetState(
            planet_id=921,
            name="Norm",
            coords="02:380:21",
            planet_type="normal",
            temperature=25,
            fields_used=10,
            fields_max=200,
            resources=Resources(50_000, 50_000, 50_000, 50_000),
            storage=Resources(100_000, 100_000, 100_000, 100_000),
            energy=EnergyBalance(500, 100),
            buildings={"b1": 4},
            building_offers=(
                BuildingOffer(1, "Pig iron mine", 5, 6, Resources(100, 100, 0, 0), True, "Build", "?b=1"),
            ),
            ship_offers=(UnitOffer("ship", 4, "Small fighter", 0, Resources(3000, 1000, 0, 0), True, "ship[4]"),),
        )
        ast_p = PlanetState(
            planet_id=922,
            name="Ast",
            coords="02:380:22",
            planet_type="asteroid",
            temperature=10,
            fields_used=1,
            fields_max=20,
            resources=Resources(50_000, 50_000, 50_000, 50_000),
            storage=Resources(100_000, 100_000, 100_000, 100_000),
            energy=EnergyBalance(500, 100),
            buildings={"b1": 1, "b7": 1},
            building_offers=(
                BuildingOffer(8, "Research lab", 0, 1, Resources(500, 500, 500, 0), True, "Build", "?b=8"),
            ),
        )
        st = GameState(
            31,
            1,
            "u",
            time.time(),
            (raid_p, norm_p, ast_p),
            active_planet_id=921,
            research_offers=(
                ResearchOffer(2, "r2", "Energy technology", 0, 1, Resources(500, 500, 0, 0), True, "", "?r=2"),
            ),
        )

        with tempfile.TemporaryDirectory() as tmp:

            def _fail_factory(_port: int) -> object:
                raise AssertionError("should not open browser")

            with patch("time.time", return_value=time.time() - 601.0):
                bridge = GameApiBridge(
                    db_path=Path(tmp) / "bridge.db",
                    config_path=Path(tmp) / "missing_cfg.json",
                    log_dir=Path(tmp) / "logs",
                    client_factory=_fail_factory,
                    ensure_session_fn=lambda: None,
                )
            try:
                bridge.state_cache.record_state(
                    st,
                    fetched_buildings=True,
                    fetched_research=True,
                    fetched_shipyard=True,
                    fetched_home=True,
                )

                r_act = bridge.plan_assembly.find_research_action(st, 2, 920)
                self.assertFalse(r_act.executable_now)
                s_raid = bridge.plan_assembly.find_ship_action(st, 4, 1, 920)
                self.assertFalse(s_raid.executable_now)
                s_unk = bridge.plan_assembly.find_ship_action(st, 999, 1, 921)
                self.assertFalse(s_unk.executable_now)

                stale_b = bridge.plan_assembly.find_build_action(st, 1, 921, allow_live_verify=False)
                self.assertFalse(stale_b.executable_now)
                self.assertIsNone(stale_b.action_href)
                # Explicit b7=1 asteroid BuildingOffer(8) target_level==nxt_lvl remains allowed in live verify
                ast_b8 = bridge.plan_assembly.find_build_action(st, 8, 922, allow_live_verify=True)
                self.assertTrue(ast_b8.executable_now)

                # 3. _sync_spio_if_unread skips get_client when unread==0, ignores SpaceInvasionAuthError, preserves RateLimitError
                calls = 0

                def _boom_auth() -> object:
                    nonlocal calls
                    calls += 1
                    raise SpaceInvasionAuthError("offline")

                self.assertEqual(
                    bridge.intel_sync.sync_spio_if_unread(None, st, get_client=_boom_auth, ignore_auth_error=True), 0
                )
                self.assertEqual(calls, 0)

                st_spio = GameState(
                    31,
                    1,
                    "u",
                    time.time(),
                    (norm_p,),
                    active_planet_id=921,
                    unread_messages={"spio": 2},
                )
                bridge.ctx.last_spio_sync_at = 0.0
                self.assertEqual(
                    bridge.intel_sync.sync_spio_if_unread(None, st_spio, get_client=_boom_auth, ignore_auth_error=True),
                    0,
                )
                self.assertEqual(calls, 1)

                def _boom_rate() -> object:
                    raise RateLimitError("slow down", retry_after=12.0)

                bridge.ctx.last_spio_sync_at = 0.0
                with self.assertRaises(RateLimitError):
                    bridge.intel_sync.sync_spio_if_unread(None, st_spio, get_client=_boom_rate, ignore_auth_error=True)

                # 4. Cached plan + throttle rejection without constructing browser client
                plan_res = bridge.handle_command({"command": "plan", "force_refresh": False})
                self.assertTrue(plan_res["ok"])
                for bad_thr in (
                    {"command": "throttle_building", "planet_id": 920, "building_id": 1, "percent": 50},
                    {"command": "throttle_building", "planet_id": 922, "building_id": 1, "percent": 50},
                    {"command": "throttle_building", "planet_id": 921, "building_id": 9, "percent": 50},
                ):
                    with self.assertRaises(ValueError):
                        bridge.handle_command(bad_thr)
            finally:
                bridge.close()

    def test_escape_flight_command_payload_and_fleet_slot_busy_cooldown(self) -> None:
        from pathlib import Path
        import time
        from unittest.mock import MagicMock, patch
        import commander
        from backend.runtime.api.validation import ApiRequestError
        from backend.session.executor import ExecutionResult
        from backend.core.model import (
            EnergyBalance,
            FleetAlert,
            GameState,
            PlanetState,
            Resources,
        )
        from backend.core.model import PlannedAction

        # 1. Commander `_action_to_command_payload` maps ESCAPE_FLIGHT -> `escape_flight`
        esc_act = PlannedAction(
            priority="P2",
            kind="ESCAPE_FLIGHT",
            planet_id=12476,
            planet_coords="02:380:12",
            target_name="Save -> 02:380:13",
            reason="Tutorial 7/11: Make an escape flight",
            executable_now=True,
        )
        cmd_payload = commander._action_to_command_payload(esc_act, dry_run=False)
        self.assertEqual(
            cmd_payload,
            {
                "command": "escape_flight",
                "planet_id": 12476,
                "target_coords": "02:380:13",
                "reason": "Tutorial 7/11: Make an escape flight",
                "dry_run": False,
            },
        )
        no_coord_act = PlannedAction(
            priority="P2",
            kind="ESCAPE_FLIGHT",
            planet_id=12476,
            planet_coords="02:380:12",
            target_name="Escape flight",
            reason="Survival save",
            executable_now=True,
        )
        self.assertIsNone(commander._action_to_command_payload(no_coord_act, dry_run=True)["target_coords"])

        # 2. `escape_flight` API command validation, adjacent-slot fallback (incl. pos 16 -> 01),
        #    `fleetsave_plan` untouched, and `return_home=True` home refresh
        p_16 = PlanetState(
            planet_id=12476,
            name="Colony",
            coords="02:380:16",
            planet_type="normal",
            temperature=31,
            fields_used=50,
            fields_max=230,
            resources=Resources(50_000, 25_000, 50_000, 40_000),
            storage=Resources(500_000, 500_000, 500_000, 500_000),
            energy=EnergyBalance(3000, 2000),
            buildings={"b1": 18, "b2": 18, "b5": 20, "b9": 2, "b10": 2},
            ships={"s1": 4, "s4": 10, "s10": 2},
        )
        st_esc = GameState(
            31,
            1,
            "u",
            1000.0,
            (p_16,),
            active_planet_id=12476,
            fleet_alerts=(FleetAlert("attack", True, "Hostile attack inbound on 02:380:16"),),
            raid_targets=(
                {
                    "coords": "02:380:04",
                    "owner": "Idle",
                    "status_color": "yellow",
                    "is_inactive": True,
                    "last_scanned_ts": 995.0,
                },
            ),
            speedup_factor=20.0,
        )
        fake_client = MagicMock()
        fake_client.__enter__.return_value = fake_client
        fake_client.__exit__.return_value = False
        fake_client.navigate_menu.return_value = (
            "<script>SI_TPL={planetID:12476};</script>"
            '<div>Tutorial 7 / 11</div><div id="tutorial.text">'
            '<form action="indexInternal.es?action=internalHome">'
            '<input type="hidden" name="tutorialComplete" value="1"/><input type="submit" value="Claim"/>'
            "</form></div>"
        )
        fake_client.read_full_snapshot.return_value = st_esc

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "cfg.json"
            cfg_path.write_text(
                '{"allow_fleetsave": false, "allow_raids": true, "allow_galaxy_scan": true}', encoding="utf-8"
            )
            bridge = GameApiBridge(
                db_path=Path(tmp) / "esc.db",
                config_path=cfg_path,
                log_dir=Path(tmp) / "logs",
                client_factory=lambda _p: fake_client,
                ensure_session_fn=lambda: None,
            )
            try:
                bridge.state_cache.record_state(st_esc, fetched_buildings=True, fetched_home=True)

                # `fleetsave_plan` remains intact
                fs_plan = bridge.handle_command({"command": "fleetsave_plan", "planet_id": 12476})
                self.assertTrue(fs_plan["ok"])
                self.assertIn("escape_plan", fs_plan)

                # Validation errors on bad fields
                for bad_payload in (
                    {"command": "escape_flight", "target_coords": 123},
                    {"command": "escape_flight", "target_coords": "not-coords"},
                    {"command": "escape_flight", "target_name": 123},
                    {"command": "escape_flight", "reason": ["bad"]},
                ):
                    with self.assertRaises(ApiRequestError):
                        bridge.handle_command(bad_payload)

                # With allow_fleetsave=false: executable_now=False, adjacent wraparound 16 -> 01
                res_guarded = bridge.handle_command({"command": "escape_flight", "planet_id": 12476})
                self.assertFalse(res_guarded["executed"])
                self.assertFalse(res_guarded["action"]["executable_now"])
                self.assertEqual(res_guarded["action"]["target_name"], "Save -> 02:380:01")

                # Enable allow_fleetsave=true; simulate fleet-slot busy failure ("no ship input fields found on internalFleet")
                bridge.handle_command({"command": "update_config", "config": {"allow_fleetsave": True}})
                mono_base = time.monotonic()
                mono_now = [mono_base]
                with (
                    patch("backend.runtime.bridge._exec_postprocess.time.monotonic", side_effect=lambda: mono_now[0]),
                    patch("backend.runtime.bridge._views_health.time.monotonic", side_effect=lambda: mono_now[0]),
                    patch("backend.runtime.bridge._ledgers_fleet.time.monotonic", side_effect=lambda: mono_now[0]),
                    patch("backend.runtime.bridge.state_cache.time.monotonic", side_effect=lambda: mono_now[0]),
                    patch(
                        "backend.runtime.api.handlers._browser_session.time.monotonic",
                        side_effect=lambda: mono_now[0],
                    ),
                    patch("backend.session.browser.is_debug_port_open", return_value=True),
                ):
                    bridge.ctx.last_snapshot_at = mono_base
                    bridge.ctx.last_home_at = mono_base
                    with patch.object(
                        bridge._live_executor,
                        "execute_action",
                        side_effect=lambda _c, _s, act, **_kw: ExecutionResult(
                            executed=False,
                            dry_run=False,
                            action=act,
                            message="Aborted: no ship input fields found on internalFleet.",
                        ),
                    ):
                        res_busy = bridge.handle_command(
                            {
                                "command": "escape_flight",
                                "planet_id": 12476,
                                "target_name": "Save -> 02:380:05",
                                "reason": "Tutorial 7/11: Make an escape flight",
                            }
                        )
                    self.assertFalse(res_busy["executed"])
                    self.assertEqual(res_busy["action"]["target_name"], "Save -> 02:380:05")

                    # `/bot_status` exposes 180s `fleet_slot_cooldowns`
                    mono_now[0] = mono_base + 10.0
                    bot_st = bridge.get_bot_control()
                    self.assertAlmostEqual(bot_st["fleet_slot_cooldowns"]["12476"], 170.0, places=1)

                    # `plan` & `get_dashboard` hold ATTACK / SPY with `[Hold: fleet slots busy / returning]`,
                    # while hostile P0 ESCAPE_FLIGHT stays exempt from fleet-slot cooldowns (always attempted)
                    # and non-P0 ESCAPE_FLIGHT remains held.
                    plan_held = bridge.handle_command({"command": "plan"})["actions"]
                    esc_held = [a for a in plan_held if a["kind"] == "ESCAPE_FLIGHT"]
                    self.assertTrue(esc_held)
                    self.assertEqual(esc_held[0]["priority"], "P0")
                    self.assertTrue(esc_held[0]["executable_now"])
                    self.assertNotIn("[Hold: fleet slots busy / returning]", esc_held[0]["reason"])
                    non_p0_cd = bridge.ledgers.apply_fleet_slot_cooldowns([esc_act])
                    self.assertFalse(non_p0_cd[0].executable_now)
                    self.assertIn("[Hold: fleet slots busy / returning]", non_p0_cd[0].reason)
                    for a in plan_held:
                        if a["kind"] in ("ATTACK", "SPY") and a["planet_id"] == 12476:
                            self.assertFalse(a["executable_now"])
                            self.assertIn("[Hold: fleet slots busy / returning]", a["reason"])

                    bridge.get_dashboard()
                    bridge.wait_for_snapshot_rebuild()
                    dash_held = bridge.get_dashboard()
                    dash_esc = next(a for a in dash_held["plan"] if a["kind"] == "ESCAPE_FLIGHT")
                    self.assertTrue(dash_esc["executable_now"])
                    self.assertNotIn("[Hold: fleet slots busy / returning]", dash_esc["reason"])

                    # Commander holds non-P0 fleet actions while `fleet_slot_cooldowns` is active,
                    # and still attempts hostile P0 ESCAPE_FLIGHT through cooldowns.
                    cmd_api = MagicMock()
                    cmd_api.get_state.return_value = st_esc
                    cmd_api.send_command.return_value = {"ok": True, "executed": True, "message": "Escaped"}
                    _, cmd_act, cmd_res, _, _ = commander.run_commander_tick(
                        cmd_api,
                        live=True,
                        max_actions=1,
                        config=bridge.strategy_config,
                        include_buildings=True,
                        fleet_slot_cooldowns={12476: 170.0},
                    )
                    self.assertIsNotNone(cmd_act)
                    self.assertEqual(cmd_act.kind, "ESCAPE_FLIGHT")
                    self.assertEqual(cmd_act.priority, "P0")
                    self.assertTrue(cmd_res["executed"])
                    cmd_api.send_command.assert_called_once()
                    self.assertEqual(cmd_api.send_command.call_args[0][0]["command"], "escape_flight")

                    # After 180s cooldown expires, non-P0 fleets unlock and `escape_flight` returns home & parses tutorialComplete
                    mono_now[0] = mono_base + 185.0
                    self.assertEqual(bridge.get_bot_control()["fleet_slot_cooldowns"], {})
                    non_p0_unlocked = bridge.ledgers.apply_fleet_slot_cooldowns([esc_act])
                    self.assertTrue(non_p0_unlocked[0].executable_now)
                    self.assertNotIn("[Hold: fleet slots busy / returning]", non_p0_unlocked[0].reason)
                    plan_unlocked = bridge.handle_command({"command": "plan"})["actions"]
                    esc_unlocked = next(a for a in plan_unlocked if a["kind"] == "ESCAPE_FLIGHT")
                    self.assertTrue(esc_unlocked["executable_now"])

                    with patch.object(
                        bridge._live_executor,
                        "execute_action",
                        side_effect=lambda _c, s, act, **_kw: ExecutionResult(
                            executed=True,
                            dry_run=False,
                            action=act,
                            message="Dispatched escape flight (1x s1) to [02:380:01].",
                            updated_state=s,
                        ),
                    ):
                        res_ok = bridge.handle_command(
                            {
                                "command": "escape_flight",
                                "planet_id": 12476,
                                "reason": "Tutorial 7/11: Make an escape flight",
                            }
                        )
                    self.assertTrue(res_ok["executed"])
                    fake_client.navigate_menu.assert_any_call("internalHome", priority="interactive")
                    self.assertTrue(res_ok["state"]["tutorial"]["can_complete"])
                    self.assertEqual(res_ok["next_action"]["kind"], "CLAIM_TUTORIAL")
            finally:
                bridge.close()

    def test_action_graph_validation_errors_and_update_config_apply_persistence(self) -> None:
        import requests
        from backend.core.config import StrategyConfig
        from backend.db.config_store import (
            load_strategy_config,
            save_strategy_config,
        )

        with tempfile.TemporaryDirectory(prefix="si_ag_val_") as tmp:
            tmp_path = Path(tmp)
            cfg_path = tmp_path / "config.json"
            db_path = tmp_path / "state" / "backend.db"
            log_dir = tmp_path / "logs"
            db_path.parent.mkdir(parents=True, exist_ok=True)
            log_dir.mkdir(parents=True, exist_ok=True)

            init_cfg = StrategyConfig(
                planner_mode="priority",
                shipyard_targets={"small-fighter": 12, "spy-probe": 10, "recycler": 4},
            )
            save_strategy_config(init_cfg, cfg_path)
            baseline_cfg = load_strategy_config(cfg_path)

            p1 = PlanetState(
                planet_id=101,
                name="Homeworld",
                coords="01:042:07",
                planet_type="normal",
                temperature=20,
                fields_used=15,
                fields_max=230,
                resources=Resources(10_000, 8_000, 5_000, 4_000),
                storage=Resources(100_000, 100_000, 100_000, 100_000),
                energy=EnergyBalance(200, 80),
                buildings={"b1": 3, "b5": 4, "b7": 2},
            )
            st = GameState(1, 1, "cmdr", 1000.0, (p1,), active_planet_id=101)

            bridge = GameApiBridge(
                debug_port=1,
                client_factory=lambda _port: MagicMock(),
                config_path=cfg_path,
                db_path=db_path,
                log_dir=log_dir,
                ensure_session_fn=lambda: None,
            )
            bridge.ctx.last_state = st
            server = create_api_server(bridge, host="127.0.0.1", port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                invalid_payloads = [
                    {"command": "action_graph", "planner_mode": "bogus_mode?sid=SECRET_TOK_77"},
                    {"command": "action_graph", "planner_mode": ""},
                    {"command": "action_graph", "config": "not_a_dict"},
                    {"command": "action_graph", "config": {"ga_population_size": 0}},
                    {"command": "action_graph", "config": {"ga_generations": 500}},
                    {"command": "action_graph", "config": {"ga_mutation_rate": 2.5}},
                    {"command": "action_graph", "config": {"storage_warn_ratio": 1.5}},
                    {"command": "action_graph", "config": {"allow_raids": "yes"}},
                    {"command": "action_graph", "config": {"shipyard_targets": {"small-fighter": -3}}},
                    {"command": "action_graph", "config": {"ga_population_size": "1_6"}},
                    {"command": "action_graph", "config": {"ga_mutation_rate": "0_1.5"}},
                    {"command": "action_graph", "config": {"shipyard_targets": {"small-fighter": "1_6"}}},
                    {"command": "action_graph", "simulated": "yes"},
                    {"command": "action_graph", "planet_id": 999999},
                    {"command": "action_graph", "planet_id": "1_01"},
                    {"command": "action_graph", "config": {"min_colony_fields": "1_00"}},
                    {"command": "action_graph", "config": {"min_colony_fields": 49}},
                    {"command": "action_graph", "config": {"min_colony_fields": 601}},
                    {"command": "update_config", "config": {"ga_population_size": "1_6"}},
                    {"command": "update_config", "config": {"min_colony_fields": "1_00"}},
                    {"command": "build", "planet_id": "1_01", "building_id": 1},
                ]
                for bad in invalid_payloads:
                    resp = requests.post(f"{base}/command", json=bad, timeout=5)
                    self.assertEqual(resp.status_code, 400, msg=f"bad={bad!r}: {resp.text}")
                    self.assertNotIn("SECRET_TOK_77", resp.text)

                raw_nan = requests.post(
                    f"{base}/command",
                    data='{"command": "action_graph", "config": {"ga_mutation_rate": NaN}}',
                    headers={"Content-Type": "application/json"},
                    timeout=5,
                )
                self.assertEqual(raw_nan.status_code, 400)
                self.assertEqual(bridge.strategy_config, baseline_cfg)

                r_apply = requests.post(
                    f"{base}/command",
                    json={
                        "command": "update_config",
                        "config": {
                            "planner_mode": "ai_planner",
                            "playstyle": "hybrid",
                            "ga_population_size": 8,
                            "ga_generations": 2,
                            "allow_raids": True,
                            "allow_fleetsave": True,
                            "max_actions_per_hour": 80,
                            "shipyard_targets": {"small-fighter": 28},
                        },
                        "include_action_graph": True,
                    },
                    timeout=10,
                )
                self.assertEqual(r_apply.status_code, 200, r_apply.text)
                applied = r_apply.json()
                self.assertEqual(applied["config"]["planner_mode"], "ai_planner")
                self.assertEqual(applied["config"]["shipyard_targets"]["small-fighter"], 28)
                self.assertEqual(applied["config"]["shipyard_targets"]["spy-probe"], 10)
                self.assertEqual(applied["action_graph"]["mode"], "ai_planner")
                self.assertFalse(applied["action_graph"]["simulated"])
                self.assertFalse(applied["action_graph"]["is_dirty"])
                self.assertEqual(applied["action_graph"]["changed_keys"], [])

                reloaded = load_strategy_config(cfg_path)
                self.assertEqual(reloaded.planner_mode, "ai_planner")
                self.assertEqual(reloaded.playstyle, "hybrid")
                self.assertEqual(reloaded.shipyard_targets["small-fighter"], 28)
                self.assertEqual(reloaded.shipyard_targets["spy-probe"], 10)
                self.assertTrue(bridge._live_executor.allow_raids)
                self.assertTrue(bridge._live_executor.allow_fleetsave)
                self.assertEqual(bridge._live_executor.max_actions_per_hour, 80)
            finally:
                server.shutdown()
                server.server_close()
                bridge.close()

    def test_bash_protection_timeout_persistence_across_db_json_and_planners(self) -> None:
        from dataclasses import replace as dc_replace
        import time
        from backend.session.executor import ExecutionResult
        from backend.parsing.models import (
            GalaxySlot,
            SpyReport,
        )
        from backend.planner.heuristics import plan_actions

        base = _sample_state()
        p0 = dc_replace(
            base.planets[0],
            ships={"s1": 9, "s4": 20},
        )
        state = dc_replace(base, planets=(p0,), tutorial=None)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "state" / "backend.db"
            cfg_path = tmp_path / "config.json"
            cfg_path.write_text('{"allow_raids": true, "allow_galaxy_scan": true}', encoding="utf-8")

            fake_client = MagicMock()
            fake_client.__enter__.return_value = fake_client
            fake_client.read_full_snapshot.return_value = state

            bridge = GameApiBridge(
                debug_port=9222,
                config_path=cfg_path,
                log_dir=tmp_path / "logs",
                db_path=db_path,
                client_factory=lambda _port: fake_client,
                ensure_session_fn=lambda: None,
            )
            try:
                assert bridge._db is not None
                bridge._db.record_galaxy_slots(
                    [
                        GalaxySlot(
                            coords="02:383:02",
                            position=2,
                            name="SpaciaWorld",
                            owner="Spacia",
                            status_color="yellow",
                            is_spacia=True,
                        )
                    ]
                )
                bridge._db.record_spy_report(
                    SpyReport(
                        target_coords="02:383:02",
                        owner="Spacia",
                        resources=Resources(50000, 30000, 20000, 10000),
                        is_spacia=True,
                    )
                )
                bridge.ctx.raid_targets = bridge.state_cache.enrich_raid_targets(bridge._db.get_spy_targets(limit=100))

                def _mock_bash_blocked_exec(_client, _st, act, **_kw):
                    return ExecutionResult(
                        action=act,
                        executed=False,
                        dry_run=False,
                        message="Aborted on internalSendFleet: Attack (forbidden): Player was attacked too often by you (bash protection) (cooldown 59540s)",
                        target_cooldown_seconds=59540.0,
                        target_block_reason="Attack (forbidden): Player was attacked too often by you (bash protection)",
                        target_is_bash_block=True,
                    )

                with patch.object(bridge._live_executor, "execute_action", side_effect=_mock_bash_blocked_exec):
                    atk_resp = bridge.handle_command(
                        {"command": "attack", "target_coords": "02:383:02", "dry_run": False}
                    )
                self.assertFalse(atk_resp["executed"])
                self.assertIn("bash protection", atk_resp["message"].lower())

                # Verified persisted in DB spy_targets + bash_blocks
                row = bridge._db.get_spy_target_by_coords("02:383:02")
                self.assertIsNotNone(row)
                assert row is not None
                self.assertGreater(row["blocked_until_ts"], time.time() + 50000.0)
                self.assertEqual(row["bash_hits"], 1)
                self.assertEqual(bridge._db.summary()["counts"]["bash_blocks"], 1)

                # Subsequent attack command is immediately rejected without touching Selenium
                atk_again = bridge.handle_command({"command": "attack", "target_coords": "02:383:02", "dry_run": False})
                self.assertFalse(atk_again["executed"])
                self.assertIn("BashTracker", atk_again["message"])

                # Priority planner (including legacy ga_nn config fallback) excludes 02:383:02 during cooldown
                enriched_state = bridge.ledgers.attach_raid_stats(bridge.state_cache.merge_economy_rates(state))
                prio_plan = plan_actions(
                    enriched_state,
                    config=dc_replace(bridge.strategy_config, planner_mode="priority"),
                )
                self.assertFalse(any(a.kind == "ATTACK" and "02:383:02" in a.target_name for a in prio_plan))
                legacy_plan = plan_actions(
                    enriched_state,
                    config=dc_replace(bridge.strategy_config, planner_mode="ga_nn"),
                )
                self.assertFalse(
                    any(a.kind == "ATTACK" and "02:383:02" in a.target_name and a.executable_now for a in legacy_plan)
                )
            finally:
                bridge.close()

    def test_antibot_captcha_auto_pauses_bridge_and_stops_commander_immediately(self) -> None:
        import contextlib
        import io
        import threading
        import requests
        from backend.session.auth import AntiBotChallengeError
        import commander

        fake_client = MagicMock()
        fake_client.__enter__.return_value = fake_client
        fake_client.read_full_snapshot.side_effect = AntiBotChallengeError(
            "Anti-bot or CAPTCHA challenge detected (Sicherheitspruefung) — complete verification manually in Chrome."
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_path = tmp_path / "config.json"
            cfg_path.write_text('{"allow_build": true}', encoding="utf-8")
            bridge = GameApiBridge(
                debug_port=9222,
                config_path=cfg_path,
                db_path=tmp_path / "captcha.db",
                log_dir=None,
                client_factory=lambda _port: fake_client,
                ensure_session_fn=lambda: None,
            )
            server = create_api_server(bridge, host="127.0.0.1", port=0)
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            base_url = f"http://127.0.0.1:{port}"
            try:
                resp = requests.get(f"{base_url}/state", timeout=5)
                self.assertEqual(resp.status_code, 503)
                body = resp.json()
                self.assertTrue(body["captcha_detected"])
                self.assertTrue(body["paused"])

                bot_status = requests.get(f"{base_url}/bot_status", timeout=5).json()
                self.assertTrue(bot_status["paused"])
                self.assertTrue(bot_status["captcha_blocked"])

                # Persistent unread captcha_gate notification was created
                notifs = requests.post(
                    f"{base_url}/command",
                    json={"command": "notifications_list"},
                    timeout=5,
                ).json()
                self.assertGreaterEqual(notifs["unread_count"], 1)
                self.assertTrue(any(n.get("dedupe_key") == "captcha:gate" for n in notifs["items"]))

                # Commander in --loop mode stays alive, logs [ALERT] once, makes ZERO browser calls while blocked,
                # and resumes cleanly when operator clicks Resume (paused=False)!
                calls_before_wait = fake_client.read_full_snapshot.call_count
                sleep_count = [0]

                def _fake_sleep(_s: float) -> None:
                    sleep_count[0] += 1
                    if sleep_count[0] == 2:
                        # Operator solved CAPTCHA in Chrome and clicked Resume Bot
                        fake_client.read_full_snapshot.side_effect = None
                        fake_client.read_full_snapshot.return_value = _sample_state()
                        requests.post(
                            f"{base_url}/command",
                            json={"command": "bot_control", "paused": False},
                            timeout=5,
                        )

                out_buf = io.StringIO()
                with (
                    patch("backend.session.browser.is_debug_port_open", return_value=True),
                    patch("commander.time.sleep", side_effect=_fake_sleep),
                    contextlib.redirect_stdout(out_buf),
                ):
                    rc = commander.main(
                        [
                            "--api-url",
                            base_url,
                            "--loop",
                            "--interval",
                            "0.05",
                            "--max-ticks",
                            "3",
                            "--config",
                            str(cfg_path),
                            "--log-dir",
                            "",
                        ]
                    )
                self.assertEqual(rc, 0)
                out_txt = out_buf.getvalue()
                self.assertEqual(out_txt.count("[CMD][ALERT]"), 1)
                self.assertIn("CAPTCHA gate cleared and automation resumed", out_txt)
                # Zero snapshot calls happened on ticks 1 & 2 while blocked; 1 snapshot call happened on tick 3 after Resume!
                self.assertEqual(fake_client.read_full_snapshot.call_count, calls_before_wait + 1)

                # Resuming auto-acknowledged the captcha:gate notification and cleared captcha_blocked
                bot_cleared = requests.get(f"{base_url}/bot_status", timeout=5).json()
                self.assertFalse(bot_cleared["captcha_blocked"])
                notifs_after = requests.post(
                    f"{base_url}/command",
                    json={"command": "notifications_list", "status": "unread"},
                    timeout=5,
                ).json()
                self.assertFalse(any(n.get("dedupe_key") == "captcha:gate" for n in notifs_after["items"]))

                # Direct tick exception path also pauses & waits passively instead of exiting with code 2
                fake_client.read_full_snapshot.side_effect = AntiBotChallengeError("Turnstile gate")
                bridge.ctx.last_snapshot_at = -1.0
                out_buf2 = io.StringIO()
                with (
                    patch("commander.time.sleep", side_effect=lambda _s: None),
                    contextlib.redirect_stdout(out_buf2),
                ):
                    rc2 = commander.main(
                        [
                            "--api-url",
                            base_url,
                            "--loop",
                            "--interval",
                            "0.05",
                            "--max-ticks",
                            "2",
                            "--config",
                            str(cfg_path),
                            "--log-dir",
                            "",
                        ]
                    )
                self.assertEqual(rc2, 0)
                self.assertEqual(out_buf2.getvalue().count("[CMD][ALERT]"), 1)
                self.assertTrue(requests.get(f"{base_url}/bot_status", timeout=5).json()["captcha_blocked"])
            finally:
                server.shutdown()
                server.server_close()
                bridge.close()

    def test_full_sqlite_state_persistence_across_bridge_restarts(self) -> None:
        import time
        from backend.parsing.models import (
            GalaxySlot,
            SpyReport,
        )
        from backend.core.model import (
            FleetAlert,
            QueueJob,
            ResearchOffer,
            UnitOffer,
        )

        with tempfile.TemporaryDirectory(prefix="si_full_db_") as tmp:
            tmp_path = Path(tmp)
            cfg_path = tmp_path / "config.json"
            db_path = tmp_path / "backend.db"
            log_dir = tmp_path / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)

            now_wall = time.time()
            planet = PlanetState(
                planet_id=777,
                name="Prime",
                coords="02:380:08",
                planet_type="normal",
                temperature=22,
                fields_used=31,
                fields_max=242,
                resources=Resources(64_000, 41_000, 29_000, 18_500),
                storage=Resources(200_000, 200_000, 200_000, 200_000),
                energy=EnergyBalance(520, 390),
                buildings={"b1": 7, "b2": 6, "b3": 7, "b4": 5, "b5": 8, "b10": 3},
                ships={"s1": 12, "s4": 18, "s8": 1, "s10": 6, "s11": 3},
                economy_rates={"b1": 100, "b2": 80, "b3": 100, "b4": 100, "b5": 100, "b6": 0},
                building_offers=(
                    BuildingOffer(
                        building_id=1,
                        name="Pig iron mine",
                        current_level=7,
                        target_level=8,
                        cost=Resources(2400, 900, 0, 0),
                        can_build=True,
                        status_text="Available",
                        build_href="indexInternal.es?action=internalBuildItem&buildingID=1",
                    ),
                ),
                ship_offers=(
                    UnitOffer(
                        unit_type="ship",
                        unit_id=11,
                        name="Recycler",
                        owned=3,
                        cost=Resources(10_000, 6000, 2000, 0),
                        can_build=True,
                        input_name="ship[11]",
                    ),
                ),
            )
            persisted_state = GameState(
                universe_id=31,
                user_id=103603,
                nickname="persist_cmdr",
                timestamp=now_wall,
                planets=(planet,),
                active_planet_id=777,
                researches={"r1": 3, "r2": 4, "r3": 4, "r5": 3},
                unread_messages={"spio": 2, "fleet": 1, "total": 3},
                active_queues=(
                    QueueJob(
                        category="building",
                        name="Pig iron mine",
                        building_id=1,
                        target_level=8,
                        remaining_text="00:03:05",
                    ),
                ),
                fleet_alerts=(
                    FleetAlert(
                        mission="recycle",
                        hostile=False,
                        summary="Recycling [02:380:04]",
                    ),
                ),
                research_offers=(
                    ResearchOffer(
                        research_id=5,
                        research_key="r5",
                        name="Spy technology",
                        current_level=3,
                        target_level=4,
                        cost=Resources(1600, 8000, 1600, 0),
                        can_research=True,
                        status_text="Available",
                        research_href="indexInternal.es?action=internalBuildResearch&researchID=5",
                    ),
                ),
                speedup_factor=4.0,
            )

            bridge1 = GameApiBridge(
                debug_port=1,
                client_factory=lambda _port: MagicMock(),
                config_path=cfg_path,
                db_path=db_path,
                log_dir=log_dir,
                ensure_session_fn=lambda: None,
            )
            try:
                bridge1.handle_command(
                    {
                        "command": "update_config",
                        "config": {
                            "action_batch_interval_seconds": 180,
                            "planner_mode": "ai_planner",
                            "playstyle": "fleeter",
                        },
                    }
                )
                bridge1.state_cache.record_state(persisted_state)
                assert bridge1._db is not None
                slots = [
                    GalaxySlot(
                        position=4,
                        coords="02:380:04",
                        name="Spacia Outpost",
                        owner="Spacia",
                        status_color="yellow",
                        is_spacia=True,
                        has_debris=True,
                    ),
                    GalaxySlot(
                        position=9,
                        coords="02:380:09",
                        name="",
                        owner="",
                        status_color="free",
                        is_spacia=False,
                        has_debris=False,
                    ),
                    GalaxySlot(
                        position=15,
                        coords="02:380:15",
                        name="",
                        owner="",
                        status_color="free",
                        is_spacia=False,
                        has_debris=False,
                    ),
                ]
                saved_targets = bridge1._db.record_galaxy_slots(slots, ts=now_wall)
                self.assertEqual(saved_targets, 1)
                bridge1._db.record_galaxy_scan(2, 380, slots, ts=now_wall)

                bridge1._db.record_spy_report(
                    SpyReport(
                        target_coords="02:380:04",
                        owner="Spacia",
                        is_spacia=True,
                        resources=Resources(40_000, 30_000, 20_000, 10_000),
                        fleet={},
                        defense={},
                        dug_in=False,
                    ),
                    ts=now_wall - 60.0,
                )
                bridge1._db.record_spy_report(
                    SpyReport(
                        target_coords="02:380:04",
                        owner="Spacia",
                        is_spacia=True,
                        resources=Resources(55_000, 42_000, 28_000, 14_000),
                        fleet={"s1": 2},
                        defense={"d1": 1},
                        dug_in=False,
                    ),
                    ts=now_wall - 10.0,
                )
                bridge1._db.record_spy_report(
                    SpyReport(
                        target_coords="02:380:09",
                        owner="",
                        is_spacia=False,
                        resources=Resources(0, 0, 0, 0),
                        fleet={},
                        defense={},
                        dug_in=None,
                        uninhabited_fields=248,
                    ),
                    ts=now_wall - 5.0,
                )
                bridge1._db.record_target_block(
                    "02:383:02",
                    blocked_until_ts=now_wall + 7200.0,
                    reason="Attack (forbidden): Player was attacked too often by you (bash protection)",
                    is_bash=True,
                    ts=now_wall,
                )

                now_mono = time.monotonic()
                bridge1.ctx.fleet_slot_cooldown_until[777] = now_mono + 150.0
                bridge1.ctx.economy_sync_timestamps[777] = now_wall - 20.0
                bridge1.ctx.last_synced_unread_total = 3
                bridge1.ctx.pending_spy_sync = True
                bridge1.ctx.last_spio_sync_at = now_mono - 5.0
                bridge1.ctx.last_url = "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalBuildings"
                bridge1.ctx.bot_control["mode_override"] = "dry-run"
                bridge1.lifecycle.record_antibot_pause(RuntimeError("Cloudflare Turnstile challenge"))
            finally:
                bridge1.close()

            # Remove config.yaml on disk to prove strategy_config rehydrates from SQLite meta
            if cfg_path.exists():
                cfg_path.unlink()

            client_calls = 0

            def _forbidden_client(_port: int) -> Any:
                nonlocal client_calls
                client_calls += 1
                raise AssertionError("Offline dashboard read must use SQLite state without opening Chrome")

            bridge2 = GameApiBridge(
                debug_port=1,
                client_factory=_forbidden_client,
                config_path=cfg_path,
                db_path=db_path,
                log_dir=log_dir,
                ensure_session_fn=lambda: None,
            )
            try:
                self.assertEqual(bridge2.strategy_config.action_batch_interval_seconds, 180)
                self.assertEqual(bridge2.strategy_config.planner_mode, "ai_planner")
                self.assertEqual(bridge2.strategy_config.playstyle, "fleeter")
                self.assertTrue(bridge2.ctx.bot_control["paused"])
                self.assertTrue(bridge2.ctx.bot_control["captcha_blocked"])
                self.assertIn("Turnstile", bridge2.ctx.bot_control["captcha_message"] or "")
                self.assertEqual(bridge2.ctx.bot_control["mode_override"], "dry-run")
                self.assertEqual(bridge2.ctx.last_synced_unread_total, 3)
                self.assertTrue(bridge2.ctx.pending_spy_sync)
                self.assertGreater(bridge2.ledgers.get_fleet_slot_cooldowns().get("777", 0.0), 60.0)
                self.assertIsNotNone(bridge2.ctx.last_state)
                assert bridge2.ctx.last_state is not None
                self.assertEqual(len(bridge2.ctx.last_state.active_queues), 1)
                self.assertEqual(bridge2.ctx.last_state.active_queues[0].name, "Pig iron mine")
                self.assertEqual(len(bridge2.ctx.last_state.research_offers), 1)
                self.assertEqual(len(bridge2.ctx.last_state.planets[0].building_offers), 1)
                self.assertEqual(len(bridge2.ctx.last_state.planets[0].ship_offers), 1)

                dash = bridge2.dashboard(refresh=False)
                self.assertEqual(client_calls, 0)
                self.assertTrue(dash["ok"])
                self.assertTrue(dash["bot_control"]["paused"])
                self.assertTrue(dash["bot_control"]["captcha_blocked"])
                self.assertEqual(dash["state"]["nickname"], "persist_cmdr")

                assert bridge2._db is not None
                reports_04 = bridge2._db.get_spy_reports(target_coords="02:380:04")
                self.assertEqual(len(reports_04), 2)
                self.assertEqual(reports_04[0]["resources"]["pig_iron"], 55_000)
                self.assertEqual(reports_04[1]["resources"]["pig_iron"], 40_000)
                reports_09 = bridge2._db.get_spy_reports(target_coords="02:380:09")
                self.assertEqual(len(reports_09), 1)
                self.assertEqual(reports_09[0]["uninhabited_fields"], 248)

                free_slots = bridge2._db.get_galaxy_slots(galaxy=2, system=380, status_color="free")
                self.assertEqual([s["coords"] for s in free_slots], ["02:380:09", "02:380:15"])

                db_sum = bridge2.handle_command({"command": "db_summary"})
                self.assertTrue(db_sum["ok"])
                self.assertEqual(db_sum["db"]["counts"]["galaxy_slots"], 3)
                self.assertEqual(db_sum["db"]["counts"]["spy_reports"], 3)
                self.assertEqual(db_sum["db"]["counts"]["bash_blocks"], 1)
                for key in ("latest_game_state", "bridge_runtime_state", "strategy_config"):
                    self.assertIn(key, db_sum["db"]["persisted_meta_keys"])
            finally:
                bridge2.close()

    def test_static_assets_traversal_guard_attack_free_cooldown_and_universe_research_sync(self) -> None:
        import time
        import requests
        from backend.session.executor import ExecutionResult
        from backend.parsing.models import GalaxySlot

        with tempfile.TemporaryDirectory(prefix="si_api_assets_") as tmp:
            tp = Path(tmp)
            fake_ui = tp / "ui"
            (fake_ui / "assets").mkdir(parents=True)
            (fake_ui / "assets" / "chunk-test.js").write_text("export const x = 42;\n", encoding="utf-8")
            (tp / "secret.txt").write_text("TOP_SECRET", encoding="utf-8")

            cfg_path = tp / "config.json"
            cfg_path.write_text('{"allow_raids": true, "allow_galaxy_scan": true}', encoding="utf-8")
            st = _sample_state()
            fake_client = MagicMock()
            fake_client.__enter__.return_value = fake_client
            fake_client.driver = MagicMock(current_url="https://spaceinvasion.bitmeup.com/indexGame.es?sid=tok")
            fake_client.read_full_snapshot.return_value = st
            fake_client.navigate_menu.return_value = "<html><body><table><tr><td>Mining technology</td><td>21</td><td>TopMiner [01:015:08]</td></tr></table></body></html>"

            bridge = GameApiBridge(
                debug_port=19999,
                config_path=cfg_path,
                db_path=tp / "api_assets.db",
                log_dir=None,
                client_factory=lambda _p: fake_client,
                ensure_session_fn=lambda: None,
            )
            if True:
                server = create_api_server(bridge, host="127.0.0.1", port=0, ui_dir=fake_ui)
                base_url = f"http://127.0.0.1:{server.server_address[1]}"
                threading.Thread(target=server.serve_forever, daemon=True).start()
                try:
                    # 1. /assets/<name> serves valid chunk and rejects traversal
                    ok_js = requests.get(f"{base_url}/assets/chunk-test.js", timeout=5)
                    self.assertEqual(ok_js.status_code, 200)
                    self.assertIn("javascript", ok_js.headers.get("Content-Type", ""))
                    self.assertEqual(ok_js.text, "export const x = 42;\n")

                    for bad_path in ("/assets/../secret.txt", "/assets/..%2Fsecret.txt", "/assets/", "/assets/a\\b.js"):
                        r_bad = requests.get(f"{base_url}{bad_path}", timeout=5)
                        self.assertIn(r_bad.status_code, (400, 404), bad_path)
                        self.assertNotIn("TOP_SECRET", r_bad.text)

                    # 2. attack rejects free/ownerless slots & 6h target protection cooldowns before touching Selenium
                    assert bridge._db is not None
                    bridge.ctx.last_state = st
                    bridge.ctx.last_snapshot_at = time.monotonic()
                    bridge._db.record_galaxy_slots(
                        [
                            GalaxySlot("02:381:08", 8, status_color="free"),
                            GalaxySlot("02:381:06", 6, name="Fort", owner="IdleUser", status_color="yellow"),
                        ],
                        ts=time.time(),
                    )
                    atk_free = requests.post(
                        f"{base_url}/command",
                        json={"command": "attack", "target_coords": "02:381:08"},
                        timeout=5,
                    ).json()
                    self.assertFalse(atk_free["executed"])
                    self.assertIn("uninhabited", atk_free["message"].lower())

                    # Simulate Step 2 missing ATTACK radio on 02:381:06 -> persists 6h block WITHOUT UI notification spam
                    unread_prot_before = bridge._db.unread_notification_count()

                    def _no_atk_radio(_c, _s, act, **_kw):
                        return ExecutionResult(
                            action=act,
                            executed=False,
                            validated=False,
                            dry_run=False,
                            message="Aborted: Target cannot be attacked on internalSendFleet (ATTACK mission unavailable).",
                            validation_error="Target cannot be attacked on internalSendFleet (ATTACK mission unavailable)",
                            target_cooldown_seconds=6 * 3600.0,
                            target_block_reason="Target cannot be attacked on internalSendFleet (ATTACK mission unavailable)",
                        )

                    with (
                        patch("backend.session.browser.is_debug_port_open", return_value=True),
                        patch.object(bridge._live_executor, "execute_action", side_effect=_no_atk_radio) as mock_ex,
                    ):
                        atk1 = requests.post(
                            f"{base_url}/command",
                            json={"command": "attack", "target_coords": "02:381:06"},
                            timeout=5,
                        ).json()
                        self.assertFalse(atk1["executed"])
                        self.assertEqual(mock_ex.call_count, 1)
                        self.assertEqual(bridge._db.unread_notification_count(), unread_prot_before)

                        # Immediate retry is blocked by persisted cooldown WITHOUT calling executor!
                        atk2 = requests.post(
                            f"{base_url}/command",
                            json={"command": "attack", "target_coords": "02:381:06"},
                            timeout=5,
                        ).json()
                        self.assertFalse(atk2["executed"])
                        self.assertIn("cooldown", atk2["message"].lower())
                        self.assertEqual(mock_ex.call_count, 1)

                    # Free-slot SPY probe rejection records 6h cooldown silently WITHOUT unread popup spam
                    unread_before = bridge._db.unread_notification_count()

                    def _free_spy_reject(_c, _s, act, **_kw):
                        return ExecutionResult(
                            action=act,
                            executed=False,
                            validated=False,
                            dry_run=False,
                            message="Aborted: Spy mission unavailable on free slot.",
                            validation_error="Spy mission unavailable on free slot",
                            target_cooldown_seconds=6 * 3600.0,
                            target_block_reason="Spy mission unavailable on free slot",
                        )

                    with (
                        patch("backend.session.browser.is_debug_port_open", return_value=True),
                        patch.object(bridge._live_executor, "execute_action", side_effect=_free_spy_reject),
                    ):
                        spy_free = requests.post(
                            f"{base_url}/command",
                            json={"command": "spy", "target_coords": "02:381:08"},
                            timeout=5,
                        ).json()
                    self.assertFalse(spy_free["executed"])
                    self.assertEqual(bridge._db.unread_notification_count(), unread_before)

                    # 3. universe_research_max sync merges live server records into SQLite and dashboard
                    with patch("backend.session.browser.is_debug_port_open", return_value=True):
                        uni_res = requests.post(
                            f"{base_url}/command",
                            json={"command": "universe_research_max", "sync": True},
                            timeout=5,
                        ).json()
                    self.assertTrue(uni_res["ok"])
                    self.assertTrue(uni_res["synced"])
                    r1_row = next(r for r in uni_res["rows"] if r["key"] == "r1")
                    self.assertEqual(r1_row["universe_max_level"], 21)
                    self.assertEqual(r1_row["holder"], "TopMiner")
                    dash = requests.get(f"{base_url}/dashboard?refresh=0", timeout=5).json()
                    self.assertIn("universe_research_max", dash)

                    # 4. _ingest_and_delete_page_messages must never persist fleet-return notices as fake Spacia spy reports
                    fleet_ret_html = """
                    <html><body><table>
                      <tr id="msg_7881299569787197">
                        <td><input type="checkbox" id="check_7881299569787197" name="check_7881299569787197" value="7881299569787197" /></td>
                        <td>2026-11-17 14:19:26</td>
                        <td>System</td>
                        <td>
                          Colony [02:380:12] fleet return
                          <div class="si-expanded-body" data-si-expanded="1">
                            02:380:12 Colony [02:380:12] Colony Pig iron 185.293 6% Metal 7.790 1% Kryptonite 656.686 41% Spice 551.163 69%
                            Message from System: Colony [02:380:12] fleet return One of your fleets (46 Recycler) is returning from duty
                            from Spacia Planet [02:380:14] to its home planet Colony [02:380:12]. The assignment was to: Recycle.
                            0 Pig iron, 0 Metal, 0 Kryptonite, 0 Spice were unloaded. ' Fleet reports&#9733; Favourites
                          </div>
                        </td>
                      </tr>
                    </table></body></html>
                    """
                    reps_ing, _cnt_ing, _del_ing, _post_ing = bridge.intel_sync.ingest_and_delete_page_messages(
                        MagicMock(),
                        fleet_ret_html,
                        folder_type="inbox",
                        own_coords={"02:380:12"},
                        delete_after_persist=False,
                    )
                    self.assertEqual(reps_ing, [])
                    self.assertIsNone(bridge._db.get_spy_target_by_coords("02:380:14"))
                finally:
                    server.shutdown()
                    server.server_close()
                    bridge.close()

    def test_health_bot_status_and_dashboard_return_fast_when_lock_busy(self) -> None:
        import time

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            bridge = GameApiBridge(
                debug_port=9222,
                log_dir=None,
                config_path=tp / "cfg.json",
                db_path=tp / "test.db",
            )
            try:
                with patch("backend.session.browser.is_debug_port_open", return_value=True):
                    bridge.ctx.last_state = _sample_state()
                    bridge.ctx.last_snapshot_at = time.monotonic()
                    bridge.ctx.last_bot_control_payload = bridge.get_bot_control()
                    bridge.ctx.last_dashboard_payload = bridge.dashboard(refresh=False)

                    locked = threading.Event()
                    release = threading.Event()

                    def _hold_lock() -> None:
                        with bridge._lock:
                            locked.set()
                            release.wait(timeout=10.0)

                    holder = threading.Thread(target=_hold_lock, daemon=True)
                    holder.start()
                    self.assertTrue(locked.wait(timeout=2.0))
                    try:
                        h = bridge.health()
                        self.assertTrue(h["ok"])
                        self.assertTrue(h["busy"])

                        bc = bridge.get_bot_control()
                        self.assertTrue(bc["ok"])
                        self.assertTrue(bc["busy"])

                        dash = bridge.dashboard(refresh=False)
                        self.assertTrue(dash["ok"])
                        self.assertTrue(dash["busy"])
                    finally:
                        release.set()
                        holder.join(timeout=3.0)
            finally:
                bridge.close()

    def test_station_command_per_planet_slot_holds_and_commander_mapping(self) -> None:
        """Verify POST /command station (dry-run, live, own-planet/raid/s9/allow_transport guards),
        strictly per-planet _apply_fleet_slot_holds + Tier #3.5 STATION reservation, and commander.py STATION mapping."""
        from backend.runtime.api.validation import ApiRequestError
        from backend.session.executor import ExecutionResult
        from backend.core.model import PlannedAction

        # 1. commander.py _action_to_command_payload maps STATION with parsed ships dict + _hold_busy_fleet_slots holds STATION
        st_action = PlannedAction(
            priority="P2",
            kind="STATION",
            planet_id=101,
            planet_coords="02:380:12",
            target_id=102,
            target_level=16,
            target_name="Station -> 02:380:08 (ColonyA) [10x s11, 6x s4]",
            reason="One-way deploy",
            executable_now=True,
        )
        payload = commander._action_to_command_payload(st_action, dry_run=True)
        self.assertEqual(payload["command"], "station")
        self.assertEqual(payload["planet_id"], 101)
        self.assertEqual(payload["dest_planet_id"], 102)
        self.assertEqual(payload["target_coords"], "02:380:08")
        self.assertEqual(payload["ships"], {"s11": 10, "s4": 6})
        self.assertTrue(payload["dry_run"])

        # _hold_busy_fleet_slots holds STATION when fleet slots are busy on that planet
        p1_busy = PlanetState(
            planet_id=101,
            name="Home",
            coords="02:380:12",
            planet_type="normal",
            temperature=25,
            fields_used=60,
            fields_max=230,
            resources=Resources(50_000, 50_000, 30_000, 5_000),
            storage=Resources(200_000, 200_000, 200_000, 200_000),
            energy=EnergyBalance(500, 200),
            buildings={"b1": 14, "b2": 12, "b3": 12, "b4": 10, "b9": 4, "b10": 1},  # 2 slots
            ships={"s11": 20, "s4": 15, "s10": 5, "s9": 10},
        )
        p2_free = PlanetState(
            planet_id=102,
            name="ColonyA",
            coords="02:380:08",
            planet_type="normal",
            temperature=20,
            fields_used=30,
            fields_max=320,
            resources=Resources(20_000, 20_000, 10_000, 5_000),
            storage=Resources(200_000, 200_000, 200_000, 200_000),
            energy=EnergyBalance(300, 100),
            buildings={"b1": 8, "b2": 7, "b3": 8, "b4": 6, "b10": 2},  # 3 slots free!
            ships={"s11": 5, "s4": 10},
        )
        p3_raid = PlanetState(
            planet_id=103,
            name="RaidCol",
            coords="02:380:09",
            planet_type="raid",
            temperature=15,
            fields_used=5,
            fields_max=100,
            resources=Resources(1000, 1000, 1000, 1000),
            storage=Resources(100_000, 100_000, 100_000, 100_000),
            energy=EnergyBalance(50, 10),
            buildings={"b10": 2},
            ships={},
        )
        st_two = GameState(
            universe_id=31,
            user_id=1,
            nickname="cmdr",
            timestamp=2000.0,
            planets=(p1_busy, p2_free, p3_raid),
            active_planet_id=101,
            active_queues=(
                QueueJob(
                    category="fleet",
                    name="Transport → 02:380:08",
                    remaining_seconds=120.0,
                    detail="Outbound",
                    origin_coords="02:380:12",
                ),
                QueueJob(
                    category="fleet",
                    name="Attack → 02:380:15",
                    remaining_seconds=180.0,
                    detail="Outbound",
                    origin_coords="02:380:12",
                ),
            ),
        )
        held_cmd = commander._hold_busy_fleet_slots([st_action], {101: 120.0})
        self.assertFalse(held_cmd[0].executable_now)

        # 2. GameApiBridge POST /command {"command": "station"} guards + dry_run + live dispatch
        fake_client = MagicMock()
        fake_client.__enter__.return_value = fake_client
        fake_client.read_full_snapshot.return_value = st_two
        fake_client.read_planets_overview.return_value = st_two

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
            try:
                bridge.ctx.last_state = st_two

                # Reject foreign target coords (not an owned planet) with clean aborted payload
                res_foreign = bridge.handle_command(
                    {
                        "command": "station",
                        "planet_id": 101,
                        "target_coords": "02:380:15",
                        "ships": {"s11": 5},
                        "dry_run": True,
                    }
                )
                self.assertFalse(res_foreign["executed"])
                self.assertIn("not one of your own", res_foreign["message"])

                # Reject raid colony destination with clean aborted payload
                res_raid = bridge.handle_command(
                    {
                        "command": "station",
                        "planet_id": 101,
                        "target_coords": "02:380:09",
                        "ships": {"s11": 5},
                        "dry_run": True,
                    }
                )
                self.assertFalse(res_raid["executed"])
                self.assertIn("not one of your own", res_raid["message"])

                # Reject same origin == destination with clean aborted payload
                res_same = bridge.handle_command(
                    {
                        "command": "station",
                        "planet_id": 101,
                        "target_coords": "02:380:12",
                        "ships": {"s11": 5},
                        "dry_run": True,
                    }
                )
                self.assertFalse(res_same["executed"])
                self.assertIn("same planet", res_same["message"].lower())

                # Reject s9-only (Solar cells are stationary and stripped)
                with self.assertRaises(ApiRequestError):
                    bridge.handle_command(
                        {
                            "command": "station",
                            "planet_id": 101,
                            "target_coords": "02:380:08",
                            "ships": {"s9": 5},
                            "dry_run": True,
                        }
                    )

                # Live station blocked when allow_transport=False
                with patch("backend.session.browser.is_debug_port_open", return_value=True):
                    res_blocked = bridge.handle_command(
                        {
                            "command": "station",
                            "planet_id": 101,
                            "target_coords": "02:380:08",
                            "ships": {"s11": 5, "s4": 4},
                            "dry_run": False,
                        }
                    )
                self.assertFalse(res_blocked["executed"])
                self.assertIn("allow_transport", res_blocked["message"])

                # Enable allow_transport
                upd = bridge.handle_command({"command": "update_config", "config": {"allow_transport": True}})
                self.assertTrue(upd["ok"])

                # Dry-run succeeds & strips s9 cleanly
                res_dry = bridge.handle_command(
                    {
                        "command": "station",
                        "planet_id": 101,
                        "target_coords": "02:380:08",
                        "ships": {"s11": 5, "s4": 4, "s9": 3},
                        "dry_run": True,
                    }
                )
                self.assertTrue(res_dry["ok"])
                self.assertTrue(res_dry["dry_run"])
                self.assertEqual(res_dry["action"]["kind"], "STATION")
                self.assertIn("5x s11", res_dry["action"]["target_name"])
                self.assertIn("4x s4", res_dry["action"]["target_name"])
                self.assertNotIn("s9", res_dry["action"]["target_name"])

                # Live station delegates to _live_executor when allow_transport=True (origin 102 has 0/3 used slots; 101 is 2/2 full)
                def _ok_st(_c, _s, act, **_kw):
                    return ExecutionResult(
                        action=act,
                        executed=True,
                        validated=True,
                        dry_run=False,
                        message="Dispatched Station to 02:380:12",
                    )

                with (
                    patch("backend.session.browser.is_debug_port_open", return_value=True),
                    patch.object(bridge._live_executor, "execute_action", side_effect=_ok_st),
                ):
                    res_full = bridge.handle_command(
                        {
                            "command": "station",
                            "planet_id": 101,
                            "dest_planet_id": 102,
                            "ships_spec": "5x s11, 4x s4",
                            "dry_run": False,
                        }
                    )
                    res_live = bridge.handle_command(
                        {
                            "command": "station",
                            "planet_id": 102,
                            "dest_planet_id": 101,
                            "ships_spec": "5x s11, 4x s4",
                            "dry_run": False,
                        }
                    )
                self.assertFalse(res_full["executed"])
                self.assertIn("no free fleet slot", res_full["message"].lower())
                self.assertTrue(res_live["ok"])
                self.assertTrue(res_live["executed"])

                # 3. Strictly per-planet _apply_fleet_slot_holds:
                # Planet 101 is 2/2 full -> Planet 101 ATTACK held, while Planet 102 (0/3 used) ATTACK & RECYCLE stay executable!
                sample_iso = [
                    PlannedAction(
                        priority="P2",
                        kind="ATTACK",
                        planet_id=101,
                        planet_coords="02:380:12",
                        target_name="02:380:15",
                        executable_now=True,
                        reason="Hub raid",
                    ),
                    PlannedAction(
                        priority="P2",
                        kind="RECYCLE",
                        planet_id=102,
                        planet_coords="02:380:08",
                        target_name="Rubble -> 02:380:14",
                        executable_now=True,
                        reason="ColonyA recycle",
                    ),
                    PlannedAction(
                        priority="P2",
                        kind="ATTACK",
                        planet_id=102,
                        planet_coords="02:380:08",
                        target_name="02:380:16",
                        executable_now=True,
                        reason="ColonyA raid",
                    ),
                ]
                held_iso = bridge.ledgers.apply_fleet_slot_holds(st_two, sample_iso)
                self.assertFalse(held_iso[0].executable_now)  # Planet 101 full (2/2)
                self.assertTrue(held_iso[1].executable_now)  # Planet 102 free (0/3)
                self.assertTrue(held_iso[2].executable_now)  # Planet 102 free (0/3)

                # Tier #3.5 STATION reservation on origin planet:
                # Planet 101 with 1/2 used (1 free slot) & reserved_spy_slots=0, colony_escape_reserved_slots=0 -> STATION gets the slot, ATTACK on 101 is held!
                bridge.handle_command(
                    {
                        "command": "update_config",
                        "config": {"reserved_spy_slots": 0, "colony_escape_reserved_slots": 0},
                    }
                )
                st_one_free = GameState(
                    universe_id=31,
                    user_id=1,
                    nickname="cmdr",
                    timestamp=2000.0,
                    planets=(p1_busy, p2_free),
                    active_planet_id=101,
                    active_queues=(
                        QueueJob(
                            category="fleet",
                            name="Attack → 02:380:15",
                            remaining_seconds=180.0,
                            detail="Outbound",
                            origin_coords="02:380:12",
                        ),
                    ),
                )
                held_tier = bridge.ledgers.apply_fleet_slot_holds(
                    st_one_free,
                    [
                        st_action,
                        PlannedAction(
                            priority="P2",
                            kind="ATTACK",
                            planet_id=101,
                            planet_coords="02:380:12",
                            target_name="02:380:16",
                            executable_now=True,
                            reason="Hub raid",
                        ),
                    ],
                )
                self.assertTrue(held_tier[0].executable_now)  # STATION takes the last free slot
                self.assertFalse(held_tier[1].executable_now)  # ATTACK held behind STATION
            finally:
                bridge.close()

    def test_4tab_config_optimizer_ai_planner_fleet_planner_and_exports_sync_and_async(self) -> None:
        import time
        from backend.core.model import (
            BuildingOffer,
            EnergyBalance,
            GameState,
            PlanetState,
            Resources,
            UnitOffer,
        )
        from tests.pg_harness import open_test_db as GameDatabase
        from backend.runtime.api.validation import ApiRequestError

        p1 = PlanetState(
            planet_id=701,
            name="Prime",
            coords="01:100:04",
            planet_type="normal",
            temperature=30,
            fields_used=90,
            fields_max=300,
            resources=Resources(pig_iron=250_000, metal=150_000, kryptonite=100_000, spice=60_000),
            storage=Resources(1_000_000, 1_000_000, 1_000_000, 1_000_000),
            energy=EnergyBalance(produced=4000, used=1500),
            buildings={"b1": 12, "b2": 8, "b3": 10, "b4": 8, "b5": 12, "b7": 6, "b8": 8, "b9": 6, "b10": 4},
            ships={"s2": 15, "s10": 8, "s4": 10},
            building_offers=(
                BuildingOffer(1, "Pig iron mine", 12, 13, Resources(25_000, 10_000, 0, 0), True, "Available", "?b=1"),
                BuildingOffer(3, "Kryptonite mine", 10, 11, Resources(15_000, 10_000, 0, 0), True, "Available", "?b=3"),
            ),
            ship_offers=(
                UnitOffer("ship", 4, "Small fighter", 10, Resources(3000, 1000, 0, 0), True, "ship[4]", "Available"),
            ),
        )
        p2 = PlanetState(
            planet_id=702,
            name="Outpost",
            coords="01:100:09",
            planet_type="normal",
            temperature=-40,
            fields_used=60,
            fields_max=310,
            resources=Resources(pig_iron=80_000, metal=50_000, kryptonite=35_000, spice=20_000),
            storage=Resources(1_000_000, 1_000_000, 1_000_000, 1_000_000),
            energy=EnergyBalance(produced=3000, used=1200),
            buildings={"b1": 10, "b2": 6, "b3": 9, "b4": 8, "b5": 11, "b7": 5, "b10": 2},
            ships={"s2": 5},
            building_offers=(
                BuildingOffer(4, "Spice mine", 8, 9, Resources(12_000, 8_000, 0, 0), True, "Available", "?b=4"),
            ),
        )
        st = GameState(
            universe_id=31,
            user_id=1,
            nickname="cmdr",
            timestamp=2000.0,
            planets=(p1, p2),
            active_planet_id=701,
            researches={"r1": 6, "r2": 5, "r3": 4, "r8": 5},
        )
        fast_co_params = {
            "catalogue_grid_size": 120,
            "catalogue_priority_steps": 2,
            "ga_population_size": 8,
            "ga_generations": 3,
            "ga_elite_count": 2,
            "ga_random_seed": 42,
        }
        fast_ai_params = {
            "reward_weeks": 4,
            "ga_population_size": 4,
            "ga_generations": 2,
            "ga_elite_count": 1,
            "ga_random_seed": 42,
            "revalue_every_steps": 20,
        }
        client_factory = MagicMock()
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            db_path = td_path / "planner.db"
            # Seed raid history so SQLite live attack telemetry is populated
            seed_db = GameDatabase(db_path)
            seed_db.record_raid(
                "01:100:12",
                attacked_ts=1500.0,
                outcome="win",
                loot={"pig_iron": 40_000, "metal": 20_000, "kryptonite": 15_000, "spice": 8_000},
            )
            seed_db.close()

            cfg_path = td_path / "cfg.json"
            cfg_path.write_text(
                '{"planner_mode": "priority", "max_planets": 11, "allow_raids": false, "allow_transport": true}',
                encoding="utf-8",
            )
            bridge = GameApiBridge(
                debug_port=19999,
                env_file=td_path / "no.env",
                config_path=cfg_path,
                db_path=db_path,
                log_dir=None,
                client_factory=client_factory,
                ensure_session_fn=lambda: None,
            )
            try:
                bridge.ctx.last_state = st

                # 1. Initial status (2/11 colonies -> locked)
                st_resp = bridge.handle_command({"command": "planner_jobs_status"})
                self.assertTrue(st_resp["ok"])
                self.assertEqual(st_resp["colonies_owned"], 2)
                self.assertEqual(st_resp["max_planets"], 11)
                self.assertFalse(st_resp["live_ai_unlocked"])
                self.assertEqual(st_resp["config_optimizer_job"]["status"], "idle")
                self.assertEqual(st_resp["ai_planner_job"]["status"], "idle")

                # 2. ai_planner_run fails clearly when auto_run_config_if_missing=False and no config target
                with self.assertRaises(ApiRequestError):
                    bridge.handle_command(
                        {
                            "command": "ai_planner_run",
                            "params": fast_ai_params,
                            "auto_run_config_if_missing": False,
                            "sync": True,
                        }
                    )

                # 3. config_optimizer_run (sync=True, auto_replan_ai=False) + export JSON
                co_run = bridge.handle_command(
                    {
                        "command": "config_optimizer_run",
                        "params": fast_co_params,
                        "auto_replan_ai": False,
                        "sync": True,
                    }
                )
                self.assertTrue(co_run["ok"])
                self.assertEqual(co_run["job"]["status"], "completed")
                self.assertEqual(co_run["result"]["schema_version"], 1)
                self.assertEqual(len(co_run["result"]["planets"]), 2)

                co_get = bridge.handle_command({"command": "config_optimizer_get"})
                self.assertTrue(co_get["ok"])
                self.assertIsNotNone(co_get["active"])
                self.assertEqual(len(co_get["runs"]), 1)
                self.assertIn("target_ship_key", co_get["default_params"])
                self.assertEqual(co_get["planet_specializations"], {})
                self.assertIn("kryptonite", co_get["specialization_options"])

                # 3b. Per-planet specialization lock persistence & sticky rerun via API commands
                spec_set = bridge.handle_command(
                    {
                        "command": "config_optimizer_set_specializations",
                        "planet_specializations": {"701": "kryptonite"},
                        "replace": True,
                    }
                )
                self.assertTrue(spec_set["ok"])
                self.assertEqual(spec_set["planet_specializations"], {"701": "kryptonite"})
                self.assertEqual(spec_set["locked_planets_count"], 1)

                co_get_locked = bridge.handle_command({"command": "config_optimizer_get"})
                self.assertEqual(co_get_locked["planet_specializations"], {"701": "kryptonite"})

                co_run_locked = bridge.handle_command(
                    {
                        "command": "config_optimizer_run",
                        "params": {**fast_co_params, "warehouse_hours_of_production": 26.0},
                        "auto_replan_ai": False,
                        "sync": True,
                    }
                )
                self.assertTrue(co_run_locked["ok"])
                p701 = next(p for p in co_run_locked["result"]["planets"] if p["planet_id"] == 701)
                self.assertEqual(p701["locked_specialization"], "kryptonite")
                self.assertEqual(p701["detected_specialization"], "kryptonite")
                self.assertEqual(co_run_locked["result"]["summary"]["locked_planets_count"], 1)

                # Clear specialization locks back to auto
                spec_clear = bridge.handle_command(
                    {
                        "command": "config_optimizer_set_specializations",
                        "planet_specializations": {},
                        "replace": True,
                    }
                )
                self.assertEqual(spec_clear["planet_specializations"], {})

                with self.assertRaises(ApiRequestError):
                    bridge.handle_command({"command": "config_optimizer_export"})

                # 4. ai_planner_run (sync=True) + ai_planner_get pagination/search/graph + export TXT
                ai_run = bridge.handle_command(
                    {
                        "command": "ai_planner_run",
                        "params": fast_ai_params,
                        "sync": True,
                    }
                )
                self.assertTrue(ai_run["ok"])
                self.assertEqual(ai_run["job"]["status"], "completed")
                self.assertGreater(len(ai_run["result"]["steps"]), 0)

                ai_get = bridge.handle_command(
                    {
                        "command": "ai_planner_get",
                        "window_size": 25,
                        "page": 1,
                        "page_size": 10,
                        "search": "mine",
                    }
                )
                self.assertTrue(ai_get["ok"])
                self.assertTrue(ai_get["has_plan"])
                self.assertIsInstance(ai_get["active_summary"], dict)
                self.assertIsInstance(ai_get["weekly_breakdown"], list)
                self.assertEqual(ai_get["graph"]["planner_mode"], "ai_planner")
                self.assertLessEqual(len(ai_get["steps_page"]["items"]), 10)
                self.assertGreaterEqual(ai_get["attack_telemetry"]["sample_count"], 1)
                self.assertFalse(ai_get["live_ai_unlocked"])
                self.assertIsInstance(ai_get.get("smelting"), dict)
                self.assertIn("initial_live_mode", ai_get["smelting"])
                self.assertIn("initial_target_enabled", ai_get["smelting"])
                self.assertIsInstance(ai_get["smelting"].get("smelting_events"), list)
                self.assertIsInstance(ai_get["smelting"].get("planets"), list)
                self.assertIsInstance(ai_get.get("live_blast_furnace"), dict)
                self.assertIn("mode", ai_get["live_blast_furnace"])

                with self.assertRaises(ApiRequestError):
                    bridge.handle_command({"command": "ai_planner_export"})

                # 5. fleet_planner_get with isolated config preview override (no mutation of active config)
                fp_get = bridge.handle_command(
                    {
                        "command": "fleet_planner_get",
                        "config": {"allow_raids": True, "shipyard_targets": {"small-fighter": 20}},
                    }
                )
                self.assertTrue(fp_get["ok"])
                self.assertEqual(fp_get["graph"]["planner_mode"], "fleet_planner")
                self.assertIsInstance(fp_get["slot_budgets"], list)
                self.assertTrue(fp_get["config"]["allow_raids"])
                self.assertFalse(bridge.strategy_config.allow_raids)
                self.assertIn("available_budget", fp_get["spare_budget"])

                # 6. Non-blocking async background worker + auto-replan chaining (sync=False)
                async_resp = bridge.handle_command(
                    {
                        "command": "config_optimizer_run",
                        "params": fast_co_params,
                        "auto_replan_ai": True,
                        "sync": False,
                    }
                )
                self.assertTrue(async_resp["ok"])
                self.assertIn(async_resp["job"]["status"], ("running", "completed"))
                # Verify /health and planner_jobs_status never block while background GA runs
                deadline = time.monotonic() + 20.0
                done_co = False
                done_ai = False
                while time.monotonic() < deadline:
                    polled = bridge.handle_command({"command": "planner_jobs_status"})
                    co_j = polled["config_optimizer_job"]
                    ai_j = polled["ai_planner_job"]
                    if co_j["status"] == "completed" and (co_j.get("run_id") or 0) >= 2:
                        done_co = True
                    if done_co and ai_j["status"] == "completed" and (ai_j.get("run_id") or 0) >= 2:
                        done_ai = True
                        break
                    time.sleep(0.05)
                self.assertTrue(done_co, "Background config_optimizer_run did not complete")
                self.assertTrue(done_ai, "Chained auto-replan ai_planner_run did not complete")
                # Zero Selenium/browser client invocations across all planner jobs!
                self.assertEqual(client_factory.call_count, 0)
            finally:
                bridge.close()

    def test_flight_expected_delivered_enrichment_planet_renaming_building_requests_and_v014_dashboard(self) -> None:
        import time as _time
        from types import SimpleNamespace
        from backend.parsing.models import (
            GalaxySlot,
            InboxMessage,
            SpyReport,
        )

        now_ts = _time.time()
        fixed_mono = _time.monotonic()
        fixed_state_clock = SimpleNamespace(monotonic=lambda: fixed_mono, time=_time.time, sleep=_time.sleep)
        no_browser_calls = MagicMock(side_effect=AssertionError("unexpected browser snapshot fetch during cached test"))
        with (
            patch("backend.runtime.bridge.state_cache.time", fixed_state_clock),
            tempfile.TemporaryDirectory(prefix="si_api_rc_") as tmp,
        ):
            db_path = Path(tmp) / "rc.db"
            cfg_path = Path(tmp) / "config.json"
            bridge = GameApiBridge(
                db_path=db_path,
                config_path=cfg_path,
                log_dir=Path(tmp) / "logs",
                client_factory=no_browser_calls,
                ensure_session_fn=lambda: None,
            )
            try:
                assert bridge._db is not None
                # Seed spy intel for outbound ATTACK and debris for outbound RECYCLE
                bridge._db.record_spy_report(
                    SpyReport(
                        target_coords="02:378:15",
                        owner="IdleFarm",
                        resources=Resources(pig_iron=40_000, metal=20_000, kryptonite=10_000, spice=4_000),
                    ),
                    ts=now_ts - 120.0,
                )
                bridge.intel_sync.persist_galaxy_slots(
                    [
                        GalaxySlot(
                            coords="02:381:06",
                            position=6,
                            name="Rubble",
                            owner="Idle",
                            status_color="yellow",
                            has_debris=True,
                            debris_pig_iron=30_000,
                            debris_metal=20_000,
                            debris_kryptonite=10_000,
                            debris_spice=5_000,
                        )
                    ]
                )
                # Seed battle + recycle report for V014 loot_recycle_history
                bridge._db.record_game_messages(
                    [
                        InboxMessage(
                            msg_uid="id:rc_atk_1",
                            server_msg_id="rc_atk_1",
                            folder_type="attack",
                            category="battle_report",
                            msg_date_text="2026-11-18 14:00:00",
                            sender="System",
                            subject="Battle report [02:378:15]",
                            coords="02:378:15",
                            body_text="You won the battle and stole 6000 Pig iron, 4000 Metal.",
                            parsed_data={
                                "outcome": "win",
                                "loot": {"pig_iron": 6000, "metal": 4000, "kryptonite": 0, "spice": 0},
                            },
                        ),
                        InboxMessage(
                            msg_uid="id:rc_rec_1",
                            server_msg_id="rc_rec_1",
                            folder_type="inbox",
                            category="recycle_report",
                            msg_date_text="2026-11-18 14:05:00",
                            sender="System",
                            subject="Space rubble [02:381:06] recycling report",
                            coords="02:381:06",
                            body_text="Your fleet (4 Recycler) processed 2500 Kryptonite, 500 Spice pieces of rubble there.",
                            parsed_data={
                                "recycler_count": 4,
                                "harvested": {"pig_iron": 0, "metal": 0, "kryptonite": 2500, "spice": 500},
                            },
                        ),
                    ],
                    ts=now_ts - 60.0,
                )
                # Record a live transport dispatch so returning TRANSPORT matches delivered_cargo
                bridge.ledgers.record_transport_dispatch_locked(
                    origin_coords="02:380:12",
                    dest_coords="02:380:08",
                    cargo=Resources(18_000, 12_000, 4_000, 1_000),
                    ships="2 Large transport",
                    source="dispatch",
                    ts=now_ts - 180.0,
                )

                p1 = PlanetState(
                    planet_id=501,
                    name="Homeworld",
                    coords="02:380:12",
                    planet_type="normal",
                    temperature=20,
                    fields_used=40,
                    fields_max=300,
                    resources=Resources(50_000, 50_000, 30_000, 20_000),
                    storage=Resources(200_000, 200_000, 200_000, 200_000),
                    energy=EnergyBalance(produced=500, used=200),
                    buildings={"b1": 12, "b2": 10, "b3": 8, "b4": 6, "b5": 10},
                    ships={"s9": 10},
                )
                p2 = PlanetState(
                    planet_id=502,
                    name="Colony Beta",
                    coords="02:380:08",
                    planet_type="normal",
                    temperature=10,
                    fields_used=20,
                    fields_max=310,
                    resources=Resources(100, 100, 100, 100),
                    storage=Resources(100_000, 100_000, 100_000, 100_000),
                    energy=EnergyBalance(produced=300, used=100),
                    buildings={"b1": 8, "b2": 6, "b3": 4, "b4": 3, "b5": 6},
                )
                queues = (
                    # Outbound ATTACK with 1 Large transport (30k cap < 37k 50% loot -> capped to 30k!)
                    QueueJob(
                        category="fleet",
                        name="Attack → [02:378:15] IdleFarm",
                        detail="outbound · 1 Large transport",
                        origin_coords="02:380:12",
                        remaining_seconds=300.0,
                        finish_ts=now_ts + 300.0,
                    ),
                    # Outbound RECYCLE with 1 Recycler (25k cap < 65k debris -> capped to 25k!)
                    QueueJob(
                        category="fleet",
                        name="Recycle → [02:381:06] Debris",
                        detail="outbound · 1 Recycler",
                        origin_coords="02:380:12",
                        remaining_seconds=400.0,
                        finish_ts=now_ts + 400.0,
                    ),
                    # Outbound TRANSPORT to Colony Beta (populates both expected_cargo and building_resource_requests!)
                    QueueJob(
                        category="fleet",
                        name="Transport → [02:380:08] Colony Beta",
                        detail="outbound · 2 Large transport",
                        origin_coords="02:380:12",
                        cargo=Resources(20_000, 10_000, 5_000, 0),
                        remaining_seconds=250.0,
                        finish_ts=now_ts + 250.0,
                    ),
                    # Returning TRANSPORT matching persisted dispatch
                    QueueJob(
                        category="fleet",
                        name="Transport ↩ [02:380:08] Colony Beta",
                        detail="returning · 2 Large transport",
                        origin_coords="02:380:12",
                        cargo=None,
                        remaining_seconds=220.0,
                        finish_ts=now_ts + 220.0,
                    ),
                    # Returning TRANSPORT with NO matching dispatch (still delivered=True, delivered_cargo=None)
                    QueueJob(
                        category="fleet",
                        name="Transport ↩ [02:399:01] Unknown",
                        detail="returning · 1 Small transport",
                        origin_coords="02:380:12",
                        cargo=None,
                        remaining_seconds=180.0,
                        finish_ts=now_ts + 180.0,
                    ),
                )
                st = GameState(
                    universe_id=31,
                    user_id=77,
                    nickname="cmdr",
                    timestamp=now_ts,
                    planets=(p1, p2),
                    active_planet_id=501,
                    active_queues=queues,
                    researches={"r1": 4, "r2": 4},
                )
                bridge.state_cache.record_state(
                    st, fetched_buildings=True, fetched_home=True, observed_active_planet=True
                )

                # Seed a Config Optimizer result and AI-Planner result to test custom name overlay
                bridge._db.record_config_optimizer_run(
                    {
                        "summary": {"total_planets": 2},
                        "planets": [
                            {"planet_id": 501, "coords": "02:380:12", "name": "Homeworld"},
                            {"planet_id": 502, "coords": "02:380:08", "name": "Colony Beta"},
                        ],
                    },
                    set_active=True,
                )
                bridge._db.record_ai_planner_run(
                    {
                        "summary": {"total_steps": 1},
                        "steps": [
                            {
                                "seq": 1,
                                "week": 1,
                                "kind": "BUILD",
                                "planet_id": 502,
                                "planet_coords": "02:380:08",
                                "planet_name": "Colony Beta",
                                "entity_key": "b2",
                                "entity_name": "Blast furnace",
                                "target_level": 7,
                            }
                        ],
                    },
                    set_active=True,
                )

                # 1. Planet Renaming: invalid planet_id rejected
                with self.assertRaises(ApiRequestError):
                    bridge.handle_command({"command": "rename_planet", "planet_id": 9999, "name": "Nope"})

                # Single rename
                ren = bridge.handle_command({"command": "rename_planet", "planet_id": 501, "name": "Capital Prime"})
                self.assertTrue(ren["ok"])
                self.assertEqual(ren["name"], "Capital Prime")
                self.assertEqual(ren["custom_name"], "Capital Prime")
                self.assertEqual(ren["game_name"], "Homeworld")
                self.assertEqual(ren["custom_planet_names"], {"501": "Capital Prime"})

                # Batch rename
                ren_b = bridge.handle_command({"command": "rename_planet", "planet_names": {"502": "Metal Forge"}})
                self.assertTrue(ren_b["ok"])
                self.assertEqual(ren_b["custom_planet_names"], {"501": "Capital Prime", "502": "Metal Forge"})

                # Raw _last_state planet names stay completely untouched (Selenium safety!)
                self.assertEqual(bridge.ctx.last_state.planets[0].name, "Homeworld")
                self.assertEqual(bridge.ctx.last_state.planets[1].name, "Colony Beta")

                # 2. Verify /dashboard payload: custom names, expected/delivered flights, building_resource_requests, V014 telemetry
                bridge.dashboard(refresh=False)
                bridge.wait_for_snapshot_rebuild()
                dash = bridge.dashboard(refresh=False)
                self.assertEqual(dash["custom_planet_names"], {"501": "Capital Prime", "502": "Metal Forge"})
                p_by_id = {p["planet_id"]: p for p in dash["state"]["planets"]}
                self.assertEqual(p_by_id[501]["name"], "Capital Prime")
                self.assertEqual(p_by_id[501]["game_name"], "Homeworld")
                self.assertEqual(p_by_id[501]["custom_name"], "Capital Prime")
                self.assertEqual(p_by_id[502]["name"], "Metal Forge")

                q_list = dash["state"]["active_queues"]
                atk_q = next(q for q in q_list if "Attack →" in q["name"])
                self.assertIsNotNone(atk_q["expected_cargo"])
                atk_tot = sum(atk_q["expected_cargo"].values())
                self.assertEqual(atk_tot, 30_000)

                rec_q = next(q for q in q_list if "Recycle →" in q["name"])
                self.assertIsNotNone(rec_q["expected_cargo"])
                self.assertEqual(sum(rec_q["expected_cargo"].values()), 25_000)

                trn_out_q = next(q for q in q_list if "Transport →" in q["name"])
                self.assertEqual(trn_out_q["expected_cargo"]["pig_iron"], 20_000)
                self.assertFalse(trn_out_q["delivered"])

                trn_ret_matched = next(q for q in q_list if "Transport ↩" in q["name"] and "02:380:08" in q["name"])
                self.assertTrue(trn_ret_matched["delivered"])
                self.assertIsNotNone(trn_ret_matched["delivered_cargo"])
                self.assertEqual(trn_ret_matched["delivered_cargo"]["pig_iron"], 18_000)
                self.assertEqual(trn_ret_matched["delivered_cargo"]["metal"], 12_000)

                trn_ret_unmatched = next(q for q in q_list if "Transport ↩" in q["name"] and "02:399:01" in q["name"])
                self.assertTrue(trn_ret_unmatched["delivered"])
                self.assertIsNone(trn_ret_unmatched["delivered_cargo"])

                # Building Queue resource requests include the in-flight transport to Metal Forge (502)
                reqs = dash["building_resource_requests"]
                in_flight_req = next((r for r in reqs if r["status"] == "in_flight" and r["planet_id"] == 502), None)
                self.assertIsNotNone(in_flight_req)
                assert in_flight_req is not None
                self.assertEqual(in_flight_req["planet_name"], "Metal Forge")
                self.assertEqual(in_flight_req["source_name"], "Capital Prime")
                self.assertEqual(in_flight_req["pig_iron"], 20_000)
                self.assertEqual(in_flight_req["metal"], 10_000)

                # V014 hourly production & loot/recycle telemetry on /dashboard
                self.assertGreater(dash["current_hourly_production"]["total_per_hour"], 0.0)
                self.assertEqual(dash["current_hourly_production"]["planet_count"], 2)
                self.assertGreaterEqual(len(dash["hourly_production_history"]), 1)
                self.assertEqual(len(dash["loot_recycle_history"]), 24)
                self.assertEqual(dash["loot_recycle_summary"]["total_stolen"], 10_000.0)
                self.assertEqual(dash["loot_recycle_summary"]["total_recycled"], 3_000.0)
                self.assertEqual(dash["loot_recycle_summary"]["grand_total"], 13_000.0)

                # 3. Verify /state, config_optimizer_get, and ai_planner_get reflect custom names
                st_out = bridge.get_state(include_buildings=False)
                self.assertEqual(st_out["custom_planet_names"], {"501": "Capital Prime", "502": "Metal Forge"})
                self.assertEqual(st_out["planets"][0]["name"], "Capital Prime")
                self.assertEqual(st_out["planets"][0]["game_name"], "Homeworld")

                co_get = bridge.handle_command({"command": "config_optimizer_get"})
                self.assertEqual(co_get["custom_planet_names"], {"501": "Capital Prime", "502": "Metal Forge"})
                self.assertEqual(co_get["active"]["result"]["planets"][0]["name"], "Capital Prime")
                self.assertEqual(co_get["active"]["result"]["planets"][0]["game_name"], "Homeworld")

                ai_get = bridge.handle_command({"command": "ai_planner_get"})
                self.assertEqual(ai_get["custom_planet_names"], {"501": "Capital Prime", "502": "Metal Forge"})
                self.assertEqual(ai_get["steps_page"]["items"][0]["planet_name"], "Metal Forge")

                # Clear override back to game name
                clr = bridge.handle_command({"command": "rename_planet", "planet_id": 501, "name": ""})
                self.assertEqual(clr["name"], "Homeworld")
                self.assertIsNone(clr["custom_name"])
                self.assertNotIn("501", clr["custom_planet_names"])
                no_browser_calls.assert_not_called()
            finally:
                bridge.close()


if __name__ == "__main__":
    unittest.main()
