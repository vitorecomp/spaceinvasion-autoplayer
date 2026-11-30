"""Per-request arrival-to-first-browser-call timing scope for runtime commands and `/state`."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from backend.runtime._lock_hold_context import normalize_lock_command
from backend.runtime._lock_timing import (
    BrowserCmdTimingRecorder,
    StateReadTimingRecorder,
    browser_cmd_timing_scope,
    state_read_timing_scope,
    timing_perf_counter,
)


@dataclass
class ArrivalTimingRecorder:
    """Mutable arrival timing state for the current `/command` or `/state` request."""

    kind: str = ""
    started_s: float = 0.0
    first_browser_call_s: float | None = None


_ACTIVE_ARRIVAL: ContextVar[ArrivalTimingRecorder | None] = ContextVar("si_arrival_timing", default=None)
_POST_DISPATCH_FLUSH_FN: Callable[[object], object] | None = None


def register_post_dispatch_flush(fn: Callable[[object], object]) -> None:
    """Register unlocked post-command `runtime_stats` flush callback from bridge runtime."""
    global _POST_DISPATCH_FLUSH_FN
    _POST_DISPATCH_FLUSH_FN = fn


def flush_runtime_stats_for_dispatch(ctx: object) -> None:
    """Invoke the registered `runtime_stats` flush callback when a bridge context is active."""
    if _POST_DISPATCH_FLUSH_FN is not None and ctx is not None:
        _POST_DISPATCH_FLUSH_FN(ctx)


def current_arrival_timing() -> ArrivalTimingRecorder | None:
    """Return the active request's `ArrivalTimingRecorder`, if any."""
    return _ACTIVE_ARRIVAL.get()


def set_arrival_command_kind(kind: str) -> None:
    """Bind normalized command kind on the active arrival timing scope when present."""
    rec = _ACTIVE_ARRIVAL.get()
    if rec is None:
        return
    cleaned = str(kind or "").strip()
    if cleaned:
        rec.kind = normalize_lock_command(cleaned)


@contextmanager
def arrival_timing_scope(kind: str = "") -> Iterator[ArrivalTimingRecorder]:
    """Scope an `ArrivalTimingRecorder`, preserving outer HTTP arrival timestamps when nested."""
    existing = _ACTIVE_ARRIVAL.get()
    if existing is not None:
        if not existing.kind and str(kind or "").strip():
            existing.kind = normalize_lock_command(kind)
        yield existing
        return
    clean_kind = normalize_lock_command(kind) if str(kind or "").strip() else ""
    rec = ArrivalTimingRecorder(kind=clean_kind, started_s=timing_perf_counter())
    token = _ACTIVE_ARRIVAL.set(rec)
    try:
        yield rec
    finally:
        _ACTIVE_ARRIVAL.reset(token)


def note_first_browser_call(*, command_fallback: str | None = None) -> tuple[str, float] | None:
    """Latch the first browser call in the active arrival scope and return `(kind, latency_s)`."""
    rec = _ACTIVE_ARRIVAL.get()
    if rec is None or rec.first_browser_call_s is not None:
        return None
    eff_kind = rec.kind or (normalize_lock_command(command_fallback) if str(command_fallback or "").strip() else "")
    if not eff_kind:
        return None
    now_s = timing_perf_counter()
    rec.first_browser_call_s = now_s
    return eff_kind, max(0.0, now_s - rec.started_s)


@contextmanager
def state_request_timing_scope() -> Iterator[StateReadTimingRecorder]:
    """Bind both `/state` arrival tracking and `StateReadTimingRecorder` together."""
    with arrival_timing_scope("get_state"), state_read_timing_scope() as rec:
        yield rec


@contextmanager
def command_request_timing_scope() -> Iterator[BrowserCmdTimingRecorder]:
    """Bind both `/command` arrival tracking and `BrowserCmdTimingRecorder` together."""
    with arrival_timing_scope(), browser_cmd_timing_scope() as rec:
        yield rec


__all__ = [
    "ArrivalTimingRecorder",
    "arrival_timing_scope",
    "command_request_timing_scope",
    "current_arrival_timing",
    "flush_runtime_stats_for_dispatch",
    "note_first_browser_call",
    "register_post_dispatch_flush",
    "set_arrival_command_kind",
    "state_request_timing_scope",
]
