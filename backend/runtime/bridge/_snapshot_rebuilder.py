"""Single-flight coalesced off-request-path dashboard snapshot rebuild coordinator."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
import logging
import threading
import time
from weakref import WeakKeyDictionary

from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS

_LOGGER = logging.getLogger(__name__)
DEFAULT_SNAPSHOT_MIN_REBUILD_INTERVAL_S: float = 5.0
# Capture real OS monotonic clock so worker cooldown/join loops still advance under FrozenClock tests.
_REAL_MONOTONIC = time.monotonic


@dataclass
class SnapshotRebuildCoordinator:
    """Per-bridge coordinator ensuring at most one coalesced background snapshot rebuild at a time."""

    build_lock: threading.Lock = field(default_factory=threading.Lock)
    coord_lock: threading.RLock = field(default_factory=threading.RLock)
    stop_event: threading.Event = field(default_factory=threading.Event)
    inflight: bool = False
    dirty_seq: int = 0
    published_seq: int = 0
    last_rebuild_end_mono: float = 0.0
    last_full_publish_wall: float = 0.0
    next_hold_expiry_wall: float = 0.0
    min_interval_s: float = DEFAULT_SNAPSHOT_MIN_REBUILD_INTERVAL_S
    rebuild_count: int = 0
    coalesced_count: int = 0
    hold_expiry_fires: int = 0
    worker_thread: threading.Thread | None = None
    expiry_timer: threading.Timer | None = None
    auto_rebuild_fn: Callable[[], bool] | None = None
    http_meta_hint: tuple[dict[str, str], dict[str, object] | None] | None = None
    defer_depth: int = 0
    deferred_auto_pending: bool = False


_LOCK = threading.Lock()
_BY_OBJ: WeakKeyDictionary[object, SnapshotRebuildCoordinator] = WeakKeyDictionary()


def get_rebuild_coordinator(key: object) -> SnapshotRebuildCoordinator:
    """Return or initialize the per-bridge `SnapshotRebuildCoordinator`."""
    with _LOCK:
        coord = _BY_OBJ.get(key)
        if coord is None:
            coord = SnapshotRebuildCoordinator()
            _BY_OBJ[key] = coord
        return coord


def mark_snapshot_dirty_for(key: object, ctx: object | None = None) -> int:
    """Increment `dirty_seq` on `key` (triggering auto-rebuild when enabled and not deferred); return new seq."""
    _ = ctx
    coord = get_rebuild_coordinator(key)
    auto_fn: Callable[[], bool] | None = None
    with coord.coord_lock:
        coord.dirty_seq += 1
        seq = coord.dirty_seq
        if not coord.stop_event.is_set() and coord.auto_rebuild_fn is not None:
            if coord.defer_depth > 0:
                coord.deferred_auto_pending = True
            else:
                auto_fn = coord.auto_rebuild_fn
    if auto_fn is not None:
        try:
            auto_fn()
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.debug("Auto background snapshot rebuild trigger failed", exc_info=True)
    return seq


@contextmanager
def defer_snapshot_dirty_scope(key: object) -> Iterator[None]:
    """Defer `mark_snapshot_dirty_for` auto-rebuild dispatch until the outermost scope exits."""
    coord = get_rebuild_coordinator(key)
    with coord.coord_lock:
        coord.defer_depth += 1
    try:
        yield
    finally:
        auto_fn: Callable[[], bool] | None = None
        with coord.coord_lock:
            coord.defer_depth = max(0, coord.defer_depth - 1)
            if coord.defer_depth == 0 and coord.deferred_auto_pending:
                coord.deferred_auto_pending = False
                if not coord.stop_event.is_set():
                    auto_fn = coord.auto_rebuild_fn
        if auto_fn is not None:
            try:
                auto_fn()
            except BRIDGE_RUNTIME_ERRORS:
                _LOGGER.debug("Deferred auto background snapshot rebuild trigger failed", exc_info=True)


def enable_auto_rebuild_on_dirty(key: object, trigger_fn: Callable[[], bool] | None) -> None:
    """Register (or clear) a coalesced background rebuild trigger fired on `mark_snapshot_dirty_for`."""
    coord = get_rebuild_coordinator(key)
    with coord.coord_lock:
        coord.auto_rebuild_fn = trigger_fn


def current_dirty_seq(key: object) -> int:
    """Return monotonic snapshot-dirty sequence number for `key`."""
    coord = get_rebuild_coordinator(key)
    with coord.coord_lock:
        return coord.dirty_seq


def get_last_full_publish_wall(key: object) -> float:
    """Return UNIX wall-clock timestamp of the most recent full snapshot publish (`0.0` if none)."""
    coord = get_rebuild_coordinator(key)
    with coord.coord_lock:
        return float(coord.last_full_publish_wall)


def is_snapshot_dirty(key: object, *, legacy_flag: bool = False, now_ts: float | None = None) -> bool:
    """Return True when `key` has unpublished mutations, legacy dirty flag, or an expired plan hold."""
    if legacy_flag:
        return True
    coord = get_rebuild_coordinator(key)
    eff_now = time.time() if now_ts is None else float(now_ts)
    with coord.coord_lock:
        if coord.dirty_seq > coord.published_seq:
            return True
        return coord.next_hold_expiry_wall > 0.0 and eff_now >= coord.next_hold_expiry_wall


def record_http_meta_hint(
    key: object,
    ui_assets: Mapping[str, str],
    instance_meta: Mapping[str, object] | None,
) -> None:
    """Remember last HTTP `(ui_assets, instance_meta)` envelope for off-request byte pre-warming."""
    coord = get_rebuild_coordinator(key)
    assets_copy = {str(k): str(v) for k, v in ui_assets.items()}
    meta_copy = dict(instance_meta) if isinstance(instance_meta, Mapping) else None
    with coord.coord_lock:
        coord.http_meta_hint = (assets_copy, meta_copy)


def get_http_meta_hint(key: object) -> tuple[dict[str, str], dict[str, object] | None] | None:
    """Return last recorded HTTP `(ui_assets, instance_meta)` hint for `key`, if any."""
    coord = get_rebuild_coordinator(key)
    with coord.coord_lock:
        return coord.http_meta_hint


def finish_snapshot_publish(key: object, *, target_seq: int, record_cooldown: bool = True) -> bool:
    """Record completed snapshot publish for `target_seq`; return True if still clean."""
    coord = get_rebuild_coordinator(key)
    now_m = _REAL_MONOTONIC()
    now_w = time.time()
    with coord.coord_lock:
        coord.last_full_publish_wall = now_w
        if record_cooldown:
            coord.last_rebuild_end_mono = now_m
            coord.rebuild_count += 1
        if coord.dirty_seq > coord.published_seq:
            coord.published_seq = max(coord.published_seq, target_seq)
        return coord.dirty_seq == coord.published_seq


def arm_hold_expiry_timer(
    key: object,
    *,
    expiry_wall_ts: float | None,
    on_expiry: Callable[[], object],
    now_ts: float | None = None,
) -> float | None:
    """Arm one coalesced timer for the earliest future hold expiry so expired holds self-refresh."""
    coord = get_rebuild_coordinator(key)
    eff_now = time.time() if now_ts is None else float(now_ts)
    with coord.coord_lock:
        prev_timer = coord.expiry_timer
        coord.expiry_timer = None
        if prev_timer is not None:
            prev_timer.cancel()
        if expiry_wall_ts is None or float(expiry_wall_ts) <= 0.0 or coord.stop_event.is_set():
            coord.next_hold_expiry_wall = 0.0
            return None
        target_ts = float(expiry_wall_ts)
        coord.next_hold_expiry_wall = target_ts
        delay_s = max(0.05, (target_ts - eff_now) + 0.25)
        if delay_s > 86_400.0:
            return target_ts

        def _fire() -> None:
            with coord.coord_lock:
                if coord.stop_event.is_set() or coord.expiry_timer is not timer:
                    return
                coord.expiry_timer = None
                coord.next_hold_expiry_wall = 0.0
                coord.dirty_seq += 1
                coord.hold_expiry_fires += 1
            try:
                on_expiry()
            except BRIDGE_RUNTIME_ERRORS:
                _LOGGER.debug("Hold-expiry background snapshot rebuild failed", exc_info=True)

        timer = threading.Timer(delay_s, _fire)
        timer.name = "si-snapshot-hold-expiry"
        timer.daemon = True
        coord.expiry_timer = timer
        timer.start()
        return target_ts


def configure_snapshot_rebuild_interval(key: object, min_interval_s: float) -> None:
    """Configure minimum rebuild interval in seconds (`>= 0.0`)."""
    coord = get_rebuild_coordinator(key)
    with coord.coord_lock:
        coord.min_interval_s = max(0.0, float(min_interval_s))


def get_snapshot_rebuild_stats(key: object) -> dict[str, object]:
    """Return read-only telemetry counts for snapshot rebuild coalescing."""
    coord = get_rebuild_coordinator(key)
    with coord.coord_lock:
        return {
            "inflight": coord.inflight,
            "dirty_seq": coord.dirty_seq,
            "published_seq": coord.published_seq,
            "rebuild_count": coord.rebuild_count,
            "coalesced_count": coord.coalesced_count,
            "min_interval_s": coord.min_interval_s,
            "last_full_publish_wall": coord.last_full_publish_wall,
            "next_hold_expiry_wall": coord.next_hold_expiry_wall,
            "hold_expiry_fires": coord.hold_expiry_fires,
        }


def schedule_background_snapshot_rebuild(
    key: object,
    *,
    is_dirty_fn: Callable[[], bool],
    rebuild_fn: Callable[[], object],
) -> bool:
    """Schedule at most one coalesced background rebuild if dirty; return True if worker started."""
    coord = get_rebuild_coordinator(key)
    with coord.coord_lock:
        if coord.stop_event.is_set():
            return False
        if coord.inflight:
            coord.coalesced_count += 1
            return False
        coord.inflight = True

        def _worker() -> None:
            try:
                while not coord.stop_event.is_set():
                    with coord.coord_lock:
                        if not is_dirty_fn():
                            coord.inflight = False
                            return
                        rem_s = (
                            (coord.last_rebuild_end_mono + coord.min_interval_s) - _REAL_MONOTONIC()
                            if coord.last_rebuild_end_mono > 0.0 and coord.min_interval_s > 0.0
                            else 0.0
                        )
                    if rem_s > 0.0:
                        if coord.stop_event.wait(min(rem_s, 0.25)):
                            break
                        continue
                    with coord.coord_lock:
                        if coord.stop_event.is_set() or not is_dirty_fn():
                            coord.inflight = False
                            return
                    try:
                        rebuild_fn()
                    except BRIDGE_RUNTIME_ERRORS:
                        _LOGGER.debug("Background snapshot rebuild failed", exc_info=True)
                        break
            finally:
                with coord.coord_lock:
                    coord.inflight = False

        thread = threading.Thread(target=_worker, name="si-snapshot-rebuild", daemon=True)
        coord.worker_thread = thread
        thread.start()
        return True


def wait_for_snapshot_rebuild(key: object, *, timeout_s: float = 10.0) -> bool:
    """Wait for any in-flight background snapshot rebuild thread to become idle."""
    coord = get_rebuild_coordinator(key)
    deadline = _REAL_MONOTONIC() + max(0.05, float(timeout_s))
    while _REAL_MONOTONIC() < deadline:
        with coord.coord_lock:
            inflight = coord.inflight
            th = coord.worker_thread
        if not inflight:
            return True
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=max(0.05, min(0.25, deadline - _REAL_MONOTONIC())))
        else:
            time.sleep(0.01)
    with coord.coord_lock:
        return not coord.inflight


def close_snapshot_rebuilder(key: object, *, join_timeout_s: float = 2.0) -> None:
    """Signal background snapshot rebuilder to stop, cancel hold timers, and join cleanly on shutdown."""
    coord = get_rebuild_coordinator(key)
    coord.stop_event.set()
    with coord.coord_lock:
        coord.auto_rebuild_fn = None
        timer = coord.expiry_timer
        coord.expiry_timer = None
        th = coord.worker_thread
    if timer is not None:
        timer.cancel()
    if th is not None and th.is_alive() and th is not threading.current_thread():
        th.join(timeout=max(0.05, float(join_timeout_s)))
    with coord.coord_lock:
        coord.inflight = False


__all__ = [
    "DEFAULT_SNAPSHOT_MIN_REBUILD_INTERVAL_S",
    "SnapshotRebuildCoordinator",
    "arm_hold_expiry_timer",
    "close_snapshot_rebuilder",
    "configure_snapshot_rebuild_interval",
    "current_dirty_seq",
    "defer_snapshot_dirty_scope",
    "enable_auto_rebuild_on_dirty",
    "finish_snapshot_publish",
    "get_http_meta_hint",
    "get_last_full_publish_wall",
    "get_rebuild_coordinator",
    "get_snapshot_rebuild_stats",
    "is_snapshot_dirty",
    "mark_snapshot_dirty_for",
    "record_http_meta_hint",
    "schedule_background_snapshot_rebuild",
    "wait_for_snapshot_rebuild",
]
