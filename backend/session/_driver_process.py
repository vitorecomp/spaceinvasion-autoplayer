"""Managed ChromeDriver subprocess spawning, parent-death guarantees, and tracked process reaping."""

from __future__ import annotations

import atexit
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
import ctypes
import logging
import signal
import subprocess
import sys
import threading
from typing import Protocol, TypeVar

_LOGGER = logging.getLogger(__name__)
_T = TypeVar("_T")
_PR_SET_PDEATHSIG = 1
_REAL_POPEN = subprocess.Popen
_REAL_TIMEOUT_EXPIRED = subprocess.TimeoutExpired


class _ServiceFactoryProto(Protocol):
    def __call__(self, *, executable_path: str | None = None) -> object: ...


def _load_linux_prctl() -> object | None:
    if not sys.platform.startswith("linux"):
        return None
    try:
        libc = ctypes.CDLL(None)
        prctl = libc.prctl
        prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]
        prctl.restype = ctypes.c_int
        return prctl
    except (OSError, AttributeError):
        return None


_LINUX_PRCTL = _load_linux_prctl()


def install_pdeathsig_sigkill() -> None:
    """Install Linux `PR_SET_PDEATHSIG(SIGKILL)` in child between `fork()` and `execve()`."""
    if _LINUX_PRCTL is not None and callable(_LINUX_PRCTL):
        try:
            _LINUX_PRCTL(_PR_SET_PDEATHSIG, int(signal.SIGKILL), 0, 0, 0)
        except OSError:
            pass


_OWNER_LOCK = threading.Lock()
_OWNER_EXECUTOR: ThreadPoolExecutor | None = None
_OWNER_THREAD_ID: int | None = None


def _ensure_driver_owner_executor() -> ThreadPoolExecutor:
    global _OWNER_EXECUTOR, _OWNER_THREAD_ID
    with _OWNER_LOCK:
        if _OWNER_EXECUTOR is None:
            ex = ThreadPoolExecutor(max_workers=1, thread_name_prefix="si-driver-owner")
            _OWNER_THREAD_ID = ex.submit(threading.get_ident).result()
            _OWNER_EXECUTOR = ex
        return _OWNER_EXECUTOR


def run_in_driver_owner_thread(fn: Callable[[], _T]) -> _T:
    """Execute `fn` on the process-lifetime spawner thread so `PR_SET_PDEATHSIG` survives worker threads."""
    if _OWNER_THREAD_ID is not None and threading.get_ident() == _OWNER_THREAD_ID:
        return fn()
    return _ensure_driver_owner_executor().submit(fn).result()


_TRACKED_LOCK = threading.Lock()
_TRACKED_PROCS: list[subprocess.Popen[bytes] | subprocess.Popen[str]] = []


def _prune_exited_locked() -> None:
    alive: list[subprocess.Popen[bytes] | subprocess.Popen[str]] = []
    for proc in _TRACKED_PROCS:
        try:
            if proc.poll() is None:
                alive.append(proc)
        except OSError:
            pass
    _TRACKED_PROCS[:] = alive


def track_driver_service_proc(proc: object) -> None:
    """Register a live ChromeDriver `Popen` handle for leak-free shutdown and `atexit` reaping."""
    if not isinstance(proc, _REAL_POPEN):
        return
    with _TRACKED_LOCK:
        _prune_exited_locked()
        if any(p is proc or p.pid == proc.pid for p in _TRACKED_PROCS):
            return
        _TRACKED_PROCS.append(proc)


def untrack_driver_service_proc(proc: object) -> None:
    """Remove a reaped ChromeDriver `Popen` handle from tracking."""
    if not isinstance(proc, _REAL_POPEN):
        return
    with _TRACKED_LOCK:
        _TRACKED_PROCS[:] = [p for p in _TRACKED_PROCS if p is not proc and p.pid != proc.pid]


def tracked_driver_proc_count() -> int:
    """Return the count of live tracked ChromeDriver child processes."""
    with _TRACKED_LOCK:
        _prune_exited_locked()
        return len(_TRACKED_PROCS)


