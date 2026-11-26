"""Runtime storage, JSON serialization, and restart hydration for tracked P0 escapes."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import logging
import threading
from weakref import WeakKeyDictionary

from backend.core.coords import normalize_coords
from backend.core.standing_save import normalize_escape_ships
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import (
    BRIDGE_RUNTIME_ERRORS,
    safe_api_float,
    safe_api_int,
    sanitize_json_dict,
)
from backend.runtime.bridge._hostile_lifecycle import resolve_bridge_now_wall
from backend.runtime.bridge.universe_guard import is_universe_mismatch_blocked

_LOGGER = logging.getLogger(__name__)
ESCAPE_RECALL_LEDGER_META_KEY: str = "escape_recall_ledger"
MAX_ESCAPE_ENTRY_AGE_SECONDS: float = 86400.0


@dataclass
class TrackedP0Escape:
    """In-flight P0 escape flight eligible for auto-recall when its enemy alert is confirmed recalled."""

    entry_key: str
    alert_key: str
    alert_arrival_ts: float
    planet_id: int
    origin_coords: str
    dest_coords: str
    ships: dict[str, int]
    flight_id: str
    launched_ts: float
    resolved_recalled: bool = False
    clear_valid_home_reads: int = 0
    first_clear_home_ts: float = 0.0
    last_clear_home_ts: float = 0.0


@dataclass
class EscapeRecallRuntime:
    entries: dict[str, TrackedP0Escape]
    updated_ts: float = 0.0


ER_LOCK = threading.Lock()
_ER_BY_CTX: WeakKeyDictionary[BridgeContext, EscapeRecallRuntime] = WeakKeyDictionary()


def er_rt(ctx: BridgeContext) -> EscapeRecallRuntime:
    with ER_LOCK:
        rt = _ER_BY_CTX.get(ctx)
        if rt is None:
            rt = EscapeRecallRuntime(entries={})
            _ER_BY_CTX[ctx] = rt
        return rt


def entry_to_dict(ent: TrackedP0Escape) -> dict[str, object]:
    return {
        "entry_key": ent.entry_key,
        "alert_key": ent.alert_key,
        "alert_arrival_ts": round(float(ent.alert_arrival_ts), 3),
        "planet_id": int(ent.planet_id),
        "origin_coords": ent.origin_coords,
        "dest_coords": ent.dest_coords,
        "ships": {str(k): int(v) for k, v in sorted(ent.ships.items()) if int(v) > 0},
        "flight_id": ent.flight_id,
        "launched_ts": round(float(ent.launched_ts), 3),
        "resolved_recalled": bool(ent.resolved_recalled),
        "clear_valid_home_reads": int(ent.clear_valid_home_reads),
        "first_clear_home_ts": round(float(ent.first_clear_home_ts), 3),
        "last_clear_home_ts": round(float(ent.last_clear_home_ts), 3),
    }


def entry_from_mapping(raw: object) -> TrackedP0Escape | None:
    if not isinstance(raw, Mapping):
        return None
    ek = str(raw.get("entry_key") or "").strip()
    ak = str(raw.get("alert_key") or "").strip()
    pid = safe_api_int(raw.get("planet_id"), 0)
    orig = normalize_coords(str(raw.get("origin_coords") or ""))
    dest = normalize_coords(str(raw.get("dest_coords") or ""))
    fid = str(raw.get("flight_id") or "").strip()
    if fid and not fid.isdigit():
        fid = ""
    lts = safe_api_float(raw.get("launched_ts"), 0.0)
    if not ek or not ak or pid <= 0 or not orig or not dest or lts <= 0.0:
        return None
    try:
        ships = normalize_escape_ships(raw.get("ships"))
    except ValueError:
        return None
    return TrackedP0Escape(
        entry_key=ek,
        alert_key=ak,
        alert_arrival_ts=max(0.0, safe_api_float(raw.get("alert_arrival_ts"), 0.0)),
        planet_id=pid,
        origin_coords=orig,
        dest_coords=dest,
        ships=ships,
        flight_id=fid,
        launched_ts=lts,
        resolved_recalled=bool(raw.get("resolved_recalled", False)),
        clear_valid_home_reads=max(0, safe_api_int(raw.get("clear_valid_home_reads"), 0)),
        first_clear_home_ts=max(0.0, safe_api_float(raw.get("first_clear_home_ts"), 0.0)),
        last_clear_home_ts=max(0.0, safe_api_float(raw.get("last_clear_home_ts"), 0.0)),
    )


def prune_entries_locked(entries: dict[str, TrackedP0Escape], eff_now: float) -> bool:
    stale = [k for k, e in entries.items() if (eff_now - e.launched_ts) > MAX_ESCAPE_ENTRY_AGE_SECONDS]
    for k in stale:
        entries.pop(k, None)
    return bool(stale)


def serialize_escape_recall_payload(ctx: BridgeContext, *, now_wall: float | None = None) -> dict[str, object]:
    """Serialize tracked P0 escapes for `bridge_runtime_state` and `meta` persistence."""
    eff_now = resolve_bridge_now_wall(ctx, ctx.last_state, now_wall)
    rt = er_rt(ctx)
    with ER_LOCK:
        prune_entries_locked(rt.entries, eff_now)
        items = [entry_to_dict(e) for e in rt.entries.values()]
        upd = rt.updated_ts
    return {
        ESCAPE_RECALL_LEDGER_META_KEY: {
            "updated_ts": round(float(upd), 3),
            "entries": items,
        }
    }


def persist_escape_ledger(ctx: BridgeContext, eff_now: float) -> None:
    """Persist the tracked P0 escape ledger to PostgreSQL `meta` immediately on transitions."""
    if ctx.db is None or is_universe_mismatch_blocked(ctx):
        return
    payload = serialize_escape_recall_payload(ctx, now_wall=eff_now).get(ESCAPE_RECALL_LEDGER_META_KEY)
    if not isinstance(payload, Mapping):
        return
    try:
        ctx.db.save_meta_json(ESCAPE_RECALL_LEDGER_META_KEY, sanitize_json_dict(dict(payload)), ts=eff_now)
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.debug("Failed to persist escape recall ledger", exc_info=True)


def _pick_freshest_ledger_payload(ctx: BridgeContext, rt_data: Mapping[str, object]) -> Mapping[str, object] | None:
    cands: list[Mapping[str, object]] = []
    raw_rt = rt_data.get(ESCAPE_RECALL_LEDGER_META_KEY)
    if isinstance(raw_rt, Mapping):
        cands.append(raw_rt)
    if ctx.db is not None:
        try:
            raw_meta = ctx.db.load_meta_json(ESCAPE_RECALL_LEDGER_META_KEY)
            if isinstance(raw_meta, Mapping):
                cands.append(raw_meta)
        except BRIDGE_RUNTIME_ERRORS:
            pass
    if not cands:
        return None
    return max(cands, key=lambda d: safe_api_float(d.get("updated_ts"), 0.0))


def hydrate_escape_recall_payload(
    ctx: BridgeContext,
    rt_data: Mapping[str, object],
    *,
    now_wall: float | None = None,
) -> None:
    """Restore tracked P0 escapes across API restarts from `bridge_runtime_state` or `meta`."""
    payload = _pick_freshest_ledger_payload(ctx, rt_data)
    if payload is None:
        return
    eff_now = resolve_bridge_now_wall(ctx, ctx.last_state, now_wall)
    raw_entries = payload.get("entries")
    if not isinstance(raw_entries, Sequence) or isinstance(raw_entries, (str, bytes)):
        return
    loaded: dict[str, TrackedP0Escape] = {}
    for item in raw_entries:
        ent = entry_from_mapping(item)
        if ent is not None and (eff_now - ent.launched_ts) <= MAX_ESCAPE_ENTRY_AGE_SECONDS:
            loaded[ent.entry_key] = ent
    rt = er_rt(ctx)
    with ER_LOCK:
        rt.entries = loaded
        rt.updated_ts = safe_api_float(payload.get("updated_ts"), eff_now)


def emit_escape_recalled_event(
    ctx: BridgeContext,
    *,
    message: str,
    details: dict[str, object],
    eff_now: float,
) -> None:
    """Append one immutable `escape_recalled` row to `runtime_events`."""
    try:
        from backend.runtime.bridge._ledgers_plan_eval import record_runtime_event

        record_runtime_event(
            ctx,
            "escape_recalled",
            source="escape_recall",
            message=message[:240],
            details=details,
            ts=eff_now,
        )
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.debug("Failed to record escape_recalled runtime event", exc_info=True)


__all__ = [
    "ER_LOCK",
    "ESCAPE_RECALL_LEDGER_META_KEY",
    "MAX_ESCAPE_ENTRY_AGE_SECONDS",
    "EscapeRecallRuntime",
    "TrackedP0Escape",
    "emit_escape_recalled_event",
    "entry_from_mapping",
    "entry_to_dict",
    "er_rt",
    "hydrate_escape_recall_payload",
    "persist_escape_ledger",
    "prune_entries_locked",
    "serialize_escape_recall_payload",
]
