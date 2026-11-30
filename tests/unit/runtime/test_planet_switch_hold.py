"""Runtime tests for Case (b) `planet_switch_blocked` hold, hostile-watch continuity, and P0 bypasses."""

from __future__ import annotations

from dataclasses import replace
import logging
from pathlib import Path
import time
from unittest.mock import MagicMock

import pytest

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, FleetAlert, GameState, PlanetState, PlannedAction, Resources
from backend.core.planet_switch_hold import format_planet_switch_blocked_message, parse_planet_switch_hold_active
from backend.runtime.bridge.bridge import ModularGameApiBridge
from backend.runtime.commander import (
    CommanderOptions,
    LoopRuntimeState,
    parse_bot_control_snapshot,
    run_commander_loop,
)
from backend.runtime.commander.summary import should_stop_batch_for_control
from backend.session.client import GameBrowserClient, PageViewLimiter
from backend.session.executor import ExecutionResult


def _sample_state(*, active_pid: int = 12487, fleet_alerts: tuple[FleetAlert, ...] = ()) -> GameState:
    p_a = PlanetState(
        planet_id=12487,
        name="Alpha",
        coords="02:381:07",
        planet_type="normal",
        temperature=20,
        fields_used=50,
        fields_max=300,
        resources=Resources(100_000, 100_000, 100_000, 50_000),
        storage=Resources(2_000_000, 2_000_000, 2_000_000, 2_000_000),
        energy=EnergyBalance(produced=2000, used=500),
        buildings={"b1": 10},
        ships={"s3": 20},
    )
    p_b = PlanetState(
        planet_id=12472,
        name="Beta",
        coords="02:380:08",
        planet_type="normal",
        temperature=20,
        fields_used=50,
        fields_max=300,
        resources=Resources(100_000, 100_000, 100_000, 50_000),
        storage=Resources(2_000_000, 2_000_000, 2_000_000, 2_000_000),
        energy=EnergyBalance(produced=2000, used=500),
        buildings={"b1": 10},
        ships={"s3": 20},
    )
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="Tester",
        timestamp=1_796_000_000.0,
        planets=(p_a, p_b),
        active_planet_id=active_pid,
        fleet_alerts=fleet_alerts,
    )


def _make_bridge(tmp_path: Path, client_factory: object) -> ModularGameApiBridge:
    bridge = ModularGameApiBridge(
        log_dir=tmp_path,
        db_path=tmp_path / "hold_test.sqlite3",
        client_factory=client_factory,  # type: ignore[arg-type]
        ensure_session_fn=lambda: None,
        page_limiter=PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=60),
    )
    bridge.ctx.strategy_config = replace(
        bridge.ctx.strategy_config,
        allow_transport=True,
        allow_fleetsave=True,
    )
    bridge.ctx.last_state = _sample_state(active_pid=12487)
    bridge.ctx.active_planet_confirmed = True
    return bridge


def _make_client_factory() -> tuple[object, MagicMock]:
    class _CtxMgr:
        def __init__(self) -> None:
            self.client = MagicMock(spec=GameBrowserClient)
            self.client.last_home_daily_bonus_info = None
            self.client.last_home_daily_bonus_seen = None
            self.client.last_home_building_upgrades = None
            self.client.last_tutorial_escape_capture = None
            self.client.last_economy_stacking_reading = None
            self.client.last_snapshot_observed_active_planet = True
            self.client.last_snapshot_observed_home = True
            self.client.last_snapshot_buildings_fetched = True
            self.client.last_snapshot_research_fetched = True
            self.client.last_snapshot_shipyard_fetched = True
            self.client.read_full_snapshot.side_effect = lambda **_kw: _sample_state(active_pid=12487)

        def __enter__(self) -> MagicMock:
            return self.client

        def __exit__(self, *_args: object) -> None:
            return None

    mgr = _CtxMgr()
    return (lambda _port: mgr), mgr.client


