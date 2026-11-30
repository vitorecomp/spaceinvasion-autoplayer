"""Tests for the local Game HTTP API, Commander client, and hot-reloader (part 2)."""

from __future__ import annotations
from dataclasses import asdict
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
from backend.runtime.commander_client import (
    GameApiClient,
    GameApiError,
)
from backend.core.config import StrategyConfig
from backend.runtime.logs import append_tick_logs
from backend.core.model import (
    BuildingOffer,
    EnergyBalance,
    GameState,
    PlanetState,
    QueueJob,
    Resources,
    TutorialStatus,
    TutorialTask,
)
from backend.core.model import PlannedAction
from typing import Any, Optional
from tests.unit.runtime.api_commander_state import sample_api_state

_sample_state = sample_api_state


class TestApiAndCommanderPart2(unittest.TestCase):
    def test_plan_override_normalizes_legacy_ga_nn_and_keeps_optimizer_summary_null(self) -> None:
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
            bridge.handle_command(
                {"command": "update_config", "config": {"ga_population_size": 8, "ga_generations": 2}}
            )

            res_pri = bridge.handle_command({"command": "plan"})
            self.assertEqual(res_pri["planner_mode"], "priority")
            self.assertIsNone(res_pri["optimizer_summary"])

            # Legacy ga_nn override normalizes cleanly to priority without mutating config
            res_ga = bridge.handle_command({"command": "plan", "planner_mode": "ga_nn"})
            self.assertEqual(res_ga["planner_mode"], "priority")
            self.assertIsNone(res_ga["optimizer_summary"])
            self.assertEqual(bridge.strategy_config.planner_mode, "priority")

            with patch("backend.session.browser.is_debug_port_open", return_value=True):
                dash_pri = bridge.dashboard(refresh=False)
            self.assertEqual(dash_pri["planner_mode"], "priority")
            self.assertIsNone(dash_pri["optimizer_summary"])

            # Switching config to ai_planner updates planner_mode cleanly; optimizer_summary remains None
            bridge.handle_command({"command": "update_config", "config": {"planner_mode": "ai_planner"}})
            with patch("backend.session.browser.is_debug_port_open", return_value=True):
                dash_ai = bridge.dashboard(refresh=False)
            self.assertEqual(dash_ai["planner_mode"], "ai_planner")
            self.assertIsNone(dash_ai["optimizer_summary"])

            bridge.handle_command({"command": "update_config", "config": {"planner_mode": "priority"}})
            with patch("backend.session.browser.is_debug_port_open", return_value=True):
                dash_after = bridge.dashboard(refresh=False)
            self.assertEqual(dash_after["planner_mode"], "priority")
            self.assertIsNone(dash_after["optimizer_summary"])

    def test_sid_and_uppercase_sid_redaction_across_api_endpoints(self) -> None:
        from dataclasses import replace as dc_replace
        from backend.parsing.models import GalaxySlot

        secret = "secretToken_XYZ999"
        base = _sample_state()
        p0 = base.planets[0]
        leaky_offer = dc_replace(
            p0.building_offers[1],
            name=f"Pig iron mine sid={secret}",
            can_build=False,
            build_href=f"indexInternal.es?action=internalBuildItem&buildingID=1&SID={secret}",
        )
        leaky_planet = dc_replace(
            p0,
            name=f"Homeworld sid={secret}",
            resources=Resources(0, 0, 0, 0),
            buildings={"b1": 0, "b3": 0, "b5": 3},
            building_names={"b1": f"Pig iron mine sid={secret}", "b3": "Kryptonite mine", "b5": "Fusion plant"},
            building_offers=(leaky_offer,),
        )
        leaky_tut = TutorialStatus(
            step=2,
            total_steps=11,
            tasks=(
                TutorialTask(
                    f"Increase your Pig iron mine level 0 / 5 sid={secret}",
                    f"Pig iron mine sid={secret}",
                    1,
                    0,
                    5,
                ),
            ),
            reward_text=f"1000 Pig iron sid={secret}",
            can_complete=False,
        )
        leaky_state = dc_replace(
            base,
            planets=(leaky_planet,),
            research_names={"r1": f"Mining technology SID={secret}"},
            tutorial=leaky_tut,
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "state" / "backend.db"
            cfg_path = tmp_path / "config.json"
            nav_html = (
                f'<a href="indexInternal.es?action=internalHome&SID={secret}" '
                f"onclick=\"go('indexInternal.es?sid={secret}')\">Home</a>"
                f'<a href="indexInternal.es?SID={secret}&action=internalBuildings">Buildings</a>'
            )
            fake_client = MagicMock()
            fake_client.__enter__.return_value = fake_client
            fake_client.driver = MagicMock(
                current_url=f"https://spaceinvasion.bitmeup.com/indexGame.es?SID={secret}",
                page_source=nav_html,
            )
            fake_client.read_full_snapshot.return_value = leaky_state

            import time as _boot_time

            with patch("time.time", return_value=_boot_time.time() - 601.0):
                bridge = GameApiBridge(
                    debug_port=9222,
                    config_path=cfg_path,
                    log_dir=None,
                    db_path=db_path,
                    client_factory=lambda _port: fake_client,
                    ensure_session_fn=lambda: None,
                )
            try:
                assert bridge._db is not None
                bridge._db.record_galaxy_slots(
                    [
                        GalaxySlot(
                            coords="02:380:04",
                            position=4,
                            name=f"BlueP SID={secret}",
                            owner=f"Ally sid={secret}",
                            status_color="blue",
                        )
                    ]
                )

                bridge.get_state(include_buildings=True)
                tick_wait = bridge.handle_command({"command": "tick_once", "dry_run": True})
                self.assertFalse(tick_wait["executed"])
                self.assertNotIn(secret, json.dumps(tick_wait))
                self.assertIn("Waiting:", tick_wait["message"])

                with patch("backend.session.browser.is_debug_port_open", return_value=True):
                    dash = bridge.dashboard(refresh=False)
                self.assertNotIn(secret, json.dumps(dash))

                eta_res = bridge.handle_command({"command": "buildings_eta"})
                self.assertNotIn(secret, json.dumps(eta_res))

                db_res = bridge.handle_command({"command": "db_summary"})
                self.assertNotIn(secret, json.dumps(db_res))
            finally:
                if bridge._db is not None:
                    bridge._db.close()

    def test_tier5_sid_pct3d_log_redaction_stale_research_active_prereqs_and_commander_asteroid_cap(self) -> None:
        from backend.runtime.logs import append_api_log
        from backend.core.model import (
            QueueJob,
            ResearchOffer,
            UnitOffer,
        )

        with tempfile.TemporaryDirectory(prefix="si_t5_api_") as tmp:
            log_dir = Path(tmp) / "logs"
            jsonl_p, txt_p = append_api_log(
                log_dir,
                method="POST",
                path="/command?sid=PLAIN_SECRET_11&x=1&sid%3DENC_SECRET_22",
                status=200,
                payload={"cmd": "ok", "next": "url?sid%3DENC_SECRET_22"},
            )
            for content in (jsonl_p.read_text(encoding="utf-8"), txt_p.read_text(encoding="utf-8")):
                self.assertNotIn("PLAIN_SECRET_11", content)
                self.assertNotIn("ENC_SECRET_22", content)

            # _merge_cached_offers clears stale active=True when no research queue job exists
            def _mk_p(buildings: dict[str, int], planet_type: str = "normal", **kw) -> PlanetState:
                return PlanetState(
                    planet_id=1,
                    name="Home",
                    coords="01:001:01",
                    planet_type=planet_type,
                    temperature=20,
                    fields_used=10,
                    fields_max=200,
                    resources=Resources(50_000, 50_000, 50_000, 50_000),
                    storage=Resources(100_000, 100_000, 100_000, 100_000),
                    energy=EnergyBalance(200, 50),
                    buildings=buildings,
                    **kw,
                )

            p0 = _mk_p({"b8": 2, "b9": 2})
            prev_st = GameState(
                31,
                1,
                "u",
                100.0,
                (p0,),
                active_planet_id=1,
                research_offers=(
                    ResearchOffer(
                        2,
                        "r2",
                        "Energy technology",
                        0,
                        1,
                        cost=Resources(),
                        status_text="Active",
                        can_research=False,
                        active=True,
                    ),
                ),
            )
            cur_st = GameState(
                31,
                1,
                "u",
                110.0,
                (p0,),
                active_planet_id=1,
                research_offers=(),
                active_queues=(),
            )
            cfg_p = Path(tmp) / "cfg.json"
            bridge = GameApiBridge(
                client_factory=lambda _port: MagicMock(),
                config_path=cfg_p,
                db_path=Path(tmp) / "bridge.db",
                log_dir=log_dir,
            )
            try:
                bridge.ctx.last_state = prev_st
                merged = bridge.state_cache.merge_cached_offers(cur_st)
                self.assertFalse(merged.research_offers[0].active)

                # Missing prereqs rejected even when status_text mentions insufficient resources
                locked_r_st = GameState(
                    31,
                    1,
                    "u",
                    120.0,
                    (_mk_p({"b8": 2, "b9": 1}),),
                    active_planet_id=1,
                    research_offers=(
                        ResearchOffer(
                            11,
                            "r11",
                            "Particle technology",
                            0,
                            1,
                            cost=Resources(),
                            can_research=False,
                            status_text="not enough resources",
                        ),
                    ),
                )
                r_act = bridge.plan_assembly.find_research_action(locked_r_st, 11, 1)
                self.assertFalse(r_act.executable_now)

                locked_s_st = GameState(
                    31,
                    1,
                    "u",
                    120.0,
                    (
                        _mk_p(
                            {"b9": 1},
                            ship_offers=(
                                UnitOffer(
                                    "ship",
                                    6,
                                    "Destroyer",
                                    0,
                                    cost=Resources(),
                                    can_build=False,
                                    status_text="insufficient resources",
                                ),
                            ),
                        ),
                    ),
                    active_planet_id=1,
                )
                s_act = bridge.plan_assembly.find_ship_action(locked_s_st, 6, 1, 1)
                self.assertFalse(s_act.executable_now)
            finally:
                if bridge._db is not None:
                    bridge._db.close()

            # commander NaN min_backoff + asteroid queue cap=1 skips unnecessary include_buildings=True refresh
            self.assertEqual(commander.compute_rate_limit_backoff("30 page views", min_backoff=float("nan")), 45.0)
            ast_p = _mk_p({"b18": 1}, planet_type="asteroid")
            ast_st = GameState(
                31,
                1,
                "u",
                100.0,
                (ast_p,),
                active_planet_id=1,
                active_queues=(QueueJob("building", "Sensor", building_id=18, target_level=2),),
            )
            mock_api = MagicMock()
            mock_api.get_state.return_value = ast_st
            commander.run_commander_tick(mock_api, live=False, include_buildings=False, max_actions=1)
            self.assertEqual(mock_api.get_state.call_count, 1)

    def test_attack_blocks_dark_red_and_state_dashboard_log_huge_ints_safe(self) -> None:
        import math
        import requests
        from backend.core import catalog as game_data
        from backend.parsing.models import GalaxySlot
        from backend.runtime.logs import append_api_log

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            cfg_path = tp / "config.json"
            cfg_path.write_text(
                '{"planner_mode": "priority", "allow_raids": true, "allow_pvp_in_az": true}',
                encoding="utf-8",
            )
            exact_pid = 10**18 + 123456789
            p_huge = PlanetState(
                planet_id=exact_pid,
                name="Colony",
                coords="02:380:12",
                planet_type="normal",
                temperature=31,
                fields_used=5,
                fields_max=10**1_000_000,
                resources=Resources(10**1_000_000, 1000, 500, 1000),
                storage=Resources(100000, 100000, 100000, 100000),
                energy=EnergyBalance(10**5000, 100),
                buildings={"b1": 10**1_000_000, "b5": 5},
                ships={"s1": 10**1_000_000, "s4": 10},
            )
            st_huge = GameState(
                universe_id=31,
                user_id=1,
                nickname="Tester",
                timestamp=1_700_000_000.0,
                planets=(p_huge,),
                active_planet_id=exact_pid,
                account_points=10**1_000_000,
                account_rank=5,
            )
            fake_client = MagicMock()
            fake_client.__enter__.return_value = fake_client
            fake_client.driver = MagicMock(current_url="https://uni/indexGame.es?action=internalHome")
            fake_client.read_full_snapshot.return_value = st_huge

            bridge = GameApiBridge(
                debug_port=9222,
                config_path=cfg_path,
                log_dir=tp / "logs",
                db_path=tp / "state.db",
                client_factory=lambda _port: fake_client,
                ensure_session_fn=lambda: None,
            )
            server = create_api_server(bridge, host="127.0.0.1", port=0)
            port = server.server_address[1]
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                bridge._db.record_galaxy_slots(
                    [GalaxySlot("05:010:03", 3, "DarkTarget", "Titan", "dark_red")],
                    ts=1_700_000_000.0,
                )
                with patch("backend.session.browser.is_debug_port_open", return_value=True):
                    r_atk = requests.post(
                        f"http://127.0.0.1:{port}/command",
                        json={"command": "attack", "target_coords": "05:010:03", "dry_run": False},
                        timeout=5,
                    )
                    self.assertEqual(r_atk.status_code, 200)
                    atk_data = r_atk.json()
                    self.assertFalse(atk_data.get("executed"))
                    self.assertIn("protected", str(atk_data.get("message", "")).lower())

                    r_state = requests.get(f"http://127.0.0.1:{port}/state", timeout=5)
                    self.assertEqual(r_state.status_code, 200)
                    st_payload = json.loads(
                        r_state.text,
                        parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)),
                    )
                    self.assertEqual(st_payload["planets"][0]["planet_id"], exact_pid)
                    self.assertEqual(st_payload["account_points"], game_data.MAX_JSON_SAFE_INT)

                    r_dash = requests.get(f"http://127.0.0.1:{port}/dashboard", timeout=5)
                    self.assertEqual(r_dash.status_code, 200)
                    dash_payload = json.loads(
                        r_dash.text,
                        parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)),
                    )
                    self.assertTrue(dash_payload["ok"])

                    r_nan = requests.post(
                        f"http://127.0.0.1:{port}/command",
                        data=b'{"command":"plan","x":NaN}',
                        headers={"Content-Type": "application/json"},
                        timeout=5,
                    )
                    self.assertEqual(r_nan.status_code, 400)

                append_tick_logs(
                    tp / "logs",
                    source="commander",
                    tick=1,
                    mode="priority",
                    state=st_huge,
                    actual_action=None,
                    actual_result={"ok": True, "nan": float("nan"), "huge": 10**1_000_000},
                    next_action=None,
                )
                append_api_log(
                    tp / "logs",
                    method="POST",
                    path="/command",
                    status=200,
                    payload={"huge": 10**1_000_000, "inf": float("inf")},
                    response={"huge": 10**400, "nan": float("nan")},
                )
                for jf in (tp / "logs").glob("*.jsonl"):
                    for line in jf.read_text(encoding="utf-8").splitlines():
                        json.loads(line, parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)))
            finally:
                server.shutdown()
                server.server_close()
                bridge._db.close()

    def test_bug01_commander_client_non_dict_json_loop_recovery_and_selenium_free(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import io
        import os
        import subprocess
        import sys

        routes: dict[str, list[tuple[int, str]]] = {}

        class _MockHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args) -> None:
                return

            def _reply(self, status: int, body: str) -> None:
                raw = body.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                path = self.path.split("?", 1)[0]
                seq = routes.get(path)
                if seq:
                    st_code, payload = seq.pop(0) if len(seq) > 1 else seq[0]
                    self._reply(st_code, payload)
                    return
                self._reply(404, '{"ok":false,"error":"not found"}')

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0") or "0")
                if length > 0:
                    self.rfile.read(length)
                path = self.path.split("?", 1)[0]
                seq = routes.get(path)
                if seq:
                    st_code, payload = seq.pop(0) if len(seq) > 1 else seq[0]
                    self._reply(st_code, payload)
                    return
                self._reply(404, '{"ok":false,"error":"not found"}')

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        base_url = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            with GameApiClient(base_url=base_url, timeout=2.0) as client:
                for path, st_code, body in (
                    ("/health", 200, "[]"),
                    ("/health", 200, "null"),
                    ("/health", 200, '"bad"'),
                    ("/health", 200, "123"),
                    ("/bot_status", 502, '["bad"]'),
                    ("/state", 500, "null"),
                    ("/command", 400, '"bad"'),
                    ("/command", 429, '["rate"]'),
                ):
                    routes[path] = [(st_code, body)]
                    with self.assertRaises(GameApiError) as exc_ctx:
                        if path == "/health":
                            client.health()
                        elif path == "/bot_status":
                            client.get_bot_control()
                        elif path == "/state":
                            client.get_state()
                        else:
                            client.send_command({"command": "plan"})
                    if st_code == 429:
                        self.assertIn("429", str(exc_ctx.exception))

            # compute_rate_limit_backoff handles 10**400 and huge retry-after numbers safely
            backoff_val = commander.compute_rate_limit_backoff(
                f"retry after {'9' * 500}s",
                {"retry_after": 10**400},
                min_backoff=10**400,  # type: ignore[arg-type]
            )
            self.assertIsNotNone(backoff_val)
            self.assertTrue(math.isfinite(float(backoff_val)))

            # Test commander.main --loop recovery after tick 1 502 ["bad"] and 200 null
            state_dict = {
                "universe_id": 31,
                "user_id": 1,
                "nickname": "CmdTest",
                "timestamp": 1_700_000_000.0,
                "active_planet_id": 101,
                "planets": [
                    {
                        "planet_id": 101,
                        "name": "Home",
                        "coords": "01:010:01",
                        "planet_type": "normal",
                        "temperature": 20,
                        "fields_used": 10,
                        "fields_max": 200,
                        "resources": {"pig_iron": 500, "metal": 100, "kryptonite": 100, "spice": 50},
                        "storage": {"pig_iron": 100000, "metal": 100000, "kryptonite": 100000, "spice": 100000},
                        "energy": {"produced": 100, "used": 50},
                        "buildings": {"b1": 1},
                    }
                ],
                "specs": {"miner": 10**400, "construction_commander": 10**400, "fleeter": "bad"},
            }
            valid_state_json = json.dumps(state_dict)
            valid_plan_json = json.dumps({"ok": True, "actions": []})
            corrupt_bot_json = (
                '{"paused": false, "scanned_systems": {"01:010": 1000.0}, "throttle_cooldowns": {"²": 100.0, "999999999999999999999": 100.0, "101": '
                + ("9" * 500)
                + "}}"
            )

            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                cfg_p = tp / "cfg.json"
                cfg_p.write_text('{"planner_mode": "priority"}', encoding="utf-8")

                for tick1_route, tick1_resp in (
                    ("/state", (502, '["bad"]')),
                    ("/command", (200, "null")),
                ):
                    routes["/bot_status"] = [(200, corrupt_bot_json), (200, corrupt_bot_json)]
                    routes["/state"] = [(200, valid_state_json), (200, valid_state_json)]
                    routes["/command"] = [(200, valid_plan_json), (200, valid_plan_json)]
                    routes[tick1_route] = [
                        tick1_resp,
                        (200, valid_state_json if tick1_route == "/state" else valid_plan_json),
                    ]
                    with (
                        patch("commander.time.sleep", return_value=None),
                        patch("sys.stdout", new_callable=io.StringIO) as out_buf,
                    ):
                        rc = commander.main(
                            [
                                "--api-url",
                                base_url,
                                "--config",
                                str(cfg_p),
                                "--loop",
                                "--max-ticks",
                                "2",
                                "--interval",
                                "0.01",
                            ]
                        )
                    self.assertEqual(rc, 0)
                    self.assertIn("tick 1", out_buf.getvalue())
                    self.assertIn("tick 2", out_buf.getvalue())

                # Direct run_commander_tick(..., include_buildings=False) with specs={'construction_commander': 10**400}
                routes["/state"] = [(200, valid_state_json)]
                routes["/command"] = [(200, valid_plan_json)]
                with GameApiClient(base_url=base_url, timeout=2.0) as tick_client:
                    tick_state, _, _, _, _ = commander.run_commander_tick(
                        tick_client,
                        live=False,
                        max_actions=1,
                        config=StrategyConfig(planner_mode="priority"),
                        include_buildings=False,
                    )
                self.assertEqual(tick_state.active_planet_id, 101)

            env_no_reexec = os.environ.copy()
            env_no_reexec["SPACEINVASION_NO_REEXEC"] = "1"
            sub = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import sys; sys.path.insert(0, 'bin'); import commander; assert not any(m == 'selenium' or m.startswith('selenium.') for m in sys.modules)",
                ],
                env=env_no_reexec,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(sub.returncode, 0, msg=sub.stderr)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_r9_api_playstyle_validation_bridge_wait_bounds_scan_coords_and_def_research(self) -> None:
        import requests
        from backend.runtime.api.validation import ApiRequestError

        base_p = _sample_state().planets[0]
        huge_coords_p = PlanetState(
            planet_id=base_p.planet_id,
            name=base_p.name,
            coords=("9" * 5000) + ":" + ("9" * 5000) + ":1",
            planet_type=base_p.planet_type,
            temperature=base_p.temperature,
            fields_used=base_p.fields_used,
            fields_max=base_p.fields_max,
            resources=base_p.resources,
            storage=base_p.storage,
            energy=base_p.energy,
            buildings=base_p.buildings,
        )
        zero_padded_p = PlanetState(
            planet_id=base_p.planet_id,
            name=base_p.name,
            coords=("0" * 5000) + "2:" + ("0" * 5000) + "380:1",
            planet_type=base_p.planet_type,
            temperature=base_p.temperature,
            fields_used=base_p.fields_used,
            fields_max=base_p.fields_max,
            resources=base_p.resources,
            storage=base_p.storage,
            energy=base_p.energy,
            buildings=base_p.buildings,
        )
        fake_client = MagicMock()
        fake_client.__enter__.return_value = fake_client
        fake_client.read_full_snapshot.return_value = GameState(
            31, 1, "u", 1_700_000_000.0, (huge_coords_p,), active_planet_id=huge_coords_p.planet_id
        )
        fake_client.read_planets_overview.return_value = fake_client.read_full_snapshot.return_value

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            bridge = GameApiBridge(
                debug_port=9222,
                config_path=tp / "config.json",
                log_dir=tp / "logs",
                db_path=tp / "test.db",
                client_factory=lambda _port: fake_client,
                ensure_session_fn=lambda: None,
                max_limiter_wait=10**400,  # type: ignore[arg-type]
                executor_max_limiter_wait=10**400,  # type: ignore[arg-type]
            )
            self.assertEqual(bridge.ctx.max_limiter_wait, 3600.0)
            self.assertEqual(bridge.ctx.executor_max_limiter_wait, 3600.0)
            server = create_api_server(bridge, host="127.0.0.1", port=0)
            port = server.server_address[1]
            t_srv = threading.Thread(target=server.serve_forever, daemon=True)
            t_srv.start()
            try:
                base = f"http://127.0.0.1:{port}"
                for bad_ps in (10**5000, 123, True, None, "", "   "):
                    with self.assertRaises(ApiRequestError):
                        bridge.handle_command({"command": "update_config", "config": {"playstyle": bad_ps}})
                for bad_http_ps in (123, True, None, "", "   "):
                    r_ps = requests.post(
                        f"{base}/command",
                        json={"command": "update_config", "config": {"playstyle": bad_http_ps}},
                        timeout=5,
                    )
                    self.assertEqual(r_ps.status_code, 400)

                # scan_galaxy with >4300-digit coords and >4300-zero-padded coords falls back cleanly
                r_scan1 = requests.post(f"{base}/command", json={"command": "scan_galaxy", "dry_run": True}, timeout=5)
                self.assertEqual(r_scan1.status_code, 200)
                self.assertIn("01:001", r_scan1.json()["action"]["target_name"])

                bridge.ctx.last_state = GameState(
                    31, 1, "u", 1_700_000_000.0, (zero_padded_p,), active_planet_id=zero_padded_p.planet_id
                )
                r_scan2 = requests.post(f"{base}/command", json={"command": "scan_galaxy", "dry_run": True}, timeout=5)
                self.assertEqual(r_scan2.status_code, 200)
                self.assertIn("02:380", r_scan2.json()["action"]["target_name"])

                # simulate_combat honors defender_researches (+10%/lvl)
                r_sim0 = requests.post(
                    f"{base}/command",
                    json={
                        "command": "simulate_combat",
                        "attacker_ships": {"s4": 16},
                        "defender_ships": {"s4": 10},
                        "defender_researches": {"r8": 0, "r9": 0, "r10": 0},
                    },
                    timeout=5,
                )
                r_sim15 = requests.post(
                    f"{base}/command",
                    json={
                        "command": "simulate_combat",
                        "attacker_ships": {"s4": 16},
                        "defender_ships": {"s4": 10},
                        "defender_researches": {"r8": 15, "r9": 15, "r10": 15},
                    },
                    timeout=5,
                )
                self.assertEqual(r_sim0.status_code, 200)
                self.assertEqual(r_sim15.status_code, 200)
                s0 = r_sim0.json()["simulation"]
                s15 = r_sim15.json()["simulation"]
                self.assertTrue(s0["safe_to_attack"])
                self.assertEqual(s15["defender_power"], 7375.0)
                self.assertFalse(s15["safe_to_attack"])
            finally:
                server.shutdown()
                server.server_close()
                t_srv.join(timeout=5.0)
                bridge.close()

    def test_r11_api_redaction_unknown_scalars_frozenset_validators_build_eligibility_and_commander_asteroid_cap(
        self,
    ) -> None:
        from types import MappingProxyType
        import requests
        from backend.core.model import PlannedAction
        from backend.runtime.api.validation import ApiRequestError
        from backend.runtime.bridge._helpers import sanitize_finite_json as _sanitize_finite_json
        from backend.runtime.bridge._helpers_validation import (
            parse_command_int as _parse_command_int,
            validate_strict_float as _validate_strict_float,
            validate_strict_int as _validate_strict_int,
        )

        class _BytesPath:
            def __fspath__(self) -> bytes:
                return b"https://x/?sid=API_BPATH_SEC"

        for bad_val in (frozenset({1}), MappingProxyType({"a": 1})):
            with self.assertRaises(ApiRequestError):
                _parse_command_int("planet_id", bad_val)
            with self.assertRaises(ApiRequestError):
                _validate_strict_int("ga_generations", bad_val)
            with self.assertRaises(ApiRequestError):
                _validate_strict_float("ga_mutation_rate", bad_val)

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            fake_cli = MagicMock()
            fake_cli.__enter__.return_value = fake_cli
            fake_cli.driver = type("_Drv", (), {"current_url": "https://u/?sid=API_URL_SEC"})()
            fake_cli.read_full_snapshot.return_value = _sample_state()
            bridge = GameApiBridge(
                debug_port=0,
                log_dir=None,
                config_path=tp / "cfg.json",
                client_factory=lambda _port: fake_cli,
                ensure_session_fn=lambda: None,
            )
            try:
                # 1. PathLike, BytesPath, RuntimeError, complex, object() across health, bot_control, dashboard, handle_command, Handler._send_json
                bridge.ctx.last_url = Path("https://u/?sid=API_PATH_SEC")  # type: ignore[assignment]
                bridge.ctx.bot_control["secret_path"] = _BytesPath()
                bridge.ctx.bot_control["err"] = RuntimeError("boom ?sid=API_EXC_SEC")
                bridge.ctx.bot_control["cplx"] = complex(1, 2)
                bridge.ctx.bot_control["obj"] = object()
                bridge.ctx.last_state = _sample_state()

                san = _sanitize_finite_json(
                    {
                        "p": Path("https://u/?sid=DIRECT_PATH_SEC"),
                        "bp": _BytesPath(),
                        "err": RuntimeError("?sid=DIRECT_EXC_SEC"),
                        "cplx": complex(3, 4),
                        "obj": object(),
                        (Path("?sid=KEY_PATH_SEC"),): 1,
                        frozenset({Path("?sid=KEY_FSET_SEC")}): 2,
                    }
                )
                dumped_san = json.dumps(san, allow_nan=False)
                for sec in (
                    "API_BPATH_SEC",
                    "DIRECT_PATH_SEC",
                    "DIRECT_EXC_SEC",
                    "KEY_PATH_SEC",
                    "KEY_FSET_SEC",
                ):
                    self.assertNotIn(sec, dumped_san)

                for payload in (
                    bridge.health(),
                    bridge.get_bot_control(),
                    bridge.dashboard(refresh=False),
                    bridge.handle_command({"command": "claim_tutorial"}),
                    bridge.handle_command({"command": "ensure_session"}),
                    bridge.handle_command(
                        {
                            "command": "simulate_combat",
                            "attacker_ships": {"s4": 10},
                            "defender_ships": {"s4": 5},
                        }
                    ),
                ):
                    dumped = json.dumps(payload, allow_nan=False)
                    for sec in ("API_PATH_SEC", "API_BPATH_SEC", "API_EXC_SEC"):
                        self.assertNotIn(sec, dumped)

                srv = create_api_server(bridge, host="127.0.0.1", port=0)
                t_srv = threading.Thread(target=srv.serve_forever, daemon=True)
                t_srv.start()
                try:
                    base = f"http://127.0.0.1:{srv.server_port}"
                    for path in ("/health", "/bot_status", "/dashboard"):
                        resp = requests.get(f"{base}{path}", timeout=5)
                        self.assertEqual(resp.status_code, 200)
                        for sec in ("API_PATH_SEC", "API_BPATH_SEC", "API_EXC_SEC"):
                            self.assertNotIn(sec, resp.text)
                finally:
                    srv.shutdown()
                    srv.server_close()
                    t_srv.join(timeout=5.0)

                # 2. _find_build_action enforces REQ-BLD-003 across all 3 branches (offer is None, mismatch, offer is not None)
                ast_p = PlanetState(
                    planet_id=901,
                    name="Ast",
                    coords="01:001:02",
                    planet_type=" Asteroid ",
                    temperature=10,
                    fields_used=9,
                    fields_max=20,
                    resources=Resources(500_000, 500_000, 500_000, 500_000),
                    storage=Resources(500_000, 500_000, 500_000, 500_000),
                    energy=EnergyBalance(50, 10),
                    buildings={"b7": 8, "b19": 1},
                    building_offers=(
                        BuildingOffer(1, "Pig iron mine", 5, 1, Resources(100, 50, 0, 0), False, "Not enough", "?b=1"),
                        BuildingOffer(5, "Fusion plant", 0, 1, Resources(100, 50, 0, 0), True, "Build", "?b=5"),
                        BuildingOffer(
                            19,
                            "Galaxy scanner",
                            1,
                            2,
                            Resources(20_000, 80_000, 40_000, 16_000),
                            True,
                            "Build",
                            "?b=19",
                        ),
                    ),
                )
                raid_p = PlanetState(
                    planet_id=902,
                    name="Raid",
                    coords="01:001:03",
                    planet_type=" Raid ",
                    temperature=20,
                    fields_used=4,
                    fields_max=20,
                    resources=Resources(500_000, 500_000, 500_000, 500_000),
                    storage=Resources(500_000, 500_000, 500_000, 500_000),
                    energy=EnergyBalance(50, 10),
                    buildings={"b7": 3},
                    building_offers=(
                        BuildingOffer(1, "Pig iron mine", 0, 1, Resources(78, 0, 25, 0), True, "Build", "?b=1"),
                    ),
                )
                norm_p = PlanetState(
                    planet_id=903,
                    name="Norm",
                    coords="01:001:04",
                    planet_type="normal",
                    temperature=20,
                    fields_used=10,
                    fields_max=200,
                    resources=Resources(500_000, 500_000, 500_000, 500_000),
                    storage=Resources(500_000, 500_000, 500_000, 500_000),
                    energy=EnergyBalance(50, 10),
                    buildings={"b7": 8},
                    building_offers=(
                        BuildingOffer(
                            19, "Galaxy scanner", 0, 1, Resources(10_000, 40_000, 20_000, 8_000), True, "Build", "?b=19"
                        ),
                    ),
                )
                norm_p2 = PlanetState(
                    planet_id=906,
                    name="NormCross",
                    coords="01:001:07",
                    planet_type="normal",
                    temperature=20,
                    fields_used=10,
                    fields_max=200,
                    resources=Resources(500_000, 500_000, 500_000, 500_000),
                    storage=Resources(500_000, 500_000, 500_000, 500_000),
                    energy=EnergyBalance(50, 10),
                    buildings={"b7": 8},
                )
                st_bld = GameState(31, 1, "u", 1000.0, (ast_p, raid_p, norm_p, norm_p2), active_planet_id=903)

                # Forbidden: offer is None with can_fallback=True (b2 on ast, b8 on ast without offer, b2 on raid, b19 on norm cross-planet)
                for bid_chk, pid_chk in ((2, 901), (8, 901), (2, 902), (19, 906)):
                    act_f = bridge.plan_assembly.find_build_action(st_bld, bid_chk, pid_chk, allow_live_verify=True)
                    self.assertFalse(act_f.executable_now, f"Expected forbidden b{bid_chk} on pid {pid_chk}")
                    self.assertIsNone(act_f.action_href)
                    self.assertIn("not allowed", act_f.reason)
                # Forbidden: target_level != nxt_lvl mismatch + "not enough" override (b1 on ast)
                act_mismatch = bridge.plan_assembly.find_build_action(st_bld, 1, 901, allow_live_verify=True)
                self.assertFalse(act_mismatch.executable_now)
                self.assertIsNone(act_mismatch.action_href)
                # Forbidden: live offer present (b5 on ast, b1 on raid, b19 on norm)
                for bid_chk, pid_chk in ((5, 901), (1, 902), (19, 903)):
                    act_f2 = bridge.plan_assembly.find_build_action(st_bld, bid_chk, pid_chk, allow_live_verify=True)
                    self.assertFalse(
                        act_f2.executable_now, f"Expected forbidden live offer b{bid_chk} on pid {pid_chk}"
                    )
                    self.assertIsNone(act_f2.action_href)
                    self.assertIn("not allowed", act_f2.reason)
                # Allowed: b7 (offer is None) & b19 (offer present) on ast, and b8 on ast when b8 offer present
                self.assertTrue(
                    bridge.plan_assembly.find_build_action(st_bld, 7, 901, allow_live_verify=True).executable_now
                )
                act_b19_ok = bridge.plan_assembly.find_build_action(st_bld, 19, 901, allow_live_verify=True)
                self.assertTrue(act_b19_ok.executable_now)
                self.assertEqual(act_b19_ok.action_href, "?b=19")
                ast_with_b8 = PlanetState(
                    planet_id=904,
                    name="AstB8",
                    coords="01:001:05",
                    planet_type=" Asteroid ",
                    temperature=10,
                    fields_used=2,
                    fields_max=20,
                    resources=Resources(500_000, 500_000, 500_000, 500_000),
                    storage=Resources(500_000, 500_000, 500_000, 500_000),
                    energy=EnergyBalance(50, 10),
                    buildings={"b7": 1},
                    building_offers=(
                        BuildingOffer(8, "Research lab", 0, 1, Resources(200, 400, 200, 0), True, "Build", "?b=8"),
                    ),
                )
                st_b8 = GameState(31, 1, "u", 1000.0, (ast_with_b8,), active_planet_id=904)
                self.assertTrue(
                    bridge.plan_assembly.find_build_action(st_b8, 8, 904, allow_live_verify=True).executable_now
                )

                # 3. Commander treats " Asteroid " as queue_cap == 1 (does not re-fetch buildings when 1/1 queued)
                ast_cmd_p = PlanetState(
                    planet_id=905,
                    name="AstCmd",
                    coords="01:001:06",
                    planet_type=" Asteroid ",
                    temperature=10,
                    fields_used=9,
                    fields_max=20,
                    resources=Resources(500_000, 500_000, 500_000, 500_000),
                    storage=Resources(500_000, 500_000, 500_000, 500_000),
                    energy=EnergyBalance(50, 10),
                    buildings={"b7": 8, "b19": 1},
                )
                st_cmd = GameState(
                    31,
                    1,
                    "u",
                    1000.0,
                    (ast_cmd_p,),
                    active_planet_id=905,
                    specs={"construction_commander": 1},
                    active_queues=(QueueJob("building", "Galaxy scanner", building_id=19, target_level=2),),
                )
                wait_b19 = PlannedAction(
                    priority="P2",
                    kind="WAIT_RESOURCES",
                    planet_id=905,
                    planet_coords="01:001:06",
                    target_id=19,
                    target_name="Galaxy scanner",
                    target_level=2,
                    cost=Resources(20_000, 80_000, 40_000, 16_000),
                    missing=Resources(),
                    reason="Upgrade Galaxy scanner to L2",
                    executable_now=False,
                )
                fake_api = MagicMock(spec=GameApiClient)
                fake_api.get_state.return_value = st_cmd
                with patch("commander.plan_actions", return_value=[wait_b19]):
                    commander.run_commander_tick(
                        fake_api,
                        live=False,
                        max_actions=1,
                        include_buildings=False,
                    )
                fake_api.get_state.assert_called_once_with(include_buildings=False)
            finally:
                bridge.close()

    def test_sync_economy_command_loop_metal_check_and_home_queue_building_id(self) -> None:
        from pathlib import Path
        from unittest.mock import MagicMock
        import commander
        from backend.core.model import (
            EnergyBalance,
            GameState,
            PlanetState,
            Resources,
        )
        from backend.parsing.overview import (
            parse_home_metadata,
            parse_ticker_rates,
        )

        # 1. parse_home_metadata extracts building_id & target_level; parse_ticker_rates reads #metall
        home_html = """
        <form id="ress" style="display:none;">
          <input type="hidden" id="roheisen" value="29.13" />
          <input type="hidden" id="metall" value="0" />
        </form>
        <script>SI_TPL={planetID:12476};</script>
        <div id="sp-own-building">Fusion plant (Level 19)</div>
        """
        pid, _, _, queues, _ = parse_home_metadata(home_html)
        self.assertEqual(pid, 12476)
        self.assertEqual(len(queues), 1)
        self.assertEqual(queues[0].building_id, 5)
        self.assertEqual(queues[0].target_level, 19)
        ticker = parse_ticker_rates(home_html)
        self.assertEqual(ticker["metal"], 0.0)
        self.assertAlmostEqual(ticker["pig_iron"], 29.13)

        # 2. sync_economy API command & commander loop check
        econ_html = """
        <form name="economy" action="" method="POST">
          <select name="resource1"><option value="100" selected>100%</option></select>
          <select name="resource2"><option value="0" selected>0%</option></select>
          <select name="resource5"><option value="100" selected>100%</option></select>
          <input type="submit" value="Calculate" />
        </form>
        """
        p_col = PlanetState(
            planet_id=12476,
            name="Colony",
            coords="02:380:12",
            planet_type="normal",
            temperature=31,
            fields_used=50,
            fields_max=230,
            resources=Resources(50_000, 22_925, 100_000, 40_000),
            storage=Resources(500_000, 500_000, 500_000, 500_000),
            energy=EnergyBalance(3000, 2000),
            buildings={"b1": 18, "b2": 18, "b5": 20},
        )
        st_init = GameState(31, 1, "u", 1000.0, (p_col,), active_planet_id=12476, speedup_factor=20.0)
        fake_client = MagicMock()
        fake_client.__enter__.return_value = fake_client
        fake_client.__exit__.return_value = False
        fake_client.navigate_menu.return_value = econ_html
        fake_client.read_full_snapshot.return_value = st_init

        with tempfile.TemporaryDirectory() as tmp:
            bridge = GameApiBridge(
                db_path=Path(tmp) / "sync.db",
                config_path=Path(tmp) / "cfg.json",
                log_dir=Path(tmp) / "logs",
                client_factory=lambda _p: fake_client,
                ensure_session_fn=lambda: None,
            )
            try:
                bridge.state_cache.record_state(st_init, fetched_buildings=True, fetched_home=True)
                res_sync = bridge.handle_command({"command": "sync_economy", "planet_id": 12476})
                self.assertTrue(res_sync["ok"])
                self.assertFalse(res_sync["metal_production_enabled"])
                self.assertEqual(res_sync["blast_furnace_pct"], 0)
                bot_st = bridge.get_bot_control()
                self.assertFalse(bot_st["metal_production_by_planet"]["12476"])
                self.assertIn("12476", bot_st["economy_sync_timestamps"])

                # Commander loop invokes sync_economy when economy_sync_timestamps is stale/empty
                mock_api = MagicMock()
                mock_api.get_state.return_value = st_init
                mock_api.send_command.return_value = res_sync
                st_out, _, _, _, _ = commander.run_commander_tick(
                    mock_api,
                    live=True,
                    max_actions=0,
                    include_buildings=True,
                    economy_sync_timestamps={},
                )
                self.assertEqual(mock_api.send_command.call_args_list[0].args[0]["command"], "sync_economy")
                self.assertEqual(st_out.planets[0].economy_rates["resource2"], 0)
            finally:
                bridge.close()

    def test_action_graph_command_isolated_simulation_zero_mutation_and_zero_browser_views(self) -> None:
        from dataclasses import asdict
        import requests
        from backend.core.config import StrategyConfig
        from backend.db.config_store import save_strategy_config
        from backend.core.model import (
            BuildingOffer,
            ResearchOffer,
        )

        with tempfile.TemporaryDirectory(prefix="si_ag_iso_") as tmp:
            tmp_path = Path(tmp)
            cfg_path = tmp_path / "config.json"
            db_path = tmp_path / "state" / "backend.db"
            log_dir = tmp_path / "logs"
            db_path.parent.mkdir(parents=True, exist_ok=True)
            log_dir.mkdir(parents=True, exist_ok=True)

            init_cfg = StrategyConfig(
                planner_mode="priority",
                playstyle="fleeter",
                ga_population_size=16,
                ga_generations=4,
                allow_raids=False,
                allow_fleetsave=False,
                max_actions_per_hour=45,
            )
            save_strategy_config(init_cfg, cfg_path)
            disk_before = cfg_path.read_text(encoding="utf-8")

            p1 = PlanetState(
                planet_id=101,
                name="Homeworld",
                coords="01:042:07",
                planet_type="normal",
                temperature=25,
                fields_used=22,
                fields_max=230,
                resources=Resources(25_000, 18_000, 12_000, 8_000),
                storage=Resources(100_000, 100_000, 100_000, 100_000),
                energy=EnergyBalance(300, 110),
                buildings={"b1": 4, "b2": 3, "b3": 4, "b4": 3, "b5": 6, "b7": 3, "b8": 2, "b9": 2},
                building_offers=(
                    BuildingOffer(
                        1, "Pig iron mine", 4, 5, Resources(800, 320, 0, 0), True, "Available", "indexInternal.es?b=1"
                    ),
                    BuildingOffer(
                        3, "Kryptonite mine", 4, 5, Resources(700, 500, 0, 0), True, "Available", "indexInternal.es?b=3"
                    ),
                ),
            )
            st = GameState(
                universe_id=1,
                user_id=1,
                nickname="cmdr",
                timestamp=1200.0,
                planets=(p1,),
                active_planet_id=101,
                researches={"r2": 2, "r3": 2},
                research_offers=(
                    ResearchOffer(
                        2,
                        "r2",
                        "Energy technology",
                        2,
                        3,
                        Resources(0, 1600, 3200, 1600),
                        True,
                        "Available",
                        "indexInternal.es?r=2",
                    ),
                ),
                speedup_factor=4.0,
            )

            client_calls = [0]

            def _counting_factory(_port: int):
                client_calls[0] += 1
                raise AssertionError("Browser client_factory must NOT be invoked when refresh=False")

            bridge = GameApiBridge(
                client_factory=_counting_factory,
                config_path=cfg_path,
                db_path=db_path,
                log_dir=log_dir,
                ensure_session_fn=lambda: None,
            )
            server = create_api_server(bridge, host="127.0.0.1", port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                bridge.ctx.last_state = st
                bridge.record_rate_limit(20.0)

                r_sim = requests.post(
                    f"{base}/command",
                    json={
                        "command": "action_graph",
                        "planner_mode": "ai_planner",
                        "config": {
                            "ga_population_size": 8,
                            "ga_generations": 2,
                            "playstyle": "miner",
                            "allow_raids": True,
                            "allow_fleetsave": True,
                            "max_actions_per_hour": 95,
                        },
                        "simulated": True,
                        "refresh": False,
                    },
                    timeout=10,
                )
                self.assertEqual(r_sim.status_code, 200, r_sim.text)
                body = r_sim.json()
                self.assertTrue(body["ok"])
                ag = body["action_graph"]
                self.assertEqual(ag["mode"], "ai_planner")
                self.assertTrue(ag["simulated"])
                self.assertTrue(ag["is_dirty"])
                self.assertIn("planner_mode", ag["changed_keys"])
                self.assertIsNone(ag["ga_summary"])
                self.assertGreater(len(ag["nodes"]), 0)

                # Strict isolation proof: zero browser calls, zero runtime/disk/executor mutation
                self.assertEqual(client_calls[0], 0)
                self.assertEqual(bridge.strategy_config, init_cfg)
                self.assertEqual(cfg_path.read_text(encoding="utf-8"), disk_before)
                self.assertFalse(bridge._live_executor.allow_raids)
                self.assertFalse(bridge._live_executor.allow_fleetsave)
                self.assertEqual(bridge._live_executor.max_actions_per_hour, 45)
                self.assertFalse(bridge._dry_executor.allow_raids)

                r_cfg = requests.post(f"{base}/command", json={"command": "config"}, timeout=5).json()
                self.assertEqual(r_cfg["config"], asdict(init_cfg))

                r_dash = requests.get(f"{base}/dashboard?refresh=0", timeout=10).json()
                self.assertEqual(r_dash["planner_mode"], "priority")
                self.assertEqual(r_dash["action_graph"]["mode"], "priority")
                self.assertFalse(r_dash["action_graph"]["simulated"])

                # Reverse direction: active mode is ai_planner -> simulate priority and tweaked config without clobbering active config
                requests.post(
                    f"{base}/command",
                    json={
                        "command": "update_config",
                        "config": {
                            "planner_mode": "ai_planner",
                            "ga_population_size": 6,
                            "ga_generations": 2,
                        },
                    },
                    timeout=10,
                )
                dash_ai = requests.get(f"{base}/dashboard?refresh=0", timeout=10).json()
                self.assertEqual(dash_ai["planner_mode"], "ai_planner")
                self.assertIsNone(dash_ai["optimizer_summary"])

                r_sim_prio = requests.post(
                    f"{base}/command",
                    json={"command": "action_graph", "planner_mode": "priority", "simulated": True, "refresh": False},
                    timeout=10,
                ).json()
                self.assertEqual(r_sim_prio["action_graph"]["mode"], "priority")
                self.assertEqual(bridge.strategy_config.planner_mode, "ai_planner")

                r_sim_cfg2 = requests.post(
                    f"{base}/command",
                    json={
                        "command": "action_graph",
                        "config": {"ga_population_size": 10, "ga_generations": 3},
                        "simulated": True,
                        "refresh": False,
                    },
                    timeout=10,
                ).json()
                self.assertEqual(r_sim_cfg2["action_graph"]["effective_config"]["ga_population_size"], 10)
                self.assertEqual(bridge.strategy_config.ga_population_size, 6)
            finally:
                server.shutdown()
                server.server_close()
                bridge.close()

    def test_tutorial_step9_recycler_build_scan_dispatch_and_debris_clear(self) -> None:
        from dataclasses import replace as dc_replace
        from backend.session.executor import ExecutionResult
        from backend.parsing.models import GalaxySlot
        from backend.core.model import PlannedAction
        from backend.planner.heuristics import plan_actions
        import commander

        base = _sample_state()
        tut9 = TutorialStatus(
            step=9,
            total_steps=11,
            tasks=(
                TutorialTask(
                    description="Recycle space rubble 0 / 1",
                    building_name="",
                    building_id=None,
                    current=0,
                    target=1,
                    category="milestone",
                ),
            ),
            reward_text="5000 Metal",
            can_complete=False,
        )

        # 1) When s11 == 0, both planners emit BUILD_SHIP for Recycler (s11)
        p_no_rec = dc_replace(base.planets[0], buildings={"b1": 5, "b5": 5, "b8": 3, "b9": 4}, ships={"s1": 5})
        st_no_rec = dc_replace(
            base,
            planets=(p_no_rec,),
            researches={"r2": 4, "r3": 4, "r6": 2},
            tutorial=tut9,
        )
        cfg_live = StrategyConfig(allow_raids=True, allow_galaxy_scan=True, allow_shipyard=True)
        plan_build_rec = plan_actions(st_no_rec, config=cfg_live)
        self.assertTrue(any(a.kind == "BUILD_SHIP" and a.target_id == 11 for a in plan_build_rec))

        # 2) When s11 > 0 and battle history is newer than last scan, planner scans the battle system for rubble
        p_with_rec = dc_replace(p_no_rec, ships={"s1": 9, "s4": 20, "s11": 3})
        st_scan = dc_replace(
            st_no_rec,
            planets=(p_with_rec,),
            raid_targets=(
                {
                    "coords": "02:383:02",
                    "owner": "Spacia",
                    "status_color": "yellow",
                    "is_spacia": True,
                    "has_debris": False,
                    "last_scanned_ts": 1000.0,
                },
            ),
            raid_stats={
                "history": [
                    {"target_coords": "02:383:02", "attacked_ts": 1500.0, "is_exempt": True, "outcome": "Dispatched"}
                ]
            },
        )
        plan_scan = plan_actions(st_scan, config=cfg_live, now_ts=1600.0)
        self.assertEqual(plan_scan[0].kind, "SCAN_GALAXY")
        self.assertIn("02:383", plan_scan[0].target_name)

        # 3) Once debris is discovered (even on a free slot or battle planet), planner emits RECYCLE and API clears has_debris
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "state" / "backend.db"
            cfg_path = tmp_path / "config.json"
            cfg_path.write_text('{"allow_raids": true, "allow_galaxy_scan": true}', encoding="utf-8")

            fake_client = MagicMock()
            fake_client.__enter__.return_value = fake_client
            fake_client.read_full_snapshot.return_value = dc_replace(st_no_rec, planets=(p_with_rec,))

            import time as _boot_time

            with patch("time.time", return_value=_boot_time.time() - 601.0):
                bridge = GameApiBridge(
                    debug_port=9222,
                    config_path=cfg_path,
                    log_dir=None,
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
                            name="",
                            owner="",
                            status_color="free",
                            has_debris=True,
                        )
                    ]
                )
                bridge.ctx.raid_targets = bridge.state_cache.enrich_raid_targets(bridge._db.get_spy_targets(limit=100))
                plan_resp = bridge.handle_command({"command": "plan"})
                rec_actions = [a for a in plan_resp["actions"] if a["kind"] == "RECYCLE"]
                self.assertTrue(rec_actions)
                self.assertTrue(rec_actions[0]["executable_now"])
                self.assertIn("02:383:02", rec_actions[0]["target_name"])

                ga_resp = bridge.handle_command({"command": "plan", "planner_mode": "ga_nn"})
                self.assertEqual(ga_resp["planner_mode"], "priority")
                self.assertTrue(any(a["kind"] == "RECYCLE" and a["executable_now"] for a in ga_resp["actions"]))

                planned_rec = PlannedAction(
                    priority="P2",
                    kind="RECYCLE",
                    planet_id=p_with_rec.planet_id,
                    planet_coords=p_with_rec.coords,
                    target_id=11,
                    target_level=3,
                    target_name="Rubble -> 02:383:02",
                    reason="Tutorial recycle",
                    executable_now=True,
                )
                cmd_payload = commander._action_to_command_payload(planned_rec, dry_run=False)
                self.assertEqual(cmd_payload["command"], "recycle")
                self.assertEqual(cmd_payload["target_coords"], "02:383:02")
                self.assertEqual(cmd_payload["quantity"], 3)

                def _mock_rec_exec(_client, _st, act, **_kw):
                    return ExecutionResult(
                        action=act,
                        executed=True,
                        dry_run=False,
                        message="Dispatched 3 Recycler(s) (s11) to harvest rubble at 02:383:02",
                        clear_target_debris=True,
                    )

                with patch.object(bridge._live_executor, "execute_action", side_effect=_mock_rec_exec):
                    rec_res = bridge.handle_command(cmd_payload)
                self.assertTrue(rec_res["executed"])
                updated_row = bridge._db.get_spy_target_by_coords("02:383:02")
                assert updated_row is not None
                self.assertFalse(updated_row["has_debris"])
            finally:
                bridge.close()

    def test_batch_interval_spy_inbox_sync_and_exact_build_wakeup_timers(self) -> None:
        from dataclasses import replace as dc_replace
        import commander
        from backend.db.config_store import (
            load_strategy_config,
            save_strategy_config,
        )
        from backend.session.executor import ExecutionResult
        from backend.parsing.models import GalaxySlot
        from backend.core.model import QueueJob
        from backend.parsing.overview import parse_unread_banner_count
        from backend.core.model import PlannedAction

        # 1) Top banner unread count ("You have 13 unread Messages!") & German/RETRO inbox spy reports
        self.assertEqual(parse_unread_banner_count("<div>✉️ You have 13 unread Messages! [i]</div>"), 13)
        self.assertEqual(parse_unread_banner_count("<div>Du hast 4 ungelesene Nachrichten!</div>"), 4)

        base = _sample_state()
        st_unread = dc_replace(base, unread_messages={"total": 13}, tutorial=None)
        inbox_html = """
        <html><body>
          <div class="message">
            Spionagebericht auf 02:381:05 Spieler: LazyMiner
            Roheisen: 45.000 Metall: 22.000 Kryptonit: 11.000 Spice: 4.500
          </div>
        </body></html>
        """

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_path = tmp_path / "config.json"
            db_path = tmp_path / "state" / "backend.db"
            save_strategy_config(
                StrategyConfig(action_batch_interval_seconds=180, allow_raids=True, allow_galaxy_scan=True),
                cfg_path,
            )
            loaded_cfg = load_strategy_config(cfg_path)
            self.assertEqual(loaded_cfg.action_batch_interval_seconds, 180)

            fake_client = MagicMock()
            fake_client.__enter__.return_value = fake_client
            fake_client.read_full_snapshot.return_value = st_unread
            # Banner-only unread count (`total=13`, no `spio` counter) reads main inbox directly without blind spio tab load
            fake_client.open_messages.side_effect = [inbox_html]

            import time as _boot_time

            with patch("time.time", return_value=_boot_time.time() - 601.0):
                bridge = GameApiBridge(
                    debug_port=9222,
                    config_path=cfg_path,
                    log_dir=None,
                    db_path=db_path,
                    client_factory=lambda _port: fake_client,
                    ensure_session_fn=lambda: None,
                )
            try:
                # Live executor does NOT enforce hourly cap when using action_batch_interval_seconds
                self.assertFalse(bridge._live_executor.enforce_hourly_cap)
                assert bridge._db is not None
                bridge._db.record_galaxy_slots(
                    [
                        GalaxySlot(
                            coords="02:381:05",
                            position=5,
                            name="Colony",
                            owner="LazyMiner",
                            status_color="yellow",
                        )
                    ]
                )
                bridge.ctx.raid_targets = bridge.state_cache.enrich_raid_targets(bridge._db.get_spy_targets(limit=100))

                # GET /state automatically reads unread spy reports from main inbox once without blind spio fetch
                state_dict = bridge.get_state(include_buildings=True)
                self.assertEqual(fake_client.open_messages.call_count, 1)
                spied_row = bridge._db.get_spy_target_by_coords("02:381:05")
                self.assertIsNotNone(spied_row)
                assert spied_row is not None
                self.assertTrue(spied_row["has_spy_intel"])
                self.assertEqual(spied_row["resources"]["pig_iron"], 45000)
                self.assertEqual(spied_row["resources"]["metal"], 22000)
                self.assertEqual(spied_row["spy_count"], 1)

                # Record a second spy report + uninhabited colony probe and verify append-only spy_reports table
                import time
                from backend.parsing.models import SpyReport

                bridge._db.record_spy_report(
                    SpyReport(
                        target_coords="02:381:05",
                        owner="LazyMiner",
                        resources=Resources(60000, 30000, 15000, 9000),
                    ),
                    is_inactive=True,
                    ts=time.time() + 10.0,
                )
                bridge._db.record_spy_report(
                    SpyReport(
                        target_coords="02:381:09",
                        owner="",
                        resources=Resources(),
                        uninhabited_fields=245,
                    ),
                    status_color="free",
                    ts=time.time() + 20.0,
                )
                hist_reports = bridge._db.get_spy_reports(target_coords="02:381:05")
                self.assertEqual(len(hist_reports), 2)
                self.assertEqual(hist_reports[0]["resources"]["pig_iron"], 60000)
                self.assertEqual(hist_reports[1]["resources"]["pig_iron"], 45000)
                col_row = bridge._db.get_spy_target_by_coords("02:381:09")
                self.assertIsNotNone(col_row)
                assert col_row is not None
                self.assertEqual(col_row["uninhabited_fields"], 245)
                self.assertEqual(bridge._db.summary()["counts"]["spy_reports"], 3)

                # Power building selection blocks Thermosolar plant (b6) when fields are tight (<=40 free) or b6 >= 6
                from backend.planner.heuristics import pick_best_power_building

                tight_cold = PlanetState(
                    planet_id=12476,
                    name="EndGameCold",
                    coords="02:380:15",
                    planet_type="normal",
                    temperature=-120,
                    fields_used=200,
                    fields_max=230,
                    resources=Resources(50000, 50000, 50000, 10000),
                    storage=Resources(500000, 500000, 500000, 500000),
                    energy=EnergyBalance(100, 150),
                    buildings={"b1": 15, "b2": 10, "b3": 14, "b4": 14, "b5": 15, "b6": 0},
                )
                bid_tight, _, _ = pick_best_power_building(tight_cold, dict(tight_cold.buildings), {"r2": 4})
                self.assertEqual(bid_tight, 5)  # Fusion plant (b5), preserving scarce fields

                # Force snapshot cache expiry with unchanged unread total=13 -> zero extra open_messages calls
                bridge.ctx.last_snapshot_at = 0.0
                bridge.get_state(include_buildings=False)
                self.assertEqual(fake_client.open_messages.call_count, 1)

                # update_config validates and persists action_batch_interval_seconds
                upd = bridge.handle_command(
                    {"command": "update_config", "config": {"action_batch_interval_seconds": 240}}
                )
                self.assertEqual(upd["config"]["action_batch_interval_seconds"], 240)

                # 2) Exact build/queue wakeup timer calculation
                wait_act = PlannedAction(
                    priority="P2",
                    kind="WAIT_RESOURCES",
                    planet_id=12476,
                    planet_coords="02:380:12",
                    target_id=3,
                    target_name="Kryptonite mine",
                    target_level=7,
                    reason="Waiting for resources",
                    executable_now=False,
                    wait_seconds=420.0,
                )
                wake_long, reason_long = commander.compute_next_wakeup_seconds(
                    st_unread, wait_act, [], min_interval_s=120.0, max_idle_s=900.0
                )
                self.assertAlmostEqual(wake_long, 422.0, places=1)
                self.assertIn("Kryptonite mine", reason_long)

                # Short wait (< min_interval_s) honors min_interval_s so actions accumulate into a batch
                short_act = dc_replace(wait_act, wait_seconds=35.0)
                wake_short, _ = commander.compute_next_wakeup_seconds(
                    st_unread, short_act, [], min_interval_s=120.0, max_idle_s=900.0
                )
                self.assertAlmostEqual(wake_short, 120.0, places=1)

                # Queue completion timer wakes right when research/fleet finishes if earlier than wait_act
                st_queue = dc_replace(
                    st_unread,
                    active_queues=(QueueJob(category="research", name="Energy technology", remaining_text="00:03:20"),),
                )
                wake_q, reason_q = commander.compute_next_wakeup_seconds(
                    st_queue, wait_act, [], min_interval_s=120.0, max_idle_s=900.0
                )
                self.assertAlmostEqual(wake_q, 202.0, places=1)
                self.assertIn("research queue completion", reason_q)

                # 3) Batch execution sends multiple accumulated builds in one tick with 1 get_state call
                st_after_1 = dict(state_dict)
                st_after_1["planets"] = [dict(state_dict["planets"][0])]
                st_after_1["planets"][0]["buildings"] = {"b1": 3, "b3": 2, "b5": 4}
                st_after_1["planets"][0]["energy"] = {"produced": 120, "used": 38, "net": 82}
                st_after_1["planets"][0]["building_offers"] = [
                    o for o in state_dict["planets"][0]["building_offers"] if o["building_id"] != 5
                ]
                st_after_2 = dict(state_dict)
                st_after_2["planets"] = [dict(state_dict["planets"][0])]
                st_after_2["planets"][0]["buildings"] = {"b1": 4, "b3": 2, "b5": 4}
                st_after_2["planets"][0]["energy"] = {"produced": 120, "used": 47, "net": 73}
                st_after_2["planets"][0]["building_offers"] = []
                mock_api = MagicMock()
                mock_api.get_state.return_value = base
                mock_api.send_command.side_effect = [
                    {"ok": True, "command": "build", "executed": True, "message": "Built b5", "state": st_after_1},
                    {"ok": True, "command": "build", "executed": True, "message": "Built b1", "state": st_after_2},
                ]
                _, _, _, _, batch_outcomes = commander.run_commander_tick(
                    mock_api,
                    live=True,
                    max_actions=10,
                    config=StrategyConfig(action_batch_interval_seconds=120),
                    include_buildings=True,
                )
                self.assertEqual(mock_api.get_state.call_count, 1)
                self.assertGreaterEqual(len([o for o in batch_outcomes if o.get("executed")]), 2)
            finally:
                bridge.close()

    def test_archive_messages_delete_in_game_after_db_commit_and_append_only_universe_history(self) -> None:
        import time
        from dataclasses import replace as dc_replace
        from backend.parsing.models import (
            GalaxySlot,
            SpyReport,
        )

        with tempfile.TemporaryDirectory(prefix="si_msg_archive_") as tmp:
            tmp_path = Path(tmp)
            cfg_path = tmp_path / "config.json"
            db_path = tmp_path / "backend.db"
            log_dir = tmp_path / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)

            base_state = _sample_state()
            st_unread = dc_replace(base_state, unread_messages={"total": 3}, tutorial=None)

            inbox_html = """
            <html><body>
              <span id="planet-coords">[02:380:12]</span>
              <form id="ress">
                <span id="roheisen">Pig iron: 269.575</span>
                <span id="metall">Metal: 7.044</span>
                <span id="kryptonit">Kryptonite: 400.432</span>
                <span id="spice">Spice: 157.956</span>
              </form>
              <form action="indexInternal.es?action=internalMessages&sid=TOPSECRET" method="post">
                <table>
                  <tr>
                    <td><input type="checkbox" name="del[701]" value="701" /></td>
                    <td>2026-11-16 16:10:01</td>
                    <td>Fleet Command</td>
                    <td>Espionage report on Vault [02:381:07]</td>
                  </tr>
                  <tr>
                    <td colspan="4">
                      Player: StarMiner | Pig iron: 92.000 Metal: 46.000 Kryptonite: 28.000 Spice: 14.000
                      Pig iron mine: 15 Fusion plant: 13 Energy technology: 6
                      Small transporter: 4 Mortar: 1 Defenses are not dug-in
                    </td>
                  </tr>
                  <tr>
                    <td><input type="checkbox" name="del[702]" value="702" /></td>
                    <td>2026-11-16 16:11:05</td>
                    <td>Fleet Command</td>
                    <td>Battle report [02:382:04]</td>
                  </tr>
                  <tr>
                    <td colspan="4">
                      Attacker won! Debris field: Pig iron: 24.000 Metal: 12.000
                    </td>
                  </tr>
                  <tr>
                    <td><input type="checkbox" name="del[703]" value="703" /></td>
                    <td>2026-11-16 16:12:30</td>
                    <td>Recycler Fleet</td>
                    <td>Recycling report [02:380:04]</td>
                  </tr>
                  <tr>
                    <td colspan="4">
                      Your Recycler fleet harvested Pig iron: 20.000 Metal: 10.000 at [02:380:04].
                    </td>
                  </tr>
                </table>
              </form>
            </body></html>
            """

            db_rows_at_delete_time: list[int] = []
            deleted_batches: list[list[str]] = []

            class _FakeDeletingClient:
                def __init__(self, bridge_ref_holder: list[Any]) -> None:
                    self._holder = bridge_ref_holder
                    self.open_calls: list[str] = []

                def __enter__(self) -> "_FakeDeletingClient":
                    return self

                def __exit__(self, *_exc: Any) -> None:
                    return None

                def ensure_in_game(self, **_kw: Any) -> None:
                    return None

                def read_full_snapshot(self, **_kw: Any) -> GameState:
                    return st_unread

                def open_messages(self, msg_type: str = "", **_kw: Any) -> str:
                    self.open_calls.append(msg_type)
                    if msg_type == "spio":
                        return "<html><body>No espionage tab messages</body></html>"
                    return inbox_html

                def expand_collapsed_messages_on_page(self) -> Optional[str]:
                    return None

                def delete_messages_on_current_page(
                    self,
                    server_msg_ids: Any = (),
                    *,
                    all_on_page_persisted: bool = False,
                    priority: str = "normal",
                ) -> tuple[bool, str]:
                    br = self._holder[0]
                    assert br._db is not None
                    # Strictly verify SQLite already committed all 3 messages BEFORE in-game deletion runs
                    committed = br._db.get_game_messages()
                    db_rows_at_delete_time.append(len(committed))
                    self.assert_before_delete_ok = (
                        len(committed) == 3
                        and all(not m["deleted_in_game"] for m in committed)
                        and all_on_page_persisted
                    )
                    deleted_batches.append(list(server_msg_ids))
                    return (True, "<html><body><form name='messages'>No messages</form></body></html>")

            holder: list[Any] = [None]
            client = _FakeDeletingClient(holder)
            with patch("time.time", return_value=time.time() - 601.0):
                bridge = GameApiBridge(
                    debug_port=9222,
                    config_path=cfg_path,
                    log_dir=log_dir,
                    db_path=db_path,
                    client_factory=lambda _port: client,
                    ensure_session_fn=lambda: None,
                )
            holder[0] = bridge
            try:
                assert bridge._db is not None
                t0 = time.time()
                # Pre-seed own planet 02:380:12 (simulating historical self-planet bug), legacy unpadded 2:381:7,
                # plus battle target 02:382:04 (no debris yet) and recycle target 02:380:04 (with debris)
                bridge._db.record_spy_report(
                    SpyReport(target_coords="02:380:12", owner="self", resources=Resources(100, 100, 100, 100)),
                    ts=t0 - 120.0,
                )
                # Insert both raw unnormalized '2:381:7' and canonical '02:381:07' to verify non-destructive merged_into
                from tests.pg_harness import run_pg_exec, run_pg_query

                run_pg_exec(
                    bridge._db,
                    "INSERT INTO spy_targets(coords, owner, status_color, is_inactive, last_scanned_ts) VALUES ('2:381:7', 'StarMiner', 'yellow', 1, ?)",
                    (t0 - 95.0,),
                )
                run_pg_exec(
                    bridge._db,
                    "INSERT INTO spy_targets(coords, owner, status_color, is_inactive, last_scanned_ts) VALUES ('02:381:07', 'StarMiner', 'yellow', 1, ?)",
                    (t0 - 90.0,),
                )
                bridge._db.record_galaxy_slots(
                    [
                        GalaxySlot("02:382:04", 4, "Warzone", "Defender", "yellow", has_debris=False),
                        GalaxySlot("02:380:04", 4, "Scrapyard", "Spacia", "yellow", is_spacia=True, has_debris=True),
                    ],
                    ts=t0 - 60.0,
                )
                # Repeated scan at a later timestamp appends new rows to galaxy_slot_history and galaxy_scan_history
                bridge._db.record_galaxy_scan(
                    2,
                    380,
                    [GalaxySlot("02:380:04", 4, "Scrapyard", "Spacia", "yellow", is_spacia=True, has_debris=True)],
                    ts=t0 - 30.0,
                )
                bridge._db.record_galaxy_scan(
                    2,
                    380,
                    [GalaxySlot("02:380:04", 4, "Scrapyard", "Spacia", "yellow", is_spacia=True, has_debris=False)],
                    ts=t0 - 10.0,
                )

                # Trigger state read -> archives inbox to SQLite first, then deletes in-game, then marks deleted_in_game=1
                bridge.get_state(include_buildings=True)

                self.assertEqual(db_rows_at_delete_time, [3])
                self.assertTrue(getattr(client, "assert_before_delete_ok", False))
                self.assertEqual(deleted_batches, [["701", "702", "703"]])
                # Because messages were deleted in-game, _last_synced_unread_total resets to 0 for future arrivals
                self.assertEqual(bridge.ctx.last_synced_unread_total, 0)

                archived = bridge._db.get_game_messages()
                self.assertEqual(len(archived), 3)
                self.assertTrue(all(m["deleted_in_game"] for m in archived))
                self.assertTrue(all((m["deleted_ts"] or 0.0) > 0.0 for m in archived))

                spy_msgs = [m for m in archived if m["category"] == "spy_report"]
                self.assertEqual(len(spy_msgs), 1)
                self.assertEqual(spy_msgs[0]["coords"], "02:381:07")
                self.assertEqual(spy_msgs[0]["parsed"]["buildings"].get("b1"), 15)
                self.assertEqual(spy_msgs[0]["parsed"]["researches"].get("r2"), 6)
                self.assertNotIn("TOPSECRET", spy_msgs[0]["raw_html"])

                # Battle report set has_debris=True on 02:382:04; Recycle report cleared has_debris=False on 02:380:04
                t_war = bridge._db.get_spy_target_by_coords("02:382:04")
                t_rec = bridge._db.get_spy_target_by_coords("02:380:04")
                assert t_war is not None and t_rec is not None
                self.assertTrue(t_war["has_debris"])
                self.assertFalse(t_rec["has_debris"])

                # Own planet 02:380:12 is hidden from active get_spy_targets() via is_own_planet=1, NEVER deleted
                active_targets = {t["coords"] for t in bridge._db.get_spy_targets(limit=50)}
                self.assertNotIn("02:380:12", active_targets)
                self.assertIn("02:381:07", active_targets)
                raw_spy_target_rows = run_pg_query(
                    bridge._db,
                    "SELECT coords, merged_into, is_own_planet FROM spy_targets",
                )
                by_raw = {r["coords"]: (r["merged_into"], r["is_own_planet"]) for r in raw_spy_target_rows}
                self.assertEqual(by_raw["02:380:12"][1], 1)
                self.assertEqual(by_raw["2:381:7"][0], "02:381:07")

                # Repeated config updates append to config_history without deleting prior configs
                bridge.handle_command({"command": "update_config", "config": {"playstyle": "miner"}})
                bridge.handle_command({"command": "update_config", "config": {"playstyle": "fleeter"}})

                counts = bridge._db.summary()["counts"]
                self.assertEqual(counts["game_messages"], 3)
                self.assertEqual(counts["spy_reports"], 2)
                self.assertEqual(counts["galaxy_scan_history"], 2)
                self.assertGreaterEqual(counts["galaxy_slot_history"], 3)
                self.assertGreaterEqual(counts["config_history"], 2)
            finally:
                bridge.close()

    def test_dashboard_cache_mutation_isolation_deep_sig_null_planet_and_ga_nn_warm_hit(self) -> None:
        from dataclasses import fields as dc_fields
        import threading
        import requests
        from backend.runtime.api.validation import ApiRequestError
        import backend.runtime.bridge._views_cache as views_cache_mod
        from backend.runtime.bridge._helpers_validation import validate_config_patch as _validate_config_patch

        # Every field of StrategyConfig must be covered by _validate_config_patch
        for f in dc_fields(StrategyConfig):
            bad_val: object = [] if f.name != "shipyard_targets" else "not_a_mapping"
            with self.assertRaises(ApiRequestError, msg=f"unvalidated StrategyConfig field: {f.name}"):
                _validate_config_patch({f.name: bad_val})

        # R2-1 & R2-2: Caller mutation isolation (including HTTP /dashboard) & deep nested state sig invalidation
        p1 = PlanetState(
            101,
            "Alpha",
            "01:042:07",
            "normal",
            25,
            20,
            220,
            Resources(15_000, 10_000, 8_000, 5_000),
            Resources(100_000, 100_000, 100_000, 100_000),
            EnergyBalance(300, 120),
            buildings={"b1": 5, "b5": 6},
            building_offers=(
                BuildingOffer(1, "Pig iron mine", 5, 6, Resources(1200, 500, 0, 0), True, "Available", "?b=1"),
            ),
        )
        st = GameState(
            31,
            7,
            "cmdr",
            1e9,
            (p1,),
            active_planet_id=101,
            raid_targets=({"coords": "01:042:08", "resources": {"spice": 15_000}},),
            raid_stats={"per_target": {"01:042:08": {"wins": 3}}},
        )
        with (
            patch("backend.session.browser.is_debug_port_open", return_value=False),
            tempfile.TemporaryDirectory() as td,
        ):
            td_path = Path(td)
            bridge = GameApiBridge(
                debug_port=19999,
                env_file=td_path / "no.env",
                config_path=td_path / "c.json",
                db_path=None,
                log_dir=None,
                client_factory=lambda _: MagicMock(),
                ensure_session_fn=lambda: None,
            )
            server = create_api_server(bridge, host="127.0.0.1", port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                bridge.ctx.last_state = st
                bridge.ctx.rank_samples = [
                    {"ts": 100.0, "server_points": 1000, "estimated_points": 1000.0},
                    {"ts": 4000.0, "server_points": 1200, "estimated_points": 1200.0},
                ]
                bridge.publish_snapshot()
                d1 = bridge.dashboard(refresh=False)
                orig_n = len(d1["action_graph"]["nodes"])
                self.assertGreater(orig_n, 0)

                # Mutate returned dashboard payload aggressively in place (R2-1)
                d1["action_graph"]["nodes"].clear()
                d1["action_graph"]["is_dirty"] = True
                d1["action_graph"]["summary"]["critical_path_seconds"] = float("nan")
                d1["plan"].clear()
                d1["state"]["planets"].clear()
                d1["config"]["planner_mode"] = "CORRUPTED_MODE"

                d2 = bridge.dashboard(refresh=False)
                self.assertEqual(len(d2["action_graph"]["nodes"]), orig_n)
                self.assertFalse(d2["action_graph"]["is_dirty"])
                self.assertEqual(len(d2["plan"]), orig_n)
                self.assertEqual(len(d2["state"]["planets"]), 1)
                self.assertEqual(d2["config"]["planner_mode"], "priority")
                json.dumps(d2, allow_nan=False)

                http_dash = requests.get(f"{base_url}/dashboard?refresh=0", timeout=5)
                self.assertEqual(http_dash.status_code, 200)
                self.assertEqual(len(http_dash.json()["action_graph"]["nodes"]), orig_n)

                # Mutate nested raid_stats, raid_targets, and rank_samples[0] in place (R2-2)
                bridge.ctx.invalidate_dashboard_cache()
                bridge.publish_snapshot()
                _ = bridge.dashboard(refresh=False)
                bridge.ctx.last_state.raid_stats["per_target"]["01:042:08"]["wins"] = 777
                bridge.ctx.last_state.raid_targets[0]["resources"]["spice"] = 999_888
                bridge.ctx.rank_samples[0]["server_points"] = 500
                bridge.publish_snapshot()
                d3 = bridge.dashboard(refresh=False)
                self.assertEqual(d3["state"]["raid_stats"]["per_target"]["01:042:08"]["wins"], 777)
                self.assertEqual(d3["state"]["raid_targets"][0]["resources"]["spice"], 999_888)
                self.assertEqual(d3["ranking"]["observed_trend"]["delta_points"], 700.0)
            finally:
                server.shutdown()
                server.server_close()
                bridge.close()

        # R2-3 & R2-4: PlanetState(..., None, None, None) safety & ga_nn warm poll cache hit without DB churn
        p_none = PlanetState(101, "C", "01:010:01", "normal", 25, 10, 200, None, None, None)  # type: ignore[arg-type]
        self.assertEqual(p_none.resources, Resources())
        self.assertEqual(p_none.storage, Resources())
        self.assertEqual(p_none.energy, EnergyBalance())

        with (
            patch("backend.session.browser.is_debug_port_open", return_value=False),
            tempfile.TemporaryDirectory() as td2,
        ):
            td2_path = Path(td2)
            bridge2 = GameApiBridge(
                debug_port=19999,
                env_file=td2_path / "no.env",
                config_path=td2_path / "c.json",
                db_path=td2_path / "s.db",
                log_dir=None,
                client_factory=lambda _: MagicMock(),
                ensure_session_fn=lambda: None,
            )
            try:
                bridge2.ctx.last_state = GameState(1, 1, "u", 1000.0, (p_none,), active_planet_id=101)
                d_none = bridge2.dashboard(refresh=False)
                json.dumps(d_none, allow_nan=False)
                ag_none = bridge2.handle_command({"command": "action_graph", "refresh": False})
                self.assertTrue(ag_none["ok"])
                json.dumps(ag_none, allow_nan=False)

                bridge2.ctx.last_state = st
                bridge2.strategy_config = StrategyConfig(
                    planner_mode="ai_planner",
                    ga_population_size=6,
                    ga_generations=2,
                )
                bridge2.ctx.invalidate_dashboard_cache()
                with (
                    patch.object(
                        bridge2.lifecycle, "persist_runtime_state", wraps=bridge2.lifecycle.persist_runtime_state
                    ) as mock_persist,
                    patch.object(
                        views_cache_mod, "build_action_graph", wraps=views_cache_mod.build_action_graph
                    ) as mock_bag,
                ):
                    bridge2.dashboard(refresh=False)
                    bridge2.wait_for_snapshot_rebuild()
                    cold_ai = bridge2.dashboard(refresh=False)
                    self.assertEqual(cold_ai["planner_mode"], "ai_planner")
                    self.assertEqual(mock_persist.call_count, 0)
                    self.assertEqual(mock_bag.call_count, 1)
                    for _ in range(3):
                        warm_ai = bridge2.dashboard(refresh=False)
                        self.assertEqual(warm_ai["planner_mode"], "ai_planner")
                        self.assertIsNone(warm_ai["optimizer_summary"])
                    self.assertEqual(mock_persist.call_count, 0)
                    self.assertEqual(mock_bag.call_count, 1)
            finally:
                bridge2.close()

    def test_manual_queue_api_crud_reprioritize_commander_tick_execution_and_append_only_events(self) -> None:
        from dataclasses import replace
        import time
        import requests
        from commander import run_commander_tick
        from backend.runtime.commander_client import GameApiClient
        from backend.session.executor import ExecutionResult

        p_home = PlanetState(
            planet_id=12476,
            name="Colony",
            coords="02:380:12",
            planet_type="normal",
            temperature=15,
            fields_used=55,
            fields_max=230,
            resources=Resources(95_000, 80_000, 65_000, 45_000),
            storage=Resources(500_000, 500_000, 500_000, 500_000),
            energy=EnergyBalance(2200, 900),
            buildings={"b1": 10, "b2": 9, "b3": 8, "b4": 7, "b5": 15, "b7": 5, "b8": 4, "b9": 4},
            ships={"s1": 6, "s8": 1, "s10": 8, "s11": 2},
            building_offers=(
                BuildingOffer(1, "Pig iron mine", 10, 11, Resources(10_000, 5_000, 0, 0), True, "Build", "?b=1"),
                BuildingOffer(4, "Spice mine", 7, 8, Resources(15_000, 12_000, 8_000, 0), True, "Build", "?b=4"),
            ),
        )
        st = GameState(
            universe_id=31,
            user_id=103603,
            nickname="ventkx86",
            timestamp=1700000500.0,
            planets=(p_home,),
            active_planet_id=12476,
            researches={"r1": 3, "r2": 6, "r6": 3},
            speedup_factor=10.0,
        )

        with tempfile.TemporaryDirectory(prefix="si_mq_api_") as td:
            td_path = Path(td)
            cfg_path = td_path / "config.json"
            cfg_path.write_text('{"planner_mode": "priority", "allow_build": true}', encoding="utf-8")
            fake_client = MagicMock()
            fake_client.__enter__.return_value = fake_client
            fake_client.driver = MagicMock(current_url="https://spaceinvasion.bitmeup.com/indexGame.es?sid=tok")
            fake_client.read_full_snapshot.return_value = st
            fake_client.navigate_menu.return_value = "<html>ok</html>"

            bridge = GameApiBridge(
                debug_port=19999,
                env_file=td_path / "no.env",
                config_path=cfg_path,
                db_path=td_path / "mq.db",
                log_dir=None,
                client_factory=lambda _port: fake_client,
                ensure_session_fn=lambda: None,
            )
            assert bridge._db is not None
            bridge.state_cache.record_state(st, fetched_buildings=True, fetched_home=True, observed_active_planet=True)
            bridge.ctx.last_snapshot_at = time.monotonic()

            server = create_api_server(bridge, host="127.0.0.1", port=0)
            base_url = f"http://127.0.0.1:{server.server_address[1]}"
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                r1 = requests.post(
                    f"{base_url}/command",
                    json={
                        "command": "queue_add",
                        "kind": "SPY",
                        "priority": "P2",
                        "target_coords": "02:381:12",
                        "target_level": 1,
                    },
                    timeout=5,
                ).json()
                self.assertTrue(r1["ok"])
                qid_spy = r1["item"]["id"]

                r2 = requests.post(
                    f"{base_url}/command",
                    json={
                        "command": "queue_add",
                        "kind": "BUILD",
                        "priority": "P2",
                        "position": "bottom",
                        "planet_id": 12476,
                        "target_id": 4,
                        "target_level": 8,
                    },
                    timeout=5,
                ).json()
                self.assertTrue(r2["ok"])
                qid_bld = r2["item"]["id"]
                self.assertEqual([x["id"] for x in r2["manual_queue"]], [qid_spy, qid_bld])

                r_upd = requests.post(
                    f"{base_url}/command",
                    json={"command": "queue_update", "queue_id": qid_bld, "priority": "P0", "move": "top"},
                    timeout=5,
                ).json()
                self.assertTrue(r_upd["ok"])
                self.assertEqual([x["id"] for x in r_upd["manual_queue"]], [qid_bld, qid_spy])

                dash = requests.get(f"{base_url}/dashboard?refresh=0", timeout=5).json()
                self.assertEqual(dash["plan"][0]["manual_queue_id"], qid_bld)
                self.assertEqual(dash["plan"][0]["priority"], "P0")
                self.assertEqual(dash["plan"][0]["target_id"], 4)

                bot_st = requests.get(f"{base_url}/bot_status", timeout=5).json()
                self.assertEqual([x["id"] for x in bot_st["manual_queue"]], [qid_bld, qid_spy])

                p_after = replace(p_home, buildings={**p_home.buildings, "b4": 8})
                st_after = replace(st, planets=(p_after,))

                def _mock_live_exec(_client, _st, act, **_kw):
                    return ExecutionResult(
                        executed=True,
                        dry_run=False,
                        action=act,
                        message=f"Built {act.target_name}",
                        updated_state=st_after,
                    )

                with (
                    patch("backend.session.browser.is_debug_port_open", return_value=True),
                    patch.object(bridge._live_executor, "execute_action", side_effect=_mock_live_exec),
                    GameApiClient(base_url=base_url) as api_cli,
                ):
                    _, actual_act, actual_res, _, _ = run_commander_tick(
                        api_cli,
                        live=True,
                        max_actions=1,
                        config=bridge.strategy_config,
                        include_buildings=False,
                        manual_queue=bot_st["manual_queue"],
                    )
                self.assertIsNotNone(actual_act)
                self.assertEqual(actual_act.manual_queue_id, qid_bld)
                self.assertTrue(actual_res["executed"])

                r_canc = requests.post(
                    f"{base_url}/command",
                    json={"command": "queue_cancel", "queue_id": qid_spy},
                    timeout=5,
                ).json()
                self.assertTrue(r_canc["ok"])
                self.assertTrue(r_canc["canceled"])
                self.assertEqual(r_canc["manual_queue"], [])

                dash_q = requests.get(f"{base_url}/dashboard?refresh=0", timeout=5).json()
                self.assertEqual(len(dash_q["manual_queue"]), 0)
                all_q = bridge._db.get_manual_queue(status="all", limit=150)
                statuses = {h["id"]: h["status"] for h in all_q}
                self.assertEqual(statuses[qid_bld], "completed")
                self.assertEqual(statuses[qid_spy], "canceled")
                self.assertEqual(bridge._db.summary()["counts"]["manual_queue"], 2)
                self.assertGreaterEqual(bridge._db.summary()["counts"]["manual_queue_events"], 4)
            finally:
                server.shutdown()
                server.server_close()
                bridge.close()

    def test_broken_pipe_client_disconnect_suppressed_cleanly(self) -> None:
        """Client disconnecting mid-response (GET /dashboard or POST /command) must not print BrokenPipeError tracebacks."""
        import contextlib
        import io
        import socket
        import time

        entered = threading.Event()
        release = threading.Event()
        bridge = MagicMock()
        bridge.log_dir = None

        def _slow_dashboard(refresh: bool = False) -> dict[str, Any]:
            entered.set()
            release.wait(timeout=2.0)
            return {"ok": True, "blob": "x" * 65536}

        bridge.dashboard.side_effect = _slow_dashboard
        bridge.health.return_value = {"ok": True}
        bridge.handle_command.side_effect = lambda _p: _slow_dashboard(False)

        server = create_api_server(bridge, host="127.0.0.1", port=0)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        err_buf = io.StringIO()
        try:
            with contextlib.redirect_stderr(err_buf):
                # 1. GET /dashboard client drops connection before headers/body write
                with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                    sock.sendall(b"GET /dashboard?refresh=0 HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
                    self.assertTrue(entered.wait(timeout=2.0))
                # Socket is now closed; release handler to attempt write -> BrokenPipeError/ConnectionResetError
                release.set()
                time.sleep(0.1)

                # 2. POST /command client drops connection before response write
                entered.clear()
                release.clear()
                body_bytes = b'{"command":"plan"}'
                with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                    sock.sendall(
                        f"POST /command HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: {len(body_bytes)}\r\nConnection: close\r\n\r\n".encode(
                            "ascii"
                        )
                        + body_bytes
                    )
                    self.assertTrue(entered.wait(timeout=2.0))
                release.set()
                time.sleep(0.1)

            stderr_txt = err_buf.getvalue()
            self.assertNotIn("BrokenPipeError", stderr_txt)
            self.assertNotIn("ConnectionResetError", stderr_txt)
            self.assertNotIn("Traceback", stderr_txt)

            # 3. Server remains healthy for subsequent requests
            import json as _json
            import urllib.request as _urlreq

            with _urlreq.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertTrue(_json.loads(resp.read().decode("utf-8"))["ok"])
        finally:
            release.set()
            server.shutdown()
            server.server_close()

    def test_format_clean_error_and_api_commander_strip_webdriver_stacktrace(self) -> None:
        import io
        import threading
        from contextlib import redirect_stdout
        import requests
        from selenium.common.exceptions import TimeoutException
        import bin.commander as commander_cli
        from backend.core.redaction import format_clean_error
        from backend.runtime.logs import strip_webdriver_stacktrace
        from backend.runtime.commander_client import GameApiError

        noisy_msg = (
            "timeout: Timed out receiving message from renderer: 20.000 "
            "(url=https://spaceinvasion.bitmeup.com/indexGame.es?sid=SecretSid999)\n"
            "  (Session info: chrome=158.0.8127.36)\n"
            "Stacktrace:\n"
            "#0 0x5635f98bdf7a <unknown>\n"
            "#1 0x5635f90b1935 <unknown>\n"
            "#24 0x7f7fbe121678 <unknown>\n"
        )
        exc = TimeoutException(noisy_msg)

        stripped = strip_webdriver_stacktrace(str(exc))
        self.assertIn("Timed out receiving message from renderer: 20.000", stripped)
        self.assertNotIn("Stacktrace:", stripped)
        self.assertNotIn("#0 0x", stripped)
        self.assertNotIn("#24 0x", stripped)
        self.assertNotIn("Session info:", stripped)
        self.assertNotIn("\n", stripped)

        cleaned = format_clean_error(exc)
        self.assertIn("Timed out receiving message from renderer: 20.000", cleaned)
        self.assertIn("sid=REDACTED", cleaned)
        self.assertNotIn("SecretSid999", cleaned)
        self.assertNotIn("Stacktrace:", cleaned)
        self.assertNotIn("Session info:", cleaned)
        self.assertNotIn("\n", cleaned)

        # HTTP GET /state and POST /command return clean single-line error JSON without C++ stacktrace
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            bridge = GameApiBridge(
                debug_port=19999,
                env_file=td_path / "no.env",
                config_path=td_path / "c.json",
                db_path=None,
                log_dir=None,
                client_factory=lambda _: MagicMock(),
                ensure_session_fn=lambda: None,
            )
            server = create_api_server(bridge, host="127.0.0.1", port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                with patch.object(bridge, "get_state", side_effect=TimeoutException(noisy_msg)):
                    r_get = requests.get(f"{base_url}/state?refresh=1", timeout=5)
                self.assertEqual(r_get.status_code, 500)
                err_get = r_get.json()["error"]
                self.assertIn("Timed out receiving message from renderer: 20.000", err_get)
                self.assertIn("sid=REDACTED", err_get)
                self.assertNotIn("SecretSid999", err_get)
                self.assertNotIn("Stacktrace:", err_get)
                self.assertNotIn("#0 0x", err_get)
                self.assertNotIn("Session info:", err_get)

                with patch.object(bridge, "handle_command", side_effect=TimeoutException(noisy_msg)):
                    r_post = requests.post(f"{base_url}/command", json={"command": "plan"}, timeout=5)
                self.assertEqual(r_post.status_code, 500)
                err_post = r_post.json()["error"]
                self.assertIn("Timed out receiving message from renderer: 20.000", err_post)
                self.assertIn("sid=REDACTED", err_post)
                self.assertNotIn("SecretSid999", err_post)
                self.assertNotIn("Stacktrace:", err_post)
                self.assertNotIn("#24 0x", err_post)
            finally:
                server.shutdown()
                server.server_close()
                bridge.close()

        # Commander loop logs a clean single-line API unavailable message with stacktrace stripped & sid redacted
        fake_api = MagicMock()
        fake_api.send_command.side_effect = GameApiError(str(exc))
        buf = io.StringIO()
        with (
            patch.object(commander_cli, "GameApiClient", return_value=fake_api),
            redirect_stdout(buf),
        ):
            rc = commander_cli.main(["--api-url", "http://127.0.0.1:8787"])
        out = buf.getvalue()
        self.assertEqual(rc, 1)
        self.assertIn("API unavailable", out)
        self.assertIn("Timed out receiving message from renderer: 20.000", out)
        self.assertIn("sid=REDACTED", out)
        self.assertNotIn("SecretSid999", out)
        self.assertNotIn("Stacktrace:", out)
        self.assertNotIn("#0 0x", out)
        self.assertNotIn("Session info:", out)

    def test_all_colonies_gate_hybrid_ai_planner_field_conflicts_and_commander_tick(self) -> None:
        from dataclasses import replace
        import time
        from backend.core.model import (
            BuildingOffer,
            EnergyBalance,
            GameState,
            PlanetState,
            Resources,
            UnitOffer,
        )
        from backend.runtime.api.validation import ApiRequestError

        p1 = PlanetState(
            planet_id=801,
            name="Alpha",
            coords="01:200:04",
            planet_type="normal",
            temperature=25,
            fields_used=80,
            fields_max=300,
            resources=Resources(pig_iron=220_000, metal=140_000, kryptonite=90_000, spice=50_000),
            storage=Resources(1_000_000, 1_000_000, 1_000_000, 1_000_000),
            energy=EnergyBalance(produced=4000, used=1500),
            buildings={"b1": 10, "b2": 6, "b3": 8, "b4": 7, "b5": 12, "b7": 5, "b8": 8, "b9": 5, "b10": 3},
            ships={"s2": 10, "s10": 5, "s4": 4},
            building_offers=(
                BuildingOffer(1, "Pig iron mine", 10, 11, Resources(15_000, 6_000, 0, 0), True, "Available", "?b=1"),
                BuildingOffer(3, "Kryptonite mine", 8, 9, Resources(10_000, 5_000, 0, 0), True, "Available", "?b=3"),
                BuildingOffer(4, "Spice mine", 7, 8, Resources(9_000, 4_000, 0, 0), True, "Available", "?b=4"),
                BuildingOffer(
                    5, "Fusion plant", 12, 13, Resources(20_000, 10_000, 5_000, 0), True, "Available", "?b=5"
                ),
            ),
            ship_offers=(
                UnitOffer("ship", 4, "Small fighter", 4, Resources(3000, 1000, 0, 0), True, "ship[4]", "Available"),
            ),
        )
        p2 = PlanetState(
            planet_id=802,
            name="Beta",
            coords="01:200:08",
            planet_type="normal",
            temperature=-30,
            fields_used=70,
            fields_max=300,
            resources=Resources(pig_iron=15_000, metal=10_000, kryptonite=5_000, spice=5_000),
            storage=Resources(1_000_000, 1_000_000, 1_000_000, 1_000_000),
            energy=EnergyBalance(produced=3000, used=1000),
            buildings={"b1": 8, "b2": 5, "b3": 7, "b4": 6, "b5": 10, "b7": 4, "b10": 2},
            ships={},
            building_offers=(
                BuildingOffer(
                    1, "Pig iron mine", 8, 9, Resources(50_000, 25_000, 0, 0), False, "Not enough resources", None
                ),
            ),
        )
        st_1col = GameState(
            universe_id=31,
            user_id=1,
            nickname="cmdr",
            timestamp=3000.0,
            planets=(p1,),
            active_planet_id=801,
            researches={"r1": 5, "r2": 4, "r3": 3, "r8": 4},
        )
        st_2col = replace(st_1col, planets=(p1, p2))

        with (
            patch("backend.session.browser.is_debug_port_open", return_value=False),
            tempfile.TemporaryDirectory() as td,
        ):
            td_path = Path(td)
            db_path = td_path / "gate.db"
            cfg_path = td_path / "gate.json"
            cfg_path.write_text(
                '{"planner_mode": "ai_planner", "max_planets": 2, "allow_transport": true, "allow_shipyard": true, "allow_transmitter": true}',
                encoding="utf-8",
            )
            with patch("time.time", return_value=time.time() - 601.0):
                bridge = GameApiBridge(
                    debug_port=19999,
                    env_file=td_path / "no.env",
                    config_path=cfg_path,
                    db_path=db_path,
                    log_dir=None,
                    client_factory=lambda _: MagicMock(),
                    ensure_session_fn=lambda: None,
                )
            try:

                def _seed_state(st_obj: GameState) -> None:
                    bridge.state_cache.record_state(
                        st_obj,
                        fetched_buildings=True,
                        fetched_research=True,
                        fetched_shipyard=True,
                        fetched_home=True,
                        observed_active_planet=True,
                    )
                    bridge.ctx.last_spio_sync_at = time.monotonic()

                # Phase A: 1/2 colonies -> live AI-Planner locked -> clean fallback to Heuristics!
                _seed_state(st_1col)
                plan_locked = bridge.handle_command({"command": "plan", "refresh": False})
                self.assertEqual(plan_locked["planner_mode"], "ai_planner")
                self.assertEqual(plan_locked["effective_planner_mode"], "priority")
                self.assertFalse(plan_locked["live_ai_unlocked"])
                self.assertIn("1/2", plan_locked["fallback_reason"])

                dash_locked = bridge.dashboard(refresh=False)
                self.assertEqual(dash_locked["planner_mode"], "ai_planner")
                self.assertEqual(dash_locked["effective_planner_mode"], "priority")
                self.assertFalse(dash_locked["live_ai_unlocked"])

                # Phase B: 2/2 colonies + saved AI-Planner plan -> live hybrid AI-Planner + Fleet unlocked!
                _seed_state(st_2col)
                synthetic_plan = {
                    "generated_at": "2026-11-18T00:00:00Z",
                    "meta_parameters": {
                        "reward_weeks": 4,
                        "resource_spare_percent": {
                            "pig_iron": 10.0,
                            "metal": 10.0,
                            "kryptonite": 10.0,
                            "spice": 10.0,
                        },
                    },
                    "summary": {"actions_count": 2, "discounted_reward_spice_eq": 100000.0},
                    "weekly_breakdown": [],
                    "steps": [
                        {
                            "seq": 1,
                            "start_sec": 0.0,
                            "duration_sec": 600.0,
                            "finish_sec": 600.0,
                            "week": 1,
                            "kind": "BUILD",
                            "planet_id": 801,
                            "planet_coords": "01:200:04",
                            "planet_name": "Alpha",
                            "entity_key": "b1",
                            "entity_name": "Pig iron mine",
                            "target_level": 11,
                            "cost": {"pig_iron": 15000, "metal": 6000, "kryptonite": 0, "spice": 0},
                        },
                        {
                            "seq": 2,
                            "start_sec": 600.0,
                            "duration_sec": 900.0,
                            "finish_sec": 1500.0,
                            "week": 1,
                            "kind": "BUILD",
                            "planet_id": 802,
                            "planet_coords": "01:200:08",
                            "planet_name": "Beta",
                            "entity_key": "b1",
                            "entity_name": "Pig iron mine",
                            "target_level": 9,
                            "cost": {"pig_iron": 50000, "metal": 25000, "kryptonite": 0, "spice": 0},
                        },
                    ],
                }
                bridge._db.record_ai_planner_run(
                    synthetic_plan,
                    params=synthetic_plan["meta_parameters"],
                    trigger_source="test",
                    set_active=True,
                )
                bridge.ctx.invalidate_dashboard_cache()

                plan_live = bridge.handle_command({"command": "plan", "refresh": False})
                self.assertEqual(plan_live["effective_planner_mode"], "ai_planner")
                self.assertTrue(plan_live["live_ai_unlocked"])
                self.assertEqual(plan_live["fallback_reason"], "")
                acts = plan_live["actions"]
                # Emits executable AI-Planner BUILD b1 L11 on Alpha AND inter-planet TRANSPORT to Beta!
                self.assertTrue(
                    any(
                        a["kind"] == "BUILD" and a["planet_id"] == 801 and a["target_id"] == 1 and a["executable_now"]
                        for a in acts
                    )
                )
                self.assertTrue(
                    any(
                        a["kind"] == "TRANSPORT"
                        and a["planet_id"] == 801
                        and a["target_id"] == 802
                        and a["executable_now"]
                        for a in acts
                    )
                )
                self.assertFalse(any(a["kind"] == "DEMOLISH_BUILDING" for a in acts))

                # Commander tick in ai_planner mode fetches live hybrid plan from API and dispatches ready action
                fake_api = MagicMock()
                fake_api.get_state.return_value = st_2col
                fake_api.send_command.side_effect = [
                    plan_live,
                    {"ok": True, "executed": False, "dry_run": True, "message": "dry-run ok"},
                ]
                _, actual_act, _, _, _ = commander.run_commander_tick(
                    fake_api,
                    live=False,
                    max_actions=1,
                    config=bridge.strategy_config,
                    include_buildings=True,
                )
                self.assertIsNotNone(actual_act)
                self.assertEqual(fake_api.send_command.call_args_list[0].args[0]["command"], "plan")

                # Phase C: Max-field blocker on planet 1 -> NEVER auto-demolishes, records conflict & 1 notification!
                p1_full = replace(
                    p1,
                    fields_used=300,
                    fields_max=300,
                    energy=EnergyBalance(produced=1510, used=1500),  # Tight energy: demolishing b5 is unsafe!
                    buildings={**p1.buildings, "b11": 5},
                )
                _seed_state(replace(st_2col, planets=(p1_full, p2)))
                plan_conflict_1 = bridge.handle_command({"command": "plan", "refresh": False})
                self.assertFalse(any(a["kind"] == "DEMOLISH_BUILDING" for a in plan_conflict_1["actions"]))
                # Calling plan a second time must NOT duplicate notifications
                bridge.handle_command({"command": "plan", "refresh": False})
                pending_fc = bridge._db.list_field_conflict_prompts(status="pending")
                self.assertEqual(len(pending_fc), 1)
                ck = pending_fc[0]["conflict_key"]
                fc_notifs = [n for n in bridge._db.get_notifications(limit=50) if n.get("category") == "field_conflict"]
                self.assertEqual(len(fc_notifs), 1)

                # Energy-safety guard rejects demolishing Fusion plant (b5) when spare energy is tight
                with self.assertRaises(ApiRequestError):
                    bridge.handle_command(
                        {
                            "command": "resolve_field_conflict",
                            "conflict_key": ck,
                            "decision": "demolish",
                            "building_key": "b5",
                        }
                    )

                # Safe demolish on Pig iron warehouse (b11, 0 energy) enqueues DEMOLISH_BUILDING into manual_queue!
                dem_resp = bridge.handle_command(
                    {
                        "command": "resolve_field_conflict",
                        "conflict_key": ck,
                        "decision": "demolish",
                        "building_key": "b11",
                    }
                )
                self.assertTrue(dem_resp["ok"])
                self.assertEqual(dem_resp["conflict"]["status"], "resolved")
                self.assertEqual(dem_resp["conflict"]["decision"], "demolish")
                self.assertEqual(dem_resp["queued_demolish"]["kind"], "DEMOLISH_BUILDING")
                self.assertEqual(dem_resp["queued_demolish"]["target_id"], 11)

                # Phase D: keep_reserve updates reserved floor & triggers chained config_optimizer -> ai_planner rerun!
                # Seed fast params in active config_optimizer & ai_planner so sync rerun is quick (<1s)
                bridge._db.record_config_optimizer_run(
                    {"schema_version": 1, "planets": [], "summary": {}},
                    params={
                        "catalogue_grid_size": 100,
                        "catalogue_priority_steps": 2,
                        "ga_population_size": 6,
                        "ga_generations": 2,
                        "ga_elite_count": 2,
                        "ga_random_seed": 7,
                    },
                    trigger_source="test_seed",
                    set_active=True,
                )
                bridge._db.record_ai_planner_run(
                    synthetic_plan,
                    params={
                        "reward_weeks": 2,
                        "ga_population_size": 4,
                        "ga_generations": 1,
                        "ga_elite_count": 1,
                        "ga_random_seed": 7,
                    },
                    trigger_source="test_seed",
                    set_active=True,
                )
                ck2 = "801:b3:9"
                bridge._db.upsert_field_conflict_prompt(
                    {
                        "conflict_key": ck2,
                        "planet_id": 801,
                        "planet_coords": "01:200:04",
                        "blocked_building_key": "b3",
                        "blocked_target_level": 9,
                        "candidate_building_key": "b11",
                        "candidate_level": 5,
                    }
                )
                kr_resp = bridge.handle_command(
                    {
                        "command": "resolve_field_conflict",
                        "conflict_key": ck2,
                        "decision": "keep_reserve",
                        "sync": True,
                    }
                )
                self.assertTrue(kr_resp["ok"])
                self.assertEqual(kr_resp["conflict"]["decision"], "keep_reserve")
                self.assertGreaterEqual(kr_resp["reserved_floors"]["801"]["b11"], 5)
                self.assertEqual(kr_resp["job"]["status"], "completed")
                self.assertEqual(kr_resp["ai_planner_job"]["status"], "completed")
            finally:
                bridge.close()

    def test_ai_planner_auto_bootstrap_and_http_4tab_commands_redaction(self) -> None:
        import requests
        from backend.core.model import (
            EnergyBalance,
            GameState,
            PlanetState,
            Resources,
        )

        p1 = PlanetState(
            planet_id=901,
            name="Boot?sid=SecretToken999",
            coords="01:300:04",
            planet_type="normal",
            temperature=20,
            fields_used=50,
            fields_max=300,
            resources=Resources(150_000, 100_000, 75_000, 40_000),
            storage=Resources(1_000_000, 1_000_000, 1_000_000, 1_000_000),
            energy=EnergyBalance(3000, 1200),
            buildings={"b1": 10, "b2": 6, "b3": 8, "b4": 7, "b5": 11, "b7": 5, "b8": 8, "b9": 5, "b10": 3},
            ships={"s2": 10, "s10": 5},
        )
        st = GameState(
            universe_id=31,
            user_id=1,
            nickname="cmdr",
            timestamp=4000.0,
            planets=(p1,),
            active_planet_id=901,
            researches={"r1": 5, "r2": 4, "r8": 4},
        )
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            bridge = GameApiBridge(
                debug_port=19999,
                env_file=td_path / "no.env",
                config_path=td_path / "c.json",
                db_path=td_path / "boot.db",
                log_dir=None,
                client_factory=lambda _: MagicMock(),
                ensure_session_fn=lambda: None,
            )
            bridge.ctx.last_state = st
            server = create_api_server(bridge, host="127.0.0.1", port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                # Fresh DB with no Config Optimizer target -> ai_planner_run auto-bootstraps Config Optimizer!
                r_run = requests.post(
                    f"{base_url}/command",
                    json={
                        "command": "ai_planner_run",
                        "params": {
                            "reward_weeks": 2,
                            "ga_population_size": 4,
                            "ga_generations": 1,
                            "ga_elite_count": 1,
                            "ga_random_seed": 11,
                        },
                        "sync": True,
                    },
                    timeout=30,
                )
                self.assertEqual(r_run.status_code, 200)
                run_body = r_run.json()
                self.assertTrue(run_body["ok"])
                self.assertEqual(run_body["job"]["status"], "completed")
                self.assertNotIn("SecretToken999", r_run.text)

                for cmd_payload in (
                    {"command": "planner_jobs_status"},
                    {"command": "config_optimizer_get"},
                    {"command": "ai_planner_get", "window_size": 15, "page": 1, "page_size": 10},
                    {"command": "fleet_planner_get"},
                ):
                    resp = requests.post(f"{base_url}/command", json=cmd_payload, timeout=15)
                    self.assertEqual(resp.status_code, 200, msg=f"{cmd_payload} -> {resp.text}")
                    self.assertTrue(resp.json()["ok"])
                    self.assertNotIn("SecretToken999", resp.text)
            finally:
                server.shutdown()
                server.server_close()
                bridge.close()

    def test_fleet_research_config_validation_merge_and_hybrid_ai_plan(self) -> None:
        import time
        from dataclasses import replace as dc_replace
        from backend.runtime.api.validation import ApiRequestError
        from backend.core.model import (
            BuildingOffer,
            EnergyBalance,
            GameState,
            PlanetState,
            ResearchOffer,
            Resources,
            UnitOffer,
        )

        # 11-colony empire unlocking live ai_planner mode + homeworld Research Lab (b8=8, b9=5)
        planets_list: list[PlanetState] = []
        for idx in range(11):
            pid = 910 + idx
            is_home = idx == 0
            planets_list.append(
                PlanetState(
                    planet_id=pid,
                    name="Homeworld" if is_home else f"Colony {idx}",
                    coords=f"02:380:{idx + 1:02d}",
                    planet_type="normal",
                    temperature=20,
                    fields_used=60,
                    fields_max=250,
                    resources=Resources(pig_iron=80_000, metal=80_000, kryptonite=80_000, spice=80_000)
                    if is_home
                    else Resources(pig_iron=20_000, metal=20_000, kryptonite=20_000, spice=20_000),
                    storage=Resources(500_000, 500_000, 500_000, 500_000),
                    energy=EnergyBalance(3000, 1000),
                    buildings={
                        "b1": 14,
                        "b2": 8,
                        "b3": 14,
                        "b4": 12,
                        "b5": 16,
                        "b7": 8,
                        "b8": 8 if is_home else 0,
                        "b9": 5 if is_home else 0,
                    },
                    ships={"s1": 6, "s10": 10} if is_home else {},
                    building_offers=(
                        BuildingOffer(
                            1,
                            "Pig iron mine",
                            14,
                            15,
                            Resources(120_000, 0, 40_000, 0),
                            False,
                            "Not enough resources",
                            None,
                        ),
                    )
                    if is_home
                    else (),
                    ship_offers=(
                        UnitOffer("ship", 4, "Small fighter", 0, Resources(3_000, 1_000, 0, 0), True, "ship[4]"),
                    )
                    if is_home
                    else (),
                )
            )
        st = GameState(
            universe_id=31,
            user_id=103603,
            nickname="tester",
            timestamp=7000.0,
            planets=tuple(planets_list),
            active_planet_id=910,
            researches={
                "r1": 8,
                "r2": 7,
                "r3": 6,
                "r4": 6,
                "r5": 4,
                "r6": 10,
                "r7": 4,
                "r8": 0,
                "r9": 0,
                "r13": 10,
                "r14": 6,
                "r15": 2,
            },
            research_offers=(
                ResearchOffer(9, "r9", "Shield technology", 0, 1, Resources(0, 200, 600, 0), True, "", "?r=9"),
                ResearchOffer(8, "r8", "Weapons technology", 0, 1, Resources(0, 800, 200, 0), True, "", "?r=8"),
            ),
            speedup_factor=10.0,
        )
        synthetic_plan = {
            "meta_parameters": {"weeks": 4, "max_planets": 11},
            "steps": [
                {
                    "seq": 1,
                    "week": 1,
                    "kind": "BUILD",
                    "planet_id": 910,
                    "planet_coords": "02:380:01",
                    "planet_name": "Homeworld",
                    "entity_key": "b1",
                    "entity_name": "Pig iron mine",
                    "target_level": 15,
                    "cost": {"pig_iron": 120_000, "metal": 0, "kryptonite": 40_000, "spice": 0},
                    "start_sec": 0.0,
                    "duration_sec": 600.0,
                    "finish_sec": 600.0,
                }
            ],
        }

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cfg_path = td_path / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "planner_mode": "ai_planner",
                        "allow_research": True,
                        "allow_fleet_research": True,
                        "allow_shipyard": True,
                        "allow_raids": False,
                        "allow_galaxy_scan": False,
                        "allow_fleetsave": False,
                        "ai_resource_spare_pct": 50.0,
                        "shipyard_targets": {"starcruiser": 6, "small-fighter": 10},
                    }
                ),
                encoding="utf-8",
            )
            bridge = GameApiBridge(
                debug_port=19998,
                env_file=td_path / "no.env",
                config_path=cfg_path,
                db_path=td_path / "fleet_res.db",
                log_dir=None,
                client_factory=lambda _: MagicMock(),
                ensure_session_fn=lambda: None,
            )
            try:
                bridge.state_cache.record_state(
                    st,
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

                # 1. update_config validates & partial-merges fleet_research_targets + allow_fleet_research
                upd1 = bridge.handle_command(
                    {
                        "command": "update_config",
                        "config": {"fleet_research_targets": {"weapons-technology": 5, "r9": 4}},
                    }
                )
                self.assertTrue(upd1["ok"])
                self.assertEqual(upd1["config"]["fleet_research_targets"], {"r8": 5, "r9": 4})

                upd2 = bridge.handle_command(
                    {
                        "command": "update_config",
                        "config": {"fleet_research_targets": {"r9": 0, "r11": 3}},
                    }
                )
                self.assertTrue(upd2["ok"])
                self.assertEqual(upd2["config"]["fleet_research_targets"], {"r8": 5, "r11": 3})

                # Validation rejections
                with self.assertRaises(ApiRequestError):
                    bridge.handle_command({"command": "action_graph", "config": {"allow_fleet_research": "yes"}})
                with self.assertRaises(ApiRequestError):
                    bridge.handle_command({"command": "update_config", "config": {"fleet_research_targets": "r9"}})
                with self.assertRaises(ApiRequestError):
                    bridge.handle_command(
                        {"command": "update_config", "config": {"fleet_research_targets": {"r9": 101}}}
                    )
                with self.assertRaises(ApiRequestError):
                    bridge.handle_command(
                        {"command": "update_config", "config": {"fleet_research_targets": {"r9": -1}}}
                    )

                # 2. Hybrid AI-Planner `plan` emits P2 Shield technology (r9) executable under spare budget!
                plan_resp = bridge.handle_command({"command": "plan", "refresh": False})
                self.assertEqual(plan_resp["effective_planner_mode"], "ai_planner")
                r9_acts = [a for a in plan_resp["actions"] if a["kind"] == "RESEARCH" and a["target_id"] == 9]
                self.assertEqual(len(r9_acts), 1)
                self.assertEqual(r9_acts[0]["priority"], "P2")
                self.assertTrue(r9_acts[0]["executable_now"])

                # 3. fleet_planner_get honors preview override without mutating saved config
                fp_preview = bridge.handle_command(
                    {
                        "command": "fleet_planner_get",
                        "config": {"allow_fleet_research": False},
                    }
                )
                self.assertTrue(fp_preview["ok"])
                self.assertEqual(fp_preview["graph"]["summary"]["planned_research_actions"], 0)
                self.assertTrue(bridge.strategy_config.allow_fleet_research)

                # With default saved config (allow_fleet_research=True), fleet_planner_get shows r9 + r8 nodes
                fp_live = bridge.handle_command({"command": "fleet_planner_get"})
                self.assertTrue(fp_live["ok"])
                self.assertGreaterEqual(fp_live["graph"]["summary"]["planned_research_actions"], 2)

                # 4. Zero spare budget holds P2 fleet research cleanly
                bridge.handle_command({"command": "update_config", "config": {"ai_resource_spare_pct": 0.0}})
                plan_zero = bridge.handle_command({"command": "plan", "refresh": False})
                r9_zero = next(a for a in plan_zero["actions"] if a["kind"] == "RESEARCH" and a["target_id"] == 9)
                self.assertFalse(r9_zero["executable_now"])
                self.assertIn("spare % fleet research budget", r9_zero["reason"])

                # 5. Stale research_offers cache bug fix: _last_research_sync_sig resets when switching planets
                bridge.ctx.last_research_sync_sig = (8, (("r1", 8),), False)
                st_switched = dc_replace(st, active_planet_id=911, research_offers=())
                bridge.state_cache.record_state(st_switched, observed_active_planet=True)
                self.assertIsNone(bridge.ctx.last_research_sync_sig)
            finally:
                bridge.close()

    def test_parallel_building_subrank_multi_planet_queue_retention_and_dynamic_max_galaxies(self) -> None:
        import time as _time

        now_ts = _time.time()
        with tempfile.TemporaryDirectory(prefix="si_api_p100_103_") as tmp:
            db_path = Path(tmp) / "p100_103.db"
            cfg_path = Path(tmp) / "config.json"
            bridge = GameApiBridge(
                db_path=db_path,
                config_path=cfg_path,
                client_factory=lambda _port: MagicMock(),
            )
            try:
                # 1. Multi-planet building queue retention & active_builders count (#100)
                p1 = PlanetState(
                    planet_id=601,
                    name="Alpha",
                    coords="02:380:01",
                    planet_type="normal",
                    temperature=20,
                    fields_used=20,
                    fields_max=300,
                    resources=Resources(10_000, 10_000, 5_000, 2_000),
                    storage=Resources(100_000, 100_000, 100_000, 100_000),
                    energy=EnergyBalance(produced=300, used=100),
                    buildings={"b1": 10},
                )
                p2 = PlanetState(
                    planet_id=602,
                    name="Beta",
                    coords="02:380:02",
                    planet_type="normal",
                    temperature=20,
                    fields_used=20,
                    fields_max=300,
                    resources=Resources(10_000, 10_000, 5_000, 2_000),
                    storage=Resources(100_000, 100_000, 100_000, 100_000),
                    energy=EnergyBalance(produced=300, used=100),
                    buildings={"b1": 8},
                )
                st_a = GameState(
                    universe_id=31,
                    user_id=77,
                    nickname="cmdr",
                    timestamp=now_ts,
                    planets=(p1, p2),
                    active_planet_id=601,
                    active_queues=(
                        QueueJob(
                            category="building",
                            name="Pig iron mine (Level 11)",
                            building_id=1,
                            target_level=11,
                            origin_coords="",
                            remaining_seconds=600.0,
                            finish_ts=now_ts + 600.0,
                        ),
                        QueueJob(
                            category="building",
                            name="Expired job (Level 2)",
                            building_id=2,
                            target_level=2,
                            origin_coords="02:380:01",
                            remaining_seconds=0.0,
                            finish_ts=now_ts - 60.0,
                        ),
                    ),
                )
                rec_a = bridge.state_cache.record_state(
                    st_a, fetched_buildings=True, fetched_home=True, observed_active_planet=True
                )
                self.assertEqual(rec_a.active_queues[0].origin_coords, "02:380:01")

                # Switch to planet Beta (602) with its own active build: Alpha's unexpired job is preserved, expired dropped!
                st_b = GameState(
                    universe_id=31,
                    user_id=77,
                    nickname="cmdr",
                    timestamp=now_ts + 5.0,
                    planets=(p1, p2),
                    active_planet_id=602,
                    active_queues=(
                        QueueJob(
                            category="building",
                            name="Metal mine (Level 9)",
                            building_id=2,
                            target_level=9,
                            origin_coords="",
                            remaining_seconds=500.0,
                            finish_ts=now_ts + 505.0,
                        ),
                    ),
                )
                rec_b = bridge.state_cache.record_state(
                    st_b, fetched_buildings=True, fetched_home=True, observed_active_planet=True
                )
                b_origins = {q.origin_coords for q in rec_b.active_queues if q.category == "building"}
                self.assertEqual(b_origins, {"02:380:01", "02:380:02"})
                self.assertEqual(len([q for q in rec_b.active_queues if q.category == "building"]), 2)
                self.assertEqual(bridge.ledgers.count_active_builders(rec_b, now_ts=now_ts + 5.0), 2)

                # Non-home updates (e.g. galaxy scan) drop expired retained builds and never duplicate (origin, slot)
                from dataclasses import replace as _dc_replace

                bridge.ctx.last_state = _dc_replace(
                    rec_b,
                    active_queues=tuple(
                        list(rec_b.active_queues)
                        + [
                            QueueJob(
                                category="building",
                                name="Stale finished mine (Level 5)",
                                building_id=1,
                                target_level=5,
                                origin_coords="02:380:01",
                                queue_slot=2,
                                remaining_seconds=0.0,
                                finish_ts=now_ts - 120.0,
                            )
                        ]
                    ),
                )
                st_scan = GameState(
                    universe_id=31,
                    user_id=77,
                    nickname="cmdr",
                    timestamp=now_ts + 10.0,
                    planets=(p1, p2),
                    active_planet_id=602,
                    active_queues=(),
                )
                rec_scan = bridge.state_cache.record_state(
                    st_scan, fetched_home=False, fetched_buildings=False, observed_active_planet=True
                )
                scan_b_jobs = [q for q in rec_scan.active_queues if q.category == "building"]
                self.assertEqual(len(scan_b_jobs), 2)
                self.assertEqual(
                    {(q.origin_coords, q.queue_slot) for q in scan_b_jobs}, {("02:380:01", 1), ("02:380:02", 1)}
                )

                # Custom planet names from Config Optimizer propagate to fleet_planner_get, action_graph, buildings_eta, plan, and active_queues
                bridge.ctx.last_state = _dc_replace(
                    rec_b,
                    active_queues=tuple(
                        list(rec_b.active_queues)
                        + [
                            QueueJob(
                                category="fleet",
                                name="Station → [02:380:02] Colony",
                                detail="Outbound · 6 Small fighter",
                                origin_coords="02:380:01",
                                remaining_seconds=600.0,
                                finish_ts=now_ts + 600.0,
                            )
                        ]
                    ),
                )
                bridge.handle_command({"command": "rename_planet", "planet_id": 601, "name": "#PP Planet"})
                bridge.handle_command({"command": "rename_planet", "planet_id": 602, "name": "#TB Planet"})
                dash_after_rename = bridge.dashboard()
                self.assertTrue(
                    any(
                        "#TB Planet" in str(q.get("name", ""))
                        for q in (dash_after_rename["state"].get("active_queues") or [])
                    ),
                )
                ag_cmd = bridge.handle_command({"command": "action_graph"})
                ag_labels = [l.get("label") for l in (ag_cmd["action_graph"].get("lanes") or [])]
                self.assertIn("#PP Planet [02:380:01]", ag_labels)
                self.assertIn("#TB Planet [02:380:02]", ag_labels)
                fp_cmd = bridge.handle_command({"command": "fleet_planner_get"})
                fp_names = {b.get("planet_name") for b in (fp_cmd.get("slot_budgets") or [])}
                self.assertIn("#PP Planet", fp_names)
                self.assertIn("#TB Planet", fp_names)
                eta_cmd = bridge.handle_command({"command": "buildings_eta", "planet_id": 602})
                self.assertEqual(eta_cmd["buildings_eta"]["planet"]["name"], "#TB Planet")
                plan_cmd = bridge.handle_command({"command": "plan", "refresh": False})
                for act_row in plan_cmd.get("actions") or []:
                    if act_row.get("planet_id") == 601:
                        self.assertEqual(act_row.get("planet_name"), "#PP Planet")

                # Default StrategyConfig page_view_limit_per_minute is 60 and live update_config syncs PageViewLimiter
                self.assertEqual(bridge.strategy_config.page_view_limit_per_minute, 60)
                self.assertEqual(bridge._page_limiter.max_views_per_minute, 60)
                bridge.handle_command({"command": "update_config", "config": {"page_view_limit_per_minute": 45}})
                self.assertEqual(bridge.strategy_config.page_view_limit_per_minute, 45)
                self.assertEqual(bridge._page_limiter.max_views_per_minute, 45)

                # 2. Hybrid AI-Planner P1 subrank prioritizes emergency THROTTLE -> BUILD -> TRANSPORT -> SPY -> non-emerg THROTTLE (#100)
                fake_ai_mod = MagicMock()
                fake_ai_mod.reconcile_live_ai_actions.return_value = (
                    [
                        PlannedAction(
                            priority="P1",
                            kind="WAIT_RESOURCES",
                            planet_id=602,
                            planet_coords="02:380:02",
                            target_name="Mine L10",
                            reason="Waiting on resources",
                            executable_now=True,
                        ),
                        PlannedAction(
                            priority="P1",
                            kind="BUILD",
                            planet_id=602,
                            planet_coords="02:380:02",
                            target_name="Mine L9",
                            reason="Parallel colony build",
                            executable_now=True,
                        ),
                    ],
                    [],
                )
                fake_ai_mod.compute_early_transport_needs.return_value = {}
                with (
                    patch("backend.runtime.bridge._plan_hybrid.ai_mod", fake_ai_mod),
                    patch(
                        "backend.runtime.bridge._plan_hybrid.plan_fleet_and_attack_actions",
                        return_value=[
                            PlannedAction(
                                priority="P1",
                                kind="SPY",
                                planet_id=601,
                                planet_coords="02:380:01",
                                target_name="[02:380:09]",
                                reason="Spy target",
                                executable_now=True,
                            ),
                            PlannedAction(
                                priority="P1",
                                kind="TRANSPORT",
                                planet_id=601,
                                planet_coords="02:380:01",
                                target_name="[02:380:02]",
                                reason="Feed colony",
                                executable_now=True,
                            ),
                        ],
                    ),
                    patch(
                        "backend.runtime.bridge._plan_hybrid.plan_ai_blast_furnace_throttles",
                        return_value=[
                            PlannedAction(
                                priority="P1",
                                kind="THROTTLE_BUILDING",
                                planet_id=601,
                                planet_coords="02:380:01",
                                target_name="Blast furnace 80%",
                                reason="Keep pig iron positive",
                                executable_now=True,
                            ),
                            PlannedAction(
                                priority="P1",
                                kind="THROTTLE_BUILDING",
                                planet_id=602,
                                planet_coords="02:380:02",
                                target_name="Blast furnace 0%",
                                reason="Negative energy emergency",
                                executable_now=True,
                            ),
                        ],
                    ),
                ):
                    ranked = bridge.plan_assembly.plan_hybrid_ai_actions_locked(
                        rec_b,
                        {"summary": {}, "steps": []},
                        bridge.strategy_config,
                        record_conflicts=False,
                    )
                p1_order = [(a.kind, a.target_name) for a in ranked if a.priority == "P1"]
                self.assertEqual(
                    p1_order,
                    [
                        ("THROTTLE_BUILDING", "Blast furnace 0%"),
                        ("BUILD", "Mine L9"),
                        ("TRANSPORT", "[02:380:02]"),
                        ("SPY", "[02:380:09]"),
                        ("THROTTLE_BUILDING", "Blast furnace 80%"),
                        ("WAIT_RESOURCES", "Mine L10"),
                    ],
                )

                # 3. Dynamic universe_max_galaxies observation, persistence, early sweep abort & scanned_sectors (#103)
                self.assertEqual(bridge.intel_sync.max_galaxies_locked(), 14)
                retro_html = '<script>SI_TPL.galaxy = {"maxGalaxies": 8, "maxSystem": 400};</script>'

                class _FakeRetroGalaxyClient:
                    last_galaxy_nav_method = "arrow"
                    last_galaxy_max_galaxies = 8

                    def __enter__(self) -> "_FakeRetroGalaxyClient":
                        return self

                    def __exit__(self, *_a: Any) -> None:
                        return None

                    def ensure_in_game(self, **_kw: Any) -> None:
                        return None

                    def step_galaxy_system(
                        self,
                        *,
                        galaxy: int,
                        system: int,
                        pace: bool = False,
                        priority: str = "normal",
                        on_intermediate_page: Any = None,
                    ) -> tuple[str, int, int]:
                        # Server wraps non-existent galaxy 9 -> galaxy 1
                        return (retro_html, 1 if galaxy > 8 else galaxy, system)

                bridge.ctx.client_factory = lambda _port: _FakeRetroGalaxyClient()
                sw_res = bridge.run_galaxy_sweep(
                    pages=5,
                    galaxy=9,
                    start_system=10,
                    delay_range=(0.0, 0.0),
                    dry_run=False,
                    priority="interactive",
                )
                self.assertTrue(sw_res["ok"])
                self.assertEqual(bridge.intel_sync.max_galaxies_locked(), 8)
                self.assertEqual(bridge._db.load_meta_json("universe_max_galaxies"), 8)
                # Broke cleanly on first out-of-range page rather than hammering all 5 pages of galaxy 9!
                self.assertEqual(sw_res["pages_scanned"], 1)
                self.assertIn("maxGalaxies=8", sw_res["message"])
                self.assertLessEqual(sw_res["galaxy_sweep"]["cursor_galaxy"], 8)
                self.assertEqual(sw_res["galaxy_sweep"].get("last_arrow_steps"), 1)

                sec_res = bridge.handle_command({"command": "scanned_sectors"})
                self.assertEqual(sec_res["galaxies_available"], list(range(1, 9)))
                self.assertEqual(len(sec_res["galaxy_stats"]), 8)
                self.assertEqual(sec_res["summary"]["universe_total_systems"], 3200)
            finally:
                bridge.close()

    def test_plan_v2_hybrid_wiring_and_step6_drift_auto_replan(self) -> None:
        """Verify hybrid wiring (inbound cargo, in-progress rem, donor smelting, transport_demand) and Step 6 drift auto-replan + 30m cooldown without _lock deadlock."""
        from dataclasses import replace
        import time
        from backend.db.config_store import save_strategy_config

        now_ts = time.time()
        p1 = PlanetState(
            planet_id=801,
            name="Prime",
            coords="02:380:01",
            planet_type="normal",
            temperature=30,
            fields_used=60,
            fields_max=300,
            resources=Resources(100_000, 10_000, 20_000, 15_000),
            storage=Resources(500_000, 500_000, 500_000, 500_000),
            energy=EnergyBalance(800, 400),
            buildings={"b1": 12, "b2": 8, "b3": 10, "b4": 8, "b5": 12, "b9": 6, "b10": 4},
            economy_rates={"resource2": 0},
            ships={"s1": 10},
        )
        p2 = PlanetState(
            planet_id=802,
            name="Secundus",
            coords="02:380:02",
            planet_type="normal",
            temperature=25,
            fields_used=55,
            fields_max=300,
            resources=Resources(50_000, 5_000, 15_000, 10_000),
            storage=Resources(500_000, 500_000, 500_000, 500_000),
            energy=EnergyBalance(700, 350),
            buildings={"b1": 10, "b2": 6, "b3": 9, "b4": 7, "b5": 11, "b9": 4, "b10": 3},
            economy_rates={"resource2": 0},
            ships={"s1": 4},
        )
        st = GameState(
            universe_id=31,
            user_id=1,
            nickname="Cmdr",
            timestamp=now_ts,
            planets=(p1, p2),
            active_planet_id=801,
            researches={"r1": 5, "r2": 6, "r6": 3},
            active_queues=(
                QueueJob(
                    category="building",
                    name="Pig iron mine",
                    origin_coords="02:380:01",
                    building_id=1,
                    target_level=13,
                    remaining_seconds=900.0,
                    finish_ts=now_ts + 900.0,
                ),
                QueueJob(
                    category="fleet",
                    name="Transport → 02:380:02",
                    detail="Outbound · 5 Small transport",
                    origin_coords="02:380:01",
                    remaining_seconds=300.0,
                    finish_ts=now_ts + 300.0,
                    cargo=Resources(0, 15_000, 0, 0),
                ),
            ),
        )
        plan_res = {
            "schema_version": 1,
            "generated_at": "2026-11-19T00:00:00+00:00",
            "config_generated_at": "2026-11-19T00:00:00+00:00",
            "meta_parameters": {
                "planner_valuation": "starbase",
                "payback_window_days": 14.0,
                "ai_use_measured_travel_law": True,
                "ai_pig_build_value_enabled": True,
                "ai_slot_saturation_enabled": True,
                "ai_accelerator_payback_enabled": True,
                "transport_dispatch_delay_minutes": 30.0,
            },
            "summary": {"colonies_founded": 2, "colonies_target": 2},
            "attack_telemetry": {"median_loot": {"spice_eq": 10_000.0}},
            "search": {
                "best_strategy": "tuned",
                "best_parameters": {"patience": 0.25},
                "tuned_genes": {"patience": 0.42, "speed_weight": 1.8},
            },
            "transport_demand": {
                "cargo_per_hour_24h": 200_000.0,
                "round_trips_per_hour": 2.5,
                "utilization_assumed": 0.5,
            },
            "steps": [],
        }

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            cfg_path = tp / "config.json"
            db_path = tp / "state.db"
            save_strategy_config(
                StrategyConfig(planner_mode="ai_planner", max_planets=2, ai_adaptive_execution=False),
                cfg_path,
            )
            bridge = GameApiBridge(
                client_factory=lambda _p: MagicMock(),
                config_path=cfg_path,
                db_path=db_path,
                log_dir=None,
            )
            try:
                bridge.ctx.last_state = st
                bridge.ctx.last_snapshot_at = time.monotonic()

                # 1. Verify _plan_hybrid_ai_actions_locked wires new kwargs for both switch OFF and switch ON
                for adaptive_flag in (False, True):
                    cfg_cur = StrategyConfig(
                        planner_mode="ai_planner",
                        max_planets=2,
                        ai_adaptive_execution=adaptive_flag,
                    )
                    with (
                        patch(
                            "backend.runtime.bridge._ledgers_budgets.compute_spare_ship_budget",
                            return_value={
                                "available_budget": {"pig_iron": 0.0, "metal": 0.0, "kryptonite": 0.0, "spice": 0.0},
                                "infra_transport_budget": {"metal": 50_000.0, "kryptonite": 30_000.0},
                                "urgent_zero_count_ships": [],
                            },
                        ) as m_budget,
                        patch(
                            "backend.runtime.bridge._plan_hybrid.plan_fleet_and_attack_actions",
                            return_value=[],
                        ) as m_fleet,
                        patch(
                            "backend.runtime.bridge._plan_hybrid.plan_ai_blast_furnace_throttles",
                            return_value=[],
                        ) as m_bf,
                    ):
                        bridge.plan_assembly.plan_hybrid_ai_actions_locked(
                            st, plan_res, cfg_cur, record_conflicts=False
                        )
                    self.assertEqual(m_budget.call_args.kwargs["adaptive_execution"], adaptive_flag)
                    self.assertIs(m_budget.call_args.kwargs["config"], cfg_cur)
                    td_arg = m_fleet.call_args.kwargs["transport_demand"]
                    self.assertEqual(m_bf.call_args.kwargs["enable_donor_smelting"], adaptive_flag)
                    self.assertEqual(m_bf.call_args.kwargs["enable_surplus_smelting"], adaptive_flag)
                    if adaptive_flag:
                        self.assertEqual(td_arg["cargo_per_hour_24h"], 200_000.0)
                        self.assertIn("realized_utilization", td_arg)
                        self.assertEqual(m_bf.call_args.kwargs["inbound_cargo_by_planet"][802].metal, 15_000)
                        self.assertGreater(m_bf.call_args.kwargs["in_progress_rem_by_planet"][801], 0.0)
                        self.assertIsNotNone(m_bf.call_args.kwargs["in_progress_research_rem_seconds"])
                        self.assertIsNotNone(m_budget.call_args.kwargs["infra_spend_last_hour"])
                    else:
                        # F6: switch-off path executes zero adaptive helpers and passes None
                        self.assertIsNone(td_arg)
                        self.assertIsNone(m_bf.call_args.kwargs["inbound_cargo_by_planet"])
                        self.assertIsNone(m_bf.call_args.kwargs["in_progress_rem_by_planet"])
                        self.assertIsNone(m_bf.call_args.kwargs["in_progress_research_rem_seconds"])
                        self.assertIsNone(m_budget.call_args.kwargs["infra_spend_last_hour"])

                # F3: infra transport spend ledger records live builds and debits 1h spend
                bridge.ledgers.record_infra_transport_spend_locked(
                    PlannedAction(
                        priority="P2",
                        kind="BUILD_SHIP",
                        planet_id=801,
                        planet_coords="02:380:01",
                        target_id=2,
                        target_name="Large transport",
                        target_level=2,
                        cost=Resources(0, 16_000, 12_000, 0),
                        reason="Fleet build target [Plan infra cargo target]",
                        executable_now=True,
                    ),
                    now_ts=now_ts,
                )
                sp_1h, carry_1h = bridge.ledgers.get_infra_transport_spend_last_hour_locked(now_ts=now_ts + 60.0)
                self.assertEqual(sp_1h, {"metal": 16_000.0, "kryptonite": 12_000.0})
                self.assertEqual(carry_1h, 1.0)
                # After 1h expires + 2h idle, ledger drains to 0 and carryover reaches 2h
                sp_after, carry_after = bridge.ledgers.get_infra_transport_spend_last_hour_locked(
                    now_ts=now_ts + 7200.0
                )
                self.assertEqual(sp_after, {"metal": 0.0, "kryptonite": 0.0})
                self.assertAlmostEqual(carry_after, 2.0, places=2)

                # 2. Step 6 drift auto-replan: seed active config optimizer + active AI plan aged 5 hours
                bridge.ctx.active_config_opt_mem = {
                    "run_id": 10,
                    "updated_ts": now_ts - 18_000.0,
                    "result": {
                        "generated_at": "2026-11-19T00:00:00+00:00",
                        "planets": [
                            {"planet_id": p1.planet_id, "coords": p1.coords, "is_placeholder": False},
                            {"planet_id": p2.planet_id, "coords": p2.coords, "is_placeholder": False},
                        ],
                    },
                }
                bridge._db.close()
                bridge._db = None
                bridge.ctx.active_ai_plan_mem = {
                    "run_id": 20,
                    "config_run_id": 10,
                    "updated_ts": now_ts - 18_000.0,  # 5 hours old
                    "result": dict(plan_res),
                }

                calls: list[dict[str, object]] = []

                def _fake_start_ai(**kwargs: object) -> dict[str, object]:
                    # Prove self._lock is NOT held (zero deadlock risk!)
                    acquired = bridge._lock.acquire(blocking=False)
                    self.assertTrue(acquired, "_start_ai_planner_job called while bridge._lock was held!")
                    if acquired:
                        bridge._lock.release()
                    calls.append(dict(kwargs))
                    return {"ok": True, "job": {"status": "running"}}

                with (
                    patch.object(bridge.planner_jobs, "start_ai_planner_job", side_effect=_fake_start_ai),
                    patch.object(
                        bridge.planner_jobs,
                        "compute_live_attack_telemetry_locked",
                        return_value={"median_loot": {"spice_eq": 10_000.0}},
                    ),
                ):
                    # Switch OFF -> never triggers even when 5h old
                    self.assertIsNone(bridge.planner_jobs.maybe_trigger_ai_drift_replan(now_ts=now_ts))
                    self.assertEqual(len(calls), 0)

                    # Switch ON, paused -> never triggers
                    bridge.strategy_config = StrategyConfig(
                        planner_mode="ai_planner", max_planets=2, ai_adaptive_execution=True
                    )
                    bridge.ctx.bot_control["paused"] = True
                    self.assertIsNone(bridge.planner_jobs.maybe_trigger_ai_drift_replan(now_ts=now_ts))
                    self.assertEqual(len(calls), 0)
                    bridge.ctx.bot_control["paused"] = False

                    # Switch ON, CAPTCHA blocked -> never triggers
                    bridge.ctx.bot_control["captcha_blocked"] = True
                    self.assertIsNone(bridge.planner_jobs.maybe_trigger_ai_drift_replan(now_ts=now_ts))
                    self.assertEqual(len(calls), 0)
                    bridge.ctx.bot_control["captcha_blocked"] = False

                    # Switch ON, job running -> never triggers
                    bridge.ctx.ai_planner_job["status"] = "running"
                    self.assertIsNone(bridge.planner_jobs.maybe_trigger_ai_drift_replan(now_ts=now_ts))
                    self.assertEqual(len(calls), 0)
                    bridge.ctx.ai_planner_job["status"] = "idle"

                    # F8: planner_mode != ai_planner -> never triggers even with switch ON and 5h old plan
                    bridge.strategy_config = StrategyConfig(
                        planner_mode="priority", max_planets=2, ai_adaptive_execution=True
                    )
                    self.assertIsNone(bridge.planner_jobs.maybe_trigger_ai_drift_replan(now_ts=now_ts))
                    self.assertEqual(len(calls), 0)
                    bridge.strategy_config = StrategyConfig(
                        planner_mode="ai_planner", max_planets=2, ai_adaptive_execution=True
                    )

                    # F5: when bridge._lock is held, _maybe_trigger_ai_drift_replan returns None non-blockingly
                    with bridge._lock:
                        self.assertIsNone(bridge.planner_jobs.maybe_trigger_ai_drift_replan(now_ts=now_ts))
                    self.assertEqual(len(calls), 0)

                    # Trigger (d): plan_age_4h via handle_command("plan", refresh=False)
                    bridge.handle_command({"command": "plan", "refresh": False})
                    self.assertEqual(len(calls), 1)
                    self.assertEqual(calls[-1]["trigger_source"], "auto_drift:plan_age_4h")
                    self.assertFalse(calls[-1]["sync"])
                    self.assertFalse(calls[-1]["refresh"])
                    self.assertEqual(calls[-1]["params"], {"warm_start_genes": {"patience": 0.42, "speed_weight": 1.8}})

                    # Immediate retry within 30-min cooldown -> suppressed
                    self.assertIsNone(bridge.planner_jobs.maybe_trigger_ai_drift_replan(now_ts=now_ts + 600.0))
                    self.assertEqual(len(calls), 1)

                    # Trigger (a): config_optimizer_changed (after 30m cooldown, plan itself only 1h old)
                    bridge.ctx.last_auto_ai_replan_ts = now_ts - 2000.0
                    bridge.ctx.active_ai_plan_mem["updated_ts"] = now_ts - 3600.0
                    bridge.ctx.active_config_opt_mem["run_id"] = 11
                    bridge.planner_jobs.maybe_trigger_ai_drift_replan(now_ts=now_ts)
                    self.assertEqual(len(calls), 2)
                    self.assertEqual(calls[-1]["trigger_source"], "auto_drift:config_optimizer_changed")

                    # Trigger (b): stale CO planet set does NOT start AI-only colony_count_changed; CO auto_planet_set takes over
                    bridge.ctx.active_config_opt_mem["run_id"] = 10
                    bridge.ctx.last_auto_ai_replan_ts = now_ts - 2000.0
                    p3 = replace(p2, planet_id=803, name="Tertius", coords="02:380:03")
                    bridge.ctx.last_state = replace(st, planets=(p1, p2, p3))
                    co_calls: list[dict[str, object]] = []
                    with patch.object(
                        bridge.planner_jobs,
                        "_start_co_job",
                        side_effect=lambda **kw: (co_calls.append(dict(kw)), {"ok": True, "job": {"job_id": "co1"}})[1],
                    ):
                        res_stale = bridge.planner_jobs.maybe_trigger_ai_drift_replan(now_ts=now_ts)
                    self.assertEqual(res_stale, "auto_planet_set")
                    self.assertEqual(len(co_calls), 1)
                    self.assertEqual(len(calls), 2)

                    # Once CO result already reflects the 3rd settled planet while AI plan is still on 2,
                    # drift reason colony_count_changed fires as expected.
                    bridge.ctx.active_config_opt_mem["result"] = {
                        "generated_at": "2026-11-19T00:00:00+00:00",
                        "planets": [
                            {"planet_id": p1.planet_id, "coords": p1.coords, "is_placeholder": False},
                            {"planet_id": p2.planet_id, "coords": p2.coords, "is_placeholder": False},
                            {"planet_id": p3.planet_id, "coords": p3.coords, "is_placeholder": False},
                        ],
                    }
                    bridge.ctx.auto_handoff_last_ts = 0.0
                    bridge.planner_jobs.maybe_trigger_ai_drift_replan(now_ts=now_ts)
                    self.assertEqual(len(calls), 3)
                    self.assertEqual(calls[-1]["trigger_source"], "auto_drift:colony_count_changed")
                    bridge.ctx.active_config_opt_mem["result"] = {
                        "generated_at": "2026-11-19T00:00:00+00:00",
                        "planets": [
                            {"planet_id": p1.planet_id, "coords": p1.coords, "is_placeholder": False},
                            {"planet_id": p2.planet_id, "coords": p2.coords, "is_placeholder": False},
                        ],
                    }

                # Trigger (c): loot_shift_25pct (back to 2 colonies, live median spice_eq shifted 10k -> 13k = +30%)
                bridge.ctx.last_state = st
                bridge.ctx.last_auto_ai_replan_ts = now_ts - 2000.0
                with (
                    patch.object(bridge.planner_jobs, "start_ai_planner_job", side_effect=_fake_start_ai),
                    patch.object(
                        bridge.planner_jobs,
                        "compute_live_attack_telemetry_locked",
                        return_value={"median_loot": {"spice_eq": 13_000.0}},
                    ),
                ):
                    bridge.planner_jobs.maybe_trigger_ai_drift_replan(now_ts=now_ts)
                self.assertEqual(len(calls), 4)
                self.assertEqual(calls[-1]["trigger_source"], "auto_drift:loot_shift_25pct")

                # Plan younger than 30 min -> cooldown suppresses even when drift exists
                bridge.ctx.last_auto_ai_replan_ts = 0.0
                bridge.ctx.active_ai_plan_mem["updated_ts"] = now_ts - 600.0
                with (
                    patch.object(bridge.planner_jobs, "start_ai_planner_job", side_effect=_fake_start_ai),
                    patch.object(
                        bridge.planner_jobs,
                        "compute_live_attack_telemetry_locked",
                        return_value={"median_loot": {"spice_eq": 20_000.0}},
                    ),
                ):
                    self.assertIsNone(bridge.planner_jobs.maybe_trigger_ai_drift_replan(now_ts=now_ts))
                self.assertEqual(len(calls), 4)

                # F1: warm_start_genes passed to one auto_drift run NEVER persists or leaks into later manual runs
                import backend.planner.ai as _ai_mod_warm

                captured_params: list[dict[str, object]] = []

                def _fake_run_ai(state_arg, target_cfg, attack_telemetry=None, params=None, progress_cb=None):
                    captured_params.append(dict(params or {}))
                    return {
                        "schema_version": 1,
                        "summary": {"colonies_founded": 2},
                        "steps": [],
                        "search": {"tuned_genes": {"patience": 0.5}},
                    }

                with (
                    patch.object(_ai_mod_warm, "run_ai_planner", side_effect=_fake_run_ai),
                    patch.object(_ai_mod_warm, "compute_attack_telemetry", return_value={}),
                ):
                    bridge.planner_jobs.start_ai_planner_job(
                        params={"warm_start_genes": {"patience": 0.42, "speed_weight": 1.8}},
                        sync=True,
                        refresh=False,
                        trigger_source="auto_drift:plan_age_4h",
                    )
                    self.assertIn("warm_start_genes", captured_params[-1])
                    self.assertNotIn(
                        "warm_start_genes",
                        (bridge.ctx.active_ai_plan_mem or {}).get("params", {}),
                    )
                    # Turn switch OFF and trigger manual run with draft params + empty params -> NO leak!
                    bridge.strategy_config = StrategyConfig(
                        planner_mode="ai_planner", max_planets=2, ai_adaptive_execution=False
                    )
                    bridge.handle_command({"command": "ai_planner_run", "sync": True, "params": {"patience": 0.25}})
                    self.assertNotIn("warm_start_genes", captured_params[-1])
                    bridge.handle_command({"command": "ai_planner_run", "sync": True})
                    self.assertNotIn("warm_start_genes", captured_params[-1])
            finally:
                bridge.close()


if __name__ == "__main__":
    unittest.main()
