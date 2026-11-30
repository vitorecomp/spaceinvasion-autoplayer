"""Pure normalization, percentile math, and serialization helpers for `runtime_stats`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import datetime as dt
import math

from backend.core.coercion import coerce_finite_float, coerce_int
from backend.runtime._lock_hold_context import normalize_lock_command

RUNTIME_STATS_META_KEY: str = "runtime_stats"
RUNTIME_STATS_EVENT_KIND: str = "runtime_stats_sample"
RUNTIME_STATS_FLUSH_INTERVAL_SECONDS: float = 60.0
RUNTIME_STATS_EVENT_INTERVAL_SECONDS: float = 600.0
RUNTIME_STATS_RETENTION_DAYS: int = 14
RUNTIME_STATS_MAX_SAMPLES_PER_BUCKET: int = 512

DRIVER_POOL_COUNTERS: tuple[str, ...] = (
    "attach",
    "reattach",
    "reuse",
    "invalidate",
    "fatal_drop",
    "ephemeral",
)
POOL_ATTR_MAP: tuple[tuple[str, str], ...] = (
    ("attach", "attach_count"),
    ("reattach", "reattach_count"),
    ("reuse", "reuse_count"),
    ("invalidate", "invalidate_count"),
    ("fatal_drop", "fatal_drop_count"),
    ("ephemeral", "ephemeral_count"),
)


def utc_day_key(now_wall: float) -> str:
    """Return the UTC `YYYY-MM-DD` key for `now_wall`."""
    return dt.datetime.fromtimestamp(float(now_wall), tz=dt.timezone.utc).strftime("%Y-%m-%d")


def parse_iso_day(key: object) -> dt.date | None:
    """Parse an ISO `YYYY-MM-DD` string into `datetime.date`, or `None` on invalid input."""
    if not isinstance(key, str):
        return None
    try:
        return dt.date.fromisoformat(key.strip()[:10])
    except ValueError:
        return None


def normalize_kind_key(kind: str | None) -> str:
    """Normalize a plan-build kind label for `plan_build` keys."""
    clean = normalize_lock_command(kind)
    return clean if clean != "unknown" else "heuristic"


def _percentile(sorted_vals: Sequence[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    pos = max(0.0, min(1.0, float(pct))) * (len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(sorted_vals[lo])
    frac = pos - lo
    return float(sorted_vals[lo] + frac * (sorted_vals[hi] - sorted_vals[lo]))


def compute_latency_percentiles(samples: Sequence[float]) -> tuple[float, float]:
    """Return `(median_s, p95_s)` over finite non-negative sample durations in seconds."""
    clean = sorted(max(0.0, float(v)) for v in samples if isinstance(v, (int, float)) and math.isfinite(float(v)))
    if not clean:
        return 0.0, 0.0
    return round(_percentile(clean, 0.50), 6), round(_percentile(clean, 0.95), 6)


def new_pool_counts() -> dict[str, int]:
    """Return zero-initialized driver pool counter dict."""
    return {k: 0 for k in DRIVER_POOL_COUNTERS}


def new_latency_entry() -> dict[str, object]:
    """Return a zero-initialized bounded latency accumulator entry."""
    return {
        "count": 0,
        "sum_s": 0.0,
        "median_s": 0.0,
        "p95_s": 0.0,
        "max_s": 0.0,
        "samples_s": [],
    }


def _safe_nonneg_samples(raw: object) -> list[float]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, bytearray)):
        return []
    out: list[float] = []
    for item in raw:
        val = coerce_finite_float(item, -1.0)
        if val >= 0.0 and math.isfinite(val):
            out.append(round(val, 6))
    if len(out) > RUNTIME_STATS_MAX_SAMPLES_PER_BUCKET:
        del out[:-RUNTIME_STATS_MAX_SAMPLES_PER_BUCKET]
    return out


def accumulate_latency(entry: dict[str, object], duration_s: float) -> None:
    """Record one latency observation into `entry`, recomputing `median_s`, `p95_s`, and `max_s`."""
    dur = max(0.0, coerce_finite_float(duration_s, 0.0))
    cnt = max(0, coerce_int(entry.get("count"), 0)) + 1
    tot = max(0.0, coerce_finite_float(entry.get("sum_s"), 0.0)) + dur
    mx = max(max(0.0, coerce_finite_float(entry.get("max_s"), 0.0)), dur)
    samples = entry.get("samples_s")
    if not isinstance(samples, list):
        samples = []
        entry["samples_s"] = samples
    samples.append(round(dur, 6))
    if len(samples) > RUNTIME_STATS_MAX_SAMPLES_PER_BUCKET:
        del samples[:-RUNTIME_STATS_MAX_SAMPLES_PER_BUCKET]
    med_s, p95_s = compute_latency_percentiles(samples)
    entry["count"] = cnt
    entry["sum_s"] = round(tot, 6)
    entry["median_s"] = med_s
    entry["p95_s"] = p95_s
    entry["max_s"] = round(mx, 6)


def merge_latency_entry(dst: dict[str, object], raw_src: object) -> None:
    """Merge persisted latency stats into `dst` safely across process restarts."""
    if not isinstance(raw_src, Mapping):
        return
    src_cnt = max(0, coerce_int(raw_src.get("count"), 0))
    if src_cnt <= 0:
        return
    src_sum = max(0.0, coerce_finite_float(raw_src.get("sum_s"), 0.0))
    src_max = max(0.0, coerce_finite_float(raw_src.get("max_s"), 0.0))
    src_med = max(0.0, coerce_finite_float(raw_src.get("median_s"), 0.0))
    src_p95 = max(0.0, coerce_finite_float(raw_src.get("p95_s"), 0.0))
    src_samples = _safe_nonneg_samples(raw_src.get("samples_s"))

    dst_cnt = max(0, coerce_int(dst.get("count"), 0))
    dst_sum = max(0.0, coerce_finite_float(dst.get("sum_s"), 0.0))
    dst_max = max(0.0, coerce_finite_float(dst.get("max_s"), 0.0))
    dst_samples = _safe_nonneg_samples(dst.get("samples_s"))
    merged_samples = (src_samples + dst_samples)[-RUNTIME_STATS_MAX_SAMPLES_PER_BUCKET:]

    dst["count"] = dst_cnt + src_cnt
    dst["sum_s"] = round(dst_sum + src_sum, 6)
    dst["max_s"] = round(max(dst_max, src_max), 6)
    dst["samples_s"] = merged_samples
    if merged_samples:
        med_s, p95_s = compute_latency_percentiles(merged_samples)
        dst["median_s"] = med_s
        dst["p95_s"] = p95_s
    elif dst_cnt == 0:
        dst["median_s"] = round(src_med, 6)
        dst["p95_s"] = round(src_p95, 6)


def serialize_latency_section(
    raw_sec: object,
    *,
    include_samples: bool,
    compact: bool = False,
) -> dict[str, dict[str, object]]:
    """Serialize one `{kind_or_cmd: latency_entry}` mapping."""
    if not isinstance(raw_sec, Mapping):
        return {}
    out: dict[str, dict[str, object]] = {}
    for k, entry in sorted(raw_sec.items()):
        if not isinstance(entry, Mapping):
            continue
        item: dict[str, object] = {
            "count": max(0, coerce_int(entry.get("count"), 0)),
            "median_s": round(max(0.0, coerce_finite_float(entry.get("median_s"), 0.0)), 6),
            "p95_s": round(max(0.0, coerce_finite_float(entry.get("p95_s"), 0.0)), 6),
            "max_s": round(max(0.0, coerce_finite_float(entry.get("max_s"), 0.0)), 6),
        }
        if not compact:
            item["sum_s"] = round(max(0.0, coerce_finite_float(entry.get("sum_s"), 0.0)), 6)
            if include_samples:
                item["samples_s"] = _safe_nonneg_samples(entry.get("samples_s"))
        out[str(k)] = item
    return out


__all__ = [
    "DRIVER_POOL_COUNTERS",
    "POOL_ATTR_MAP",
    "RUNTIME_STATS_EVENT_INTERVAL_SECONDS",
    "RUNTIME_STATS_EVENT_KIND",
    "RUNTIME_STATS_FLUSH_INTERVAL_SECONDS",
    "RUNTIME_STATS_MAX_SAMPLES_PER_BUCKET",
    "RUNTIME_STATS_META_KEY",
    "RUNTIME_STATS_RETENTION_DAYS",
    "accumulate_latency",
    "compute_latency_percentiles",
    "merge_latency_entry",
    "new_latency_entry",
    "new_pool_counts",
    "normalize_kind_key",
    "parse_iso_day",
    "serialize_latency_section",
    "utc_day_key",
]
