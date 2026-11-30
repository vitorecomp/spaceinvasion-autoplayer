"""Request/action-scoped deferral helpers for `persist_runtime_state` and hot DB snapshots."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import sys

from backend.runtime._p0_deferred_state import is_p0_defer_db_persist_active, persist_runtime_or_defer


@dataclass
class _RuntimePersistState:
    ctx: object
    flush_fn: Callable[[], None]
    dirty: bool = False


_RUNTIME_PERSIST_STATE: ContextVar[_RuntimePersistState | None] = ContextVar(
    "_RUNTIME_PERSIST_STATE",
    default=None,
)
_SKIP_HOT_FLUSH_ON_PERSIST: ContextVar[bool] = ContextVar(
    "_SKIP_HOT_FLUSH_ON_PERSIST",
    default=False,
)
_DEFERRED_HOT_SNAPSHOT: ContextVar[bool] = ContextVar(
    "_DEFERRED_HOT_SNAPSHOT",
    default=False,
)


def is_runtime_persist_deferred(ctx: object) -> bool:
    """Return True when an active execution scope will coalesce `persist_runtime_state` for `ctx`."""
    active = _RUNTIME_PERSIST_STATE.get()
    return active is not None and active.ctx is ctx


def mark_runtime_persist_deferred(ctx: object) -> bool:
    """Mark `ctx` dirty inside an active deferred persist scope; return False if no scope is active."""
    active = _RUNTIME_PERSIST_STATE.get()
    if active is None or active.ctx is not ctx:
        return False
    active.dirty = True
    return True


def persist_or_defer_runtime_state(ctx: object, persist_fn: Callable[[], None]) -> None:
    """Defer `persist_fn()` to P0 worker or scope exit when active, otherwise run immediately."""
    if is_p0_defer_db_persist_active():
        persist_runtime_or_defer(ctx, persist_fn)
        return
    if not mark_runtime_persist_deferred(ctx):
        persist_fn()


def is_hot_flush_deferred_on_persist() -> bool:
    """Return True when `persist_runtime_state` should skip draining async hot-snapshot writes."""
    return bool(_SKIP_HOT_FLUSH_ON_PERSIST.get())


def is_hot_snapshot_deferred() -> bool:
    """Return True when `record_state_snapshot` should run off-lock on the coalescing worker."""
    return bool(_DEFERRED_HOT_SNAPSHOT.get())


@contextmanager
def skip_hot_flush_on_persist_scope(enabled: bool = True) -> Iterator[None]:
    """Suppress implicit `flush_pending_state_writes()` during `bridge_runtime_state` persistence."""
    token = _SKIP_HOT_FLUSH_ON_PERSIST.set(bool(enabled))
    try:
        yield
    finally:
        _SKIP_HOT_FLUSH_ON_PERSIST.reset(token)


@contextmanager
def deferred_hot_snapshot_scope(enabled: bool = True) -> Iterator[None]:
    """Enable off-lock coalescing of state snapshot + hot-table refreshes within this scope."""
    token = _DEFERRED_HOT_SNAPSHOT.set(bool(enabled))
    try:
        yield
    finally:
        _DEFERRED_HOT_SNAPSHOT.reset(token)


@contextmanager
def deferred_runtime_persist_scope(
    ctx: object,
    *,
    flush_fn: Callable[[], None],
    always_flush: bool = False,
    skip_flush_errors: tuple[type[BaseException], ...] = (),
) -> Iterator[None]:
    """Coalesce multiple `persist_runtime_state()` calls inside one action into a single exit flush."""
    existing = _RUNTIME_PERSIST_STATE.get()
    if existing is not None and existing.ctx is ctx:
        if always_flush:
            existing.dirty = True
        yield
        return
    state = _RuntimePersistState(ctx=ctx, flush_fn=flush_fn, dirty=bool(always_flush))
    token = _RUNTIME_PERSIST_STATE.set(state)
    completed = False
    try:
        yield
        completed = True
    finally:
        _RUNTIME_PERSIST_STATE.reset(token)
        exc = None if completed else sys.exc_info()[1]
        suppressed = bool(exc is not None and skip_flush_errors and isinstance(exc, skip_flush_errors))
        if state.dirty and not suppressed:
            state.flush_fn()


@contextmanager
def persist_on_unexpected_crash(
    ctx: object,
    *,
    enabled: bool,
    skip_errors: tuple[type[BaseException], ...] = (),
) -> Iterator[None]:
    """Mark active deferred persist scope dirty when a live executor call raises a non-gate crash."""
    completed = False
    try:
        yield
        completed = True
    finally:
        if not completed and enabled:
            exc = sys.exc_info()[1]
            if exc is not None and not (skip_errors and isinstance(exc, skip_errors)):
                mark_runtime_persist_deferred(ctx)


_SYNCHRONOUS_STATE_SNAPSHOT: ContextVar[bool] = ContextVar("si_sync_state_snapshot", default=False)


def is_sync_state_snapshot_forced() -> bool:
    """Return True inside an explicit `GET /state?refresh=1` request requiring synchronous snapshots."""
    return bool(_SYNCHRONOUS_STATE_SNAPSHOT.get())


@contextmanager
def synchronous_state_snapshot_scope(active: bool = True) -> Iterator[None]:
    """Force synchronous `record_state_snapshot` inside explicit `/state?refresh=1` requests."""
    tok = _SYNCHRONOUS_STATE_SNAPSHOT.set(bool(active))
    try:
        yield
    finally:
        _SYNCHRONOUS_STATE_SNAPSHOT.reset(tok)


@contextmanager
def live_state_persist_scope(
    ctx: object | None,
    *,
    flush_fn: Callable[[], None] | None,
    enabled: bool,
) -> Iterator[None]:
    """Coalesce PG snapshot and runtime persistence during steady-state `GET /state` fetches."""
    if not enabled or ctx is None or flush_fn is None:
        yield
        return
    with (
        skip_hot_flush_on_persist_scope(True),
        deferred_hot_snapshot_scope(True),
        deferred_runtime_persist_scope(ctx, flush_fn=flush_fn, always_flush=False),
    ):
        yield


@contextmanager
def action_execution_persist_scope(
    ctx: object | None,
    *,
    flush_fn: Callable[[], None] | None,
    dry_run: bool,
    skip_flush_errors: tuple[type[BaseException], ...] = (),
) -> Iterator[None]:
    """Combine off-lock hot snapshot deferral with single-flush `persist_runtime_state` per action."""
    if ctx is None or flush_fn is None:
        yield
        return
    with (
        skip_hot_flush_on_persist_scope(True),
        deferred_hot_snapshot_scope(not dry_run),
        deferred_runtime_persist_scope(ctx, flush_fn=flush_fn, always_flush=False, skip_flush_errors=skip_flush_errors),
    ):
        yield


@contextmanager
def action_execution_persist_scope_for(
    service: object,
    *,
    dry_run: bool,
    skip_flush_errors: tuple[type[BaseException], ...] = (),
) -> Iterator[None]:
    """Bind `action_execution_persist_scope` from an execution service instance if initialized."""
    d = service.__dict__
    lifecycle = d.get("_lifecycle")
    flush_fn = lifecycle.persist_runtime_state if lifecycle is not None else None
    with action_execution_persist_scope(
        d.get("_ctx"),
        flush_fn=flush_fn,
        dry_run=dry_run,
        skip_flush_errors=skip_flush_errors,
    ):
        yield


__all__ = [
    "action_execution_persist_scope",
    "action_execution_persist_scope_for",
    "deferred_hot_snapshot_scope",
    "deferred_runtime_persist_scope",
    "is_hot_flush_deferred_on_persist",
    "is_hot_snapshot_deferred",
    "is_runtime_persist_deferred",
    "is_sync_state_snapshot_forced",
    "live_state_persist_scope",
    "mark_runtime_persist_deferred",
    "persist_on_unexpected_crash",
    "persist_or_defer_runtime_state",
    "skip_hot_flush_on_persist_scope",
    "synchronous_state_snapshot_scope",
]
