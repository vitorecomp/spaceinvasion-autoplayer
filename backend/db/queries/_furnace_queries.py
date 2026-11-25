"""Blast furnace throttle history and 24-hour toggle count ORM queries."""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.core.catalog import cap_json_int
from backend.db.models import ActionHistory
from backend.db.repos._helpers import clamp_int64, sanitize_text, to_float, to_int


def query_last_throttle_timestamps(session: Session, *, building_id: int = 2) -> dict[int, float]:
    """Return `{planet_id: max_ts}` for executed live `THROTTLE_BUILDING` actions."""
    bid = clamp_int64(to_int(building_id, 2))
    rows = session.execute(
        select(ActionHistory.planet_id, func.max(ActionHistory.ts))
        .where(
            ActionHistory.kind == "THROTTLE_BUILDING",
            ActionHistory.executed == 1,
            ActionHistory.dry_run == 0,
            ActionHistory.planet_id.is_not(None),
            (ActionHistory.target_id == bid) | ActionHistory.target_id.is_(None),
        )
        .group_by(ActionHistory.planet_id)
    ).all()
    out: dict[int, float] = {}
    for row in rows:
        pid = cap_json_int(to_int(row[0], 0))
        if pid > 0:
            out[pid] = to_float(row[1], 0.0)
    return out


def query_last_throttle_events(session: Session, *, building_id: int = 2) -> dict[int, dict[str, object]]:
    """Return `{planet_id: {'ts', 'target_pct', 'reason'}}` for newest executed live throttle per planet."""
    bid = clamp_int64(to_int(building_id, 2))
    rows = session.execute(
        select(
            ActionHistory.planet_id,
            ActionHistory.ts,
            ActionHistory.target_level,
            ActionHistory.reason,
        )
        .where(
            ActionHistory.kind == "THROTTLE_BUILDING",
            ActionHistory.executed == 1,
            ActionHistory.dry_run == 0,
            ActionHistory.planet_id.is_not(None),
            (ActionHistory.target_id == bid) | ActionHistory.target_id.is_(None),
        )
        .order_by(ActionHistory.ts.desc(), ActionHistory.id.desc())
        .limit(500)
    ).all()
    out: dict[int, dict[str, object]] = {}
    for row in rows:
        pid = cap_json_int(to_int(row[0], 0))
        if pid <= 0 or pid in out:
            continue
        out[pid] = {
            "ts": to_float(row[1], 0.0),
            "target_pct": max(0, min(100, to_int(row[2], 0))) if row[2] is not None else None,
            "reason": sanitize_text(row[3] or "", max_len=240),
        }
    return out


def query_furnace_toggles_24h(
    session: Session,
    *,
    since_ts: float,
    building_id: int = 2,
) -> dict[int, int]:
    """Return `{planet_id: count}` of executed live Blast furnace throttles since `since_ts`."""
    bid = clamp_int64(to_int(building_id, 2))
    rows = session.execute(
        select(ActionHistory.planet_id, func.count())
        .where(
            ActionHistory.kind == "THROTTLE_BUILDING",
            ActionHistory.executed == 1,
            ActionHistory.dry_run == 0,
            ActionHistory.planet_id.is_not(None),
            (ActionHistory.target_id == bid) | ActionHistory.target_id.is_(None),
            ActionHistory.ts >= to_float(since_ts, 0.0),
        )
        .group_by(ActionHistory.planet_id)
    ).all()
    out: dict[int, int] = {}
    for row in rows:
        pid = cap_json_int(to_int(row[0], 0))
        cnt = max(0, to_int(row[1], 0))
        if pid > 0 and cnt > 0:
            out[pid] = cnt
    return out


__all__ = [
    "query_furnace_toggles_24h",
    "query_last_throttle_events",
    "query_last_throttle_timestamps",
]
