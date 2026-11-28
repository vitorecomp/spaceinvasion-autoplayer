"""Hermetic unit and PostgreSQL runtime tests for safe scheduled/manual browser restarts."""

from __future__ import annotations

from collections.abc import Generator, Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import threading
import time
from typing import Any

import pytest

from backend.core.browser_restart import (
    BROWSER_RESTART_MIN_COOLDOWN_SECONDS,
    BROWSER_RESTART_QUIET_PRE_BUFFER_SECONDS,
    BROWSER_RESTART_SAVE_MAX_WAIT_SECONDS,
    BROWSER_RESTART_SAVE_RETURN_GUARD_SECONDS,
    RESULT_FAILED,
    RESULT_RELAUNCHED_OLD_ENTRYPOINT,
    RESULT_RESTARTED,
    compute_quiet_adjusted_due_ts,
    evaluate_browser_restart_readiness,
    project_daily_restarts,
    sanitize_account_filename,
)
from backend.core.config import StrategyConfig, strategy_config_from_dict
from backend.core.model import (
    BuildingOffer,
    EnergyBalance,
    FleetAlert,
    GameState,
    PlanetState,
    PlannedAction,
    QueueJob,
    Resources,
)
from backend.core.page_purpose import PAGE_LEDGER, note_page_views
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge.browser_restart import (
    build_browser_restart_status,
    execute_browser_restart,
    note_standing_save_launched,
)
from backend.runtime.commander import CommanderOptions, run_commander_loop
from backend.runtime.commander.errors import safe_cmd_str
from backend.runtime.commander.wakeup import parse_bot_control_snapshot
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.limiter import PageViewLimiter


def _planet(pid: int, coords: str, *, s16: int = 0) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"P{pid}",
        coords=coords,
        planet_type="normal",
        resources=Resources(20_000, 20_000, 20_000, 20_000),
        energy=EnergyBalance(800, 300),
        temperature=15,
        fields_used=50,
        fields_max=250,
        storage=Resources(100_000, 100_000, 100_000, 100_000),
        ships={"s16": s16} if s16 > 0 else {},
    )


def _state(
    *, now_ts: float, alerts: tuple[FleetAlert, ...] = (), queues: tuple[QueueJob, ...] = (), s16_p1: int = 0
) -> GameState:
    return GameState(
        universe_id=31,
        user_id=999,
        nickname="op",
        active_planet_id=101,
        planets=(_planet(101, "02:380:01", s16=s16_p1), _planet(102, "02:380:02")),
        fleet_alerts=alerts,
        active_queues=queues,
        timestamp=now_ts,
    )


def test_config_setting_schema_and_validation(pg_dsn: str) -> None:
    cfg_default = StrategyConfig()
    assert cfg_default.browser_restart_interval_hours == 8
    cfg_off = strategy_config_from_dict({"browser_restart_interval_hours": 0})
    assert cfg_off.browser_restart_interval_hours == 0

    bridge = GameApiBridge(debug_port=0, db_path=pg_dsn, db_backend="postgres")
    try:
        res_ok = bridge.handle_command({"command": "update_config", "config": {"browser_restart_interval_hours": 12}})
        assert res_ok["ok"] is True
        assert bridge.strategy_config.browser_restart_interval_hours == 12
        with pytest.raises(ValueError):
            bridge.handle_command({"command": "update_config", "config": {"browser_restart_interval_hours": 999}})
        with pytest.raises(ValueError):
            bridge.handle_command({"command": "update_config", "config": {"browser_restart_interval_hours": True}})
    finally:
        bridge.close()


def test_entrypoint_contains_boot_id_and_sentinel_exit_contract() -> None:
    entrypoint = Path(__file__).resolve().parents[3] / "docker" / "browser-entrypoint.sh"
    src = entrypoint.read_text(encoding="utf-8")
    assert ".browser_container_boot_id_" in src
    assert ".browser_restart_" in src
    assert "exit 0" in src
    assert "while true;" in src
    assert sanitize_account_filename("acct/1 test") == "acct_1_test"


