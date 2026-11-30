"""Shared base class, type coercions, and Berlin server-day helper for `RuntimeDatabaseGateway`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
import json
import math
import threading
import time
from typing import Protocol

from backend.core.catalog import cap_json_int
from backend.core.catalog.json_sanitize import safe_key
from backend.core.redaction import redact_sensitive, redact_text
from backend.core.transmitter_hold import server_day_key
from backend.db.dto import NotificationRecord
from backend.db.queries._transmitter_reads import (
    query_executed_transmitter_actions_in_window,
    query_executed_transmitter_bursts_in_window,
)
from backend.db.store import DatabaseStore, StoreRepositories
from backend.runtime.bridge._db_gateway_hot import _HotStateGatewayMixin
from backend.runtime.bridge._db_token_scope import (
    NON_CACHE_META_KEYS,
    NON_TELEMETRY_META_KEYS,
    RAID_TARGET_META_KEYS,
    XidTrackState,
    cached_snapshot_xid_state,
    invalidate_cached_snapshot_xid,
    reconcile_external_xids,
    record_own_xid,
)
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


class _GatewayCore(_HotStateGatewayMixin):
    """Shared gateway store handle, monotonic change counter, and meta JSON helpers."""

    _store: DatabaseStore
    _postgres_url: str
    _change_lock: threading.Lock
    _change_counter: int
    _telemetry_counter: int
    _raid_targets_counter: int
    _meta_counter: int
    _telemetry_track: XidTrackState
    _raid_track: XidTrackState
    _meta_track: XidTrackState
    _last_slot_history_sig: tuple[float, tuple[str, ...]] | None
    _last_recorded_exec_action_id: int
    _last_own_planet_coords: frozenset[str] | None = None

    def _bump_change(
        self,
        *,
        telemetry: bool = True,
        raid_targets: bool | None = None,
        meta: bool = False,
    ) -> None:
        eff_raid = bool(telemetry) if raid_targets is None else bool(raid_targets)
        invalidate_cached_snapshot_xid(self._store)
        with self._change_lock:
            self._change_counter += 1
            if telemetry:
                self._telemetry_counter += 1
            if eff_raid:
                self._raid_targets_counter += 1
            if meta:
                self._meta_counter += 1

    def _domain_track(self, domain: str) -> XidTrackState:
        if domain == "telemetry":
            return self._telemetry_track
        if domain == "raid_targets":
            return self._raid_track
        if domain == "meta":
            return self._meta_track
        raise KeyError(domain)

    def _domain_counter_val(self, domain: str) -> int:
        if domain == "telemetry":
            return int(self._telemetry_counter)
        if domain == "raid_targets":
            return int(self._raid_targets_counter)
        if domain == "meta":
            return int(self._meta_counter)
        raise KeyError(domain)

    def _record_own_xid(self, domain: str, xid: int | None) -> None:
        with self._change_lock:
            record_own_xid(self._domain_track(domain), xid)

    def _record_tx_own_xids(self, repos: StoreRepositories) -> None:
        xid = self._store.flush_and_current_xact_id(repos)
        self._record_own_xid("telemetry", xid)
        self._record_own_xid("raid_targets", xid)
        self._record_own_xid("meta", xid)

    def _domain_change_token(self, domain: str) -> tuple[int, int, int]:
        xid_state = cached_snapshot_xid_state(self._store)
        with self._change_lock:
            ext_bumps = reconcile_external_xids(self._domain_track(domain), xid_state)
            return (id(self), self._domain_counter_val(domain), ext_bumps)

    def telemetry_change_token(self) -> tuple[int, int, int]:
        """Return a monotonic telemetry change token unaffected by local config/meta-only writes."""
        return self._domain_change_token("telemetry")

    def raid_targets_change_token(self) -> tuple[int, int, int]:
        """Return a monotonic change token that advances only when raid/intel/colony data changes."""
        return self._domain_change_token("raid_targets")

    def meta_change_token(self) -> tuple[int, int, int]:
        """Return a monotonic meta-table change token unaffected by non-meta/checkpoint writes."""
        return self._domain_change_token("meta")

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
        clean_key = str(key).strip()
        if clean_key in ("discarded_colony_coords", "latest_game_state") or (
            clean_key == "bridge_runtime_state" and not is_hot_flush_deferred_on_persist()
        ):
            self.flush_pending_state_writes()
        eff_ts = round(_safe_float(ts, time.time()) if ts is not None else time.time(), 3)
        is_telemetry = clean_key not in NON_TELEMETRY_META_KEYS
        is_raid = clean_key in RAID_TARGET_META_KEYS
        is_meta = clean_key not in NON_CACHE_META_KEYS
        with self._store.repositories() as repos:
            repos.settings.upsert_meta_json(key, payload, ts=eff_ts)
            if clean_key == "discarded_colony_coords":
                coords: list[str] = []
                if isinstance(payload, Mapping):
                    coords = [str(k) for k in payload]
                elif isinstance(payload, (list, tuple, set, frozenset)):
                    coords = [str(k) for k in payload]
                repos.colonies.sync_discarded_coords(coords, ts=eff_ts)
            self._record_tx_own_xids(repos)
        self._bump_change(telemetry=is_telemetry, raid_targets=is_raid, meta=is_meta)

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


class _ActionRowProto(Protocol):
    @property
    def id(self) -> int: ...

    @property
    def executed(self) -> bool: ...

    @property
    def dry_run(self) -> bool: ...


class _TelemetryHwmRepoProto(Protocol):
    def list_recent_actions(self, *, limit: int = 25) -> Sequence[_ActionRowProto]: ...

    def record_tutorial_progress(
        self,
        *,
        step: int,
        total_steps: int,
        tasks: Sequence[Mapping[str, object]],
        reward_text: str,
        can_complete: bool,
        ts: float,
    ) -> object: ...

    def complete_open_tutorial_steps(self, *, ts: float) -> object: ...


class _TutorialTaskProto(Protocol):
    @property
    def description(self) -> str: ...

    @property
    def category(self) -> str: ...

    @property
    def current(self) -> int: ...

    @property
    def target(self) -> int: ...

    @property
    def completed(self) -> bool: ...


class _TutorialProto(Protocol):
    @property
    def step(self) -> int: ...

    @property
    def total_steps(self) -> int: ...

    @property
    def tasks(self) -> Sequence[_TutorialTaskProto]: ...

    @property
    def reward_text(self) -> str: ...

    @property
    def can_complete(self) -> bool: ...


def sync_snapshot_tutorial_progress(
    telemetry: _TelemetryHwmRepoProto,
    tutorial: _TutorialProto | None,
    now_ts: float,
) -> None:
    """Persist tutorial task state or complete open tutorial steps within the snapshot TX."""
    if tutorial is None:
        telemetry.complete_open_tutorial_steps(ts=now_ts)
        return
    tasks_payload = [
        {
            "description": t.description,
            "category": t.category,
            "current": cap_json_int(_safe_int(t.current, 0)),
            "target": cap_json_int(_safe_int(t.target, 0)),
            "completed": bool(t.completed),
        }
        for t in tutorial.tasks
    ]
    telemetry.record_tutorial_progress(
        step=int(tutorial.step),
        total_steps=int(tutorial.total_steps),
        tasks=tasks_payload,
        reward_text=str(tutorial.reward_text),
        can_complete=bool(tutorial.can_complete),
        ts=now_ts,
    )


def attach_escape_snapshot_hwm(
    telemetry: _TelemetryHwmRepoProto,
    latest_meta: dict[str, object],
    recorded_exec_action_id: int,
    now_ts: float,
) -> None:
    """Embed `escape_snapshot_hwm` inside `latest_meta` atomically before persisting `latest_game_state`."""
    recent = telemetry.list_recent_actions(limit=10)
    db_exec_id = max((int(r.id) for r in recent if r.executed and not r.dry_run), default=0)
    hwm_id = max(int(recorded_exec_action_id) if recorded_exec_action_id > 0 else 0, db_exec_id)
    if hwm_id > 0:
        latest_meta["escape_snapshot_hwm"] = {"action_id": hwm_id, "ts": now_ts}


__all__ = [
    "_GatewayCore",
    "_clean_str",
    "_loads_dict",
    "_loads_list",
    "_safe_float",
    "_safe_int",
    "attach_escape_snapshot_hwm",
    "notification_to_dict",
    "server_day_key",
    "sync_snapshot_tutorial_progress",
]
