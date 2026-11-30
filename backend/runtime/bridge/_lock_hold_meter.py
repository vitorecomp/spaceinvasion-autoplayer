"""Metered browser lock wrapper, command/priority binding, and unlocked DB telemetry flush."""

from __future__ import annotations

from collections.abc import Mapping
import logging
import threading
import time
from typing import Protocol, runtime_checkable

from backend.core.coercion import coerce_int
from backend.core.page_purpose import PAGE_LEDGER
from backend.runtime._lock_hold_context import (
    browser_lock_context,
    normalize_lock_command,
    normalize_lock_priority,
    resolve_command_lock_priority,
    resolve_current_lock_meta,
)
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS
from backend.runtime.bridge._lock_hold_stats import (
    LOCK_HOLD_LONG_EVENT,
    LOCK_HOLD_LONG_THRESHOLD_SECONDS,
    LOCK_HOLD_STATS_META_KEY,
    LockHoldTracker,
)
from backend.runtime.bridge._lock_timing import timing_perf_counter

_LOGGER = logging.getLogger(__name__)


class _PageLimiterLike(Protocol):
    def total_views(self) -> int: ...


class _BridgeDbLike(Protocol):
    def save_meta_json(self, key: str, payload: object, *, ts: float | None = None) -> None: ...


@runtime_checkable
class _DbMetaReader(Protocol):
    def load_meta_json(self, key: str) -> object: ...


class _LockHoldCtxLike(Protocol):
    @property
    def lock(self) -> object: ...

    @property
    def page_limiter(self) -> _PageLimiterLike: ...

    @property
    def db(self) -> _BridgeDbLike | None: ...

    @property
    def db_closed(self) -> bool: ...


def _total_page_limiter_views(ctx: _LockHoldCtxLike) -> int:
    try:
        return max(0, int(ctx.page_limiter.total_views()))
    except AttributeError:
        return 0


def _total_ledger_views() -> int:
    snap = PAGE_LEDGER.snapshot()
    return max(0, coerce_int(snap.get("total"), 0))


def _is_db_write_allowed(ctx: _LockHoldCtxLike) -> bool:
    if ctx.db is None or ctx.db_closed:
        return False
    from backend.runtime.bridge.universe_guard import is_universe_mismatch_blocked

    return not is_universe_mismatch_blocked(ctx)  # type: ignore[arg-type]


def _write_long_hold_event(
    ctx: _LockHoldCtxLike,
    *,
    command: str,
    priority: str,
    held_s: float,
    wait_s: float,
    pages_opened: int,
    now_wall: float,
) -> None:
    from backend.runtime.bridge._ledgers_plan_eval import record_runtime_event

    msg = f"{command} ({priority}) held browser_lock {held_s:.1f}s (wait {wait_s:.1f}s, pages {pages_opened})"
    details: dict[str, object] = {
        "command": command,
        "priority": priority,
        "seconds": round(held_s, 3),
        "wait_seconds": round(wait_s, 3),
        "pages": max(0, int(pages_opened)),
    }
    record_runtime_event(
        ctx,  # type: ignore[arg-type]
        LOCK_HOLD_LONG_EVENT,
        source="bridge",
        message=msg,
        details=details,
        ts=now_wall,
    )