def close_proc_stdio(proc: subprocess.Popen[bytes] | subprocess.Popen[str] | None) -> None:
    """Close open stdin/stdout/stderr pipes on `proc` cleanly without raising."""
    if proc is None:
        return
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


def terminate_proc_bounded(
    proc: subprocess.Popen[bytes] | subprocess.Popen[str] | None,
    *,
    grace_seconds: float = 1.0,
) -> None:
    """Terminate `proc`, escalating to `SIGKILL` after `grace_seconds`, and close pipes."""
    if proc is None:
        return
    try:
        if proc.poll() is not None:
            close_proc_stdio(proc)
            return
        grace = max(0.05, float(grace_seconds))
        try:
            proc.terminate()
            proc.wait(timeout=grace)
        except _REAL_TIMEOUT_EXPIRED:
            try:
                proc.kill()
            except OSError as exc:
                _LOGGER.debug("Driver process kill failed after terminate timeout: %s", exc)
            try:
                proc.wait(timeout=grace)
            except (_REAL_TIMEOUT_EXPIRED, OSError) as exc:
                _LOGGER.debug("Driver process wait failed after kill: %s", exc)
        except OSError:
            if proc.poll() is None:
                try:
                    proc.wait(timeout=0.5)
                except (_REAL_TIMEOUT_EXPIRED, OSError) as exc:
                    _LOGGER.debug("Driver process wait failed after OSError: %s", exc)
    finally:
        close_proc_stdio(proc)
        untrack_driver_service_proc(proc)


def reap_tracked_driver_procs(*, grace_seconds: float = 1.0) -> int:
    """Terminate and reap all tracked ChromeDriver subprocesses (idempotent)."""
    with _TRACKED_LOCK:
        snapshot = list(_TRACKED_PROCS)
        _TRACKED_PROCS.clear()
    reaped = 0
    for proc in snapshot:
        try:
            if proc.poll() is None:
                reaped += 1
            terminate_proc_bounded(proc, grace_seconds=grace_seconds)
        except OSError as exc:
            _LOGGER.debug("Failed reaping tracked driver process: %s", exc)
    return reaped


def build_managed_chrome_service(
    service_cls: _ServiceFactoryProto | None,
    executable_path: str | None = None,
    *,
    grace_seconds: float = 1.0,
) -> object:
    """Wrap Selenium `ChromeService` with `si-driver-owner` `PR_SET_PDEATHSIG` and fast `1.0s` termination."""
    if service_cls is None:
        return None
    if not isinstance(service_cls, type) or "unittest.mock" in getattr(service_cls, "__module__", ""):
        return service_cls(executable_path=executable_path) if executable_path else service_cls()

    class _ManagedChromeService(service_cls):  # type: ignore[valid-type,misc]
        def _start_process(self, path: str) -> None:
            popen_kw = getattr(self, "popen_kw", None)
            if isinstance(popen_kw, dict) and sys.platform.startswith("linux") and "preexec_fn" not in popen_kw:
                popen_kw["preexec_fn"] = install_pdeathsig_sigkill
            run_in_driver_owner_thread(lambda: super(_ManagedChromeService, self)._start_process(path))
            track_driver_service_proc(getattr(self, "process", None))

        def _terminate_process(self) -> None:
            proc = getattr(self, "process", None)
            if isinstance(proc, _REAL_POPEN):
                terminate_proc_bounded(proc, grace_seconds=grace_seconds)
            else:
                super()._terminate_process()

    return _ManagedChromeService(executable_path=executable_path) if executable_path else _ManagedChromeService()


atexit.register(reap_tracked_driver_procs)

__all__ = [
    "build_managed_chrome_service",
    "close_proc_stdio",
    "install_pdeathsig_sigkill",
    "reap_tracked_driver_procs",
    "run_in_driver_owner_thread",
    "terminate_proc_bounded",
    "track_driver_service_proc",
    "tracked_driver_proc_count",
    "untrack_driver_service_proc",
]
