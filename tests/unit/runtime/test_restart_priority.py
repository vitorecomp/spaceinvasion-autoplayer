"""Hermetic tests for scheduled restart priority hold, dry-run/live parity, busy status, and 12:55-13:36 replay."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
import threading
import time
from typing import Any

import pytest
import requests

from backend.core.browser_restart import (
    BROWSER_RESTART_MIN_COOLDOWN_SECONDS,
    RESULT_FAILED,
    RESULT_RELAUNCHED_OLD_ENTRYPOINT,
    RESULT_RESTARTED,
    fresh_login_flag_path,
)
from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, FleetAlert, GameState, PlanetState, PlannedAction, QueueJob, Resources
from backend.core.restart_priority import (
    BROWSER_RESTART_HOLD_COOLDOWN_SECONDS,
    BROWSER_RESTART_HOLD_MAX_SECONDS,
    is_restart_hold_error_message,
    is_restart_hold_exempt_action,
    is_restart_hold_exempt_command,
    planet_has_docked_starbase_for_save,
)
from backend.runtime.api.http_server import create_api_server
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._boot_probation import stamp_api_boot_ts
from backend.runtime.bridge._sweep_need import check_auto_sweep_blocked_locked
from backend.runtime.bridge.browser_restart import build_browser_restart_status, execute_browser_restart
from backend.runtime.commander import CommanderOptions, run_commander_loop, run_commander_tick
from backend.runtime.commander_client import GameApiClient
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.browser import BrowserLoginResult
from backend.session.limiter import PageViewLimiter


def _make_planet(pid: int, coords: str, *, s16: int = 0) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"P{pid}",
        coords=coords,
        planet_type="normal",
        resources=Resources(25_000, 25_000, 25_000, 25_000),
        energy=EnergyBalance(800, 300),
        temperature=15,
        fields_used=50,
        fields_max=250,
        storage=Resources(200_000, 200_000, 200_000, 200_000),
        ships={"s16": s16} if s16 > 0 else {},
    )


def _make_state(
    *,
    now_ts: float,
    alerts: tuple[FleetAlert, ...] = (),
    queues: tuple[QueueJob, ...] = (),
    s16_p1: int = 0,
) -> GameState:
    return GameState(
        universe_id=31,
        user_id=999,
        nickname="tester",
        active_planet_id=101,
        planets=(_make_planet(101, "02:380:01", s16=s16_p1), _make_planet(102, "02:380:02")),
        fleet_alerts=alerts,
        active_queues=queues,
        timestamp=now_ts,
    )


def _make_fake_cdp_client(*, state_now: float, ws_holder: list[str], s16_p1: int = 0) -> Any:
    class _FakeClient:
        driver = type("_Driver", (), {"current_url": "https://uni31.spaceinvasion.bitmeup.com/indexInternal.es"})()

        def close_browser_via_cdp(self) -> bool:
            ws_holder[0] = "ws://restarted"
            return True

        def ensure_in_game(self, **_kw: object) -> None:
            return None

        def read_planets_overview(self, **_kw: object) -> GameState:
            return _make_state(now_ts=state_now, s16_p1=s16_p1)

        def read_full_snapshot(self, **_kw: object) -> GameState:
            return _make_state(now_ts=state_now, s16_p1=s16_p1)

        def switch_planet(self, *_a: object, **_kw: object) -> bool:
            return True

        def close(self) -> None:
            return None

    return _FakeClient()


def _seed_overdue_bridge(
    pg_dsn: str,
    tmp_path: Path,
    *,
    now_ts: float,
    ws_holder: list[str],
    ensure_exc: BaseException | None = None,
    s16_p1: int = 0,
) -> GameApiBridge:
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def _factory(_port: int) -> Generator[Any, None, None]:
        yield _make_fake_cdp_client(state_now=now_ts, ws_holder=ws_holder, s16_p1=s16_p1)

    def _ensure() -> None:
        if ensure_exc is not None:
            raise ensure_exc

    bridge = GameApiBridge(
        debug_port=0,
        db_path=pg_dsn,
        db_backend="postgres",
        sessions_dir=sessions_dir,
        client_factory=_factory,
        ensure_session_fn=_ensure,
        page_limiter=PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=2000),
    )
    stamp_api_boot_ts(bridge.ctx, now_ts=now_ts - 1800.0, overwrite=True)
    bridge.ctx.browser_restart.boot_ts = now_ts - (10 * 3600.0 + 42 * 60.0 + 6.0)
    bridge.ctx.browser_restart.timer_anchor_ts = bridge.ctx.browser_restart.boot_ts
    bridge.ctx.browser_restart.last_restart_ts = bridge.ctx.browser_restart.boot_ts
    bridge.ctx.browser_restart.last_attempt_ts = 0.0
    bridge.ctx.browser_restart.priority_hold_active = False
    bridge.ctx.browser_restart.priority_hold_since_ts = 0.0
    bridge.ctx.browser_restart.priority_hold_cooldown_until_ts = 0.0
    bridge.ctx.bot_control.pop("captcha_blocked", None)
    bridge.ctx.bot_control.pop("login_blocked", None)
    bridge.ctx.last_state = _make_state(now_ts=now_ts - 180.0, s16_p1=0)
    bridge.ctx.is_browser_port_open = lambda: True  # type: ignore[method-assign]
    return bridge


def _assert_parity_combo(
    bridge: GameApiBridge,
    ws_holder: list[str],
    now: float,
    combo: tuple[str, bool, bool, bool, bool, bool, bool, bool],
) -> None:
    reason, ignore_boot, boot_prob, boot_recent, paused, quiet, save_defer, due = combo
    stamp_api_boot_ts(bridge.ctx, now_ts=(now - 30.0) if boot_prob else (now - 1800.0), overwrite=True)
    bridge.ctx.browser_restart.boot_ts = (
        (now - 30.0) if boot_recent else (now - BROWSER_RESTART_MIN_COOLDOWN_SECONDS - 600.0)
    )
    bridge.ctx.browser_restart.timer_anchor_ts = (now - 9 * 3600.0) if due else (now - 3600.0)
    bridge.ctx.browser_restart.last_attempt_ts = 0.0
    bridge.ctx.browser_restart.last_restart_ts = bridge.ctx.browser_restart.timer_anchor_ts
    bridge.ctx.browser_restart.last_result = ""
    bridge.ctx.browser_restart.last_standing_save_launch_ts = 0.0 if save_defer else (now - 60.0)
    bridge.ctx.last_state = _make_state(now_ts=now - 60.0, s16_p1=(4 if save_defer else 0))
    bridge.ctx.bot_control["paused"] = paused
    bridge.ctx.strategy_config = StrategyConfig(
        browser_restart_interval_hours=8,
        browser_restart_in_quiet_hours=not quiet,
        operator_quiet_hours_utc="00:00-23:59" if quiet else "",
    )
    ws_holder[0] = "ws://initial"
    dry = execute_browser_restart(
        bridge.ctx,
        bridge.state_cache,
        bridge.lifecycle,
        reason=reason,
        dry_run=True,
        ignore_boot_cooldown=ignore_boot,
        now_ts=now,
    )
    live = execute_browser_restart(
        bridge.ctx,
        bridge.state_cache,
        bridge.lifecycle,
        reason=reason,
        dry_run=False,
        ignore_boot_cooldown=ignore_boot,
        wait_timeout_s=5.0,
        poll_s=0.01,
        sleep_fn=lambda _s: None,
        version_fn=lambda _p, _h: {"webSocketDebuggerUrl": ws_holder[0]},
        publish_fn=bridge.publish_snapshot,
        now_ts=now,
    )
    assert bool(dry["eligible"]) is (len(list(dry["blockers"])) == 0), combo  # type: ignore[arg-type]
    assert bool(dry["eligible"]) is bool(live["started"]), combo
    if live["started"]:
        assert live["result"] in (RESULT_RESTARTED, RESULT_RELAUNCHED_OLD_ENTRYPOINT), combo
    if reason != "scheduled" and ignore_boot and not paused:
        assert dry["eligible"] is True, combo
    if reason == "scheduled" and ignore_boot and (boot_prob or boot_recent):
        assert dry["eligible"] is False, combo


def test_restart_dry_run_vs_live_parity_matrix(pg_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`dry_run=True` eligibility and empty blockers match `dry_run=False` across all condition combinations."""
    now = time.time()
    ws_holder = ["ws://initial"]
    monkeypatch.setattr(
        "backend.runtime.bridge.browser_restart.read_cdp_version_info",
        lambda *_a, **_kw: {"webSocketDebuggerUrl": ws_holder[0]},
    )
    bridge = _seed_overdue_bridge(pg_dsn, tmp_path, now_ts=now, ws_holder=ws_holder)
    try:
        for reason in ("manual", "operator_check", "scheduled"):
            for ignore_boot in (False, True):
                for boot_prob in (False, True):
                    for boot_recent in (False, True):
                        for paused in (False, True):
                            for quiet in (False, True):
                                for save_defer in (False, True):
                                    for due in (False, True):
                                        if save_defer and not due:
                                            continue
                                        _assert_parity_combo(
                                            bridge,
                                            ws_holder,
                                            now,
                                            (
                                                reason,
                                                ignore_boot,
                                                boot_prob,
                                                boot_recent,
                                                paused,
                                                quiet,
                                                save_defer,
                                                due,
                                            ),
                                        )
    finally:
        bridge.close()


