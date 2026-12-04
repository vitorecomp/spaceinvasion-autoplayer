"""Unit tests for b53: BrowserCommandSession completion idle stamp and sweep-worker lock-contention guards."""

from __future__ import annotations

from collections.abc import Iterator
import contextlib
from pathlib import Path
import time
from typing import Any
from unittest.mock import patch

import pytest

from backend.core.config import StrategyConfig, save_strategy_config
from backend.core.page_purpose import PAGE_LEDGER, note_galaxy_views
from backend.runtime.api.handlers._browser_session import BrowserCommandSession, run_browser_command
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._helpers_sig import AutomationPausedAbort
from backend.runtime.bridge._sweep_format import (
    invalidate_sweep_value_cache,
    sweep_debris_backlog_status_for_ctx,
    sweep_value_decision_for_ctx,
)
from backend.runtime.bridge._sweep_worker import choose_worker_sweep_mode_locked, run_galaxy_sweep_worker_loop


class _CountingLock:
    """Drop-in lock wrapper recording acquire count and current hold state."""

    def __init__(self, *, force_locked: bool = False) -> None:
        self.acquires = 0
        self.held = False
        self.force_locked = force_locked

    def locked(self) -> bool:
        return self.held or self.force_locked

    def acquire(self, blocking: bool = True, timeout: float = -1.0) -> bool:
        _ = blocking, timeout
        self.acquires += 1
        self.held = True
        return True

    def release(self) -> None:
        self.held = False

    def __enter__(self) -> _CountingLock:
        self.acquire()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()


class _BridgeFacadeAdapter:
    """Minimal public adapter satisfying `BrowserBridgeFacade` for `run_browser_command` unit tests."""

    def __init__(self, bridge: GameApiBridge) -> None:
        self.ctx = bridge.ctx
        self.lifecycle = bridge.lifecycle
        self.state_cache = bridge.state_cache
        self._bridge = bridge

    def is_galaxy_scan_blocking_locked(self) -> bool:
        return self._bridge.galaxy_sweep.is_galaxy_scan_blocking_locked()

    def galaxy_scan_busy_error_message(self) -> str:
        return self._bridge.galaxy_sweep.galaxy_scan_busy_error_message()

    def publish_snapshot(self) -> None:
        self._bridge.views.publish_snapshot()


class _FakeDriver:
    current_url = "https://uni.test/indexInternal.es?action=internalHome"


class _FakeClient:
    def __init__(self) -> None:
        self.driver = _FakeDriver()

    def __enter__(self) -> _FakeClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None


def _make_bridge(tmp_path: Path, *, pg_dsn: str | None = None, cfg: StrategyConfig | None = None) -> GameApiBridge:
    tmp_path.mkdir(parents=True, exist_ok=True)
    cfg_path = tmp_path / "config.json"
    save_strategy_config(
        cfg
        or StrategyConfig(
            allow_galaxy_scan=True,
            home_galaxy_sweeps_per_day=2,
            home_galaxy_block_interval_minutes=0.0,
            home_galaxy_min_page_delay_seconds=0.0,
            strategic_sweep_budget=10,
            strategic_sweep_min_interval_minutes=0.0,
            operator_quiet_hours_utc="03:00-07:00",
        ),
        cfg_path,
    )

    @contextlib.contextmanager
    def _cf(_port: int) -> Iterator[_FakeClient]:
        yield _FakeClient()

    return GameApiBridge(
        debug_port=19999,
        novnc_url="http://127.0.0.1:19999",
        env_file=tmp_path / "no.env",
        client_factory=_cf,  # type: ignore[arg-type]
        config_path=cfg_path,
        db_path=pg_dsn,
        db_url=pg_dsn,
        sessions_dir=tmp_path / "sessions",
        log_dir=None,
        ensure_session_fn=lambda: None,
        defer_initial_snapshot=True,
    )


