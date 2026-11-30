"""Set-based PostgreSQL read queries for daily rank watch and long-window pace."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import time

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.core.rank_watch import utc_day_key
from backend.db.dto import RankSnapshotRecord, ToplistSnapshotRecord
from backend.db.models import RankSnapshot, ToplistSnapshot
from backend.db.repos._helpers import clamp_limit
from backend.db.repos._snapshot_inputs import rank_to_dto
from backend.db.repos.toplist import toplist_to_dto


def query_toplist_watch_rows(
    session: Session,
    *,
    point_type: str = "1",
    window_days: int = 15,
    now_ts: float | None = None,
    limit: int = 5000,
) -> tuple[ToplistSnapshotRecord, ...]:
    """Read newest daily `toplist_snapshots` rows within `window_days` UTC, returned oldest first."""
    eff_now = float(now_ts) if (now_ts is not None and now_ts > 0.0) else time.time()
    days = max(1, min(90, int(window_days)))
    cutoff_dt = datetime.fromtimestamp(eff_now, tz=timezone.utc) - timedelta(days=days)
    cutoff_day = utc_day_key(cutoff_dt.timestamp())
    lim = clamp_limit(limit, 5000, max_limit=20000)
    rows = (
        session.execute(
            select(ToplistSnapshot)
            .where(
                ToplistSnapshot.point_type == (str(point_type or "1").strip() or "1"),
                ToplistSnapshot.day_utc >= cutoff_day,
            )
            .order_by(ToplistSnapshot.day_utc.desc(), ToplistSnapshot.rank.desc(), ToplistSnapshot.id.desc())
            .limit(lim)
        )
        .scalars()
        .all()
    )
    return tuple(toplist_to_dto(r) for r in reversed(rows))


def query_rank_watch_own_window(
    session: Session,
    *,
    window_days: int = 15,
    now_ts: float | None = None,
) -> tuple[RankSnapshotRecord, ...]:
    """Read earliest & latest `rank_snapshots` rows with valid `server_points` in the watch window."""
    eff_now = float(now_ts) if (now_ts is not None and now_ts > 0.0) else time.time()
    since_ts = eff_now - float(max(1, min(90, int(window_days)))) * 86_400.0
    bounds = session.execute(
        select(func.min(RankSnapshot.id), func.max(RankSnapshot.id)).where(
            RankSnapshot.ts >= since_ts,
            RankSnapshot.server_points.is_not(None),
        )
    ).first()
    if bounds is None or bounds[0] is None or bounds[1] is None:
        return ()
    ids = sorted({int(bounds[0]), int(bounds[1])})
    rows = (
        session.execute(select(RankSnapshot).where(RankSnapshot.id.in_(ids)).order_by(RankSnapshot.id.asc()))
        .scalars()
        .all()
    )
    return tuple(rank_to_dto(r) for r in rows)


__all__ = ["query_rank_watch_own_window", "query_toplist_watch_rows"]
