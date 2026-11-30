"""SQLAlchemy ORM repository for append-only daily `internalToplist` snapshots."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import func, insert, select
from sqlalchemy.orm import Session

from backend.core.rank_watch import utc_day_key
from backend.db.dto import ToplistSnapshotRecord
from backend.db.models import ToplistSnapshot
from backend.db.repos._helpers import clamp_int64, clamp_limit, round_ts, sanitize_text, to_int


@dataclass(frozen=True)
class ToplistEntryInput:
    """Validated entry input passed to `ToplistRepository.record_entries`."""

    rank: int
    name: str
    alliance: str
    points: int


def toplist_to_dto(row: ToplistSnapshot) -> ToplistSnapshotRecord:
    """Convert an ORM `ToplistSnapshot` row into a frozen DTO."""
    return ToplistSnapshotRecord(
        id=int(row.id),
        ts=float(row.ts),
        day_utc=str(row.day_utc),
        point_type=str(row.point_type),
        page_place=int(row.page_place),
        rank=int(row.rank),
        name=str(row.name),
        alliance=str(row.alliance),
        points=int(row.points),
    )


class ToplistRepository:
    """Append-only repository for daily server toplist snapshots (`toplist_snapshots`)."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def record_entries(
        self,
        entries: Sequence[ToplistEntryInput],
        *,
        day_utc: str | None = None,
        page_place: int = 0,
        point_type: str = "1",
        ts: float | None = None,
    ) -> int:
        """Batch-append parsed toplist entries for `day_utc` and `page_place` in 1 SQL statement."""
        eff_ts = round_ts(ts)
        eff_day = sanitize_text(day_utc or utc_day_key(eff_ts), max_len=16).strip() or utc_day_key(eff_ts)
        eff_place = max(0, clamp_int64(to_int(page_place, 0)))
        eff_pt = sanitize_text(point_type or "1", max_len=16).strip() or "1"

        payload: list[dict[str, object]] = []
        seen_ranks: set[int] = set()
        for item in entries:
            rk = to_int(item.rank, 0)
            pts = to_int(item.points, -1)
            name_s = sanitize_text(item.name, max_len=160).strip()
            if rk <= 0 or pts < 0 or not name_s or rk in seen_ranks:
                continue
            seen_ranks.add(rk)
            payload.append(
                {
                    "ts": eff_ts,
                    "day_utc": eff_day,
                    "point_type": eff_pt,
                    "page_place": eff_place,
                    "rank": clamp_int64(rk),
                    "name": name_s,
                    "alliance": sanitize_text(item.alliance, max_len=96).strip(),
                    "points": clamp_int64(pts),
                }
            )
        if not payload:
            return 0
        self._session.execute(insert(ToplistSnapshot).values(payload))
        return len(payload)

    def latest_day_utc(self, *, point_type: str = "1") -> str:
        """Return newest recorded `day_utc` string (`YYYY-MM-DD`) or `''` when empty."""
        eff_pt = sanitize_text(point_type or "1", max_len=16).strip() or "1"
        day_val = self._session.execute(
            select(func.max(ToplistSnapshot.day_utc)).where(ToplistSnapshot.point_type == eff_pt)
        ).scalar_one_or_none()
        return str(day_val or "").strip()

    def list_day_entries(
        self,
        day_utc: str,
        *,
        point_type: str = "1",
        limit: int = 500,
    ) -> tuple[ToplistSnapshotRecord, ...]:
        """List stored toplist rows for one UTC calendar day ordered by rank."""
        eff_day = sanitize_text(day_utc, max_len=16).strip()
        eff_pt = sanitize_text(point_type or "1", max_len=16).strip() or "1"
        lim = clamp_limit(limit, 500, max_limit=2000)
        rows = (
            self._session.execute(
                select(ToplistSnapshot)
                .where(ToplistSnapshot.day_utc == eff_day, ToplistSnapshot.point_type == eff_pt)
                .order_by(ToplistSnapshot.rank.asc(), ToplistSnapshot.id.asc())
                .limit(lim)
            )
            .scalars()
            .all()
        )
        return tuple(toplist_to_dto(r) for r in rows)


__all__ = ["ToplistEntryInput", "ToplistRepository", "toplist_to_dto"]
