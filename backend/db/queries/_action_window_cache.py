"""Shared watermark-cached reader over recent executed `action_history` rows."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import json
from types import MappingProxyType

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.db.models import ActionHistory
from backend.db.queries._query_watermark_cache import (
    WatermarkedValueCache,
    query_table_watermark,
    session_bind_key,
)
from backend.db.repos._helpers import to_float, to_int

_LOOKBACK_PAD_S: float = 21_600.0
_STANDARD_FLOOR_LOOKBACK_S: float = 280_800.0  # 78h: covers 72h shipyard/reserve queries + 6h buffer
_EMPTY_DETAILS: Mapping[str, object] = MappingProxyType({})
_TRACKED_ACTION_KINDS: tuple[str, ...] = (
    "ATTACK",
    "BUILD_SHIP",
    "COLONIZE",
    "ESCAPE_FLIGHT",
    "RECYCLE",
    "SPY",
    "STATION",
    "TRANSPORT",
)

_ACTION_WINDOW_CACHE = WatermarkedValueCache()


@dataclass(frozen=True, slots=True)
class CachedActionRow:
    """Normalized immutable projection of one executed `action_history` row."""

    id: int
    ts: float
    kind: str
    priority: str
    planet_id: int | None
    planet_coords: str
    target_id: int | None
    target_name: str
    target_level: int | None
    reason: str
    message: str
    details_json: str
    details: Mapping[str, object]


def _parse_details_readonly(raw: str | None) -> tuple[str, Mapping[str, object]]:
    txt = str(raw or "")
    if not txt.strip():
        return txt, _EMPTY_DETAILS
    try:
        parsed = json.loads(txt)
    except (ValueError, TypeError):
        return txt, _EMPTY_DETAILS
    if isinstance(parsed, dict):
        return txt, MappingProxyType(parsed)
    return txt, _EMPTY_DETAILS


_MAX_INCREMENTAL_ID_GAP: int = 500
_ACTION_SELECT_COLS = (
    ActionHistory.id,
    ActionHistory.ts,
    ActionHistory.kind,
    ActionHistory.priority,
    ActionHistory.planet_id,
    ActionHistory.planet_coords,
    ActionHistory.target_id,
    ActionHistory.target_name,
    ActionHistory.target_level,
    ActionHistory.reason,
    ActionHistory.message,
    ActionHistory.details_json,
)


def _rows_to_cached(raw_rows: object) -> list[CachedActionRow]:
    out: list[CachedActionRow] = []
    if not isinstance(raw_rows, (list, tuple)):
        return out
    for row in raw_rows:
        m = row._mapping
        det_txt, det_map = _parse_details_readonly(m["details_json"])
        out.append(
            CachedActionRow(
                id=to_int(m["id"], 0),
                ts=to_float(m["ts"], 0.0),
                kind=str(m["kind"] or "").upper(),
                priority=str(m["priority"] or "").upper(),
                planet_id=to_int(m["planet_id"], 0) if m["planet_id"] is not None else None,
                planet_coords=str(m["planet_coords"] or ""),
                target_id=to_int(m["target_id"], 0) if m["target_id"] is not None else None,
                target_name=str(m["target_name"] or ""),
                target_level=to_int(m["target_level"], 0) if m["target_level"] is not None else None,
                reason=str(m["reason"] or ""),
                message=str(m["message"] or ""),
                details_json=det_txt,
                details=det_map,
            )
        )
    return out


def _merge_incremental_actions(
    cached_rows: tuple[CachedActionRow, ...],
    new_rows: list[CachedActionRow],
    *,
    cached_floor: float,
    fetch_floor: float,
) -> tuple[tuple[CachedActionRow, ...], float]:
    out_floor = cached_floor
    if fetch_floor > cached_floor + _LOOKBACK_PAD_S:
        merged = [r for r in cached_rows if r.ts >= fetch_floor]
        merged.extend(r for r in new_rows if r.ts >= fetch_floor)
        out_floor = fetch_floor
        merged.sort(key=lambda r: (r.ts, r.id))
        return tuple(merged), out_floor
    if not new_rows:
        return cached_rows, out_floor
    last_ts = cached_rows[-1].ts if cached_rows else float("-inf")
    in_order = True
    prev_ts = last_ts
    for r in new_rows:
        if r.ts < prev_ts:
            in_order = False
            break
        prev_ts = r.ts
    if in_order:
        return (*cached_rows, *new_rows), out_floor
    merged = [*cached_rows, *new_rows]
    merged.sort(key=lambda r: (r.ts, r.id))
    return tuple(merged), out_floor


def load_executed_actions_window(
    session: Session,
    *,
    min_ts: float,
    now: float | None = None,
) -> tuple[CachedActionRow, ...]:
    """Return executed non-dry-run fleet/shipyard rows since `min_ts` ordered `(ts ASC, id ASC)`."""
    req_floor = max(0.0, float(min_ts))
    bkey = session_bind_key(session)
    wm = query_table_watermark(session, ActionHistory.id, ActionHistory.ts)
    if (hit := _ACTION_WINDOW_CACHE.get(bkey, wm, required_floor_ts=req_floor)) is not None:
        return hit  # type: ignore[return-value]

    eff_now = req_floor if now is None else max(0.0, float(now))
    fetch_floor = max(0.0, min(req_floor - _LOOKBACK_PAD_S, eff_now - _STANDARD_FLOOR_LOOKBACK_S))
    if (inc := _ACTION_WINDOW_CACHE.get_incremental(bkey, wm, required_floor_ts=req_floor)) is not None:
        old_wm, cached_floor, cached_val = inc
        if isinstance(cached_val, tuple) and 0 < (wm[1] - old_wm[1]) <= _MAX_INCREMENTAL_ID_GAP:
            delta_raw = session.execute(
                select(*_ACTION_SELECT_COLS)
                .where(
                    ActionHistory.id > old_wm[1],
                    ActionHistory.kind.in_(_TRACKED_ACTION_KINDS),
                    ActionHistory.executed == 1,
                    ActionHistory.dry_run == 0,
                    ActionHistory.ts >= cached_floor,
                )
                .order_by(ActionHistory.ts.asc(), ActionHistory.id.asc())
            ).all()
            frozen, stored_floor = _merge_incremental_actions(
                cached_val,
                _rows_to_cached(delta_raw),
                cached_floor=cached_floor,
                fetch_floor=fetch_floor,
            )
            _ACTION_WINDOW_CACHE.put(bkey, wm, frozen, floor_ts=stored_floor)
            return frozen
    raw_rows = session.execute(
        select(*_ACTION_SELECT_COLS)
        .where(
            ActionHistory.kind.in_(_TRACKED_ACTION_KINDS),
            ActionHistory.executed == 1,
            ActionHistory.dry_run == 0,
            ActionHistory.ts >= fetch_floor,
        )
        .order_by(ActionHistory.ts.asc(), ActionHistory.id.asc())
    ).all()
    frozen = tuple(_rows_to_cached(raw_rows))
    _ACTION_WINDOW_CACHE.put(bkey, wm, frozen, floor_ts=fetch_floor)
    return frozen


__all__ = ["CachedActionRow", "load_executed_actions_window"]
