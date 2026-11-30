"""Hermetic & disposable-PostgreSQL tests for `stats-persist` runtime telemetry."""

from __future__ import annotations

from contextlib import ExitStack
import datetime as dt
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import psycopg
import pytest
import requests

from backend.core.model import GameState
from backend.core.page_purpose import PAGE_LEDGER
from backend.runtime._arrival_timing import (
    arrival_timing_scope,
    note_first_browser_call,
    set_arrival_command_kind,
)
from backend.runtime.bridge._lock_hold_meter import MeteredBrowserLock, browser_lock_context
from backend.runtime.bridge._lock_timing import timing_clock_override
from backend.runtime.bridge._runtime_stats import (
    RUNTIME_STATS_EVENT_KIND,
    RUNTIME_STATS_META_KEY,
    RuntimeStatsTracker,
    compute_latency_percentiles,
)
from backend.runtime.bridge._runtime_stats_flush import (
    flush_runtime_stats,
    get_runtime_stats_tracker,
    hydrate_runtime_stats,
    snapshot_runtime_stats,
)
from backend.runtime.bridge._views_cache import resolve_cached_plan_for_dashboard
from backend.runtime.bridge._views_health import ViewHooks
from backend.runtime.bridge.bridge import ModularGameApiBridge
import backend.runtime.api.handlers._browser_session as browser_session_mod
import backend.runtime.bridge.plan_assembly as plan_assembly_mod
import backend.runtime.bridge.state_cache as state_cache_mod
from backend.session.client import GameBrowserClient
from tests.e2e.harness import E2ETestHarness, FakeDriver, FakeSpaceInvasionServer
from tests.goldens.api_scenario import FrozenClock, build_config, build_server

DAY0_TS: float = dt.datetime(2026, 11, 30, 12, 0, 0, tzinfo=dt.timezone.utc).timestamp()


class LocalFakeDriver(FakeDriver):
    """Minimal fake WebDriver with process handle for attach/reattach tests."""

    def __init__(self, srv: FakeSpaceInvasionServer) -> None:
        super().__init__(srv)
        self.detach_calls = 0
        self.service: object = SimpleNamespace(process=None, stop=self._stop_svc)
        self.window_handles: list[str] = ["tab-main"]

    def _stop_svc(self) -> None:
        self.detach_calls += 1


def test_runtime_stats_tracker_percentiles_retention_and_pool_deltas() -> None:
    """Percentiles (`count, median, p95, max`), 14-day retention, and monotonic pool deltas behave deterministically."""
    med1, p95_1 = compute_latency_percentiles([0.4])
    assert med1 == pytest.approx(0.4)
    assert p95_1 == pytest.approx(0.4)

    tracker = RuntimeStatsTracker()
    base_day = dt.datetime(2026, 11, 1, 12, 0, 0, tzinfo=dt.timezone.utc).timestamp()
    for offset in range(16):
        tracker.record_first_browser_call("attack", float(offset + 1) * 0.1, now_wall=base_day + offset * 86_400.0)
    snap = tracker.snapshot(now_wall=base_day + 15 * 86_400.0)
    days = snap["days"]
    assert isinstance(days, dict)
    assert len(days) == 14
    assert "2026-11-01" not in days
    assert "2026-11-02" not in days
    assert "2026-11-03" in days
    assert "2026-11-16" in days

    # Completed historical days omit raw sample arrays while preserving summary percentiles across reboot.
    assert "samples_s" not in days["2026-11-03"]["first_browser_call"]["attack"]
    assert "samples_s" in days["2026-11-16"]["first_browser_call"]["attack"]

    hydrated = RuntimeStatsTracker()
    hydrated.hydrate_from_meta(snap, now_wall=base_day + 15 * 86_400.0)
    snap_h = hydrated.snapshot(now_wall=base_day + 15 * 86_400.0)
    assert snap_h["days"]["2026-11-03"]["first_browser_call"]["attack"]["median_s"] == pytest.approx(0.3)

    # Exact linear-interpolated median & p95 over 21 distinct latencies (0.1..2.1s) + >512 cap keeps max.
    day_ts = DAY0_TS
    t2 = RuntimeStatsTracker()
    for i in range(1, 22):
        t2.record_first_browser_call("transport", i * 0.1, now_wall=day_ts)
    tr_stats = t2.snapshot(now_wall=day_ts)["days"]["2026-11-30"]["first_browser_call"]["transport"]
    assert tr_stats["count"] == 21
    assert tr_stats["median_s"] == pytest.approx(1.1)
    assert tr_stats["p95_s"] == pytest.approx(2.0)
    assert tr_stats["max_s"] == pytest.approx(2.1)

    t3 = RuntimeStatsTracker()
    t3.record_plan_build("heuristic", 5.5, now_wall=day_ts)
    for _ in range(520):
        t3.record_plan_build("heuristic", 0.25, now_wall=day_ts)
    pb = t3.snapshot(now_wall=day_ts)["days"]["2026-11-30"]["plan_build"]["heuristic"]
    assert pb["count"] == 521
    assert pb["max_s"] == pytest.approx(5.5)
    assert pb["median_s"] == pytest.approx(0.25)
    assert len(pb["samples_s"]) == 512

    pool = SimpleNamespace(
        attach_count=3,
        reattach_count=2,
        reuse_count=11,
        invalidate_count=1,
        fatal_drop_count=1,
        ephemeral_count=0,
    )
    assert t3.sync_driver_pool(pool, now_wall=day_ts) is True
    assert t3.sync_driver_pool(pool, now_wall=day_ts) is False
    snap_pool = t3.snapshot(pool=pool, now_wall=day_ts)
    assert snap_pool["driver_pool"]["attach"] == 3
    assert snap_pool["driver_pool"]["reattach"] == 2
    assert snap_pool["driver_pool"]["reuse"] == 11


