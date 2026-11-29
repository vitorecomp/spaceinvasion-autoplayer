"""Thread-safe throttle recovery & hour-bucket seeding helpers for ``PageViewLimiter``."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Sequence
import threading
import time
from typing import Protocol

from backend.core._limiter_coercion import _safe_bounded_float, decode_seeded_hour_buckets


class _RecoveryLimiterHost(Protocol):
    _recovery_cond: threading.Condition
    _clock: Callable[[], float]
    _rate_limit_until: float
    _throttle_recovery_pending: bool
    _throttle_recovery_in_flight: bool
    _throttle_recovery_token: int
    _throttle_recovery_generation: int
    _hour_views: deque[tuple[float, int]]
    _hour_views_total: int

    def _prune_locked(self, now: float) -> None: ...


def wait_deadline(wait_timeout: float | None) -> float | None:
    """Compute bounded monotonic deadline for throttle recovery waits."""
    if wait_timeout is None:
        return None
    return time.monotonic() + _safe_bounded_float(wait_timeout, 15.0, min_val=0.0, max_val=300.0)


def cond_wait_until(cond: threading.Condition, deadline: float | None) -> bool:
    """Wait on `cond` until `deadline` (or indefinitely when `deadline is None`)."""
    if deadline is None:
        cond.wait()
        return True
    rem = deadline - time.monotonic()
    if rem <= 0.0:
        return False
    cond.wait(timeout=rem)
    return True


def seed_limiter_hour_buckets(
    limiter: _RecoveryLimiterHost,
    buckets: Sequence[Sequence[int]],
    *,
    now_wall: float | None = None,
) -> None:
    """Merge persisted rolling-hour buckets onto `limiter` without mutating 60s counters."""
    wall = time.time() if now_wall is None else float(now_wall)
    with limiter._recovery_cond:
        now = limiter._clock()
        limiter._prune_locked(now)
        seeded = decode_seeded_hour_buckets(buckets, now_mono=now, now_wall=wall)
        if not seeded:
            return
        merged = sorted((*seeded, *limiter._hour_views), key=lambda item: item[0])
        limiter._hour_views = deque(merged)
        limiter._hour_views_total = sum(cnt for _, cnt in merged)


def wait_limiter_recovery_in_flight(limiter: _RecoveryLimiterHost, *, wait_timeout: float | None = 15.0) -> str:
    """Wait until an active throttle-recovery probe completes or enters cooldown."""
    deadline = wait_deadline(wait_timeout)
    with limiter._recovery_cond:
        if not limiter._throttle_recovery_in_flight:
            return "idle"
        start_gen = limiter._throttle_recovery_generation
        while limiter._throttle_recovery_in_flight and limiter._throttle_recovery_generation == start_gen:
            if limiter._rate_limit_until > limiter._clock():
                return "cooldown"
            if not cond_wait_until(limiter._recovery_cond, deadline):
                return "timeout"
        return "cooldown" if limiter._rate_limit_until > limiter._clock() else "waited"


def begin_limiter_recovery_or_wait(
    limiter: _RecoveryLimiterHost, *, wait_timeout: float | None = 15.0
) -> tuple[str, int]:
    """Elect one leader to run throttle recovery or wait for the active leader."""
    deadline = wait_deadline(wait_timeout)
    with limiter._recovery_cond:
        while True:
            if limiter._rate_limit_until > limiter._clock():
                return ("cooldown", limiter._throttle_recovery_generation)
            if limiter._throttle_recovery_pending and not limiter._throttle_recovery_in_flight:
                limiter._throttle_recovery_in_flight = True
                limiter._throttle_recovery_token += 1
                return ("leader", limiter._throttle_recovery_token)
            if not limiter._throttle_recovery_in_flight:
                return ("none", limiter._throttle_recovery_generation)
            start_gen = limiter._throttle_recovery_generation
            if not cond_wait_until(limiter._recovery_cond, deadline):
                return ("timeout", start_gen)
            if not limiter._throttle_recovery_in_flight or limiter._throttle_recovery_generation != start_gen:
                state = "cooldown" if limiter._rate_limit_until > limiter._clock() else "waited"
                return (state, limiter._throttle_recovery_generation)


def finish_limiter_recovery(
    limiter: _RecoveryLimiterHost,
    token: int,
    *,
    recovered: bool,
    rearm: bool = False,
) -> None:
    """Complete a throttle-recovery attempt and wake any waiting callers."""
    with limiter._recovery_cond:
        if limiter._throttle_recovery_token != token:
            return
        limiter._throttle_recovery_in_flight = False
        limiter._throttle_recovery_pending = False if recovered else bool(rearm)
        limiter._throttle_recovery_generation += 1
        limiter._recovery_cond.notify_all()


__all__ = [
    "begin_limiter_recovery_or_wait",
    "finish_limiter_recovery",
    "seed_limiter_hour_buckets",
    "wait_limiter_recovery_in_flight",
]
