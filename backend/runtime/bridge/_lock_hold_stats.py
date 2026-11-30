"""Bounded per-UTC-day histogram accumulator and serialization helpers for browser-lock holds."""

from __future__ import annotations

from collections.abc import Mapping
import datetime as dt
import math
import threading
import time

from backend.core.coercion import coerce_finite_float, coerce_int
from backend.runtime.bridge._helpers import bounded_api_str

LOCK_HOLD_LONG_EVENT: str = "lock_hold_long"
LOCK_HOLD_LONG_THRESHOLD_SECONDS: float = 30.0
LOCK_HOLD_STATS_META_KEY: str = "lock_hold_stats"
LOCK_HOLD_STATS_RETENTION_DAYS: int = 14
LOCK_HOLD_STATS_FLUSH_INTERVAL_SECONDS: float = 60.0
LOCK_HOLD_BUCKETS: tuple[str, ...] = ("<5", "5-15", "15-30", "30-45", "45-60", ">60")


def lock_hold_bucket_for_seconds(seconds: float) -> str:
    """Map a non-negative duration in seconds into one of the six fixed histogram buckets."""
    val = float(seconds)
    if not math.isfinite(val) or val < 5.0:
        return "<5"
    if val < 15.0:
        return "5-15"
    if val < 30.0:
        return "15-30"
    if val < 45.0:
        return "30-45"
    if val < 60.0:
        return "45-60"
    return ">60"


def normalize_lock_command(command: str | None) -> str:
    """Normalize a command name for `lock_hold_stats` keys."""
    clean = bounded_api_str(command or "", default="").strip()
    return clean or "unknown"


def normalize_lock_priority(priority: str | None) -> str:
    """Normalize command priority labels (`P0`..`P3` or `normal`)."""
    clean = bounded_api_str(priority or "normal", default="normal").strip()
    if not clean:
        return "normal"
    if clean.upper() in ("P0", "P1", "P2", "P3"):
        return clean.upper()
    return clean.lower()


def _utc_day_key(now_wall: float) -> str:
    eff = now_wall if math.isfinite(now_wall) and now_wall > 0.0 else time.time()
    return dt.datetime.fromtimestamp(eff, dt.timezone.utc).strftime("%Y-%m-%d")


def _new_counter_entry() -> dict[str, object]:
    return {
        "count": 0,
        "sum": 0.0,
        "max": 0.0,
        "buckets": {b: 0 for b in LOCK_HOLD_BUCKETS},
    }


def _accumulate_entry(entry: dict[str, object], duration_s: float) -> None:
    dur = max(0.0, float(duration_s)) if math.isfinite(float(duration_s)) else 0.0
    cur_count = coerce_int(entry.get("count"), 0)
    cur_sum = coerce_finite_float(entry.get("sum"), 0.0) or 0.0
    cur_max = coerce_finite_float(entry.get("max"), 0.0) or 0.0
    buckets_obj = entry.get("buckets")
    buckets: dict[str, int] = (
        {b: max(0, coerce_int(buckets_obj.get(b), 0)) for b in LOCK_HOLD_BUCKETS}
        if isinstance(buckets_obj, Mapping)
        else {b: 0 for b in LOCK_HOLD_BUCKETS}
    )
    bucket = lock_hold_bucket_for_seconds(dur)
    buckets[bucket] = buckets.get(bucket, 0) + 1
    entry["count"] = cur_count + 1
    entry["sum"] = cur_sum + dur
    entry["max"] = max(cur_max, dur)
    entry["buckets"] = buckets


