"""Deterministic multi-thread tests for dashboard cache check-then-read races."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack
import threading

import pytest

from backend.runtime.bridge.bridge import ModularGameApiBridge
from tests.e2e.harness import E2ETestHarness
from tests.goldens.api_scenario import FrozenClock, build_config, build_server
from tests.goldens.scenarios import GOLDEN_EPOCH


class _InvalidatingKey:
    """Comparison probe that invalidates dashboard caches on another thread mid-check."""

    def __init__(self, trigger_invalidation: threading.Event, invalidation_done: threading.Event) -> None:
        self._trigger = trigger_invalidation
        self._done = invalidation_done
        self.calls = 0

    def __eq__(self, other: object) -> bool:
        _ = other
        self.calls += 1
        self._trigger.set()
        if not self._done.wait(timeout=5.0):
            raise TimeoutError("Invalidator thread did not finish before barrier timeout")
        return True


def _boot_bridge(stack: ExitStack) -> ModularGameApiBridge:
    clock = FrozenClock(GOLDEN_EPOCH)
    server = build_server(clock)
    harness = E2ETestHarness(server=server, clock=clock, config=build_config())
    h = stack.enter_context(harness)
    bridge = h.bridge
    assert isinstance(bridge, ModularGameApiBridge)
    plan_res = bridge.handle_command({"command": "plan", "dry_run": True})
    assert plan_res.get("ok") is True
    return bridge


def _run_on_worker_after_signal(
    fn: Callable[[], object], trigger: threading.Event, done: threading.Event
) -> tuple[threading.Thread, list[BaseException]]:
    errors: list[BaseException] = []

    def _worker() -> None:
        try:
            if not trigger.wait(timeout=5.0):
                raise TimeoutError("Barrier wait timed out")
            fn()
        except BaseException as exc:  # pragma: no cover - asserted empty by caller
            errors.append(exc)
        finally:
            done.set()

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    return t, errors


@pytest.mark.usefixtures("pg_dsn")
def test_sync_plan_cache_db_token_concurrent_invalidate_race(monkeypatch: pytest.MonkeyPatch) -> None:
    """Invalidating `ctx.dash_plan_cache_key` on another thread during token sync must not raise TypeError."""
    with ExitStack() as stack:
        bridge = _boot_bridge(stack)
        ctx = bridge.ctx
        orig_token_fn = ctx.db_total_changes_token

        # Keep `dash_*` caches cold on both passes so the exact final `_sync_plan_cache_db_token` call repeats.
        bridge.publish_snapshot()
        ctx.invalidate_dashboard_cache()

        key_populated_calls = 0

        def _counting_token() -> tuple[int, int, int] | None:
            nonlocal key_populated_calls
            if ctx.dash_plan_cache_key is not None:
                key_populated_calls += 1
            return orig_token_fn()

        monkeypatch.setattr(ctx, "db_total_changes_token", _counting_token)
        bridge.publish_snapshot()
        assert key_populated_calls >= 1
        target_call = key_populated_calls

        # Reset caches cleanly and fire cross-thread invalidation right inside that final sync call.
        ctx.invalidate_dashboard_cache()
        trigger = threading.Event()
        done = threading.Event()
        worker, worker_errors = _run_on_worker_after_signal(ctx.invalidate_dashboard_cache, trigger, done)

        current_call = 0
        fired = False

        def _raced_token() -> tuple[int, int, int] | None:
            nonlocal current_call, fired
            if ctx.dash_plan_cache_key is not None:
                current_call += 1
                if current_call == target_call and not fired:
                    fired = True
                    trigger.set()
                    assert done.wait(timeout=5.0)
                    assert ctx.dash_plan_cache_key is None
                    return (999_999, 0, 0)
            return orig_token_fn()

        monkeypatch.setattr(ctx, "db_total_changes_token", _raced_token)
        snap = bridge.publish_snapshot()
        worker.join(timeout=5.0)

        assert not worker_errors
        assert fired is True
        assert done.is_set()
        assert snap.full_payload.get("ok") is True
        assert ctx.dash_plan_cache_key is None


@pytest.mark.usefixtures("pg_dsn")
@pytest.mark.parametrize("target_cache", ["plan", "static", "action_graph", "active_ai"])
def test_dashboard_cache_check_then_read_concurrent_invalidate_race(target_cache: str) -> None:
    """Invalidating any memoized dashboard cache between key check and local read never crashes."""
    with ExitStack() as stack:
        bridge = _boot_bridge(stack)
        ctx = bridge.ctx
        bridge.publish_snapshot()

        trigger = threading.Event()
        done = threading.Event()
        probe = _InvalidatingKey(trigger, done)
        worker, worker_errors = _run_on_worker_after_signal(ctx.invalidate_dashboard_cache, trigger, done)

        if target_cache == "plan":
            assert ctx.dash_plan_cache_val is not None
            ctx.dash_plan_cache_key = probe
            snap = bridge.publish_snapshot()
            assert snap.full_payload.get("ok") is True
            assert ctx.dash_plan_cache_val is None
        elif target_cache == "static":
            assert ctx.dash_static_cache_json is not None
            ctx.dash_static_cache_key = probe
            snap = bridge.publish_snapshot()
            assert snap.full_payload.get("ok") is True
            assert ctx.dash_static_cache_json is None
        elif target_cache == "action_graph":
            assert ctx.dash_ag_cache_json is not None
            ctx.dash_ag_cache_key = probe
            snap = bridge.publish_snapshot()
            assert snap.full_payload.get("ok") is True
            assert ctx.dash_ag_cache_json is None
        else:
            expected = {"run_id": 42, "summary": {"actions_count": 1}}
            ctx.active_ai_cache_key = probe
            ctx.active_ai_cache = dict(expected)
            got = bridge.planner_jobs.get_active_ai_planner_locked()
            assert got == expected
            assert ctx.active_ai_cache is None

        worker.join(timeout=5.0)
        assert not worker_errors
        assert probe.calls >= 1
        assert done.is_set()