def _run_worker_ticks(
    bridge: GameApiBridge,
    *,
    ticks: int,
    get_state_fn: Any,
    has_p0_escape_fn: Any = None,
    has_p0_p1_ready_fn: Any = None,
    run_sweep_fn: Any = None,
    port_open: bool = True,
) -> list[dict[str, object]]:
    calls: list[dict[str, object]] = []
    bridge.ctx.sweep_stop_event.clear()
    wait_n = {"n": 0}

    def _fake_wait(_timeout: float | None = None) -> bool:
        wait_n["n"] += 1
        # Call 1 is the initial startup wait before loop; calls 2..ticks are inter-tick sleeps.
        if wait_n["n"] <= ticks:
            return False
        bridge.ctx.sweep_stop_event.set()
        return True

    def _default_sweep(**kw: object) -> dict[str, object]:
        calls.append(dict(kw))
        return {"ok": True}

    with (
        patch.object(bridge.ctx, "is_browser_port_open", return_value=port_open),
        patch.object(bridge.ctx.sweep_stop_event, "wait", side_effect=_fake_wait),
    ):
        run_galaxy_sweep_worker_loop(
            bridge.ctx,
            get_state_fn=get_state_fn,
            has_p0_escape_fn=has_p0_escape_fn or (lambda: (False, "")),
            has_p0_p1_ready_fn=has_p0_p1_ready_fn,
            run_sweep_fn=run_sweep_fn or _default_sweep,
        )
    bridge.ctx.sweep_stop_event.clear()
    return calls


def test_browser_command_session_exit_stamps_live_command_completion_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`BrowserCommandSession.__exit__` stamps completion monotonic time for live mutating commands only."""
    bridge = _make_bridge(tmp_path)
    try:
        facade: Any = _BridgeFacadeAdapter(bridge)
        mono = [100.0]
        monkeypatch.setattr("backend.runtime.api.handlers._browser_session.time.monotonic", lambda: mono[0])

        # 1. Live mutating command taking 15s stamps both start (100.0) and completion (115.0).
        seen_mid: list[float] = []

        def _slow_event_flight(session: BrowserCommandSession) -> dict[str, object]:
            session.get_client()
            seen_mid.append(bridge.ctx.last_live_command_mono)
            mono[0] = 115.0
            return {"ok": True}

        res = run_browser_command(facade, "event_flight", {"dry_run": False}, _slow_event_flight)
        assert res == {"ok": True}
        assert seen_mid == [100.0]
        assert bridge.ctx.last_live_command_mono == pytest.approx(115.0)

        # 2. Dry-run mutating command leaves last_live_command_mono untouched.
        mono[0] = 200.0
        run_browser_command(
            facade,
            "event_flight",
            {"dry_run": True},
            lambda s: (s.get_client(), {"ok": True})[1],
        )
        assert bridge.ctx.last_live_command_mono == pytest.approx(115.0)

        # 3. Read-only live commands leave last_live_command_mono untouched.
        mono[0] = 250.0
        for ro_cmd in ("home_check", "plan", "menu_refresh"):
            run_browser_command(
                facade,
                ro_cmd,
                {"dry_run": False},
                lambda s: (s.get_client(), {"ok": True})[1],
            )
        assert bridge.ctx.last_live_command_mono == pytest.approx(115.0)

        # 4. Direct context-manager usage also stamps on exit (and skips AutomationPausedAbort).
        mono[0] = 300.0
        with contextlib.ExitStack() as stack:
            with BrowserCommandSession(
                facade,
                cmd="attack",
                dry_run=False,
                force_refresh=False,
                now_mono=mono[0],
                stack=stack,
            ):
                mono[0] = 312.5
        assert bridge.ctx.last_live_command_mono == pytest.approx(312.5)

        mono[0] = 400.0
        with pytest.raises(AutomationPausedAbort):
            with contextlib.ExitStack() as stack:
                with BrowserCommandSession(
                    facade,
                    cmd="attack",
                    dry_run=False,
                    force_refresh=False,
                    now_mono=mono[0],
                    stack=stack,
                ):
                    raise AutomationPausedAbort("attack")
        assert bridge.ctx.last_live_command_mono == pytest.approx(312.5)
    finally:
        bridge.close()


def test_worker_prechecks_skip_browser_lock_and_db_before_acquiring_ctx_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Paused, CAPTCHA, login, dry-run, planet-switch hold, and rate-limit pre-checks never touch `ctx.lock`."""
    bridge = _make_bridge(tmp_path)
    try:
        counting_lock = _CountingLock()
        bridge.ctx.lock = counting_lock  # type: ignore[assignment]
        bridge.ctx.last_live_command_mono = time.monotonic() - 20.0
        state_calls = 0

        def _get_state(**_kw: object) -> dict[str, object]:
            nonlocal state_calls
            state_calls += 1
            return {"home_manual_active": False, "universe_manual_active": False}

        cases: list[tuple[str, Any]] = [
            ("paused", lambda: bridge.ctx.bot_control.__setitem__("paused", True)),
            ("captcha", lambda: bridge.ctx.bot_control.__setitem__("captcha_blocked", True)),
            ("login", lambda: bridge.ctx.bot_control.__setitem__("login_blocked", True)),
            ("dry_run_mode", lambda: bridge.ctx.bot_control.__setitem__("mode_override", "dry-run")),
        ]
        for label, apply_fn in cases:
            bridge.ctx.bot_control["paused"] = False
            bridge.ctx.bot_control["captcha_blocked"] = False
            bridge.ctx.bot_control["login_blocked"] = False
            bridge.ctx.bot_control["mode_override"] = None
            apply_fn()
            _run_worker_ticks(bridge, ticks=1, get_state_fn=_get_state)
            assert counting_lock.acquires == 0, f"expected 0 lock acquires for {label}"
            assert state_calls == 0, f"expected 0 get_state calls for {label}"

        bridge.ctx.bot_control["mode_override"] = None
        # Planet-switch hold pre-check skips before lock.
        with patch("backend.runtime.bridge._sweep_worker.is_planet_switch_hold_active", return_value=True):
            _run_worker_ticks(bridge, ticks=1, get_state_fn=_get_state)
        assert counting_lock.acquires == 0
        assert state_calls == 0

        # Rate-limit cooldown pre-check skips before lock.
        monkeypatch.setattr(bridge.ctx, "rate_limit_remaining", lambda: 12.0)
        _run_worker_ticks(bridge, ticks=1, get_state_fn=_get_state)
        assert counting_lock.acquires == 0
        assert state_calls == 0
    finally:
        bridge.close()


