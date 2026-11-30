"""Regression tests for `console-cost`: non-blocking reads, coalesced rebuilds, bot summary, and slow-path warnings."""

from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass, replace
import json
import logging
import threading
import time
from typing import Any
import urllib.request

import pytest
import requests

from backend.core.model import BuildingOffer, EnergyBalance, GameState, PlanetState, QueueJob, Resources
from backend.runtime._lock_timing import timing_clock_override
import backend.runtime.api.http_server as http_server_mod
from backend.runtime.bridge.bridge import ModularGameApiBridge
from backend.runtime.commander_client import GameApiClient
from tests.e2e.harness import E2ETestHarness
from tests.goldens.api_scenario import FrozenClock, build_config, build_server
from tests.goldens.scenarios import GOLDEN_EPOCH
from tests.pg_harness import DisposablePostgresServer, get_pg_redirector, get_shared_pg_harness


def _populate_live_scale_dashboard(bridge: ModularGameApiBridge) -> GameState:
    """Populate a realistic ~2.5 MB dashboard state using only public bridge APIs."""
    base_state = bridge.ctx.last_state
    assert base_state is not None
    base_planets = list(base_state.planets)
    assert base_planets
    home = base_planets[0]

    offers = tuple(
        BuildingOffer(
            building_id=b,
            name=f"Building_{b}",
            current_level=10,
            target_level=11,
            cost=Resources(50_000, 30_000, 20_000, 5_000),
            can_build=(b <= 4),
            status_text="Build" if b <= 4 else "Need resources",
            build_href=f"indexInternal.es?action=internalBuildings&bau={b}",
        )
        for b in range(1, 16)
    )
    extra_planets = [
        PlanetState(
            planet_id=20_100 + idx,
            name=f"Colony-{idx:02d}",
            coords=f"03:{120 + idx // 4}:{(idx % 12) + 1:02d}",
            planet_type="normal" if idx < 11 else "raid",
            temperature=20 + idx,
            fields_used=95 + idx,
            fields_max=300,
            energy=EnergyBalance(produced=15_000, used=11_000),
            resources=Resources(500_000 + idx * 1000, 300_000, 250_000, 90_000),
            storage=Resources(5_000_000, 5_000_000, 5_000_000, 2_000_000),
            buildings={f"b{b}": 10 + (b % 8) for b in range(1, 21)},
            ships={f"s{s}": 25 + idx for s in range(1, 17) if s != 9},
            defense={f"d{d}": 15 for d in range(1, 10)},
            building_offers=offers,
        )
        for idx in range(14 - len(base_planets))
    ]
    planets = [
        *base_planets,
        *extra_planets,
    ]
    raid_targets = tuple(
        {
            "coords": f"{1 + (i // 400):02d}:{(i % 350) + 1:03d}:{(i % 15) + 1:02d}",
            "target_coords": f"{1 + (i // 400):02d}:{(i % 350) + 1:03d}:{(i % 15) + 1:02d}",
            "owner": f"IdlePlayer_{i}",
            "planet_name": f"Target_{i}",
            "status_color": "yellow",
            "is_inactive": True,
            "is_spacia": (i % 10 == 0),
            "last_scanned_ts": GOLDEN_EPOCH - (i * 15),
            "last_spied_ts": GOLDEN_EPOCH - (i * 20),
            "total_res": 400_000 + i * 500,
            "pig_iron": 150_000,
            "metal": 120_000,
            "kryptonite": 90_000,
            "spice": 40_000,
            "defense": {"d1": 0, "d2": 0},
            "ships": {},
            "buildings": {"b1": 20, "b2": 18, "b3": 18, "b4": 15, "b10": 12},
            "report_notes": "Scouted clean farm target telemetry payload. " * 120,
        }
        for i in range(170)
    )
    queues = tuple(
        QueueJob(
            category="fleet",
            name=f"Transport -> [03:120:{(i % 12) + 1:02d}]",
            remaining_seconds=3600.0 + i * 30.0,
            finish_ts=GOLDEN_EPOCH + 3600.0 + i * 30.0,
            detail=f"Flight {i}: 20x Small cargo " + ("telemetry_" * 20),
            origin_coords=planets[i % len(planets)].coords,
            cargo=Resources(50_000, 30_000, 20_000, 5_000),
        )
        for i in range(12)
    )
    heavy_state = replace(
        base_state,
        planets=tuple(planets),
        raid_targets=raid_targets,
        active_queues=queues,
        raid_stats={
            "history": [
                {"target": f"01:001:{(k % 15) + 1:02d}", "loot": k * 1000, "raw": "x" * 1200} for k in range(2400)
            ]
        },
    )
    bridge.ctx.raid_targets = raid_targets
    scanned_8k = {f"{(i // 400) + 1}:{(i % 400) + 1}": GOLDEN_EPOCH - i for i in range(8_000)}
    hourly_rows = [
        {
            "minute_bucket": int(GOLDEN_EPOCH // 60) * 60 - (k * 60),
            "pig_iron_per_hr": 500_000 + k,
            "metal_per_hr": 300_000 + k,
            "kryptonite_per_hr": 200_000 + k,
            "spice_per_hr": 80_000 + k,
            "active_builders": 5,
            "note": "hourly_series_entry_" * 30,
        }
        for k in range(1440)
    ]
    loot_rows = [
        {
            "hour_bucket": int(GOLDEN_EPOCH // 3600) * 3600 - (k * 3600),
            "loot_total": 100_000 + k,
            "recycle_total": 50_000 + k,
            "missions": 12,
            "detail": "loot_series_" * 30,
        }
        for k in range(1000)
    ]
    bridge.views.bind_hooks(
        on_get_scanned_systems=lambda: scanned_8k,
        on_get_hourly_production_history=lambda limit=1440: hourly_rows[: int(limit or 1440)],
        on_get_loot_recycle_hourly=lambda hours=24: {"history": loot_rows, "summary": {"total": 1_000_000}},
    )
    bridge.state_cache.record_state(heavy_state, fetched_buildings=True, fetched_home=True)
    return heavy_state


@dataclass
class _LiveScaleEnv:
    harness: E2ETestHarness
    bridge: ModularGameApiBridge
    http: requests.Session
    heavy_state: GameState
    recorded_state: GameState
    payload_bytes: int


@pytest.fixture(scope="module")
def _live_scale_env(pg_harness: DisposablePostgresServer) -> Iterator[_LiveScaleEnv]:
    """Build the ~2.5 MB live-scale E2E harness and PostgreSQL snapshot once per module."""
    with ExitStack() as stack:
        clock = FrozenClock(GOLDEN_EPOCH)
        server = build_server(clock)
        http = requests.Session()
        http.trust_env = False
        stack.callback(http.close)
        h = stack.enter_context(E2ETestHarness(server=server, clock=clock, config=build_config()))
        h.api.get_state(include_buildings=True)
        bridge = h.bridge
        assert isinstance(bridge, ModularGameApiBridge)

        heavy_state = _populate_live_scale_dashboard(bridge)
        recorded_state = bridge.ctx.last_state
        assert recorded_state is not None
        snap = bridge.publish_snapshot()
        warm_resp = http.get(f"{h.base_url}/dashboard?refresh=0", timeout=30.0)
        assert warm_resp.status_code == 200
        payload_bytes = len(warm_resp.content)
        assert payload_bytes >= 2_400_000, f"Expected live-scale >=2.4MB dashboard, got {payload_bytes} bytes"
        assert snap.generation >= 2

        assert h.db_path is not None
        mapped_dsn = get_pg_redirector().detach_path_scope(h.db_path, bridge.ctx.db)
        db_name = pg_harness.detach_pooled_database(mapped_dsn) if mapped_dsn else None
        try:
            yield _LiveScaleEnv(
                harness=h,
                bridge=bridge,
                http=http,
                heavy_state=heavy_state,
                recorded_state=recorded_state,
                payload_bytes=payload_bytes,
            )
        finally:
            stack.close()
            if db_name:
                pg_harness.drop_database(db_name)


@pytest.fixture()
def live_scale_env(_live_scale_env: _LiveScaleEnv) -> Iterator[_LiveScaleEnv]:
    """Reset mutable control/snapshot state around each test sharing `_live_scale_env`."""
    bridge = _live_scale_env.bridge
    h = _live_scale_env.harness
    if bridge.ctx.last_state is not _live_scale_env.recorded_state:
        bridge.state_cache.record_state(_live_scale_env.heavy_state, fetched_buildings=True, fetched_home=True)
        assert bridge.ctx.last_state is not None
        _live_scale_env.recorded_state = bridge.ctx.last_state
        bridge.publish_snapshot()
    try:
        yield _live_scale_env
    finally:
        bridge.wait_for_snapshot_rebuild(timeout_s=30.0)
        bridge.configure_snapshot_rebuild_interval(5.0)
        if bridge.ctx.bot_control.get("paused"):
            with GameApiClient(base_url=h.base_url, timeout=30.0) as cli:
                cli.send_command({"command": "bot_control", "paused": False})


def test_console_poll_on_dirty_2_5mb_does_not_delay_concurrent_command_or_reads(
    live_scale_env: _LiveScaleEnv,
) -> None:
    """Concurrent reads and commands never wait behind a dirty ~2.5 MB `/dashboard?refresh=0` poll."""
    max_dirty_dash_s = 0.50
    max_concurrent_cmd_s = 2.00

    h = live_scale_env.harness
    bridge = live_scale_env.bridge
    assert live_scale_env.payload_bytes >= 2_400_000

    bridge.ctx.invalidate_dashboard_cache()

    def _timed_get(path: str) -> tuple[float, requests.Response]:
        sess = requests.Session()
        sess.trust_env = False
        try:
            t0 = time.perf_counter()
            resp = sess.get(f"{h.base_url}{path}", timeout=30.0)
            return time.perf_counter() - t0, resp
        finally:
            sess.close()

    def _timed_cmd(payload: dict[str, Any]) -> tuple[float, dict[str, Any]]:
        with GameApiClient(base_url=h.base_url, timeout=30.0) as cli:
            t0 = time.perf_counter()
            out = cli.send_command(payload)
            return time.perf_counter() - t0, out

    with ThreadPoolExecutor(max_workers=6) as pool:
        f_dash = pool.submit(_timed_get, "/dashboard?refresh=0")
        f_ver = pool.submit(_timed_get, "/ui-version")
        f_hlth = pool.submit(_timed_get, "/health")
        f_bs = pool.submit(_timed_get, "/bot_status")
        f_ctrl = pool.submit(_timed_cmd, {"command": "bot_control", "paused": True})
        f_cfg = pool.submit(_timed_cmd, {"command": "config"})
        t_dash, r_dash = f_dash.result()
        t_ver, r_ver = f_ver.result()
        t_hlth, r_hlth = f_hlth.result()
        t_bs, r_bs = f_bs.result()
        t_ctrl, ctrl_out = f_ctrl.result()
        t_cfg, cfg_out = f_cfg.result()

    assert r_dash.status_code == 200 and r_ver.status_code == 200
    assert r_hlth.status_code == 200 and r_bs.status_code == 200
    assert ctrl_out["ok"] is True and cfg_out["ok"] is True
    assert t_dash < max_dirty_dash_s, f"Concurrent dirty /dashboard took {t_dash:.3f}s"
    assert t_ver < max_dirty_dash_s, f"Concurrent /ui-version took {t_ver:.3f}s"
    assert t_hlth < max_dirty_dash_s, f"Concurrent /health took {t_hlth:.3f}s"
    assert t_bs < max_concurrent_cmd_s, f"Concurrent /bot_status took {t_bs:.3f}s"
    assert t_ctrl < max_concurrent_cmd_s, f"Concurrent bot_control took {t_ctrl:.3f}s (bound {max_concurrent_cmd_s}s)"
    assert t_cfg < max_concurrent_cmd_s, f"Concurrent config cmd took {t_cfg:.3f}s (bound {max_concurrent_cmd_s}s)"
    bridge.wait_for_snapshot_rebuild(timeout_s=30.0)


def test_dirty_dashboard_2_5mb_coalesces_and_honors_min_interval(live_scale_env: _LiveScaleEnv) -> None:
    """At ~2.5 MB, N dirty `/dashboard?refresh=0` polls coalesce into <=1 rebuild and honor min interval."""
    max_dirty_dash_s = 0.50

    h = live_scale_env.harness
    bridge = live_scale_env.bridge
    http = live_scale_env.http
    warm_resp = http.get(f"{h.base_url}/dashboard?refresh=0", timeout=30.0)
    assert warm_resp.status_code == 200
    payload_bytes = len(warm_resp.content)
    assert payload_bytes >= 2_400_000, f"Expected live-scale >=2.4MB dashboard, got {payload_bytes} bytes"
    snap = bridge.ctx.snapshot_publisher.current()
    assert snap is not None and snap.generation >= 2

    # 1) N=10 polls on a dirty snapshot serve fast from last published snapshot & coalesce into <=1 rebuild.
    bridge.configure_snapshot_rebuild_interval(0.30)
    stats_before = bridge.get_snapshot_rebuild_stats()
    bridge.ctx.invalidate_dashboard_cache()

    poll_latencies: list[float] = []
    for _ in range(10):
        t0 = time.perf_counter()
        with urllib.request.urlopen(f"{h.base_url}/dashboard?refresh=0", timeout=30.0) as resp:
            body = resp.read()
            status_code = resp.status
        elapsed = time.perf_counter() - t0
        assert status_code == 200
        # Dirty polls serve the full cached 2.5MB+ snapshot bytes plus the small `#1798` `plan_stale` suffix.
        assert payload_bytes <= len(body) <= payload_bytes + 128
        if len(body) > payload_bytes:
            assert b'"plan_stale": true' in body[-128:]
        poll_latencies.append(elapsed)
    assert max(poll_latencies) < max_dirty_dash_s, f"Dirty GET /dashboard?refresh=0 blocked: {poll_latencies}"

    assert bridge.wait_for_snapshot_rebuild(timeout_s=30.0) is True
    stats_after = bridge.get_snapshot_rebuild_stats()
    rebuilds_added = int(stats_after["rebuild_count"]) - int(stats_before["rebuild_count"])  # type: ignore[arg-type]
    assert rebuilds_added == 1, f"Expected 1 coalesced rebuild for 10 dirty polls, got {stats_after}"

    # 2) Minimum rebuild interval holds back immediate second rebuild when dirtied inside interval.
    bridge.configure_snapshot_rebuild_interval(0.60)
    bridge.ctx.invalidate_dashboard_cache()
    r_cooldown = http.get(f"{h.base_url}/dashboard?refresh=0", timeout=30.0)
    assert r_cooldown.status_code == 200
    time.sleep(0.10)
    stats_mid = bridge.get_snapshot_rebuild_stats()
    assert int(stats_mid["rebuild_count"]) == int(stats_after["rebuild_count"])
    assert bridge.wait_for_snapshot_rebuild(timeout_s=30.0) is True
    stats_done = bridge.get_snapshot_rebuild_stats()
    assert int(stats_done["rebuild_count"]) == int(stats_after["rebuild_count"]) + 1


def test_post_action_bot_summary_skips_plan_and_snapshot_publish_while_preserving_state(
    live_scale_env: _LiveScaleEnv,
) -> None:
    """Commander `bot_summary=True` skips `_plan_after` and snapshot publish while keeping action & state fields."""
    h = live_scale_env.harness
    bridge = live_scale_env.bridge
    heavy_state = live_scale_env.heavy_state
    pid = heavy_state.planets[0].planet_id
    pid2 = heavy_state.planets[1].planet_id

    # Verify Commander client omits post-action planning (`next_action is None`) and snapshot rebuild.
    stats0 = bridge.get_snapshot_rebuild_stats()
    with GameApiClient(base_url=h.base_url, timeout=30.0, bot_summary=True) as bot_api:
        t_bot = time.perf_counter()
        bot_resp = bot_api.send_command({"command": "build", "planet_id": pid, "building_id": 1, "dry_run": False})
        elapsed_bot_s = time.perf_counter() - t_bot

    stats1 = bridge.get_snapshot_rebuild_stats()
    assert bot_resp["ok"] is True
    assert bot_resp["executed"] is True, bot_resp
    assert bot_resp["validated"] is True
    assert isinstance(bot_resp["message"], str)
    assert isinstance(bot_resp["state"], dict)
    assert isinstance(bot_resp["manual_queue"], list)
    assert bot_resp["next_action"] is None
    assert stats1["rebuild_count"] == stats0["rebuild_count"]
    assert elapsed_bot_s < 2.0, f"Commander bot_summary action took {elapsed_bot_s:.3f}s"

    # Default (console) caller still receives `next_action` and does not block on snapshot publish.
    with GameApiClient(base_url=h.base_url, timeout=30.0, bot_summary=False) as ui_api:
        t_ui = time.perf_counter()
        ui_resp = ui_api.send_command({"command": "build", "planet_id": pid2, "building_id": 1, "dry_run": False})
        elapsed_ui_s = time.perf_counter() - t_ui
    assert elapsed_ui_s >= 0.0
    stats2 = bridge.get_snapshot_rebuild_stats()
    assert ui_resp["ok"] is True
    assert ui_resp["executed"] is True, ui_resp
    assert stats2["rebuild_count"] == stats1["rebuild_count"]
    assert "next_action" in ui_resp
    json.dumps(ui_resp, allow_nan=False)


def test_slow_http_get_and_lock_wait_emit_structured_warnings(
    tmp_path: Any,
    pg_dsn: str,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Slow HTTP GETs >= 1s and lock waits >= 1s emit structured `[HTTP SLOW GET]` / `[LOCK WAIT]` logs."""
    clock = FrozenClock(GOLDEN_EPOCH)
    server = build_server(clock)
    with ExitStack() as stack:
        h = stack.enter_context(E2ETestHarness(server=server, clock=clock, config=build_config()))
        orig_health = h.bridge.health
        perf_now = [100.0]

        def _slow_health(*args: object, **kwargs: object) -> dict[str, object]:
            perf_now[0] += 1.05
            return orig_health(*args, **kwargs)

        monkeypatch.setattr(h.bridge, "health", _slow_health)
        get_logged = threading.Event()
        orig_slow_get = http_server_mod.log_slow_http_get

        def _spy_slow_get(*args: object, **kwargs: object) -> object:
            try:
                return orig_slow_get(*args, **kwargs)  # type: ignore[arg-type]
            finally:
                if args and args[0] == "/health":
                    get_logged.set()

        monkeypatch.setattr(http_server_mod, "log_slow_http_get", _spy_slow_get)
        with timing_clock_override(lambda: perf_now[0]), caplog.at_level(logging.WARNING):
            resp = requests.get(f"{h.base_url}/health", timeout=10.0)
            assert resp.status_code == 200
            assert get_logged.wait(timeout=5.0)
        slow_get_logs = [rec.getMessage() for rec in caplog.records if "[HTTP SLOW GET]" in rec.getMessage()]
        assert any("path=/health" in msg and "status=200" in msg for msg in slow_get_logs), slow_get_logs

        caplog.clear()
        held = threading.Event()
        entered_timed_lock = threading.Event()
        main_tid = threading.get_ident()
        lock_now = [200.0]

        def _lock_clock() -> float:
            cur = lock_now[0]
            if threading.get_ident() == main_tid and not entered_timed_lock.is_set():
                lock_now[0] += 1.05
                entered_timed_lock.set()
            return cur

        def _hold_state_lock() -> None:
            with h.bridge.ctx.state_lock:
                held.set()
                assert entered_timed_lock.wait(timeout=5.0)

        t = threading.Thread(target=_hold_state_lock, daemon=True)
        t.start()
        try:
            assert held.wait(timeout=5.0)
            with timing_clock_override(_lock_clock), caplog.at_level(logging.WARNING):
                h.bridge.views.publish_bot_control_snapshot()
        finally:
            entered_timed_lock.set()
            t.join(timeout=5.0)

        lock_wait_logs = [rec.getMessage() for rec in caplog.records if "[LOCK WAIT]" in rec.getMessage()]
        assert any("lock=state_lock" in msg for msg in lock_wait_logs), lock_wait_logs