def _trigger_switch_blocked_hold(
    bridge: ModularGameApiBridge,
    monkeypatch: pytest.MonkeyPatch,
    *,
    exec_calls: list[str] | None = None,
) -> dict[str, object]:
    calls = exec_calls if exec_calls is not None else []

    def _exec_step(_client: object, _state: object, action: PlannedAction, **_kw: object) -> ExecutionResult:
        calls.append(action.kind)
        if action.kind == "BUILD":
            return ExecutionResult(
                executed=False,
                dry_run=False,
                action=action,
                message="Aborted: active planet is 12487, not requested planet 12472.",
                observed_active_planet_id=12487,
                observed_active_planet_confirmed=True,
                details={
                    "planet_mismatch_case": "switch_failed",
                    "observed_active_planet_id": 12487,
                    "requested_planet_id": 12472,
                    "switch_attempts": 2,
                },
            )
        return ExecutionResult(
            executed=True,
            dry_run=False,
            action=action,
            message="Escape launched.",
            updated_state=_sample_state(active_pid=action.planet_id),
        )

    monkeypatch.setattr(bridge.ctx.live_executor, "execute_action", _exec_step)
    return bridge.handle_command(
        {
            "command": "build",
            "planet_id": 12472,
            "building_id": 1,
            "name": "Pig iron mine",
            "target_level": 11,
        }
    )