def _merge_entry(dst: dict[str, object], src: Mapping[str, object]) -> None:
    src_cnt = max(0, coerce_int(src.get("count"), 0))
    src_sum = max(0.0, coerce_finite_float(src.get("sum"), 0.0) or 0.0)
    src_max = max(0.0, coerce_finite_float(src.get("max"), 0.0) or 0.0)
    src_b = src.get("buckets")
    dst_b = dst.get("buckets")
    merged_b: dict[str, int] = {}
    for b in LOCK_HOLD_BUCKETS:
        d_val = max(0, coerce_int(dst_b.get(b), 0)) if isinstance(dst_b, Mapping) else 0
        s_val = max(0, coerce_int(src_b.get(b), 0)) if isinstance(src_b, Mapping) else 0
        merged_b[b] = d_val + s_val
    dst["count"] = max(0, coerce_int(dst.get("count"), 0)) + src_cnt
    dst["sum"] = (coerce_finite_float(dst.get("sum"), 0.0) or 0.0) + src_sum
    dst["max"] = max(coerce_finite_float(dst.get("max"), 0.0) or 0.0, src_max)
    dst["buckets"] = merged_b


def _serialize_entry(entry: Mapping[str, object]) -> dict[str, object]:
    raw_b = entry.get("buckets")
    buckets = {b: max(0, coerce_int(raw_b.get(b), 0)) if isinstance(raw_b, Mapping) else 0 for b in LOCK_HOLD_BUCKETS}
    return {
        "count": max(0, coerce_int(entry.get("count"), 0)),
        "sum": round(max(0.0, coerce_finite_float(entry.get("sum"), 0.0) or 0.0), 3),
        "max": round(max(0.0, coerce_finite_float(entry.get("max"), 0.0) or 0.0), 3),
        "buckets": buckets,
    }


def _parse_iso_day(key: object) -> dt.date | None:
    if not isinstance(key, str) or len(key) != 10:
        return None
    try:
        return dt.date.fromisoformat(key)
    except ValueError:
        return None


