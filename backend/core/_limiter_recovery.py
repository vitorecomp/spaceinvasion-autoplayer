"""Thread-safe throttle recovery & hour-bucket seeding helpers for ``PageViewLimiter``."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
import threading
import time
from typing import Protocol

from backend.core._limiter_coercion import RateLimitError, _safe_bounded_float, decode_seeded_hour_buckets
from backend.core._limiter_persist import compute_acquire_wait_seconds
from backend.core.bounded_poll import (
    RECOVERY_HARD_MAX_WAIT_SECONDS,
    RECOVERY_MAX_WAIT_ITERS,
    SyncBudgetTimeoutError,
    emit_bounded_wait_timeout,
    get_active_poll_deadline_remaining,
)
from backend.core.page_timing import timed_deliberate_sleep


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
    _total_views: int
    _views: deque[float]
    _cautious_overhead: int
    _cautious_until: float
    _resume_ramp_until: float
    _resume_ramp_max_per_min: int
    _resume_ramp_min_gap: float
    _lock: threading.Lock
    _rate_limit_hits: int
    max_views_per_minute: int
    reserved_interactive_views: int
    window_seconds: float
    _last_view_at: float | None

    def _prune_locked(self, now: float) -> None: ...
    def _prune_and_now_locked(self) -> float: ...
    def _effective_cap(self, priority: str, *, now: float | None = None) -> int: ...
    def _compute_target_gap(self, delay_range: tuple[float, float] | None, *, cautious: bool = False) -> float: ...
    def _bump_recovery_gen_locked(self) -> None: ...


def activate_limiter_resume_ramp(
    limiter: _RecoveryLimiterHost,
    *,
    duration_seconds: float,
    max_views_per_minute: int,
    min_gap_seconds: float,
) -> float:
    """Arm the post-resume slow page-view ramp on `limiter` and return its remaining seconds."""
    dur = max(0.0, float(duration_seconds))
    if dur <= 0.0:
        return 0.0
    cap = max(1, int(max_views_per_minute))
    gap = max(0.0, min(60.0, float(min_gap_seconds)))
    with limiter._recovery_cond:
        now = float(limiter._clock())
        limiter._resume_ramp_until = max(limiter._resume_ramp_until, now + dur)
        limiter._resume_ramp_max_per_min = cap
        limiter._resume_ramp_min_gap = gap
        return max(0.0, limiter._resume_ramp_until - now)


def limiter_resume_ramp_remaining(limiter: _RecoveryLimiterHost) -> float:
    """Return remaining seconds inside `limiter`'s active post-resume slow ramp."""
    with limiter._recovery_cond:
        return max(0.0, float(limiter._resume_ramp_until) - float(limiter._clock()))


def clear_limiter_cautious_and_resume_ramp(limiter: _RecoveryLimiterHost) -> None:
    """Clear post-resume ramp and cautious startup penalties without touching server HTTP 429 cooldowns."""
    with limiter._recovery_cond:
        limiter._resume_ramp_until = 0.0
        limiter._cautious_until = 0.0
        limiter._cautious_overhead = 0


def reset_limiter_state(limiter: _RecoveryLimiterHost) -> None:
    """Clear all counters, cooldowns, and recovery state on `limiter`."""
    with limiter._recovery_cond:
        limiter._views.clear()
        limiter._hour_views.clear()
        limiter._hour_views_total, limiter._total_views = 0, 0
        limiter._last_view_at, limiter._rate_limit_until, limiter._rate_limit_hits = None, 0.0, 0
        limiter._cautious_until, limiter._cautious_overhead, limiter._resume_ramp_until = 0.0, 0, 0.0
        limiter._throttle_recovery_pending, limiter._throttle_recovery_in_flight = False, False
        limiter._throttle_recovery_token += 1
        limiter._bump_recovery_gen_locked()


_P0_LIMITER_EXEMPT: ContextVar[bool] = ContextVar("p0_limiter_exempt", default=False)
_P0_PRIORITY_TOKENS: frozenset[str] = frozenset({"p0", "high", "urgent", "emergency"})


def is_p0_limiter_priority(priority: object) -> bool:
    """Return True when inside a P0 execution scope or `priority` denotes P0/emergency."""
    if _P0_LIMITER_EXEMPT.get():
        return True
    return str(priority or "").strip().lower() in _P0_PRIORITY_TOKENS


