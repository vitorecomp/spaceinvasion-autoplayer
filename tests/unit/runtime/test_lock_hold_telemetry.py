"""Hermetic & disposable-PostgreSQL tests for Commit A2 browser-lock hold & P0 wait telemetry."""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import replace
import datetime as dt
import json
import threading

import psycopg
import pytest

from backend.core.model import FleetAlert
from backend.core.page_purpose import note_page_views
from backend.runtime.bridge._lock_hold_meter import (
    MeteredBrowserLock,
    browser_lock_context,
    flush_lock_hold_stats,
    get_lock_hold_tracker,
    resolve_command_lock_priority,
    snapshot_lock_hold_stats,
)
from backend.runtime.bridge._lock_hold_stats import LockHoldTracker, lock_hold_bucket_for_seconds
from backend.runtime.bridge._lock_timing import timing_clock_override
from backend.runtime.bridge.bridge import ModularGameApiBridge
from backend.session.client import PageViewLimiter
from scripts._mission_scoreboard_metrics import build_utc_days, parse_utc
from scripts.mission_scoreboard import build_scoreboard, format_scoreboard
from tests.e2e.harness import E2ETestHarness
from tests.goldens.api_scenario import FrozenClock, build_config, build_server
from tests.goldens.scenarios import GOLDEN_EPOCH

DAY0_TS: float = parse_utc("2026-11-24T12:00:00Z")


def test_lock_hold_buckets_and_14_day_retention() -> None:
    """Histogram buckets cover `<5..>60` boundaries and prune days older than 14 UTC days."""
    assert lock_hold_bucket_for_seconds(0.0) == "<5"
    assert lock_hold_bucket_for_seconds(4.999) == "<5"
    assert lock_hold_bucket_for_seconds(5.0) == "5-15"
    assert lock_hold_bucket_for_seconds(14.999) == "5-15"
    assert lock_hold_bucket_for_seconds(15.0) == "15-30"
    assert lock_hold_bucket_for_seconds(29.999) == "15-30"
    assert lock_hold_bucket_for_seconds(30.0) == "30-45"
    assert lock_hold_bucket_for_seconds(44.999) == "30-45"
    assert lock_hold_bucket_for_seconds(45.0) == "45-60"
    assert lock_hold_bucket_for_seconds(59.999) == "45-60"
    assert lock_hold_bucket_for_seconds(60.0) == ">60"

    tracker = LockHoldTracker()
    base_day = parse_utc("2026-11-01T12:00:00Z")
    for offset in range(16):
        tracker.record_hold(
            command="plan",
            priority="normal",
            held_s=float(offset),
            wait_s=0.1,
            now_wall=base_day + offset * 86_400.0,
        )
    snap = tracker.snapshot(now_wall=base_day + 15 * 86_400.0)
    days = snap["days"]
    assert isinstance(days, dict)
    assert len(days) == 14
    assert "2026-11-01" not in days
    assert "2026-11-02" not in days
    assert "2026-11-03" in days
    assert "2026-11-16" in days


