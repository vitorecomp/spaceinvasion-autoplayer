"""Timing instrumentation for slow HTTP GETs (>= 1s) and lock waits (>= 1s)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
import logging
import time
from typing import Protocol

_LOGGER = logging.getLogger(__name__)
SLOW_THRESHOLD_SECONDS: float = 1.0
_BOT_COMMAND_SUMMARY: ContextVar[bool] = ContextVar("si_bot_command_summary", default=False)
_HTTP_RAW_DASHBOARD: ContextVar[bool] = ContextVar("si_http_raw_dashboard", default=False)


def is_bot_command_summary() -> bool:
    """Return True inside a Commander `POST /command` request asking for trimmed bot summary."""
    return bool(_BOT_COMMAND_SUMMARY.get())


@contextmanager
def bot_command_summary_scope(enabled: bool = True) -> Iterator[None]:
    """Scope trimmed execution response (`bot_summary=True`) cleanly across async/threaded handlers."""
    token = _BOT_COMMAND_SUMMARY.set(bool(enabled))
    try:
        yield
    finally:
        _BOT_COMMAND_SUMMARY.reset(token)


def is_http_raw_dashboard() -> bool:
    """Return True when HTTP `/dashboard?refresh=0` wants pre-serialized bytes without cloning."""
    return bool(_HTTP_RAW_DASHBOARD.get())


@contextmanager
def http_raw_dashboard_scope(enabled: bool = True) -> Iterator[None]:
    """Scope HTTP raw-bytes `/dashboard` serving cleanly inside `do_GET`."""
    token = _HTTP_RAW_DASHBOARD.set(bool(enabled))
    try:
        yield
    finally:
        _HTTP_RAW_DASHBOARD.reset(token)


class AcquirableLock(Protocol):
    """Minimal blocking/release lock protocol (`threading.Lock` / `threading.RLock`)."""

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool: ...

    def release(self) -> None: ...


def acquire_timed_lock(
    lock: AcquirableLock,
    *,
    name: str,
    caller: str = "",
    threshold_s: float = SLOW_THRESHOLD_SECONDS,
) -> float:
    """Acquire `lock`, logging `[LOCK WAIT]` if acquisition waited `>= threshold_s`; return wait seconds."""
    t0 = time.perf_counter()
    lock.acquire()
    wait_s = time.perf_counter() - t0
    if wait_s >= threshold_s:
        caller_s = f" caller={caller}" if caller else ""
        _LOGGER.warning(
            "[LOCK WAIT] lock=%s wait_ms=%.1f%s",
            name,
            wait_s * 1000.0,
            caller_s,
        )
    return wait_s


@contextmanager
def timed_lock(
    lock: AcquirableLock,
    *,
    name: str,
    caller: str = "",
    threshold_s: float = SLOW_THRESHOLD_SECONDS,
) -> Iterator[float]:
    """Context manager acquiring `lock` while logging slow waits `>= threshold_s`."""
    wait_s = acquire_timed_lock(lock, name=name, caller=caller, threshold_s=threshold_s)
    try:
        yield wait_s
    finally:
        lock.release()


def log_slow_http_get(
    path: str,
    *,
    status: int,
    elapsed_s: float,
    size_bytes: int,
    note: str = "",
    threshold_s: float = SLOW_THRESHOLD_SECONDS,
) -> None:
    """Emit a structured warning whenever any HTTP GET takes `>= threshold_s`."""
    if elapsed_s < threshold_s:
        return
    extra = f" {note}" if note else ""
    _LOGGER.warning(
        "[HTTP SLOW GET] path=%s status=%d elapsed_ms=%.1f bytes=%d%s",
        path,
        int(status),
        elapsed_s * 1000.0,
        int(size_bytes),
        extra,
    )


__all__ = [
    "AcquirableLock",
    "SLOW_THRESHOLD_SECONDS",
    "acquire_timed_lock",
    "bot_command_summary_scope",
    "http_raw_dashboard_scope",
    "is_bot_command_summary",
    "is_http_raw_dashboard",
    "log_slow_http_get",
    "timed_lock",
]