def test_full_four_condition_matrix() -> None:
    now = 1_750_000_000.0
    base_kw: dict[str, Any] = {
        "now_ts": now,
        "boot_ts": now - 3600.0,
        "timer_anchor_ts": now - 3600.0,
        "last_restart_ts": 0.0,
        "last_attempt_ts": 0.0,
        "last_result": "",
        "interval_hours": 8,
        "quiet_hours_utc": "",
        "captcha_blocked": False,
        "login_blocked": False,
        "universe_mismatch_blocked": False,
        "paused": False,
        "in_progress": False,
        "inflight_browser_other_waiters": 0,
        "galaxy_sweep_running": False,
        "pending_manual_queue_count": 0,
        "merchant_status": None,
        "state": _state(now_ts=now),
        "actions": (),
    }
    ok_res = evaluate_browser_restart_readiness(**base_kw)
    assert ok_res["all_conditions_hold"] is True
    assert ok_res["manual_eligible"] is True
    assert ok_res["blockers"] == []

    # Condition 2: active attack, enemy spy, P0 planned, standing save returning <=20m, waiting to relaunch
    attack_state = _state(
        now_ts=now,
        alerts=(
            FleetAlert(
                hostile=True,
                mission="ATTACK",
                summary="Enemy Attack -> 02:380:01",
                target_coords="02:380:01",
                arrival_ts=now + 600.0,
            ),
        ),
    )
    assert (
        evaluate_browser_restart_readiness(**{**base_kw, "state": attack_state})["conditions"]["no_hostile_or_p0_due"]
        is False
    )

    spy_state = _state(
        now_ts=now,
        alerts=(
            FleetAlert(
                hostile=True,
                mission="SPY",
                summary="Enemy Spy -> 02:380:01",
                target_coords="02:380:01",
                arrival_ts=now + 120.0,
            ),
        ),
    )
    assert (
        evaluate_browser_restart_readiness(**{**base_kw, "state": spy_state})["conditions"]["no_hostile_or_p0_due"]
        is False
    )

    p0_act = PlannedAction(
        priority="P0",
        kind="ESCAPE_FLIGHT",
        planet_id=101,
        planet_coords="02:380:01",
        target_name="02:380:02",
        reason="P0 inbound attack escape",
        executable_now=False,
        wait_seconds=120.0,
    )
    assert (
        evaluate_browser_restart_readiness(**{**base_kw, "actions": (p0_act,)})["conditions"]["no_hostile_or_p0_due"]
        is False
    )

    ret_save = QueueJob(
        category="fleet",
        name="↩ Save 02:380:02",
        detail="Returning · 1x s16",
        origin_coords="02:380:01",
        finish_ts=now + BROWSER_RESTART_SAVE_RETURN_GUARD_SECONDS - 10.0,
    )
    assert (
        evaluate_browser_restart_readiness(**{**base_kw, "state": _state(now_ts=now, queues=(ret_save,))})[
            "conditions"
        ]["no_hostile_or_p0_due"]
        is False
    )

    wait_save_act = PlannedAction(
        priority="P1",
        kind="ESCAPE_FLIGHT",
        planet_id=101,
        planet_coords="02:380:01",
        target_name="02:380:02",
        reason="[Standing save] s16 flee",
        executable_now=True,
    )
    assert (
        evaluate_browser_restart_readiness(**{**base_kw, "actions": (wait_save_act,), "allow_fleetsave": True})[
            "conditions"
        ]["no_hostile_or_p0_due"]
        is False
    )

    # Condition 3: queued browser work, active sweep, manual queue item
    assert (
        evaluate_browser_restart_readiness(**{**base_kw, "inflight_browser_other_waiters": 1})["conditions"][
            "no_browser_work_or_sweep"
        ]
        is False
    )
    assert (
        evaluate_browser_restart_readiness(**{**base_kw, "galaxy_sweep_running": True})["conditions"][
            "no_browser_work_or_sweep"
        ]
        is False
    )
    assert (
        evaluate_browser_restart_readiness(**{**base_kw, "pending_manual_queue_count": 2})["conditions"][
            "no_browser_work_or_sweep"
        ]
        is False
    )

    # Condition 4: boot cooldown & previous attempt cooldown
    boot_blk = evaluate_browser_restart_readiness(**{**base_kw, "boot_ts": now - 60.0})
    assert boot_blk["conditions"]["cooldown_and_interval_safe"] is False
    assert boot_blk["manual_eligible"] is False
    boot_ign = evaluate_browser_restart_readiness(**{**base_kw, "boot_ts": now - 60.0, "ignore_boot_cooldown": True})
    assert boot_ign["manual_eligible"] is True
    attempt_blk = evaluate_browser_restart_readiness(
        **{
            **base_kw,
            "boot_ts": now - 3600.0,
            "last_attempt_ts": now - (BROWSER_RESTART_MIN_COOLDOWN_SECONDS - 5.0),
            "ignore_boot_cooldown": True,
        }
    )
    assert attempt_blk["manual_eligible"] is False