def test_long_hold_event_pages_and_never_under_lock(
    pg_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Holds >=30s write one `lock_hold_long` event with pages opened, strictly after lock release."""
    bridge = ModularGameApiBridge(db_backend="postgres", db_url=pg_dsn)
    try:
        ctx = bridge.ctx
        assert isinstance(ctx.lock, MeteredBrowserLock)
        assert ctx.db is not None

        lock_states_during_db_writes: list[tuple[str, bool, bool]] = []
        orig_record_event = ctx.db.record_runtime_event
        orig_save_meta = ctx.db.save_meta_json

        def _spy_event(*args: object, **kwargs: object) -> bool:
            lock_states_during_db_writes.append(("event", ctx.lock.locked(), ctx.lock.is_held_by_current_thread()))
            return orig_record_event(*args, **kwargs)  # type: ignore[arg-type]

        def _spy_meta(*args: object, **kwargs: object) -> None:
            lock_states_during_db_writes.append(("meta", ctx.lock.locked(), ctx.lock.is_held_by_current_thread()))
            orig_save_meta(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(ctx.db, "record_runtime_event", _spy_event)
        monkeypatch.setattr(ctx.db, "save_meta_json", _spy_meta)

        mono_now = 100.0
        wall_now = DAY0_TS

        def _fake_mono() -> float:
            return mono_now

        monkeypatch.setattr("backend.runtime.bridge._lock_hold_meter.time.time", lambda: wall_now)

        with timing_clock_override(_fake_mono):
            with browser_lock_context("build"), ctx.lock:
                mono_now += 29.5
            assert lock_states_during_db_writes  # initial meta flush happened strictly unlocked
            assert all(not locked and not held for _, locked, held in lock_states_during_db_writes)

            with browser_lock_context("plan"), ctx.lock:
                note_page_views(4, now_wall=wall_now)
                mono_now += 32.5
                wall_now += 65.0

        assert len([x for x in lock_states_during_db_writes if x[0] == "event"]) == 1
        assert all(not locked and not held for _, locked, held in lock_states_during_db_writes)

        with psycopg.connect(pg_dsn) as conn:
            rows = conn.execute(
                "SELECT kind, details_json FROM runtime_events WHERE kind = 'lock_hold_long'"
            ).fetchall()
        assert len(rows) == 1
        details = rows[0][1]
        assert isinstance(details, dict)
        assert details["command"] == "plan"
        assert details["priority"] == "normal"
        assert details["seconds"] == pytest.approx(32.5)
        assert details["pages"] == 4
    finally:
        bridge.close()


def test_debounce_60s_lifecycle_close_flush_and_restart_hydration(
    pg_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`meta['lock_hold_stats']` flushes <=1/min, flushes on `Lifecycle.close()`, and merges on reboot."""
    wall_now = DAY0_TS
    monkeypatch.setattr("backend.runtime.bridge._lock_hold_meter.time.time", lambda: wall_now)

    save_calls: list[tuple[float, bool]] = []
    bridge1 = ModularGameApiBridge(db_backend="postgres", db_url=pg_dsn)
    assert bridge1.ctx.db is not None
    orig_save = bridge1.ctx.db.save_meta_json

    def _spy_save(key: str, payload: object, *, ts: float | None = None) -> None:
        if key == "lock_hold_stats":
            save_calls.append((float(ts or 0.0), bridge1.ctx.lock.is_held_by_current_thread()))
        orig_save(key, payload, ts=ts)

    monkeypatch.setattr(bridge1.ctx.db, "save_meta_json", _spy_save)

    mono_now = 10.0
    monkeypatch.setattr("backend.runtime.bridge._lock_hold_meter.time.time", lambda: wall_now)
    with timing_clock_override(lambda: mono_now):
        # First hold flushes immediately (`last_flush_wall is None`).
        with browser_lock_context("attack"), bridge1.ctx.lock:
            mono_now += 4.0
        # Next 3 holds inside 60s window MUST NOT write to PostgreSQL.
        for delta in (10.0, 20.0, 25.0):
            wall_now += delta
            with browser_lock_context("attack"), bridge1.ctx.lock:
                mono_now += 7.0
        assert len(save_calls) == 1

        # Calling explicit non-forced flush within 60s does nothing.
        assert flush_lock_hold_stats(bridge1.ctx, now_wall=wall_now) is False
        assert len(save_calls) == 1

        # Crossing 60s triggers the second debounced flush cleanly.
        wall_now += 10.0
        with browser_lock_context("attack"), bridge1.ctx.lock:
            mono_now += 16.0
        assert len(save_calls) == 2

        # One more hold inside new 60s window -> flushed cleanly by `Lifecycle.close()` before DB close.
        wall_now += 5.0
        with browser_lock_context("spy"), bridge1.ctx.lock:
            mono_now += 2.0
        assert len(save_calls) == 2

    bridge1.close()
    assert len(save_calls) == 3
    assert all(not held_by_cur for _, held_by_cur in save_calls)

    # Reboot: new bridge instance hydrates existing same-day counters and merges new holds cleanly.
    bridge2 = ModularGameApiBridge(db_backend="postgres", db_url=pg_dsn)
    try:
        tracker2 = get_lock_hold_tracker(bridge2.ctx)
        assert tracker2 is not None
        snap2 = snapshot_lock_hold_stats(bridge2.ctx, now_wall=wall_now)
        assert snap2 is not None
        day_str = dt.datetime.fromtimestamp(wall_now, dt.timezone.utc).strftime("%Y-%m-%d")
        cmds_before = snap2["days"][day_str]["commands"]  # type: ignore[index]
        assert cmds_before["attack"]["count"] == 5
        assert cmds_before["spy"]["count"] == 1

        wall_now += 65.0
        with timing_clock_override(lambda: mono_now):
            with browser_lock_context("attack"), bridge2.ctx.lock:
                mono_now += 3.0
        assert bridge2.ctx.db is not None
        persisted = bridge2.ctx.db.load_meta_json("lock_hold_stats")
        assert isinstance(persisted, dict)
        assert persisted["days"][day_str]["commands"]["attack"]["count"] == 6
    finally:
        bridge2.close()


@pytest.mark.usefixtures("pg_dsn")
def test_p0_escape_flight_lock_wait_recorded_across_contention() -> None:
    """P0 `escape_flight` lock wait under browser-lock contention populates `p0_waits` accurately."""
    clock_now = [200.0]

    with ExitStack() as stack:
        server = build_server(FrozenClock(GOLDEN_EPOCH))
        h = stack.enter_context(E2ETestHarness(server=server, clock=FrozenClock(GOLDEN_EPOCH), config=build_config()))
        bridge = h.bridge
        assert isinstance(bridge, ModularGameApiBridge)

        h.api.get_state(include_buildings=False)
        assert bridge.ctx.last_state is not None
        base_state = bridge.ctx.last_state
        target_planet = base_state.active_planet()
        assert target_planet is not None
        hostile_state = replace(
            base_state,
            fleet_alerts=[
                FleetAlert(
                    mission="attack",
                    hostile=True,
                    summary="Hostile attack",
                    target_coords=target_planet.coords,
                    target_name=target_planet.name,
                    remaining_seconds=180.0,
                )
            ],
        )
        assert (
            resolve_command_lock_priority(
                hostile_state,
                "escape_flight",
                {"command": "escape_flight", "planet_id": base_state.active_planet_id, "reason": "Hostile attack"},
            )
            == "P0"
        )

        bridge.ctx.last_state = hostile_state
        holder_entered = threading.Event()
        p0_waiting = threading.Event()
        release_holder = threading.Event()
        cmd_done: list[dict[str, object]] = []
        p0_thread_id: list[int] = []

        def _thread_clock() -> float:
            if threading.get_ident() in p0_thread_id and not p0_waiting.is_set():
                p0_waiting.set()
                return 200.0
            return clock_now[0]

        def _hold_sweep() -> None:
            with browser_lock_context("galaxy_sweep"), bridge.ctx.lock:
                holder_entered.set()
                assert release_holder.wait(timeout=10.0)

        with timing_clock_override(_thread_clock):
            t_hold = threading.Thread(target=_hold_sweep, daemon=True)
            t_hold.start()
            assert holder_entered.wait(timeout=5.0)

            def _run_p0_escape() -> None:
                p0_thread_id.append(threading.get_ident())
                res = bridge.handle_command(
                    {
                        "command": "escape_flight",
                        "planet_id": base_state.active_planet_id,
                        "target_coords": "1:1:2",
                        "reason": "P0 escape under attack",
                        "dry_run": False,
                    }
                )
                cmd_done.append(res)

            t_p0 = threading.Thread(target=_run_p0_escape, daemon=True)
            t_p0.start()
            assert p0_waiting.wait(timeout=5.0)
            clock_now[0] += 18.0
            release_holder.set()
            t_hold.join(timeout=5.0)
            t_p0.join(timeout=10.0)

        assert cmd_done
        snap = snapshot_lock_hold_stats(bridge.ctx, now_wall=GOLDEN_EPOCH)
        assert snap is not None
        day_str = dt.datetime.fromtimestamp(GOLDEN_EPOCH, dt.timezone.utc).strftime("%Y-%m-%d")
        p0_waits = snap["days"][day_str]["p0_waits"]  # type: ignore[index]
        assert "escape_flight" in p0_waits
        ef = p0_waits["escape_flight"]
        assert ef["count"] >= 1
        assert ef["max"] >= 18.0
        assert ef["buckets"]["15-30"] >= 1


def test_mission_scoreboard_prints_lock_hold_stats_table(pg_dsn: str) -> None:
    """`scripts/mission_scoreboard.py` reads `meta['lock_hold_stats']` and renders per-cmd + P0 wait rows."""
    bridge = ModularGameApiBridge(db_backend="postgres", db_url=pg_dsn)
    try:
        assert bridge.ctx.db is not None
        sample_meta = {
            "version": 1,
            "days": {
                "2026-11-24": {
                    "commands": {
                        "plan": {
                            "count": 10,
                            "sum": 42.5,
                            "max": 16.0,
                            "buckets": {"<5": 7, "5-15": 2, "15-30": 1, "30-45": 0, "45-60": 0, ">60": 0},
                        },
                        "galaxy_sweep": {
                            "count": 2,
                            "sum": 70.0,
                            "max": 38.0,
                            "buckets": {"<5": 0, "5-15": 0, "15-30": 0, "30-45": 2, "45-60": 0, ">60": 0},
                        },
                    },
                    "p0_waits": {
                        "escape_flight": {
                            "count": 1,
                            "sum": 18.5,
                            "max": 18.5,
                            "buckets": {"<5": 0, "5-15": 0, "15-30": 1, "30-45": 0, "45-60": 0, ">60": 0},
                        }
                    },
                }
            },
        }
        bridge.ctx.db.save_meta_json("lock_hold_stats", sample_meta, ts=DAY0_TS)
    finally:
        bridge.close()

    days = build_utc_days(parse_utc("2026-11-24T00:00:00Z"), parse_utc("2026-11-25T00:00:00Z"))
    with psycopg.connect(pg_dsn, autocommit=True) as conn:
        conn.execute("SET default_transaction_read_only = on")
        sb = build_scoreboard(conn, days, until=parse_utc("2026-11-25T00:00:00Z"))
    txt = format_scoreboard(sb)
    assert "Lock hold stats (browser lock, UTC 2026-11-24):" in txt
    assert "galaxy_sweep" in txt
    assert "plan" in txt
    assert "P0 lock waits:" in txt
    assert "escape_flight" in txt
    assert "lock holds                   12 holds (112.5s total, max 38.0s, >=30s 2); P0 waits 1 (max 18.5s)" in txt
    # JSON strictly serializable for `lock_hold_stats` section and CLI `--json`.
    encoded = json.dumps(sb["lock_hold_stats"], allow_nan=False)
    assert '"p0_waits"' in encoded

    # Empty meta still renders cleanly without errors.
    empty_sb = {"since": DAY0_TS, "until": DAY0_TS + 3600.0, "days": []}
    assert "Lock hold stats: -" in format_scoreboard(empty_sb)


def test_limiter_delta_and_protocol_compatibility() -> None:
    """Sanity check standalone `MeteredBrowserLock` with `PageViewLimiter` and empty DB."""

    class _DummyCtx:
        def __init__(self) -> None:
            self.page_limiter = PageViewLimiter()
            self.db = None
            self.db_closed = False
            self.lock = MeteredBrowserLock(self)

    dummy = _DummyCtx()
    assert dummy.lock.acquire(blocking=False) is True
    assert dummy.lock.acquire(blocking=False) is False
    dummy.lock.release()
    assert dummy.lock.locked() is False


def test_meter_exceptions_never_keep_browser_lock_or_corrupt_owner_thread(
    pg_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Any telemetry exception in acquire/release/DB never keeps `ctx.lock` held or alters thread ownership."""
    bridge = ModularGameApiBridge(db_backend="postgres", db_url=pg_dsn)
    try:
        ctx = bridge.ctx
        assert isinstance(ctx.lock, MeteredBrowserLock)
        assert ctx.db is not None

        # 1) Pre-acquire / post-acquire telemetry exceptions + failing non-blocking contend never alter owner thread.
        monkeypatch.setattr(
            "backend.runtime.bridge._lock_hold_meter.resolve_current_lock_meta",
            lambda **_kw: (_ for _ in ()).throw(RuntimeError("meta failure")),
        )
        monkeypatch.setattr(
            "backend.runtime.bridge._lock_hold_meter.timing_perf_counter",
            lambda: (_ for _ in ()).throw(RuntimeError("clock failure")),
        )
        monkeypatch.setattr(
            "backend.runtime.bridge._lock_hold_meter._total_ledger_views",
            lambda: (_ for _ in ()).throw(RuntimeError("ledger failure")),
        )
        monkeypatch.setattr(
            ctx.lock.tracker,
            "record_hold",
            lambda **_kw: (_ for _ in ()).throw(RuntimeError("tracker failure")),
        )

        other_contend_ok: list[tuple[bool, bool]] = []
        entered = threading.Event()
        release_owner = threading.Event()

        def _contender() -> None:
            entered.wait(timeout=5.0)
            got = ctx.lock.acquire(blocking=False)
            other_contend_ok.append((got, ctx.lock.is_held_by_current_thread()))
            release_owner.set()

        t_other = threading.Thread(target=_contender, daemon=True)
        t_other.start()
        with ctx.lock:
            assert ctx.lock.locked() is True
            assert ctx.lock.is_held_by_current_thread() is True
            entered.set()
            assert release_owner.wait(timeout=5.0)
            # Failed non-blocking contend on thread 2 did not affect thread 1 ownership.
            assert ctx.lock.locked() is True
            assert ctx.lock.is_held_by_current_thread() is True
        t_other.join(timeout=5.0)
        assert other_contend_ok == [(False, False)]
        assert ctx.lock.locked() is False
        assert ctx.lock.is_held_by_current_thread() is False

        # 2) Exception inside wrapped body STILL releases lock & clears ownership despite telemetry failure.
        with pytest.raises(ValueError, match="command boom"):
            with ctx.lock:
                assert ctx.lock.is_held_by_current_thread() is True
                raise ValueError("command boom")
        assert ctx.lock.locked() is False
        assert ctx.lock.is_held_by_current_thread() is False

        # 3) Next thread acquires cleanly after telemetry + command errors.
        next_owner: list[tuple[bool, bool]] = []

        def _next_thread() -> None:
            with ctx.lock:
                next_owner.append((ctx.lock.locked(), ctx.lock.is_held_by_current_thread()))

        t_next = threading.Thread(target=_next_thread, daemon=True)
        t_next.start()
        t_next.join(timeout=5.0)
        assert next_owner == [(True, True)]
        assert ctx.lock.locked() is False

        # 4) Even a BaseException during post-acquire bookkeeping unwinds `_raw_lock` cleanly without wedging it.
        class _FatalBookkeepingAbort(BaseException):
            pass

        calls = [0]

        def _abort_post_acquire() -> float:
            calls[0] += 1
            if calls[0] == 2:
                raise _FatalBookkeepingAbort("abort after _raw_lock.acquire")
            return 100.0

        monkeypatch.setattr("backend.runtime.bridge._lock_hold_meter.timing_perf_counter", _abort_post_acquire)
        monkeypatch.setattr(
            "backend.runtime.bridge._lock_hold_meter.resolve_current_lock_meta", lambda **_kw: ("plan", "normal")
        )
        with pytest.raises(_FatalBookkeepingAbort):
            ctx.lock.acquire()
        assert ctx.lock.locked() is False
        assert ctx.lock.is_held_by_current_thread() is False
    finally:
        bridge.close()