@contextmanager
def p0_limiter_exempt_scope(active: bool = True) -> Iterator[None]:
    """Bypass post-resume page-ramp throttling while executing a P0 action."""
    if not active:
        yield
        return
    tok = _P0_LIMITER_EXEMPT.set(True)
    try:
        yield
    finally:
        _P0_LIMITER_EXEMPT.reset(tok)


def wait_deadline(wait_timeout: float | None) -> float:
    """Compute bounded monotonic deadline for throttle recovery waits (max 60s)."""
    eff = RECOVERY_HARD_MAX_WAIT_SECONDS if wait_timeout is None else wait_timeout
    return time.monotonic() + _safe_bounded_float(eff, 15.0, min_val=0.0, max_val=RECOVERY_HARD_MAX_WAIT_SECONDS)


def cond_wait_until(
    cond: threading.Condition, deadline: float | None, *, clock_fn: Callable[[], float] | None = None
) -> bool:
    """Wait on `cond` until real-monotonic `deadline` (clamped)."""
    now_fn = time.monotonic if clock_fn is None else clock_fn
    if deadline is None:
        deadline = now_fn() + RECOVERY_HARD_MAX_WAIT_SECONDS
    rem = deadline - float(now_fn())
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
    wall_start = time.monotonic()
    deadline = wait_deadline(wait_timeout)
    with limiter._recovery_cond:
        if not limiter._throttle_recovery_in_flight:
            return "idle"
        start_gen = limiter._throttle_recovery_generation
        for _ in range(RECOVERY_MAX_WAIT_ITERS):
            if not (limiter._throttle_recovery_in_flight and limiter._throttle_recovery_generation == start_gen):
                return "cooldown" if limiter._rate_limit_until > limiter._clock() else "waited"
            if limiter._rate_limit_until > limiter._clock():
                return "cooldown"
            if not cond_wait_until(limiter._recovery_cond, deadline):
                emit_bounded_wait_timeout("limiter.wait_recovery", time.monotonic() - wall_start, reason="deadline")
                return "timeout"
        emit_bounded_wait_timeout("limiter.wait_recovery", time.monotonic() - wall_start, reason="max_iters")
        return "timeout"


def begin_limiter_recovery_or_wait(
    limiter: _RecoveryLimiterHost, *, wait_timeout: float | None = 15.0
) -> tuple[str, int]:
    """Elect one leader to run throttle recovery or wait for the active leader."""
    wall_start = time.monotonic()
    deadline = wait_deadline(wait_timeout)
    with limiter._recovery_cond:
        for _ in range(RECOVERY_MAX_WAIT_ITERS):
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
                emit_bounded_wait_timeout(
                    "limiter.begin_or_wait_recovery", time.monotonic() - wall_start, reason="deadline"
                )
                return ("timeout", start_gen)
            if not limiter._throttle_recovery_in_flight or limiter._throttle_recovery_generation != start_gen:
                state = "cooldown" if limiter._rate_limit_until > limiter._clock() else "waited"
                return (state, limiter._throttle_recovery_generation)
        emit_bounded_wait_timeout("limiter.begin_or_wait_recovery", time.monotonic() - wall_start, reason="max_iters")
        return ("timeout", limiter._throttle_recovery_generation)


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


def compute_limiter_effective_cap(limiter: _RecoveryLimiterHost, priority: str, *, now: float | None = None) -> int:
    """Compute effective per-minute cap factoring P0, interactive reserve, cautious startup, and resume ramp."""
    cur = limiter._clock() if now is None else now
    p0_exempt = is_p0_limiter_priority(priority)
    if p0_exempt or str(priority or "normal").strip().lower() == "interactive":
        cap = limiter.max_views_per_minute
    else:
        reserved = min(limiter.reserved_interactive_views, max(0, limiter.max_views_per_minute - 1))
        cap = max(1, limiter.max_views_per_minute - reserved)
        if limiter._cautious_overhead > 0 and cur < limiter._cautious_until:
            cap = max(1, cap - limiter._cautious_overhead)
    if (not p0_exempt) and cur < limiter._resume_ramp_until:
        return max(1, min(cap, limiter._resume_ramp_max_per_min))
    return cap


def limiter_stats(limiter: _RecoveryLimiterHost) -> dict[str, object]:
    """Return a thread-safe snapshot of current limiter budget and ramp status."""
    with limiter._lock:
        now = limiter._prune_and_now_locked()
        cd_rem = max(0.0, limiter._rate_limit_until - now)
        return {
            "views_last_60s": len(limiter._views),
            "max_views_per_minute": limiter.max_views_per_minute,
            "reserved_interactive_views": limiter.reserved_interactive_views,
            "rate_limited": cd_rem > 0.0,
            "retry_after": round(cd_rem, 1),
            "rate_limit_hits": limiter._rate_limit_hits,
            "cautious_startup": now < limiter._cautious_until,
            "resume_ramp_active": now < limiter._resume_ramp_until,
        }


