"""Tests for ``home-check-light`` (`home_check` endpoint, 150s spy watch, 120s GET /state, and timeout recovery)."""

from __future__ import annotations

from dataclasses import asdict, fields
import logging
from pathlib import Path
import time
from unittest.mock import patch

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
from backend.runtime.api import generate_command_reference_markdown
from backend.runtime.api.handlers import build_command_registry
from backend.runtime.bridge.snapshot import PreSanitizedJsonDict
from backend.runtime.commander import CommanderOptions, run_commander_loop, run_commander_tick
from backend.runtime.commander_client import GameApiClient, GameApiError
import bin.commander as commander_cli
from tests.e2e.harness import E2ETestHarness, FakeClock, FakeSpaceInvasionServer


def _make_empire_state(*, alerts: tuple[FleetAlert, ...] = (), now_ts: float = 1_700_000_000.0) -> GameState:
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
        ships={"s16": 5, "s3": 20},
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


def _transport(idx: int) -> PlannedAction:
    return PlannedAction(
        priority="P2",
        kind="TRANSPORT",
        planet_id=101,
        planet_coords="01:100:04",
        target_id=102,
        target_name=f"Transport #{idx} -> 01:100:05",
        cost=Resources(pig_iron=1000, metal=0, kryptonite=0, spice=0),
        reason=f"convoy {idx}",
        executable_now=True,
    )


def _e2e_server(clock: FakeClock) -> FakeSpaceInvasionServer:
    planets = {
        20001: {
            "planet_id": 20001,
            "name": "Hub",
            "coords": "03:120:07",
            "planet_type": "normal",
            "temperature": 22,
            "fields_max": 260,
            "resources": [200_000, 120_000, 90_000, 50_000],
            "storage": [800_000, 800_000, 800_000, 800_000],
            "energy": {"produced": 2_000, "used": 1_200},
            "buildings": {"b1": 10, "b2": 8, "b3": 8, "b4": 6, "b5": 10, "b7": 6, "b9": 4},
            "ships": {"s3": 12, "s16": 2},
            "defense": {},
            "economy_rates": {f"resource{i}": 100 for i in range(1, 6)},
            "building_queue": [],
            "building_offers": None,
            "ship_offers": None,
        },
    }
    return FakeSpaceInvasionServer(
        clock=clock,
        universe_id=313,
        user_id=999,
        nickname="Tester",
        sid="sid_test",
        speedup_factor=4.0,
        newbie_protection=False,
        account_points=25_000,
        account_rank=100,
        planets=planets,
        active_planet_id=20001,
        researches={"r1": 4, "r2": 4, "r3": 4, "r4": 6, "r5": 6, "r6": 6},
        unread_messages={"total": 0, "spio": 0},
    )


def test_home_check_registry_spec_is_readonly_and_excludes_dry_run() -> None:
    registry = build_command_registry()
    spec = registry.get("home_check")
    assert spec is not None
    assert spec.needs_browser is True
    assert spec.mutates is False
    assert spec.params_type is not None
    param_names = {f.name for f in fields(spec.params_type)}
    assert param_names == set()
    assert "dry_run" not in param_names
    docs_md = generate_command_reference_markdown(registry)
    assert "| `home_check` | Yes | No |" in docs_md
    assert "## `home_check`" in docs_md


@pytest.mark.usefixtures("pg_dsn")
def test_home_check_single_page_refresh_updates_alerts_without_planets_sync_or_state() -> None:
    clock = FakeClock(1_700_000_000.0)
    srv = _e2e_server(clock)
    cfg = StrategyConfig(planner_mode="priority", max_planets=1, allow_fleetsave=True)
    with E2ETestHarness(server=srv, clock=clock, config=cfg) as h:
        http = requests.Session()
        http.trust_env = False
        try:
            st_resp = http.get(f"{h.base_url}/state?include_buildings=0", timeout=10.0)
            assert st_resp.status_code == 200
            srv.hostile_alerts = ["Hostile attack fleet approaching [03:120:07]"]
            clock.advance(5.0)
            views_before = len(srv.page_view_log)
            assert h.bridge is not None
            h.bridge.publish_snapshot()
            snap_before = h.bridge.ctx.snapshot_publisher.current()
            stats_before = h.bridge.get_snapshot_rebuild_stats()
            with (
                patch.object(
                    h.bridge.planner_jobs,
                    "maybe_trigger_ai_drift_replan",
                    wraps=h.bridge.planner_jobs.maybe_trigger_ai_drift_replan,
                ) as drift_spy,
                patch.object(
                    h.bridge.views,
                    "publish_snapshot",
                    wraps=h.bridge.views.publish_snapshot,
                ) as pub_spy,
            ):
                resp = http.post(f"{h.base_url}/command", json={"command": "home_check"}, timeout=10.0)
            assert resp.status_code == 200
            body = resp.json()
            assert body["ok"] is True
            assert body["command"] == "home_check"
            assert body["action"] == "internalHome"
            assert "state" not in body
            assert "planets" not in body
            assert body["hostile_attack"] is True
            assert len(body["fleet_alerts"]) >= 1
            assert body["fleet_alerts"][0]["hostile"] is True
            assert isinstance(body["seconds_since_last_valid_home_observation"], float)
            assert body["seconds_since_last_valid_home_observation"] <= 1.0
            delta_views = srv.page_view_log[views_before:]
            assert [v["action"] for v in delta_views] == ["internalHome"]
            assert drift_spy.call_count == 0
            assert pub_spy.call_count == 0
            assert h.bridge.ctx.snapshot_dirty is True
            assert h.bridge.ctx.snapshot_publisher.current() is snap_before
            stats_after = h.bridge.get_snapshot_rebuild_stats()
            assert int(stats_after["dirty_seq"]) > int(stats_before["dirty_seq"])  # type: ignore[arg-type]

            # Read-only home_check does not mark live mutating command timestamps.
            assert h.bridge.ctx.last_live_command_mono <= 0.0

            bot_ctrl = http.get(f"{h.base_url}/bot_status", timeout=10.0).json()
            assert bot_ctrl["seconds_since_last_valid_home_observation"] <= 1.0

            # Captcha gate refuses home_check without opening browser pages.
            srv.captcha_text = "Security check CAPTCHA required"
            views_before_cap = len(srv.page_view_log)
            with patch.object(h.bridge.ctx, "bot_control", {**h.bridge.ctx.bot_control, "captcha_blocked": True}):
                cap_resp = http.post(f"{h.base_url}/command", json={"command": "home_check"}, timeout=10.0)
            assert cap_resp.status_code >= 400
            assert len(srv.page_view_log) == views_before_cap
        finally:
            http.close()


