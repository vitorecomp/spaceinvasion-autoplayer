"""Reload-safe shutdown orchestration and bounded browser-lock drain for `BridgeLifecycleService`."""

from __future__ import annotations

from collections.abc import Callable
import logging
from typing import TYPE_CHECKING

from backend.runtime.bridge._driver_pool import close_bridge_client
from backend.runtime.bridge._gate_hygiene import has_post_gate_deferred_syncs
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, redact_api_payload
from backend.runtime.bridge._hostile_unseen_ttl import has_persisted_hostile_lifecycle_state
from backend.runtime.bridge._lock_hold_meter import browser_lock_context, flush_lock_hold_stats
from backend.runtime.bridge._p0_deferred_persist import (
    flush_p0_deferred_outside_worker,
    should_persist_on_bridge_close,
)
from backend.runtime.bridge._planner_jobs_lifecycle import close_planner_workers
from backend.runtime.bridge._shutdown_marker import (
    EVENT_UNCLEAN_SHUTDOWN,
    INFLIGHT_BROWSER_CMD_MARKER_PREFIX,
    browser_command_marker_scope,
    check_and_emit_unclean_shutdown_event,
    clear_browser_command_marker,
    resolve_inflight_marker_path,
    update_inflight_browser_action,
    update_inflight_browser_command,
)
from backend.runtime.bridge._shutdown_state import (
    HTTP_RESPONSE_DRAIN_BUDGET_S,
    BridgeShuttingDownError,
    ShutdownState,
    get_shutdown_state,
    has_inflight_browser_command,
    inflight_http_request_scope,
    is_shutting_down,
    raise_if_shutting_down,
    wait_for_inflight_http_responses,
)
from backend.runtime.bridge._snapshot_rebuilder import close_snapshot_rebuilder, get_rebuild_coordinator

if TYPE_CHECKING:
    from backend.runtime.bridge._context import BridgeContext

_LOGGER = logging.getLogger(__name__)

PLANNER_SHUTDOWN_BUDGET_S: float = 1.5
SNAPSHOT_SHUTDOWN_JOIN_S: float = 0.5
SWEEP_SHUTDOWN_JOIN_S: float = 1.0
BROWSER_DRAIN_BUDGET_S: float = 95.0
PERSIST_LOCK_BUDGET_S: float = 2.0


def begin_bridge_shutdown(ctx: BridgeContext) -> bool:
    """Transition `ctx` into shutdown drain: block new browser/planner work and signal background workers."""
    st = get_shutdown_state(ctx, create=True)
    first = True
    if st is not None:
        with st.lock:
            first = not st.shutting_down
            st.shutting_down = True

    with ctx.planner_jobs_lock:
        ctx.planner_closed = True
        cancels = list(ctx.planner_proc_cancels.values())
    for cancel_fn in cancels:
        try:
            cancel_fn()
        except OSError:
            pass

    ctx.sweep_stop_event.set()
    ctx.sweep_preempt_event.set()
    ctx.sweep_wake_event.set()
    get_rebuild_coordinator(ctx).stop_event.set()
    return first


def _acquire_browser_lock_for_close(
    ctx: BridgeContext,
    *,
    drain_timeout_s: float,
    persist_lock_timeout_s: float,
) -> tuple[bool, bool]:
    """Wait boundedly for one in-flight browser command, then acquire `ctx.lock` within persist budget."""
    st = get_shutdown_state(ctx, create=True)
    drain_budget = max(0.0, float(drain_timeout_s))
    persist_budget = max(0.0, float(persist_lock_timeout_s))

    drain_timed_out = False
    if st is not None and has_inflight_browser_command(ctx) and not st.active_done_ev.wait(timeout=drain_budget):
        drain_timed_out = True
        with browser_lock_context("lifecycle_close"):
            return ctx.lock.acquire(blocking=False), True

    with browser_lock_context("lifecycle_close"):
        acquired = (
            ctx.lock.acquire(blocking=False)
            if persist_budget <= 0.0
            else ctx.lock.acquire(blocking=True, timeout=persist_budget)
        )
    return acquired, drain_timed_out


