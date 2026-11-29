"""ORM queries for trailing 24h raid count and per-target live `SPY` launch timestamps."""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.core.coords import extract_coords_from_text, normalize_coords
from backend.core.spy_hygiene import SPY_PENDING_HORIZON_SECONDS
from backend.db.models import ActionHistory, RaidHistory
from backend.db.repos._helpers import to_float


def query_raids_24h_count(session: Session, *, now: float) -> int:
    """Return trailing 24h executed attack launch count across `action_history` and `raid_history`."""
    ref = max(0.0, float(now))
    since_24h = max(0.0, ref - 86_400.0)
    ah_count = int(
        session.execute(
            select(func.count(ActionHistory.id)).where(
                ActionHistory.kind == "ATTACK",
                ActionHistory.executed == 1,
                ActionHistory.dry_run == 0,
                ActionHistory.ts >= since_24h,
                ActionHistory.ts <= ref,
            )
        ).scalar_one()
        or 0
    )
    rh_count = int(
        session.execute(
            select(func.count(RaidHistory.id)).where(
                RaidHistory.attacked_ts >= since_24h,
                RaidHistory.attacked_ts <= ref,
            )
        ).scalar_one()
        or 0
    )
    return max(ah_count, rh_count)


def query_recent_spy_launches(
    session: Session,
    *,
    now: float,
    window_seconds: float = SPY_PENDING_HORIZON_SECONDS,
) -> dict[str, float]:
    """Return `{norm_coords: latest_executed_spy_launch_ts}` within `[now - window_seconds, now]`."""
    ref = max(0.0, float(now))
    since = max(0.0, ref - max(0.0, float(window_seconds)))
    rows = session.execute(
        select(ActionHistory.target_name, ActionHistory.reason, ActionHistory.ts)
        .where(
            ActionHistory.kind == "SPY",
            ActionHistory.executed == 1,
            ActionHistory.dry_run == 0,
            ActionHistory.ts >= since,
            ActionHistory.ts <= ref,
        )
        .order_by(ActionHistory.ts.asc(), ActionHistory.id.asc())
    ).all()
    launches: dict[str, float] = {}
    for target_name, reason, raw_ts in rows:
        coords = normalize_coords(extract_coords_from_text(target_name)) or normalize_coords(
            extract_coords_from_text(reason)
        )
        if not coords:
            continue
        ts_f = to_float(raw_ts, 0.0)
        if ts_f > launches.get(coords, 0.0):
            launches[coords] = ts_f
    return launches


def query_spy_hygiene_state(session: Session, *, now: float) -> dict[str, object]:
    """Return `raids_24h` and `recent_spy_launches` summary payload for planner & preflight."""
    return {
        "raids_24h": query_raids_24h_count(session, now=now),
        "recent_spy_launches": query_recent_spy_launches(session, now=now),
    }


__all__ = [
    "query_raids_24h_count",
    "query_recent_spy_launches",
    "query_spy_hygiene_state",
]
