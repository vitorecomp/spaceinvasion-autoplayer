"""Hermetic tests for unchanged-boot `session_relogin` telemetry, 12h bell alert, and adaptive restart scheduling."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import time

import pytest

from backend.core.browser_restart import (
    BROWSER_RESTART_MIN_COOLDOWN_SECONDS,
    EVENT_SESSION_RELOGIN,
    compute_effective_restart_interval_seconds,
    detect_stable_session_lifetime_seconds,
    evaluate_browser_restart_readiness,
    project_daily_restarts,
)
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.core.page_purpose import note_page_views
from backend.runtime.bridge import GameApiBridge
from backend.session.auth import SpaceInvasionAuthError
from backend.session.browser import BrowserLoginResult
from backend.session.limiter import PageViewLimiter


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
            if not bool(live["in_game"]):
                raise SpaceInvasionAuthError("session expired")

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
        bridge_reopened.ctx.db.save_runtime_state(
            {
                "browser_restart_last_login_ts": 0.0,
                "browser_restart_session_loss_ages": [],
            }
        )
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


def test_adaptive_session_lifetime_proactive_restart_scheduling(
    pg_dsn: str,
    tmp_path: Path,
) -> None:
    # Unstable loss ages (> 10 minutes diff) do NOT shorten restart interval.
    assert detect_stable_session_lifetime_seconds((10_800.0,)) is None
    assert detect_stable_session_lifetime_seconds((10_800.0, 9_900.0)) is None
    assert (
        compute_effective_restart_interval_seconds(
            interval_hours=8,
            measured_lifetime_s=None,
            fresh_login_on_restart=True,
        )
        == 28_800.0
    )

    # Stable loss ages (within 10 minutes: 10800s and 10440s) take conservative min - 15m (10440 - 900 = 9540s).
    measured = detect_stable_session_lifetime_seconds((7_000.0, 10_800.0, 10_440.0))
    assert measured == 10_440.0
    eff = compute_effective_restart_interval_seconds(
        interval_hours=8,
        measured_lifetime_s=measured,
        fresh_login_on_restart=True,
    )
    assert eff == 9_540.0

    # Respects shorter user setting, disabled interval_hours=0, and minimum cooldown floor.
    assert (
        compute_effective_restart_interval_seconds(
            interval_hours=2,
            measured_lifetime_s=10_440.0,
            fresh_login_on_restart=True,
        )
        == 7_200.0
    )
    assert (
        compute_effective_restart_interval_seconds(
            interval_hours=0,
            measured_lifetime_s=10_440.0,
            fresh_login_on_restart=True,
        )
        == 0.0
    )
    assert compute_effective_restart_interval_seconds(
        interval_hours=8,
        measured_lifetime_s=1_500.0,
        fresh_login_on_restart=True,
    ) == max(BROWSER_RESTART_MIN_COOLDOWN_SECONDS, 1_500.0 - 900.0)

    anchor_ts = datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc).timestamp()
    now_ts = anchor_ts + 2_000.0
    st = evaluate_browser_restart_readiness(
        now_ts=now_ts,
        boot_ts=anchor_ts,
        timer_anchor_ts=anchor_ts,
        last_restart_ts=anchor_ts,
        last_attempt_ts=anchor_ts,
        last_result="restarted",
        interval_hours=8,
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
        last_login_ts=anchor_ts,
        recent_session_loss_ages_s=(10_800.0, 10_440.0),
    )
    assert st["measured_session_lifetime_seconds"] == 10_440.0
    assert st["effective_interval_seconds"] == 9_540.0
    assert st["last_login_ts"] == round(anchor_ts, 3)
    assert st["session_age_seconds"] == 2_000.0
    assert st["next_restart_ts"] == pytest.approx(anchor_ts + 9_540.0, abs=0.01)
    assert st["daily_schedule_preview"][0]["effective_ts"] == pytest.approx(anchor_ts + 9_540.0, abs=0.01)

    # Quiet hours defer/pull continues to apply on top of the measured adaptive interval.
    q_slots = project_daily_restarts(
        anchor_ts=datetime(2026, 11, 29, 0, 0, tzinfo=timezone.utc).timestamp(),
        interval_hours=8,
        quiet_hours_utc="01:00-07:00",
        count=1,
        restart_in_quiet_hours=False,
        interval_seconds_override=9_540.0,
    )
    assert q_slots[0]["quiet_shifted"] is True
    assert q_slots[0]["in_quiet_window"] is False

    # Persisting stable loss ages through PostgreSQL `runtime_state` surfaces adaptive interval via API.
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
                    "browser_restart_interval_hours": 8,
                    "operator_quiet_hours_utc": "",
                },
            }
        )
        base_anchor = time.time() - 3_000.0
        bridge.ctx.browser_restart.timer_anchor_ts = base_anchor
        bridge.ctx.browser_restart.last_restart_ts = base_anchor
        bridge.ctx.browser_restart.last_login_ts = base_anchor
        bridge.ctx.browser_restart.recent_session_loss_ages_s = (10_800.0, 10_440.0)
        bridge.lifecycle.persist_runtime_state()
        dry = bridge.handle_command({"command": "restart_browser", "dry_run": True})["browser_restart"]
        assert dry["measured_session_lifetime_seconds"] == 10_440.0
        assert dry["effective_interval_seconds"] == 9_540.0
        assert dry["next_restart_ts"] == pytest.approx(base_anchor + 9_540.0, abs=1.0)
        assert isinstance(dry["session_age_seconds"], float)
    finally:
        bridge.close()
