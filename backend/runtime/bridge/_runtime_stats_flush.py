"""Unlocked PostgreSQL flush, startup hydration, and arrival/plan timing hooks for `runtime_stats`."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import logging
import threading
import time
from typing import Protocol, runtime_checkable
from weakref import WeakKeyDictionary

from backend.core.page_timing import PageLoadTimingSample, page_timing_session_scope
from backend.runtime._arrival_timing import arrival_timing_scope, note_first_browser_call, register_post_dispatch_flush
from backend.runtime._lock_timing import timing_perf_counter
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS
from backend.runtime.bridge._runtime_stats import (
    RUNTIME_STATS_EVENT_KIND,
    RUNTIME_STATS_META_KEY,
    RuntimeStatsTracker,
)

_LOGGER = logging.getLogger(__name__)
_TRACKERS_LOCK = threading.Lock()
_TRACKERS_BY_CTX: WeakKeyDictionary[object, RuntimeStatsTracker] = WeakKeyDictionary()
_FLUSH_IO_LOCKS: WeakKeyDictionary[object, threading.Lock] = WeakKeyDictionary()


@runtime_checkable
class _ThreadLockLike(Protocol):
    def is_held_by_current_thread(self) -> bool: ...


@runtime_checkable
class _MetaReaderLike(Protocol):
    def load_meta_json(self, key: str) -> object: ...


@runtime_checkable
class _MetaWriterLike(Protocol):
    def save_meta_json(self, key: str, payload: object, *, ts: float | None = None) -> None: ...


@runtime_checkable
class _HasLockProto(Protocol):
    lock: object


@runtime_checkable
class _HasDbProto(Protocol):
    db: object | None
    db_closed: bool


@runtime_checkable
class _HasClientPoolProto(Protocol):
    client_pool: object | None


def _ctx_client_pool(ctx: object) -> object | None:
    return ctx.client_pool if isinstance(ctx, _HasClientPoolProto) else None


def _is_lock_held_by_current_thread(ctx: object) -> bool:
    if not isinstance(ctx, _HasLockProto):
        return False
    lock_obj = ctx.lock
    if isinstance(lock_obj, _ThreadLockLike):
        try:
            return bool(lock_obj.is_held_by_current_thread())
        except RuntimeError:
            return True
    return False


def _is_db_write_allowed(ctx: object) -> bool:
    if not isinstance(ctx, _HasDbProto) or ctx.db is None or bool(ctx.db_closed):
        return False
    from backend.runtime.bridge.universe_guard import is_universe_mismatch_blocked

    return not is_universe_mismatch_blocked(ctx)  # type: ignore[arg-type]


def get_runtime_stats_tracker(ctx: object, *, create: bool = True) -> RuntimeStatsTracker | None:
    """Return the `RuntimeStatsTracker` associated with `ctx`, creating lazily if requested."""
    if ctx is None:
        return None
    with _TRACKERS_LOCK:
        try:
            tracker = _TRACKERS_BY_CTX.get(ctx)
        except TypeError:
            return None
        if isinstance(tracker, RuntimeStatsTracker):
            return tracker
        if not create:
            return None
        tracker = RuntimeStatsTracker()
        _TRACKERS_BY_CTX[ctx] = tracker
        return tracker


def _get_flush_io_lock(tracker: RuntimeStatsTracker) -> threading.Lock:
    with _TRACKERS_LOCK:
        lock = _FLUSH_IO_LOCKS.get(tracker)
        if lock is None:
            lock = threading.Lock()
            _FLUSH_IO_LOCKS[tracker] = lock
        return lock


def hydrate_runtime_stats(ctx: object, db: object, *, now_wall: float | None = None) -> None:
    """Hydrate `meta['runtime_stats']` into `ctx`'s tracker on bridge boot."""
    tracker = get_runtime_stats_tracker(ctx, create=True)
    if tracker is None or not isinstance(db, _MetaReaderLike):
        return
    eff_wall = float(now_wall) if now_wall is not None else time.time()
    try:
        raw = db.load_meta_json(RUNTIME_STATS_META_KEY)
        tracker.hydrate_from_meta(raw, now_wall=eff_wall)
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.debug("Failed to hydrate %s from meta", RUNTIME_STATS_META_KEY, exc_info=True)


