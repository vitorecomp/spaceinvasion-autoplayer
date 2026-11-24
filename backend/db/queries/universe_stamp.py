"""Read-only SQL query inferring the universe_id of an existing unstamped database."""

from __future__ import annotations

from collections.abc import Mapping
import json

from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from backend.db.models.settings import MetaEntry
from backend.db.models.snapshots import (
    EmpirePlanetHot,
    LatestStateHot,
    PlanetSnapshot,
    RankSnapshot,
    StateSnapshot,
)


def _safe_pos_int(raw: object) -> int:
    if isinstance(raw, bool):
        return 0
    if isinstance(raw, int):
        return raw if raw > 0 else 0
    if isinstance(raw, str) and raw.strip().isdigit():
        val = int(raw.strip())
        return val if val > 0 else 0
    return 0


def _safe_ts(raw: object) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return 0.0
    val = float(raw)
    return val if val > 0.0 else 0.0


def query_newest_snapshot_universe(session: Session) -> tuple[int, float] | None:
    """Return `(universe_id, ts)` from the newest snapshot row in an existing database, or `None`.

    Inspects `state_snapshots`, `latest_state_hot`, `planet_snapshots`, `rank_snapshots`,
    `empire_planets_hot`, and `meta['latest_game_state']`, choosing the newest positive
    `universe_id` (breaking equal timestamps by table specificity).
    """
    candidates: list[tuple[float, int, int]] = []

    row_ss = session.execute(
        select(StateSnapshot.universe_id, StateSnapshot.ts)
        .where(StateSnapshot.universe_id > 0)
        .order_by(desc(StateSnapshot.ts), desc(StateSnapshot.id))
        .limit(1)
    ).first()
    if row_ss is not None:
        uid = _safe_pos_int(row_ss[0])
        if uid > 0:
            candidates.append((_safe_ts(row_ss[1]), 5, uid))

    row_lsh = session.execute(
        select(LatestStateHot.universe_id, LatestStateHot.ts)
        .where(LatestStateHot.universe_id > 0)
        .order_by(desc(LatestStateHot.ts))
        .limit(1)
    ).first()
    if row_lsh is not None:
        uid = _safe_pos_int(row_lsh[0])
        if uid > 0:
            candidates.append((_safe_ts(row_lsh[1]), 4, uid))

    row_ps = session.execute(
        select(PlanetSnapshot.universe_id, PlanetSnapshot.ts)
        .where(PlanetSnapshot.universe_id > 0)
        .order_by(desc(PlanetSnapshot.ts), desc(PlanetSnapshot.id))
        .limit(1)
    ).first()
    if row_ps is not None:
        uid = _safe_pos_int(row_ps[0])
        if uid > 0:
            candidates.append((_safe_ts(row_ps[1]), 3, uid))

    row_rs = session.execute(
        select(RankSnapshot.universe_id, RankSnapshot.ts)
        .where(RankSnapshot.universe_id > 0)
        .order_by(desc(RankSnapshot.ts), desc(RankSnapshot.id))
        .limit(1)
    ).first()
    if row_rs is not None:
        uid = _safe_pos_int(row_rs[0])
        if uid > 0:
            candidates.append((_safe_ts(row_rs[1]), 2, uid))

    row_ep = session.execute(
        select(EmpirePlanetHot.universe_id, EmpirePlanetHot.updated_ts)
        .where(EmpirePlanetHot.universe_id > 0)
        .order_by(desc(EmpirePlanetHot.updated_ts))
        .limit(1)
    ).first()
    if row_ep is not None:
        uid = _safe_pos_int(row_ep[0])
        if uid > 0:
            candidates.append((_safe_ts(row_ep[1]), 1, uid))

    if not candidates:
        meta_row = session.execute(
            select(MetaEntry.value).where(MetaEntry.key == "latest_game_state").limit(1)
        ).scalar()
        if isinstance(meta_row, str) and meta_row.strip():
            try:
                parsed: object = json.loads(meta_row)
            except ValueError:
                parsed = None
            if isinstance(parsed, Mapping):
                uid = _safe_pos_int(parsed.get("universe_id"))
                if uid > 0:
                    candidates.append((_safe_ts(parsed.get("timestamp")), 0, uid))

    if not candidates:
        return None
    best_ts, _prio, best_uid = max(candidates, key=lambda item: (item[0], item[1]))
    return (best_uid, best_ts)


__all__ = ["query_newest_snapshot_universe"]
