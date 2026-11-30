"""Timing instrumentation for slow HTTP GETs (>= 1s), slow browser commands (>= 10s), and lock waits."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import logging
import time
from typing import Literal, Protocol

from backend.core.page_timing import register_timing_clock

_LOGGER = logging.getLogger("backend.runtime.bridge._lock_timing")
SLOW_THRESHOLD_SECONDS: float = 1.0
SLOW_BROWSER_CMD_THRESHOLD_SECONDS: float = 10.0
_BOT_COMMAND_SUMMARY: ContextVar[bool] = ContextVar("si_bot_command_summary", default=False)
_HTTP_RAW_DASHBOARD: ContextVar[bool] = ContextVar("si_http_raw_dashboard", default=False)
_CUSTOM_TIMING_CLOCK: Callable[[], float] | None = None


def _perf_counter() -> float:
    return _CUSTOM_TIMING_CLOCK() if _CUSTOM_TIMING_CLOCK is not None else time.perf_counter()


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


@dataclass
class StateReadTimingRecorder:
    """Mutable per-request split timings for `GET /state`."""

    started_s: float
    browser_lock_wait_s: float = 0.0
    read_snapshot_s: float = 0.0
    post_syncs_s: float = 0.0
    record_state_s: float = 0.0
    serialize_s: float = 0.0
    send_json_s: float = 0.0
    include_buildings: bool = False
    need_research: bool = False
    need_shipyard: bool = False
    include_home: bool = False
    cache_hit: bool = True
    start_views: int | None = None
    end_views: int | None = None


@dataclass
class BrowserCmdTimingRecorder:
    """Mutable per-command split timings for slow browser commands."""

    started_s: float
    cmd: str = ""
    is_browser_cmd: bool = False
    lock_wait_s: float = 0.0
    handler_s: float = 0.0
    after_state_s: float = 0.0
    in_handler_serialize_s: float = 0.0
    post_serialize_s: float = 0.0
    start_views: int | None = None
    end_views: int | None = None


_ACTIVE_STATE_TIMING: ContextVar[StateReadTimingRecorder | None] = ContextVar("si_active_state_timing", default=None)
_ACTIVE_CMD_TIMING: ContextVar[BrowserCmdTimingRecorder | None] = ContextVar("si_active_cmd_timing", default=None)


def current_state_read_timing() -> StateReadTimingRecorder | None:
    """Return active `GET /state` split-timing recorder, if any."""
    return _ACTIVE_STATE_TIMING.get()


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
    field: Literal["read_snapshot_s", "post_syncs_s", "record_state_s", "serialize_s", "send_json_s"],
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


def format_state_timing_note(rec: StateReadTimingRecorder) -> str:
    """Format split timings, flags, and page count for `[HTTP SLOW GET]` on `/state`."""
    pages = (
        max(0, int(rec.end_views) - int(rec.start_views))
        if (rec.start_views is not None and rec.end_views is not None)
        else 0
    )
    return (
        f"browser_lock_wait_ms={rec.browser_lock_wait_s * 1000.0:.1f} "
        f"read_snapshot_ms={rec.read_snapshot_s * 1000.0:.1f} "
        f"post_syncs_ms={rec.post_syncs_s * 1000.0:.1f} "
        f"record_state_ms={rec.record_state_s * 1000.0:.1f} "
        f"serialize_ms={rec.serialize_s * 1000.0:.1f} "
        f"send_json_ms={rec.send_json_s * 1000.0:.1f} "
        f"b={int(rec.include_buildings)} r={int(rec.need_research)} "
        f"s={int(rec.need_shipyard)} h={int(rec.include_home)} "
        f"cache_hit={int(rec.cache_hit)} pages={pages}"
    )


def note_state_read_start(page_limiter: object, *, include_buildings: bool) -> None:
    """Record initial page counter and `include_buildings` flag for `/state` timing."""
    if (rec := _ACTIVE_STATE_TIMING.get()) is None:
        return
    rec.include_buildings = bool(include_buildings)
    if (fn := getattr(page_limiter, "total_views", None)) is not None and callable(fn):
        rec.start_views = int(fn())


def note_state_read_plan(
    *,
    cache_hit: bool,
    include_buildings: bool | None = None,
    need_research: bool | None = None,
    need_shipyard: bool | None = None,
    include_home: bool | None = None,
) -> None:
    """Record `/state` cache-hit status and resolved panel flags."""
    if (rec := _ACTIVE_STATE_TIMING.get()) is None:
        return
    rec.cache_hit = bool(cache_hit)
    if include_buildings is not None:
        rec.include_buildings = bool(include_buildings)
    if need_research is not None:
        rec.need_research = bool(need_research)
    if need_shipyard is not None:
        rec.need_shipyard = bool(need_shipyard)
    if include_home is not None:
        rec.include_home = bool(include_home)


def note_state_read_end(page_limiter: object) -> None:
    """Record ending page counter for `/state` timing."""
    if (rec := _ACTIVE_STATE_TIMING.get()) is None:
        return
    if (fn := getattr(page_limiter, "total_views", None)) is not None and callable(fn):
        rec.end_views = int(fn())


def note_browser_cmd_views(page_limiter: object, *, is_start: bool) -> None:
    """Record start/end `PageViewLimiter.total_views()` for `[SLOW BROWSER CMD]`."""
    if (rec := _ACTIVE_CMD_TIMING.get()) is None:
        return
    if (fn := getattr(page_limiter, "total_views", None)) is not None and callable(fn):
        val = int(fn())
        if is_start:
            if rec.start_views is None:
                rec.start_views = val
        else:
            rec.end_views = val


def current_browser_cmd_timing() -> BrowserCmdTimingRecorder | None:
    """Return active browser-command split-timing recorder, if any."""
    return _ACTIVE_CMD_TIMING.get()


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


def log_slow_browser_cmd(
    rec: BrowserCmdTimingRecorder,
    *,
    status: int,
    elapsed_s: float,
    bot_summary: bool,
    threshold_s: float = SLOW_BROWSER_CMD_THRESHOLD_SECONDS,
) -> None:
    """Emit `[SLOW BROWSER CMD]` whenever a browser-capable command takes `>= threshold_s`."""
    if not rec.is_browser_cmd or elapsed_s < threshold_s:
        return
    selenium_s = max(0.0, rec.handler_s - rec.after_state_s - rec.in_handler_serialize_s)
    serialize_s = rec.in_handler_serialize_s + rec.post_serialize_s
    pages = (
        max(0, int(rec.end_views) - int(rec.start_views))
        if (rec.start_views is not None and rec.end_views is not None)
        else 0
    )
    _LOGGER.warning(
        "[SLOW BROWSER CMD] cmd=%s status=%d elapsed_ms=%.1f "
        "lock_wait_ms=%.1f selenium_ms=%.1f after_state_ms=%.1f serialize_ms=%.1f "
        "bot_summary=%d pages=%d",
        rec.cmd or "unknown",
        int(status),
        elapsed_s * 1000.0,
        rec.lock_wait_s * 1000.0,
        selenium_s * 1000.0,
        rec.after_state_s * 1000.0,
        serialize_s * 1000.0,
        int(bool(bot_summary)),
        pages,
    )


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


def timing_perf_counter() -> float:
    """Return timing clock seconds (`_perf_counter` seam for deterministic tests)."""
    return _perf_counter()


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