class MeteredBrowserLock:
    """Wrap `threading.Lock()` to time every hold/wait and flush telemetry strictly unlocked."""

    def __init__(self, ctx: _LockHoldCtxLike, *, tracker: LockHoldTracker | None = None) -> None:
        self._ctx = ctx
        self._raw_lock = threading.Lock()
        self._tracker = tracker or LockHoldTracker()
        self._holder_tid: int | None = None
        self._holder_cmd: str = "unknown"
        self._holder_prio: str = "normal"
        self._holder_wait_s: float = 0.0
        self._holder_acquired_at: float = 0.0
        self._holder_start_limiter: int = 0
        self._holder_start_ledger: int = 0

    @property
    def tracker(self) -> LockHoldTracker:
        return self._tracker

    def locked(self) -> bool:
        return self._raw_lock.locked()

    def is_held_by_current_thread(self) -> bool:
        return self._raw_lock.locked() and self._holder_tid == threading.get_ident()

    def note_holder_meta(self, *, command: str | None = None, priority: str | None = None) -> None:
        """Update `(command, priority)` while the current thread already holds this lock."""
        if not self.is_held_by_current_thread():
            return
        if command is not None and command.strip():
            self._holder_cmd = normalize_lock_command(command)
        if priority is not None and priority.strip():
            self._holder_prio = normalize_lock_priority(priority)

    def _clear_holder_state_locked(self) -> None:
        self._holder_tid = None
        self._holder_cmd = "unknown"
        self._holder_prio = "normal"
        self._holder_wait_s = 0.0
        self._holder_acquired_at = 0.0
        self._holder_start_limiter = 0
        self._holder_start_ledger = 0

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        try:
            req_cmd, req_prio = resolve_current_lock_meta()
        except BRIDGE_RUNTIME_ERRORS:
            req_cmd, req_prio = "unknown", "normal"
        try:
            wait_start = timing_perf_counter()
        except BRIDGE_RUNTIME_ERRORS:
            wait_start = 0.0
        acquired = (
            self._raw_lock.acquire(blocking=blocking)
            if timeout == -1
            else self._raw_lock.acquire(blocking=blocking, timeout=timeout)
        )
        if not acquired:
            return False
        completed = False
        try:
            self._holder_tid = threading.get_ident()
            self._holder_cmd = req_cmd
            self._holder_prio = req_prio
            try:
                acq_at = timing_perf_counter()
                self._holder_wait_s = max(0.0, float(acq_at - wait_start)) if wait_start > 0.0 else 0.0
                self._holder_acquired_at = acq_at
            except BRIDGE_RUNTIME_ERRORS:
                self._holder_wait_s = 0.0
                self._holder_acquired_at = 0.0
            try:
                self._holder_start_limiter = _total_page_limiter_views(self._ctx)
                self._holder_start_ledger = _total_ledger_views()
            except BRIDGE_RUNTIME_ERRORS:
                self._holder_start_limiter = 0
                self._holder_start_ledger = 0
            completed = True
            return True
        finally:
            if not completed:
                self._clear_holder_state_locked()
                self._raw_lock.release()

    def release(self) -> None:
        if not self._raw_lock.locked():
            self._raw_lock.release()
            return
        cmd = self._holder_cmd
        prio = self._holder_prio
        wait_s = self._holder_wait_s
        acq_at = self._holder_acquired_at
        start_limiter = self._holder_start_limiter
        start_ledger = self._holder_start_ledger
        rel_at = 0.0
        end_limiter = 0
        end_ledger = 0
        try:
            try:
                rel_at = timing_perf_counter()
                end_limiter = _total_page_limiter_views(self._ctx)
                end_ledger = _total_ledger_views()
            except BRIDGE_RUNTIME_ERRORS:
                _LOGGER.debug("Browser-lock release timing/views meter failed", exc_info=True)
        finally:
            self._clear_holder_state_locked()
            self._raw_lock.release()

        # Telemetry recording and PostgreSQL writes run strictly after releasing `_raw_lock`.
        try:
            held_s = max(0.0, float(rel_at - acq_at)) if (acq_at > 0.0 and rel_at > 0.0) else 0.0
            pages_opened = max(max(0, end_limiter - start_limiter), max(0, end_ledger - start_ledger))
            self._record_post_release(
                command=cmd,
                priority=prio,
                held_s=held_s,
                wait_s=wait_s,
                pages_opened=pages_opened,
                now_wall=time.time(),
            )
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.warning("Browser-lock post-release telemetry failed", exc_info=True)

    def _record_post_release(
        self,
        *,
        command: str,
        priority: str,
        held_s: float,
        wait_s: float,
        pages_opened: int,
        now_wall: float,
    ) -> None:
        flush_payload = self._tracker.record_hold(
            command=command,
            priority=priority,
            held_s=held_s,
            wait_s=wait_s,
            now_wall=now_wall,
        )
        if self.is_held_by_current_thread() or not _is_db_write_allowed(self._ctx):
            return
        if held_s >= LOCK_HOLD_LONG_THRESHOLD_SECONDS:
            _write_long_hold_event(
                self._ctx,
                command=command,
                priority=priority,
                held_s=held_s,
                wait_s=wait_s,
                pages_opened=pages_opened,
                now_wall=now_wall,
            )
        if flush_payload is not None:
            self.write_meta_payload(flush_payload, now_wall=now_wall)
        from backend.runtime.bridge._runtime_stats_flush import flush_runtime_stats

        flush_runtime_stats(self._ctx, now_wall=now_wall)

    def write_meta_payload(self, payload: Mapping[str, object], *, now_wall: float) -> bool:
        db = self._ctx.db
        if self.is_held_by_current_thread() or db is None or not _is_db_write_allowed(self._ctx):
            return False
        try:
            db.save_meta_json(LOCK_HOLD_STATS_META_KEY, dict(payload), ts=now_wall)
            return True
        except BRIDGE_RUNTIME_ERRORS:
            self._tracker.mark_flush_failed()
            _LOGGER.debug("Failed to save %s metadata", LOCK_HOLD_STATS_META_KEY, exc_info=True)
            return False

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, *_exc: object) -> None:
        self.release()


