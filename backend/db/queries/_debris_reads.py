"""Lightweight 2-phase active debris target read queries (scalar rank -> bounded ORM hydration)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.db.dto import SpyTargetRecord
from backend.db.models import SpyTarget
from backend.db.repos._helpers import to_float
from backend.db.repos.intel import spy_target_to_dto


@dataclass(frozen=True, slots=True)
class DebrisCandidateRow:
    """Minimal scalar projection of an active `has_debris=1` target for RPH pre-ranking."""

    coords: str
    is_own_planet: bool
    last_scanned_ts: float


def query_active_debris_candidates(
    session: Session,
    *,
    include_own: bool = False,
) -> tuple[DebrisCandidateRow, ...]:
    """Load only `(coords, is_own_planet, last_scanned_ts)` for active debris rows without JSON parsing."""
    stmt = select(SpyTarget.coords, SpyTarget.is_own_planet, SpyTarget.last_scanned_ts).where(
        SpyTarget.merged_into == "",
        SpyTarget.has_debris == 1,
    )
    if not include_own:
        stmt = stmt.where(SpyTarget.is_own_planet == 0)
    rows = session.execute(stmt.order_by(SpyTarget.last_scanned_ts.desc())).all()
    return tuple(
        DebrisCandidateRow(
            coords=str(r[0] or ""),
            is_own_planet=bool(r[1]),
            last_scanned_ts=to_float(r[2], 0.0),
        )
        for r in rows
    )


def query_spy_targets_by_coords(
    session: Session,
    coords_list: Sequence[str],
) -> dict[str, SpyTargetRecord]:
    """Hydrate full `SpyTargetRecord` DTOs solely for the selected top debris target coordinates."""
    clean_coords = sorted({str(c or "").strip() for c in coords_list if str(c or "").strip()})
    if not clean_coords:
        return {}
    rows = session.execute(select(SpyTarget).where(SpyTarget.coords.in_(clean_coords))).scalars().all()
    return {str(r.coords): spy_target_to_dto(r) for r in rows}


__all__ = [
    "DebrisCandidateRow",
    "query_active_debris_candidates",
    "query_spy_targets_by_coords",
]