def test_case_b_switch_blocked_hold_lifecycle_and_resume_reset(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Case (b): ONE warning row with coords, preflight defer, DB persist, P0 exempt, expiry + resume reset."""
    now_ref = {"t": 1_796_001_000.0}
    monkeypatch.setattr("time.time", lambda: now_ref["t"])

    factory, fake_client = _make_client_factory()
    bridge = _make_bridge(tmp_path, factory)
    try:
        exec_calls: list[str] = []
        resp = _trigger_switch_blocked_hold(bridge, monkeypatch, exec_calls=exec_calls)
        assert resp["executed"] is False
        assert exec_calls == ["BUILD"]

        bc = bridge.get_bot_control()
        assert bc["planet_switch_blocked"] is True
        assert "operator_at_wheel" not in bc
        expected_msg = format_planet_switch_blocked_message("02:380:08", 1_796_001_300.0)
        assert bc["planet_switch_hold_message"] == expected_msg
        assert bc["planet_switch_hold"]["until_utc_hhmm"] == expected_msg.rsplit(" ", 1)[-1]

        items = list(bridge.lifecycle.get_notifications_summary_locked()["items"])
        assert len(items) == 1
        assert items[0]["severity"] == "warning"
        assert items[0]["category"] == "planet_switch_hold"
        assert items[0]["message"] == expected_msg

        # Subsequent non-P0 command during hold is deferred in preflight with ZERO executor/Chrome calls.
        resp_def = bridge.handle_command(
            {"command": "build", "planet_id": 12472, "building_id": 1, "name": "Pig iron mine", "target_level": 11}
        )
        assert resp_def["executed"] is False
        assert "Deferred:" in str(resp_def["message"])
        assert exec_calls == ["BUILD"]

        # Snapshot read during active hold does NOT open alien/merchant/toplist panels.
        bridge.state_cache.read_snapshot(fake_client)
        assert fake_client.open_alien_page.call_count == 0
        assert fake_client.navigate_menu.call_count == 0

        # Persisted hold survives bridge reload while unexpired.
        bridge2 = _make_bridge(tmp_path, factory)
        try:
            bridge2.lifecycle.hydrate_persisted_bridge_state()
            bc2 = bridge2.get_bot_control()
            assert bc2["planet_switch_blocked"] is True
            assert bc2["planet_switch_hold_message"] == expected_msg
        finally:
            bridge2.close()

        # Standing non-P0 escape stays held, while hostile P0 escape bypasses and hold does NOT extend.
        now_ref["t"] = 1_796_001_060.0
        resp_standing = bridge.handle_command(
            {
                "command": "escape_flight",
                "planet_id": 12472,
                "target_coords": "02:381:07",
                "pack_cargo": False,
                "reason": "Routine standing save",
            }
        )
        assert resp_standing["executed"] is False
        assert "Deferred:" in str(resp_standing["message"])

        bridge.ctx.last_state = _sample_state(
            active_pid=12487,
            fleet_alerts=(
                FleetAlert(
                    hostile=True,
                    mission="ATTACK",
                    summary="Attack incoming on [02:380:08]",
                    target_coords="02:380:08",
                    arrival_ts=now_ref["t"] + 120.0,
                ),
            ),
        )
        resp_p0 = bridge.handle_command(
            {
                "command": "escape_flight",
                "planet_id": 12472,
                "target_coords": "02:381:07",
                "pack_cargo": True,
                "reason": "Hostile attack escape!",
            }
        )
        assert resp_p0["executed"] is True, resp_p0.get("message")
        assert bridge.get_bot_control()["planet_switch_hold_until_ts"] == pytest.approx(1_796_001_300.0)

        # Operator pause -> resume clears hold cleanly.
        bridge.handle_command({"command": "bot_control", "paused": True})
        bridge.handle_command({"command": "bot_control", "paused": False})
        assert "planet_switch_hold" not in bridge.get_bot_control()

        # Re-enter hold and verify expiry + post-expiry renew records a second episode cleanly.
        now_ref["t"] = 1_796_001_400.0
        _trigger_switch_blocked_hold(bridge, monkeypatch, exec_calls=exec_calls)
        assert bridge.get_bot_control()["planet_switch_hold_until_ts"] == pytest.approx(1_796_001_700.0)
        assert len(bridge.lifecycle.get_notifications_summary_locked()["items"]) == 2
        now_ref["t"] = 1_796_001_701.0
        assert "planet_switch_hold" not in bridge.get_bot_control()
    finally:
        bridge.close()


def test_commander_respects_planet_switch_hold_with_p0_escape_exemption() -> None:
    """Commander skips `/state` & ticks during active hold unless `p0_escape_flight_ready` is True."""
    bc_held = {
        "paused": False,
        "captcha_blocked": False,
        "login_blocked": False,
        "p0_escape_flight_ready": False,
        "planet_switch_hold": {
            "active": True,
            "kind": "planet_switch_blocked",
            "remaining_seconds": 120.0,
            "until_utc_hhmm": "06:10",
            "message": "planet switch failed twice on [02:380:08]: holding until 06:10",
        },
    }
    snap_held = parse_bot_control_snapshot(bc_held, StrategyConfig(), run_loop=True, effective_live=True)
    assert snap_held.planet_switch_hold_active is True
    assert snap_held.planet_switch_hold_kind == "planet_switch_blocked"

    get_state_calls = 0

    class _FakeApi:
        def get_bot_control(self) -> dict[str, object]:
            return dict(bc_held)

        def get_state(self, *, include_buildings: bool = True) -> GameState:
            nonlocal get_state_calls
            get_state_calls += 1
            return _sample_state()

        def health(self) -> dict[str, object]:
            return {"ok": True}

        def send_command(self, payload: dict[str, object]) -> dict[str, object]:
            return {"ok": True, "executed": False, "command": payload.get("command")}

        def close(self) -> None:
            return None

    api = _FakeApi()
    rc = run_commander_loop(
        CommanderOptions(once=True, live=True),
        api=api,  # type: ignore[arg-type]
        logger=logging.getLogger("test_planet_switch_hold"),
        sleep_fn=lambda _s: None,
        monotonic_fn=lambda: 100.0,
    )
    assert rc == 0
    assert get_state_calls == 0

    p1_build = PlannedAction(
        priority="P1",
        kind="BUILD",
        planet_id=12487,
        planet_coords="02:381:07",
        target_id=1,
        target_name="Pig iron mine",
        reason="Upgrade",
        executable_now=True,
    )
    p0_escape = PlannedAction(
        priority="P0",
        kind="ESCAPE_FLIGHT",
        planet_id=12487,
        planet_coords="02:381:07",
        target_id=12472,
        target_name="Beta [02:380:08]",
        reason="Hostile attack!",
        executable_now=True,
    )
    assert should_stop_batch_for_control(api, live=True, stop_early=False, action=p1_build) is True
    assert should_stop_batch_for_control(api, live=True, stop_early=False, action=p0_escape) is False
    assert LoopRuntimeState().planet_switch_hold_logged is False


def test_commander_keeps_hostile_watch_home_check_running_during_hold() -> None:
    """Finding 1: deferring `/state` during hold keeps `home_check` running so new attacks trigger P0 escape."""
    bc_base = {
        "paused": False,
        "captcha_blocked": False,
        "login_blocked": False,
        "enemy_spy_watch_active": False,
        "seconds_since_last_valid_home_observation": 65.0,
        "p0_escape_flight_ready": False,
        "planet_switch_hold": {
            "active": True,
            "kind": "planet_switch_blocked",
            "remaining_seconds": 240.0,
            "until_utc_hhmm": "06:10",
            "message": "planet switch failed twice on [02:380:08]: holding until 06:10",
        },
    }
    sent_cmds: list[dict[str, object]] = []
    alerts_state = {"saw_attack": False}
    get_state_calls = 0

    class _WatchApi:
        def get_bot_control(self) -> dict[str, object]:
            return dict(bc_base)

        def get_state(self, *, include_buildings: bool = True) -> GameState:
            nonlocal get_state_calls
            get_state_calls += 1
            alerts = (
                (
                    FleetAlert(
                        hostile=True,
                        mission="ATTACK",
                        summary="Attack incoming on [02:381:07]",
                        target_coords="02:381:07",
                        arrival_ts=time.time() + 120.0,
                    ),
                )
                if alerts_state["saw_attack"]
                else ()
            )
            return _sample_state(active_pid=12487, fleet_alerts=alerts)

        def health(self) -> dict[str, object]:
            return {"ok": True}

        def send_command(self, payload: dict[str, object]) -> dict[str, object]:
            sent_cmds.append(dict(payload))
            if payload.get("command") == "home_check":
                alerts_state["saw_attack"] = True
                bc_base["p0_escape_flight_ready"] = True
                bc_base["seconds_since_last_valid_home_observation"] = 0.0
                return {"ok": True, "command": "home_check", "hostile_attack": True}
            if payload.get("command") == "escape_flight":
                return {"ok": True, "executed": True, "command": "escape_flight", "action": {"kind": "ESCAPE_FLIGHT"}}
            return {"ok": True, "executed": False, "command": payload.get("command")}

        def close(self) -> None:
            return None

    rc = run_commander_loop(
        CommanderOptions(once=True, live=True),
        api=_WatchApi(),  # type: ignore[arg-type]
        config_loader=lambda _p: StrategyConfig(allow_fleetsave=True),
        logger=logging.getLogger("test_planet_switch_hold_watch"),
        sleep_fn=lambda _s: None,
        monotonic_fn=lambda: 200.0,
    )
    assert rc == 0
    assert any(c.get("command") == "home_check" for c in sent_cmds)
    assert get_state_calls == 1
    assert any(c.get("command") == "escape_flight" for c in sent_cmds)
    assert not any(c.get("command") == "sync_economy" for c in sent_cmds)


def test_manual_p0_escape_bypasses_hold_and_sync_economy_skips_switch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 5: pinned manual P0 ESCAPE_FLIGHT bypasses active hold; `sync_economy` skips switches during hold."""
    now_ref = {"t": 1_796_002_000.0}
    monkeypatch.setattr("time.time", lambda: now_ref["t"])

    factory, fake_client = _make_client_factory()
    bridge = _make_bridge(tmp_path, factory)
    try:
        exec_calls: list[str] = []
        _trigger_switch_blocked_hold(bridge, monkeypatch, exec_calls=exec_calls)

        # Pin a manual P0 ESCAPE_FLIGHT and republish snapshot so `bot_control` reflects it immediately.
        assert bridge.ctx.db is not None
        bridge.ctx.db.enqueue_manual_command(
            kind="ESCAPE_FLIGHT",
            priority="P0",
            planet_id=12487,
            planet_coords="02:381:07",
            target_id=12472,
            target_name="Beta [02:380:08]",
            target_coords="02:380:08",
            note="Manual urgent evacuation",
        )
        bridge.publish_snapshot()
        assert bridge.get_bot_control()["p0_escape_flight_ready"] is True

        resp_manual_p0 = bridge.handle_command(
            {
                "command": "escape_flight",
                "planet_id": 12487,
                "target_coords": "02:380:08",
                "pack_cargo": True,
                "reason": "Manual urgent evacuation",
            }
        )
        assert resp_manual_p0["executed"] is True, resp_manual_p0.get("message")
        assert exec_calls == ["BUILD", "ESCAPE_FLIGHT"]

        # `sync_economy` during active hold must NOT navigate Chrome or fire planet switches.
        resp_eco = bridge.handle_command({"command": "sync_economy", "planet_id": 12472})
        assert resp_eco["ok"] is True
        assert resp_eco.get("deferred") is True
        assert fake_client.navigate_menu.call_count == 0
    finally:
        bridge.close()


def test_flat_bot_status_hold_fields_roundtrip_between_writer_and_reader(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 6: flat `/bot_status` writer fields parse identically in `parse_planet_switch_hold_active`."""
    now_ref = {"t": 1_796_003_000.0}
    monkeypatch.setattr("time.time", lambda: now_ref["t"])

    factory, _fake_client = _make_client_factory()
    bridge = _make_bridge(tmp_path, factory)
    try:
        _trigger_switch_blocked_hold(bridge, monkeypatch)
        bc = bridge.get_bot_control()
        flat_only = {k: v for k, v in bc.items() if k != "planet_switch_hold"}
        active, kind, rem_s = parse_planet_switch_hold_active(flat_only)
        assert active is True
        assert kind == "planet_switch_blocked"
        assert rem_s == pytest.approx(300.0)
    finally:
        bridge.close()