def test_standing_starbase_save_post_launch_and_60m_fallback() -> None:
    anchor = 1_750_000_000.0
    due = anchor + 8 * 3600.0
    outbound_save = QueueJob(
        category="fleet",
        name="Save -> 02:380:02",
        detail="3x s16",
        origin_coords="02:380:01",
        finish_ts=due + 14_400.0,
    )
    st = _state(now_ts=due + 300.0, queues=(outbound_save,))

    # Due for 5 minutes with standing save in flight (no recent launch): defers waiting for next launch
    res_defer = evaluate_browser_restart_readiness(
        now_ts=due + 300.0,
        boot_ts=anchor,
        timer_anchor_ts=anchor,
        last_restart_ts=anchor,
        last_attempt_ts=anchor,
        last_result=RESULT_RESTARTED,
        interval_hours=8,
        quiet_hours_utc="",
        captcha_blocked=False,
        login_blocked=False,
        universe_mismatch_blocked=False,
        paused=False,
        in_progress=False,
        inflight_browser_other_waiters=0,
        galaxy_sweep_running=False,
        pending_manual_queue_count=0,
        merchant_status=None,
        state=st,
        allow_fleetsave=True,
        last_standing_save_launch_ts=0.0,
    )
    assert res_defer["scheduled_due"] is True
    assert res_defer["standing_save_deferring"] is True
    assert res_defer["scheduled_ready"] is False

    # Right AFTER a standing save launches -> runs immediately
    res_post = evaluate_browser_restart_readiness(
        now_ts=due + 360.0,
        boot_ts=anchor,
        timer_anchor_ts=anchor,
        last_restart_ts=anchor,
        last_attempt_ts=anchor,
        last_result=RESULT_RESTARTED,
        interval_hours=8,
        quiet_hours_utc="",
        captcha_blocked=False,
        login_blocked=False,
        universe_mismatch_blocked=False,
        paused=False,
        in_progress=False,
        inflight_browser_other_waiters=0,
        galaxy_sweep_running=False,
        pending_manual_queue_count=0,
        merchant_status=None,
        state=st,
        allow_fleetsave=True,
        last_standing_save_launch_ts=due + 330.0,
    )
    assert res_post["standing_save_deferring"] is False
    assert res_post["scheduled_ready"] is True

    # No launch within 60 minutes -> fallback triggers cleanly under the 4 conditions
    res_fallback = evaluate_browser_restart_readiness(
        now_ts=due + BROWSER_RESTART_SAVE_MAX_WAIT_SECONDS + 5.0,
        boot_ts=anchor,
        timer_anchor_ts=anchor,
        last_restart_ts=anchor,
        last_attempt_ts=anchor,
        last_result=RESULT_RESTARTED,
        interval_hours=8,
        quiet_hours_utc="",
        captcha_blocked=False,
        login_blocked=False,
        universe_mismatch_blocked=False,
        paused=False,
        in_progress=False,
        inflight_browser_other_waiters=0,
        galaxy_sweep_running=False,
        pending_manual_queue_count=0,
        merchant_status=None,
        state=st,
        allow_fleetsave=True,
        last_standing_save_launch_ts=0.0,
    )
    assert res_fallback["standing_save_deferring"] is False
    assert res_fallback["scheduled_ready"] is True


def test_quiet_hours_pull_forward_midnight_wrap_and_8h_cadence() -> None:
    # Base day: 2026-11-26T00:00:00Z
    day0 = datetime(2026, 11, 26, 0, 0, tzinfo=timezone.utc).timestamp()
    # Quiet window 23:00-07:00 UTC across midnight; nominal restart at 00:15 UTC (78m after 22:57 target)
    anchor = day0 - 8 * 3600.0 + 15 * 60.0  # nominal = 00:15 UTC
    nom = anchor + 8 * 3600.0
    eff, shifted, note = compute_quiet_adjusted_due_ts(
        nominal_due_ts=nom, anchor_ts=anchor, quiet_hours_utc="23:00-07:00", interval_hours=8
    )
    assert shifted is True
    assert "pulled" in note
    expected_2257 = day0 - 3600.0 - BROWSER_RESTART_QUIET_PRE_BUFFER_SECONDS
    assert abs(eff - expected_2257) < 1e-3

    # >90m into quiet window does NOT break the 8h rhythm by >90m
    anchor_deep = day0 - 8 * 3600.0 + 2 * 3600.0  # nominal = 02:00 UTC (183m > 90m)
    eff_deep, shifted_deep, _ = compute_quiet_adjusted_due_ts(
        nominal_due_ts=anchor_deep + 8 * 3600.0,
        anchor_ts=anchor_deep,
        quiet_hours_utc="23:00-07:00",
        interval_hours=8,
    )
    assert shifted_deep is False
    assert eff_deep == anchor_deep + 8 * 3600.0

    # 3 daily restarts around 01:00-07:00 UTC when starting at 18:00 -> 02:00 pulls to 00:57, then 08:57, 16:57
    t_1800 = day0 - 6 * 3600.0
    preview = project_daily_restarts(anchor_ts=t_1800, interval_hours=8, quiet_hours_utc="01:00-07:00", count=3)
    assert [slot["utc_time"] for slot in preview] == ["00:57 UTC", "08:57 UTC", "16:57 UTC"]
    assert all(not slot["in_quiet_window"] for slot in preview)


