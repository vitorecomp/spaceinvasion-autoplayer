"""Hot-snapshot worker coordination, throttled snapshot interval cache, and reserve DB reads."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
import threading
import time

from backend.core.model import GameState
from backend.core.redaction import redact_text
from backend.db.queries import query_state_snapshot_stamp
from backend.db.queries._colony_escape_reserve import (
    query_colony_escape_reserve_payloads,
    query_colony_peak_mks_24h,
)
from backend.db.queries._shipyard_ledger import query_shipyard_orders_72h
from backend.db.store import DatabaseStore, DbSession, StoreRepositories
from backend.runtime.bridge._hot_snapshot_worker import HotSnapshotCoordinator


def _clean_source(source: str) -> str:
    return redact_text(str(source or "advisor"))[:32]


class _HotStateGatewayMixin:
    """Off-lock snapshot writer, throttled full-snapshot cache, and flushed DB reader mixin."""

    _store: DatabaseStore
    _change_lock: threading.Lock
    _hot_writer: HotSnapshotCoordinator | None = None
    _full_snap_interval_ts: dict[tuple[int, int, str], tuple[int, float]] | None = None

    def _hot_writer_instance(self) -> HotSnapshotCoordinator:
        with self._change_lock:
            writer = self._hot_writer
            if writer is None:
                writer = HotSnapshotCoordinator()
                self._hot_writer = writer
            return writer

    def submit_hot_snapshot_task(self, work_fn: Callable[[], None]) -> bool:
        """Queue coalesced hot-table / state-snapshot persistence on the background writer."""
        return self._hot_writer_instance().enqueue(work_fn)

    def flush_pending_state_writes(self, *, timeout_s: float = 5.0) -> bool:
        """Drain any in-flight or queued off-lock state snapshot writes before reading/closing."""
        with self._change_lock:
            writer = self._hot_writer
        if writer is None:
            return True
        return writer.flush(timeout_s=timeout_s)

    def close_hot_writer(self, *, timeout_s: float = 2.0) -> None:
        """Flush pending hot snapshot writes and stop the background thread before store close."""
        with self._change_lock:
            writer = self._hot_writer
        if writer is not None:
            writer.close(timeout_s=timeout_s)

    def _read_session(self) -> AbstractContextManager[DbSession]:
        self.flush_pending_state_writes()
        return self._store.session()

    def _read_repositories(self) -> AbstractContextManager[StoreRepositories]:
        self.flush_pending_state_writes()
        return self._store.repositories()

    def _skip_full_snapshot_if_recent(
        self,
        state: GameState,
        *,
        source: str,
        now_ts: float,
        min_interval_seconds: float,
    ) -> int | None:
        if min_interval_seconds <= 0.0:
            return None
        eff_src = _clean_source(source)
        eff_ts = round(float(now_ts), 3)
        key = (int(state.universe_id), int(state.user_id), eff_src)
        with self._change_lock:
            cache = self._full_snap_interval_ts
            entry = cache.get(key) if cache is not None else None
        if (
            entry is not None
            and entry[0] > 0
            and entry[1] >= 0.0
            and abs(eff_ts - entry[1]) < float(min_interval_seconds)
        ):
            return int(entry[0])
        return None

    def _note_full_snapshot_result(
        self,
        repos: StoreRepositories,
        state: GameState,
        *,
        source: str,
        now_ts: float,
        row_id: int,
        min_interval_seconds: float = 0.0,
    ) -> None:
        if row_id <= 0:
            return
        eff_src = _clean_source(source)
        key = (int(state.universe_id), int(state.user_id), eff_src)
        eff_id = int(row_id)
        recorded_ts = round(float(now_ts), 3)
        if min_interval_seconds > 0.0:
            stamp = query_state_snapshot_stamp(repos.session, eff_id)
            if stamp is not None and stamp[0] > 0 and stamp[1] >= 0.0:
                eff_id = int(stamp[0])
                recorded_ts = float(stamp[1])
        with self._change_lock:
            cache = self._full_snap_interval_ts
            if cache is None:
                cache = {}
                self._full_snap_interval_ts = cache
            cache[key] = (eff_id, recorded_ts)

    def get_colony_peak_mks_24h(self, *, now: float | None = None) -> dict[str, int]:
        """Return trailing-24h peak `metal+kryptonite+spice` per planet ID/coords."""
        eff_now = time.time() if now is None else float(now)
        with self._read_session() as session:
            return query_colony_peak_mks_24h(session, now=eff_now)

    def get_colony_escape_reserve_stats(self, *, now: float | None = None) -> dict[str, object]:
        """Return reserve-ledger, Hub 24h raid usage, 24h colony MKS peaks, and 72h shipyard orders."""
        eff_now = time.time() if now is None else float(now)
        with self._read_session() as session:
            payload = query_colony_escape_reserve_payloads(session, now=eff_now)
            payload["shipyard_orders"] = query_shipyard_orders_72h(session, now=eff_now)
        return payload


__all__ = ["_HotStateGatewayMixin"]