def test_bot_status_health_and_dashboard_report_busy_for_inflight_waiters(pg_dsn: str, tmp_path: Path) -> None:
    """Queued waiters (`inflight_browser_waiters > 0`) surface `busy=True` even before `ctx.lock` is acquired."""
    now = time.time()
    bridge = _seed_overdue_bridge(pg_dsn, tmp_path, now_ts=now, ws_holder=["ws://1"])
    try:
        bridge.views.publish_snapshot(record_cooldown=False)
        assert bridge.get_bot_control().get("busy") is not True
        bridge.ctx.inflight_browser_waiters = 1
        bc_busy = bridge.get_bot_control()
        health_busy = bridge.health()
        dash_busy = bridge.dashboard(refresh=False)
        assert bc_busy["busy"] is True
        assert health_busy["busy"] is True
        assert dash_busy["busy"] is True
        assert bc_busy["browser_restart"]["scheduled_gap_eligible"] is True
        assert bc_busy["browser_restart"]["priority_hold_active"] is True
        assert bridge.dashboard(refresh=True)["restart_hold_deferred_refresh"] is True
    finally:
        bridge.ctx.inflight_browser_waiters = 0
        bridge.close()


def test_priority_hold_http_409_exemptions_and_bounded_timeout(pg_dsn: str, tmp_path: Path) -> None:
    """Priority hold rejects non-P0 HTTP work with 409, exempts P0/recall/docked save, and respects 120s timeout."""
    now = time.time()
    bridge = _seed_overdue_bridge(pg_dsn, tmp_path, now_ts=now, ws_holder=["ws://1"], s16_p1=4)
    outbound_save = QueueJob(
        category="fleet",
        name="Save -> 02:380:02",
        detail="3x s16",
        origin_coords="02:380:01",
        finish_ts=now + 14_400.0,
    )
    bridge.ctx.last_state = _make_state(now_ts=now, queues=(outbound_save,), s16_p1=4)
    bridge.ctx.browser_restart.last_standing_save_launch_ts = now - 60.0
    bridge.ctx.strategy_config = StrategyConfig(starbase_save_min_docked=2)
    server = create_api_server(bridge, host="127.0.0.1", port=0)
    port = int(server.server_address[1])
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()
    try:
        assert bridge.get_bot_control()["browser_restart"]["priority_hold_active"] is False
        bridge.ctx.inflight_browser_waiters = 1
        bc = bridge.get_bot_control()
        assert bc["browser_restart"]["priority_hold_active"] is True
        bridge.ctx.inflight_browser_waiters = 0
        assert bridge.get_bot_control()["browser_restart"]["priority_hold_active"] is True

        for payload in (
            {"command": "build", "planet_id": 101, "building_id": 1, "dry_run": True},
            {"command": "attack", "planet_id": 101, "target_coords": "02:380:09", "ships": {"s3": 1}, "dry_run": True},
            {"command": "galaxy_sweep", "action": "start", "mode": "home", "dry_run": False},
            {"command": "ai_planner_run", "refresh": True},
        ):
            r = requests.post(f"http://127.0.0.1:{port}/command", json=payload, timeout=5.0)
            assert r.status_code == 409
            body = r.json()
            assert body["ok"] is False
            assert body["restart_hold"] is True
            assert body["error_code"] == "browser_restart_hold"
            assert is_restart_hold_error_message(body["error"])

        for exempt_payload in (
            {"command": "plan", "refresh": False},
            {
                "command": "escape_flight",
                "planet_id": 101,
                "reason": "[Standing save] s16 flee",
                "dry_run": True,
                "refresh": False,
            },
            {
                "command": "escape_flight",
                "planet_id": 101,
                "reason": "[P0] emergency flee",
                "dry_run": True,
                "refresh": False,
            },
            {"command": "recall_fleet", "planet_id": 101, "dry_run": True, "refresh": False},
        ):
            r_ex = requests.post(f"http://127.0.0.1:{port}/command", json=exempt_payload, timeout=5.0)
            assert r_ex.status_code != 409, exempt_payload

        r_undocked = requests.post(
            f"http://127.0.0.1:{port}/command",
            json={"command": "escape_flight", "planet_id": 102, "reason": "[Standing save] s16 flee", "dry_run": True},
            timeout=5.0,
        )
        assert r_undocked.status_code == 409

        sweep_res = bridge.run_galaxy_sweep(mode="home", dry_run=False, automatic=True)
        assert sweep_res.get("preempted") is True

        assert is_restart_hold_exempt_command("recall_fleet", {"planet_id": 101}, bridge.ctx.last_state) is True
        save_act = PlannedAction(
            priority="P1",
            kind="ESCAPE_FLIGHT",
            planet_id=101,
            planet_coords="02:380:01",
            target_name="02:380:02",
            reason="[Standing save] docked s16 save",
            executable_now=True,
        )
        assert is_restart_hold_exempt_action(save_act, bridge.ctx.last_state, starbase_save_min_docked=2) is True
        assert planet_has_docked_starbase_for_save(bridge.ctx.last_state, 101, min_docked=2) is True
        assert planet_has_docked_starbase_for_save(bridge.ctx.last_state, 102, min_docked=2) is False

        base_t = now + 10.0
        assert build_browser_restart_status(bridge.ctx, now_ts=base_t)["priority_hold_active"] is True
        st_exp = build_browser_restart_status(bridge.ctx, now_ts=base_t + BROWSER_RESTART_HOLD_MAX_SECONDS + 1.0)
        assert st_exp["priority_hold_active"] is False
        bridge.ctx.inflight_browser_waiters = 1
        st_cd = build_browser_restart_status(
            bridge.ctx, now_ts=base_t + BROWSER_RESTART_HOLD_MAX_SECONDS + BROWSER_RESTART_HOLD_COOLDOWN_SECONDS + 2.0
        )
        assert st_cd["priority_hold_active"] is True
    finally:
        bridge.ctx.inflight_browser_waiters = 0
        server.shutdown()
        server.server_close()
        bridge.close()