def _should_persist_on_close(ctx: BridgeContext) -> bool:
    return bool(
        ctx.db is not None
        and (
            ctx.page_limiter.total_views() > 0
            or ctx.last_state is not None
            or ctx.last_snapshot_at > 0.0
            or has_post_gate_deferred_syncs(ctx)
            or has_persisted_hostile_lifecycle_state(ctx)
        )
    )


def close_bridge_safely(
    ctx: BridgeContext,
    *,
    persist_fn: Callable[[], None],
    stop_sweep_fn: Callable[[], None] | None,
    browser_drain_timeout_s: float | None = None,
    persist_lock_timeout_s: float | None = None,
) -> None:
    """Drain shutdown safely: block new work, cancel workers <=1.5s, drain 1 browser cmd, persist boundedly."""
    begin_bridge_shutdown(ctx)
    close_planner_workers(ctx, join_timeout_s=PLANNER_SHUTDOWN_BUDGET_S)
    close_snapshot_rebuilder(ctx, join_timeout_s=SNAPSHOT_SHUTDOWN_JOIN_S)
    if stop_sweep_fn is not None:
        stop_sweep_fn()
    flush_lock_hold_stats(ctx, force=True)
    from backend.runtime.bridge._runtime_stats_flush import flush_runtime_stats

    flush_runtime_stats(ctx, force=True)

    eff_drain = BROWSER_DRAIN_BUDGET_S if browser_drain_timeout_s is None else max(0.0, float(browser_drain_timeout_s))
    eff_persist = PERSIST_LOCK_BUDGET_S if persist_lock_timeout_s is None else max(0.0, float(persist_lock_timeout_s))
    acquired, drain_timed_out = _acquire_browser_lock_for_close(
        ctx,
        drain_timeout_s=eff_drain,
        persist_lock_timeout_s=eff_persist,
    )
    try:
        if not acquired:
            _LOGGER.warning(
                "Shutdown persist proceeded without browser_lock after budget expired (drain_timeout=%s, persist_budget=%.2fs)",
                drain_timed_out,
                eff_persist,
            )
        close_bridge_client(ctx)
        flush_p0_deferred_outside_worker(ctx, timeout_s=5.0)
        if not ctx.db_closed:
            if ctx.db is not None:
                try:
                    ctx.db.flush_pending_state_writes(timeout_s=2.0)
                except (AttributeError,) + BRIDGE_RUNTIME_ERRORS:
                    _LOGGER.debug("Failed to flush pending state writes on bridge close", exc_info=True)
            if _should_persist_on_close(ctx) or should_persist_on_bridge_close(ctx):
                try:
                    persist_fn()
                except BRIDGE_RUNTIME_ERRORS:
                    _LOGGER.debug("Failed to flush runtime state on bridge close", exc_info=True)
            ctx.db_closed = True
            if ctx.db is not None:
                try:
                    ctx.db.close()
                except BRIDGE_RUNTIME_ERRORS as exc:
                    _LOGGER.debug("Failed to close DB on bridge close: %s", redact_api_payload(exc))
    finally:
        if acquired:
            ctx.lock.release()


__all__ = [
    "BROWSER_DRAIN_BUDGET_S",
    "BridgeShuttingDownError",
    "EVENT_UNCLEAN_SHUTDOWN",
    "HTTP_RESPONSE_DRAIN_BUDGET_S",
    "INFLIGHT_BROWSER_CMD_MARKER_PREFIX",
    "PERSIST_LOCK_BUDGET_S",
    "PLANNER_SHUTDOWN_BUDGET_S",
    "SNAPSHOT_SHUTDOWN_JOIN_S",
    "SWEEP_SHUTDOWN_JOIN_S",
    "ShutdownState",
    "begin_bridge_shutdown",
    "browser_command_marker_scope",
    "check_and_emit_unclean_shutdown_event",
    "clear_browser_command_marker",
    "close_bridge_safely",
    "get_shutdown_state",
    "has_inflight_browser_command",
    "inflight_http_request_scope",
    "is_shutting_down",
    "raise_if_shutting_down",
    "resolve_inflight_marker_path",
    "update_inflight_browser_action",
    "update_inflight_browser_command",
    "wait_for_inflight_http_responses",
]
