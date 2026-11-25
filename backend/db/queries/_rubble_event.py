"""Recycle-report query for counting full rubblefield clears during Rubblefields event weeks."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.db.models.messages import RecycleReport
from backend.db.repos._helpers import to_int


def is_full_rubble_report(
    *,
    cargo_capacity: int,
    debris_avail_pig: int,
    debris_avail_metal: int,
    harvested_pig_iron: int,
    harvested_metal: int,
    harvested_kryptonite: int,
    harvested_spice: int,
) -> bool:
    """Return True when a recycle report indicates the entire debris field was emptied."""
    harvested = (
        max(0, harvested_pig_iron) + max(0, harvested_metal) + max(0, harvested_kryptonite) + max(0, harvested_spice)
    )
    if harvested <= 0:
        return False
    avail = max(0, debris_avail_pig) + max(0, debris_avail_metal)
    if avail > 0 and harvested >= avail:
        return True
    return cargo_capacity > 0 and harvested < cargo_capacity


def query_rubble_event_clears_since(session: Session, *, since_ts: float, now: float) -> int:
    """Count full rubblefield clears recorded in `recycle_reports` within `[since_ts, now]`."""
    rows = session.execute(
        select(
            RecycleReport.cargo_capacity,
            RecycleReport.debris_avail_pig,
            RecycleReport.debris_avail_metal,
            RecycleReport.harvested_pig_iron,
            RecycleReport.harvested_metal,
            RecycleReport.harvested_kryptonite,
            RecycleReport.harvested_spice,
        ).where(RecycleReport.ts >= float(since_ts), RecycleReport.ts <= float(now) + 60.0)
    ).all()
    count = 0
    for cap, av_p, av_m, h_p, h_m, h_k, h_s in rows:
        if is_full_rubble_report(
            cargo_capacity=to_int(cap, 0),
            debris_avail_pig=to_int(av_p, 0),
            debris_avail_metal=to_int(av_m, 0),
            harvested_pig_iron=to_int(h_p, 0),
            harvested_metal=to_int(h_m, 0),
            harvested_kryptonite=to_int(h_k, 0),
            harvested_spice=to_int(h_s, 0),
        ):
            count += 1
    return count


__all__ = ["is_full_rubble_report", "query_rubble_event_clears_since"]