def sync_driver_pool_stats(ctx: object, *, now_wall: float | None = None) -> bool:
    """Sync incremental driver pool attach/reattach counts into `ctx`'s tracker."""
    tracker = get_runtime_stats_tracker(ctx, create=True)
    if tracker is None:
        return False
    pool = _ctx_client_pool(ctx)
    if pool is None:
        return False
    eff_wall = float(now_wall) if now_wall is not None else time.time()
    return tracker.sync_driver_pool(pool, now_wall=eff_wall)


def record_first_browser_call_for_ctx(
    ctx: object,
    *,
    command_fallback: str | None = None,
    now_wall: float | None = None,
) -> bool:
    """Latch the first browser call in the active request/command and record its latency."""
    observed = note_first_browser_call(command_fallback=command_fallback)
    if observed is None:
        return False
    tracker = get_runtime_stats_tracker(ctx, create=True)
    if tracker is None:
        return False
    cmd, latency_s = observed
    tracker.record_first_browser_call(cmd, latency_s, now_wall=now_wall)
    return True


def record_plan_build_for_ctx(
    ctx: object,
    kind: str,
    duration_s: float,
    *,
    now_wall: float | None = None,
) -> None:
    """Record one plan-build latency observation for `ctx`."""
    tracker = get_runtime_stats_tracker(ctx, create=True)
    if tracker is not None:
        tracker.record_plan_build(kind, duration_s, now_wall=now_wall)


def record_page_load_for_ctx(
    ctx: object,
    sample: PageLoadTimingSample,
    *,
    now_wall: float | None = None,
) -> None:
    """Record one per-page-load multi-phase timing sample onto `ctx`'s tracker."""
    tracker = get_runtime_stats_tracker(ctx, create=True)
    if tracker is not None:
        tracker.record_page_load(sample, now_wall=now_wall)


@contextmanager
def page_timing_scope(ctx: object | None) -> Iterator[None]:
    """Bind per-page-load timing collection to `ctx`'s `RuntimeStatsTracker` cleanly."""
    if ctx is None:
        yield
        return
    with page_timing_session_scope(lambda sample: record_page_load_for_ctx(ctx, sample)):
        yield


@contextmanager
def track_plan_build_timing(ctx: object, kind: str = "heuristic") -> Iterator[None]:
    """Measure one plan-build duration via `timing_perf_counter()` without changing return values."""
    t0 = timing_perf_counter()
    try:
        yield
    finally:
        elapsed_s = max(0.0, timing_perf_counter() - t0)
        record_plan_build_for_ctx(ctx, kind, elapsed_s)
        flush_runtime_stats(ctx)


@contextmanager
def track_get_state_timing(ctx: object) -> Iterator[None]:
    """Scope `get_state` arrival and page-load timing cleanly and flush `runtime_stats` outside `ctx.lock`."""
    try:
        with arrival_timing_scope("get_state"), page_timing_scope(ctx):
            yield
    finally:
        flush_runtime_stats(ctx)


def _format_runtime_stats_event_message(details: dict[str, object]) -> str:
    pool = details.get("driver_pool")
    attach = int(pool.get("attach", 0)) if isinstance(pool, dict) else 0
    reattach = int(pool.get("reattach", 0)) if isinstance(pool, dict) else 0
    fbc = details.get("first_browser_call")
    fbc_cmds = len(fbc) if isinstance(fbc, dict) else 0
    pl = details.get("page_load")
    pl_total = sum(int(v.get("count", 0)) for v in pl.values() if isinstance(v, dict)) if isinstance(pl, dict) else 0
    plan_b = details.get("plan_build")
    heur = plan_b.get("heuristic") if isinstance(plan_b, dict) else None
    if isinstance(heur, dict):
        return (
            f"runtime_stats attach={attach} reattach={reattach} "
            f"fbc_cmds={fbc_cmds} heuristic_plan={heur.get('count', 0)} page_loads={pl_total}"
        )
    return f"runtime_stats attach={attach} reattach={reattach} fbc_cmds={fbc_cmds} page_loads={pl_total}"


