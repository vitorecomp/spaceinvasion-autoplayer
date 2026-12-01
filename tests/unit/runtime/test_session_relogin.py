"""Hermetic tests for unchanged-boot `session_relogin` telemetry, 12h bell alert, and adaptive restart scheduling."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from pathlib import Path
import time

import pytest

from backend.core.browser_restart import (
    EVENT_SESSION_LOST,
    EVENT_SESSION_RELOGIN,
    RESULT_FAILED,
    evaluate_browser_restart_readiness,
)
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.core.page_purpose import note_page_views, note_requested_page
from backend.runtime.bridge import GameApiBridge
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError, TwoFactorRequiredError
from backend.session.browser import BrowserLoginResult
from backend.session.client import (
    GameBrowserClient,
    clear_last_frame_wait_timeout_diag,
    consume_last_frame_wait_timeout_diag,
)
from backend.session.limiter import PageViewLimiter, RateLimitError


def _sample_state(*, now_ts: float) -> GameState:
    planet = PlanetState(
        planet_id=101,
        name="Home",
        coords="02:380:01",
        planet_type="normal",
        resources=Resources(20_000, 20_000, 20_000, 20_000),
        energy=EnergyBalance(500, 200),
        temperature=20,
        fields_used=40,
        fields_max=200,
        storage=Resources(100_000, 100_000, 100_000, 100_000),
    )
    return GameState(
        universe_id=31,
        user_id=999,
        nickname="tester",
        active_planet_id=101,
        planets=(planet,),
        timestamp=now_ts,
    )


def _write_env_file(path: Path) -> Path:
    path.write_text(
        "SPACEINVASION_EMAIL=tester@example.com\nSPACEINVASION_PASSWORD=secret-pw\nSPACEINVASION_UNIVERSE=31\n",
        encoding="utf-8",
    )
    return path


class _DriverStub:
    def __init__(self, current_url: str) -> None:
        self.current_url = current_url


def _install_relogin_harness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    pg_dsn: str,
    boot_id: str | None = "boot-stable-1",
    reused_flags: list[bool] | None = None,
) -> tuple[GameApiBridge, dict[str, object]]:
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    if boot_id is not None:
        (sessions_dir / ".browser_container_boot_id_default").write_text(f"{boot_id}\n", encoding="utf-8")
    env_file = _write_env_file(tmp_path / ".env")

    live: dict[str, object] = {
        "in_game": True,
        "login_calls": 0,
        "already_flags": list(reused_flags or [False, True, False]),
        "login_exc": None,
        "login_exc_pages": 1,
        "fail_requested_page": None,
        "fail_url": None,
        "fail_error": "session expired",
    }

    class _FakeClient:
        def __init__(self, debug_port: int = 9222, **_kw: object) -> None:
            self.debug_port = debug_port
            self.current_url = "https://uni31.spaceinvasion.bitmeup.com/indexGame.es?sid=testsess"
            self.driver = _DriverStub(self.current_url)

        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *_a: object) -> bool:
            return False

        def ensure_in_game(self, priority: str = "normal") -> None:
            _ = priority
            if not bool(live.get("in_game_shell", live["in_game"])):
                if live.get("fail_requested_page"):
                    note_requested_page(live["fail_requested_page"])
                if live.get("fail_url"):
                    self.driver.current_url = str(live["fail_url"])
                raise SpaceInvasionAuthError(str(live.get("fail_error") or "session expired"))

        def navigate_menu(self, action: str, priority: str = "normal") -> str:
            _ = priority
            note_requested_page(action)
            if not bool(live["in_game"]):
                if live.get("fail_url"):
                    self.driver.current_url = str(live["fail_url"])
                raise SpaceInvasionAuthError(str(live.get("fail_error") or "session expired"))
            return "<html><body>Home</body></html>"

        def read_planets_overview(self, refresh: bool = False, priority: str = "normal") -> GameState:
            _ = (refresh, priority)
            return _sample_state(now_ts=time.time())

        def read_full_snapshot(self, **_kw: object) -> GameState:
            self.ensure_in_game()
            return _sample_state(now_ts=time.time())

        def verify_universe_identity(self) -> tuple[str | None, str | None, str | None]:
            return "Retro", "tester", self.current_url

    def _fake_login_with_browser(**_kw: object) -> BrowserLoginResult:
        idx = int(live["login_calls"])
        live["login_calls"] = idx + 1
        exc_obj = live.get("login_exc")
        if isinstance(exc_obj, BaseException):
            exc_pages = int(live.get("login_exc_pages", 0) or 0)
            if exc_pages > 0:
                note_page_views(exc_pages)
            raise exc_obj
        flags = live["already_flags"]
        reused = bool(flags[min(idx, len(flags) - 1)]) if isinstance(flags, list) and flags else False
        note_page_views(2 if not reused else 1)
        live["in_game"] = True
        return BrowserLoginResult(
            account_name="default",
            email="tester@example.com",
            final_url="https://uni31.spaceinvasion.bitmeup.com/indexGame.es?sid=testsess",
            page_title="SpaceInvasion",
            profile_dir=tmp_path / "profile",
            cookie_path=tmp_path / "sessions" / "cookies_default.json",
            cookie_names=("si_sess",),
            already_logged_in=reused,
            entered_universe="31",
            debug_address="127.0.0.1:9222",
        )

    monkeypatch.setattr("backend.runtime.bridge._helpers.is_debug_port_open", lambda *_a, **_kw: True)
    monkeypatch.setattr("backend.runtime.bridge._helpers.GameBrowserClient.attach", lambda **_kw: _FakeClient())
    monkeypatch.setattr("backend.runtime.bridge._helpers.login_with_browser", _fake_login_with_browser)
    bridge = GameApiBridge(
        debug_port=9222,
        env_file=env_file,
        db_path=pg_dsn,
        db_backend="postgres",
        sessions_dir=sessions_dir,
        account="default",
        client_factory=lambda port: _FakeClient(port),  # type: ignore[arg-type]
        page_limiter=PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=1000),
    )
    bridge.handle_command({"command": "update_config", "config": {"browser_fresh_login_on_restart": True}})
    return bridge, live


def test_session_relogin_preserves_restart_timers_and_notifies_from_3rd_in_12h(
    pg_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge, live = _install_relogin_harness(tmp_path, monkeypatch, pg_dsn=pg_dsn, boot_id="boot-stable-1")
    try:
        # Establish initial restart/timer state from a genuine boot transition.
        boot_file = tmp_path / "sessions" / ".browser_container_boot_id_default"
        boot_file.write_text("boot-stable-2\n", encoding="utf-8")
        live["in_game"] = False
        res_boot = bridge.handle_command({"command": "ensure_session"})
        assert res_boot["ok"] is True
        boot_events_before = bridge.ctx.db.get_runtime_events(kinds=("browser_restart",), limit=20)
        assert len(boot_events_before) == 1

        saved_restart_ts = bridge.ctx.browser_restart.last_restart_ts
        saved_anchor_ts = bridge.ctx.browser_restart.timer_anchor_ts
        saved_next_ts = bridge.get_bot_control()["browser_restart"]["next_restart_ts"]
        assert saved_restart_ts is not None and saved_anchor_ts > 0.0 and saved_next_ts is not None

        # An older relogin (> 12h ago) must NOT count toward the 3-in-12h notification threshold.
        now_ts = time.time()
        bridge.ctx.db.record_runtime_event(
            EVENT_SESSION_RELOGIN,
            source="session_loss",
            message="Old relogin outside 12h window",
            details={"fresh_login": True, "seconds_since_prev_login": 1000.0},
            ts=now_ts - 13.0 * 3600.0,
        )

        # 1st unchanged-boot relogin via ensure_session (form submitted).
        live["already_flags"] = [False, False, True, False]
        live["in_game"] = False
        r1 = bridge.handle_command({"command": "ensure_session"})
        assert r1["ok"] is True
        ev1 = bridge.ctx.db.get_runtime_events(kinds=(EVENT_SESSION_RELOGIN,), limit=20)[-1]
        assert ev1["details"]["form_submitted"] is True
        assert ev1["details"]["portal_session_reused"] is False
        assert ev1["details"]["login_method"] == "form_submitted"
        assert ev1["details"]["pages_loaded"] >= 1
        assert ev1["details"]["pages_loaded"] == 2
        assert bridge.ctx.browser_restart.last_restart_ts == saved_restart_ts
        assert bridge.ctx.browser_restart.timer_anchor_ts == saved_anchor_ts
        assert bridge.get_bot_control()["browser_restart"]["next_restart_ts"] == saved_next_ts
        assert len(bridge.ctx.db.get_runtime_events(kinds=("browser_restart",), limit=20)) == 1
        assert [n for n in bridge.ctx.db.get_notifications(limit=20) if n["category"] == "session_relogin"] == []

        # 2nd unchanged-boot relogin via plan recovery (portal session reused: already_logged_in=True).
        live["in_game"] = False
        r2 = bridge.handle_command({"command": "plan", "refresh": True})
        assert r2["ok"] is True
        ev2 = bridge.ctx.db.get_runtime_events(kinds=(EVENT_SESSION_RELOGIN,), limit=20)[-1]
        assert ev2["details"]["form_submitted"] is False
        assert ev2["details"]["portal_session_reused"] is True
        assert ev2["details"]["login_method"] == "portal_reused"
        assert ev2["details"]["pages_loaded"] >= 1
        assert isinstance(ev2["details"]["login_seconds"], float)
        assert isinstance(ev2["details"]["seconds_since_prev_login"], float)
        assert [n for n in bridge.ctx.db.get_notifications(limit=20) if n["category"] == "session_relogin"] == []

        # 3rd unchanged-boot relogin within 12h (form submitted) emits the non-action bell warning once.
        live["in_game"] = False
        r3 = bridge.handle_command({"command": "plan", "refresh": True})
        assert r3["ok"] is True
        ev3 = bridge.ctx.db.get_runtime_events(kinds=(EVENT_SESSION_RELOGIN,), limit=20)[-1]
        assert ev3["details"]["form_submitted"] is True
        assert ev3["details"]["portal_session_reused"] is False
        assert ev3["details"]["login_method"] == "form_submitted"
        bell_rows = [n for n in bridge.ctx.db.get_notifications(limit=20) if n["category"] == "session_relogin"]
        assert len(bell_rows) == 1
        assert bell_rows[0]["severity"] == "warning"
        assert bell_rows[0]["requires_action"] is False
        assert bell_rows[0]["details"]["requires_action"] is False
        assert bell_rows[0]["details"]["count_12h"] == 3

        # Restart timers remained untouched across all 3 relogins, while last_login_ts & session_age_seconds updated.
        assert bridge.ctx.browser_restart.last_restart_ts == saved_restart_ts
        assert bridge.ctx.browser_restart.timer_anchor_ts == saved_anchor_ts
        status_br = bridge.get_bot_control()["browser_restart"]
        assert status_br["next_restart_ts"] == saved_next_ts
        assert status_br["last_login_ts"] is not None
        assert status_br["last_login_ts"] > (saved_restart_ts or 0.0)
        assert isinstance(status_br["session_age_seconds"], float)
        assert len(bridge.ctx.db.get_runtime_events(kinds=("browser_restart",), limit=20)) == 1
        persisted_login_ts = status_br["last_login_ts"]
    finally:
        bridge.close()

    # Reopening bridge restores `last_login_ts` & `session_age_seconds` from PostgreSQL runtime_state + event fallback.
    bridge_reopened = GameApiBridge(
        debug_port=9222,
        env_file=tmp_path / ".env",
        db_path=pg_dsn,
        db_backend="postgres",
        sessions_dir=tmp_path / "sessions",
        account="default",
    )
    try:
        reopened_br = bridge_reopened.get_bot_control()["browser_restart"]
        assert reopened_br["last_login_ts"] == pytest.approx(persisted_login_ts, abs=0.01)
        assert isinstance(reopened_br["session_age_seconds"], float)

        # Clear runtime_state login key and verify DB event fallback reconstructs `last_login_ts`.
        bridge_reopened.ctx.db.save_runtime_state({"browser_restart_last_login_ts": 0.0})
    finally:
        bridge_reopened.close()

    bridge_fallback = GameApiBridge(
        debug_port=9222,
        env_file=tmp_path / ".env",
        db_path=pg_dsn,
        db_backend="postgres",
        sessions_dir=tmp_path / "sessions",
        account="default",
    )
    try:
        fb_br = bridge_fallback.get_bot_control()["browser_restart"]
        assert fb_br["last_login_ts"] is not None
        assert fb_br["last_login_ts"] == pytest.approx(persisted_login_ts, abs=0.01)
    finally:
        bridge_fallback.close()


def test_session_relogin_both_empty_boot_id_does_not_emit_container_restart(
    pg_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge, live = _install_relogin_harness(
        tmp_path,
        monkeypatch,
        pg_dsn=pg_dsn,
        boot_id=None,
        reused_flags=[True, True],
    )
    try:
        saved_anchor = bridge.ctx.browser_restart.timer_anchor_ts
        saved_restart_ts = bridge.ctx.browser_restart.last_restart_ts
        live["in_game"] = False
        res = bridge.handle_command({"command": "plan", "refresh": True})
        assert res["ok"] is True
        assert bridge.ctx.db.get_runtime_events(kinds=("browser_restart",), limit=20) == []
        ev = bridge.ctx.db.get_latest_runtime_event(kinds=(EVENT_SESSION_RELOGIN,))
        assert ev is not None
        assert ev["details"]["portal_session_reused"] is True
        assert bridge.ctx.browser_restart.last_restart_ts == saved_restart_ts
        assert bridge.ctx.browser_restart.timer_anchor_ts == saved_anchor
    finally:
        bridge.close()


def test_session_age_measured_and_exposed_without_altering_restart_schedule(
    pg_dsn: str,
    tmp_path: Path,
) -> None:
    anchor_ts = datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc).timestamp()
    login_ts = anchor_ts + 3_600.0
    now_ts = anchor_ts + 5_400.0
    st = evaluate_browser_restart_readiness(
        now_ts=now_ts,
        boot_ts=anchor_ts,
        timer_anchor_ts=anchor_ts,
        last_restart_ts=anchor_ts,
        last_attempt_ts=anchor_ts,
        last_result="restarted",
        interval_hours=4,
        quiet_hours_utc="01:00-07:00",
        captcha_blocked=False,
        login_blocked=False,
        universe_mismatch_blocked=False,
        paused=False,
        in_progress=False,
        inflight_browser_other_waiters=0,
        galaxy_sweep_running=False,
        pending_manual_queue_count=0,
        merchant_status=None,
        state=None,
        fresh_login_on_restart=True,
        last_login_ts=login_ts,
    )
    assert st["last_login_ts"] == round(login_ts, 3)
    assert st["session_age_seconds"] == 1_800.0
    # Scheduled restart stays strictly anchored to `anchor_ts + 4h` even when session relogged later.
    assert st["next_restart_ts"] == pytest.approx(anchor_ts + 14_400.0, abs=0.01)
    assert st["daily_schedule_preview"][0]["effective_ts"] == pytest.approx(anchor_ts + 14_400.0, abs=0.01)

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    bridge = GameApiBridge(
        debug_port=0,
        db_path=pg_dsn,
        db_backend="postgres",
        sessions_dir=sessions_dir,
        account="default",
    )
    try:
        bridge.handle_command(
            {
                "command": "update_config",
                "config": {
                    "browser_fresh_login_on_restart": True,
                    "browser_restart_interval_hours": 4,
                    "operator_quiet_hours_utc": "",
                },
            }
        )
        base_anchor = time.time() - 3_600.0
        base_login = time.time() - 900.0
        bridge.ctx.browser_restart.timer_anchor_ts = base_anchor
        bridge.ctx.browser_restart.last_restart_ts = base_anchor
        bridge.ctx.browser_restart.last_login_ts = base_login
        bridge.lifecycle.persist_runtime_state()
        dry = bridge.handle_command({"command": "restart_browser", "dry_run": True})["browser_restart"]
        assert dry["last_login_ts"] == pytest.approx(round(base_login, 3), abs=0.01)
        assert isinstance(dry["session_age_seconds"], float)
        assert 895.0 <= dry["session_age_seconds"] <= 910.0
        assert dry["next_restart_ts"] == pytest.approx(base_anchor + 14_400.0, abs=1.0)
    finally:
        bridge.close()


def test_ensure_session_failure_records_failed_relogin_with_pages_and_startup_publishes_snapshot(
    pg_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge, live = _install_relogin_harness(tmp_path, monkeypatch, pg_dsn=pg_dsn, boot_id="boot-stable-fail")
    try:
        saved_anchor = bridge.ctx.browser_restart.timer_anchor_ts
        saved_restart_ts = bridge.ctx.browser_restart.last_restart_ts

        # Calling ensure_session when already in game performs no login and writes no relogin event.
        live["in_game"] = True
        assert bridge.handle_command({"command": "ensure_session"})["ok"] is True
        assert bridge.ctx.db.get_runtime_events(kinds=(EVENT_SESSION_RELOGIN,), limit=20) == []

        # 2FA failure during ensure_session records failed session_relogin with real page count and preserves timers.
        live["in_game"] = False
        live["login_exc"] = TwoFactorRequiredError("Account requires a 2FA code.")
        live["login_exc_pages"] = 2
        with pytest.raises(TwoFactorRequiredError):
            bridge.handle_command({"command": "ensure_session"})
        ev_2fa = bridge.ctx.db.get_latest_runtime_event(kinds=(EVENT_SESSION_RELOGIN,))
        assert ev_2fa is not None
        assert ev_2fa["source"] == "session_loss"
        assert ev_2fa["details"]["fresh_login"] is True
        assert ev_2fa["details"]["boot_id_unchanged"] is True
        assert ev_2fa["details"]["result"] == RESULT_FAILED
        assert ev_2fa["details"]["pages_loaded"] == 2
        assert "2fa" in str(ev_2fa["details"]["error"]).lower()
        assert bridge.ctx.bot_control.get("paused") is True
        assert bridge.ctx.bot_control.get("login_blocked") is True
        assert bridge.ctx.browser_restart.last_restart_ts == saved_restart_ts
        assert bridge.ctx.browser_restart.timer_anchor_ts == saved_anchor

        # Resume -> anti-bot failure during ensure_session also records failed session_relogin cleanly.
        bridge.handle_command({"command": "bot_control", "paused": False})
        live["login_exc"] = AntiBotChallengeError("Turnstile challenge detected.")
        live["login_exc_pages"] = 1
        with pytest.raises(AntiBotChallengeError):
            bridge.handle_command({"command": "ensure_session"})
        evs_fail = bridge.ctx.db.get_runtime_events(kinds=(EVENT_SESSION_RELOGIN,), limit=20)
        assert len(evs_fail) == 2
        assert evs_fail[-1]["details"]["result"] == RESULT_FAILED
        assert evs_fail[-1]["details"]["pages_loaded"] == 1
        assert bridge.ctx.bot_control.get("captcha_blocked") is True

        # Resume -> rate-limit cooldown raises cleanly without emitting an extra failed relogin event.
        bridge.handle_command({"command": "bot_control", "paused": False})
        live["login_exc"] = RateLimitError("Rate limit active", retry_after=15.0)
        with pytest.raises(RateLimitError):
            bridge.handle_command({"command": "ensure_session"})
        assert len(bridge.ctx.db.get_runtime_events(kinds=(EVENT_SESSION_RELOGIN,), limit=20)) == 2
    finally:
        bridge.close()

    # Startup fresh login publishes initial snapshot immediately so `/dashboard` does not show null until 1st tick.
    import bin.game_api as game_api_cli
    from backend.runtime.bridge._helpers import ensure_debug_browser_ready

    sessions_dir2 = tmp_path / "sessions_startup"
    sessions_dir2.mkdir(parents=True, exist_ok=True)
    env_file2 = _write_env_file(tmp_path / ".env_startup")
    captured_dash: list[dict[str, object]] = []

    class _FakeServer:
        def serve_forever(self) -> None:
            return None

        def server_close(self) -> None:
            return None

    class _FakeStartupClient:
        def __enter__(self) -> _FakeStartupClient:
            return self

        def __exit__(self, *_a: object) -> bool:
            return False

        def ensure_in_game(self, priority: str = "normal") -> None:
            raise SpaceInvasionAuthError("startup needs login")

    def _fake_startup_login(**_kw: object) -> BrowserLoginResult:
        return BrowserLoginResult(
            account_name="default",
            email="tester@example.com",
            final_url="https://uni31.spaceinvasion.bitmeup.com/indexGame.es?sid=testsess",
            page_title="SpaceInvasion",
            profile_dir=tmp_path / "profile_startup",
            cookie_path=sessions_dir2 / "default.json",
            cookie_names=("si_sess",),
            already_logged_in=False,
            entered_universe="31",
            debug_address="127.0.0.1:9222",
        )

    def _fake_prepare(args: object) -> tuple[bool, None]:
        _ = args
        ensure_debug_browser_ready(debug_port=9222, env_file=env_file2, account="default", sessions_dir=sessions_dir2)
        return True, None

    def _fake_create_server(bridge_obj: GameApiBridge, **_kw: object) -> _FakeServer:
        captured_dash.append(bridge_obj.views.dashboard(refresh=False))
        return _FakeServer()

    monkeypatch.setenv("SPACEINVASION_SESSIONS_DIR", str(sessions_dir2))
    monkeypatch.setattr("backend.runtime.bridge._helpers.is_debug_port_open", lambda *_a, **_kw: True)
    monkeypatch.setattr("backend.runtime.bridge._helpers.GameBrowserClient.attach", lambda **_kw: _FakeStartupClient())
    monkeypatch.setattr("backend.runtime.bridge._helpers.login_with_browser", _fake_startup_login)
    monkeypatch.setattr(game_api_cli, "_prepare_browser_or_defer", _fake_prepare)
    monkeypatch.setattr(game_api_cli, "create_api_server", _fake_create_server)

    rc = game_api_cli.main(
        [
            "--env-file",
            str(env_file2),
            "--db-backend",
            "postgres",
            "--db-url",
            pg_dsn,
            "--account",
            "default",
            "--log-dir",
            str(tmp_path / "logs_startup"),
        ]
    )
    assert rc == 0
    assert len(captured_dash) == 1
    boot_br = captured_dash[0]["browser_restart"]
    assert isinstance(boot_br, dict)
    assert isinstance(boot_br["last_login_ts"], float)
    assert boot_br["last_login_ts"] > 0.0
    assert isinstance(boot_br["session_age_seconds"], float)


def test_session_lost_breadcrumb_captured_across_command_state_and_unrecovered_paths(
    pg_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge, live = _install_relogin_harness(tmp_path, monkeypatch, pg_dsn=pg_dsn, boot_id="boot-stable-bc")
    try:
        # Establish initial login timestamp & recorded page view before loss occurs.
        bridge.ctx.browser_restart.last_login_ts = time.time() - 1_200.0
        bridge.ctx.page_limiter.record_view(1)
        assert bridge.ctx.db is not None

        # 1. POST /command (`plan`) hits SpaceInvasionAuthError mid-tick -> captures pre-recovery URL, command,
        # requested_page, session age, and idle seconds BEFORE recovery overwrites `ctx.last_url` / `last_login_ts`.
        live["in_game"] = False
        live["fail_requested_page"] = "F_planets"
        live["fail_url"] = "https://spaceinvasion.bitmeup.com/index.php?login=1&sid=SECRET_PLAN_SID"
        live["fail_error"] = (
            "SpaceInvasion session expired (missing #json-container in F_planets, sid=SECRET_PLAN_ERR)."
        )
        plan_res = bridge.handle_command({"command": "plan", "refresh": True})
        assert plan_res["ok"] is True
        assert bridge.ctx.last_url == "https://uni31.spaceinvasion.bitmeup.com/indexGame.es?sid=testsess"
        assert bridge.ctx.db.get_runtime_events(kinds=(EVENT_SESSION_LOST,), limit=20) == []

        ev_plan = bridge.ctx.db.get_latest_runtime_event(kinds=(EVENT_SESSION_RELOGIN,))
        assert ev_plan is not None
        det_plan = ev_plan["details"]
        assert det_plan["trigger_command_kind"] == "plan"
        assert det_plan["trigger_requested_page"] == "F_planets"
        assert det_plan["pre_recovery_url"] == "https://spaceinvasion.bitmeup.com/index.php?login=1&sid=REDACTED"
        assert "missing #json-container" in str(det_plan["trigger_error"])
        assert "SECRET_PLAN_SID" not in repr(ev_plan) and "SECRET_PLAN_ERR" not in repr(ev_plan)
        assert isinstance(det_plan["trigger_session_age_seconds"], float)
        assert det_plan["trigger_session_age_seconds"] >= 1_199.0
        assert isinstance(det_plan["idle_since_last_page_seconds"], float)
        assert det_plan["idle_since_last_page_seconds"] >= 0.0

        # 2. GET /state -> 503 emits one deduped `session_lost` breadcrumb, then `ensure_session` consumes it.
        bridge.ctx.browser_restart.last_login_ts = time.time() - 900.0
        bridge.ctx.page_limiter.record_view(1)
        live["in_game"] = False
        live["fail_requested_page"] = "internalHome"
        live["fail_url"] = "https://spaceinvasion.bitmeup.com/portal?expired=1&sid=SECRET_STATE_SID"
        live["fail_error"] = "Browser redirected to BitMeUp portal/login while reading game snapshot."
        bridge.ctx.last_state = None
        with pytest.raises(SpaceInvasionAuthError):
            bridge.get_state(include_buildings=False)
        # Second unrecovered GET /state poll must NOT duplicate the `session_lost` event in the same episode.
        with pytest.raises(SpaceInvasionAuthError):
            bridge.get_state(include_buildings=False)

        lost_evs = bridge.ctx.db.get_runtime_events(kinds=(EVENT_SESSION_LOST,), limit=20)
        assert len(lost_evs) == 1
        lost1 = lost_evs[0]
        assert lost1["source"] == "get_state"
        assert lost1["details"]["command_kind"] == "get_state"
        assert lost1["details"]["requested_page"] == "internalHome"
        assert lost1["details"]["pre_recovery_url"] == "https://spaceinvasion.bitmeup.com/portal?expired=1&sid=REDACTED"
        assert "portal/login" in str(lost1["details"]["error"])
        assert isinstance(lost1["details"]["session_age_seconds"], float)
        assert isinstance(lost1["details"]["idle_since_last_page_seconds"], float)
        assert "SECRET_STATE_SID" not in repr(lost1)

        ens_ok = bridge.handle_command({"command": "ensure_session"})
        assert ens_ok["ok"] is True
        ev_ens = bridge.ctx.db.get_latest_runtime_event(kinds=(EVENT_SESSION_RELOGIN,))
        assert ev_ens is not None and ev_ens["id"] != ev_plan["id"]
        det_ens = ev_ens["details"]
        assert det_ens["trigger_command_kind"] == "get_state"
        assert det_ens["trigger_requested_page"] == "internalHome"
        assert det_ens["pre_recovery_url"] == "https://spaceinvasion.bitmeup.com/portal?expired=1&sid=REDACTED"
        assert "portal/login" in str(det_ens["trigger_error"])

        # 3. After recovery cleared the episode latch, a new GET /state loss + failed `ensure_session` keeps both errors.
        bridge.ctx.browser_restart.last_login_ts = time.time() - 600.0
        live["in_game"] = False
        live["fail_requested_page"] = "F_planets"
        live["fail_url"] = "https://spaceinvasion.bitmeup.com/portal?retry=1&sid=SECRET_FAIL_SID"
        live["fail_error"] = "SpaceInvasion session expired on F_planets."
        bridge.ctx.last_state = None
        with pytest.raises(SpaceInvasionAuthError):
            bridge.get_state(include_buildings=False)
        lost_evs2 = bridge.ctx.db.get_runtime_events(kinds=(EVENT_SESSION_LOST,), limit=20)
        assert len(lost_evs2) == 2

        live["login_exc"] = TwoFactorRequiredError("2FA required on relogin")
        with pytest.raises(TwoFactorRequiredError):
            bridge.handle_command({"command": "ensure_session"})
        ev_fail = bridge.ctx.db.get_latest_runtime_event(kinds=(EVENT_SESSION_RELOGIN,))
        assert ev_fail is not None and ev_fail["details"]["result"] == RESULT_FAILED
        assert "2fa" in str(ev_fail["details"]["error"]).lower()
        assert ev_fail["details"]["trigger_command_kind"] == "get_state"
        assert ev_fail["details"]["trigger_requested_page"] == "F_planets"
        assert ev_fail["details"]["pre_recovery_url"] == "https://spaceinvasion.bitmeup.com/portal?retry=1&sid=REDACTED"
        assert "expired on f_planets" in str(ev_fail["details"]["trigger_error"]).lower()

        # 4. Unrecovered direct command (`home_check` with fresh-login disabled) preserves nested `requested_page` & URL.
        bridge.handle_command({"command": "bot_control", "action": "resume"})
        bridge.handle_command({"command": "update_config", "config": {"browser_fresh_login_on_restart": False}})
        live["in_game"] = False
        live["in_game_shell"] = True
        live["fail_requested_page"] = None
        live["fail_url"] = "https://spaceinvasion.bitmeup.com/login?from=home&sid=SECRET_HOME_SID"
        live["fail_error"] = "Home check returned a logged-out internalHome page."
        with pytest.raises(SpaceInvasionAuthError):
            bridge.handle_command({"command": "home_check"})
        lost_evs3 = bridge.ctx.db.get_runtime_events(kinds=(EVENT_SESSION_LOST,), limit=20)
        assert len(lost_evs3) == 3
        lost_home = lost_evs3[-1]
        assert lost_home["source"] == "command"
        assert lost_home["details"]["command_kind"] == "home_check"
        assert lost_home["details"]["requested_page"] == "internalHome"
        assert (
            lost_home["details"]["pre_recovery_url"] == "https://spaceinvasion.bitmeup.com/login?from=home&sid=REDACTED"
        )
        assert "SECRET_HOME_SID" not in repr(lost_home)
    finally:
        bridge.close()


def test_frame_timeout_diag_propagates_to_session_lost_and_relogin_events(
    pg_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`wait_frame_ready` timeout diagnostics flow cleanly into both `session_lost` and `session_relogin` PG events."""
    clear_last_frame_wait_timeout_diag()
    bridge, live = _install_relogin_harness(tmp_path, monkeypatch, pg_dsn=pg_dsn, boot_id="boot-ft-diag")
    now = [500.0]
    monkeypatch.setattr("backend.session.client.time.monotonic", lambda: now[0])
    monkeypatch.setattr("backend.session.client.time.sleep", lambda s: now.__setitem__(0, now[0] + max(0.0, float(s))))

    class _Switch:
        def default_content(self) -> None:
            return None

        def frame(self, _el: object) -> None:
            return None

    class _StuckFrameDriver:
        current_url = "https://uni31.spaceinvasion.bitmeup.com/indexGame.es?sid=SECRET_FRAME_SID"
        switch_to = _Switch()
        page_source = "<html><body></body></html>"

        def find_element(self, *_a: object, **_kw: object) -> object:
            return object()

        def execute_script(self, script: str, *_a: object) -> object:
            if "window.__siNavToken" in script:
                return {
                    "ready": "complete",
                    "href": "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalHome&sid=SECRET_HREF",
                    "token": "stuck|1",
                }
            return None

    orig_factory = bridge.ctx.client_factory

    def _timeout_factory(port: int):
        inner = orig_factory(port)
        orig_read = inner.read_full_snapshot

        def _failing_read(**kw: object) -> GameState:
            if not bool(live["in_game"]):
                note_requested_page("internalWeaponFactory")
                cli = GameBrowserClient(
                    _StuckFrameDriver(),
                    page_limiter=PageViewLimiter(
                        min_delay_range=(0.0, 0.0),
                        max_views_per_minute=2000,
                        clock=lambda: now[0],
                        sleeper=lambda _s: None,
                    ),
                    min_nav_delay=(0.0, 0.0),
                    timeout=0.1,
                )
                cli._wait_frame_ready("F_Hauptframe", expected_action="internalWeaponFactory", nav_token="stuck|1")
            return orig_read(**kw)

        inner.read_full_snapshot = _failing_read  # type: ignore[method-assign]
        return inner

    bridge.ctx.client_factory = _timeout_factory  # type: ignore[assignment]
    try:
        assert bridge.ctx.db is not None
        live["in_game"] = False
        bridge.ctx.last_state = None
        with pytest.raises(SpaceInvasionAuthError, match=r"Timed out waiting for frame F_Hauptframe"):
            bridge.get_state(include_buildings=False)

        lost = bridge.ctx.db.get_latest_runtime_event(kinds=(EVENT_SESSION_LOST,))
        assert lost is not None
        lost_ft = lost["details"].get("frame_timeout_diag")
        assert isinstance(lost_ft, dict)
        assert lost_ft["stage"] == "token_unchanged"
        assert lost_ft["expected_action"] == "internalWeaponFactory"
        assert lost_ft["token_same"] is True
        assert "SECRET_HREF" not in repr(lost)
        assert "sid=REDACTED" in str(lost_ft["href"])
        assert consume_last_frame_wait_timeout_diag() is None

        live["in_game"] = False
        res = bridge.handle_command({"command": "ensure_session"})
        assert res["ok"] is True
        rel = bridge.ctx.db.get_latest_runtime_event(kinds=(EVENT_SESSION_RELOGIN,))
        assert rel is not None
        rel_ft = rel["details"].get("frame_timeout_diag")
        assert isinstance(rel_ft, dict)
        assert rel_ft["stage"] == "token_unchanged"
        assert rel_ft["expected_action"] == "internalWeaponFactory"
    finally:
        clear_last_frame_wait_timeout_diag()
        bridge.close()


def test_game_api_configure_logging_enables_backend_info_without_breaking_handlers() -> None:
    """`bin/game_api` startup logging enables `backend.*` INFO (`frame_wait.slow`) while muting driver chatter."""
    import bin.game_api as game_api_cli

    loggers = ("backend", "urllib3", "selenium", "sqlalchemy", "werkzeug")
    saved = {name: logging.getLogger(name).level for name in loggers}
    try:
        logging.getLogger("backend").setLevel(logging.WARNING)
        logging.getLogger("urllib3").setLevel(logging.DEBUG)
        game_api_cli._configure_api_logging()
        assert logging.getLogger("backend").getEffectiveLevel() == logging.INFO
        for noisy in ("urllib3", "selenium", "sqlalchemy", "werkzeug"):
            assert logging.getLogger(noisy).level == logging.WARNING
    finally:
        for name, level in saved.items():
            logging.getLogger(name).setLevel(level)
