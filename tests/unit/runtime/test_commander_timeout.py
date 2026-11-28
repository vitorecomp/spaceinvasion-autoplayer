"""Behavioral tests for ``commander-timeout`` HTTP client, recovery, and P0 home bounds."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import requests

from backend.core.config import StrategyConfig
from backend.core.model import (
    EnergyBalance,
    FleetAlert,
    GameState,
    PlanetState,
    PlannedAction,
    Resources,
)
from backend.runtime.commander import (
    CommanderOptions,
    execute_tick_batch,
    parse_commander_options,
    run_commander_loop,
    run_commander_tick,
)
from backend.runtime.commander_client import (
    DEFAULT_COMMAND_TIMEOUT_S,
    DEFAULT_STATUS_TIMEOUT_S,
    GameApiClient,
)


def _sample_state(
    *,
    starbases: int = 5,
    alerts: tuple[FleetAlert, ...] = (),
    now_ts: float = 1_700_000_000.0,
) -> GameState:
    p1 = PlanetState(
        planet_id=101,
        name="Hub",
        coords="01:100:04",
        planet_type="normal",
        temperature=20,
        fields_used=60,
        fields_max=300,
        resources=Resources(pig_iron=500_000, metal=300_000, kryptonite=200_000, spice=100_000),
        storage=Resources(pig_iron=5_000_000, metal=5_000_000, kryptonite=5_000_000, spice=5_000_000),
        energy=EnergyBalance(produced=800, used=400),
        buildings={"b1": 10, "b2": 8, "b3": 6, "b4": 5, "b5": 8, "b7": 6, "b9": 4},
        ships={"s16": starbases, "s3": 20} if starbases > 0 else {"s3": 20},
        economy_rates={"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
    )
    p2 = PlanetState(
        planet_id=102,
        name="Colony",
        coords="01:100:05",
        planet_type="normal",
        temperature=25,
        fields_used=40,
        fields_max=300,
        resources=Resources(pig_iron=100_000, metal=100_000, kryptonite=100_000, spice=50_000),
        storage=Resources(pig_iron=5_000_000, metal=5_000_000, kryptonite=5_000_000, spice=5_000_000),
        energy=EnergyBalance(produced=500, used=200),
        buildings={"b1": 5, "b2": 5, "b3": 5, "b4": 5},
        ships={"s3": 10},
        economy_rates={"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
    )
    return GameState(
        universe_id=313,
        user_id=999,
        nickname="Tester",
        active_planet_id=101,
        planets=(p1, p2),
        researches={"r8": 6, "r4": 8, "r5": 8, "r6": 8},
        fleet_alerts=alerts,
        timestamp=now_ts,
    )


@contextmanager
def _slow_action_http_server(
    state: GameState,
    *,
    action_delay_s: float,
) -> Iterator[tuple[str, list[tuple[str, str]], list[dict[str, Any]]]]:
    requests_seen: list[tuple[str, str]] = []
    commands_seen: list[dict[str, Any]] = []
    state_dict = asdict(state)
    lock = threading.Lock()
    state_holder: dict[str, Any] = {"state": state_dict, "acted": False}

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, _fmt: str, *_args: Any) -> None:
            return

        def _send(self, code: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            try:
                self.wfile.write(raw)
            except OSError:
                return

        def do_GET(self) -> None:  # noqa: N802
            with lock:
                requests_seen.append(("GET", self.path))
                st = state_holder["state"]
            if self.path.startswith("/health"):
                self._send(HTTPStatus.OK, {"ok": True})
                return
            if self.path.startswith("/bot_status"):
                self._send(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "paused": False,
                        "captcha_blocked": False,
                        "economy_sync_timestamps": {"101": time.time(), "102": 0.0},
                        "seconds_since_last_valid_home_observation": 12.0,
                    },
                )
                return
            if self.path.startswith("/state"):
                self._send(HTTPStatus.OK, st)
                return
            self._send(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            n = int(self.headers.get("Content-Length") or "0")
            payload = json.loads(self.rfile.read(n).decode("utf-8")) if n > 0 else {}
            cmd = str(payload.get("command") or "")
            with lock:
                requests_seen.append(("POST", f"/command:{cmd}"))
                commands_seen.append(payload)
            if cmd == "commander_telemetry":
                self._send(HTTPStatus.OK, {"ok": True})
                return
            if cmd == "plan":
                with lock:
                    acted = bool(state_holder["acted"])
                actions = (
                    [
                        {
                            "priority": "P3",
                            "kind": "WAIT_RESOURCES",
                            "planet_id": 102,
                            "planet_coords": "01:100:05",
                            "target_name": "Save",
                            "reason": "saving",
                            "executable_now": False,
                        }
                    ]
                    if acted
                    else [
                        {
                            "priority": "P2",
                            "kind": "TRANSPORT",
                            "planet_id": 101,
                            "planet_coords": "01:100:04",
                            "target_id": 102,
                            "target_name": "Transport -> 01:100:05",
                            "reason": "convoy",
                            "cost": {"pig_iron": 1000, "metal": 0, "kryptonite": 0, "spice": 0},
                            "executable_now": True,
                        }
                    ]
                )
                self._send(HTTPStatus.OK, {"ok": True, "effective_planner_mode": "ai_planner", "actions": actions})
                return
            if cmd == "transport":
                time.sleep(action_delay_s)
                with lock:
                    state_holder["acted"] = True
                    switched = dict(state_holder["state"])
                    switched["active_planet_id"] = 102
                    state_holder["state"] = switched
                self._send(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "command": "transport",
                        "executed": True,
                        "dry_run": False,
                        "message": "Dispatched slow transport",
                        "state": switched,
                        "next_action": None,
                    },
                )
                return
            if cmd == "sync_economy":
                with lock:
                    st = state_holder["state"]
                self._send(HTTPStatus.OK, {"ok": True, "command": "sync_economy", "state": st})
                return
            self._send(HTTPStatus.OK, {"ok": True, "command": cmd, "executed": False})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thr = threading.Thread(target=srv.serve_forever, daemon=True)
    thr.start()
    try:
        host, port = srv.server_address
        yield f"http://{host}:{port}", requests_seen, commands_seen
    finally:
        srv.shutdown()
        srv.server_close()
        thr.join(timeout=2.0)


def test_endpoint_timeouts_and_cli_env_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SPACEINVASION_COMMANDER_COMMAND_TIMEOUT", raising=False)
    opts_default = parse_commander_options(["--live", "--loop"])
    assert opts_default.command_timeout == DEFAULT_COMMAND_TIMEOUT_S == 180.0

    monkeypatch.setenv("SPACEINVASION_COMMANDER_COMMAND_TIMEOUT", "145")
    opts_env = parse_commander_options(["--live", "--loop"])
    assert opts_env.command_timeout == 145.0

    opts_cli = parse_commander_options(["--live", "--command-timeout", "240"])
    assert opts_cli.command_timeout == 240.0

    opts_bad = parse_commander_options(["--live", "--command-timeout", "-10"])
    assert opts_bad.command_timeout == 145.0

    monkeypatch.setenv("SPACEINVASION_COMMANDER_COMMAND_TIMEOUT", "nan")
    opts_bad_both = parse_commander_options(["--live"])
    assert opts_bad_both.command_timeout == DEFAULT_COMMAND_TIMEOUT_S

    with GameApiClient("http://127.0.0.1:8787", timeout=60.0, command_timeout=180.0) as cli:
        seen_timeouts: list[tuple[str, object]] = []

        def _fake_get(url: str, **kw: Any) -> MagicMock:
            seen_timeouts.append((url, kw.get("timeout")))
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = asdict(_sample_state()) if "/state" in url else {"ok": True}
            return resp

        def _fake_post(url: str, **kw: Any) -> MagicMock:
            seen_timeouts.append((url, kw.get("timeout")))
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"ok": True}
            return resp

        with (
            patch.object(cli._session, "get", side_effect=_fake_get),
            patch.object(cli._session, "post", side_effect=_fake_post),
        ):
            cli.health()
            cli.get_bot_control()
            cli.get_state(include_buildings=False)
            cli.send_command({"command": "transport"})
            cli.report_commander_telemetry(wake_seconds=30.0, wake_reason="test")

    assert seen_timeouts == [
        ("http://127.0.0.1:8787/health", (5.0, DEFAULT_STATUS_TIMEOUT_S)),
        ("http://127.0.0.1:8787/bot_status", (5.0, DEFAULT_STATUS_TIMEOUT_S)),
        ("http://127.0.0.1:8787/state?include_buildings=0", (5.0, 60.0)),
        ("http://127.0.0.1:8787/command", (5.0, 180.0)),
        ("http://127.0.0.1:8787/command", (5.0, 5.0)),
    ]

    with GameApiClient("http://127.0.0.1:8787", timeout=2.0) as legacy_cli:
        assert legacy_cli.timeout == 2.0
        assert legacy_cli.command_timeout == 2.0


def test_slow_successful_command_beyond_state_timeout_avoids_recovery_path_e2e(tmp_path: Path) -> None:
    st = _sample_state()
    cfg = StrategyConfig(planner_mode="ai_planner", max_planets=2, action_batch_interval_seconds=10)

    # 1. Baseline scalar timeout (0.35s < 0.6s action) hits ReadTimeout and needs a second recovery tick.
    with _slow_action_http_server(st, action_delay_s=0.6) as (url_bad, reqs_bad, _cmds_bad):
        with GameApiClient(base_url=url_bad, timeout=0.35) as api_bad:
            sleeps_bad: list[float] = []
            rc_bad = run_commander_loop(
                CommanderOptions(api_url=url_bad, live=True, loop=True, max_ticks=2, interval=0.1, log_dir=tmp_path),
                api=api_bad,
                config_loader=lambda _p: cfg,
                jitter_fn=lambda a, _b: a,
                sleep_fn=sleeps_bad.append,
                monotonic_fn=lambda: 100.0,
            )
    assert rc_bad == 0
    assert sum(1 for _, p in reqs_bad if p.startswith("/state")) == 2
    assert sleeps_bad[0] == pytest.approx(0.2)

    # 2. Separate command_timeout (2.0s) lets the slow action finish cleanly inline: 0 ReadTimeout, 0 sync_economy.
    with _slow_action_http_server(st, action_delay_s=0.6) as (url_ok, reqs_ok, cmds_ok):
        with GameApiClient(base_url=url_ok, timeout=0.35, command_timeout=2.0) as api_ok:
            sleeps_ok: list[float] = []
            rc_ok = run_commander_loop(
                CommanderOptions(api_url=url_ok, live=True, loop=True, max_ticks=1, interval=0.1, log_dir=tmp_path),
                api=api_ok,
                config_loader=lambda _p: cfg,
                jitter_fn=lambda a, _b: a,
                sleep_fn=sleeps_ok.append,
                monotonic_fn=lambda: 100.0,
            )
    assert rc_ok == 0
    assert not any(p == "/command:sync_economy" for _, p in reqs_ok)
    assert sum(1 for _, p in reqs_ok if p.startswith("/state")) == 1
    assert [c["command"] for c in cmds_ok if c.get("command") != "commander_telemetry"] == [
        "plan",
        "transport",
        "plan",
    ]


def test_read_timeout_with_alive_api_polls_busy_and_skips_full_resync_next_tick(tmp_path: Path) -> None:
    st = _sample_state()

    class _TimeoutThenOkApi:
        def __init__(self, *, alive: bool) -> None:
            self.alive = alive
            self.health_calls = 0
            self.bot_ctrl_calls = 0
            self.state_calls: list[bool] = []
            self.commands: list[str] = []
            self.closed = False
            self._timed_out = False

        def health(self) -> dict[str, object]:
            self.health_calls += 1
            if not self.alive:
                raise requests.exceptions.ConnectionError("API dead")
            return {"ok": True, "busy": self.health_calls == 1}

        def get_bot_control(self) -> dict[str, object]:
            self.bot_ctrl_calls += 1
            ts_val = time.time() if self.bot_ctrl_calls == 1 else 0.0
            return {
                "paused": False,
                "captcha_blocked": False,
                "economy_sync_timestamps": {"101": ts_val},
            }

        def get_state(self, *, include_buildings: bool = True) -> GameState:
            self.state_calls.append(include_buildings)
            return st

        def send_command(self, payload: dict[str, object]) -> dict[str, object]:
            cmd = str(payload.get("command") or "")
            self.commands.append(cmd)
            if cmd == "plan":
                if not self._timed_out:
                    return {
                        "ok": True,
                        "effective_planner_mode": "ai_planner",
                        "actions": [
                            {
                                "priority": "P2",
                                "kind": "TRANSPORT",
                                "planet_id": 101,
                                "planet_coords": "01:100:04",
                                "target_id": 102,
                                "target_name": "Transport -> 01:100:05",
                                "reason": "convoy",
                                "cost": {"pig_iron": 500, "metal": 0, "kryptonite": 0, "spice": 0},
                                "executable_now": True,
                            }
                        ],
                    }
                return {"ok": True, "effective_planner_mode": "ai_planner", "actions": []}
            if cmd == "transport" and not self._timed_out:
                self._timed_out = True
                raise requests.ReadTimeout("Read timed out. (read timeout=60.0)")
            return {"ok": True, "executed": True, "state": asdict(st)}

        def close(self) -> None:
            self.closed = True

    cfg = StrategyConfig(planner_mode="ai_planner", max_planets=2, action_batch_interval_seconds=10)
    sleeps_alive: list[float] = []
    clock = [100.0]

    def _sleep_alive(sec: float) -> None:
        sleeps_alive.append(sec)
        clock[0] += sec

    api_alive = _TimeoutThenOkApi(alive=True)
    rc_alive = run_commander_loop(
        CommanderOptions(api_url="http://127.0.0.1:8787", live=True, loop=True, max_ticks=2, log_dir=tmp_path),
        api=api_alive,
        config_loader=lambda _p: cfg,
        jitter_fn=lambda a, _b: a,
        sleep_fn=_sleep_alive,
        monotonic_fn=lambda: clock[0],
    )
    assert rc_alive == 0
    assert api_alive.health_calls == 2
    assert sleeps_alive == [0.5, 0.2]
    assert api_alive.state_calls == [True, False]
    assert "sync_economy" not in api_alive.commands

    sleeps_dead: list[float] = []
    api_dead = _TimeoutThenOkApi(alive=False)
    rc_dead = run_commander_loop(
        CommanderOptions(api_url="http://127.0.0.1:8787", live=True, loop=True, max_ticks=2, log_dir=tmp_path),
        api=api_dead,
        config_loader=lambda _p: cfg,
        jitter_fn=lambda a, _b: a,
        sleep_fn=sleeps_dead.append,
        monotonic_fn=lambda: 100.0,
    )
    assert rc_dead == 0
    assert sleeps_dead == [3.0]
    assert api_dead.state_calls == [True, True]


def test_mid_batch_home_refresh_prevents_p0_escape_delay_across_slow_actions() -> None:
    now_ts = 1_700_000_000.0
    st_calm = _sample_state(starbases=5, alerts=(), now_ts=now_ts)
    hostile_alert = FleetAlert(
        mission="attack",
        hostile=True,
        summary="Hostile attack -> 01:100:04",
        target_coords="01:100:04",
        origin_coords="01:200:01",
        remaining_seconds=240.0,
        arrival_ts=now_ts + 240.0,
    )
    st_under_attack = _sample_state(starbases=5, alerts=(hostile_alert,), now_ts=now_ts + 65.0)
    transport_1 = PlannedAction(
        priority="P2",
        kind="TRANSPORT",
        planet_id=101,
        planet_coords="01:100:04",
        target_id=102,
        target_name="Transport #1 -> 01:100:05",
        cost=Resources(pig_iron=1000, metal=0, kryptonite=0, spice=0),
        reason="convoy 1",
        executable_now=True,
    )
    transport_2 = PlannedAction(
        priority="P2",
        kind="TRANSPORT",
        planet_id=101,
        planet_coords="01:100:04",
        target_id=102,
        target_name="Transport #2 -> 01:100:05",
        cost=Resources(pig_iron=1000, metal=0, kryptonite=0, spice=0),
        reason="convoy 2",
        executable_now=True,
    )

    class _SlowBatchEscapeApi:
        def __init__(
            self,
            *,
            action_duration_s: float,
            initial_home_obs_age_s: float = 0.0,
            enemy_spy_watch_active: bool = False,
            bot_ctrl_age_s: float = 0.0,
        ) -> None:
            self.action_duration_s = action_duration_s
            self.home_obs_age_s = initial_home_obs_age_s
            self.enemy_spy_watch_active = enemy_spy_watch_active
            self.bot_ctrl_age_s = bot_ctrl_age_s
            self.bot_ctrl_calls = 0
            self.get_state_calls: list[bool] = []
            self.commands: list[str] = []

        def health(self) -> dict[str, object]:
            return {"ok": True}

        def get_bot_control(self) -> dict[str, object]:
            self.bot_ctrl_calls += 1
            return {
                "paused": False,
                "captcha_blocked": False,
                "enemy_spy_watch_active": self.enemy_spy_watch_active,
                "seconds_since_last_valid_home_observation": self.bot_ctrl_age_s,
            }

        def get_state(self, *, include_buildings: bool = True) -> GameState:
            self.get_state_calls.append(include_buildings)
            return st_calm

        def send_command(self, payload: dict[str, object]) -> dict[str, object]:
            cmd = str(payload.get("command") or "")
            self.commands.append(cmd)
            if cmd == "home_check":
                self.home_obs_age_s = 0.0
                return {
                    "ok": True,
                    "command": "home_check",
                    "action": "internalHome",
                    "hostile_attack": True,
                    "fleet_alerts": [asdict(hostile_alert)],
                    "active_queues": [],
                    "enemy_spy_watch_active": True,
                    "seconds_since_last_valid_home_observation": 0.0,
                }
            if cmd == "plan":
                acts = (
                    [asdict(transport_2)]
                    if "transport" in self.commands
                    else [asdict(transport_1), asdict(transport_2)]
                )
                return {
                    "ok": True,
                    "effective_planner_mode": "ai_planner",
                    "actions": acts,
                    "enemy_spy_watch_active": self.enemy_spy_watch_active,
                    "seconds_since_last_valid_home_observation": self.home_obs_age_s,
                }
            self.home_obs_age_s += self.action_duration_s
            if cmd == "escape_flight":
                return {
                    "ok": True,
                    "executed": True,
                    "state": asdict(st_under_attack),
                    "enemy_spy_watch_active": self.enemy_spy_watch_active,
                    "seconds_since_last_valid_home_observation": self.home_obs_age_s,
                }
            return {
                "ok": True,
                "executed": True,
                "state": asdict(st_calm),
                "enemy_spy_watch_active": self.enemy_spy_watch_active,
                "seconds_since_last_valid_home_observation": self.home_obs_age_s,
            }

        def close(self) -> None:
            return

    cfg = StrategyConfig(planner_mode="ai_planner", max_planets=2, allow_fleetsave=True)

    # Start 250s into the 300s starbase home cooldown; a 65s transport reaches 315s >= 300s before transport #2.
    api_slow = _SlowBatchEscapeApi(action_duration_s=65.0, initial_home_obs_age_s=250.0)
    _, _, _, _, outcomes_slow = run_commander_tick(
        api_slow,
        live=True,
        max_actions=5,
        config=cfg,
        include_buildings=False,
    )
    assert api_slow.bot_ctrl_calls >= 1
    assert api_slow.get_state_calls == [False]
    assert api_slow.commands.count("home_check") == 1
    assert "escape_flight" in api_slow.commands
    assert api_slow.commands.count("transport") == 1
    assert any(o.get("executed") for o in outcomes_slow)

    # Negative control: 20s transport reaches 270s < 300s (even when /bot_status says 999s).
    api_fast = _SlowBatchEscapeApi(action_duration_s=20.0, initial_home_obs_age_s=250.0, bot_ctrl_age_s=999.0)
    execute_tick_batch(
        api_fast,
        st_calm,
        [transport_1, transport_2],
        None,
        live=True,
        max_actions=2,
        cfg=cfg,
        is_ai_planner=True,
        active_fsc={},
        recompute=lambda _st, _mq: [transport_2],
    )
    assert api_fast.bot_ctrl_calls >= 1
    assert api_fast.get_state_calls == []
    assert api_fast.commands == ["transport", "transport"]

    # Enemy-spy-watch uses 150s mid-batch bound: 10s + 55s = 65s < 150s skips home_check; 100s + 55s = 155s >= 150s runs home_check.
    api_watch_below = _SlowBatchEscapeApi(
        action_duration_s=55.0,
        initial_home_obs_age_s=10.0,
        enemy_spy_watch_active=True,
        bot_ctrl_age_s=999.0,
    )
    run_commander_tick(
        api_watch_below,
        live=True,
        max_actions=5,
        config=cfg,
        include_buildings=False,
        enemy_spy_watch_active=True,
    )
    assert api_watch_below.bot_ctrl_calls >= 1
    assert api_watch_below.get_state_calls == [False]
    assert "home_check" not in api_watch_below.commands
    assert api_watch_below.commands.count("transport") == 2

    api_watch = _SlowBatchEscapeApi(action_duration_s=55.0, initial_home_obs_age_s=100.0, enemy_spy_watch_active=True)
    run_commander_tick(
        api_watch,
        live=True,
        max_actions=5,
        config=cfg,
        include_buildings=False,
        enemy_spy_watch_active=True,
    )
    assert api_watch.bot_ctrl_calls >= 1
    assert api_watch.get_state_calls == [False]
    assert api_watch.commands.count("home_check") == 1
    assert "escape_flight" in api_watch.commands
