"""Timing instrumentation for slow HTTP GETs (>= 1s), slow browser commands (>= 10s), and lock waits."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import time
from typing import Literal

from backend.core.page_timing import register_timing_clock
from backend.runtime._timing_models import (
    _ACTIVE_CMD_TIMING,
    _ACTIVE_STATE_TIMING,
    _LOGGER,
    SLOW_BROWSER_CMD_THRESHOLD_SECONDS,
    SLOW_THRESHOLD_SECONDS,
    AcquirableLock,
    BrowserCmdTimingRecorder,
    StateReadTimingRecorder,
    bot_command_summary_scope,
    current_browser_cmd_timing,
    current_state_read_timing,
    format_state_timing_note,
    http_raw_dashboard_scope,
    is_bot_command_summary,
    is_http_raw_dashboard,
    log_slow_browser_cmd,
    log_slow_http_get,
    note_browser_cmd_views,
    note_state_cache_stats,
    note_state_read_end,
    note_state_read_plan,
    note_state_read_start,
)

_CUSTOM_TIMING_CLOCK: Callable[[], float] | None = None


def _perf_counter() -> float:
    return _CUSTOM_TIMING_CLOCK() if _CUSTOM_TIMING_CLOCK is not None else time.perf_counter()


def timing_perf_counter() -> float:
    """Return timing clock seconds (`_perf_counter` seam for deterministic tests)."""
    return _perf_counter()


@contextmanager
def timing_clock_override(clock_fn: Callable[[], float]) -> Iterator[None]:
    """Temporarily override `_perf_counter` across worker threads for deterministic timing tests."""
    global _CUSTOM_TIMING_CLOCK
    prev = _CUSTOM_TIMING_CLOCK
    _CUSTOM_TIMING_CLOCK = clock_fn
    register_timing_clock(clock_fn)
    try:
        yield
    finally:
        _CUSTOM_TIMING_CLOCK = prev
        register_timing_clock(prev)


@contextmanager
def state_read_timing_scope() -> Iterator[StateReadTimingRecorder]:
    """Scope a `StateReadTimingRecorder` for the current `/state` request."""
    rec = StateReadTimingRecorder(started_s=_perf_counter())
    token = _ACTIVE_STATE_TIMING.set(rec)
    try:
        yield rec
    finally:
        _ACTIVE_STATE_TIMING.reset(token)


@contextmanager
def timed_state_phase(
    field: Literal[
        "read_snapshot_s",
        "post_syncs_s",
        "record_state_s",
        "serialize_s",
        "attach_s",
        "rs_sql_s",
        "san_s",
        "enc_s",
        "send_json_s",
    ],
) -> Iterator[None]:
    """Accumulate wall seconds into `field` when a `/state` timing scope is active."""
    rec = _ACTIVE_STATE_TIMING.get()
    if rec is None:
        yield
        return
    t0 = _perf_counter()
    try:
        yield
    finally:
        setattr(rec, field, float(getattr(rec, field)) + max(0.0, _perf_counter() - t0))


@contextmanager
def browser_cmd_timing_scope() -> Iterator[BrowserCmdTimingRecorder]:
    """Scope a `BrowserCmdTimingRecorder` cleanly around a `/command` dispatch."""
    existing = _ACTIVE_CMD_TIMING.get()
    if existing is not None:
        yield existing
        return
    rec = BrowserCmdTimingRecorder(started_s=_perf_counter())
    token = _ACTIVE_CMD_TIMING.set(rec)
    try:
        yield rec
    finally:
        _ACTIVE_CMD_TIMING.reset(token)


@contextmanager
def timed_cmd_phase(
    field: Literal["handler_s", "after_state_s", "in_handler_serialize_s", "post_serialize_s"],
) -> Iterator[None]:
    """Accumulate wall seconds into `field` when a command timing scope is active."""
    rec = _ACTIVE_CMD_TIMING.get()
    if rec is None:
        yield
        return
    t0 = _perf_counter()
    try:
        yield
    finally:
        setattr(rec, field, float(getattr(rec, field)) + max(0.0, _perf_counter() - t0))


def acquire_timed_lock(
    lock: AcquirableLock,
    *,
    name: str,
    caller: str = "",
    threshold_s: float = SLOW_THRESHOLD_SECONDS,
) -> float:
    """Acquire `lock`, logging `[LOCK WAIT]` if acquisition waited `>= threshold_s`; return wait seconds."""
    t0 = _perf_counter()
    lock.acquire()
    wait_s = max(0.0, _perf_counter() - t0)
    if (st_rec := _ACTIVE_STATE_TIMING.get()) is not None and name == "browser_lock":
        st_rec.browser_lock_wait_s += wait_s
    if (cmd_rec := _ACTIVE_CMD_TIMING.get()) is not None:
        cmd_rec.lock_wait_s += wait_s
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


__all__ = [
    "AcquirableLock",
    "BrowserCmdTimingRecorder",
    "SLOW_BROWSER_CMD_THRESHOLD_SECONDS",
    "SLOW_THRESHOLD_SECONDS",
    "StateReadTimingRecorder",
    "acquire_timed_lock",
    "bot_command_summary_scope",
    "browser_cmd_timing_scope",
    "current_browser_cmd_timing",
    "current_state_read_timing",
    "format_state_timing_note",
    "http_raw_dashboard_scope",
    "is_bot_command_summary",
    "is_http_raw_dashboard",
    "log_slow_browser_cmd",
    "log_slow_http_get",
    "note_browser_cmd_views",
    "note_state_cache_stats",
    "note_state_read_end",
    "note_state_read_plan",
    "note_state_read_start",
    "state_read_timing_scope",
    "timed_cmd_phase",
    "timed_lock",
    "timed_state_phase",
    "timing_clock_override",
    "timing_perf_counter",
]
