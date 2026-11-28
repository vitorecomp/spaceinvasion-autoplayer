"""Single-flight coalesced off-request-path dashboard snapshot rebuild coordinator."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
import logging
import threading
import time
from weakref import WeakKeyDictionary

from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS

_LOGGER = logging.getLogger(__name__)
DEFAULT_SNAPSHOT_MIN_REBUILD_INTERVAL_S: float = 5.0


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
    min_interval_s: float = DEFAULT_SNAPSHOT_MIN_REBUILD_INTERVAL_S
    rebuild_count: int = 0
    coalesced_count: int = 0
    worker_thread: threading.Thread | None = None
    http_meta_hint: tuple[dict[str, str], dict[str, object] | None] | None = None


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
    """Increment `dirty_seq` on `key` (and flag `ctx.snapshot_dirty` when given); return new seq."""
    _ = ctx
    coord = get_rebuild_coordinator(key)
    with coord.coord_lock:
        coord.dirty_seq += 1
        return coord.dirty_seq


def current_dirty_seq(key: object) -> int:
    """Return monotonic snapshot-dirty sequence number for `key`."""
    coord = get_rebuild_coordinator(key)
    with coord.coord_lock:
        return coord.dirty_seq


def is_snapshot_dirty(key: object, *, legacy_flag: bool = False) -> bool:
    """Return True when `key` has un-published snapshot mutations or legacy dirty flag."""
    if legacy_flag:
        return True
    coord = get_rebuild_coordinator(key)
    with coord.coord_lock:
        return coord.dirty_seq > coord.published_seq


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
    now_m = time.monotonic()
    with coord.coord_lock:
        if record_cooldown:
            coord.last_rebuild_end_mono = now_m
            coord.rebuild_count += 1
        if coord.dirty_seq > coord.published_seq:
            coord.published_seq = max(coord.published_seq, target_seq)
        return coord.dirty_seq == coord.published_seq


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
                            (coord.last_rebuild_end_mono + coord.min_interval_s) - time.monotonic()
                            if coord.last_rebuild_end_mono > 0.0 and coord.min_interval_s > 0.0
                            else 0.0
                        )
                    if rem_s > 0.0 and coord.stop_event.wait(rem_s):
                        break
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
    deadline = time.monotonic() + max(0.05, float(timeout_s))
    while time.monotonic() < deadline:
        with coord.coord_lock:
            inflight = coord.inflight
            th = coord.worker_thread
        if not inflight:
            return True
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=max(0.05, min(0.25, deadline - time.monotonic())))
        else:
            time.sleep(0.01)
    with coord.coord_lock:
        return not coord.inflight


def close_snapshot_rebuilder(key: object, *, join_timeout_s: float = 2.0) -> None:
    """Signal background snapshot rebuilder to stop and join it cleanly on bridge shutdown."""
    coord = get_rebuild_coordinator(key)
    coord.stop_event.set()
    with coord.coord_lock:
        th = coord.worker_thread
    if th is not None and th.is_alive() and th is not threading.current_thread():
        th.join(timeout=max(0.05, float(join_timeout_s)))
    with coord.coord_lock:
        coord.inflight = False


__all__ = [
    "DEFAULT_SNAPSHOT_MIN_REBUILD_INTERVAL_S",
    "SnapshotRebuildCoordinator",
    "close_snapshot_rebuilder",
    "configure_snapshot_rebuild_interval",
    "current_dirty_seq",
    "finish_snapshot_publish",
    "get_http_meta_hint",
    "get_rebuild_coordinator",
    "get_snapshot_rebuild_stats",
    "is_snapshot_dirty",
    "mark_snapshot_dirty_for",
    "record_http_meta_hint",
    "schedule_background_snapshot_rebuild",
    "wait_for_snapshot_rebuild",
]