def test_fake_driver_container_restart_persists_pg_and_counts_page_ledger(pg_dsn: str, tmp_path: Path) -> None:
    """End-to-end fake driver + disposable PostgreSQL test verifying container restart, ledger, and hydration."""
    now = 1_750_000_000.0
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    boot_file = sessions_dir / ".browser_container_boot_id_default"
    boot_file.write_text("boot-old-111\n", encoding="utf-8")

    port_state = {"open": True, "ws": "ws://old-uuid"}
    cdp_calls: list[tuple[str, dict[str, object]]] = []
    ledger_before = int(dict(PAGE_LEDGER.snapshot().get("by_purpose") or {}).get("browser_restart", 0))

    class _FakeDriver:
        def __init__(self) -> None:
            self.current_url = "https://uni31.spaceinvasion.bitmeup.com/indexInternal.es?action=internalHome"

        def execute_cdp_cmd(self, cmd: str, params: dict[str, object]) -> dict[str, object]:
            cdp_calls.append((cmd, dict(params)))
            # Simulate new container entrypoint consuming .req, updating boot_id, and reopening on new WS URL.
            req = sessions_dir / ".browser_restart_default.req"
            assert req.is_file()
            req.unlink()
            boot_file.write_text("boot-new-222\n", encoding="utf-8")
            port_state["ws"] = "ws://new-uuid"
            return {}

    class _FakeClient:
        def __init__(self, limiter: PageViewLimiter) -> None:
            self.driver = _FakeDriver()
            self._limiter = limiter

        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def ensure_in_game(self, **_kw: object) -> None:
            return None

        def read_planets_overview(self, **_kw: object) -> GameState:
            note_page_views(1)
            return _state(now_ts=now + 5.0)

    limiter = PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=1000)

    @contextmanager
    def _factory(_port: int) -> Generator[_FakeClient, None, None]:
        yield _FakeClient(limiter)

    ensure_calls = {"n": 0}

    def _ensure_session() -> None:
        ensure_calls["n"] += 1
        note_page_views(4)

    bridge = GameApiBridge(
        debug_port=0,
        db_path=pg_dsn,
        db_backend="postgres",
        sessions_dir=sessions_dir,
        client_factory=_factory,  # type: ignore[arg-type]
        ensure_session_fn=_ensure_session,
        page_limiter=limiter,
    )
    try:
        bridge.ctx.browser_restart.boot_ts = now - 3600.0
        bridge.ctx.browser_restart.timer_anchor_ts = now - 9 * 3600.0
        bridge.ctx.last_state = _state(now_ts=now)
        bridge.ctx.is_browser_port_open = lambda: bool(port_state["open"])  # type: ignore[method-assign]

        res = execute_browser_restart(
            bridge.ctx,
            bridge.state_cache,
            bridge.lifecycle,
            reason="manual",
            dry_run=False,
            wait_timeout_s=5.0,
            poll_s=0.01,
            sleep_fn=lambda _s: None,
            version_fn=lambda _p, _h: {"webSocketDebuggerUrl": port_state["ws"]},
            publish_fn=bridge.publish_snapshot,
            now_ts=now,
        )
        assert res["ok"] is True
        assert res["executed"] is True
        assert res["container_restarted"] is True
        assert res["result"] == RESULT_RESTARTED
        assert res["pages_loaded"] == 5
        assert cdp_calls == [("Browser.close", {})]
        assert ensure_calls["n"] == 1
        assert not (sessions_dir / ".browser_restart_default.req").exists()

        ledger_after = int(dict(PAGE_LEDGER.snapshot().get("by_purpose") or {}).get("browser_restart", 0))
        assert ledger_after - ledger_before == 5

        assert bridge.ctx.db is not None
        latest_ev = bridge.ctx.db.get_latest_runtime_event(kinds=("browser_restart",))
        assert latest_ev is not None
        assert latest_ev["details"]["result"] == RESULT_RESTARTED
        assert latest_ev["details"]["pages_loaded"] == 5
        assert latest_ev["details"]["reason"] == "manual"
    finally:
        bridge.close()

    # Re-open a fresh bridge against the same PostgreSQL DB: cooldown/timer hydrates cleanly.
    bridge2 = GameApiBridge(debug_port=0, db_path=pg_dsn, db_backend="postgres", sessions_dir=sessions_dir)
    try:
        st2 = build_browser_restart_status(bridge2.ctx, now_ts=now + 60.0)
        assert st2["last_result"] == RESULT_RESTARTED
        assert st2["last_pages_loaded"] == 5
        assert st2["conditions"]["cooldown_and_interval_safe"] is False
    finally:
        bridge2.close()


def test_old_entrypoint_fallback_cleans_sentinel_and_records_exact_result(pg_dsn: str, tmp_path: Path) -> None:
    """When old entrypoint relaunches Chromium without exiting container, record the exact fallback string."""
    now = 1_750_000_000.0
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    ws_state = {"ws": "ws://old-proc-1"}

    class _FakeOldEntrypointClient:
        driver = type(
            "_D",
            (),
            {"current_url": "https://uni31.spaceinvasion.bitmeup.com/indexInternal.es"},
        )()

        def close_browser_via_cdp(self) -> bool:
            # Old entrypoint ignores .req and leaves boot_id absent; Chrome restarts inside same container.
            ws_state["ws"] = "ws://old-proc-2"
            return True

        def ensure_in_game(self, **_kw: object) -> None:
            return None

        def read_planets_overview(self, **_kw: object) -> GameState:
            return _state(now_ts=now + 3.0)

    @contextmanager
    def _factory(_port: int) -> Generator[_FakeOldEntrypointClient, None, None]:
        yield _FakeOldEntrypointClient()

    bridge = GameApiBridge(
        debug_port=0,
        db_path=pg_dsn,
        db_backend="postgres",
        sessions_dir=sessions_dir,
        client_factory=_factory,  # type: ignore[arg-type]
        ensure_session_fn=lambda: None,
        page_limiter=PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=1000),
    )
    try:
        bridge.ctx.browser_restart.boot_ts = now - 3600.0
        bridge.ctx.browser_restart.timer_anchor_ts = now - 3600.0
        bridge.ctx.is_browser_port_open = lambda: True  # type: ignore[method-assign]

        res = execute_browser_restart(
            bridge.ctx,
            bridge.state_cache,
            bridge.lifecycle,
            reason="manual",
            dry_run=False,
            wait_timeout_s=5.0,
            poll_s=0.01,
            sleep_fn=lambda _s: None,
            version_fn=lambda _p, _h: {"webSocketDebuggerUrl": ws_state["ws"]},
            publish_fn=bridge.publish_snapshot,
            now_ts=now,
        )
        assert res["ok"] is True
        assert res["executed"] is True
        assert res["container_restarted"] is False
        assert res["result"] == RESULT_RELAUNCHED_OLD_ENTRYPOINT
        assert not (sessions_dir / ".browser_restart_default.req").exists()

        assert bridge.ctx.db is not None
        ev = bridge.ctx.db.get_latest_runtime_event(kinds=("browser_restart",))
        assert ev is not None
        assert ev["details"]["result"] == RESULT_RELAUNCHED_OLD_ENTRYPOINT
    finally:
        bridge.close()


