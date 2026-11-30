"""Bounded stdlib `forkserver` worker pool with `PR_SET_PDEATHSIG` and fast abort for CPU-heavy planners."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
import ctypes
import multiprocessing as mp
from multiprocessing import pool as mp_pool
import os
import signal
import sys
import threading
import time
import types
from typing import TypeVar

from backend.core.coercion import coerce_int
from backend.core.env import get_env, set_env, setdefault_env

PLANNER_WORKERS_ENV: str = "SPACEINVASION_PLANNER_WORKERS"
IN_PLANNER_WORKER_ENV: str = "SPACEINVASION_IN_PLANNER_WORKER"
DEFAULT_MAX_PLANNER_WORKERS: int = 16
HARD_MAX_PLANNER_WORKERS: int = 32

_PRELOAD_MODULES: tuple[str, ...] = (
    "backend.planner.heuristics",
    "backend.planner.ai",
    "backend.planner.config_optimizer",
)
_SINGLE_THREAD_BLAS_ENV: tuple[tuple[str, str], ...] = (
    ("OMP_NUM_THREADS", "1"),
    ("OPENBLAS_NUM_THREADS", "1"),
    ("MKL_NUM_THREADS", "1"),
    ("VECLIB_MAXIMUM_THREADS", "1"),
    ("NUMEXPR_NUM_THREADS", "1"),
    ("MALLOC_ARENA_MAX", "2"),
)
_PR_SET_PDEATHSIG: int = 1
_WATCHDOG_POLL_S: float = 0.2
_WAIT_SLICE_S: float = 0.1

_T = TypeVar("_T")
_R = TypeVar("_R")

_POOLS_LOCK = threading.Lock()
_ACTIVE_POOLS: set[PlannerPool] = set()
_ABORT_EVENT = threading.Event()
_REAL_MONOTONIC = time.monotonic


class PlannerPoolAbortedError(RuntimeError):
    """Raised when an active planner worker pool is aborted by cancellation or shutdown."""


def install_pdeathsig(sig: int = signal.SIGKILL) -> bool:
    """Ask the Linux kernel to deliver `sig` to this process immediately when its parent dies."""
    if not sys.platform.startswith("linux"):
        return False
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        prctl = libc.prctl
        prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]
        prctl.restype = ctypes.c_int
        return int(prctl(_PR_SET_PDEATHSIG, int(sig), 0, 0, 0)) == 0
    except (OSError, AttributeError, ValueError):
        return False


def _is_pid_alive(pid: int) -> bool:
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _watch_coordinator_alive(coordinator_pid: int) -> None:
    while True:
        time.sleep(_WATCHDOG_POLL_S)
        if os.getppid() == 1 or not _is_pid_alive(coordinator_pid):
            os._exit(137)


def _worker_process_init(
    coordinator_pid: int,
    user_init: Callable[..., None] | None,
    user_initargs: tuple[object, ...],
) -> None:
    set_env(IN_PLANNER_WORKER_ENV, "1")
    install_pdeathsig(signal.SIGKILL)
    if os.getppid() == 1 or not _is_pid_alive(coordinator_pid):
        os._exit(137)
    watchdog = threading.Thread(
        target=_watch_coordinator_alive,
        args=(coordinator_pid,),
        name="si-planner-pdeath-watch",
        daemon=True,
    )
    watchdog.start()
    if user_init is not None:
        user_init(*user_initargs)


def ensure_single_thread_blas_env() -> None:
    """Pin BLAS/OpenMP thread pools to 1 before NumPy or `forkserver` spawns under `RLIMIT_AS`."""
    for key, value in _SINGLE_THREAD_BLAS_ENV:
        setdefault_env(key, value)


def is_monotonic_clock_patched() -> bool:
    """Return True when `time.monotonic` is monkey-patched (CPython `connection.wait` spins on frozen clocks)."""
    current = time.monotonic
    if current is not _REAL_MONOTONIC:
        return True
    return not (
        isinstance(current, types.BuiltinFunctionType)
        and current.__module__ == "time"
        and current.__name__ == "monotonic"
    )


def _is_pytest_process() -> bool:
    return bool(get_env("PYTEST_CURRENT_TEST")) or ("pytest" in sys.modules)


def resolve_planner_workers(requested: int | None = None) -> int:
    """Resolve Tier-B worker count (`16` on 128-core host, `1` inside workers, frozen clocks, or hermetic pytest)."""
    if get_env(IN_PLANNER_WORKER_ENV) == "1" or is_monotonic_clock_patched():
        return 1
    if requested is not None:
        return max(1, min(HARD_MAX_PLANNER_WORKERS, int(requested)))
    raw_env = get_env(PLANNER_WORKERS_ENV, "").strip()
    if raw_env:
        parsed = coerce_int(raw_env, 1)
        return max(1, min(HARD_MAX_PLANNER_WORKERS, parsed))
    if _is_pytest_process():
        return 1
    cpus = os.cpu_count() or 1
    if cpus <= 1:
        return 1
    return min(DEFAULT_MAX_PLANNER_WORKERS, max(2, cpus // 8))


class PlannerPool:
    """Thin abort-aware wrapper around a stdlib `forkserver` `multiprocessing.pool.Pool`."""

    def __init__(self, pool: mp_pool.Pool, worker_count: int) -> None:
        self._pool = pool
        self.worker_count = int(worker_count)
        self._terminated = False
        self._lock = threading.Lock()

    def terminate_now(self) -> None:
        """Immediately terminate all worker processes in this pool."""
        with self._lock:
            if self._terminated:
                return
            self._terminated = True
        try:
            self._pool.terminate()
        except OSError:
            pass

    def close_and_join(self, *, failed: bool = False) -> None:
        """Cleanly close or terminate this pool and reap all worker processes."""
        if failed or _ABORT_EVENT.is_set():
            self.terminate_now()
        else:
            try:
                self._pool.close()
            except OSError:
                self.terminate_now()
        try:
            self._pool.join()
        except OSError:
            pass

    def map(self, fn: Callable[[_T], _R], items: Iterable[_T]) -> list[_R]:
        """Run `fn` across `items` preserving exact input order and waking promptly on pool abort."""
        item_list = list(items)
        if not item_list:
            return []
        if _ABORT_EVENT.is_set():
            self.terminate_now()
            raise PlannerPoolAbortedError("Planner worker pool aborted before map.")
        async_res = self._pool.map_async(fn, item_list, chunksize=1)
        while True:
            if _ABORT_EVENT.is_set():
                self.terminate_now()
                raise PlannerPoolAbortedError("Planner worker pool aborted during map.")
            try:
                return list(async_res.get(timeout=_WAIT_SLICE_S))
            except mp.TimeoutError:
                continue

    def imap(self, fn: Callable[[_T], _R], items: Iterable[_T]) -> Iterator[_R]:
        """Yield results of `fn` in exact input order while polling for cancellation/abort."""
        item_list = list(items)
        if not item_list:
            return
        if _ABORT_EVENT.is_set():
            self.terminate_now()
            raise PlannerPoolAbortedError("Planner worker pool aborted before imap.")
        it = self._pool.imap(fn, item_list, chunksize=1)
        remaining = len(item_list)
        while remaining > 0:
            if _ABORT_EVENT.is_set():
                self.terminate_now()
                raise PlannerPoolAbortedError("Planner worker pool aborted during imap.")
            try:
                yield it.next(timeout=_WAIT_SLICE_S)
                remaining -= 1
            except mp.TimeoutError:
                continue


def signal_planner_pool_abort() -> None:
    """Signal global pool abort lock-free (safe to call from POSIX signal handlers)."""
    _ABORT_EVENT.set()


def abort_active_planner_pools() -> int:
    """Signal global abort and terminate every active planner worker pool immediately."""
    _ABORT_EVENT.set()
    with _POOLS_LOCK:
        pools = list(_ACTIVE_POOLS)
    for pool in pools:
        pool.terminate_now()
    return len(pools)


def reset_planner_pool_abort() -> None:
    """Clear the global planner pool abort flag (used by tests or fresh worker runs)."""
    _ABORT_EVENT.clear()


@contextmanager
def open_planner_pool(
    worker_count: int,
    *,
    initializer: Callable[..., None] | None = None,
    initargs: tuple[object, ...] = (),
    preload: tuple[str, ...] = _PRELOAD_MODULES,
) -> Iterator[PlannerPool | None]:
    """Open a bounded `forkserver` worker pool (`None` when `worker_count <= 1` or clock patched), ensuring cleanup."""
    n_workers = max(1, min(HARD_MAX_PLANNER_WORKERS, int(worker_count)))
    if n_workers <= 1 or is_monotonic_clock_patched():
        yield None
        return
    if _ABORT_EVENT.is_set():
        raise PlannerPoolAbortedError("Planner worker pool aborted before start.")

    ensure_single_thread_blas_env()
    mp_ctx = mp.get_context("forkserver")
    if preload:
        mp_ctx.set_forkserver_preload(list(preload))
    raw_pool = mp_ctx.Pool(
        processes=n_workers,
        initializer=_worker_process_init,
        initargs=(os.getpid(), initializer, initargs),
    )
    wrapper = PlannerPool(raw_pool, n_workers)
    with _POOLS_LOCK:
        _ACTIVE_POOLS.add(wrapper)
    completed = False
    try:
        if _ABORT_EVENT.is_set():
            wrapper.terminate_now()
            raise PlannerPoolAbortedError("Planner worker pool aborted during startup.")
        yield wrapper
        completed = True
    finally:
        with _POOLS_LOCK:
            _ACTIVE_POOLS.discard(wrapper)
        wrapper.close_and_join(failed=not completed)


__all__ = [
    "DEFAULT_MAX_PLANNER_WORKERS",
    "HARD_MAX_PLANNER_WORKERS",
    "IN_PLANNER_WORKER_ENV",
    "PLANNER_WORKERS_ENV",
    "PlannerPool",
    "PlannerPoolAbortedError",
    "abort_active_planner_pools",
    "ensure_single_thread_blas_env",
    "install_pdeathsig",
    "is_monotonic_clock_patched",
    "open_planner_pool",
    "reset_planner_pool_abort",
    "resolve_planner_workers",
    "signal_planner_pool_abort",
]