def _write_runtime_stats_event(ctx: object, details: dict[str, object], *, now_wall: float) -> bool:
    from backend.runtime.bridge._ledgers_plan_eval import record_runtime_event

    msg = _format_runtime_stats_event_message(details)
    return bool(
        record_runtime_event(
            ctx,  # type: ignore[arg-type]
            RUNTIME_STATS_EVENT_KIND,
            source="bridge",
            message=msg,
            details=details,
            ts=now_wall,
        )
    )


def flush_runtime_stats(
    ctx: object,
    *,
    force: bool = False,
    now_wall: float | None = None,
) -> bool:
    """Persist dirty `meta['runtime_stats']` (`<=1/min`) and `runtime_events` (`<=1/10min`) unlocked."""
    pool = _ctx_client_pool(ctx)
    tracker = get_runtime_stats_tracker(ctx, create=False)
    if tracker is None:
        if pool is None:
            return False
        tracker = get_runtime_stats_tracker(ctx, create=True)
    if tracker is None or _is_lock_held_by_current_thread(ctx) or not _is_db_write_allowed(ctx):
        return False
    db = ctx.db if isinstance(ctx, _HasDbProto) else None
    if not isinstance(db, _MetaWriterLike):
        return False
    eff_wall = float(now_wall) if now_wall is not None else time.time()
    io_lock = _get_flush_io_lock(tracker)
    with io_lock:
        meta_payload, event_payload, prev_flush_wall, prev_event_wall = tracker.take_flush_snapshot(
            pool=pool,
            now_wall=eff_wall,
            force=force,
        )
        if meta_payload is None and event_payload is None:
            return False
        wrote = False
        event_ok = False
        if event_payload is not None:
            try:
                event_ok = _write_runtime_stats_event(ctx, event_payload, now_wall=eff_wall)
                if event_ok:
                    wrote = True
                else:
                    tracker.mark_event_flush_failed(prev_event_wall)
            except BRIDGE_RUNTIME_ERRORS:
                tracker.mark_event_flush_failed(prev_event_wall)
                _LOGGER.debug("Failed to record %s event", RUNTIME_STATS_EVENT_KIND, exc_info=True)
            if not event_ok and meta_payload is not None:
                meta_payload["last_event_at"] = round(prev_event_wall, 3) if prev_event_wall is not None else None
        if meta_payload is not None:
            try:
                db.save_meta_json(RUNTIME_STATS_META_KEY, meta_payload, ts=eff_wall)
                wrote = True
            except BRIDGE_RUNTIME_ERRORS:
                tracker.mark_meta_flush_failed(prev_flush_wall)
                _LOGGER.debug("Failed to save %s metadata", RUNTIME_STATS_META_KEY, exc_info=True)
        return wrote


def snapshot_runtime_stats(ctx: object, *, now_wall: float | None = None) -> dict[str, object] | None:
    """Return current bounded in-memory `runtime_stats` snapshot for `ctx`."""
    tracker = get_runtime_stats_tracker(ctx, create=True)
    if tracker is None:
        return None
    eff_wall = float(now_wall) if now_wall is not None else time.time()
    return tracker.snapshot(pool=_ctx_client_pool(ctx), now_wall=eff_wall)


register_post_dispatch_flush(flush_runtime_stats)


__all__ = [
    "flush_runtime_stats",
    "get_runtime_stats_tracker",
    "hydrate_runtime_stats",
    "page_timing_scope",
    "record_first_browser_call_for_ctx",
    "record_page_load_for_ctx",
    "record_plan_build_for_ctx",
    "snapshot_runtime_stats",
    "sync_driver_pool_stats",
    "track_get_state_timing",
    "track_plan_build_timing",
]
