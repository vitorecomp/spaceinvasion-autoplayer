"""Query-layer re-export and window battle-resolution helpers for stub loot fallback."""

from __future__ import annotations

from collections.abc import Callable

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.core.battle_loot_fallback import has_unsplit_battle_loot
from backend.db.models import BattleReport
from backend.db.repos._battle_loot import (
    TargetLootHistoryMap,
    get_latest_target_full_battle_loot,
    load_battle_stub_hourly_buckets,
    load_target_reference_loot_history,
    query_recent_missing_detail_battle_wins,
    resolve_battle_row_with_history,
)
from backend.db.repos._helpers import to_float, to_int


def load_resolved_win_battles_in_window(
    session: Session,
    *,
    fetch_lo: float,
    until_ts: float,
    extract_coords: Callable[[str, str], str],
) -> list[tuple[float, str, str, dict[str, int]]]:
    """Load won `battle_reports` in `[fetch_lo, until_ts+3600]` with fallback splits resolved at read time."""
    br_rows = session.execute(
        select(
            BattleReport.ts,
            BattleReport.target_coords,
            BattleReport.msg_date_text,
            BattleReport.pig_iron,
            BattleReport.metal,
            BattleReport.kryptonite,
            BattleReport.spice,
            BattleReport.raw_text,
            BattleReport.rounds,
            BattleReport.loot_spice_eq,
        )
        .where(
            BattleReport.ts >= fetch_lo,
            BattleReport.ts <= float(until_ts) + 3600.0,
            func.lower(func.trim(BattleReport.outcome)) == "win",
        )
        .order_by(BattleReport.ts.asc(), BattleReport.id.asc())
    ).all()
    stub_coords = {
        extract_coords(str(r[1] or ""), str(r[7] or "")) or str(r[1] or "")
        for r in br_rows
        if has_unsplit_battle_loot(
            rounds=to_int(r[8], 0),
            pig_iron=to_int(r[3], 0),
            metal=to_int(r[4], 0),
            kryptonite=to_int(r[5], 0),
            spice=to_int(r[6], 0),
            loot_spice_eq=to_float(r[9], 0.0),
        )
    }
    hist_map = load_target_reference_loot_history(session, target_coords=stub_coords) if stub_coords else {}
    resolved: list[tuple[float, str, str, dict[str, int]]] = []
    for row in br_rows:
        ts_val = to_float(row[0], 0.0)
        coords = extract_coords(str(row[1] or ""), str(row[7] or ""))
        ep, em, ek, es, _eq, _fb = resolve_battle_row_with_history(
            target_coords=coords or str(row[1] or ""),
            ts=ts_val,
            rounds=to_int(row[8], 0),
            pig_iron=to_int(row[3], 0),
            metal=to_int(row[4], 0),
            kryptonite=to_int(row[5], 0),
            spice=to_int(row[6], 0),
            loot_spice_eq=to_float(row[9], 0.0),
            target_history_map=hist_map,
        )
        res = {"pig_iron": ep, "metal": em, "kryptonite": ek, "spice": es}
        if any(res.values()):
            resolved.append((ts_val, coords, str(row[2] or ""), res))
    return resolved


__all__ = [
    "TargetLootHistoryMap",
    "get_latest_target_full_battle_loot",
    "load_battle_stub_hourly_buckets",
    "load_resolved_win_battles_in_window",
    "load_target_reference_loot_history",
    "query_recent_missing_detail_battle_wins",
    "resolve_battle_row_with_history",
]