class LockHoldTracker:
    """Thread-safe bounded per-UTC-day histogram accumulator for browser-lock holds and P0 waits."""

    def __init__(self) -> None:
        self._mu = threading.Lock()
        self._days: dict[str, dict[str, dict[str, dict[str, object]]]] = {}
        self._dirty: bool = False
        self._last_flush_wall: float | None = None

    def _ensure_day_locked(self, day_key: str) -> dict[str, dict[str, dict[str, object]]]:
        day_obj = self._days.get(day_key)
        if day_obj is None:
            day_obj = {"commands": {}, "p0_waits": {}}
            self._days[day_key] = day_obj
        return day_obj

    def _prune_days_locked(self, now_wall: float) -> None:
        if not self._days:
            return
        eff = now_wall if math.isfinite(now_wall) and now_wall > 0.0 else time.time()
        utc_today = dt.datetime.fromtimestamp(eff, dt.timezone.utc).date()
        cutoff_date = utc_today - dt.timedelta(days=LOCK_HOLD_STATS_RETENTION_DAYS - 1)
        valid_keys: list[str] = []
        for k in list(self._days):
            parsed = _parse_iso_day(k)
            if parsed is None or parsed < cutoff_date:
                self._days.pop(k, None)
            else:
                valid_keys.append(k)
        if len(valid_keys) > LOCK_HOLD_STATS_RETENTION_DAYS:
            valid_keys.sort()
            for drop_key in valid_keys[:-LOCK_HOLD_STATS_RETENTION_DAYS]:
                self._days.pop(drop_key, None)

    def _export_payload_locked(self) -> dict[str, object]:
        days_out: dict[str, object] = {}
        for day_key in sorted(self._days):
            day_obj = self._days[day_key]
            cmds_out = {cmd: _serialize_entry(entry) for cmd, entry in sorted(day_obj["commands"].items())}
            p0_out = {cmd: _serialize_entry(entry) for cmd, entry in sorted(day_obj["p0_waits"].items())}
            days_out[day_key] = {"commands": cmds_out, "p0_waits": p0_out}
        return {"version": 1, "days": days_out}

    def hydrate_from_meta(self, raw: object, *, now_wall: float | None = None) -> None:
        """Merge persisted `meta['lock_hold_stats']` into in-memory counters across restarts."""
        if not isinstance(raw, Mapping):
            return
        raw_days = raw.get("days")
        if not isinstance(raw_days, Mapping):
            return
        eff_now = float(now_wall) if now_wall is not None else time.time()
        with self._mu:
            for raw_day, raw_day_obj in raw_days.items():
                if _parse_iso_day(raw_day) is None or not isinstance(raw_day_obj, Mapping):
                    continue
                dst_day = self._ensure_day_locked(str(raw_day))
                for section in ("commands", "p0_waits"):
                    raw_sec = raw_day_obj.get(section)
                    if not isinstance(raw_sec, Mapping):
                        continue
                    dst_sec = dst_day[section]
                    for raw_cmd, raw_entry in raw_sec.items():
                        if not isinstance(raw_entry, Mapping):
                            continue
                        cmd = normalize_lock_command(str(raw_cmd))
                        dst_entry = dst_sec.setdefault(cmd, _new_counter_entry())
                        _merge_entry(dst_entry, raw_entry)
            self._prune_days_locked(eff_now)

    def record_hold(
        self,
        *,
        command: str,
        priority: str,
        held_s: float,
        wait_s: float,
        now_wall: float,
    ) -> dict[str, object] | None:
        """Record one lock hold and return a debounced snapshot when a PostgreSQL flush is due."""
        cmd = normalize_lock_command(command)
        prio = normalize_lock_priority(priority)
        eff_wall = float(now_wall) if math.isfinite(float(now_wall)) else time.time()
        day_key = _utc_day_key(eff_wall)
        with self._mu:
            day_obj = self._ensure_day_locked(day_key)
            cmd_entry = day_obj["commands"].setdefault(cmd, _new_counter_entry())
            _accumulate_entry(cmd_entry, held_s)
            if prio == "P0":
                wait_entry = day_obj["p0_waits"].setdefault(cmd, _new_counter_entry())
                _accumulate_entry(wait_entry, wait_s)
            self._prune_days_locked(eff_wall)
            self._dirty = True
            should_flush = (
                self._last_flush_wall is None
                or (eff_wall - self._last_flush_wall) >= LOCK_HOLD_STATS_FLUSH_INTERVAL_SECONDS
            )
            if not should_flush:
                return None
            self._last_flush_wall = eff_wall
            self._dirty = False
            return self._export_payload_locked()

    def take_flush_snapshot(self, *, now_wall: float, force: bool = False) -> dict[str, object] | None:
        """Return a pruned payload ready to save when dirty and permitted by debounce or `force`."""
        eff_wall = float(now_wall) if math.isfinite(float(now_wall)) else time.time()
        with self._mu:
            if not self._dirty:
                return None
            if (
                not force
                and self._last_flush_wall is not None
                and (eff_wall - self._last_flush_wall) < LOCK_HOLD_STATS_FLUSH_INTERVAL_SECONDS
            ):
                return None
            self._prune_days_locked(eff_wall)
            self._last_flush_wall = eff_wall
            self._dirty = False
            return self._export_payload_locked()

    def mark_flush_failed(self) -> None:
        """Keep `dirty` set after a transient DB write failure while honoring the 60s throttle."""
        with self._mu:
            self._dirty = True

    def snapshot(self, *, now_wall: float | None = None) -> dict[str, object]:
        """Return a deep-copied snapshot of bounded lock-hold counters."""
        eff_wall = float(now_wall) if now_wall is not None else time.time()
        with self._mu:
            self._prune_days_locked(eff_wall)
            return self._export_payload_locked()


__all__ = [
    "LOCK_HOLD_BUCKETS",
    "LOCK_HOLD_LONG_EVENT",
    "LOCK_HOLD_LONG_THRESHOLD_SECONDS",
    "LOCK_HOLD_STATS_FLUSH_INTERVAL_SECONDS",
    "LOCK_HOLD_STATS_META_KEY",
    "LOCK_HOLD_STATS_RETENTION_DAYS",
    "LockHoldTracker",
    "lock_hold_bucket_for_seconds",
    "normalize_lock_command",
    "normalize_lock_priority",
]
