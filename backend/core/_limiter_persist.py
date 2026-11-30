"""Pure stdlib serialization, restoration, and cautious cold-start policy for ``PageViewLimiter``."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import math
import threading
import time
from typing import Protocol

from backend.core._limiter_coercion import (
    PAGE_VIEW_HOUR_WINDOW_SECONDS,
    decode_seeded_hour_buckets,
    parse_optional_float,
    safe_clamped_int,
    serialize_hour_view_buckets,
)

DEFAULT_LIMITER_STALE_SECONDS: float = 300.0
CAUTIOUS_WINDOW_FLOOR_SECONDS: float = 60.0
MAX_PERSISTED_VIEWS_60S: int = 1000


@dataclass(frozen=True)
class LimiterRestorePlan:
    """Decoded restoration outcome for `PageViewLimiter` across an `api_boot`."""

    status: str
    start_cautious: bool
    cautious_overhead: int
    views_60s_mono: tuple[float, ...]
    last_view_at_mono: float | None
    rate_limit_until_mono: float
    rate_limit_hits: int
    hour_views: tuple[tuple[float, int], ...]
    resume_ramp_until_mono: float = 0.0
    resume_ramp_max_per_min: int = 8
    resume_ramp_min_gap: float = 3.0


def compute_cautious_overhead(max_views_per_minute: int, reserved_interactive_views: int) -> int:
    """Return conservative background-view reservation for cautious cold/stale startups."""
    max_v = max(1, int(max_views_per_minute))
    reserved = min(max(0, int(reserved_interactive_views)), max(0, max_v - 1))
    normal_cap = max(1, max_v - reserved)
    if normal_cap >= 10:
        return min(normal_cap // 2, max(1, normal_cap - 8))
    if normal_cap >= 3:
        return max(1, normal_cap // 3)
    return 0


def serialize_limiter_payload(
    views_60s: Sequence[float],
    *,
    window_seconds: float,
    last_view_at: float | None,
    rate_limit_until: float,
    rate_limit_hits: int,
    hour_views: Sequence[tuple[float, int]],
    resume_ramp_until: float = 0.0,
    resume_ramp_max_per_min: int = 8,
    resume_ramp_min_gap: float = 3.0,
    now_mono: float,
    now_wall: float,
) -> dict[str, object]:
    """Serialize rolling 60s views, last-view pacing gap, rate cooldown, and 1h buckets to wall clock."""
    views_wall: list[float] = []
    for ts_mono in views_60s:
        age = max(0.0, float(now_mono) - float(ts_mono))
        if age < window_seconds and math.isfinite(age):
            views_wall.append(round(float(now_wall) - age, 3))
    if len(views_wall) > MAX_PERSISTED_VIEWS_60S:
        views_wall = views_wall[-MAX_PERSISTED_VIEWS_60S:]

    lv_wall = 0.0
    if last_view_at is not None and math.isfinite(last_view_at):
        lv_age = max(0.0, float(now_mono) - float(last_view_at))
        if lv_age <= PAGE_VIEW_HOUR_WINDOW_SECONDS:
            lv_wall = round(float(now_wall) - lv_age, 3)

    rl_until_wall = 0.0
    if math.isfinite(rate_limit_until) and rate_limit_until > now_mono:
        rl_rem = min(PAGE_VIEW_HOUR_WINDOW_SECONDS, float(rate_limit_until) - float(now_mono))
        if rl_rem > 0.0:
            rl_until_wall = round(float(now_wall) + rl_rem, 3)

    ramp_until_wall = 0.0
    if math.isfinite(resume_ramp_until) and resume_ramp_until > now_mono:
        ramp_rem = min(PAGE_VIEW_HOUR_WINDOW_SECONDS, float(resume_ramp_until) - float(now_mono))
        if ramp_rem > 0.0:
            ramp_until_wall = round(float(now_wall) + ramp_rem, 3)

    return {
        "saved_ts_wall": round(float(now_wall), 3),
        "views_60s_wall": views_wall,
        "last_view_at_wall": lv_wall,
        "rate_limit_until_wall": rl_until_wall,
        "rate_limit_hits": max(0, int(rate_limit_hits)),
        "hour_buckets": serialize_hour_view_buckets(hour_views, now_mono=now_mono, now_wall=now_wall),
        "resume_ramp_until_wall": ramp_until_wall,
        "resume_ramp_max_per_min": max(1, int(resume_ramp_max_per_min)),
        "resume_ramp_min_gap": max(0.0, float(resume_ramp_min_gap)),
    }


def _decode_views_60s_and_last_view(
    payload: Mapping[str, object],
    *,
    window_seconds: float,
    now_mono: float,
    now_wall: float,
) -> tuple[list[float], float | None]:
    views_mono: list[float] = []
    raw_views = payload.get("views_60s_wall")
    if isinstance(raw_views, Sequence) and not isinstance(raw_views, (str, bytes)):
        for raw_ts in raw_views:
            wv = parse_optional_float(raw_ts)
            if wv is not None and wv > 0.0 and -5.0 <= (v_age := float(now_wall) - wv) < window_seconds:
                views_mono.append(float(now_mono) - max(0.0, v_age))
    views_mono.sort()
    if len(views_mono) > MAX_PERSISTED_VIEWS_60S:
        views_mono = views_mono[-MAX_PERSISTED_VIEWS_60S:]
    lv_mono: float | None = None
    lv_wall = parse_optional_float(payload.get("last_view_at_wall")) or 0.0
    if lv_wall > 0.0 and -5.0 <= (lv_age := float(now_wall) - lv_wall) <= PAGE_VIEW_HOUR_WINDOW_SECONDS:
        lv_mono = float(now_mono) - max(0.0, lv_age)
    if lv_mono is None and views_mono:
        lv_mono = views_mono[-1]
    return views_mono, lv_mono


def _decode_resume_ramp_fields(
    payload: Mapping[str, object], *, now_wall: float, now_mono: float
) -> tuple[float, int, float]:
    ramp_until_wall = parse_optional_float(payload.get("resume_ramp_until_wall")) or 0.0
    ramp_rem = ramp_until_wall - float(now_wall) if ramp_until_wall > 0.0 else 0.0
    ramp_until_mono = (
        float(now_mono) + min(PAGE_VIEW_HOUR_WINDOW_SECONDS, ramp_rem)
        if ramp_rem > 0.0 and math.isfinite(ramp_rem)
        else 0.0
    )
    ramp_max = safe_clamped_int(payload.get("resume_ramp_max_per_min"), 8, min_val=1, max_val=100_000)
    raw_gap = parse_optional_float(payload.get("resume_ramp_min_gap"))
    ramp_gap = max(0.0, min(60.0, float(raw_gap))) if raw_gap is not None else 3.0
    return ramp_until_mono, ramp_max, ramp_gap


def decode_limiter_restore_plan(
    payload: Mapping[str, object] | None,
    *,
    window_seconds: float,
    max_views_per_minute: int,
    reserved_interactive_views: int,
    now_mono: float,
    now_wall: float,
    stale_after_seconds: float = DEFAULT_LIMITER_STALE_SECONDS,
) -> LimiterRestorePlan:
    """Decode persisted limiter state; missing or stale records return a cautious startup plan."""
    cautious_oh = compute_cautious_overhead(max_views_per_minute, reserved_interactive_views)
    if not isinstance(payload, Mapping) or not payload:
        return LimiterRestorePlan(
            status="cautious_missing",
            start_cautious=True,
            cautious_overhead=cautious_oh,
            views_60s_mono=(),
            last_view_at_mono=float(now_mono),
            rate_limit_until_mono=0.0,
            rate_limit_hits=0,
            hour_views=(),
        )

    rl_until_wall = parse_optional_float(payload.get("rate_limit_until_wall")) or 0.0
    rl_rem = rl_until_wall - float(now_wall) if rl_until_wall > 0.0 else 0.0
    rl_until_mono = (
        float(now_mono) + min(PAGE_VIEW_HOUR_WINDOW_SECONDS, rl_rem) if rl_rem > 0.0 and math.isfinite(rl_rem) else 0.0
    )
    rl_hits = safe_clamped_int(payload.get("rate_limit_hits"), 0, min_val=0, max_val=1_000_000)
    ramp_until_mono, ramp_max, ramp_gap = _decode_resume_ramp_fields(payload, now_wall=now_wall, now_mono=now_mono)

    raw_buckets = payload.get("hour_buckets")
    hour_views: list[tuple[float, int]] = []
    if isinstance(raw_buckets, Sequence) and not isinstance(raw_buckets, (str, bytes)):
        clean_pairs = [list(p) for p in raw_buckets if isinstance(p, Sequence) and not isinstance(p, (str, bytes))]
        hour_views = decode_seeded_hour_buckets(clean_pairs, now_mono=now_mono, now_wall=now_wall)

    saved_ts = parse_optional_float(payload.get("saved_ts_wall"))
    if saved_ts is None or saved_ts <= 0.0:
        return LimiterRestorePlan(
            status="cautious_missing",
            start_cautious=True,
            cautious_overhead=cautious_oh,
            views_60s_mono=(),
            last_view_at_mono=float(now_mono),
            rate_limit_until_mono=rl_until_mono,
            rate_limit_hits=rl_hits,
            hour_views=tuple(hour_views),
        )

    age_since_save = float(now_wall) - saved_ts
    max_stale = max(1.0, float(stale_after_seconds))
    if age_since_save < -5.0 or age_since_save > max_stale:
        return LimiterRestorePlan(
            status="cautious_stale",
            start_cautious=True,
            cautious_overhead=cautious_oh,
            views_60s_mono=(),
            last_view_at_mono=float(now_mono),
            rate_limit_until_mono=rl_until_mono,
            rate_limit_hits=rl_hits,
            hour_views=tuple(hour_views),
            resume_ramp_until_mono=ramp_until_mono,
            resume_ramp_max_per_min=ramp_max,
            resume_ramp_min_gap=ramp_gap,
        )

    views_mono, lv_mono = _decode_views_60s_and_last_view(
        payload, window_seconds=window_seconds, now_mono=now_mono, now_wall=now_wall
    )

    return LimiterRestorePlan(
        status="restored",
        start_cautious=False,
        cautious_overhead=0,
        views_60s_mono=tuple(views_mono),
        last_view_at_mono=lv_mono,
        rate_limit_until_mono=rl_until_mono,
        rate_limit_hits=rl_hits,
        hour_views=tuple(hour_views),
        resume_ramp_until_mono=ramp_until_mono,
        resume_ramp_max_per_min=ramp_max,
        resume_ramp_min_gap=ramp_gap,
    )


class _LimiterStateHost(Protocol):
    _lock: threading.Lock
    _recovery_cond: threading.Condition
    _clock: Callable[[], float]
    _views: deque[float]
    _hour_views: deque[tuple[float, int]]
    _hour_views_total: int
    _last_view_at: float | None
    _rate_limit_until: float
    _rate_limit_hits: int
    _throttle_recovery_pending: bool
    _cautious_until: float
    _cautious_overhead: int
    _resume_ramp_until: float
    _resume_ramp_max_per_min: int
    _resume_ramp_min_gap: float
    window_seconds: float
    max_views_per_minute: int
    reserved_interactive_views: int

    def _prune_locked(self, now: float) -> None: ...


def compute_acquire_wait_seconds(
    views: Sequence[float],
    *,
    count: int,
    eff_cap: int,
    cautious_overhead: int,
    cautious_until: float,
    in_cautious: bool,
    window_seconds: float,
    target_gap: float,
    last_view_at: float | None,
    now: float,
) -> float:
    """Return pacing + window/cautious wait duration before allowing `count` page views."""
    budget_wait = 0.0
    if len(views) + count > eff_cap:
        cautious_rem = (cautious_until - now) if in_cautious else 0.0
        if views:
            expire_idx = min(len(views) - 1, (len(views) + count) - eff_cap - 1)
            exp_wait = max(0.0, (views[expire_idx] + window_seconds) - now)
            budget_wait = (
                max(exp_wait, cautious_rem)
                if len(views) + count > (eff_cap + cautious_overhead)
                else min(exp_wait, cautious_rem or exp_wait)
            )
        elif cautious_rem > 0.0:
            budget_wait = cautious_rem
    gap_wait = max(0.0, target_gap - (now - last_view_at)) if last_view_at is not None else 0.0
    return max(budget_wait, gap_wait)


def export_limiter_runtime_state(limiter: _LimiterStateHost, *, now_wall: float | None = None) -> dict[str, object]:
    """Thread-safe snapshot export from a `PageViewLimiter`-compatible instance."""
    wall = time.time() if now_wall is None else float(now_wall)
    with limiter._lock:
        now = limiter._clock()
        limiter._prune_locked(now)
        return serialize_limiter_payload(
            tuple(limiter._views),
            window_seconds=limiter.window_seconds,
            last_view_at=limiter._last_view_at,
            rate_limit_until=limiter._rate_limit_until,
            rate_limit_hits=limiter._rate_limit_hits,
            hour_views=tuple(limiter._hour_views),
            resume_ramp_until=limiter._resume_ramp_until,
            resume_ramp_max_per_min=limiter._resume_ramp_max_per_min,
            resume_ramp_min_gap=limiter._resume_ramp_min_gap,
            now_mono=now,
            now_wall=wall,
        )


def restore_limiter_runtime_state(
    limiter: _LimiterStateHost,
    payload: Mapping[str, object] | None,
    *,
    now_wall: float | None = None,
    stale_after_seconds: float = DEFAULT_LIMITER_STALE_SECONDS,
    seed_cautious_if_stale: bool = True,
) -> str:
    """Thread-safe restoration or cautious startup initialization on `PageViewLimiter`."""
    wall = time.time() if now_wall is None else float(now_wall)
    with limiter._recovery_cond:
        now = limiter._clock()
        limiter._prune_locked(now)
        plan = decode_limiter_restore_plan(
            payload,
            window_seconds=limiter.window_seconds,
            max_views_per_minute=limiter.max_views_per_minute,
            reserved_interactive_views=limiter.reserved_interactive_views,
            now_mono=now,
            now_wall=wall,
            stale_after_seconds=stale_after_seconds,
        )
        if plan.rate_limit_until_mono > now:
            limiter._rate_limit_until = max(limiter._rate_limit_until, plan.rate_limit_until_mono)
            limiter._rate_limit_hits = max(limiter._rate_limit_hits, plan.rate_limit_hits)
            limiter._throttle_recovery_pending = True
        if plan.resume_ramp_until_mono > now:
            limiter._resume_ramp_until = max(limiter._resume_ramp_until, plan.resume_ramp_until_mono)
            limiter._resume_ramp_max_per_min = plan.resume_ramp_max_per_min
            limiter._resume_ramp_min_gap = plan.resume_ramp_min_gap
        if limiter._views or limiter._last_view_at is not None:
            return "already_active"
        limiter._rate_limit_hits = max(limiter._rate_limit_hits, plan.rate_limit_hits)
        if plan.hour_views and not limiter._hour_views:
            limiter._hour_views = deque(plan.hour_views)
            limiter._hour_views_total = sum(cnt for _, cnt in plan.hour_views)
        if plan.views_60s_mono:
            limiter._views = deque(plan.views_60s_mono)
        if plan.last_view_at_mono is not None:
            limiter._last_view_at = plan.last_view_at_mono
        if plan.start_cautious and seed_cautious_if_stale:
            limiter._cautious_until = now + limiter.window_seconds
            limiter._cautious_overhead = compute_cautious_overhead(
                limiter.max_views_per_minute, limiter.reserved_interactive_views
            )
        else:
            limiter._cautious_until, limiter._cautious_overhead = 0.0, 0
        return plan.status


__all__ = [
    "CAUTIOUS_WINDOW_FLOOR_SECONDS",
    "DEFAULT_LIMITER_STALE_SECONDS",
    "MAX_PERSISTED_VIEWS_60S",
    "LimiterRestorePlan",
    "compute_acquire_wait_seconds",
    "compute_cautious_overhead",
    "decode_limiter_restore_plan",
    "export_limiter_runtime_state",
    "restore_limiter_runtime_state",
    "serialize_limiter_payload",
]