def test_worker_skips_lock_during_recent_live_cmd_for_auto_but_never_skips_manual(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Non-manual cycles skip `ctx.lock` when `<3.0s` after live command, while manual sweeps still execute."""
    bridge = _make_bridge(tmp_path)
    try:
        counting_lock = _CountingLock()
        bridge.ctx.lock = counting_lock  # type: ignore[assignment]
        mono_now = 500.0
        monkeypatch.setattr("backend.runtime.bridge._sweep_worker.time.monotonic", lambda: mono_now)
        bridge.ctx.last_live_command_mono = 499.0  # 1.0s ago (< 3.0s)

        sv_calls = 0

        def _spy_sv(*_a: object, **_kw: object) -> dict[str, object]:
            nonlocal sv_calls
            sv_calls += 1
            return {"decision": "active: test"}

        # 1. Non-manual cycle: zero ctx.lock acquires and zero sweep_value_decision calls.
        with patch("backend.runtime.bridge._sweep_worker.sweep_value_decision_for_ctx", side_effect=_spy_sv):
            auto_runs = _run_worker_ticks(
                bridge,
                ticks=1,
                get_state_fn=lambda **_kw: {"home_manual_active": False, "universe_manual_active": False},
            )
        assert auto_runs == []
        assert counting_lock.acquires == 0
        assert sv_calls == 0

        # 1b. Non-manual cycle also skips acquiring ctx.lock when another live command currently holds it.
        bridge.ctx.last_live_command_mono = 400.0
        counting_lock.force_locked = True
        with patch("backend.runtime.bridge._sweep_worker.sweep_value_decision_for_ctx", return_value={"decision": "a"}):
            locked_runs = _run_worker_ticks(
                bridge,
                ticks=1,
                get_state_fn=lambda **_kw: {"home_manual_active": False, "universe_manual_active": False},
            )
        assert locked_runs == []
        assert counting_lock.acquires == 0
        counting_lock.force_locked = False
        bridge.ctx.last_live_command_mono = 499.0

        # 2. Manual home sweep: NEVER skipped even when last live command finished 1.0s ago.
        with patch(
            "backend.runtime.bridge._sweep_worker.choose_worker_sweep_mode_locked",
            return_value=("home", True, False),
        ):
            manual_home_runs = _run_worker_ticks(
                bridge,
                ticks=1,
                get_state_fn=lambda **_kw: {
                    "home_manual_active": True,
                    "universe_manual_active": False,
                    "next_home_sweep_due_ts": 0.0,
                },
            )
        assert len(manual_home_runs) == 1
        assert manual_home_runs[0]["mode"] == "home"
        assert manual_home_runs[0]["manual"] is True
        assert counting_lock.acquires == 1

        # 3. Manual universe sweep: NEVER skipped even when last live command finished 1.0s ago.
        with patch(
            "backend.runtime.bridge._sweep_worker.choose_worker_sweep_mode_locked",
            return_value=("universe", True, False),
        ):
            manual_uni_runs = _run_worker_ticks(
                bridge,
                ticks=1,
                get_state_fn=lambda **_kw: {
                    "home_manual_active": False,
                    "universe_manual_active": True,
                    "next_universe_sweep_due_ts": 0.0,
                },
            )
        assert len(manual_uni_runs) == 1
        assert manual_uni_runs[0]["mode"] == "universe"
        assert manual_uni_runs[0]["manual"] is True
        assert counting_lock.acquires == 2
    finally:
        bridge.close()


def test_worker_runs_get_state_and_sweep_value_outside_lock_and_backs_off_on_auto_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`get_state_fn` & `sweep_value_decision_for_ctx` run unlocked; `auto_blocked` sets 4.0s probe backoff."""
    bridge = _make_bridge(tmp_path)
    try:
        counting_lock = _CountingLock()
        bridge.ctx.lock = counting_lock  # type: ignore[assignment]
        mono = [200.0]
        monkeypatch.setattr("backend.runtime.bridge._sweep_worker.time.monotonic", lambda: mono[0])
        bridge.ctx.last_live_command_mono = 100.0

        lock_held_during_get_state: list[bool] = []
        lock_held_during_sv: list[bool] = []
        lock_held_during_choose: list[bool] = []

        def _get_state(**_kw: object) -> dict[str, object]:
            lock_held_during_get_state.append(counting_lock.held)
            return {"home_manual_active": False, "universe_manual_active": False}

        def _spy_sv(*_a: object, **_kw: object) -> dict[str, object]:
            lock_held_during_sv.append(counting_lock.held)
            return {"decision": "active: unlocked-check"}

        def _spy_choose(*_a: object, **_kw: object) -> tuple[str | None, bool, bool]:
            lock_held_during_choose.append(counting_lock.held)
            # Mimics auto_blocked=True return contract from choose_worker_sweep_mode_locked.
            return None, False, False

        # Advance clock across 3 loop ticks: 200.0 (probe + 4s backoff), 202.0 (skipped!), 204.5 (re-probe).
        tick_times = [200.0, 202.0, 204.5]
        wait_step = {"n": 0}

        def _fake_wait(_timeout: float | None = None) -> bool:
            idx = wait_step["n"]
            wait_step["n"] += 1
            if idx < len(tick_times):
                mono[0] = tick_times[idx]
                return False
            bridge.ctx.sweep_stop_event.set()
            return True

        with (
            patch.object(bridge.ctx, "is_browser_port_open", return_value=True),
            patch.object(bridge.ctx.sweep_stop_event, "wait", side_effect=_fake_wait),
            patch("backend.runtime.bridge._sweep_worker.sweep_value_decision_for_ctx", side_effect=_spy_sv),
            patch("backend.runtime.bridge._sweep_worker.choose_worker_sweep_mode_locked", side_effect=_spy_choose),
        ):
            run_galaxy_sweep_worker_loop(
                bridge.ctx,
                get_state_fn=_get_state,
                has_p0_escape_fn=lambda: (False, ""),
                has_p0_p1_ready_fn=lambda: (True, "Deferred galaxy sweep for ready P1 action (BUILD: Mine)."),
                run_sweep_fn=lambda **_kw: {"ok": True},
            )

        assert lock_held_during_get_state == [False, False]
        assert lock_held_during_sv == [False, False]
        assert lock_held_during_choose == [True, True]
        # Tick at t=202.0 was skipped due to 4.0s auto_blocked backoff -> only 2 acquires across 3 ticks!
        assert counting_lock.acquires == 2

        # Confirm choose_worker_sweep_mode_locked contract stays (None, False, False) when auto_blocked=True.
        with (
            patch("backend.runtime.bridge._sweep_worker.pick_due_worker_sweep_mode_locked", return_value="home"),
            patch(
                "backend.runtime.bridge._sweep_worker.check_auto_sweep_blocked_locked",
                return_value=(True, "ready P1", False),
            ),
        ):
            assert choose_worker_sweep_mode_locked(
                bridge.ctx,
                {},
                now_ts=1_700_000_000.0,
                manual_home=False,
                manual_uni=False,
                has_p0_p1_ready_fn=lambda: (True, "ready P1"),
            ) == (None, False, False)
    finally:
        bridge.close()


def test_sweep_value_decision_ttl_cache_hits_and_invalidates_cleanly(
    tmp_path: Path, pg_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """15s TTL cache avoids repeat PG queries while respecting TTL expiry, now_ts jumps, config, DB, and manual clear."""
    PAGE_LEDGER.reset()
    bridge = _make_bridge(tmp_path / "b1", pg_dsn=pg_dsn)
    bridge2 = _make_bridge(tmp_path / "b2", pg_dsn=None)
    try:
        base_ts = 1_764_849_600.0  # 2025-12-04 12:00:00 UTC (outside 03:00-07:00 quiet hours)
        mono = [1000.0]
        monkeypatch.setattr("backend.runtime.bridge._sweep_format.time.monotonic", lambda: mono[0])

        backlog_calls = 0
        orig_backlog = sweep_debris_backlog_status_for_ctx

        def _counting_backlog(*args: Any, **kwargs: Any) -> dict[str, object]:
            nonlocal backlog_calls
            backlog_calls += 1
            return orig_backlog(*args, **kwargs)

        with patch(
            "backend.runtime.bridge._sweep_format.sweep_debris_backlog_status_for_ctx",
            side_effect=_counting_backlog,
        ):
            r1 = sweep_value_decision_for_ctx(bridge.ctx, now_ts=base_ts)
            assert backlog_calls == 1
            assert r1["allow_galaxy_scan"] is True

            # Within 15s TTL with unchanged state -> cache hit (no extra DB/backlog evaluation).
            mono[0] += 4.0
            r2 = sweep_value_decision_for_ctx(bridge.ctx, now_ts=base_ts + 4.0)
            assert backlog_calls == 1
            assert r2 == r1

            # Explicit now_ts jump >= 15s -> cache miss.
            mono[0] += 1.0
            sweep_value_decision_for_ctx(bridge.ctx, now_ts=base_ts + 20.0)
            assert backlog_calls == 2

            # Monotonic TTL expiry >= 15s -> cache miss.
            mono[0] += 16.0
            sweep_value_decision_for_ctx(bridge.ctx, now_ts=base_ts + 21.0)
            assert backlog_calls == 3

            # DB write (record_galaxy_scan) bumps change token -> immediate cache miss.
            assert bridge.ctx.db is not None
            bridge.ctx.db.record_galaxy_scan(2, 100, [], ts=base_ts + 21.0)
            mono[0] += 1.0
            sweep_value_decision_for_ctx(bridge.ctx, now_ts=base_ts + 22.0)
            assert backlog_calls == 4

            # PAGE_LEDGER update -> immediate cache miss.
            note_galaxy_views(5, kind="home_galaxy_sweep")
            mono[0] += 1.0
            sweep_value_decision_for_ctx(bridge.ctx, now_ts=base_ts + 23.0)
            assert backlog_calls == 5

            # Config change -> immediate cache miss.
            bridge.ctx.strategy_config = StrategyConfig(allow_galaxy_scan=False)
            mono[0] += 1.0
            r_dis = sweep_value_decision_for_ctx(bridge.ctx, now_ts=base_ts + 24.0)
            assert backlog_calls == 6
            assert r_dis["paused"] is True

            # Explicit invalidation -> immediate cache miss.
            invalidate_sweep_value_cache(bridge.ctx)
            sweep_value_decision_for_ctx(bridge.ctx, now_ts=base_ts + 24.0)
            assert backlog_calls == 7

            # Distinct BridgeContext is isolated from bridge1's cache.
            r_other = sweep_value_decision_for_ctx(bridge2.ctx, now_ts=base_ts + 24.0)
            assert backlog_calls == 8
            assert r_other["allow_galaxy_scan"] is True
    finally:
        PAGE_LEDGER.reset()
        bridge.close()
        bridge2.close()
