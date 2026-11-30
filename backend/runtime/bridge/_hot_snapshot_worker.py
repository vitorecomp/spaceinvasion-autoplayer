"""Coalescing off-lock worker for `record_state_snapshot` + hot-table refreshes."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import logging
import threading
import time
from typing import Protocol

from backend.core.model import GameState
from backend.db.store import DB_RUNTIME_ERRORS
from backend.runtime._p0_deferred_state import (
    DeferredPersistCtxProto,
    is_p0_defer_db_persist_active,
    queue_p0_deferred_persist,
)
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS
from backend.runtime.bridge._runtime_persist_scope import (
    is_hot_snapshot_deferred,
    mark_runtime_persist_deferred,
    skip_hot_flush_on_persist_scope,
)
from backend.runtime.bridge._snapshot_rebuilder import mark_snapshot_dirty_for

_LOGGER = logging.getLogger(__name__)
# Capture real wall monotonic before tests patch module-level `time` clocks.
_REAL_MONOTONIC = time.monotonic


class SnapshotAsyncGateway(Protocol):
    """Subset of `RuntimeDatabaseGateway` used by off-lock snapshot coalescing."""

    def record_state_snapshot(
        self,
        state: GameState,
        *,
        planet_min_interval_seconds: float = 120.0,
        rank_min_interval_seconds: float = 180.0,
    ) -> list[dict[str, object]]: ...

    def record_full_state_snapshot(
        self,
        state: GameState,
        plan: Sequence[object] = (),
        *,
        source: str = "advisor",
        min_interval_seconds: float = 0.0,
    ) -> int: ...

    def submit_hot_snapshot_task(self, work_fn: Callable[[], None]) -> bool: ...


class HotSnapshotCoordinator:
    """Single-flight coalescing background worker with barrier `flush()` and clean `close()`."""

    def __init__(self, *, name: str = "si-hot-snap") -> None:
        self._name = name
        self._cond = threading.Condition()
        self._pending: Callable[[], None] | None = None
        self._running = False
        self._closed = False
        self._submitted_seq = 0
        self._completed_seq = 0
        self._error_count = 0
        self._worker: threading.Thread | None = None

    def enqueue(self, work_fn: Callable[[], None]) -> bool:
        """Queue `work_fn` (coalescing any not-yet-started work); return False if already closed."""
        with self._cond:
            if self._closed:
                return False
            self._pending = work_fn
            self._submitted_seq += 1
            if self._worker is None or not self._worker.is_alive():
                t = threading.Thread(target=self._run_loop, name=self._name, daemon=True)
                self._worker = t
                t.start()
            self._cond.notify_all()
            return True

    def flush(self, *, timeout_s: float = 5.0) -> bool:
        """Wait until all previously queued work has finished or `timeout_s` elapses."""
        deadline = _REAL_MONOTONIC() + max(0.0, float(timeout_s))
        with self._cond:
            if self._worker is not None and threading.current_thread() is self._worker:
                return True
            target = self._submitted_seq
            while self._completed_seq < target or (self._running and self._pending is not None):
                remaining = deadline - _REAL_MONOTONIC()
                if remaining <= 0.0:
                    return False
                self._cond.wait(timeout=min(remaining, 0.25))
            return self._completed_seq >= target

    def close(self, *, timeout_s: float = 2.0) -> None:
        """Drain pending work cleanly and stop the background thread."""
        deadline = _REAL_MONOTONIC() + max(0.0, float(timeout_s))
        with self._cond:
            target = self._submitted_seq
            while self._completed_seq < target and not self._closed:
                remaining = deadline - _REAL_MONOTONIC()
                if remaining <= 0.0:
                    break
                self._cond.wait(timeout=min(remaining, 0.25))
            self._closed = True
            self._pending = None
            worker = self._worker
            self._cond.notify_all()
        if worker is not None and worker is not threading.current_thread():
            remaining = max(0.0, deadline - _REAL_MONOTONIC())
            worker.join(timeout=remaining)
            with self._cond:
                if not worker.is_alive():
                    self._worker = None

    @property
    def error_count(self) -> int:
        with self._cond:
            return int(self._error_count)

    def _run_loop(self) -> None:
        while True:
            with self._cond:
                while self._pending is None and not self._closed:
                    self._cond.wait(timeout=1.0)
                if self._closed and self._pending is None:
                    self._cond.notify_all()
                    return
                work = self._pending
                self._pending = None
                seq_at_start = self._submitted_seq
                self._running = True
            try:
                if work is not None:
                    work()
            except DB_RUNTIME_ERRORS + BRIDGE_RUNTIME_ERRORS:
                with self._cond:
                    self._error_count += 1
                _LOGGER.warning("hot snapshot worker failed during async write", exc_info=True)
            finally:
                with self._cond:
                    self._running = False
                    if seq_at_start > self._completed_seq:
                        self._completed_seq = seq_at_start
                    self._cond.notify_all()


def enqueue_gateway_state_snapshot(
    db: SnapshotAsyncGateway,
    state: GameState,
    *,
    on_rank_samples: Callable[[list[dict[str, object]]], None] | None = None,
    full_min_interval_seconds: float = 600.0,
) -> bool:
    """Run `record_state_snapshot` + due `record_full_state_snapshot` off-lock via `db`'s worker."""

    def _job() -> None:
        samples = [dict(r) for r in db.record_state_snapshot(state) if isinstance(r, Mapping)]
        if on_rank_samples is not None and samples:
            on_rank_samples(samples)
        db.record_full_state_snapshot(
            state,
            (),
            source="bridge",
            min_interval_seconds=full_min_interval_seconds,
        )

    return db.submit_hot_snapshot_task(_job)


class _CommitSnapshotGateway(SnapshotAsyncGateway, Protocol):
    def flush_pending_state_writes(self, *, timeout_s: float = 5.0) -> bool: ...


class _SnapshotCommitContext(DeferredPersistCtxProto, Protocol):
    snapshot_dirty: bool


def commit_gateway_state_snapshot(
    ctx: _SnapshotCommitContext,
    db: _CommitSnapshotGateway,
    merged: GameState,
    *,
    persist_runtime_fn: Callable[[], None],
    full_min_interval_seconds: float = 600.0,
) -> None:
    """Persist state/rank/full snapshots via P0 deferral, off-lock hot worker, or synchronous DB writes."""
    if is_p0_defer_db_persist_active():
        queue_p0_deferred_persist(ctx, merged_state=merged, runtime_needed=True, persist_fn=persist_runtime_fn)
        return
    if is_hot_snapshot_deferred():

        def _apply_rank_samples(samples: list[dict[str, object]]) -> None:
            ctx.rank_samples = samples
            ctx.snapshot_dirty = True
            mark_snapshot_dirty_for(ctx)

        enqueue_gateway_state_snapshot(
            db,
            merged,
            on_rank_samples=_apply_rank_samples,
            full_min_interval_seconds=full_min_interval_seconds,
        )
    else:
        try:
            db.flush_pending_state_writes()
        except AttributeError:
            pass
        ctx.rank_samples = [dict(r) for r in db.record_state_snapshot(merged) if isinstance(r, Mapping)]
        db.record_full_state_snapshot(merged, (), source="bridge", min_interval_seconds=full_min_interval_seconds)
    if not mark_runtime_persist_deferred(ctx):
        with skip_hot_flush_on_persist_scope(True):
            persist_runtime_fn()


__all__ = [
    "HotSnapshotCoordinator",
    "SnapshotAsyncGateway",
    "commit_gateway_state_snapshot",
    "enqueue_gateway_state_snapshot",
]
