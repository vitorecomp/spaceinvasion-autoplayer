"""Shared bounded polling helper, shared wait-ceiling constants, and timeout event sink (Commit A)."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
import math
import time
from typing import TypeVar

BOUNDED_POLL_SLACK_ITERS: int = 5
WAIT_FRAME_MAX_TIMEOUT_SECONDS: float = 60.0
LIMITER_HARD_MAX_WAIT_SECONDS: float = 60.0
RECOVERY_HARD_MAX_WAIT_SECONDS: float = 60.0
RECOVERY_MAX_WAIT_ITERS: int = 128
LIMITER_ACQUIRE_MAX_ITERS: int = math.ceil(LIMITER_HARD_MAX_WAIT_SECONDS / 0.05) + BOUNDED_POLL_SLACK_ITERS
EVENT_BOUNDED_WAIT_TIMEOUT: str = "bounded_wait_timeout"

T = TypeVar("T")
TimeoutEventSink = Callable[[str, float, str], None]

_BOUNDED_WAIT_SINK: ContextVar[TimeoutEventSink | None] = ContextVar("_BOUNDED_WAIT_SINK", default=None)


def _clamp_finite(
    raw: float,
    *,
    default: float,
    min_val: float,
    max_val: float | None,
) -> float:
    try:
        val = float(raw)
    except (TypeError, ValueError):
        val = default
    if not math.isfinite(val):
        val = default
    if val < min_val:
        val = min_val
    if max_val is not None and val > max_val:
        val = max_val
    return val


@contextmanager
def bind_bounded_wait_sink(sink: TimeoutEventSink | None) -> Iterator[None]:
    """Bind an active timeout observer for recording `bounded_wait_timeout` telemetry."""
    token = _BOUNDED_WAIT_SINK.set(sink)
    try:
        yield
    finally:
        _BOUNDED_WAIT_SINK.reset(token)


def emit_bounded_wait_timeout(wait_label: str, waited_s: float, *, reason: str = "deadline") -> None:
    """Notify active bridge telemetry sink when a bounded wait exhausts its wall or iter cap."""
    sink = _BOUNDED_WAIT_SINK.get()
    if sink is None or not wait_label:
        return
    try:
        secs = max(0.0, float(waited_s))
    except (TypeError, ValueError):
        secs = 0.0
    if not math.isfinite(secs):
        secs = 0.0
    sink(wait_label, secs, reason)


def run_bounded_poll(
    step_fn: Callable[[], tuple[bool, T]],
    *,
    timeout_s: float,
    poll_s: float = 0.1,
    min_timeout_s: float = 0.05,
    max_timeout_s: float | None = WAIT_FRAME_MAX_TIMEOUT_SECONDS,
    min_poll_s: float = 0.01,
    slack_iters: int = BOUNDED_POLL_SLACK_ITERS,
    max_iters_override: int | None = None,
    wait_label: str = "",
    clock_fn: Callable[[], float] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    sleep_step_fn: Callable[[T], bool] | None = None,
    emit_timeout_event: bool = False,
) -> tuple[T, bool]:
    """Poll `step_fn() -> (done, value)` up to immovable wall `timeout_s` AND `max_iters`.

    Returns `(last_value, timed_out)`. Never raises on timeout and always terminates
    even when `clock_fn()` is frozen or `sleep_fn()` is a no-op.
    """
    eff_clock = time.monotonic if clock_fn is None else clock_fn
    eff_sleep = time.sleep if sleep_fn is None else sleep_fn
    eff_timeout = _clamp_finite(timeout_s, default=min_timeout_s, min_val=min_timeout_s, max_val=max_timeout_s)
    eff_step = _clamp_finite(poll_s, default=min_poll_s, min_val=min_poll_s, max_val=max(eff_timeout, min_poll_s))
    max_iters = (
        max(1, int(max_iters_override))
        if max_iters_override is not None
        else (math.ceil(eff_timeout / eff_step) + max(1, int(slack_iters)))
    )
    start_m = float(eff_clock())
    deadline = start_m + eff_timeout
    last_val: object = None
    for _idx in range(max_iters):
        done, val = step_fn()
        last_val = val
        if done:
            return val, False
        now_m = float(eff_clock())
        rem = deadline - now_m
        if rem <= 0.0:
            if emit_timeout_event and wait_label:
                emit_bounded_wait_timeout(wait_label, max(0.0, now_m - start_m), reason="deadline")
            return val, True
        if sleep_step_fn is None or sleep_step_fn(val):
            eff_sleep(min(eff_step, rem))
    if emit_timeout_event and wait_label:
        emit_bounded_wait_timeout(wait_label, max(0.0, float(eff_clock()) - start_m), reason="max_iters")
    return last_val, True  # type: ignore[return-value]


__all__ = [
    "BOUNDED_POLL_SLACK_ITERS",
    "EVENT_BOUNDED_WAIT_TIMEOUT",
    "LIMITER_ACQUIRE_MAX_ITERS",
    "LIMITER_HARD_MAX_WAIT_SECONDS",
    "RECOVERY_HARD_MAX_WAIT_SECONDS",
    "RECOVERY_MAX_WAIT_ITERS",
    "WAIT_FRAME_MAX_TIMEOUT_SECONDS",
    "bind_bounded_wait_sink",
    "emit_bounded_wait_timeout",
    "run_bounded_poll",
]
