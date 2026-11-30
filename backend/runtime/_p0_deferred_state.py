"""Thread-safe out-of-lock deferred PostgreSQL persistence worker and dispatch scopes for P0 escape."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
import contextlib
from contextvars import ContextVar
from dataclasses import dataclass, field
import logging
import threading
import time
from typing import Protocol, runtime_checkable
from weakref import WeakKeyDictionary

from sqlalchemy.exc import SQLAlchemyError

_LOGGER = logging.getLogger(__name__)

_DEFER_DB_PERSIST_ACTIVE: ContextVar[bool] = ContextVar("si_p0_defer_db_persist", default=False)
_IN_DISPATCH_SCOPE: ContextVar[bool] = ContextVar("si_p0_in_dispatch_scope", default=False)
_IN_PERSIST_WORKER: threading.local = threading.local()

_PERSIST_RUNTIME_ERRORS: tuple[type[Exception], ...] = (
    SQLAlchemyError,
    OSError,
    RuntimeError,
    ValueError,
    TypeError,
    KeyError,
    IndexError,
    LookupError,
    AttributeError,
    ArithmeticError,
    UnicodeError,
    AssertionError,
    RecursionError,
)


@runtime_checkable
class _DeferredPersistDbProto(Protocol):
    def record_state_snapshot(self, state: object) -> Sequence[Mapping[str, object]]: ...

    def record_full_state_snapshot(
        self,
        state: object,
        raid_targets: Sequence[object],
        *,
        source: str = ...,
        min_interval_seconds: float = ...,
    ) -> object: ...


@runtime_checkable
class DeferredPersistCtxProto(Protocol):
    """Structural protocol for bridge context deferred-persist coordination (avoids circular imports)."""

    @property
    def db(self) -> object: ...

    @property
    def db_closed(self) -> bool: ...

    @property
    def state_lock(self) -> threading.RLock: ...

    rank_samples: list[dict[str, object]]


@dataclass
class _DeferredPersistState:
    cond: threading.Condition = field(default_factory=threading.Condition)
    pending_seq: int = 0
    flushed_seq: int = 0
    in_flight: bool = False
    ready_to_run: bool = False
    queued_state: object | None = None
    need_snapshot: bool = False
    need_runtime: bool = False
    persist_fn: Callable[[], None] | None = None
    worker_thread: threading.Thread | None = None


_STATES_LOCK = threading.Lock()
_STATES_BY_CTX: WeakKeyDictionary[object, _DeferredPersistState] = WeakKeyDictionary()


def _get_state(ctx: object) -> _DeferredPersistState:
    with _STATES_LOCK:
        st = _STATES_BY_CTX.get(ctx)
        if st is None:
            st = _DeferredPersistState()
            _STATES_BY_CTX[ctx] = st
        return st


def is_p0_defer_db_persist_active() -> bool:
    """Return True inside P0 escape post-execution when heavy PG snapshot/runtime writes defer."""
    return bool(_DEFER_DB_PERSIST_ACTIVE.get())


def is_in_p0_persist_worker() -> bool:
    """Return True when executing on the background P0 deferred-persist worker thread."""
    return bool(getattr(_IN_PERSIST_WORKER, "active", False))


@contextlib.contextmanager
def p0_defer_db_persist_scope(active: bool = True) -> Iterator[None]:
    """Scope deferred `record_state_snapshot` and `persist_runtime_state` outside `browser_lock`."""
    tok = _DEFER_DB_PERSIST_ACTIVE.set(bool(active))
    try:
        yield
    finally:
        _DEFER_DB_PERSIST_ACTIVE.reset(tok)


@contextlib.contextmanager
def p0_deferred_persist_dispatch_scope(ctx: object | None) -> Iterator[None]:
    """Delay kicking the deferred worker until `CommandRegistry.dispatch` releases `browser_lock`."""
    tok = _IN_DISPATCH_SCOPE.set(isinstance(ctx, DeferredPersistCtxProto))
    try:
        yield
    finally:
        _IN_DISPATCH_SCOPE.reset(tok)


def _execute_persist_batch(
    ctx: DeferredPersistCtxProto,
    snap_state: object | None,
    do_runtime: bool,
    persist_fn: Callable[[], None] | None,
) -> None:
    _IN_PERSIST_WORKER.active = True
    try:
        db = ctx.db
        if snap_state is not None and isinstance(db, _DeferredPersistDbProto) and not ctx.db_closed:
            rank_samples = [dict(r) for r in db.record_state_snapshot(snap_state) if isinstance(r, Mapping)]
            with ctx.state_lock:
                ctx.rank_samples = rank_samples
            db.record_full_state_snapshot(snap_state, (), source="bridge", min_interval_seconds=600.0)
        if do_runtime and not ctx.db_closed and persist_fn is not None:
            persist_fn()
    except _PERSIST_RUNTIME_ERRORS:
        _LOGGER.warning("P0 deferred PG snapshot/runtime persistence failed", exc_info=True)
    finally:
        _IN_PERSIST_WORKER.active = False


def _run_worker(ctx: DeferredPersistCtxProto, st: _DeferredPersistState) -> None:
    while True:
        with st.cond:
            if ctx.db_closed:
                st.in_flight = False
                st.flushed_seq = st.pending_seq
                st.cond.notify_all()
                return
            if st.pending_seq <= st.flushed_seq:
                st.in_flight = False
                st.worker_thread = None
                st.cond.notify_all()
                return
            if not st.ready_to_run:
                st.cond.wait(timeout=0.5)
                continue
            target_seq = st.pending_seq
            snap_state = st.queued_state if st.need_snapshot else None
            do_runtime = st.need_runtime
            persist_fn = st.persist_fn
            st.queued_state = None
            st.need_snapshot = False
            st.need_runtime = False
            st.in_flight = True
        _execute_persist_batch(ctx, snap_state, do_runtime, persist_fn)
        with st.cond:
            st.flushed_seq = max(st.flushed_seq, target_seq)
            st.in_flight = False
            st.cond.notify_all()


def _ensure_worker_started_locked(ctx: DeferredPersistCtxProto, st: _DeferredPersistState) -> None:
    th = st.worker_thread
    if th is None or not th.is_alive():
        th = threading.Thread(target=_run_worker, args=(ctx, st), name="si-p0-persist", daemon=True)
        st.worker_thread = th
        th.start()


def queue_p0_deferred_persist(
    ctx: object | None,
    *,
    merged_state: object | None = None,
    runtime_needed: bool = False,
    persist_fn: Callable[[], None] | None = None,
) -> None:
    """Queue deferred `record_state_snapshot` and/or `persist_runtime_state` outside `browser_lock`."""
    if not isinstance(ctx, DeferredPersistCtxProto) or ctx.db is None or ctx.db_closed:
        return
    st = _get_state(ctx)
    kick_now = not bool(_IN_DISPATCH_SCOPE.get())
    with st.cond:
        st.pending_seq += 1
        if merged_state is not None:
            st.queued_state = merged_state
            st.need_snapshot = True
        if runtime_needed:
            st.need_runtime = True
        if persist_fn is not None:
            st.persist_fn = persist_fn
        if kick_now:
            st.ready_to_run = True
            _ensure_worker_started_locked(ctx, st)
            st.cond.notify_all()


def kick_p0_deferred_persist(ctx: object | None) -> None:
    """Start the background persist worker after `browser_lock` has been released."""
    if not isinstance(ctx, DeferredPersistCtxProto):
        return
    with _STATES_LOCK:
        st = _STATES_BY_CTX.get(ctx)
    if st is None:
        return
    with st.cond:
        if st.pending_seq <= st.flushed_seq:
            return
        st.ready_to_run = True
        _ensure_worker_started_locked(ctx, st)
        st.cond.notify_all()


def flush_p0_deferred_persist(ctx: object | None, *, timeout_s: float = 10.0) -> bool:
    """Block until all previously queued P0 deferred DB writes have committed to PostgreSQL."""
    if not isinstance(ctx, DeferredPersistCtxProto) or is_in_p0_persist_worker():
        return True
    with _STATES_LOCK:
        st = _STATES_BY_CTX.get(ctx)
    if st is None:
        return True
    with st.cond:
        target = st.pending_seq
        if target <= st.flushed_seq and not st.in_flight:
            return True
        if ctx.db_closed:
            return False
        st.ready_to_run = True
        _ensure_worker_started_locked(ctx, st)
        st.cond.notify_all()
        deadline = time.monotonic() + max(0.05, float(timeout_s))
        while st.flushed_seq < target or st.in_flight:
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                return False
            st.cond.wait(timeout=min(0.25, rem))
        return True


def persist_runtime_or_defer(ctx: object | None, persist_fn: Callable[[], None]) -> None:
    """Persist runtime state now, or defer until after `browser_lock` releases during P0 escape."""
    if is_p0_defer_db_persist_active():
        queue_p0_deferred_persist(ctx, runtime_needed=True, persist_fn=persist_fn)
    else:
        persist_fn()


def flush_p0_deferred_if_eager(ctx: object | None) -> None:
    """Flush any pending deferred P0 persist when running outside an active deferred-persist scope."""
    if not is_p0_defer_db_persist_active():
        flush_p0_deferred_persist(ctx)


def flush_p0_deferred_outside_worker(ctx: object | None, *, timeout_s: float = 10.0) -> None:
    """Flush pending deferred P0 persist unless called from inside the persist worker itself."""
    if not is_in_p0_persist_worker():
        flush_p0_deferred_persist(ctx, timeout_s=timeout_s)


def defer_or_flush_runtime_persist(ctx: object | None, persist_fn: Callable[[], None]) -> bool:
    """Defer `persist_fn` when inside P0 defer scope (outside worker); otherwise flush prior work and return False."""
    if is_p0_defer_db_persist_active() and not is_in_p0_persist_worker():
        queue_p0_deferred_persist(ctx, runtime_needed=True, persist_fn=persist_fn)
        return True
    flush_p0_deferred_outside_worker(ctx)
    return False


__all__ = [
    "DeferredPersistCtxProto",
    "defer_or_flush_runtime_persist",
    "flush_p0_deferred_if_eager",
    "flush_p0_deferred_outside_worker",
    "flush_p0_deferred_persist",
    "is_in_p0_persist_worker",
    "is_p0_defer_db_persist_active",
    "kick_p0_deferred_persist",
    "p0_defer_db_persist_scope",
    "p0_deferred_persist_dispatch_scope",
    "persist_runtime_or_defer",
    "queue_p0_deferred_persist",
]
