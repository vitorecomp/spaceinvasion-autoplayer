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
    raw_rows = session.execute(
        select(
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
        .where(
            ActionHistory.kind.in_(_TRACKED_ACTION_KINDS),
            ActionHistory.executed == 1,
            ActionHistory.dry_run == 0,
            ActionHistory.ts >= fetch_floor,
        )
        .order_by(ActionHistory.ts.asc(), ActionHistory.id.asc())
    ).all()

    out: list[CachedActionRow] = []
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
    frozen = tuple(out)
    _ACTION_WINDOW_CACHE.put(bkey, wm, frozen, floor_ts=fetch_floor)
    return frozen


__all__ = ["CachedActionRow", "load_executed_actions_window"]
