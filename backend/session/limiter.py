"""Thread-safe sliding-window page-view rate limiter, server cooldown gate and page counter by purpose."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping, Sequence
import random
import threading
import time

from backend.core._limiter_coercion import (
    DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS,
    PAGE_VIEW_HOUR_WINDOW_SECONDS,
    RateLimitError,
    _parse_optional_float,
    _safe_bounded_float,
    _safe_clamp_cooldown,
    _safe_clamped_int,
    is_server_rate_limit_html,
    serialize_hour_view_buckets,
)
from backend.core._limiter_persist import (
    DEFAULT_LIMITER_STALE_SECONDS,
    compute_acquire_wait_seconds,
    compute_cautious_overhead,
)
from backend.core._limiter_persist import (
    export_limiter_runtime_state as _export_limiter_runtime_state,
)
from backend.core._limiter_persist import (
    restore_limiter_runtime_state as _restore_limiter_runtime_state,
)
from backend.core._limiter_recovery import (
    begin_limiter_recovery_or_wait,
    finish_limiter_recovery,
    seed_limiter_hour_buckets,
    wait_limiter_recovery_in_flight,
)
from backend.core.page_purpose import note_page_views

DEFAULT_MIN_NAV_DELAY: tuple[float, float] = (0.9, 1.8)
DEFAULT_MAX_VIEWS_PER_MINUTE: int = 24
DEFAULT_RESERVED_INTERACTIVE_VIEWS: int = 6
PAGE_VIEW_WINDOW_SECONDS: float = 60.0


class PageViewLimiter:
    """Thread-safe process-wide page-view pacer, rolling 60s budget, and cooldown gate."""

    def __init__(
        self,
        *,
        min_delay_range: tuple[float, float] = DEFAULT_MIN_NAV_DELAY,
        max_views_per_minute: int = DEFAULT_MAX_VIEWS_PER_MINUTE,
        reserved_interactive_views: int = DEFAULT_RESERVED_INTERACTIVE_VIEWS,
        interactive_reserve: int | None = None,
        default_cooldown_seconds: float = DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS,
        window_seconds: float = PAGE_VIEW_WINDOW_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
        rng: Callable[[float, float], float] = random.uniform,
    ) -> None:
        self.min_delay_range = min_delay_range
        cap = _safe_clamped_int(max_views_per_minute, DEFAULT_MAX_VIEWS_PER_MINUTE, min_val=1, max_val=100_000)
        self.max_views_per_minute = cap
        reserve = reserved_interactive_views if interactive_reserve is None else interactive_reserve
        self.reserved_interactive_views = _safe_clamped_int(
            reserve, DEFAULT_RESERVED_INTERACTIVE_VIEWS, min_val=0, max_val=100_000
        )
        self.default_cooldown_seconds = _safe_clamp_cooldown(
            default_cooldown_seconds, DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS
        )
        self.window_seconds = _safe_bounded_float(window_seconds, PAGE_VIEW_WINDOW_SECONDS, min_val=1.0, max_val=3600.0)
        self._clock = clock
        self._sleeper = sleeper
        self._rng = rng
        self._lock = threading.Lock()
        self._recovery_cond = threading.Condition(self._lock)
        self._views: deque[float] = deque()
        self._hour_views: deque[tuple[float, int]] = deque()
        self._hour_views_total: int = 0
        self._total_views: int = 0
        self._last_view_at: float | None = None
        self._rate_limit_until: float = 0.0
        self._rate_limit_hits: int = 0
        self._throttle_recovery_pending: bool = False
        self._throttle_recovery_in_flight: bool = False
        self._throttle_recovery_token: int = 0
        self._throttle_recovery_generation: int = 0
        self._cautious_until: float = 0.0
        self._cautious_overhead: int = 0

    @property
    def last_view_at(self) -> float:
        with self._lock:
            return float(self._last_view_at or 0.0)

    @property
    def rate_limit_hits(self) -> int:
        with self._lock:
            return int(self._rate_limit_hits)

    def configure(
        self,
        *,
        max_views_per_minute: int | None = None,
        min_delay_range: tuple[float, float] | None = None,
        reserved_interactive_views: int | None = None,
    ) -> None:
        with self._lock:
            if max_views_per_minute is not None:
                self.max_views_per_minute = _safe_clamped_int(
                    max_views_per_minute, DEFAULT_MAX_VIEWS_PER_MINUTE, min_val=1, max_val=100_000
                )
            if min_delay_range is not None:
                self.min_delay_range = min_delay_range
            if reserved_interactive_views is not None:
                self.reserved_interactive_views = _safe_clamped_int(
                    reserved_interactive_views, DEFAULT_RESERVED_INTERACTIVE_VIEWS, min_val=0, max_val=100_000
                )
            if self._cautious_overhead > 0:
                self._cautious_overhead = compute_cautious_overhead(
                    self.max_views_per_minute, self.reserved_interactive_views
                )

    def _prune_locked(self, now: float) -> None:
        cutoff = now - self.window_seconds
        while self._views and self._views[0] <= cutoff:
            self._views.popleft()
        hour_cutoff = now - PAGE_VIEW_HOUR_WINDOW_SECONDS
        while self._hour_views and self._hour_views[0][0] <= hour_cutoff:
            _, dropped = self._hour_views.popleft()
            self._hour_views_total = max(0, self._hour_views_total - dropped)

    def _record_hour_locked(self, now: float, n: int) -> None:
        self._hour_views.append((now, n))
        self._hour_views_total += n
        self._total_views += n

    def _effective_cap(self, priority: str, *, now: float | None = None) -> int:
        if str(priority or "normal").strip().lower() == "interactive":
            return self.max_views_per_minute
        reserved = min(self.reserved_interactive_views, max(0, self.max_views_per_minute - 1))
        base = max(1, self.max_views_per_minute - reserved)
        cur = self._clock() if now is None else now
        if self._cautious_overhead > 0 and cur < self._cautious_until:
            return max(1, base - self._cautious_overhead)
        return base

    def _apply_throttle_locked(self, now: float, dur: float) -> float:
        self._rate_limit_until = max(self._rate_limit_until, now + dur)
        self._rate_limit_hits += 1
        self._throttle_recovery_pending = True
        self._throttle_recovery_generation += 1
        self._recovery_cond.notify_all()
        return max(1.0, self._rate_limit_until - now)

    def rate_limit_remaining(self) -> float:
        with self._lock:
            return max(0.0, self._rate_limit_until - self._clock())

    def views_last_60s(self) -> int:
        with self._lock:
            self._prune_locked(self._clock())
            return len(self._views)

    def views_last_hour(self) -> int:
        with self._lock:
            self._prune_locked(self._clock())
            return int(self._hour_views_total)

    def total_views(self) -> int:
        with self._lock:
            return int(self._total_views)

    def hour_view_buckets(self, *, now_wall: float | None = None) -> list[list[int]]:
        """Serialize rolling 3600s views into minute-bucketed `[epoch_sec, count]` pairs."""
        wall = time.time() if now_wall is None else float(now_wall)
        with self._lock:
            now = self._clock()
            self._prune_locked(now)
            return serialize_hour_view_buckets(tuple(self._hour_views), now_mono=now, now_wall=wall)

    def seed_hour_view_buckets(self, buckets: Sequence[Sequence[int]], *, now_wall: float | None = None) -> None:
        """Restore persisted rolling-hour buckets without altering `_views` (60s) or `_total_views`."""
        seed_limiter_hour_buckets(self, buckets, now_wall=now_wall)

    def available_budget(self, priority: str = "normal") -> int:
        with self._lock:
            now = self._clock()
            self._prune_locked(now)
            return max(0, self._effective_cap(priority, now=now) - len(self._views))

    def export_runtime_state(self, *, now_wall: float | None = None) -> dict[str, object]:
        """Serialize rolling 60s views, pacing gap, rate cooldown, and 1h buckets for reboot persistence."""
        return _export_limiter_runtime_state(self, now_wall=now_wall)

    def restore_runtime_state(
        self,
        payload: Mapping[str, object] | None,
        *,
        now_wall: float | None = None,
        stale_after_seconds: float = DEFAULT_LIMITER_STALE_SECONDS,
        seed_cautious_if_stale: bool = True,
    ) -> str:
        """Restore persisted rolling state or activate cautious startup if missing/stale."""
        return _restore_limiter_runtime_state(
            self,
            payload,
            now_wall=now_wall,
            stale_after_seconds=stale_after_seconds,
            seed_cautious_if_stale=seed_cautious_if_stale,
        )

    def record_view(self, count: int = 1) -> None:
        n = _safe_clamped_int(count, 1, min_val=1, max_val=10_000)
        with self._lock:
            now = self._clock()
            self._prune_locked(now)
            self._views.extend([now] * n)
            self._record_hour_locked(now, n)
            if self._last_view_at is None or now > self._last_view_at:
                self._last_view_at = now
        note_page_views(n, now_wall=time.time())

    def record_rate_limit(self, retry_after: float | None = None) -> float:
        dur = _safe_clamp_cooldown(retry_after, self.default_cooldown_seconds)
        with self._recovery_cond:
            return self._apply_throttle_locked(self._clock(), dur)

    def recovery_generation(self) -> int:
        with self._lock:
            return int(self._throttle_recovery_generation)

    def record_rate_limit_if_generation(
        self, expected_generation: int, retry_after: float | None = None
    ) -> tuple[bool, float]:
        dur = _safe_clamp_cooldown(retry_after, self.default_cooldown_seconds)
        with self._recovery_cond:
            now = self._clock()
            cd_rem = max(0.0, self._rate_limit_until - now)
            if self._throttle_recovery_generation != expected_generation or cd_rem > 0.0:
                return (False, cd_rem)
            return (True, self._apply_throttle_locked(now, dur))

    def consume_throttle_recovery(self) -> bool:
        with self._recovery_cond:
            if not self._throttle_recovery_pending or self._throttle_recovery_in_flight:
                return False
            self._throttle_recovery_pending = False
            self._throttle_recovery_generation += 1
            self._recovery_cond.notify_all()
            return True

    def rearm_throttle_recovery(self) -> None:
        with self._recovery_cond:
            self._throttle_recovery_pending = True
            self._throttle_recovery_generation += 1
            self._recovery_cond.notify_all()

    def clear_throttle_recovery(self) -> None:
        with self._recovery_cond:
            was_pending = self._throttle_recovery_pending
            self._throttle_recovery_pending = False
            if was_pending and not self._throttle_recovery_in_flight:
                self._throttle_recovery_generation += 1
                self._recovery_cond.notify_all()

    def wait_if_throttle_recovery_in_flight(self, *, wait_timeout: float | None = 15.0) -> str:
        return wait_limiter_recovery_in_flight(self, wait_timeout=wait_timeout)

    def begin_or_wait_throttle_recovery(self, *, wait_timeout: float | None = 15.0) -> tuple[str, int]:
        return begin_limiter_recovery_or_wait(self, wait_timeout=wait_timeout)

    def finish_throttle_recovery(self, token: int, *, recovered: bool, rearm: bool = False) -> None:
        finish_limiter_recovery(self, token, recovered=recovered, rearm=rearm)

    def _compute_target_gap(self, delay_range: tuple[float, float] | None, *, cautious: bool = False) -> float:
        low, high = delay_range if delay_range is not None else self.min_delay_range
        safe_low = _safe_bounded_float(low, 0.0, min_val=0.0, max_val=60.0)
        safe_high = _safe_bounded_float(high, 0.0, min_val=0.0, max_val=60.0)
        if safe_high <= 0.0:
            return 0.0
        if cautious:
            return max(safe_low, safe_high)
        return safe_low if safe_low >= safe_high else self._rng(safe_low, safe_high)

    def acquire(
        self,
        cost: int = 1,
        priority: str = "normal",
        *,
        delay_range: tuple[float, float] | None = None,
        max_wait: float | None = None,
        record: bool = True,
    ) -> float:
        n = _safe_clamped_int(cost, 1, min_val=1, max_val=10_000)
        safe_max_wait = None if max_wait is None else _safe_bounded_float(max_wait, 60.0, min_val=0.0, max_val=3600.0)
        waited_total = 0.0
        while True:
            with self._lock:
                now = self._clock()
                self._prune_locked(now)
                cd_rem = max(0.0, self._rate_limit_until - now)
                if cd_rem > 0.0:
                    err = RateLimitError(
                        f"SpaceInvasion rate-limit cooldown active ({cd_rem:.1f}s remaining; retry after {cd_rem:.1f}s).",
                        retry_after=cd_rem,
                        server_throttle=True,
                    )
                    err.recorded_limiter_id = id(self)
                    raise err
                in_cautious = self._cautious_overhead > 0 and now < self._cautious_until
                eff_cap = self._effective_cap(priority, now=now)
                wait_s = compute_acquire_wait_seconds(
                    self._views,
                    count=n,
                    eff_cap=eff_cap,
                    cautious_overhead=self._cautious_overhead,
                    cautious_until=self._cautious_until,
                    in_cautious=in_cautious,
                    window_seconds=self.window_seconds,
                    target_gap=self._compute_target_gap(delay_range, cautious=in_cautious),
                    last_view_at=self._last_view_at,
                    now=now,
                )
                if wait_s <= 0.0:
                    if record:
                        self._views.extend([now] * n)
                        self._record_hour_locked(now, n)
                        self._last_view_at = now
                        note_page_views(n, now_wall=time.time())
                    return waited_total
                if safe_max_wait is not None and (waited_total + wait_s) > safe_max_wait:
                    win_s = max(1, int(round(self.window_seconds)))
                    raise RateLimitError(
                        f"Page-view budget reached ({len(self._views)}/{eff_cap} in {win_s}s); retry after {wait_s:.1f}s.",
                        retry_after=wait_s,
                        server_throttle=False,
                    )
            self._sleeper(wait_s)
            waited_total += wait_s

    def stats(self) -> dict[str, object]:
        with self._lock:
            now = self._clock()
            self._prune_locked(now)
            cd_rem = max(0.0, self._rate_limit_until - now)
            return {
                "views_last_60s": len(self._views),
                "max_views_per_minute": self.max_views_per_minute,
                "reserved_interactive_views": self.reserved_interactive_views,
                "rate_limited": cd_rem > 0.0,
                "retry_after": round(cd_rem, 1),
                "rate_limit_hits": self._rate_limit_hits,
                "cautious_startup": now < self._cautious_until,
            }

    def reset(self) -> None:
        with self._recovery_cond:
            self._views.clear()
            self._hour_views.clear()
            self._hour_views_total, self._total_views = 0, 0
            self._last_view_at, self._rate_limit_until, self._rate_limit_hits = None, 0.0, 0
            self._cautious_until, self._cautious_overhead = 0.0, 0
            self._throttle_recovery_pending, self._throttle_recovery_in_flight = False, False
            self._throttle_recovery_token += 1
            self._throttle_recovery_generation += 1
            self._recovery_cond.notify_all()


_DEFAULT_PAGE_VIEW_LIMITER = PageViewLimiter()


def get_default_page_view_limiter() -> PageViewLimiter:
    return _DEFAULT_PAGE_VIEW_LIMITER


def reset_default_page_view_limiter() -> None:
    _DEFAULT_PAGE_VIEW_LIMITER.reset()


__all__ = [
    "DEFAULT_MAX_VIEWS_PER_MINUTE",
    "DEFAULT_MIN_NAV_DELAY",
    "DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS",
    "DEFAULT_RESERVED_INTERACTIVE_VIEWS",
    "PAGE_VIEW_HOUR_WINDOW_SECONDS",
    "PAGE_VIEW_WINDOW_SECONDS",
    "PageViewLimiter",
    "RateLimitError",
    "_parse_optional_float",
    "_safe_bounded_float",
    "_safe_clamp_cooldown",
    "_safe_clamped_int",
    "get_default_page_view_limiter",
    "is_server_rate_limit_html",
    "reset_default_page_view_limiter",
]
