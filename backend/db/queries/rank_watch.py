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


def query_rank_history_daily(
    session: Session,
    *,
    universe_id: int | None = None,
    limit_days: int = 1095,
) -> tuple[dict[str, object], ...]:
    """Read the latest `rank_snapshots` row per UTC day, ordered oldest-first, capped to `limit_days`."""
    lim = clamp_limit(limit_days, 1095, max_limit=3650)
    filter_uid = (
        universe_id if (isinstance(universe_id, int) and not isinstance(universe_id, bool) and universe_id > 0) else 0
    )
    day_col = func.to_char(func.timezone("UTC", func.to_timestamp(RankSnapshot.ts)), "YYYY-MM-DD")
    row_num = (
        func.row_number()
        .over(
            partition_by=day_col,
            order_by=(RankSnapshot.ts.desc(), RankSnapshot.id.desc()),
        )
        .label("rn")
    )
    base_stmt = select(
        day_col.label("day_utc"),
        RankSnapshot.ts,
        RankSnapshot.server_points,
        RankSnapshot.server_rank,
        RankSnapshot.estimated_points,
        RankSnapshot.pts_per_hr,
        RankSnapshot.spice_value,
        RankSnapshot.planets,
        row_num,
    ).where(RankSnapshot.ts > 0.0, RankSnapshot.ts < 32_503_680_000.0)
    if filter_uid > 0:
        base_stmt = base_stmt.where(RankSnapshot.universe_id.in_((filter_uid, 0)))
    ranked = base_stmt.subquery("rank_daily_latest")
    rows = session.execute(
        select(
            ranked.c.day_utc,
            ranked.c.ts,
            ranked.c.server_points,
            ranked.c.server_rank,
            ranked.c.estimated_points,
            ranked.c.pts_per_hr,
            ranked.c.spice_value,
            ranked.c.planets,
        )
        .where(ranked.c.rn == 1)
        .order_by(ranked.c.day_utc.desc())
        .limit(lim)
    ).all()
    return tuple(
        {
            "day_utc": str(row[0]),
            "ts": float(row[1]),
            "server_points": int(row[2]) if row[2] is not None else None,
            "server_rank": int(row[3]) if row[3] is not None else None,
            "estimated_points": float(row[4]),
            "pts_per_hr": float(row[5]),
            "spice_value": float(row[6]),
            "planets": int(row[7]),
        }
        for row in reversed(rows)
    )


__all__ = ["query_rank_history_daily", "query_rank_watch_own_window", "query_toplist_watch_rows"]