def test_custom_reason_and_locked_sites_never_self_latch_or_mismatch(
    pg_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Custom command reasons agree with `blockers`, and locked sweep/AI checks never self-latch hold."""
    from backend.runtime.api.validation import ApiRequestError

    now = time.time()
    ws_holder = ["ws://initial"]
    monkeypatch.setattr(
        "backend.runtime.bridge.browser_restart.read_cdp_version_info",
        lambda *_a, **_kw: {"webSocketDebuggerUrl": ws_holder[0]},
    )
    bridge = _seed_overdue_bridge(pg_dsn, tmp_path, now_ts=now, ws_holder=ws_holder)
    try:
        # 1. Idle `evaluate_auto_sweep_blocked_locked`, `run_galaxy_sweep`, and `ai_planner_run(refresh=True)`
        #    all evaluate while holding `ctx.lock` and must never self-latch `priority_hold_active`.
        assert bridge.get_bot_control()["browser_restart"]["priority_hold_active"] is False
        with bridge.ctx.lock:
            blk, msg, _ = check_auto_sweep_blocked_locked(bridge.ctx, is_manual=False, now_ts=now)
        assert "restart" not in msg.lower(), (blk, msg)
        assert bridge.get_bot_control()["browser_restart"]["priority_hold_active"] is False

        sw_res = bridge.run_galaxy_sweep(mode="home", dry_run=False, automatic=True)
        assert "restart" not in str(sw_res.get("message") or "").lower(), sw_res
        assert bridge.get_bot_control()["browser_restart"]["priority_hold_active"] is False

        with pytest.raises(ApiRequestError, match="Config Optimization"):
            bridge.planner_jobs.start_ai_planner_job(sync=False, refresh=True, auto_run_config_if_missing=False)
        assert bridge.get_bot_control()["browser_restart"]["priority_hold_active"] is False
        assert bridge.handle_command({"command": "build", "planet_id": 101, "building_id": 1, "dry_run": True})["ok"]

        # 2. Custom non-"scheduled" command reasons (`reason="operator_check"`, `for_command=True`) align
        #    `manual_eligible` and empty `blockers` with `dry_run=False`, while `for_command=False` reports probation.
        stamp_api_boot_ts(bridge.ctx, now_ts=now - 30.0, overwrite=True)
        bridge.ctx.browser_restart.boot_ts = now - 30.0
        st_passive = build_browser_restart_status(
            bridge.ctx, reason="operator_check", ignore_boot_cooldown=True, for_command=False, now_ts=now
        )
        assert st_passive["blockers"]
        st_cmd = build_browser_restart_status(
            bridge.ctx, reason="operator_check", ignore_boot_cooldown=True, for_command=True, now_ts=now
        )
        assert st_cmd["manual_eligible"] is True
        assert st_cmd["blockers"] == []
        dry_custom = execute_browser_restart(
            bridge.ctx,
            bridge.state_cache,
            bridge.lifecycle,
            reason="operator_check",
            dry_run=True,
            ignore_boot_cooldown=True,
            now_ts=now,
        )
        live_custom = execute_browser_restart(
            bridge.ctx,
            bridge.state_cache,
            bridge.lifecycle,
            reason="operator_check",
            dry_run=False,
            ignore_boot_cooldown=True,
            wait_timeout_s=5.0,
            poll_s=0.01,
            sleep_fn=lambda _s: None,
            version_fn=lambda _p, _h: {"webSocketDebuggerUrl": ws_holder[0]},
            publish_fn=bridge.publish_snapshot,
            now_ts=now,
        )
        assert dry_custom["eligible"] is True
        assert dry_custom["blockers"] == []
        assert live_custom["started"] is True
    finally:
        bridge.close()


def test_replay_1255_1336_utc_scheduled_restart_runs_at_next_gap_within_two_minutes(
    pg_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deterministic PG `2026-11-30 12:55-13:36 UTC` replay: hold defers until `13:22:44`, then restarts <= 120s."""
    # Exact PG event epochs (seconds relative to 2026-11-30 13:22:44Z = 1796044964.0,
    # when standing save + hostile gates cleared and `browser command running or queued (1)` became sole blocker):
    # - 12:57:53.56Z (-1490.44s): returning `109 Imperial starbase` save (finish <= 1200s window)
    # - 13:14:56.95Z (-467.05s): `hostile_alert_detected` (`woody2.0` -> 02:380:06, arrival +963.76s)
    # - 13:17:19.41Z (-324.59s): `hostile_alert_resolved` (recalled)
    # - 13:18:50.95Z (-233.05s): docked standing `109 Imperial starbase` save relaunch (`65.2s` hold)
    # - 13:22:23.08Z -> 13:22:44Z -> +75.3s: live `attack` holds browser_lock as sole remaining blocker.
    t_132244 = 1_796_044_964.0
    now = time.time()
    ws_holder = ["ws://before"]
    monkeypatch.setattr(
        "backend.runtime.bridge.browser_restart.read_cdp_version_info",
        lambda *_a, **_kw: {"webSocketDebuggerUrl": ws_holder[0]},
    )
    bridge = _seed_overdue_bridge(pg_dsn, tmp_path, now_ts=now, ws_holder=ws_holder)
    bridge.ctx.strategy_config = StrategyConfig(
        browser_restart_interval_hours=4,
        browser_restart_in_quiet_hours=True,
        browser_fresh_login_on_restart=True,
        allow_fleetsave=True,
        starbase_standing_save_enabled=True,
    )
    server = create_api_server(bridge, host="127.0.0.1", port=0)
    port = int(server.server_address[1])
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    sim_elapsed_s = [0.0]
    sleeps: list[float] = []
    inflight_done = threading.Event()
    client = GameApiClient(f"http://127.0.0.1:{port}", timeout=5.0, command_timeout=10.0)
    try:
        # Phase 1a (12:57:53Z): returning 109 starbase save within 20m -> not gap-eligible, non-P0 allowed.
        t_ret = now - (t_132244 - 1_796_043_473.560)
        ret_save = QueueJob(
            category="fleet",
            name="Escape flight ↩ [02:379:04]",
            detail="Returning · 109 Imperial starbase",
            origin_coords="02:380:12",
            finish_ts=t_ret + 1_100.0,
        )
        bridge.ctx.last_state = _make_state(now_ts=t_ret, queues=(ret_save,))
        st_ret = build_browser_restart_status(bridge.ctx, now_ts=t_ret)
        assert st_ret["scheduled_gap_eligible"] is False
        assert st_ret["priority_hold_active"] is False

        # Phase 1b (13:14:56.95Z): hostile alert on 02:380:06 -> not gap-eligible; resolved at 13:17:19.41Z.
        t_host = now - (t_132244 - 1_796_044_496.952)
        hostile_alert = FleetAlert(
            hostile=True,
            mission="ATTACK",
            summary="Hostile attack detected -> [02:380:06] by woody2.0",
            target_coords="02:380:06",
            arrival_ts=t_host + 963.757,
        )
        bridge.ctx.last_state = _make_state(now_ts=t_host, alerts=(hostile_alert,))
        assert build_browser_restart_status(bridge.ctx, now_ts=t_host)["scheduled_gap_eligible"] is False

        # Phase 1c (13:18:50.95Z -> 13:19:15Z): outbound 109 starbase save launched; still in relaunch/post-launch.
        outbound_save = QueueJob(
            category="fleet",
            name="Escape flight -> [02:378:04]",
            detail="Outbound · 109 Imperial starbase",
            origin_coords="02:380:12",
            finish_ts=now + (1_796_057_867.125 - t_132244),
        )
        bridge.ctx.browser_restart.last_standing_save_launch_ts = now - (t_132244 - 1_796_044_730.954)
        bridge.ctx.last_state = _make_state(now_ts=now, queues=(outbound_save,))

        # Phase 2 (13:22:44Z -> now): safety/save gates are clear and ONLY live `attack` (75.3s hold)
        # blocks restart. Verify priority hold rejects queued `transport` (409), exempts `recall_fleet`
        # (13:24:14-style), and Commander restarts in <= 120s (`<= 76s`) once `attack` releases the gap.
        bridge.ctx.lock.acquire()
        bridge.ctx.inflight_browser_waiters = 1
        assert build_browser_restart_status(bridge.ctx, now_ts=now)["scheduled_gap_eligible"] is True

        contending_status: list[int] = []
        exempt_status: list[int] = []

        def _release_inflight_when_held() -> None:
            deadline = time.monotonic() + 5.0
            while not sleeps and time.monotonic() < deadline:
                time.sleep(0.01)
            r_blk = requests.post(
                f"http://127.0.0.1:{port}/command",
                json={"command": "transport", "planet_id": 101, "target_coords": "02:380:02", "dry_run": True},
                timeout=5.0,
            )
            contending_status.append(r_blk.status_code)

            def _send_exempt_recall() -> None:
                r_rec = requests.post(
                    f"http://127.0.0.1:{port}/command",
                    json={
                        "command": "recall_fleet",
                        "planet_id": 101,
                        "flight_id": "119494001",
                        "dry_run": True,
                        "refresh": False,
                    },
                    timeout=5.0,
                )
                exempt_status.append(r_rec.status_code)

            rec_th = threading.Thread(target=_send_exempt_recall, daemon=True)
            rec_th.start()
            time.sleep(0.02)
            sim_elapsed_s[0] += 75.3
            bridge.ctx.inflight_browser_waiters = 0
            bridge.ctx.lock.release()
            rec_th.join(timeout=5.0)
            inflight_done.set()

        threading.Thread(target=_release_inflight_when_held, daemon=True).start()

        def _sim_sleep(s: float) -> None:
            sleeps.append(float(s))
            sim_elapsed_s[0] += float(s)
            if not inflight_done.is_set():
                inflight_done.wait(timeout=5.0)

        rc = run_commander_loop(
            CommanderOptions(live=True, loop=True, max_ticks=3, interval=60.0),
            api=client,
            config_loader=lambda _p: StrategyConfig(browser_restart_interval_hours=4),
            jitter_fn=lambda lo, _hi: lo,
            sleep_fn=_sim_sleep,
            monotonic_fn=lambda: sim_elapsed_s[0],
        )
        assert rc == 0
        assert contending_status == [409]
        assert exempt_status and exempt_status[0] != 409
        assert any(s <= 2.0 for s in sleeps[:2])
        assert sim_elapsed_s[0] <= 120.0
        wait_dl = time.monotonic() + 5.0
        while bridge.ctx.browser_restart.in_progress and time.monotonic() < wait_dl:
            time.sleep(0.02)
        assert bridge.ctx.browser_restart.last_result in (RESULT_RESTARTED, RESULT_RELAUNCHED_OLD_ENTRYPOINT)
        assert bridge.ctx.lock.locked() is False
    finally:
        if bridge.ctx.lock.locked():
            bridge.ctx.lock.release()
        bridge.ctx.inflight_browser_waiters = 0
        client.close()
        server.shutdown()
        server.server_close()
        bridge.close()


def test_commander_mid_batch_yields_on_priority_hold() -> None:
    """Mid-batch Commander loop stops before non-exempt `BUILD` when `/bot_status` signals priority hold."""
    now = time.time()
    st = _make_state(now_ts=now, s16_p1=0)
    sent_cmds: list[str] = []

    class _HoldBatchApi:
        def get_bot_control(self) -> dict[str, object]:
            return {
                "ok": True,
                "paused": False,
                "captcha_blocked": False,
                "login_blocked": False,
                "browser_restart_in_progress": False,
                "browser_restart": {"enabled": True, "priority_hold_active": True, "scheduled_due": True},
            }

        def get_state(self, *, include_buildings: bool = True) -> GameState:
            _ = include_buildings
            return st

        def send_command(self, payload: dict[str, object]) -> dict[str, object]:
            sent_cmds.append(str(payload.get("command") or ""))
            return {"ok": True, "executed": True}

        def close(self) -> None:
            return None

    stops: list[str] = []
    run_commander_tick(_HoldBatchApi(), live=True, max_actions=5, config=StrategyConfig(), on_control_stop=stops.append)
    assert "restart_hold" in stops
    assert "build" not in sent_cmds


def test_restart_speedup_single_bot_control_publish_and_auth_stops_intact(
    pg_dsn: str,
    pg_harness: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sync restart avoids duplicate `publish_snapshot` rebuilds while preserving CAPTCHA/2FA stops."""
    now = time.time()
    ws_holder = ["ws://1"]
    monkeypatch.setattr(
        "backend.runtime.bridge.browser_restart.read_cdp_version_info",
        lambda *_a, **_kw: {"webSocketDebuggerUrl": ws_holder[0]},
    )
    bridge = _seed_overdue_bridge(pg_dsn, tmp_path, now_ts=now, ws_holder=ws_holder)
    snap_calls: list[str] = []
    bc_calls: list[str] = []
    orig_snap = bridge.views.publish_snapshot
    orig_bc = bridge.views.publish_bot_control_snapshot
    monkeypatch.setattr(bridge.views, "publish_snapshot", lambda **kw: (snap_calls.append("snap"), orig_snap(**kw))[1])
    monkeypatch.setattr(bridge.views, "publish_bot_control_snapshot", lambda: (bc_calls.append("bc"), orig_bc())[1])
    try:
        res = bridge.handle_command(
            {"command": "restart_browser", "dry_run": False, "background": False, "reason": "manual"}
        )
        assert res["started"] is True
        assert res["result"] in (RESULT_RESTARTED, RESULT_RELAUNCHED_OLD_ENTRYPOINT)
        assert bc_calls == ["bc"]
        assert snap_calls == ["snap"]
    finally:
        bridge.close()

    for exc, bc_flag in (
        (SpaceInvasionAuthError("2FA verification code missing"), "login_blocked"),
        (AntiBotChallengeError("Turnstile verification active"), "captcha_blocked"),
    ):
        ws_gate = ["ws://before"]
        gate_dsn = pg_harness.create_database(prefix=bc_flag, from_template=True)
        br_gate = _seed_overdue_bridge(gate_dsn, tmp_path / bc_flag, now_ts=now, ws_holder=ws_gate, ensure_exc=exc)
        try:
            gate_res = execute_browser_restart(
                br_gate.ctx,
                br_gate.state_cache,
                br_gate.lifecycle,
                reason="scheduled",
                dry_run=False,
                wait_timeout_s=5.0,
                poll_s=0.01,
                sleep_fn=lambda _s: None,
                version_fn=lambda _p, _h: {"webSocketDebuggerUrl": ws_gate[0]},
                publish_fn=br_gate.publish_snapshot,
                now_ts=now,
            )
            assert gate_res["result"] == RESULT_FAILED
            assert br_gate.ctx.bot_control.get(bc_flag) is True
            assert br_gate.ctx.lock.locked() is False
        finally:
            br_gate.close()


def test_cold_container_fresh_login_resets_timer_while_in_session_relogin_preserves_anchor(
    pg_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cold container startup with verified fresh login resets `timer_anchor_ts`; same-boot relogins keep it."""
    import bin.game_api as game_api_cli

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    boot_id_path = sessions_dir / ".browser_container_boot_id_default"
    fresh_login_flag_path(sessions_dir, "default").write_text("1\n", encoding="utf-8")
    env_file = tmp_path / ".env"
    env_file.write_text(
        "SPACEINVASION_EMAIL=tester@example.com\nSPACEINVASION_PASSWORD=secret-pass\nSPACEINVASION_UNIVERSE=31\n",
        encoding="utf-8",
    )

    now = time.time()
    old_anchor = now - 6 * 3600.0
    boot_id_path.write_text("boot-old-1335\n", encoding="utf-8")
    seed_bridge = GameApiBridge(
        debug_port=19222,
        env_file=env_file,
        db_path=pg_dsn,
        db_backend="postgres",
        sessions_dir=sessions_dir,
        account="default",
        page_limiter=PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=1000),
    )
    try:
        seed_bridge.handle_command(
            {
                "command": "update_config",
                "config": {
                    "browser_restart_interval_hours": 4,
                    "browser_restart_in_quiet_hours": True,
                    "browser_fresh_login_on_restart": True,
                },
            }
        )
        seed_bridge.ctx.browser_restart.timer_anchor_ts = old_anchor
        seed_bridge.ctx.browser_restart.last_restart_ts = old_anchor
        seed_bridge.ctx.browser_restart.last_attempt_ts = old_anchor
        seed_bridge.ctx.browser_restart.last_login_ts = old_anchor
        seed_bridge.ctx.browser_restart.last_known_boot_id = "boot-old-1335"
        seed_bridge.lifecycle.persist_runtime_state()
    finally:
        seed_bridge.close()

    live: dict[str, Any] = {"in_game": False, "login_calls": 0}
    captured_status: list[dict[str, object]] = []

    class _StartupClient:
        def __init__(self) -> None:
            self.current_url = "https://uni31.spaceinvasion.bitmeup.com/indexGame.es?sid=coldtest1"

        def __enter__(self) -> _StartupClient:
            return self

        def __exit__(self, *_a: object) -> bool:
            return False

        def ensure_in_game(self, priority: str = "normal") -> None:
            _ = priority
            if not live["in_game"]:
                raise SpaceInvasionAuthError("On portal login form")

        def read_full_snapshot(self, **_kw: object) -> GameState:
            self.ensure_in_game()
            return _make_state(now_ts=time.time())

    def _fake_login(**_kw: object) -> BrowserLoginResult:
        live["login_calls"] += 1
        live["in_game"] = True
        return BrowserLoginResult(
            account_name="default",
            email="tester@example.com",
            final_url="https://uni31.spaceinvasion.bitmeup.com/indexGame.es?sid=coldtest1",
            page_title="SpaceInvasion",
            profile_dir=tmp_path / "profile",
            cookie_path=sessions_dir / "default.json",
            cookie_names=("si_sess",),
            already_logged_in=False,
            entered_universe="31",
            debug_address="127.0.0.1:19222",
        )

    class _FakeServer:
        def serve_forever(self) -> None:
            return None

        def server_close(self) -> None:
            return None

    def _capture_server(bridge_obj: GameApiBridge, **_kw: object) -> _FakeServer:
        captured_status.append(bridge_obj.get_bot_control())
        return _FakeServer()

    monkeypatch.setenv("SPACEINVASION_SESSIONS_DIR", str(sessions_dir))
    monkeypatch.setattr("backend.runtime.bridge._helpers.is_debug_port_open", lambda *_a, **_kw: True)
    monkeypatch.setattr("backend.runtime.bridge._helpers.GameBrowserClient.attach", lambda **_kw: _StartupClient())
    monkeypatch.setattr("backend.runtime.bridge._helpers.login_with_browser", _fake_login)
    monkeypatch.setattr(game_api_cli, "create_api_server", _capture_server)

    # 1. Cold browser container start + verified fresh login resets `timer_anchor_ts` -> not scheduled_due.
    boot_id_path.write_text("boot-cold-1916\n", encoding="utf-8")
    cold_t0 = time.time()
    rc1 = game_api_cli.main(
        [
            "--debug-host",
            "browser",
            "--debug-port",
            "19222",
            "--env-file",
            str(env_file),
            "--db-backend",
            "postgres",
            "--db-url",
            pg_dsn,
            "--account",
            "default",
            "--log-dir",
            str(tmp_path / "logs1"),
        ]
    )
    assert rc1 == 0
    assert live["login_calls"] == 1
    br_cold = captured_status[-1]["browser_restart"]
    assert isinstance(br_cold, dict)
    assert br_cold["last_login_ts"] >= cold_t0 - 1.0
    assert br_cold["timer_anchor_ts"] >= cold_t0 - 1.0
    assert br_cold["last_restart_ts"] == pytest.approx(old_anchor, abs=0.05)
    assert br_cold["scheduled_due"] is False
    assert br_cold["scheduled_ready"] is False
    assert br_cold["priority_hold_active"] is False

    # 2. Same container `boot_id`: startup re-login and in-session relogin update `last_login_ts` without resetting anchor.
    reopen = GameApiBridge(
        debug_port=19222,
        env_file=env_file,
        db_path=pg_dsn,
        db_backend="postgres",
        sessions_dir=sessions_dir,
        account="default",
        client_factory=lambda _p: _StartupClient(),  # type: ignore[arg-type]
        page_limiter=PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=1000),
    )
    due_anchor = time.time() - 6 * 3600.0
    try:
        assert reopen.ctx.browser_restart.timer_anchor_ts >= cold_t0 - 1.0
        assert reopen.ctx.browser_restart.last_known_boot_id == "boot-cold-1916"
        reopen.ctx.browser_restart.timer_anchor_ts = due_anchor
        reopen.ctx.browser_restart.last_restart_ts = due_anchor
        reopen.lifecycle.persist_runtime_state()
    finally:
        reopen.close()

    live["in_game"] = False
    rc2 = game_api_cli.main(
        [
            "--debug-host",
            "browser",
            "--debug-port",
            "19222",
            "--env-file",
            str(env_file),
            "--db-backend",
            "postgres",
            "--db-url",
            pg_dsn,
            "--account",
            "default",
            "--log-dir",
            str(tmp_path / "logs2"),
        ]
    )
    assert rc2 == 0
    assert live["login_calls"] == 2
    br_same_boot = captured_status[-1]["browser_restart"]
    assert isinstance(br_same_boot, dict)
    assert br_same_boot["timer_anchor_ts"] == pytest.approx(due_anchor, abs=0.05)
    assert br_same_boot["scheduled_due"] is True

    relogin_bridge = GameApiBridge(
        debug_port=19222,
        env_file=env_file,
        db_path=pg_dsn,
        db_backend="postgres",
        sessions_dir=sessions_dir,
        account="default",
        client_factory=lambda _p: _StartupClient(),  # type: ignore[arg-type]
        page_limiter=PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=1000),
    )
    try:
        live["in_game"] = False
        relogin_res = relogin_bridge.handle_command({"command": "ensure_session"})
        assert relogin_res["ok"] is True
        assert live["login_calls"] == 3
        assert relogin_bridge.ctx.browser_restart.timer_anchor_ts == pytest.approx(due_anchor, abs=0.05)
        assert relogin_bridge.get_bot_control()["browser_restart"]["scheduled_due"] is True
    finally:
        relogin_bridge.close()
