"""Regression tests for `lock-light`: lock-free `/bot_status`, off-lock `plan(refresh=False)`, split timings, and `/state` byte parity."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack
import json
import logging
import threading
import time

import pytest
import requests

from backend.core.catalog.json_sanitize import PreSanitizedJsonDict
import backend.runtime.api.http_server as http_server_mod
from backend.runtime.bridge._helpers import sanitize_finite_json
from backend.runtime.bridge._lock_timing import timing_clock_override
from backend.runtime.bridge.bridge import ModularGameApiBridge
from backend.runtime.commander_client import GameApiClient
from tests.e2e.harness import E2ETestHarness
from tests.goldens.api_scenario import FrozenClock, build_config, build_server
from tests.goldens.scenarios import GOLDEN_EPOCH
from tests.unit.runtime.test_console_cost import _populate_live_scale_dashboard


def _spy_log_hook(
    monkeypatch: pytest.MonkeyPatch,
    attr: str,
    *,
    match_first_arg: str | None = None,
) -> threading.Event:
    """Wrap an `http_server` slow-log emitter so tests wait deterministically without sleeps."""
    done = threading.Event()
    orig = getattr(http_server_mod, attr)

    def _wrapped(*args: object, **kwargs: object) -> object:
        try:
            return orig(*args, **kwargs)
        finally:
            if match_first_arg is None or (args and args[0] == match_first_arg):
                done.set()

    monkeypatch.setattr(http_server_mod, attr, _wrapped)
    return done


def _measure_bot_status_ms(
    http: requests.Session,
    base_url: str,
    *,
    samples_count: int = 5,
    check_body: Callable[[dict[str, object]], None] | None = None,
) -> list[float]:
    """Send 1 warm-up GET /bot_status then `samples_count` timed requests, asserting 200 and `ok` on all."""

    def _fetch_and_check() -> float:
        t0 = time.perf_counter()
        resp = http.get(f"{base_url}/bot_status", timeout=5.0)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        if check_body is not None:
            check_body(body)
        return elapsed_ms

    _fetch_and_check()
    return [_fetch_and_check() for _ in range(samples_count)]


@pytest.mark.usefixtures("pg_dsn")
def test_bot_status_answers_under_50ms_while_plan_refresh_false_is_held_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`plan(refresh=False)` snapshots state briefly and builds outside `state_lock`, keeping `/bot_status` < 50 ms."""
    with ExitStack() as stack:
        clock = FrozenClock(GOLDEN_EPOCH)
        server = build_server(clock)
        http = requests.Session()
        http.trust_env = False
        stack.callback(http.close)
        h = stack.enter_context(E2ETestHarness(server=server, clock=clock, config=build_config()))
        h.api.get_state(include_buildings=True)
        assert isinstance(h.bridge, ModularGameApiBridge)
        h.bridge.publish_snapshot()

        in_plan = threading.Event()
        release_plan = threading.Event()
        orig_plan_with_summary = h.bridge.plan_assembly.plan_with_summary

        def _blocked_plan(*args: object, **kwargs: object) -> object:
            in_plan.set()
            assert release_plan.wait(timeout=10.0)
            return orig_plan_with_summary(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(h.bridge.plan_assembly, "plan_with_summary", _blocked_plan)

        plan_result: list[dict[str, object]] = []

        def _run_plan() -> None:
            resp = http.post(f"{h.base_url}/command", json={"command": "plan", "refresh": False}, timeout=15.0)
            assert resp.status_code == 200
            plan_result.append(resp.json())

        t = threading.Thread(target=_run_plan, daemon=True)
        t.start()
        try:
            assert in_plan.wait(timeout=5.0)
            # 1) `plan(refresh=False)` must not hold `state_lock` during planning/DB work.
            acquired = h.bridge.ctx.state_lock.acquire(blocking=False)
            assert acquired is True, "plan(refresh=False) held state_lock while building response"
            h.bridge.ctx.state_lock.release()

            # 2) `/bot_status` must respond well under 50 ms while `plan(refresh=False)` is blocked.
            samples = _measure_bot_status_ms(http, h.base_url)
            formatted = [round(s, 1) for s in samples]
            assert min(samples) < 50.0, (
                f"/bot_status min={min(samples):.1f} ms >= 50.0 ms while plan(refresh=False) was held "
                f"(samples={formatted})"
            )
        finally:
            release_plan.set()
            t.join(timeout=10.0)

        assert plan_result and plan_result[0]["ok"] is True


@pytest.mark.usefixtures("pg_dsn")
def test_bot_status_uses_nonblocking_fallback_under_50ms_when_state_lock_held(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When another thread holds `ctx.state_lock`, `/bot_status` falls back lock-free in < 50 ms with live tick-start fields."""
    with ExitStack() as stack:
        clock = FrozenClock(GOLDEN_EPOCH)
        server = build_server(clock)
        http = requests.Session()
        http.trust_env = False
        stack.callback(http.close)
        h = stack.enter_context(E2ETestHarness(server=server, clock=clock, config=build_config()))
        h.api.get_state(include_buildings=True)
        assert isinstance(h.bridge, ModularGameApiBridge)
        h.bridge.publish_snapshot()

        held = threading.Event()
        release = threading.Event()

        def _hold_state_lock() -> None:
            with h.bridge.ctx.state_lock:
                held.set()
                release.wait(timeout=10.0)

        holder = threading.Thread(target=_hold_state_lock, daemon=True)
        holder.start()
        try:
            assert held.wait(timeout=5.0)

            def _check_busy_body(body: dict[str, object]) -> None:
                assert body["busy"] is True
                assert isinstance(body["strategy_config"], dict)
                assert isinstance(body["enemy_spy_watch_active"], bool)
                assert "seconds_since_last_valid_home_observation" in body

            with caplog.at_level(logging.WARNING):
                samples = _measure_bot_status_ms(http, h.base_url, check_body=_check_busy_body)
            formatted = [round(s, 1) for s in samples]
            assert min(samples) < 50.0, (
                f"/bot_status min={min(samples):.1f} ms >= 50.0 ms behind held state_lock (samples={formatted})"
            )
            assert not any("caller=get_bot_control" in rec.getMessage() for rec in caplog.records)
        finally:
            release.set()
            holder.join(timeout=5.0)


@pytest.mark.usefixtures("pg_dsn")
def test_get_state_presanitized_byte_identical_and_emits_split_timing_log(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`/state` returns `PreSanitizedJsonDict` with byte-identical HTTP JSON and split timing logs when >= 1 s."""
    with ExitStack() as stack:
        clock = FrozenClock(GOLDEN_EPOCH)
        server = build_server(clock)
        http = requests.Session()
        http.trust_env = False
        stack.callback(http.close)
        h = stack.enter_context(E2ETestHarness(server=server, clock=clock, config=build_config()))
        h.api.get_state(include_buildings=True)
        assert isinstance(h.bridge, ModularGameApiBridge)
        _populate_live_scale_dashboard(h.bridge)

        # 1) Byte-identical verification on live-scale `~1.8+ MB` `/state` payload.
        in_proc_state = h.bridge.get_state(include_buildings=True)
        assert isinstance(in_proc_state, PreSanitizedJsonDict)
        resp_fast = http.get(f"{h.base_url}/state?include_buildings=1", timeout=30.0)
        assert resp_fast.status_code == 200
        raw_bytes = resp_fast.content
        resanitized_bytes = json.dumps(
            sanitize_finite_json(dict(json.loads(raw_bytes))),
            allow_nan=False,
        ).encode("utf-8")
        assert raw_bytes == resanitized_bytes

        # 2) Slow `GET /state` (>= 1 s) logs all split-timing keys, flags, and page counter cleanly.
        step_clock = [100.0]

        def _fake_clock() -> float:
            val = step_clock[0]
            step_clock[0] += 0.25
            return val

        orig_read_snap = h.bridge.state_cache.read_snapshot

        def _timed_read_snap(*args: object, **kwargs: object) -> object:
            step_clock[0] += 1.25
            return orig_read_snap(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(h.bridge.state_cache, "read_snapshot", _timed_read_snap)
        get_logged = _spy_log_hook(monkeypatch, "log_slow_http_get", match_first_arg="/state")
        h.bridge.ctx.last_snapshot_at = -1.0
        with timing_clock_override(_fake_clock), caplog.at_level(logging.WARNING):
            resp_slow = http.get(f"{h.base_url}/state?include_buildings=1", timeout=30.0)
            assert resp_slow.status_code == 200
            assert get_logged.wait(timeout=5.0), "HTTP handler did not finish slow-GET logging"
        slow_logs = [
            rec.getMessage()
            for rec in caplog.records
            if "[HTTP SLOW GET]" in rec.getMessage() and "path=/state" in rec.getMessage()
        ]
        assert slow_logs, [rec.getMessage() for rec in caplog.records]
        line = slow_logs[-1]
        for token in (
            "browser_lock_wait_ms=",
            "read_snapshot_ms=",
            "post_syncs_ms=",
            "record_state_ms=",
            "serialize_ms=",
            "send_json_ms=",
            "b=1",
            "r=",
            "s=",
            "h=",
            "cache_hit=0",
            "pages=",
        ):
            assert token in line, line


@pytest.mark.usefixtures("pg_dsn")
def test_slow_browser_command_10s_emits_split_timing_log(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Browser commands >= 10 s log `[SLOW BROWSER CMD]` split timings; fast or non-browser commands stay quiet."""
    with ExitStack() as stack:
        clock = FrozenClock(GOLDEN_EPOCH)
        server = build_server(clock)
        h = stack.enter_context(E2ETestHarness(server=server, clock=clock, config=build_config()))
        st = h.api.get_state(include_buildings=True)
        assert isinstance(h.bridge, ModularGameApiBridge)
        pid = int(st.planets[0].planet_id)

        sim_clock = [50.0]

        def _fake_clock() -> float:
            val = sim_clock[0]
            sim_clock[0] += 0.05
            return val

        orig_exec = h.bridge.ctx.live_executor.execute_action

        def _slow_exec(*args: object, **kwargs: object) -> object:
            sim_clock[0] += 10.6
            return orig_exec(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(h.bridge.ctx.live_executor, "execute_action", _slow_exec)
        cmd_logged = _spy_log_hook(monkeypatch, "log_slow_browser_cmd")
        with timing_clock_override(_fake_clock), caplog.at_level(logging.WARNING):
            with GameApiClient(base_url=h.base_url, timeout=30.0, bot_summary=True) as cli:
                res = cli.send_command({"command": "build", "planet_id": pid, "building_id": 1, "dry_run": False})
                assert res["ok"] is True
            assert cmd_logged.wait(timeout=5.0), "HTTP handler did not finish [SLOW BROWSER CMD] emission"

        cmd_logs = [rec.getMessage() for rec in caplog.records if "[SLOW BROWSER CMD]" in rec.getMessage()]
        assert cmd_logs, [rec.getMessage() for rec in caplog.records]
        line = cmd_logs[-1]
        for token in (
            "cmd=build",
            "status=200",
            "elapsed_ms=",
            "lock_wait_ms=",
            "selenium_ms=",
            "after_state_ms=",
            "serialize_ms=",
            "bot_summary=1",
            "pages=",
        ):
            assert token in line, line

        # Fast browser commands (< 10 s) and slow non-browser commands must NOT log `[SLOW BROWSER CMD]`.
        caplog.clear()
        monkeypatch.setattr(h.bridge.ctx.live_executor, "execute_action", orig_exec)
        sim_clock[0] = 50.0
        with timing_clock_override(_fake_clock), caplog.at_level(logging.WARNING):
            with GameApiClient(base_url=h.base_url, timeout=30.0, bot_summary=False) as cli:
                cmd_logged.clear()
                fast_res = cli.send_command({"command": "build", "planet_id": pid, "building_id": 2, "dry_run": True})
                assert fast_res["ok"] is True
                assert cmd_logged.wait(timeout=5.0), "HTTP handler did not finish post-command logging"
                orig_plan = h.bridge.plan_assembly.plan_with_summary

                def _slow_non_browser(*args: object, **kwargs: object) -> object:
                    sim_clock[0] += 11.0
                    return orig_plan(*args, **kwargs)  # type: ignore[arg-type]

                monkeypatch.setattr(h.bridge.plan_assembly, "plan_with_summary", _slow_non_browser)
                cmd_logged.clear()
                plan_res = cli.send_command({"command": "plan", "refresh": False})
                assert plan_res["ok"] is True
                assert cmd_logged.wait(timeout=5.0), "HTTP handler did not finish post-command logging"
        assert not [rec for rec in caplog.records if "[SLOW BROWSER CMD]" in rec.getMessage()]