def get_lock_hold_tracker(ctx: _LockHoldCtxLike) -> LockHoldTracker | None:
    """Return the `LockHoldTracker` attached to `ctx.lock`, if `ctx.lock` is metered."""
    lock_obj = ctx.lock
    return lock_obj.tracker if isinstance(lock_obj, MeteredBrowserLock) else None


def hydrate_lock_hold_stats(ctx: _LockHoldCtxLike, db: object, *, now_wall: float | None = None) -> None:
    """Hydrate `meta['lock_hold_stats']` into `ctx.lock`'s tracker without resetting counts."""
    tracker = get_lock_hold_tracker(ctx)
    if tracker is None or not isinstance(db, _DbMetaReader):
        return
    try:
        raw = db.load_meta_json(LOCK_HOLD_STATS_META_KEY)
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.debug("Failed to hydrate %s metadata", LOCK_HOLD_STATS_META_KEY, exc_info=True)
        return
    tracker.hydrate_from_meta(raw, now_wall=now_wall)


def flush_lock_hold_stats(
    ctx: _LockHoldCtxLike,
    *,
    force: bool = False,
    now_wall: float | None = None,
) -> bool:
    """Flush dirty `lock_hold_stats` counters to PostgreSQL, strictly outside `ctx.lock`."""
    lock_obj = ctx.lock
    if not isinstance(lock_obj, MeteredBrowserLock):
        return False
    if lock_obj.is_held_by_current_thread() or not _is_db_write_allowed(ctx):
        return False
    eff_wall = float(now_wall) if now_wall is not None else time.time()
    payload = lock_obj.tracker.take_flush_snapshot(now_wall=eff_wall, force=force)
    if payload is None:
        return False
    return lock_obj.write_meta_payload(payload, now_wall=eff_wall)


def note_active_browser_lock_meta(
    ctx: _LockHoldCtxLike,
    *,
    command: str | None = None,
    priority: str | None = None,
) -> None:
    """Refine `(command, priority)` on an active `MeteredBrowserLock` hold in the current thread."""
    lock_obj = ctx.lock
    if isinstance(lock_obj, MeteredBrowserLock):
        lock_obj.note_holder_meta(command=command, priority=priority)


def snapshot_lock_hold_stats(ctx: _LockHoldCtxLike, *, now_wall: float | None = None) -> dict[str, object] | None:
    """Return current bounded in-memory `lock_hold_stats` snapshot for `ctx`, if metered."""
    tracker = get_lock_hold_tracker(ctx)
    return tracker.snapshot(now_wall=now_wall) if tracker is not None else None


__all__ = [
    "MeteredBrowserLock",
    "browser_lock_context",
    "flush_lock_hold_stats",
    "get_lock_hold_tracker",
    "hydrate_lock_hold_stats",
    "note_active_browser_lock_meta",
    "resolve_command_lock_priority",
    "resolve_current_lock_meta",
    "snapshot_lock_hold_stats",
]