def test_arrival_timing_scope_latches_once_per_request_only() -> None:
    """`arrival_timing_scope` keeps outer arrival start time and latches only the first browser call."""
    mono_now = 10.0
    with timing_clock_override(lambda: mono_now):
        with arrival_timing_scope() as outer:
            mono_now += 0.125
            with arrival_timing_scope("ignored_inner") as inner:
                assert inner is outer
                set_arrival_command_kind("attack")
                first = note_first_browser_call()
                assert first is not None
                cmd, lat_s = first
                assert cmd == "attack"
                assert lat_s == pytest.approx(0.125)
                mono_now += 1.5
                assert note_first_browser_call() is None


def test_flush_cadence_unlocked_writes_event_cap_and_reboot_merge(
    pg_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`meta['runtime_stats']` flushes <=1/min & on close, `runtime_events` <=1/10m, unlocked, merges across boot."""
    wall_now = DAY0_TS
    monkeypatch.setattr("backend.runtime.bridge._runtime_stats_flush.time.time", lambda: wall_now)
    monkeypatch.setattr("backend.runtime.bridge._lock_hold_meter.time.time", lambda: wall_now)

    writes: list[tuple[str, float, bool, bool]] = []
    bridge1 = ModularGameApiBridge(db_backend="postgres", db_url=pg_dsn)
    assert bridge1.ctx.db is not None
    orig_save = bridge1.ctx.db.save_meta_json
    orig_event = bridge1.ctx.db.record_runtime_event

    def _spy_save(key: str, payload: object, *, ts: float | None = None) -> None:
        if key == RUNTIME_STATS_META_KEY:
            writes.append(
                (
                    "meta",
                    float(ts or 0.0),
                    bridge1.ctx.lock.locked(),
                    bridge1.ctx.lock.is_held_by_current_thread(),
                )
            )
        orig_save(key, payload, ts=ts)

    def _spy_event(kind: str, **kwargs: object) -> bool:
        if kind == RUNTIME_STATS_EVENT_KIND:
            writes.append(
                (
                    "event",
                    float(kwargs.get("ts") or 0.0),  # type: ignore[arg-type]
                    bridge1.ctx.lock.locked(),
                    bridge1.ctx.lock.is_held_by_current_thread(),
                )
            )
        return orig_event(kind, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(bridge1.ctx.db, "save_meta_json", _spy_save)
    monkeypatch.setattr(bridge1.ctx.db, "record_runtime_event", _spy_event)

    tracker1 = get_runtime_stats_tracker(bridge1.ctx)
    assert tracker1 is not None

    # 1. First hold release flushes meta + emits 1st runtime_stats_sample event, strictly unlocked.
    tracker1.record_first_browser_call("attack", 0.25, now_wall=wall_now)
    tracker1.record_plan_build("heuristic", 0.42, now_wall=wall_now)
    with browser_lock_context("attack"), bridge1.ctx.lock:
        pass
    assert [(k, lck, held) for k, _, lck, held in writes] == [("event", False, False), ("meta", False, False)]

    # 2. Inside 60s window: neither meta nor runtime_events writes.
    wall_now += 25.0
    tracker1.record_first_browser_call("attack", 0.75, now_wall=wall_now)
    assert flush_runtime_stats(bridge1.ctx, now_wall=wall_now) is False
    assert len(writes) == 2

    # 3. Crossing 60s (< 600s): meta flushes (2nd meta), runtime_events stays capped at 1.
    wall_now += 40.0
    assert flush_runtime_stats(bridge1.ctx, now_wall=wall_now) is True
    assert [w[0] for w in writes] == ["event", "meta", "meta"]

    # 4. Dirty change before close (< 600s since event): close() flushes meta forced, no 2nd event.
    wall_now += 15.0
    tracker1.record_first_browser_call("spy", 0.15, now_wall=wall_now)
    bridge1.close()
    assert [w[0] for w in writes] == ["event", "meta", "meta", "meta"]
    assert all(not lck and not held for _, _, lck, held in writes)

    # 5. Reboot before 10m expires: hydrates counts & last_event_at, blocks event < 600s, emits >= 600s.
    bridge2 = ModularGameApiBridge(db_backend="postgres", db_url=pg_dsn)
    try:
        wall_now += 120.0
        t2 = get_runtime_stats_tracker(bridge2.ctx)
        assert t2 is not None
        snap2 = snapshot_runtime_stats(bridge2.ctx, now_wall=wall_now)
        assert snap2 is not None
        assert snap2["days"]["2026-11-30"]["first_browser_call"]["attack"]["count"] == 2
        assert snap2["days"]["2026-11-30"]["first_browser_call"]["spy"]["count"] == 1
        assert snap2["days"]["2026-11-30"]["plan_build"]["heuristic"]["count"] == 1

        t2.record_first_browser_call("transport", 0.55, now_wall=wall_now)
        assert flush_runtime_stats(bridge2.ctx, now_wall=wall_now) is True

        with psycopg.connect(pg_dsn, autocommit=True) as conn:
            conn.execute("SET default_transaction_read_only = on")
            cnt_before = conn.execute(
                "SELECT count(*) FROM runtime_events WHERE kind = %s", (RUNTIME_STATS_EVENT_KIND,)
            ).fetchone()
        assert cnt_before is not None and cnt_before[0] == 1

        # Advancing past 600s since first event emits 2nd append-only runtime_stats_sample row.
        wall_now += 500.0
        t2.record_plan_build("heuristic", 0.31, now_wall=wall_now)
        assert flush_runtime_stats(bridge2.ctx, now_wall=wall_now) is True
    finally:
        bridge2.close()

    with psycopg.connect(pg_dsn, autocommit=True) as conn:
        conn.execute("SET default_transaction_read_only = on")
        meta_row = conn.execute("SELECT value FROM meta WHERE key = %s", (RUNTIME_STATS_META_KEY,)).fetchone()
        ev_rows = conn.execute(
            "SELECT kind, details_json FROM runtime_events WHERE kind = %s ORDER BY id ASC",
            (RUNTIME_STATS_EVENT_KIND,),
        ).fetchall()

    assert meta_row is not None
    persisted = json.loads(meta_row[0]) if isinstance(meta_row[0], str) else meta_row[0]
    assert persisted["days"]["2026-11-30"]["first_browser_call"]["transport"]["count"] == 1
    assert persisted["days"]["2026-11-30"]["plan_build"]["heuristic"]["count"] == 2
    assert len(ev_rows) == 2
    ev_det = json.loads(ev_rows[1][1]) if isinstance(ev_rows[1][1], str) else ev_rows[1][1]
    assert "samples_s" not in json.dumps(ev_det)
    assert ev_det["plan_build"]["heuristic"]["count"] == 2


def test_http_arrival_first_browser_call_plan_build_and_pool_attach_reattach_in_pg(
    pg_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real HTTP `/state`, `/command`, heuristic `plan`, and `ReusableAttachedClientPool` persist accurately to PG."""
    mono_now = 100.0
    clock = FrozenClock(DAY0_TS)
    srv = build_server(clock)
    created: list[LocalFakeDriver] = []

    orig_plan_actions = plan_assembly_mod.plan_actions
    orig_resolve_hit = state_cache_mod.resolve_get_state_cache_hit
    orig_recover = browser_session_mod.recover_bridge_self_restart_locked
    plan_delays = [0.10, 0.30, 0.70]
    cmd_delays = [0.50, 0.40, 0.80, 0.20]

    def _delayed_plan_actions(*args: object, **kwargs: object) -> object:
        nonlocal mono_now
        if plan_delays:
            mono_now += plan_delays.pop(0)
        return orig_plan_actions(*args, **kwargs)  # type: ignore[arg-type]

    def _delayed_state_miss(*args: object, **kwargs: object) -> tuple[bool, object]:
        nonlocal mono_now
        hit, lab = orig_resolve_hit(*args, **kwargs)  # type: ignore[arg-type]
        if not hit:
            mono_now += 0.25
        return hit, lab

    def _delayed_recover(*args: object, **kwargs: object) -> object:
        nonlocal mono_now
        if cmd_delays:
            mono_now += cmd_delays.pop(0)
        return orig_recover(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(plan_assembly_mod, "plan_actions", _delayed_plan_actions)
    monkeypatch.setattr(state_cache_mod, "resolve_get_state_cache_hit", _delayed_state_miss)
    monkeypatch.setattr(browser_session_mod, "recover_bridge_self_restart_locked", _delayed_recover)
    monkeypatch.setattr("backend.runtime._lock_timing.time.perf_counter", lambda: mono_now)

    db_url = ""
    with ExitStack() as stack:
        h = stack.enter_context(E2ETestHarness(server=srv, clock=clock, config=build_config()))
        bridge = h.bridge
        assert isinstance(bridge, ModularGameApiBridge)

        http = requests.Session()
        http.trust_env = False
        stack.callback(http.close)

        # 1. Non-browser `db_summary` records 0 first_browser_call; heuristic `plan` records plan_build only.
        assert http.post(f"{h.base_url}/command", json={"command": "db_summary"}, timeout=10.0).status_code == 200
        pages_pre_plan = dict(PAGE_LEDGER.snapshot()["by_purpose"])  # type: ignore[arg-type]
        for _ in range(3):
            assert (
                http.post(
                    f"{h.base_url}/command",
                    json={"command": "plan", "planner_mode": "priority", "refresh": False},
                    timeout=10.0,
                ).status_code
                == 200
            )
        assert dict(PAGE_LEDGER.snapshot()["by_purpose"]) == pages_pre_plan  # zero page views from stats

        # 2. First live `GET /state` records `get_state` (`0.25s`), cached `GET /state` does NOT!
        assert http.get(f"{h.base_url}/state?include_buildings=0", timeout=10.0).status_code == 200
        assert http.get(f"{h.base_url}/state?include_buildings=0", timeout=10.0).status_code == 200

        # 3. `tick_once` latches only its first browser call even across read_snapshot + plan + post syncs,
        #    and repeated `page_frames` records exact arrival->first-browser-call median/p95/max.
        assert (
            http.post(f"{h.base_url}/command", json={"command": "tick_once", "dry_run": True}, timeout=10.0).status_code
            == 200
        )
        for _ in range(3):
            assert http.post(f"{h.base_url}/command", json={"command": "page_frames"}, timeout=10.0).status_code == 200

        # 4. Fallback `_views_cache.plan_actions` also records heuristic plan_build cleanly.
        assert bridge.ctx.last_state is not None
        acts_fb, _, hit_fb = resolve_cached_plan_for_dashboard(
            bridge.ctx,
            ViewHooks(),
            bridge.ctx.last_state,
            bridge.ctx.last_state,
            dash_sig="d1",
            custom_names_sig=(),
            cfg_sig="c1",
            eff_mode="priority",
            mq_pre_sig=(),
            refresh=True,
        )
        assert hit_fb is False and isinstance(acts_fb, list)

        db_url = str(bridge.ctx.resolved_postgres_url or "")
        assert db_url

    with psycopg.connect(db_url, autocommit=True) as conn:
        conn.execute("SET default_transaction_read_only = on")
        row = conn.execute("SELECT value FROM meta WHERE key = %s", (RUNTIME_STATS_META_KEY,)).fetchone()
        ev_row = conn.execute(
            "SELECT details_json FROM runtime_events WHERE kind = %s ORDER BY id DESC LIMIT 1",
            (RUNTIME_STATS_EVENT_KIND,),
        ).fetchone()
    assert row is not None and ev_row is not None
    persisted = json.loads(row[0]) if isinstance(row[0], str) else row[0]
    day_key = dt.datetime.fromtimestamp(DAY0_TS, tz=dt.timezone.utc).strftime("%Y-%m-%d")
    day_data = persisted["days"][day_key]
    fbc = day_data["first_browser_call"]
    assert "db_summary" not in fbc
    assert "plan" not in fbc
    assert fbc["get_state"]["count"] == 1
    assert fbc["get_state"]["median_s"] == pytest.approx(0.25)
    assert fbc["tick_once"]["count"] == 1
    assert fbc["tick_once"]["median_s"] == pytest.approx(0.50)
    assert fbc["page_frames"]["count"] == 3
    assert fbc["page_frames"]["median_s"] == pytest.approx(0.40)
    assert fbc["page_frames"]["p95_s"] == pytest.approx(0.76)
    assert fbc["page_frames"]["max_s"] == pytest.approx(0.80)
    pb_heur = day_data["plan_build"]["heuristic"]
    assert pb_heur["count"] >= 4
    assert pb_heur["max_s"] == pytest.approx(0.70)

    # Explicit ReusableAttachedClientPool attach/reattach counts persisted into PG `meta['runtime_stats']`.
    def _attach(**kwargs: object) -> GameBrowserClient:
        drv = LocalFakeDriver(srv)
        created.append(drv)
        return GameBrowserClient(
            drv,
            detach_on_close=True,
            min_nav_delay=(0.0, 0.0),
            page_limiter=kwargs.get("page_limiter"),  # type: ignore[arg-type]
        )

    monkeypatch.setattr("backend.runtime.bridge._runtime_stats_flush.time.time", lambda: DAY0_TS)
    monkeypatch.setattr("backend.runtime.bridge._lock_hold_meter.time.time", lambda: DAY0_TS)
    bridge_p = ModularGameApiBridge(db_url=pg_dsn, log_dir=tmp_path)
    try:
        with (
            patch("backend.session.browser.is_debug_port_open", return_value=True),
            patch.object(GameBrowserClient, "attach", side_effect=_attach),
        ):
            assert bridge_p.health()["in_game"] is True
            created[0].window_handles = []
            assert bridge_p.health()["in_game"] is True
        bridge_p.close()
    finally:
        bridge_p.close()

    with psycopg.connect(pg_dsn, autocommit=True) as conn:
        conn.execute("SET default_transaction_read_only = on")
        row_p = conn.execute("SELECT value FROM meta WHERE key = %s", (RUNTIME_STATS_META_KEY,)).fetchone()
    assert row_p is not None
    persisted_p = json.loads(row_p[0]) if isinstance(row_p[0], str) else row_p[0]
    assert persisted_p["driver_pool"]["attach"] == 2
    assert persisted_p["driver_pool"]["reattach"] == 1

    class _WeakCtx:
        pass

    dummy_ctx = _WeakCtx()
    hydrate_runtime_stats(dummy_ctx, object())
    snap_empty = snapshot_runtime_stats(dummy_ctx, now_wall=DAY0_TS)
    assert isinstance(snap_empty, dict)
    assert snapshot_runtime_stats(SimpleNamespace(), now_wall=DAY0_TS) is None
    assert isinstance(GameState, type) and isinstance(MeteredBrowserLock, type)