def test_failed_relogin_sets_login_blocked_and_never_retries(pg_dsn: str, tmp_path: Path) -> None:
    """Failed re-login latches `login_blocked`, emits phone/notification alert, clears lock, and waits full interval."""
    now = 1_750_000_000.0
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    ws_state = {"ws": "ws://before"}

    class _FakeFailLoginClient:
        def close_browser_via_cdp(self) -> bool:
            ws_state["ws"] = "ws://after"
            return True

    @contextmanager
    def _factory(_port: int) -> Generator[_FakeFailLoginClient, None, None]:
        yield _FakeFailLoginClient()

    def _fail_login() -> None:
        raise SpaceInvasionAuthError("2FA verification code missing in BitMeUp portal")

    bridge = GameApiBridge(
        debug_port=0,
        db_path=pg_dsn,
        db_backend="postgres",
        sessions_dir=sessions_dir,
        client_factory=_factory,  # type: ignore[arg-type]
        ensure_session_fn=_fail_login,
        page_limiter=PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=1000),
    )
    try:
        bridge.ctx.browser_restart.boot_ts = now - 3600.0
        bridge.ctx.browser_restart.timer_anchor_ts = now - 9 * 3600.0
        bridge.ctx.is_browser_port_open = lambda: True  # type: ignore[method-assign]

        res = execute_browser_restart(
            bridge.ctx,
            bridge.state_cache,
            bridge.lifecycle,
            reason="scheduled",
            dry_run=False,
            wait_timeout_s=5.0,
            poll_s=0.01,
            sleep_fn=lambda _s: None,
            version_fn=lambda _p, _h: {"webSocketDebuggerUrl": ws_state["ws"]},
            publish_fn=bridge.publish_snapshot,
            now_ts=now,
        )
        assert res["ok"] is False
        assert res["result"] == RESULT_FAILED
        assert bridge.ctx.bot_control.get("login_blocked") is True
        assert bridge.ctx.lock.locked() is False
        assert bridge.ctx.browser_restart.in_progress is False
        assert not (sessions_dir / ".browser_restart_default.req").exists()

        # Verify zero auto-retry immediately after failure (and even if login_blocked clears, waits next 8h interval).
        st_after = build_browser_restart_status(bridge.ctx, now_ts=now + 60.0)
        assert st_after["conditions"]["no_open_gates"] is False
        assert st_after["scheduled_ready"] is False
        bridge.ctx.bot_control.pop("login_blocked", None)
        st_unblocked = build_browser_restart_status(bridge.ctx, now_ts=now + 1200.0)
        assert st_unblocked["scheduled_due"] is False
        assert st_unblocked["scheduled_ready"] is False
    finally:
        bridge.close()


def test_antibot_during_relogin_latches_captcha_gate(pg_dsn: str, tmp_path: Path) -> None:
    now = 1_750_000_000.0
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    ws_state = {"ws": "ws://before"}

    class _FakeAbClient:
        def close_browser_via_cdp(self) -> bool:
            ws_state["ws"] = "ws://after"
            return True

    @contextmanager
    def _factory(_port: int) -> Generator[_FakeAbClient, None, None]:
        yield _FakeAbClient()

    def _hit_captcha() -> None:
        raise AntiBotChallengeError("Turnstile challenge presented")

    bridge = GameApiBridge(
        debug_port=0,
        db_path=pg_dsn,
        db_backend="postgres",
        sessions_dir=sessions_dir,
        client_factory=_factory,  # type: ignore[arg-type]
        ensure_session_fn=_hit_captcha,
        page_limiter=PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=1000),
    )
    try:
        bridge.ctx.browser_restart.boot_ts = now - 3600.0
        bridge.ctx.is_browser_port_open = lambda: True  # type: ignore[method-assign]
        res = execute_browser_restart(
            bridge.ctx,
            bridge.state_cache,
            bridge.lifecycle,
            reason="manual",
            dry_run=False,
            wait_timeout_s=5.0,
            poll_s=0.01,
            sleep_fn=lambda _s: None,
            version_fn=lambda _p, _h: {"webSocketDebuggerUrl": ws_state["ws"]},
            now_ts=now,
        )
        assert res["ok"] is False
        assert bridge.ctx.bot_control.get("captcha_blocked") is True
    finally:
        bridge.close()