@pytest.mark.usefixtures("pg_dsn")
def test_home_check_cold_start_and_invalid_html_guard() -> None:
    clock = FakeClock(1_700_000_000.0)
    srv = _e2e_server(clock)
    srv.enemy_fadata_rows = [
        '{"id": 123, "t": 120, "a": "SPY", "start": "[01:200:01] Raider", "dest": "[03:120:07] Hub"}'
    ]
    cfg = StrategyConfig(planner_mode="priority", max_planets=1)
    with E2ETestHarness(server=srv, clock=clock, config=cfg) as h:
        http = requests.Session()
        http.trust_env = False
        try:
            assert h.bridge is not None
            cold_resp = http.post(f"{h.base_url}/command", json={"command": "home_check"}, timeout=10.0)
            assert cold_resp.status_code == 200
            cold_body = cold_resp.json()
            assert cold_body["ok"] is True
            assert len(cold_body["fleet_alerts"]) == 1
            assert cold_body["enemy_spy_watch_active"] is True
            # Cold home_check must not poison last_state with an empty planet list.
            assert h.bridge.ctx.last_state is None

            # Login/invalid internalHome HTML must fail explicitly instead of silently succeeding.
            with patch.object(srv, "render_frame", return_value=("index.es", '<form class="bitmeup-login"></form>')):
                bad_resp = http.post(f"{h.base_url}/command", json={"command": "home_check"}, timeout=10.0)
            assert bad_resp.status_code >= 400
            assert bad_resp.json()["ok"] is False
        finally:
            http.close()


def test_spy_watch_150s_batch_of_3_transports_makes_one_light_home_check_no_extra_get_state() -> None:
    now_ts = 1_700_000_000.0
    st_calm = _make_empire_state(alerts=(), now_ts=now_ts)
    t1, t2, t3 = _transport(1), _transport(2), _transport(3)

    class _ThreeTransportSpyWatchApi:
        def __init__(self, step_duration_s: float, *, bot_ctrl_age_s: float = 0.0) -> None:
            self.step_duration_s = step_duration_s
            self.home_obs_age_s = 0.0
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
                "enemy_spy_watch_active": True,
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
                    "hostile_attack": False,
                    "fleet_alerts": [],
                    "active_queues": [],
                    "enemy_spy_watch_active": True,
                    "seconds_since_last_valid_home_observation": 0.0,
                }
            if cmd == "plan":
                done_cnt = self.commands.count("transport")
                rem_acts = (
                    [asdict(act) for act in (t1, t2, t3)[done_cnt:]]
                    if done_cnt < 3
                    else [
                        asdict(
                            PlannedAction(
                                priority="P2",
                                kind="TRANSPORT",
                                planet_id=101,
                                planet_coords="01:100:04",
                                target_id=102,
                                target_name="Done",
                                reason="batch complete",
                                executable_now=False,
                            )
                        )
                    ]
                )
                return {
                    "ok": True,
                    "effective_planner_mode": "ai_planner",
                    "actions": rem_acts,
                    "enemy_spy_watch_active": True,
                    "seconds_since_last_valid_home_observation": self.home_obs_age_s,
                }
            self.home_obs_age_s += self.step_duration_s
            return {
                "ok": True,
                "executed": True,
                "state": asdict(st_calm),
                "enemy_spy_watch_active": True,
                "seconds_since_last_valid_home_observation": self.home_obs_age_s,
            }

        def close(self) -> None:
            return

    cfg = StrategyConfig(planner_mode="ai_planner", max_planets=2, allow_fleetsave=True)
    # 3 slow transports of 80s each under spy watch (150s cooldown):
    # - before #2: 80s < 150s (no check)
    # - before #3: 160s >= 150s (1 light home_check)
    api = _ThreeTransportSpyWatchApi(step_duration_s=80.0)
    run_commander_tick(
        api,
        live=True,
        max_actions=3,
        config=cfg,
        include_buildings=False,
        enemy_spy_watch_active=True,
    )
    assert api.bot_ctrl_calls >= 1
    assert api.get_state_calls == [False]
    assert api.commands.count("home_check") == 1
    assert api.commands.count("transport") == 3

    # Exact boundary check: 149s < 150s stays skipped across 3 transports of 74.5s each (even when /bot_status lies 999s).
    api_under = _ThreeTransportSpyWatchApi(step_duration_s=74.5, bot_ctrl_age_s=999.0)
    run_commander_tick(
        api_under,
        live=True,
        max_actions=3,
        config=cfg,
        include_buildings=False,
        enemy_spy_watch_active=True,
    )
    assert api_under.bot_ctrl_calls >= 1
    assert api_under.get_state_calls == [False]
    assert api_under.commands.count("home_check") == 0
    assert api_under.commands.count("transport") == 3


