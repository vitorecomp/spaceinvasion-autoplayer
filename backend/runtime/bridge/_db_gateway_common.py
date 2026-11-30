"""Shared base class, type coercions, and Berlin server-day helper for `RuntimeDatabaseGateway`."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from decimal import Decimal
import json
import math
import threading
import time

from backend.core.catalog import cap_json_int
from backend.core.catalog.json_sanitize import safe_key
from backend.core.model import GameState
from backend.core.redaction import redact_sensitive, redact_text
from backend.core.transmitter_hold import server_day_key
from backend.db.dto import NotificationRecord
from backend.db.queries import query_state_snapshot_stamp
from backend.db.queries._colony_escape_reserve import (
    query_colony_escape_reserve_payloads,
    query_colony_peak_mks_24h,
)
from backend.db.queries._shipyard_ledger import query_shipyard_orders_72h
from backend.db.queries._transmitter_reads import (
    query_executed_transmitter_actions_in_window,
    query_executed_transmitter_bursts_in_window,
)
from backend.db.store import DatabaseStore, DbSession, StoreRepositories
from backend.runtime.bridge._hot_snapshot_worker import HotSnapshotCoordinator
from backend.runtime.bridge._runtime_persist_scope import is_hot_flush_deferred_on_persist


def _safe_float(raw: object, default: float = 0.0) -> float:
    if isinstance(raw, (int, float, Decimal)) and not isinstance(raw, bool):
        try:
            val = float(raw)
        except OverflowError:
            return default
        return val if math.isfinite(val) else default
    if isinstance(raw, str):
        try:
            val = float(raw.strip())
            return val if math.isfinite(val) else default
        except (ValueError, OverflowError):
            return default
    return default


def _safe_int(raw: object, default: int = 0) -> int:
    if isinstance(raw, bool):
        return default
    if isinstance(raw, int):
        return raw
    if isinstance(raw, (float, Decimal)):
        try:
            fval = float(raw)
            return int(fval) if math.isfinite(fval) else default
        except OverflowError:
            return default
    if isinstance(raw, str):
        try:
            fval = float(raw.strip())
            return int(fval) if math.isfinite(fval) else default
        except (ValueError, OverflowError):
            return default
    return default


def _clean_str(raw: object, max_len: int | None = None) -> str:
    if raw is None:
        return ""
    if isinstance(raw, str):
        out = redact_text(raw)
    elif isinstance(raw, (bytes, bytearray)):
        out = redact_text(bytes(raw).decode("utf-8", errors="replace"))
    else:
        red = redact_sensitive(raw)
        out = red if isinstance(red, str) else redact_text(safe_key(red))
    return out[:max_len] if (max_len is not None and len(out) > max_len) else out


def _loads_dict(raw: str) -> dict[str, object]:
    if not raw or not raw.strip():
        return {}
    try:
        parsed: object = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {str(k): v for k, v in parsed.items()}


def _loads_list(raw: str) -> list[object]:
    if not raw or not raw.strip():
        return []
    try:
        parsed: object = json.loads(raw)
    except ValueError:
        return []
    return list(parsed) if isinstance(parsed, list) else []


def notification_to_dict(rec: NotificationRecord) -> dict[str, object]:
    """Serialize a typed `NotificationRecord` into an API notification dictionary."""
    return {
        "id": cap_json_int(rec.id),
        "notification_code": rec.notification_code,
        "created_ts": rec.created_ts,
        "updated_ts": rec.updated_ts,
        "severity": rec.severity,
        "category": rec.category,
        "title": rec.title,
        "message": rec.message,
        "help_prompt": rec.help_prompt,
        "action_kind": rec.action_kind,
        "planet_coords": rec.planet_coords,
        "target_name": rec.target_name,
        "dedupe_key": rec.dedupe_key,
        "occurrence_count": max(1, cap_json_int(rec.occurrence_count)),
        "status": rec.status,
        "acknowledged_ts": rec.acknowledged_ts,
        "details": _loads_dict(rec.details_json),
        "requires_action": bool(rec.requires_action),
    }


class _GatewayCore:
    """Shared gateway store handle, monotonic change counter, and meta JSON helpers."""

    _store: DatabaseStore
    _postgres_url: str
    _change_lock: threading.Lock
    _change_counter: int
    _last_slot_history_sig: tuple[float, tuple[str, ...]] | None
    _hot_writer: HotSnapshotCoordinator | None = None
    _full_snap_interval_ts: dict[tuple[int, int, str], tuple[int, float]] | None = None

    def _bump_change(self) -> None:
        with self._change_lock:
            self._change_counter += 1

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
        eff_src = _clean_str(source or "advisor", 32)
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
        eff_src = _clean_str(source or "advisor", 32)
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

    def load_meta_json(self, key: str) -> object:
        """Load and JSON-decode any `meta` entry (dict, list, scalar), or `None`."""
        if str(key).strip() == "latest_game_state":
            self.flush_pending_state_writes()
        with self._store.repositories() as repos:
            rec = repos.settings.get_meta(key)
        if rec is None or not rec.value:
            return None
        try:
            return json.loads(rec.value)
        except ValueError:
            return None

    def save_meta_json(self, key: str, payload: object, *, ts: float | None = None) -> None:
        """Persist redacted JSON into `meta` (syncing discarded colony flags when applicable)."""
        key_clean = str(key).strip()
        if key_clean in ("discarded_colony_coords", "latest_game_state") or (
            key_clean == "bridge_runtime_state" and not is_hot_flush_deferred_on_persist()
        ):
            self.flush_pending_state_writes()
        eff_ts = round(_safe_float(ts, time.time()) if ts is not None else time.time(), 3)
        with self._store.repositories() as repos:
            repos.settings.upsert_meta_json(key, payload, ts=eff_ts)
            if str(key).strip() == "discarded_colony_coords":
                coords: list[str] = []
                if isinstance(payload, Mapping):
                    coords = [str(k) for k in payload]
                elif isinstance(payload, (list, tuple, set, frozenset)):
                    coords = [str(k) for k in payload]
                repos.colonies.sync_discarded_coords(coords, ts=eff_ts)
        self._bump_change()

    def get_executed_transmitter_actions_in_window(
        self,
        *,
        since_ts: float,
        until_ts: float,
    ) -> list[tuple[float, str, str]]:
        """List executed live `ACTIVATE_TRANSMITTER` rows `(ts, message, reconcile_key)` in window."""
        with self._store.session() as session:
            return query_executed_transmitter_actions_in_window(session, since_ts=since_ts, until_ts=until_ts)

    def get_executed_transmitter_bursts_in_window(
        self,
        *,
        since_ts: float,
        until_ts: float,
    ) -> list[tuple[float, str, str, int, tuple[str, ...]]]:
        """List executed live `ACTIVATE_TRANSMITTER` bursts `(ts, message, rec_key, count, prizes)`."""
        with self._store.session() as session:
            return query_executed_transmitter_bursts_in_window(session, since_ts=since_ts, until_ts=until_ts)


__all__ = [
    "_GatewayCore",
    "_clean_str",
    "_loads_dict",
    "_loads_list",
    "_safe_float",
    "_safe_int",
    "notification_to_dict",
    "server_day_key",
]