def compute_limiter_acquire_step(
    limiter: _RecoveryLimiterHost,
    cost: int,
    priority: str,
    delay_range: tuple[float, float] | None,
    now: float,
) -> tuple[int, float]:
    """Check cooldown and compute `(eff_cap, wait_seconds)` for one `acquire()` attempt."""
    if (cd := max(0.0, limiter._rate_limit_until - now)) > 0.0:
        msg = f"SpaceInvasion rate-limit cooldown active ({cd:.1f}s remaining; retry after {cd:.1f}s)."
        err = RateLimitError(msg, retry_after=cd, server_throttle=True)
        err.recorded_limiter_id = id(limiter)
        raise err
    p0_exempt = is_p0_limiter_priority(priority)
    ramp_active = (not p0_exempt) and limiter._resume_ramp_until > now
    in_cautious = (not p0_exempt) and limiter._cautious_overhead > 0 and now < limiter._cautious_until
    eff_cap = limiter._effective_cap(priority, now=now)
    target_gap = limiter._compute_target_gap(delay_range, cautious=in_cautious)
    if ramp_active:
        eff_cap = max(1, min(eff_cap, int(limiter._resume_ramp_max_per_min)))
        target_gap = max(target_gap, float(limiter._resume_ramp_min_gap))
    wait_s = compute_acquire_wait_seconds(
        limiter._views,
        count=cost,
        eff_cap=eff_cap,
        cautious_overhead=0 if p0_exempt else limiter._cautious_overhead,
        cautious_until=0.0 if p0_exempt else limiter._cautious_until,
        in_cautious=in_cautious,
        window_seconds=limiter.window_seconds,
        target_gap=target_gap,
        last_view_at=limiter._last_view_at,
        now=now,
    )
    return eff_cap, wait_s


def clamp_limiter_acquire_wait(safe_max: float, clock_fn: Callable[[], float]) -> tuple[float, bool]:
    """Clamp `safe_max` when inside an active `bind_poll_deadline`, returning `(eff_max, was_clamped)`."""
    dl_rem = get_active_poll_deadline_remaining(clock_fn=clock_fn)
    if dl_rem is not None and dl_rem < safe_max:
        return max(0.0, float(dl_rem)), True
    return safe_max, False


def raise_limiter_acquire_timeout(
    limiter: _RecoveryLimiterHost,
    clamped_dl: bool,
    waited_total: float,
    eff_cap: int,
    wait_s: float,
) -> None:
    """Raise `SyncBudgetTimeoutError` under active poll deadline, else emit timeout event & raise `RateLimitError`."""
    if clamped_dl:
        raise SyncBudgetTimeoutError("Page-view limiter wait clamped by active sync budget.")
    emit_bounded_wait_timeout("page_view_limiter.acquire", waited_total, reason="max_wait")
    win_s = max(1, int(round(limiter.window_seconds)))
    msg = f"Page-view budget reached ({len(limiter._views)}/{eff_cap} in {win_s}s); retry after {wait_s:.1f}s."
    raise RateLimitError(msg, retry_after=wait_s, server_throttle=False)


def timed_limiter_sleep(
    sleeper: Callable[[float], None],
    sleep_chunk: float,
    clock_fn: Callable[[], float],
) -> None:
    """Execute one limiter pacing sleep while recording deliberate delay `(d)` cleanly."""
    timed_deliberate_sleep(sleeper, sleep_chunk, clock_fn=clock_fn)


__all__ = [
    "activate_limiter_resume_ramp",
    "begin_limiter_recovery_or_wait",
    "clamp_limiter_acquire_wait",
    "clear_limiter_cautious_and_resume_ramp",
    "compute_limiter_acquire_step",
    "compute_limiter_effective_cap",
    "finish_limiter_recovery",
    "is_p0_limiter_priority",
    "limiter_resume_ramp_remaining",
    "limiter_stats",
    "p0_limiter_exempt_scope",
    "raise_limiter_acquire_timeout",
    "reset_limiter_state",
    "seed_limiter_hour_buckets",
    "timed_limiter_sleep",
    "wait_limiter_recovery_in_flight",
]