@pytest.mark.parametrize("planner_mode", ["ai_planner", "heuristic"])
def test_home_check_attack_stops_batch_and_runs_p0_escape_first(planner_mode: str) -> None:
    now_ts = 1_700_000_000.0
    st_calm = _make_empire_state(alerts=(), now_ts=now_ts)
    hostile_alert = FleetAlert(
        mission="attack",
        hostile=True,
        summary="Hostile attack -> 01:100:04",
        target_coords="01:100:04",
        origin_coords="01:200:01",
        remaining_seconds=210.0,
        arrival_ts=now_ts + 210.0,
    )
    st_attack = _make_empire_state(alerts=(hostile_alert,), now_ts=now_ts + 160.0)
    t1, t2, t3 = _transport(1), _transport(2), _transport(3)

    class _AttackFoundApi:
        def __init__(self) -> None:
            self.home_obs_age_s = 0.0
            self.get_state_calls: list[bool] = []
            self.commands: list[str] = []

        def health(self) -> dict[str, object]:
            return {"ok": True}

        def get_bot_control(self) -> dict[str, object]:
            return {
                "paused": False,
                "captcha_blocked": False,
                "enemy_spy_watch_active": True,
                "seconds_since_last_valid_home_observation": self.home_obs_age_s,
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
                done_cnt = self.commands.count("transport")
                rem_acts = (
                    [asdict(act) for act in (t1, t2, t3)[done_cnt:]]
                    if done_cnt < 3
                    else [
                        asdict(
                            PlannedAction(
                                priority="P2",
                                kind="TRANSPORT",
                                planet_id=101,
                                planet_coords="01:100:04",
                                target_id=102,
                                target_name="Done",
                                reason="batch complete",
                                executable_now=False,
                            )
                        )
                    ]
                )
                return {
                    "ok": True,
                    "effective_planner_mode": "ai_planner",
                    "actions": rem_acts,
                    "enemy_spy_watch_active": True,
                    "seconds_since_last_valid_home_observation": self.home_obs_age_s,
                }
            self.home_obs_age_s += 160.0
            if cmd == "escape_flight":
                return {
                    "ok": True,
                    "executed": True,
                    "state": asdict(st_attack),
                    "enemy_spy_watch_active": True,
                    "seconds_since_last_valid_home_observation": self.home_obs_age_s,
                }
            return {
                "ok": True,
                "executed": True,
                "state": asdict(st_calm),
                "enemy_spy_watch_active": True,
                "seconds_since_last_valid_home_observation": self.home_obs_age_s,
            }

        def close(self) -> None:
            return

    api = _AttackFoundApi()
    cfg = StrategyConfig(planner_mode=planner_mode, max_planets=2, allow_fleetsave=True)
    with patch(
        "backend.runtime.commander._executor_plan.plan_actions",
        side_effect=lambda st, **_kw: (
            [
                PlannedAction(
                    priority="P0",
                    kind="ESCAPE_FLIGHT",
                    planet_id=101,
                    planet_coords="01:100:04",
                    target_name="Save fleet",
                    reason="under attack",
                    executable_now=True,
                )
            ]
            if any(a.hostile for a in st.fleet_alerts)
            else [t1, t2, t3]
        ),
    ):
        run_commander_tick(
            api,
            live=True,
            max_actions=5,
            config=cfg,
            include_buildings=False,
            enemy_spy_watch_active=True,
        )
    assert api.get_state_calls == [False]
    assert api.commands.count("home_check") == 1
    assert api.commands.count("transport") == 1
    hc_idx = api.commands.index("home_check")
    esc_idx = api.commands.index("escape_flight")
    assert esc_idx > hc_idx
    if planner_mode == "heuristic":
        assert esc_idx == hc_idx + 1


def test_home_check_timeout_logs_and_enters_fast_recovery(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    st_calm = _make_empire_state(alerts=())
    t1, t2 = _transport(1), _transport(2)

    class _HomeCheckTimeoutApi:
        def __init__(self) -> None:
            self.mono = 4000.0
            self.home_obs_age_s = 10.0
            self.health_calls = 0
            self.bot_ctrl_calls = 0
            self.state_calls: list[bool] = []
            self.commands: list[str] = []
            self.timed_out_once = False

        def health(self) -> dict[str, object]:
            self.health_calls += 1
            return {"ok": True, "busy": self.health_calls == 1}

        def get_bot_control(self) -> dict[str, object]:
            self.bot_ctrl_calls += 1
            return {
                "paused": False,
                "captcha_blocked": False,
                "enemy_spy_watch_active": True,
                "seconds_since_last_valid_home_observation": self.home_obs_age_s,
                "economy_sync_timestamps": {"101": time.time() if self.bot_ctrl_calls <= 2 else 0.0},
            }

        def get_state(self, *, include_buildings: bool = True) -> GameState:
            self.state_calls.append(include_buildings)
            return st_calm

        def send_command(self, payload: dict[str, object]) -> dict[str, object]:
            cmd = str(payload.get("command") or "")
            self.commands.append(cmd)
            if cmd == "home_check":
                if not self.timed_out_once:
                    self.timed_out_once = True
                    raise requests.ReadTimeout("Read timed out on home_check")
                self.home_obs_age_s = 0.0
                return {
                    "ok": True,
                    "command": "home_check",
                    "action": "internalHome",
                    "hostile_attack": False,
                    "fleet_alerts": [],
                    "active_queues": [],
                    "enemy_spy_watch_active": True,
                    "seconds_since_last_valid_home_observation": 0.0,
                }
            if cmd == "plan":
                return {
                    "ok": True,
                    "effective_planner_mode": "ai_planner",
                    "actions": [asdict(t1), asdict(t2)] if not self.timed_out_once else [asdict(t2)],
                    "enemy_spy_watch_active": True,
                    "seconds_since_last_valid_home_observation": self.home_obs_age_s,
                }
            self.mono += 160.0
            self.home_obs_age_s += 160.0
            return {
                "ok": True,
                "executed": True,
                "state": asdict(st_calm),
                "enemy_spy_watch_active": True,
                "seconds_since_last_valid_home_observation": self.home_obs_age_s,
            }

        def close(self) -> None:
            return

    caplog.set_level(logging.WARNING, logger="backend.runtime.commander")
    api = _HomeCheckTimeoutApi()
    sleeps: list[float] = []
    cfg = StrategyConfig(planner_mode="ai_planner", max_planets=2, allow_fleetsave=True)

    def _sleep(sec: float) -> None:
        sleeps.append(sec)
        api.mono += float(sec)

    rc = run_commander_loop(
        CommanderOptions(api_url="http://127.0.0.1:8787", live=True, loop=True, max_ticks=2, log_dir=tmp_path),
        api=api,
        config_loader=lambda _p: cfg,
        jitter_fn=lambda a, _b: a,
        sleep_fn=_sleep,
        monotonic_fn=lambda: api.mono,
    )
    assert rc == 0
    assert api.health_calls == 2
    assert sleeps == [0.5, 0.2]
    assert api.state_calls == [True, False]
    assert "sync_economy" not in api.commands
    # Tick 1 stopped after transport 1 when home_check timed out (never silently continued to transport 2).
    assert any("Mid-batch home_check failed" in rec.message for rec in caplog.records)
    assert any("resuming next tick without full resync" in rec.message for rec in caplog.records)

    # Non-timeout home_check error (e.g. ok=False) must also log and abort instead of silently skipping.
    class _HomeCheckErrorApi(_HomeCheckTimeoutApi):
        def send_command(self, payload: dict[str, object]) -> dict[str, object]:
            cmd = str(payload.get("command") or "")
            self.commands.append(cmd)
            if cmd == "home_check":
                return {"ok": False, "error": "rate limit active"}
            if cmd == "plan":
                return {
                    "ok": True,
                    "effective_planner_mode": "ai_planner",
                    "actions": [asdict(t1), asdict(t2)],
                    "enemy_spy_watch_active": True,
                    "seconds_since_last_valid_home_observation": self.home_obs_age_s,
                }
            self.mono += 160.0
            self.home_obs_age_s += 160.0
            return {
                "ok": True,
                "executed": True,
                "state": asdict(st_calm),
                "enemy_spy_watch_active": True,
                "seconds_since_last_valid_home_observation": self.home_obs_age_s,
            }

    caplog.clear()
    err_api = _HomeCheckErrorApi()
    with pytest.raises(GameApiError, match="rate limit active"):
        run_commander_tick(
            err_api,
            live=True,
            max_actions=5,
            config=cfg,
            include_buildings=False,
            enemy_spy_watch_active=True,
        )
    assert err_api.commands.count("transport") == 1
    assert any("Mid-batch home_check failed" in rec.message for rec in caplog.records)


def test_commander_uses_120s_get_state_timeout(tmp_path: Path) -> None:
    recorded: list[float] = []

    def _fake_loop(_opts: object, *, api: object, **_kw: object) -> int:
        assert isinstance(api, GameApiClient)
        recorded.append(api.timeout)
        api.close()
        return 0

    with patch("backend.runtime.commander.run_commander_loop", side_effect=_fake_loop):
        rc = commander_cli.main(["--once", "--log-dir", str(tmp_path)])
    assert rc == 0
    assert recorded == [120.0]

    loop_timeouts: list[float] = []
    orig_client_cls = GameApiClient

    def _capturing_client(*args: object, **kwargs: object) -> GameApiClient:
        cli = orig_client_cls(*args, **kwargs)  # type: ignore[arg-type]
        loop_timeouts.append(cli.timeout)
        return cli

    with (
        patch("backend.runtime.commander.loop.GameApiClient", side_effect=_capturing_client),
        patch("backend.runtime.commander.loop.poll_control_and_resolve_config", side_effect=KeyboardInterrupt),
    ):
        rc_loop = run_commander_loop(CommanderOptions(once=True, log_dir=tmp_path))
    assert rc_loop == 0
    assert loop_timeouts == [120.0]


@pytest.mark.parametrize("planner_mode", ["ai_planner", "priority"])
def test_spies_every_140s_not_refreshing_home_obs_fire_home_check_at_150s(tmp_path: Path, planner_mode: str) -> None:
    st_calm = _make_empire_state(alerts=())
    spies = [
        PlannedAction(
            priority="P2",
            kind="SPY",
            planet_id=101,
            planet_coords="01:100:04",
            target_id=10,
            target_level=1,
            target_name=f"01:200:0{i}",
            reason=f"spy {i}",
            executable_now=True,
        )
        for i in range(1, 5)
    ]

    class _SpyNoRefreshApi:
        def __init__(self) -> None:
            self.mono = 5000.0
            self.home_obs_age_s = 0.0
            self.bot_ctrl_calls = 0
            self.commands: list[str] = []

        def health(self) -> dict[str, object]:
            return {"ok": True}

        def get_bot_control(self) -> dict[str, object]:
            self.bot_ctrl_calls += 1
            return {
                "paused": False,
                "captcha_blocked": False,
                "enemy_spy_watch_active": True,
                "seconds_since_last_valid_home_observation": 0.0,
                "economy_sync_timestamps": {"101": time.time()},
            }

        def get_state(self, *, include_buildings: bool = True) -> GameState:
            _ = include_buildings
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
                    "hostile_attack": False,
                    "fleet_alerts": [],
                    "active_queues": [],
                    "enemy_spy_watch_active": True,
                    "seconds_since_last_valid_home_observation": 0.0,
                }
            if cmd == "plan":
                done_cnt = self.commands.count("spy")
                rem = (
                    [asdict(act) for act in spies[done_cnt:]]
                    if done_cnt < len(spies)
                    else [
                        asdict(
                            PlannedAction(
                                priority="P2",
                                kind="SPY",
                                planet_id=101,
                                planet_coords="01:100:04",
                                target_name="01:200:09",
                                reason="done",
                                executable_now=False,
                            )
                        )
                    ]
                )
                return {
                    "ok": True,
                    "effective_planner_mode": "ai_planner",
                    "actions": rem,
                    "enemy_spy_watch_active": True,
                    "seconds_since_last_valid_home_observation": self.home_obs_age_s,
                }
            # SPY takes 140s and does NOT refresh the server's valid home observation.
            self.mono += 140.0
            self.home_obs_age_s += 140.0
            return {
                "ok": True,
                "executed": True,
                "state": asdict(st_calm),
                "enemy_spy_watch_active": True,
                "seconds_since_last_valid_home_observation": self.home_obs_age_s,
            }

        def close(self) -> None:
            return

    api = _SpyNoRefreshApi()
    cfg = StrategyConfig(planner_mode=planner_mode, max_planets=2, allow_fleetsave=True)
    with patch("backend.runtime.commander._executor_plan.plan_actions", return_value=spies):
        rc = run_commander_loop(
            CommanderOptions(api_url="http://127.0.0.1:8787", live=True, loop=True, max_ticks=1, log_dir=tmp_path),
            api=api,
            config_loader=lambda _p: cfg,
            jitter_fn=lambda a, _b: a,
            sleep_fn=lambda _s: None,
            monotonic_fn=lambda: api.mono,
        )
    assert rc == 0
    assert api.bot_ctrl_calls >= 2
    assert api.commands.count("spy") == 4
    # Spy 1 -> 140s (<150s, no check), Spy 2 -> 280s (>=150s -> home_check resets age=0s),
    # Spy 3 -> 140s (<150s, no check), Spy 4 finishes.
    assert api.commands.count("home_check") == 1


def test_response_driven_home_obs_external_refresh_none_age_and_aborted_action(tmp_path: Path) -> None:
    st_calm = _make_empire_state(alerts=())
    t1, t2 = _transport(1), _transport(2)

    class _ResponseDrivenApi:
        def __init__(
            self, age_seq: list[float | None], *, first_executed: bool = True, bot_ctrl_age_s: float = 0.0
        ) -> None:
            self.age_seq = list(age_seq)
            self.first_executed = first_executed
            self.bot_ctrl_age_s = bot_ctrl_age_s
            self.health_calls = 0
            self.bot_ctrl_calls = 0
            self.commands: list[str] = []

        def _next_age(self) -> float | None:
            if len(self.age_seq) > 1:
                return self.age_seq.pop(0)
            return self.age_seq[0] if self.age_seq else None

        def health(self) -> dict[str, object]:
            self.health_calls += 1
            return {"ok": True}

        def get_bot_control(self) -> dict[str, object]:
            self.bot_ctrl_calls += 1
            return {
                "paused": False,
                "captcha_blocked": False,
                "enemy_spy_watch_active": True,
                "seconds_since_last_valid_home_observation": self.bot_ctrl_age_s,
                "economy_sync_timestamps": {"101": time.time()},
            }

        def get_state(self, *, include_buildings: bool = True) -> GameState:
            _ = include_buildings
            return st_calm

        def send_command(self, payload: dict[str, object]) -> dict[str, object]:
            cmd = str(payload.get("command") or "")
            self.commands.append(cmd)
            if cmd == "home_check":
                return {
                    "ok": True,
                    "command": "home_check",
                    "action": "internalHome",
                    "hostile_attack": False,
                    "fleet_alerts": [],
                    "active_queues": [],
                    "enemy_spy_watch_active": True,
                    "seconds_since_last_valid_home_observation": 0.0,
                }
            if cmd == "plan":
                done = self.commands.count("transport")
                acts = (
                    [asdict(act) for act in (t1, t2)[done:]]
                    if done < 2
                    else [
                        asdict(
                            PlannedAction(
                                priority="P2",
                                kind="TRANSPORT",
                                planet_id=101,
                                planet_coords="01:100:04",
                                target_id=102,
                                target_name="Done",
                                reason="done",
                                executable_now=False,
                            )
                        )
                    ]
                )
                return {
                    "ok": True,
                    "effective_planner_mode": "ai_planner",
                    "actions": acts,
                    "enemy_spy_watch_active": True,
                    "seconds_since_last_valid_home_observation": self.age_seq[0] if self.age_seq else None,
                }
            executed = self.first_executed if self.commands.count("transport") == 1 else True
            return {
                "ok": True,
                "executed": executed,
                "message": "ok" if executed else "slot busy",
                "state": asdict(st_calm),
                "enemy_spy_watch_active": True,
                "seconds_since_last_valid_home_observation": self._next_age(),
            }

        def close(self) -> None:
            return

    cfg = StrategyConfig(planner_mode="ai_planner", max_planets=2, allow_fleetsave=True)

    # 1. External caller refreshed home (response reports 5.0s < 150s) before 2nd action: no home_check even when /bot_status says 999s.
    ext_api = _ResponseDrivenApi([5.0, 10.0], bot_ctrl_age_s=999.0)
    run_commander_tick(
        ext_api, live=True, max_actions=2, config=cfg, include_buildings=False, enemy_spy_watch_active=True
    )
    assert ext_api.bot_ctrl_calls >= 1
    assert "home_check" not in ext_api.commands
    assert ext_api.commands.count("transport") == 2

    # 2. Key present with None (never observed yet on real API): fires home_check before 2nd action despite /bot_status 0s.
    none_api = _ResponseDrivenApi([None, None])
    run_commander_tick(
        none_api, live=True, max_actions=2, config=cfg, include_buildings=False, enemy_spy_watch_active=True
    )
    assert none_api.bot_ctrl_calls >= 1
    assert none_api.commands.count("home_check") == 1
    assert none_api.commands.count("transport") == 2

    # 3. Heuristic loop with 1st action aborted (executed=False) carrying 160s still updates age -> fires home_check.
    cfg_prio = StrategyConfig(planner_mode="priority", max_planets=2, allow_fleetsave=True)
    abort_api = _ResponseDrivenApi([160.0, 5.0], first_executed=False)
    with patch("backend.runtime.commander._executor_plan.plan_actions", return_value=[t1, t2]):
        rc = run_commander_loop(
            CommanderOptions(api_url="http://127.0.0.1:8787", live=True, loop=True, max_ticks=1, log_dir=tmp_path),
            api=abort_api,
            config_loader=lambda _p: cfg_prio,
            jitter_fn=lambda a, _b: a,
            sleep_fn=lambda _s: None,
            monotonic_fn=lambda: 100.0,
        )
    assert rc == 0
    assert abort_api.bot_ctrl_calls >= 2
    assert "plan" not in abort_api.commands
    assert abort_api.commands.count("home_check") == 1


@pytest.mark.usefixtures("pg_dsn")
def test_real_bridge_spy_does_not_refresh_home_obs_so_commander_fires_home_check() -> None:
    clock = FakeClock(1_700_000_000.0)
    srv = _e2e_server(clock)
    srv.planets[20001]["buildings"] = {**srv.planets[20001]["buildings"], "b10": 5}
    srv.planets[20001]["ships"] = {"s3": 12, "s10": 10, "s16": 2}
    srv.enemy_fadata_rows = [
        '{"id": 123, "t": 120, "a": "SPY", "start": "[01:200:01] Raider", "dest": "[03:120:07] Hub"}'
    ]
    srv.galaxy_systems[(3, 120)] = [
        {
            "position": 3,
            "name": "TargetA",
            "owner": "RivalA",
            "status_color": "white",
            "has_debris": False,
            "is_spacia": False,
            "spy_href": "indexInternal.es?action=internalFleet&mission=spio&gal=3&sun=120&pla=3",
        },
        {
            "position": 4,
            "name": "TargetB",
            "owner": "RivalB",
            "status_color": "white",
            "has_debris": False,
            "is_spacia": False,
            "spy_href": "indexInternal.es?action=internalFleet&mission=spio&gal=3&sun=120&pla=4",
        },
        {
            "position": 5,
            "name": "TargetC",
            "owner": "RivalC",
            "status_color": "white",
            "has_debris": False,
            "is_spacia": False,
            "spy_href": "indexInternal.es?action=internalFleet&mission=spio&gal=3&sun=120&pla=5",
        },
    ]
    cfg = StrategyConfig(planner_mode="ai_planner", max_planets=1, allow_fleetsave=True)
    spies = [
        PlannedAction(
            priority="P2",
            kind="SPY",
            planet_id=20001,
            planet_coords="03:120:07",
            target_id=10,
            target_level=1,
            target_name=f"03:120:0{pos}",
            reason=f"spy {pos}",
            executable_now=True,
        )
        for pos in (3, 4, 5)
    ]

    with E2ETestHarness(server=srv, clock=clock, config=cfg) as h:
        real_cli = GameApiClient(base_url=h.base_url, timeout=30.0, command_timeout=30.0, bot_summary=True)
        try:
            commands_seen: list[str] = []
            plan_ages_seen: list[object] = []
            spy_ages_seen: list[object] = []
            bot_ctrl_calls_during_tick = 0

            class _RealBridgeSpyProxy:
                def health(self) -> dict[str, object]:
                    return real_cli.health()

                def get_bot_control(self) -> dict[str, object]:
                    nonlocal bot_ctrl_calls_during_tick
                    bot_ctrl_calls_during_tick += 1
                    return real_cli.get_bot_control()

                def get_state(self, *, include_buildings: bool = True) -> GameState:
                    return real_cli.get_state(include_buildings=include_buildings)

                def send_command(self, payload: dict[str, object]) -> dict[str, object]:
                    cmd = str(payload.get("command") or "")
                    commands_seen.append(cmd)
                    if cmd == "plan":
                        real_plan = real_cli.send_command({"command": "plan", "refresh": False})
                        assert "seconds_since_last_valid_home_observation" in real_plan
                        assert real_plan["enemy_spy_watch_active"] is True
                        plan_ages_seen.append(real_plan["seconds_since_last_valid_home_observation"])
                        done = commands_seen.count("spy")
                        rem = (
                            [asdict(act) for act in spies[done:]]
                            if done < len(spies)
                            else [
                                asdict(
                                    PlannedAction(
                                        priority="P2",
                                        kind="SPY",
                                        planet_id=20001,
                                        planet_coords="03:120:07",
                                        target_name="03:120:09",
                                        reason="done",
                                        executable_now=False,
                                    )
                                )
                            ]
                        )
                        return {**real_plan, "effective_planner_mode": "ai_planner", "actions": rem}
                    if cmd == "spy":
                        # Two real spies of 140s each cross the 150s spy-watch threshold without updating home obs.
                        clock.advance(140.0)
                    res = real_cli.send_command(payload)
                    if cmd == "spy":
                        assert res["executed"] is True
                        assert res["next_action"] is None
                        assert "notifications" not in res
                        assert "seconds_since_last_valid_home_observation" in res
                        assert res["enemy_spy_watch_active"] is True
                        spy_ages_seen.append(res["seconds_since_last_valid_home_observation"])
                    return res

                def close(self) -> None:
                    real_cli.close()

            proxy = _RealBridgeSpyProxy()
            # Trigger initial state read so valid home observation + spy watch start at age 0s.
            st_init = proxy.get_state(include_buildings=False)
            assert st_init.universe_id == 313
            bc_before = real_cli.get_bot_control()
            assert bc_before["enemy_spy_watch_active"] is True
            assert float(bc_before["seconds_since_last_valid_home_observation"]) <= 5.0
            cfg_resp = real_cli.send_command({"command": "config"})
            assert "seconds_since_last_valid_home_observation" not in cfg_resp

            views_before = len(srv.page_view_log)
            run_commander_tick(
                proxy, live=True, max_actions=3, config=cfg, include_buildings=False, enemy_spy_watch_active=True
            )

            assert bot_ctrl_calls_during_tick >= 1
            assert commands_seen.count("spy") == 3
            assert commands_seen.count("home_check") == 1
            assert commands_seen[:4] == ["plan", "spy", "spy", "home_check"]
            assert any(isinstance(a, (int, float)) and float(a) >= 275.0 for a in spy_ages_seen)
            home_views = [v for v in srv.page_view_log[views_before:] if v["action"] == "internalHome"]
            assert len(home_views) == 1
            bc_after = real_cli.get_bot_control()
            # home_check reset age to 0 right before Spy #3; Spy #3 then added 140s without refreshing home obs.
            assert 135.0 <= float(bc_after["seconds_since_last_valid_home_observation"]) < 150.0
        finally:
            real_cli.close()


@pytest.mark.usefixtures("pg_dsn")
def test_slim_bot_summary_responses_and_dirty_home_check_preserve_home_obs_truth() -> None:
    clock = FakeClock(1_700_000_000.0)
    srv = _e2e_server(clock)
    srv.planets[20001]["buildings"] = {**srv.planets[20001]["buildings"], "b10": 5}
    srv.planets[20001]["ships"] = {"s3": 12, "s10": 10, "s16": 2}
    srv.enemy_fadata_rows = [
        '{"id": 123, "t": 120, "a": "SPY", "start": "[01:200:01] Raider", "dest": "[03:120:07] Hub"}'
    ]
    srv.galaxy_systems[(3, 120)] = [
        {
            "position": 3,
            "name": "TargetA",
            "owner": "RivalA",
            "status_color": "white",
            "has_debris": False,
            "is_spacia": False,
            "spy_href": "indexInternal.es?action=internalFleet&mission=spio&gal=3&sun=120&pla=3",
        },
        {
            "position": 4,
            "name": "TargetB",
            "owner": "RivalB",
            "status_color": "white",
            "has_debris": False,
            "is_spacia": False,
            "spy_href": "indexInternal.es?action=internalFleet&mission=spio&gal=3&sun=120&pla=4",
        },
    ]
    cfg = StrategyConfig(planner_mode="priority", max_planets=1, allow_fleetsave=True, allow_colonize=True)
    with E2ETestHarness(server=srv, clock=clock, config=cfg) as h:
        assert h.bridge is not None
        slim = GameApiClient(base_url=h.base_url, timeout=30.0, command_timeout=30.0, bot_summary=True)
        try:
            slim.get_state(include_buildings=False)
            h.bridge.publish_snapshot()
            snap_before = h.bridge.ctx.snapshot_publisher.current()

            # 1. Slim dry-run response carries server home-obs age & enemy spy watch.
            clock.advance(45.0)
            dry_res = slim.send_command({"command": "spy", "target_coords": "03:120:03", "dry_run": True})
            assert dry_res["dry_run"] is True and dry_res["executed"] is False
            assert dry_res["next_action"] is None and "notifications" not in dry_res
            assert dry_res["enemy_spy_watch_active"] is True
            assert dry_res["seconds_since_last_valid_home_observation"] == pytest.approx(45.0, abs=5.0)

            # 2. Slim executed response (and direct PreSanitizedJsonDict fast-path) carries exact age.
            clock.advance(30.0)
            exec_res = slim.send_command({"command": "spy", "target_coords": "03:120:03", "dry_run": False})
            assert exec_res["executed"] is True
            assert exec_res["next_action"] is None and "notifications" not in exec_res
            assert exec_res["enemy_spy_watch_active"] is True
            assert exec_res["seconds_since_last_valid_home_observation"] == pytest.approx(75.0, abs=5.0)

            direct_pre = h.bridge.handle_command({"command": "spy", "target_coords": "03:120:04", "dry_run": True})
            assert isinstance(direct_pre, PreSanitizedJsonDict)
            assert direct_pre["enemy_spy_watch_active"] is True
            assert float(direct_pre["seconds_since_last_valid_home_observation"]) == pytest.approx(75.0, abs=5.0)

            # 3. Slim aborted responses (early handler abort & preflight abort) carry exact age & spy watch.
            handler_abort = slim.send_command({"command": "spy", "target_coords": "03:120:07", "dry_run": False})
            assert handler_abort["executed"] is False
            assert handler_abort["enemy_spy_watch_active"] is True
            assert handler_abort["seconds_since_last_valid_home_observation"] == pytest.approx(75.0, abs=5.0)

            preflight_abort = slim.send_command(
                {"command": "colonize", "planet_id": 20001, "target_coords": "03:120:06", "dry_run": False}
            )
            assert preflight_abort["executed"] is False
            assert "Colony ship" in str(preflight_abort["message"])
            assert preflight_abort["enemy_spy_watch_active"] is True
            assert preflight_abort["seconds_since_last_valid_home_observation"] == pytest.approx(75.0, abs=5.0)

            # 4. Slim/cached `plan` response carries exact age & spy watch.
            plan_res = slim.send_command({"command": "plan", "refresh": False})
            assert plan_res["enemy_spy_watch_active"] is True
            assert plan_res["seconds_since_last_valid_home_observation"] == pytest.approx(75.0, abs=5.0)

            # 5. `home_check` marks dashboard dirty instead of rebuilding synchronously, and still resets age to 0.
            clock.advance(85.0)
            stats_before = h.bridge.get_snapshot_rebuild_stats()
            with patch.object(h.bridge.views, "publish_snapshot", wraps=h.bridge.views.publish_snapshot) as pub_spy:
                hc_res = slim.send_command({"command": "home_check"})
            assert pub_spy.call_count == 0
            assert h.bridge.ctx.snapshot_dirty is True
            assert h.bridge.ctx.snapshot_publisher.current() is snap_before
            stats_after = h.bridge.get_snapshot_rebuild_stats()
            assert int(stats_after["dirty_seq"]) > int(stats_before["dirty_seq"])  # type: ignore[arg-type]
            assert hc_res["enemy_spy_watch_active"] is True
            assert hc_res["seconds_since_last_valid_home_observation"] == pytest.approx(0.0, abs=5.0)

            plan_after = slim.send_command({"command": "plan", "refresh": False})
            assert plan_after["seconds_since_last_valid_home_observation"] == pytest.approx(0.0, abs=5.0)
        finally:
            slim.close()
