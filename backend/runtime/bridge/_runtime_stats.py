"""Bounded per-UTC-day driver pool and latency stats persisted into `meta['runtime_stats']`."""

from __future__ import annotations

from collections.abc import Mapping
import copy
import datetime as dt
import threading
import time
from typing import Protocol, runtime_checkable

from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.page_timing import PageLoadTimingSample
from backend.runtime._lock_hold_context import normalize_lock_command
from backend.runtime.bridge._runtime_stats_codec import (
    DRIVER_POOL_COUNTERS as DRIVER_POOL_COUNTERS,
)
from backend.runtime.bridge._runtime_stats_codec import (
    MAX_PAGE_KIND_BUCKETS_PER_DAY as MAX_PAGE_KIND_BUCKETS_PER_DAY,
)
from backend.runtime.bridge._runtime_stats_codec import (
    RUNTIME_STATS_EVENT_INTERVAL_SECONDS as RUNTIME_STATS_EVENT_INTERVAL_SECONDS,
)
from backend.runtime.bridge._runtime_stats_codec import (
    RUNTIME_STATS_EVENT_KIND as RUNTIME_STATS_EVENT_KIND,
)
from backend.runtime.bridge._runtime_stats_codec import (
    RUNTIME_STATS_FLUSH_INTERVAL_SECONDS as RUNTIME_STATS_FLUSH_INTERVAL_SECONDS,
)
from backend.runtime.bridge._runtime_stats_codec import (
    RUNTIME_STATS_MAX_SAMPLES_PER_BUCKET as RUNTIME_STATS_MAX_SAMPLES_PER_BUCKET,
)
from backend.runtime.bridge._runtime_stats_codec import (
    RUNTIME_STATS_META_KEY as RUNTIME_STATS_META_KEY,
)
from backend.runtime.bridge._runtime_stats_codec import (
    RUNTIME_STATS_RETENTION_DAYS as RUNTIME_STATS_RETENTION_DAYS,
)
from backend.runtime.bridge._runtime_stats_codec import (
    accumulate_latency,
    accumulate_page_load,
    merge_latency_entry,
    merge_page_load_entry,
    new_latency_entry,
    new_page_load_entry,
    new_pool_counts,
    normalize_kind_key,
    normalize_page_kind_key,
    parse_iso_day,
    serialize_latency_section,
    serialize_page_load_section,
    utc_day_key,
)
from backend.runtime.bridge._runtime_stats_codec import (
    compute_latency_percentiles as compute_latency_percentiles,
)


@runtime_checkable
class DriverPoolCountsProto(Protocol):
    """Typed structural protocol matching `ReusableAttachedClientPool` counters."""

    attach_count: int
    reattach_count: int
    reuse_count: int
    invalidate_count: int
    fatal_drop_count: int
    ephemeral_count: int


def _read_pool_counts(pool: object) -> dict[str, int] | None:
    if not isinstance(pool, DriverPoolCountsProto):
        return None
    return {
        "attach": max(0, coerce_int(pool.attach_count, 0)),
        "reattach": max(0, coerce_int(pool.reattach_count, 0)),
        "reuse": max(0, coerce_int(pool.reuse_count, 0)),
        "invalidate": max(0, coerce_int(pool.invalidate_count, 0)),
        "fatal_drop": max(0, coerce_int(pool.fatal_drop_count, 0)),
        "ephemeral": max(0, coerce_int(pool.ephemeral_count, 0)),
    }


