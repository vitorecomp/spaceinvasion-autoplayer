"""Measured Spacia hourly stock refill query from multi-point spy & battle history."""

from __future__ import annotations

from collections import defaultdict
import statistics
import time

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.db.models.intel import SpyReportRecord
from backend.db.models.messages import BattleReport
from backend.db.repos._helpers import normalize_coords, to_float, to_int

_MIN_REFILL_INTERVAL_S = 1800.0
_MAX_SAMPLES_PER_TARGET = 6


def query_spacia_refill_rph_by_coords(
    session: Session,
    *,
    window_seconds: float = 7 * 86400.0,
    now: float | None = None,
) -> dict[str, float]:
    """Estimate per-Spacia resource refill rate (total resources/hour) from spy deltas + battles."""
    eff_now = to_float(now, -1.0)
    if eff_now < 0.0:
        eff_now = time.time()
    cutoff = eff_now - max(3600.0, float(window_seconds))

    spy_rows = session.execute(
        select(
            SpyReportRecord.target_coords,
            SpyReportRecord.ts,
            SpyReportRecord.pig_iron,
            SpyReportRecord.metal,
            SpyReportRecord.kryptonite,
            SpyReportRecord.spice,
        )
        .where(SpyReportRecord.is_spacia == 1, SpyReportRecord.ts >= cutoff, SpyReportRecord.ts <= eff_now + 60.0)
        .order_by(SpyReportRecord.target_coords.asc(), SpyReportRecord.ts.asc())
    ).all()
    if not spy_rows:
        return {}

    reports_by_coord: dict[str, list[tuple[float, int]]] = defaultdict(list)
    for coords, ts, pi, mt, kr, sp in spy_rows:
        norm = normalize_coords(str(coords or ""))
        ts_f = to_float(ts, 0.0)
        stock = max(0, to_int(pi, 0)) + max(0, to_int(mt, 0)) + max(0, to_int(kr, 0)) + max(0, to_int(sp, 0))
        if norm and ts_f > 0.0:
            reports_by_coord[norm].append((ts_f, stock))

    multi_coords = {c for c, pts in reports_by_coord.items() if len(pts) >= 2}
    if not multi_coords:
        return {}

    battle_rows = session.execute(
        select(
            BattleReport.target_coords,
            BattleReport.ts,
            BattleReport.pig_iron,
            BattleReport.metal,
            BattleReport.kryptonite,
            BattleReport.spice,
        )
        .where(BattleReport.ts >= cutoff, BattleReport.ts <= eff_now + 60.0)
        .order_by(BattleReport.target_coords.asc(), BattleReport.ts.asc())
    ).all()
    battles_by_coord: dict[str, list[tuple[float, int]]] = defaultdict(list)
    for coords, ts, pi, mt, kr, sp in battle_rows:
        norm = normalize_coords(str(coords or ""))
        if norm not in multi_coords:
            continue
        ts_f = to_float(ts, 0.0)
        loot = max(0, to_int(pi, 0)) + max(0, to_int(mt, 0)) + max(0, to_int(kr, 0)) + max(0, to_int(sp, 0))
        if ts_f > 0.0 and loot > 0:
            battles_by_coord[norm].append((ts_f, loot))

    out: dict[str, float] = {}
    for norm in sorted(multi_coords):
        pts = reports_by_coord[norm]
        battles = battles_by_coord.get(norm, [])
        rates: list[float] = []
        anchor_ts, anchor_stock = pts[0]
        for curr_ts, curr_stock in pts[1:]:
            dt = curr_ts - anchor_ts
            if dt < _MIN_REFILL_INTERVAL_S:
                continue
            loot_between = sum(loot for b_ts, loot in battles if anchor_ts < b_ts <= curr_ts)
            gain = float(curr_stock - anchor_stock + loot_between)
            if gain > 0.0:
                rates.append(gain / (dt / 3600.0))
            anchor_ts, anchor_stock = curr_ts, curr_stock
        if rates:
            out[norm] = round(float(statistics.median(rates[-_MAX_SAMPLES_PER_TARGET:])), 2)
    return out
