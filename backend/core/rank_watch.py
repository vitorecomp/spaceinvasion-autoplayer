"""Pure UTC daily toplist watch calculations, watched rank selection, and pass-date ETAs (DB-free)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
import math
import time

from backend.core.coercion import (
    INT64_MAX,
    MAX_JSON_SAFE_INT,
    cap_json_int,
    coerce_optional_finite_float,
    coerce_optional_int,
)
from backend.core.model import GameState
from backend.core.redaction import redact_text

BENCHMARK_WATCH_RANKS: tuple[int, ...] = (1, 10, 50, 100)
AHEAD_WATCH_COUNT: int = 10
MAX_PASS_HORIZON_DAYS: float = 36_500.0
MAX_GAIN_WINDOW_DAYS: int = 14
MIN_OWN_PACE_SECONDS: float = 180.0
MIN_RANK_GAIN_SPAN_SECONDS: float = 6.0 * 3_600.0
PASS_DATE_NEVER_AT_THIS_PACE: str = "never at this pace"
PASS_DATE_ALREADY_AHEAD: str = "passed"
RANK_WATCH_PAGE_PURPOSE: str = "rank_watch"
MAX_TOPLIST_READ_PAGE_VIEWS: int = 4
ALLOWED_TOPLIST_POINT_TYPES: tuple[str, ...] = ("1", "2", "3", "4", "6")
TOPLIST_POINT_TYPES: dict[str, str] = {
    "1": "Total",
    "2": "Spaceship/Defence",
    "3": "Building",
    "4": "Research",
    "6": "Spice",
}


@dataclass(frozen=True)
class ToplistSample:
    """Normalized daily observation of one rank slot on ``internalToplist``."""

    ts: float
    day_utc: str
    rank: int
    name: str
    alliance: str
    points: int


def utc_day_key(ts: float | None = None) -> str:
    """Return canonical UTC calendar date ``YYYY-MM-DD`` for UNIX epoch ``ts``."""
    eff = time.time() if ts is None else float(ts)
    if not math.isfinite(eff) or eff <= 0.0:
        eff = time.time()
    return datetime.fromtimestamp(eff, tz=timezone.utc).strftime("%Y-%m-%d")


def _coerce_sample(raw: object) -> ToplistSample | None:
    if isinstance(raw, ToplistSample):
        if raw.rank <= 0 or raw.points < 0 or not raw.day_utc or not math.isfinite(raw.ts):
            return None
        return raw
    if not isinstance(raw, Mapping):
        return None
    ts_val = coerce_optional_finite_float(raw.get("ts"))
    rk_val = coerce_optional_int(raw.get("rank"), None)
    pts_val = coerce_optional_int(raw.get("points"), None)
    if ts_val is None or ts_val <= 0.0 or rk_val is None or rk_val <= 0 or pts_val is None or pts_val < 0:
        return None
    day_raw = str(raw.get("day_utc") or "").strip()
    day_utc = day_raw if len(day_raw) == 10 else utc_day_key(ts_val)
    return ToplistSample(
        ts=float(ts_val),
        day_utc=day_utc,
        rank=int(rk_val),
        name=redact_text(str(raw.get("name") or "").strip()),
        alliance=redact_text(str(raw.get("alliance") or "").strip()),
        points=cap_json_int(int(pts_val), limit=INT64_MAX),
    )


def _safe_float_pts(raw: object) -> float | None:
    return coerce_optional_finite_float(raw, overflow_cap=float(MAX_JSON_SAFE_INT))


def _extract_server_points_from_history(
    rank_samples: Sequence[Mapping[str, object]] | None,
) -> tuple[list[tuple[float, float]], int | None, int | None]:
    srv_pts_series: list[tuple[float, float]] = []
    est_series: list[tuple[float, float]] = []
    latest_srv_pts: int | None = None
    latest_srv_rank: int | None = None
    for row in rank_samples or ():
        if not isinstance(row, Mapping):
            continue
        ts_val = coerce_optional_finite_float(row.get("ts"))
        if ts_val is None or ts_val <= 0.0:
            continue
        sp = coerce_optional_int(row.get("server_points"), None)
        sr = coerce_optional_int(row.get("server_rank"), None)
        ep = coerce_optional_finite_float(row.get("estimated_points"), overflow_cap=float(MAX_JSON_SAFE_INT))
        if sp is not None and sp >= 0:
            sp_cap = cap_json_int(sp, limit=MAX_JSON_SAFE_INT)
            sp_f = _safe_float_pts(sp_cap)
            if sp_f is not None:
                srv_pts_series.append((float(ts_val), sp_f))
            latest_srv_pts = sp_cap
        if sr is not None and sr > 0:
            latest_srv_rank = cap_json_int(sr, limit=MAX_JSON_SAFE_INT)
        if ep is not None and ep >= 0.0:
            est_series.append((float(ts_val), float(ep)))
    series = srv_pts_series if len(srv_pts_series) >= 2 else (est_series if not srv_pts_series else srv_pts_series)
    return sorted(series, key=lambda item: item[0]), latest_srv_pts, latest_srv_rank


def compute_our_daily_gain(
    rank_samples: Sequence[Mapping[str, object]] | None,
) -> float | None:
    """Measure our own daily point gain (`pts/day`) across observed rank snapshots."""
    series, _, _ = _extract_server_points_from_history(rank_samples)
    if len(series) < 2:
        return None
    t0, p0 = series[0]
    t1, p1 = series[-1]
    dt_sec = t1 - t0
    if not math.isfinite(dt_sec) or dt_sec < MIN_OWN_PACE_SECONDS:
        return None
    rate_day = (p1 - p0) / (dt_sec / 86_400.0)
    if not math.isfinite(rate_day):
        return None
    return round(rate_day, 1)


def _rank_daily_gain(series: Sequence[ToplistSample]) -> float | None:
    if len(series) < 2:
        return None
    ordered = sorted(series, key=lambda s: (s.day_utc, s.ts))
    latest_day = date.fromisoformat(ordered[-1].day_utc)
    windowed = [s for s in ordered if (latest_day - date.fromisoformat(s.day_utc)).days <= MAX_GAIN_WINDOW_DAYS]
    if len(windowed) < 2:
        windowed = list(ordered[-2:])
    first, last = windowed[0], windowed[-1]
    dt_sec = last.ts - first.ts
    if not math.isfinite(dt_sec):
        return None
    if dt_sec > 0.0:
        if dt_sec < MIN_RANK_GAIN_SPAN_SECONDS:
            return None
        dt_days = dt_sec / 86_400.0
    else:
        day_span = (date.fromisoformat(last.day_utc) - date.fromisoformat(first.day_utc)).days
        if day_span <= 0:
            return None
        dt_days = float(day_span)
    rate_day = float(last.points - first.points) / dt_days
    return round(rate_day, 1) if math.isfinite(rate_day) else None


def _compute_pass_eta(
    *,
    our_points: int | None,
    our_gain_per_day: float | None,
    their_points: int,
    their_gain_per_day: float | None,
    ref_ts: float,
) -> tuple[str | None, float | None]:
    if our_points is not None and our_points >= their_points:
        return PASS_DATE_ALREADY_AHEAD, 0.0
    if their_gain_per_day is None or our_gain_per_day is None:
        return None, None
    if their_gain_per_day >= our_gain_per_day:
        return PASS_DATE_NEVER_AT_THIS_PACE, None
    if our_points is None:
        return None, None
    net_gain = our_gain_per_day - their_gain_per_day
    gap = float(their_points - our_points)
    days = gap / net_gain
    if not math.isfinite(days) or days <= 0.0 or days > MAX_PASS_HORIZON_DAYS:
        return PASS_DATE_NEVER_AT_THIS_PACE, None
    pass_ts = ref_ts + days * 86_400.0
    try:
        pass_date = datetime.fromtimestamp(pass_ts, tz=timezone.utc).date().isoformat()
    except (OverflowError, OSError, ValueError):
        return PASS_DATE_NEVER_AT_THIS_PACE, None
    return pass_date, round(days, 2)


def _select_watched_ranks(
    latest_ranks: Sequence[int],
    our_rank: int | None,
) -> tuple[list[int], list[int], dict[int, str]]:
    latest_set = set(latest_ranks)
    bench = [rk for rk in BENCHMARK_WATCH_RANKS if rk in latest_set]
    ahead: list[int] = []
    if our_rank is not None and our_rank > 1:
        above = sorted(rk for rk in latest_ranks if rk < our_rank)
        ahead = above[-AHEAD_WATCH_COUNT:]
    groups: dict[int, str] = {}
    for rk in bench:
        groups[rk] = "benchmark"
    for rk in ahead:
        groups[rk] = "both" if rk in groups else "ahead"
    return bench, ahead, groups


def _resolve_reference_ts(
    *,
    state: GameState | None,
    latest_toplist_ts: float | None,
    now_ts: float | None,
) -> float:
    if state is not None:
        st_ts = coerce_optional_finite_float(state.timestamp)
        if st_ts is not None and st_ts > 0.0:
            if latest_toplist_ts is None or abs(st_ts - latest_toplist_ts) <= 14.0 * 86_400.0:
                return float(st_ts)
    if now_ts is not None and math.isfinite(now_ts) and now_ts > 0.0:
        if latest_toplist_ts is None or abs(now_ts - latest_toplist_ts) <= 14.0 * 86_400.0:
            return float(now_ts)
    return float(latest_toplist_ts) if latest_toplist_ts is not None else time.time()


def _build_target_entry(
    rk: int,
    *,
    group_label: str,
    series: Sequence[ToplistSample],
    our_points: int | None,
    our_gain_per_day: float | None,
    ref_ts: float,
) -> dict[str, object]:
    latest_s = series[-1]
    their_gain = _rank_daily_gain(series)
    pass_date, days_to_pass = _compute_pass_eta(
        our_points=our_points,
        our_gain_per_day=our_gain_per_day,
        their_points=latest_s.points,
        their_gain_per_day=their_gain,
        ref_ts=ref_ts,
    )
    return {
        "rank": int(rk),
        "group": group_label,
        "name": latest_s.name,
        "alliance": latest_s.alliance,
        "points": int(latest_s.points),
        "gain_per_day": their_gain,
        "pass_date": pass_date,
        "days_to_pass": days_to_pass,
        "days_observed": len(series),
        "latest_day_utc": latest_s.day_utc,
    }


def compute_rank_watch_payload(
    state: GameState | None,
    rank_samples: Sequence[Mapping[str, object]] | None = None,
    toplist_rows: Sequence[Mapping[str, object] | ToplistSample] | None = None,
    *,
    now_ts: float | None = None,
    sync_status: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Compute watched benchmark & ahead ranks with daily gain and pass-date ETAs."""
    _, hist_srv_pts, hist_srv_rank = _extract_server_points_from_history(rank_samples)
    raw_rank = coerce_optional_int(state.account_rank, None) if state is not None else None
    raw_pts = coerce_optional_int(state.account_points, None) if state is not None else None
    state_rank = cap_json_int(raw_rank, limit=MAX_JSON_SAFE_INT) if (raw_rank is not None and raw_rank > 0) else None
    state_pts = cap_json_int(raw_pts, limit=MAX_JSON_SAFE_INT) if (raw_pts is not None and raw_pts >= 0) else None
    our_rank = state_rank if state_rank is not None else hist_srv_rank
    our_points = state_pts if state_pts is not None else hist_srv_pts
    our_gain_per_day = compute_our_daily_gain(rank_samples)

    per_rank_day: dict[int, dict[str, ToplistSample]] = {}
    all_days: set[str] = set()
    latest_ts: float | None = None
    for raw in toplist_rows or ():
        sample = _coerce_sample(raw)
        if sample is None:
            continue
        all_days.add(sample.day_utc)
        if latest_ts is None or sample.ts > latest_ts:
            latest_ts = sample.ts
        by_day = per_rank_day.setdefault(sample.rank, {})
        prev = by_day.get(sample.day_utc)
        if prev is None or sample.ts >= prev.ts:
            by_day[sample.day_utc] = sample

    if not all_days:
        return {
            "our_rank": our_rank,
            "our_points": our_points,
            "our_gain_per_day": our_gain_per_day,
            "observed_days": 0,
            "latest_day_utc": None,
            "latest_ts": None,
            "benchmarks": [],
            "ahead": [],
            "targets": [],
            "sync_status": dict(sync_status) if isinstance(sync_status, Mapping) else {},
        }

    latest_day_utc = max(all_days)
    observed_ranks = sorted(per_rank_day)
    bench_ranks, ahead_ranks, groups = _select_watched_ranks(observed_ranks, our_rank)
    ref_ts = _resolve_reference_ts(state=state, latest_toplist_ts=latest_ts, now_ts=now_ts)

    row_by_rank: dict[int, dict[str, object]] = {}
    for rk in sorted(set(bench_ranks) | set(ahead_ranks)):
        by_day = per_rank_day[rk]
        series = [by_day[d] for d in sorted(by_day)]
        row_by_rank[rk] = _build_target_entry(
            rk,
            group_label=groups[rk],
            series=series,
            our_points=our_points,
            our_gain_per_day=our_gain_per_day,
            ref_ts=ref_ts,
        )

    benchmarks = [{**row_by_rank[rk], "group": "benchmark"} for rk in bench_ranks]
    ahead = [{**row_by_rank[rk], "group": "ahead"} for rk in ahead_ranks]
    targets = [row_by_rank[rk] for rk in sorted(row_by_rank)]
    return {
        "our_rank": our_rank,
        "our_points": our_points,
        "our_gain_per_day": our_gain_per_day,
        "observed_days": len(all_days),
        "latest_day_utc": latest_day_utc,
        "latest_ts": round(latest_ts, 3) if latest_ts is not None else None,
        "benchmarks": benchmarks,
        "ahead": ahead,
        "targets": targets,
        "sync_status": dict(sync_status) if isinstance(sync_status, Mapping) else {},
    }


__all__ = [
    "AHEAD_WATCH_COUNT",
    "ALLOWED_TOPLIST_POINT_TYPES",
    "BENCHMARK_WATCH_RANKS",
    "MAX_GAIN_WINDOW_DAYS",
    "MAX_PASS_HORIZON_DAYS",
    "MAX_TOPLIST_READ_PAGE_VIEWS",
    "MIN_OWN_PACE_SECONDS",
    "MIN_RANK_GAIN_SPAN_SECONDS",
    "PASS_DATE_ALREADY_AHEAD",
    "PASS_DATE_NEVER_AT_THIS_PACE",
    "RANK_WATCH_PAGE_PURPOSE",
    "TOPLIST_POINT_TYPES",
    "ToplistSample",
    "compute_our_daily_gain",
    "compute_rank_watch_payload",
    "utc_day_key",
]
