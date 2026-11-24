"""Hermetic unit and integration tests for out-of-band operator webhook alerts."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import tempfile
import threading
import time
from unittest.mock import MagicMock, patch
import urllib.error

import psycopg
import pytest

from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.core.redaction import format_clean_error, redact_sensitive, redact_text
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge.operator_alerts import (
    bind_operator_alert_hooks,
    evaluate_operator_alerts,
    get_operator_alerts_status,
    notify_action_executed,
    wait_for_operator_alerts,
)
from backend.runtime.webhook_sender import (
    build_webhook_request,
    load_alert_webhook_config,
    resolve_webhook_format,
    send_webhook_sync,
)
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.executor import ExecutionResult
from tests.pg_harness import get_shared_pg_harness

_FAKE_SECRET_URL = "https://hooks.example.invalid/services/T000/B000/SECRET_HOOK_TOKEN_918273?token=XYZ_987"
_FAKE_NTFY_URL = "https://ntfy.sh/si-super-secret-topic-771122"


class _FakeClock:
    def __init__(self, start: float = 1_750_000_000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


class _FakeHttpResponse:
    def __init__(self, status: int = 200, body: bytes = b"ok") -> None:
        self._status = status
        self._body = body

    def getcode(self) -> int:
        return self._status

    def read(self, amt: int = -1) -> bytes:
        return self._body if amt < 0 else self._body[:amt]

    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None


def _make_state(universe_id: int = 31, *, ts: float = 1_750_000_000.0) -> GameState:
    planet = PlanetState(
        planet_id=12476,
        name="Homeworld",
        coords="02:380:12",
        planet_type="normal",
        temperature=24,
        fields_used=40,
        fields_max=250,
        resources=Resources(50_000, 30_000, 20_000, 10_000),
        storage=Resources(500_000, 500_000, 500_000, 500_000),
        energy=EnergyBalance(1000, 500),
        buildings={"b1": 10, "b2": 8, "b3": 9, "b4": 7, "b5": 11},
    )
    return GameState(
        universe_id=universe_id,
        user_id=103603,
        nickname="cmdr_u31",
        timestamp=ts,
        planets=(planet,),
        active_planet_id=12476,
        researches={"r1": 4},
        speedup_factor=10.0,
    )


def _new_bridge(dsn: str, td: Path) -> GameApiBridge:
    return GameApiBridge(
        debug_port=19999,
        env_file=td / "no.env",
        db_path=dsn,
        log_dir=None,
        ensure_session_fn=lambda: None,
    )


def test_webhook_format_autodetection_and_payload_shapes() -> None:
    assert resolve_webhook_format(_FAKE_NTFY_URL, None) == "ntfy"
    assert resolve_webhook_format("https://ntfy.example.org/bot-room", "") == "ntfy"
    assert resolve_webhook_format(_FAKE_SECRET_URL, None) == "json"
    assert resolve_webhook_format("https://chat.googleapis.com/v1/spaces/x/messages", "") == "json"
    # Explicit format always overrides host auto-detection.
    assert resolve_webhook_format(_FAKE_NTFY_URL, "json") == "json"
    assert resolve_webhook_format(_FAKE_SECRET_URL, "NTFY") == "ntfy"

    with patch.dict(os.environ, {"SPACEINVASION_ALERT_WEBHOOK_URL": _FAKE_NTFY_URL}, clear=False):
        os.environ.pop("SPACEINVASION_ALERT_WEBHOOK_FORMAT", None)
        url, fmt = load_alert_webhook_config()
        assert url == _FAKE_NTFY_URL
        assert fmt == "ntfy"

    # JSON request shape
    req_json = build_webhook_request(_FAKE_SECRET_URL, fmt="json", message="hello chat", title="Ignored")
    assert req_json.get_method() == "POST"
    assert json.loads((req_json.data or b"").decode("utf-8")) == {"text": "hello chat"}
    assert req_json.get_header("Content-type") == "application/json; charset=utf-8"

    # ntfy request shape
    req_ntfy = build_webhook_request(
        _FAKE_NTFY_URL,
        fmt="ntfy",
        message="SpaceInvasion bot paused: verification required.",
        title="SpaceInvasion bot paused",
    )
    assert req_ntfy.get_method() == "POST"
    assert (req_ntfy.data or b"").decode("utf-8") == "SpaceInvasion bot paused: verification required."
    assert req_ntfy.get_header("Title") == "SpaceInvasion bot paused"
    assert req_ntfy.get_header("Priority") == "urgent"
    assert req_ntfy.get_header("Tags") == "warning"

    # send_webhook_sync exercises real Request + 5s timeout with injected opener
    captured_reqs: list[tuple[object, float]] = []

    def _ok_opener(req: object, *, timeout: float = 5.0) -> _FakeHttpResponse:
        captured_reqs.append((req, timeout))
        return _FakeHttpResponse(200)

    ok, err = send_webhook_sync(
        url=_FAKE_NTFY_URL,
        fmt="ntfy",
        message="short alert",
        title="SpaceInvasion bot paused",
        opener=_ok_opener,  # type: ignore[arg-type]
    )
    assert ok is True and err is None
    assert len(captured_reqs) == 1 and captured_reqs[0][1] == 5.0


def test_unset_webhook_url_makes_zero_network_calls() -> None:
    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix="opalert_off", from_template=True)
    calls: list[dict[str, object]] = []
    clock = _FakeClock()

    def _fake_sender(**kwargs: object) -> tuple[bool, str | None]:
        calls.append(dict(kwargs))
        return True, None

    with patch.dict(os.environ, {}, clear=False), tempfile.TemporaryDirectory(prefix="si_oa_off_") as td:
        os.environ.pop("SPACEINVASION_ALERT_WEBHOOK_URL", None)
        os.environ.pop("SPACEINVASION_ALERT_WEBHOOK_FORMAT", None)
        bridge = _new_bridge(dsn, Path(td))
        try:
            bind_operator_alert_hooks(bridge.ctx, sender=_fake_sender, clock=clock, sync_dispatch=True)
            assert get_operator_alerts_status(bridge.ctx)["configured"] is False
            bridge.record_antibot_pause(AntiBotChallengeError("Turnstile"))
            clock.advance(7200.0)
            bridge.get_bot_control()
            res_test = bridge.handle_command({"command": "operator_alert_test"})
            assert res_test["configured"] is False
            assert res_test["sent"] is False
            assert calls == []
        finally:
            bridge.close()


def test_gate_detected_reminder_cleared_and_zero_url_leak(caplog: pytest.LogCaptureFixture) -> None:
    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix="opalert_gate", from_template=True)
    calls: list[dict[str, object]] = []
    clock = _FakeClock()

    def _fake_sender(**kwargs: object) -> tuple[bool, str | None]:
        calls.append(dict(kwargs))
        return True, None

    env = {
        "SPACEINVASION_ALERT_WEBHOOK_URL": _FAKE_SECRET_URL,
        "SPACEINVASION_UNIVERSE": "RETRO",
    }
    with patch.dict(os.environ, env, clear=False), tempfile.TemporaryDirectory(prefix="si_oa_gate_") as td:
        os.environ.pop("SPACEINVASION_ALERT_WEBHOOK_FORMAT", None)
        caplog.set_level(logging.DEBUG)
        bridge = _new_bridge(dsn, Path(td))
        try:
            bind_operator_alert_hooks(bridge.ctx, sender=_fake_sender, clock=clock, sync_dispatch=True)
            bridge.state_cache.record_state(_make_state(31, ts=clock()))

            # 1. Gate detected -> single alert with required text, universe name, UTC time.
            bridge.record_antibot_pause(AntiBotChallengeError("Turnstile at ?sid=ABCDEF123456"))
            assert len(calls) == 1
            assert "SpaceInvasion bot paused: the game asks for verification." in str(calls[0]["message"])
            assert "Open the browser view, solve it, press Resume." in str(calls[0]["message"])
            assert "RETRO" in str(calls[0]["message"])
            assert "UTC" in str(calls[0]["message"])
            assert "ABCDEF123456" not in str(calls[0]["message"])
            assert calls[0]["fmt"] == "json"

            # Repeated pause or /bot_status poll before 30 min -> no duplicate.
            clock.advance(29 * 60)
            bot_st = bridge.get_bot_control()
            assert len(calls) == 1
            assert bot_st["operator_alerts"]["configured"] is True

            # 2. +31 min total -> one reminder emitted via /bot_status passive poll.
            clock.advance(2 * 60)
            bridge.get_bot_control()
            assert len(calls) == 2
            assert "Reminder:" in str(calls[1]["message"])
            assert "31 min" in str(calls[1]["message"])

            # 3. Cleared after total 9 h 21 min (561 min) -> exact duration in recovery notice.
            clock.advance((9 * 60 + 21 - 31) * 60)
            bridge.handle_command({"command": "bot_control", "paused": False})
            assert len(calls) == 3
            assert "resumed after 9 h 21 min" in str(calls[2]["message"])

            # 4. Secret URL strictly absent from /dashboard, /bot_status, DB rows, and logs.
            dash_txt = json.dumps(bridge.dashboard(refresh=False))
            bc_txt = json.dumps(bridge.get_bot_control())
            assert _FAKE_SECRET_URL not in dash_txt
            assert "SECRET_HOOK_TOKEN_918273" not in dash_txt
            assert _FAKE_SECRET_URL not in bc_txt
            assert "SECRET_HOOK_TOKEN_918273" not in bc_txt
            with psycopg.connect(dsn, autocommit=True) as conn:
                events_txt = str(conn.execute("SELECT kind, message, details_json FROM runtime_events").fetchall())
                notifs_txt = str(conn.execute("SELECT title, message, details_json FROM ui_notifications").fetchall())
                meta_txt = str(conn.execute("SELECT key, value FROM meta").fetchall())
            for blob in (events_txt, notifs_txt, meta_txt, caplog.text):
                assert _FAKE_SECRET_URL not in blob
                assert "SECRET_HOOK_TOKEN_918273" not in blob

            # Core redaction helper scrubs configured URL from strings and exceptions.
            err_ex = urllib.error.URLError(f"POST {_FAKE_SECRET_URL} failed")
            assert "SECRET_HOOK_TOKEN_918273" not in redact_text(str(err_ex))
            assert "SECRET_HOOK_TOKEN_918273" not in format_clean_error(err_ex)
            assert "SECRET_HOOK_TOKEN_918273" not in json.dumps(redact_sensitive({"err": str(err_ex)}))
        finally:
            bridge.close()


def test_login_blocked_and_universe_mismatch_three_step_life() -> None:
    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix="opalert_gates", from_template=True)
    calls: list[dict[str, object]] = []
    clock = _FakeClock()

    def _fake_sender(**kwargs: object) -> tuple[bool, str | None]:
        calls.append(dict(kwargs))
        return True, None

    env = {"SPACEINVASION_ALERT_WEBHOOK_URL": _FAKE_NTFY_URL, "SPACEINVASION_UNIVERSE": "SIRIUS"}
    with patch.dict(os.environ, env, clear=False), tempfile.TemporaryDirectory(prefix="si_oa_login_") as td:
        os.environ.pop("SPACEINVASION_ALERT_WEBHOOK_FORMAT", None)
        bridge = _new_bridge(dsn, Path(td))
        try:
            bind_operator_alert_hooks(bridge.ctx, sender=_fake_sender, clock=clock, sync_dispatch=True)
            # Login blocked lifecycle: detected -> reminder -> cleared.
            bridge.record_login_pause(SpaceInvasionAuthError("Not logged in"))
            assert len(calls) == 1
            assert calls[0]["fmt"] == "ntfy"
            assert "paused" in str(calls[0]["title"]).lower()
            assert "login" in str(calls[0]["message"]).lower()

            clock.advance(31 * 60)
            bridge.get_bot_control()
            assert len(calls) == 2
            assert "Reminder:" in str(calls[1]["message"])

            clock.advance(10 * 60)
            bridge.handle_command({"command": "bot_control", "paused": False})
            assert len(calls) == 3
            assert "resumed after 41 min" in str(calls[2]["message"])

            # Seed universe 31 stamp, then trigger universe mismatch (31 DB vs 32 browser).
            bridge.state_cache.record_state(_make_state(31, ts=clock()))
            calls.clear()
            with psycopg.connect(dsn, autocommit=True) as conn:
                meta_before = conn.execute("SELECT key, value FROM meta ORDER BY key").fetchall()

            with pytest.raises(AntiBotChallengeError):
                bridge.state_cache.record_state(_make_state(32, ts=clock()))
            assert len(calls) == 1
            assert "mismatch" in str(calls[0]["message"]).lower()

            # Zero DB writes even though mismatch alert fired!
            with psycopg.connect(dsn, autocommit=True) as conn:
                meta_after = conn.execute("SELECT key, value FROM meta ORDER BY key").fetchall()
            assert meta_after == meta_before

            clock.advance(31 * 60)
            bridge.get_bot_control()
            assert len(calls) == 2
            assert "Reminder:" in str(calls[1]["message"]) and "mismatch" in str(calls[1]["message"]).lower()

            # Simulate mismatch clearing on recovery (e.g. session switched back / guard reset) -> "resumed after".
            clock.advance(9 * 60)
            bridge.ctx.bot_control["universe_mismatch_blocked"] = False
            bridge.ctx.bot_control["captcha_blocked"] = False
            bridge.ctx.bot_control["paused"] = False
            with patch("backend.runtime.bridge._operator_alerts_text.is_universe_mismatch_blocked", return_value=False):
                evaluate_operator_alerts(bridge.ctx, now_ts=clock())
            assert len(calls) == 3
            assert "resumed after 40 min" in str(calls[2]["message"])
        finally:
            bridge.close()


def test_hot_reload_during_gate_does_not_duplicate_and_continues_reminders() -> None:
    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix="opalert_reload", from_template=True)
    calls_1: list[dict[str, object]] = []
    calls_2: list[dict[str, object]] = []
    clock = _FakeClock()

    env = {"SPACEINVASION_ALERT_WEBHOOK_URL": _FAKE_NTFY_URL, "SPACEINVASION_UNIVERSE": "RETRO"}
    with patch.dict(os.environ, env, clear=False), tempfile.TemporaryDirectory(prefix="si_oa_rel_") as td:
        os.environ.pop("SPACEINVASION_ALERT_WEBHOOK_FORMAT", None)
        b1 = _new_bridge(dsn, Path(td))
        try:
            bind_operator_alert_hooks(
                b1.ctx,
                sender=lambda **kw: (calls_1.append(dict(kw)) or True, None),
                clock=clock,
                sync_dispatch=True,
            )
            b1.record_antibot_pause(AntiBotChallengeError("Captcha"))
            assert len(calls_1) == 1
        finally:
            b1.close()

        # Hot reload +5 min later on the same DB while still paused/gated.
        clock.advance(5 * 60)
        b2 = _new_bridge(dsn, Path(td))
        try:
            bind_operator_alert_hooks(
                b2.ctx,
                sender=lambda **kw: (calls_2.append(dict(kw)) or True, None),
                clock=clock,
                sync_dispatch=True,
            )
            b2.record_antibot_pause(AntiBotChallengeError("Captcha"))
            b2.get_bot_control()
            assert calls_2 == []

            # +26 min later (31 min since original gate) -> reminder fires on schedule!
            clock.advance(26 * 60)
            b2.get_bot_control()
            assert len(calls_2) == 1
            assert "Reminder:" in str(calls_2[0]["message"])
            assert "31 min" in str(calls_2[0]["message"])

            # Clear after +10 min more (total 41 min).
            clock.advance(10 * 60)
            b2.handle_command({"command": "bot_control", "paused": False})
            assert len(calls_2) == 2
            assert "resumed after 41 min" in str(calls_2[1]["message"])
        finally:
            b2.close()


def test_operator_pause_idle_watchdog_error_isolation_and_test_command(caplog: pytest.LogCaptureFixture) -> None:
    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix="opalert_idle", from_template=True)
    calls: list[dict[str, object]] = []
    clock = _FakeClock()
    fail_mode = {"active": False}
    blocker = threading.Event()
    started = threading.Event()

    def _sender(**kwargs: object) -> tuple[bool, str | None]:
        if kwargs.get("title") == "SpaceInvasion bot idle":
            started.set()
            blocker.wait(timeout=1.0)
        if fail_mode["active"]:
            raise urllib.error.URLError(f"connection failed to {_FAKE_SECRET_URL}")
        calls.append(dict(kwargs))
        return True, None

    env = {"SPACEINVASION_ALERT_WEBHOOK_URL": _FAKE_SECRET_URL, "SPACEINVASION_UNIVERSE": "RETRO"}
    with patch.dict(os.environ, env, clear=False), tempfile.TemporaryDirectory(prefix="si_oa_idle_") as td:
        os.environ.pop("SPACEINVASION_ALERT_WEBHOOK_FORMAT", None)
        caplog.set_level(logging.WARNING)
        bridge = _new_bridge(dsn, Path(td))
        try:
            bind_operator_alert_hooks(bridge.ctx, sender=_sender, clock=clock, sync_dispatch=False)

            # 1. Operator pause NEVER triggers gate or idle alerts, even after 3 hours.
            bridge.handle_command({"command": "bot_control", "paused": True})
            clock.advance(3 * 3600)
            evaluate_operator_alerts(bridge.ctx, now_ts=clock())
            bridge.handle_command({"command": "bot_control", "paused": False})
            wait_for_operator_alerts(bridge.ctx)
            assert calls == []

            # 2. Idle watchdog off (0) -> no alert after 2 hours.
            bridge.handle_command({"command": "update_config", "config": {"operator_alert_idle_minutes": 0}})
            clock.advance(2 * 3600)
            bridge.get_bot_control()
            wait_for_operator_alerts(bridge.ctx)
            assert calls == []

            # 3. Idle watchdog on (60) -> fires once cleanly on daemon thread without blocking bridge lock.
            bridge.handle_command({"command": "update_config", "config": {"operator_alert_idle_minutes": 60}})
            clock.advance(61 * 60)
            # /bot_status fires daemon thread and returns immediately even while _sender waits on blocker.
            t0 = time.monotonic()
            st = bridge.get_bot_control()
            assert (time.monotonic() - t0) < 0.5
            assert st["ok"] is True
            assert started.wait(timeout=1.0)
            blocker.set()
            wait_for_operator_alerts(bridge.ctx)
            assert len(calls) == 1
            assert "bot idle for 60 minutes" in str(calls[0]["message"])

            # Still idle -> no duplicate alert.
            clock.advance(120 * 60)
            bridge.get_bot_control()
            wait_for_operator_alerts(bridge.ctx)
            assert len(calls) == 1

            # 4. Dry run never triggers "bot active again"; live execution triggers it once.
            act = PlannedAction(
                priority="P2",
                kind="BUILD",
                planet_id=12476,
                planet_coords="02:380:12",
                target_id=1,
                target_name="Pig iron mine",
                target_level=11,
                reason="Upgrade Pig iron mine",
            )
            bridge.execution._record_post_execution(  # noqa: SLF001
                "build",
                bridge.ctx.dry_executor,
                _make_state(31, ts=clock()),
                ExecutionResult(action=act, executed=False, dry_run=True, message="dry"),
                dry_run=True,
                manual_queue_id=None,
                source="test",
            )
            wait_for_operator_alerts(bridge.ctx)
            assert len(calls) == 1

            clock.advance(10 * 60)
            notify_action_executed(bridge.ctx, action_kind="BUILD", now_ts=clock())
            wait_for_operator_alerts(bridge.ctx)
            assert len(calls) == 2
            assert "bot active again" in str(calls[1]["message"])

            # 5. Sender exception sets class name only in last_error and never leaks URL.
            fail_mode["active"] = True
            test_fail = bridge.handle_command({"command": "operator_alert_test"})
            assert test_fail["configured"] is True
            assert test_fail["sent"] is False
            assert test_fail["error"] == "URLError"
            assert test_fail["last_error"] == "URLError"
            assert "SECRET_HOOK_TOKEN_918273" not in json.dumps(test_fail)
            assert "SECRET_HOOK_TOKEN_918273" not in caplog.text

            # 6. operator_alert_test success clears last_error and sends exact test text.
            fail_mode["active"] = False
            test_ok = bridge.handle_command({"command": "operator_alert_test"})
            assert test_ok["configured"] is True
            assert test_ok["sent"] is True
            assert test_ok["error"] is None
            assert test_ok["last_error"] is None
            assert calls[-1]["message"] == "test alert from the SpaceInvasion bot"

            # 7. Passive bridge worker loop runs operator-alert clock with zero browser calls.
            clock.advance(61 * 60)
            orig_wait = bridge.ctx.sweep_stop_event.wait
            waits = 0

            def _two_tick_wait(_timeout: float | None = None) -> bool:
                nonlocal waits
                waits += 1
                return waits >= 2

            bridge.ctx.sweep_stop_event.wait = _two_tick_wait  # type: ignore[method-assign]
            try:
                bridge.galaxy_sweep._galaxy_sweep_worker_loop()  # noqa: SLF001
            finally:
                bridge.ctx.sweep_stop_event.wait = orig_wait  # type: ignore[method-assign]
            wait_for_operator_alerts(bridge.ctx)
            assert "bot idle for 60 minutes" in str(calls[-1]["message"])
        finally:
            blocker.set()
            bridge.close()