class RuntimeStatsTracker:
    """Thread-safe accumulator for driver pool counters, first-browser-call latency, and plan-build times."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._days: dict[str, dict[str, object]] = {}
        self._last_pool_watermark: dict[str, int] = new_pool_counts()
        self._dirty: bool = False
        self._event_dirty: bool = False
        self._last_flush_wall: float | None = None
        self._last_event_wall: float | None = None

    def _ensure_day_locked(self, day_key: str) -> dict[str, object]:
        bucket = self._days.get(day_key)
        if bucket is None:
            bucket = {
                "driver_pool": new_pool_counts(),
                "first_browser_call": {},
                "plan_build": {},
                "page_load": {},
            }
            self._days[day_key] = bucket
        return bucket

    def _prune_days_locked(self, now_wall: float) -> None:
        if len(self._days) <= RUNTIME_STATS_RETENTION_DAYS:
            return
        cur_day = dt.datetime.fromtimestamp(float(now_wall), tz=dt.timezone.utc).date()
        cutoff = cur_day - dt.timedelta(days=RUNTIME_STATS_RETENTION_DAYS - 1)
        stale = [k for k in self._days if (parsed := parse_iso_day(k)) is None or parsed < cutoff]
        for k in stale:
            self._days.pop(k, None)
        if len(self._days) > RUNTIME_STATS_RETENTION_DAYS:
            for k in sorted(self._days)[: len(self._days) - RUNTIME_STATS_RETENTION_DAYS]:
                self._days.pop(k, None)

    def _sync_driver_pool_locked(self, pool: object | None, *, now_wall: float) -> bool:
        cur_counts = _read_pool_counts(pool) if pool is not None else None
        if cur_counts is None:
            return False
        deltas: dict[str, int] = {}
        changed = False
        for key, cur_val in cur_counts.items():
            prev_val = self._last_pool_watermark.get(key, 0)
            if cur_val > prev_val:
                deltas[key] = cur_val - prev_val
                self._last_pool_watermark[key] = cur_val
                changed = True
        if not changed:
            return False
        day_bucket = self._ensure_day_locked(utc_day_key(now_wall))
        pool_day = day_bucket["driver_pool"]
        assert isinstance(pool_day, dict)
        for key, delta in deltas.items():
            pool_day[key] = max(0, coerce_int(pool_day.get(key), 0)) + delta
        self._dirty = True
        self._event_dirty = True
        return True

    def _sum_pool_totals_locked(self) -> dict[str, int]:
        totals = new_pool_counts()
        for day_bucket in self._days.values():
            pool_day = day_bucket.get("driver_pool")
            if isinstance(pool_day, Mapping):
                for key in DRIVER_POOL_COUNTERS:
                    totals[key] += max(0, coerce_int(pool_day.get(key), 0))
        return totals

    def _export_meta_locked(self, *, now_wall: float) -> dict[str, object]:
        latest_day = max(self._days.keys()) if self._days else ""
        days_out: dict[str, object] = {}
        for day_key in sorted(self._days):
            keep_samples = day_key == latest_day
            src_day = self._days[day_key]
            src_pool = src_day.get("driver_pool")
            pool_out = (
                {k: max(0, coerce_int(src_pool.get(k), 0)) for k in DRIVER_POOL_COUNTERS}
                if isinstance(src_pool, Mapping)
                else new_pool_counts()
            )
            days_out[day_key] = {
                "driver_pool": pool_out,
                "first_browser_call": serialize_latency_section(
                    src_day.get("first_browser_call"), include_samples=keep_samples
                ),
                "plan_build": serialize_latency_section(src_day.get("plan_build"), include_samples=keep_samples),
                "page_load": serialize_page_load_section(src_day.get("page_load"), include_samples=keep_samples),
            }
        return {
            "version": 1,
            "updated_at": round(float(now_wall), 3),
            "last_event_at": round(self._last_event_wall, 3) if self._last_event_wall is not None else None,
            "driver_pool": self._sum_pool_totals_locked(),
            "days": days_out,
        }

    def _export_event_details_locked(self, *, day_key: str) -> dict[str, object]:
        src_day = self._days.get(day_key) or {}
        src_pool = src_day.get("driver_pool")
        pool_out = (
            {k: max(0, coerce_int(src_pool.get(k), 0)) for k in DRIVER_POOL_COUNTERS}
            if isinstance(src_pool, Mapping)
            else new_pool_counts()
        )
        return {
            "day": day_key,
            "driver_pool": pool_out,
            "first_browser_call": serialize_latency_section(
                src_day.get("first_browser_call"), include_samples=False, compact=True
            ),
            "plan_build": serialize_latency_section(src_day.get("plan_build"), include_samples=False, compact=True),
            "page_load": serialize_page_load_section(src_day.get("page_load"), include_samples=False, compact=True),
        }

    def hydrate_from_meta(self, raw: object, *, now_wall: float | None = None) -> None:
        """Merge persisted `meta['runtime_stats']` into in-memory accumulators across restarts."""
        if not isinstance(raw, Mapping):
            return
        eff_now = float(now_wall) if now_wall is not None else time.time()
        with self._lock:
            raw_ev = coerce_finite_float(raw.get("last_event_at"), -1.0)
            if raw_ev > 0.0 and (self._last_event_wall is None or raw_ev > self._last_event_wall):
                self._last_event_wall = raw_ev
            raw_days = raw.get("days")
            if isinstance(raw_days, Mapping):
                for day_key, raw_day in raw_days.items():
                    if parse_iso_day(day_key) is None or not isinstance(raw_day, Mapping):
                        continue
                    dst_day = self._ensure_day_locked(str(day_key))
                    src_pool = raw_day.get("driver_pool")
                    dst_pool = dst_day["driver_pool"]
                    if isinstance(src_pool, Mapping) and isinstance(dst_pool, dict):
                        for key in DRIVER_POOL_COUNTERS:
                            dst_pool[key] = max(0, coerce_int(dst_pool.get(key), 0)) + max(
                                0, coerce_int(src_pool.get(key), 0)
                            )
                    for section in ("first_browser_call", "plan_build"):
                        src_sec = raw_day.get(section)
                        dst_sec = dst_day[section]
                        if not isinstance(src_sec, Mapping) or not isinstance(dst_sec, dict):
                            continue
                        for raw_name, raw_entry in src_sec.items():
                            clean_name = (
                                normalize_lock_command(str(raw_name))
                                if section == "first_browser_call"
                                else normalize_kind_key(str(raw_name))
                            )
                            bucket = dst_sec.setdefault(clean_name, new_latency_entry())
                            merge_latency_entry(bucket, raw_entry)
                    src_pl = raw_day.get("page_load")
                    dst_pl = dst_day.setdefault("page_load", {})
                    if isinstance(src_pl, Mapping) and isinstance(dst_pl, dict):
                        for raw_pk, raw_pl_entry in src_pl.items():
                            clean_pk = normalize_page_kind_key(raw_pk)
                            if clean_pk not in dst_pl and len(dst_pl) >= MAX_PAGE_KIND_BUCKETS_PER_DAY:
                                clean_pk = "other"
                            merge_page_load_entry(dst_pl.setdefault(clean_pk, new_page_load_entry()), raw_pl_entry)
            self._prune_days_locked(eff_now)

    def sync_driver_pool(self, pool: object | None, *, now_wall: float | None = None) -> bool:
        """Ingest incremental deltas from `ReusableAttachedClientPool` counters."""
        eff_now = float(now_wall) if now_wall is not None else time.time()
        with self._lock:
            changed = self._sync_driver_pool_locked(pool, now_wall=eff_now)
            if changed:
                self._prune_days_locked(eff_now)
            return changed

    def record_first_browser_call(self, command: str, latency_s: float, *, now_wall: float | None = None) -> None:
        """Record one arrival-to-first-browser-call latency observation under normalized `command`."""
        eff_now = float(now_wall) if now_wall is not None else time.time()
        cmd = normalize_lock_command(command)
        with self._lock:
            day_bucket = self._ensure_day_locked(utc_day_key(eff_now))
            sec = day_bucket["first_browser_call"]
            assert isinstance(sec, dict)
            accumulate_latency(sec.setdefault(cmd, new_latency_entry()), latency_s)
            self._dirty = True
            self._event_dirty = True
            self._prune_days_locked(eff_now)

    def record_plan_build(self, kind: str, duration_s: float, *, now_wall: float | None = None) -> None:
        """Record one plan-build latency observation under normalized `kind` (e.g. `heuristic`)."""
        eff_now = float(now_wall) if now_wall is not None else time.time()
        clean_kind = normalize_kind_key(kind)
        with self._lock:
            day_bucket = self._ensure_day_locked(utc_day_key(eff_now))
            sec = day_bucket["plan_build"]
            assert isinstance(sec, dict)
            accumulate_latency(sec.setdefault(clean_kind, new_latency_entry()), duration_s)
            self._dirty = True
            self._event_dirty = True
            self._prune_days_locked(eff_now)

    def record_page_load(self, sample: PageLoadTimingSample, *, now_wall: float | None = None) -> None:
        """Record one per-page-load split timing sample under normalized `page_kind`."""
        eff_now = float(now_wall) if now_wall is not None else time.time()
        clean_pk = normalize_page_kind_key(sample.page_kind)
        with self._lock:
            day_bucket = self._ensure_day_locked(utc_day_key(eff_now))
            sec = day_bucket.setdefault("page_load", {})
            assert isinstance(sec, dict)
            if clean_pk not in sec and len(sec) >= MAX_PAGE_KIND_BUCKETS_PER_DAY:
                clean_pk = "other"
            accumulate_page_load(sec.setdefault(clean_pk, new_page_load_entry()), sample)
            self._dirty = True
            self._event_dirty = True
            self._prune_days_locked(eff_now)

    def take_flush_snapshot(
        self,
        *,
        pool: object | None = None,
        now_wall: float,
        force: bool = False,
    ) -> tuple[dict[str, object] | None, dict[str, object] | None, float | None, float | None]:
        """Return due `(meta_payload, event_details, prev_flush_wall, prev_event_wall)` payloads."""
        eff_now = float(now_wall)
        with self._lock:
            self._sync_driver_pool_locked(pool, now_wall=eff_now)
            self._prune_days_locked(eff_now)
            event_due = self._event_dirty and (
                self._last_event_wall is None
                or (eff_now - self._last_event_wall) >= RUNTIME_STATS_EVENT_INTERVAL_SECONDS
            )
            meta_due = (self._dirty or event_due) and (
                force
                or self._last_flush_wall is None
                or (eff_now - self._last_flush_wall) >= RUNTIME_STATS_FLUSH_INTERVAL_SECONDS
            )
            if not meta_due and not event_due:
                return None, None, self._last_flush_wall, self._last_event_wall
            prev_flush_wall = self._last_flush_wall
            prev_event_wall = self._last_event_wall
            event_payload: dict[str, object] | None = None
            if event_due:
                self._last_event_wall = eff_now
                self._event_dirty = False
                event_payload = copy.deepcopy(self._export_event_details_locked(day_key=utc_day_key(eff_now)))
                meta_due = True
            meta_payload: dict[str, object] | None = None
            if meta_due:
                self._last_flush_wall = eff_now
                self._dirty = False
                meta_payload = copy.deepcopy(self._export_meta_locked(now_wall=eff_now))
            return meta_payload, event_payload, prev_flush_wall, prev_event_wall

    def mark_meta_flush_failed(self, prev_flush_wall: float | None) -> None:
        """Restore dirty state when persisting `meta['runtime_stats']` fails."""
        with self._lock:
            self._dirty = True
            self._last_flush_wall = prev_flush_wall

    def mark_event_flush_failed(self, prev_event_wall: float | None) -> None:
        """Restore event dirty state when appending `runtime_stats_sample` fails."""
        with self._lock:
            self._event_dirty = True
            self._last_event_wall = prev_event_wall

    def snapshot(self, *, pool: object | None = None, now_wall: float | None = None) -> dict[str, object]:
        """Return a deep copy of current bounded in-memory stats after syncing `pool`."""
        eff_now = float(now_wall) if now_wall is not None else time.time()
        with self._lock:
            self._sync_driver_pool_locked(pool, now_wall=eff_now)
            self._prune_days_locked(eff_now)
            return copy.deepcopy(self._export_meta_locked(now_wall=eff_now))


__all__ = [
    "DRIVER_POOL_COUNTERS",
    "RUNTIME_STATS_EVENT_INTERVAL_SECONDS",
    "RUNTIME_STATS_EVENT_KIND",
    "RUNTIME_STATS_FLUSH_INTERVAL_SECONDS",
    "RUNTIME_STATS_MAX_SAMPLES_PER_BUCKET",
    "RUNTIME_STATS_META_KEY",
    "RUNTIME_STATS_RETENTION_DAYS",
    "RuntimeStatsTracker",
    "compute_latency_percentiles",
]