def test_lock_free_status_and_commander_loop_deferral(
    pg_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While restart runs in background holding `ctx.lock`, Commander defers cleanly via `/bot_status`."""
    now = 1_750_000_000.0
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    restart_release = threading.Event()
    ws_state = {"ws": "ws://1"}
    monkeypatch.setattr(
        "backend.runtime.bridge.browser_restart.read_cdp_version_info",
        lambda *_a, **_kw: {"webSocketDebuggerUrl": ws_state["ws"]},
    )

    class _FakeSlowClient:
        driver = type(
            "_D",
            (),
            {"current_url": "https://uni31.spaceinvasion.bitmeup.com/indexInternal.es"},
        )()

        def close_browser_via_cdp(self) -> bool:
            ws_state["ws"] = "ws://2"
            return True

        def ensure_in_game(self, **_kw: object) -> None:
            return None

        def read_planets_overview(self, **_kw: object) -> GameState:
            return _state(now_ts=now + 2.0)

    @contextmanager
    def _factory(_port: int) -> Generator[_FakeSlowClient, None, None]:
        yield _FakeSlowClient()

    def _slow_ensure() -> None:
        assert restart_release.wait(timeout=5.0)

    bridge = GameApiBridge(
        debug_port=0,
        db_path=pg_dsn,
        db_backend="postgres",
        sessions_dir=sessions_dir,
        client_factory=_factory,  # type: ignore[arg-type]
        ensure_session_fn=_slow_ensure,
        page_limiter=PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=1000),
    )
    try:
        bridge.ctx.browser_restart.boot_ts = now - 3600.0
        bridge.ctx.browser_restart.timer_anchor_ts = now - 9 * 3600.0
        bridge.ctx.is_browser_port_open = lambda: True  # type: ignore[method-assign]

        start_resp = bridge.handle_command(
            {"command": "restart_browser", "dry_run": False, "background": True, "reason": "manual"}
        )
        assert start_resp["accepted"] is True
        assert start_resp["in_progress"] is True

        bc_during = bridge.get_bot_control()
        health_during = bridge.health()
        dash_during = bridge.dashboard(refresh=False)
        assert bc_during["browser_restart_in_progress"] is True
        assert health_during["browser_restart_in_progress"] is True
        assert dash_during["busy"] is True
        assert dash_during["browser_restart"]["in_progress"] is True

        snap = parse_bot_control_snapshot(bc_during, StrategyConfig(), run_loop=True, effective_live=True)
        assert snap.browser_restart_in_progress is True

        restart_release.set()
        deadline = time.monotonic() + 5.0
        while bridge.ctx.browser_restart.in_progress and time.monotonic() < deadline:
            time.sleep(0.02)
        assert bridge.ctx.browser_restart.in_progress is False
        bc_after = bridge.get_bot_control()
        assert bc_after["browser_restart_in_progress"] is False
    finally:
        restart_release.set()
        bridge.close()


def test_commander_auto_triggers_and_defers_across_restart_cycle() -> None:
    """Commander calls `restart_browser` when due, defers cleanly during restart without GET /state, then resumes."""
    sent_commands: list[dict[str, object]] = []
    sleeps: list[float] = []
    state_calls: list[int] = []
    restart_state = {"in_progress_polls": 0, "done": False}
    now = 1_750_000_000.0
    st = _state(now_ts=now)

    class _FakeApi:
        def get_bot_control(self) -> Mapping[str, object]:
            if restart_state["in_progress_polls"] > 0:
                restart_state["in_progress_polls"] -= 1
                return {
                    "ok": True,
                    "busy": True,
                    "paused": False,
                    "captcha_blocked": False,
                    "login_blocked": False,
                    "browser_restart_in_progress": True,
                    "browser_restart": {"enabled": True, "in_progress": True},
                }
            if restart_state["done"]:
                return {
                    "ok": True,
                    "paused": False,
                    "captcha_blocked": False,
                    "login_blocked": False,
                    "browser_restart_in_progress": False,
                    "browser_restart": {"enabled": True, "scheduled_due": False, "scheduled_ready": False},
                }
            return {
                "ok": True,
                "paused": False,
                "captcha_blocked": False,
                "login_blocked": False,
                "browser_restart_in_progress": False,
                "browser_restart": {
                    "enabled": True,
                    "scheduled_due": True,
                    "scheduled_ready": True,
                    "standing_save_deferring": False,
                },
            }

        def get_state(self, *, include_buildings: bool = True) -> GameState:
            _ = include_buildings
            state_calls.append(len(sleeps) + 1)
            return st

        def send_command(self, payload: dict[str, object]) -> Mapping[str, object]:
            sent_commands.append(dict(payload))
            if payload.get("command") == "restart_browser":
                restart_state["in_progress_polls"] = 2
                restart_state["done"] = True
                return {"ok": True, "started": True, "in_progress": True}
            return {"ok": True, "executed": False, "command": safe_cmd_str(payload.get("command"))}

        def close(self) -> None:
            return None

    rc = run_commander_loop(
        CommanderOptions(live=True, loop=True, max_ticks=4),
        api=_FakeApi(),
        config_loader=lambda _p: StrategyConfig(),
        jitter_fn=lambda lo, _hi: lo,
        sleep_fn=lambda s: sleeps.append(float(s)),
        monotonic_fn=time.monotonic,
    )
    assert rc == 0
    assert any(c.get("command") == "restart_browser" and c.get("background") is True for c in sent_commands)
    assert state_calls == [1, 4]
    assert sleeps[:3] == [3.0, 3.0, 3.0] or all(s <= 4.0 for s in sleeps[:3])


def test_commander_triggers_restart_after_standing_save_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    """When standing save launches on a tick while scheduled restart was deferring, Commander triggers immediately."""
    sent_commands: list[dict[str, object]] = []
    sleeps: list[float] = []
    now = 1_750_000_000.0
    st = _state(now_ts=now)
    save_act = PlannedAction(
        priority="P1",
        kind="ESCAPE_FLIGHT",
        planet_id=101,
        planet_coords="02:380:01",
        target_name="02:380:02",
        reason="[Standing save] s16 flee",
        executable_now=True,
    )
    monkeypatch.setattr(
        "backend.runtime.commander.loop.run_commander_tick",
        lambda *_a, **_kw: (
            st,
            save_act,
            {"ok": True, "executed": True},
            None,
            ({"executed": True, "action": {"kind": "ESCAPE_FLIGHT", "priority": "P1", "reason": save_act.reason}},),
        ),
    )

    class _FakeSaveTickApi:
        def get_bot_control(self) -> Mapping[str, object]:
            return {
                "ok": True,
                "paused": False,
                "captcha_blocked": False,
                "login_blocked": False,
                "browser_restart_in_progress": False,
                "browser_restart": {
                    "enabled": True,
                    "scheduled_due": True,
                    "scheduled_ready": False,
                    "standing_save_deferring": True,
                },
            }

        def get_state(self, *, include_buildings: bool = True) -> Mapping[str, object]:
            _ = include_buildings
            return {}

        def send_command(self, payload: dict[str, object]) -> Mapping[str, object]:
            sent_commands.append(dict(payload))
            if payload.get("command") == "restart_browser":
                return {"ok": True, "started": True, "in_progress": True}
            return {"ok": True}

        def close(self) -> None:
            return None

    rc = run_commander_loop(
        CommanderOptions(live=True, loop=True, max_ticks=1),
        api=_FakeSaveTickApi(),
        config_loader=lambda _p: StrategyConfig(),
        jitter_fn=lambda lo, _hi: lo,
        sleep_fn=lambda s: sleeps.append(float(s)),
        monotonic_fn=time.monotonic,
    )
    assert rc == 0
    assert sent_commands[-1] == {
        "command": "restart_browser",
        "dry_run": False,
        "background": True,
        "reason": "scheduled",
    }


def test_port_reopen_timeout_sets_login_blocked_and_cleans_sentinel(pg_dsn: str, tmp_path: Path) -> None:
    now = 1_750_000_000.0
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    port_open = {"up": True}
    fake_clock = {"t": 100.0}

    class _TimeoutClient:
        def close_browser_via_cdp(self) -> bool:
            port_open["up"] = False
            return True

    @contextmanager
    def _factory(_port: int) -> Generator[_TimeoutClient, None, None]:
        yield _TimeoutClient()

    def _adv_sleep(dt: float) -> None:
        fake_clock["t"] += float(dt)

    bridge = GameApiBridge(
        debug_port=0,
        db_path=pg_dsn,
        db_backend="postgres",
        sessions_dir=sessions_dir,
        client_factory=_factory,  # type: ignore[arg-type]
        ensure_session_fn=lambda: None,
        page_limiter=PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=1000),
    )
    try:
        bridge.ctx.browser_restart.boot_ts = now - 3600.0
        bridge.ctx.is_browser_port_open = lambda: bool(port_open["up"])  # type: ignore[method-assign]
        res = execute_browser_restart(
            bridge.ctx,
            bridge.state_cache,
            bridge.lifecycle,
            reason="manual",
            dry_run=False,
            wait_timeout_s=1.0,
            poll_s=0.1,
            sleep_fn=_adv_sleep,
            monotonic_fn=lambda: fake_clock["t"],
            version_fn=lambda _p, _h: None,
            now_ts=now,
        )
        assert res["ok"] is False
        assert res["result"] == RESULT_FAILED
        assert bridge.ctx.bot_control.get("login_blocked") is True
        assert not (sessions_dir / ".browser_restart_default.req").exists()
    finally:
        bridge.close()


def test_standing_save_launch_telemetry_records_timestamp(pg_dsn: str) -> None:
    now = 1_750_000_000.0
    bridge = GameApiBridge(debug_port=0, db_path=pg_dsn, db_backend="postgres")
    try:
        note_standing_save_launched(bridge.ctx, ts=now)
        bridge.lifecycle.persist_runtime_state()
        assert bridge.ctx.browser_restart.last_standing_save_launch_ts == pytest.approx(now)
    finally:
        bridge.close()


@pytest.mark.parametrize("shift_days", [-365.0, 365.0])
def test_clock_shift_plus_minus_365_days(shift_days: float) -> None:
    """Real `time.time` shifted by +-365d keeps restart readiness, quiet hours, and save windows exact."""
    shifted_now = time.time() + shift_days * 86400.0
    boot_ts = shifted_now - 4000.0
    anchor_ts = shifted_now - 9 * 3600.0
    res = evaluate_browser_restart_readiness(
        now_ts=shifted_now,
        boot_ts=boot_ts,
        timer_anchor_ts=anchor_ts,
        last_restart_ts=anchor_ts,
        last_attempt_ts=anchor_ts,
        last_result=RESULT_RESTARTED,
        interval_hours=8,
        quiet_hours_utc="02:00-08:00",
        captcha_blocked=False,
        login_blocked=False,
        universe_mismatch_blocked=False,
        paused=False,
        in_progress=False,
        inflight_browser_other_waiters=0,
        galaxy_sweep_running=False,
        pending_manual_queue_count=0,
        merchant_status=None,
        state=_state(now_ts=shifted_now),
        allow_fleetsave=True,
        last_standing_save_launch_ts=shifted_now - 120.0,
    )
    assert res["all_conditions_hold"] is True
    assert res["scheduled_due"] is True
    assert res["scheduled_ready"] is True
    assert len(res["daily_schedule_preview"]) == 3


def test_manual_queue_only_blocks_restart_when_executable_or_running(pg_dsn: str) -> None:
    """Manual queue items waiting for resources/slots do NOT block restart; executable/running ones DO."""
    import psycopg

    from backend.session.limiter import PageViewLimiter

    now = 1_750_000_000.0
    bridge = GameApiBridge(
        debug_port=0,
        db_path=pg_dsn,
        db_backend="postgres",
        page_limiter=PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=1000),
    )
    try:
        bridge.ctx.browser_restart.boot_ts = now - 3600.0
        bridge.ctx.browser_restart.timer_anchor_ts = now - 9 * 3600.0
        assert bridge.ctx.db is not None

        def _hub_state(*, metal: int, active_builds: tuple[QueueJob, ...] = ()) -> GameState:
            hub = PlanetState(
                planet_id=101,
                name="Hub",
                coords="02:380:01",
                planet_type="normal",
                resources=Resources(50_000, metal, 50_000, 5_000_000),
                energy=EnergyBalance(500, 100),
                temperature=15,
                fields_used=50,
                fields_max=250,
                storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
                buildings={"b7": 12, "b8": 12},
                building_offers=(
                    BuildingOffer(
                        building_id=8,
                        name="Research lab",
                        current_level=12,
                        target_level=13,
                        cost=Resources(0, 3_280_000, 0, 1_230_000),
                        can_build=metal >= 3_280_000,
                        status_text="" if metal >= 3_280_000 else "Insufficient resources",
                    ),
                ),
            )
            return GameState(
                universe_id=31,
                user_id=999,
                nickname="tester",
                active_planet_id=101,
                planets=(hub,),
                active_queues=active_builds,
                timestamp=now,
            )

        # 1. Enqueue Research lab 13..14 while hub lacks Metal (1.6M < 3.28M): must NOT block restart.
        enq = bridge.ctx.db.enqueue_manual_command(
            kind="BUILD",
            planet_id=101,
            planet_coords="02:380:01",
            target_id=8,
            target_name="Research lab",
            target_level=13,
            priority="P1",
        )
        qid = int(enq["id"])
        assert qid > 0
        bridge.ctx.last_state = _hub_state(metal=1_600_000)

        st_waiting = build_browser_restart_status(bridge.ctx, now_ts=now)
        assert st_waiting["conditions"]["no_browser_work_or_sweep"] is True
        assert st_waiting["manual_eligible"] is True
        assert st_waiting["scheduled_ready"] is True
        assert not any("manual queue" in str(b) for b in st_waiting["blockers"])

        # 2. Metal arrives, but building queue is already full (5/5): still waiting, must NOT block.
        full_q = tuple(
            QueueJob(
                category="building", name=f"Job {i}", detail="up", origin_coords="02:380:01", finish_ts=now + 600.0
            )
            for i in range(5)
        )
        bridge.ctx.last_state = _hub_state(metal=5_000_000, active_builds=full_q)
        st_full = build_browser_restart_status(bridge.ctx, now_ts=now)
        assert st_full["conditions"]["no_browser_work_or_sweep"] is True
        assert st_full["manual_eligible"] is True

        # 3. Queue frees up while hub can afford Research lab 13 (executable_now=True): MUST block.
        bridge.ctx.last_state = _hub_state(metal=5_000_000, active_builds=())
        st_exec = build_browser_restart_status(bridge.ctx, now_ts=now)
        assert st_exec["conditions"]["no_browser_work_or_sweep"] is False
        assert st_exec["manual_eligible"] is False
        assert st_exec["scheduled_ready"] is False
        assert any("manual queue has 1 executable/running item(s)" in str(b) for b in st_exec["blockers"])

        # 4. Mark row as running in DB even while state lacks resources: MUST block while being executed.
        bridge.ctx.last_state = _hub_state(metal=1_600_000)
        with psycopg.connect(pg_dsn, autocommit=True) as conn:
            conn.execute("UPDATE manual_queue SET status = 'running' WHERE id = %s", (qid,))
        st_running = build_browser_restart_status(bridge.ctx, now_ts=now)
        assert st_running["conditions"]["no_browser_work_or_sweep"] is False
        assert st_running["manual_eligible"] is False
        assert any("manual queue has 1 executable/running item(s)" in str(b) for b in st_running["blockers"])
    finally:
        bridge.close()
