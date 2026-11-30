"""Single-source DB resolution of unsplit collapsed battle stubs without rewriting history."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from backend.core.battle_loot_fallback import (
    has_unsplit_battle_loot,
    is_missing_detail_battle_win,
    resolve_battle_loot_counts,
    select_target_reference_counts,
)
from backend.core.coords import normalize_coords
from backend.db.dto.combat import BattleReportRecord
from backend.db.dto.serializers import battle_report_to_dict
from backend.db.models import BattleReport
from backend.db.repos._helpers import clamp_int64, to_float, to_int

TargetLootHistoryMap = dict[str, list[tuple[float, tuple[int, int, int, int]]]]


def serialize_battle_reports_with_fallback(
    session: Session,
    rows: Iterable[BattleReportRecord],
) -> list[dict[str, object]]:
    """Serialize `BattleReportRecord` DTOs, resolving unsplit stub loot without DB writes."""
    recs = list(rows)
    stub_coords = {
        rec.target_coords
        for rec in recs
        if has_unsplit_battle_loot(
            rounds=rec.rounds,
            pig_iron=rec.pig_iron,
            metal=rec.metal,
            kryptonite=rec.kryptonite,
            spice=rec.spice,
            loot_spice_eq=rec.loot_spice_eq,
        )
    }
    hist_map = load_target_reference_loot_history(session, target_coords=stub_coords) if stub_coords else {}
    out: list[dict[str, object]] = []
    for rec in recs:
        item = battle_report_to_dict(rec)
        ep, em, ek, es, eq, used_fb = resolve_battle_row_with_history(
            target_coords=rec.target_coords,
            ts=rec.ts,
            rounds=rec.rounds,
            pig_iron=rec.pig_iron,
            metal=rec.metal,
            kryptonite=rec.kryptonite,
            spice=rec.spice,
            loot_spice_eq=rec.loot_spice_eq,
            target_history_map=hist_map,
        )
        if used_fb:
            item["loot"] = {
                "pig_iron": ep,
                "metal": em,
                "kryptonite": ek,
                "spice": es,
                "spice_eq": eq,
            }
            item["detail_missing"] = True
        elif rec.rounds <= 0 and "[detail_missing:" in (rec.raw_text or ""):
            item["detail_missing"] = True
        out.append(item)
    return out


def load_target_reference_loot_history(
    session: Session,
    target_coords: Iterable[str] | None = None,
) -> TargetLootHistoryMap:
    """Load chronological full 4-resource battle loot vectors indexed by normalized target coords."""
    stmt = select(
        BattleReport.target_coords,
        BattleReport.ts,
        BattleReport.pig_iron,
        BattleReport.metal,
        BattleReport.kryptonite,
        BattleReport.spice,
    ).where(
        BattleReport.target_coords != "",
        BattleReport.rounds > 0,
        or_(
            BattleReport.pig_iron > 0,
            BattleReport.metal > 0,
            BattleReport.kryptonite > 0,
            BattleReport.spice > 0,
        ),
    )
    if target_coords is not None:
        coords_clean = sorted({nc for raw in target_coords if (nc := normalize_coords(str(raw or "")))})
        if not coords_clean:
            return {}
        stmt = stmt.where(BattleReport.target_coords.in_(coords_clean))
    rows = session.execute(stmt.order_by(BattleReport.ts.asc(), BattleReport.id.asc())).all()
    out: TargetLootHistoryMap = defaultdict(list)
    for tc, ts_v, pig, met, kry, spi in rows:
        nc = normalize_coords(str(tc or ""))
        if not nc:
            continue
        counts = (
            clamp_int64(max(0, to_int(pig, 0))),
            clamp_int64(max(0, to_int(met, 0))),
            clamp_int64(max(0, to_int(kry, 0))),
            clamp_int64(max(0, to_int(spi, 0))),
        )
        if sum(counts) > 0:
            out[nc].append((to_float(ts_v, 0.0), counts))
    return dict(out)


def get_latest_target_full_battle_loot(
    session: Session,
    target_coords: str,
) -> tuple[int, int, int, int] | None:
    """Return `(pig, metal, kry, spice)` from the newest full battle report for `target_coords`."""
    nc = normalize_coords(str(target_coords or ""))
    if not nc:
        return None
    row = session.execute(
        select(
            BattleReport.pig_iron,
            BattleReport.metal,
            BattleReport.kryptonite,
            BattleReport.spice,
        )
        .where(
            BattleReport.target_coords == nc,
            BattleReport.rounds > 0,
            or_(
                BattleReport.pig_iron > 0,
                BattleReport.metal > 0,
                BattleReport.kryptonite > 0,
                BattleReport.spice > 0,
            ),
        )
        .order_by(BattleReport.ts.desc(), BattleReport.id.desc())
        .limit(1)
    ).first()
    if row is None:
        return None
    counts = (
        clamp_int64(max(0, to_int(row[0], 0))),
        clamp_int64(max(0, to_int(row[1], 0))),
        clamp_int64(max(0, to_int(row[2], 0))),
        clamp_int64(max(0, to_int(row[3], 0))),
    )
    return counts if sum(counts) > 0 else None


def resolve_battle_row_with_history(
    *,
    target_coords: str,
    ts: float,
    rounds: int,
    pig_iron: int | float,
    metal: int | float,
    kryptonite: int | float,
    spice: int | float,
    loot_spice_eq: float | None,
    target_history_map: Mapping[str, list[tuple[float, tuple[int, int, int, int]]]],
) -> tuple[int, int, int, int, float, bool]:
    """Resolve one `BattleReport` row's 4-resource split, falling back when unexpanded (`rounds=0`)."""
    nc = normalize_coords(str(target_coords or ""))
    ref_counts: tuple[int, int, int, int] | None = None
    if has_unsplit_battle_loot(
        rounds=rounds,
        pig_iron=pig_iron,
        metal=metal,
        kryptonite=kryptonite,
        spice=spice,
        loot_spice_eq=loot_spice_eq,
    ):
        hist = target_history_map.get(nc, ()) if nc else ()
        if hist:
            ref_counts = select_target_reference_counts(hist, before_ts=ts)
    return resolve_battle_loot_counts(
        rounds=rounds,
        pig_iron=pig_iron,
        metal=metal,
        kryptonite=kryptonite,
        spice=spice,
        loot_spice_eq=loot_spice_eq,
        reference_counts=ref_counts,
    )


def load_battle_stub_hourly_buckets(
    session: Session,
    *,
    start_ts: float,
    end_ts_excl: float,
) -> dict[int, tuple[float, float, float, float, float, int]]:
    """Compute per-hour `(booked_raw, stub_pig, stub_met, stub_kry, stub_spi, stub_attacks)` without mutating PG."""
    stub_rows = session.execute(
        select(
            BattleReport.target_coords,
            BattleReport.ts,
            BattleReport.rounds,
            BattleReport.pig_iron,
            BattleReport.metal,
            BattleReport.kryptonite,
            BattleReport.spice,
            BattleReport.loot_spice_eq,
        )
        .where(
            BattleReport.ts >= float(start_ts),
            BattleReport.ts < float(end_ts_excl),
        )
        .order_by(BattleReport.ts.asc(), BattleReport.id.asc())
    ).all()
    if not stub_rows:
        return {}
    stub_coords = {
        str(r[0] or "")
        for r in stub_rows
        if has_unsplit_battle_loot(
            rounds=to_int(r[2], 0),
            pig_iron=to_int(r[3], 0),
            metal=to_int(r[4], 0),
            kryptonite=to_int(r[5], 0),
            spice=to_int(r[6], 0),
            loot_spice_eq=to_float(r[7], 0.0),
        )
    }
    if not stub_coords:
        return {}

    hist_map = load_target_reference_loot_history(session, target_coords=stub_coords)
    per_hb: dict[int, list[float]] = {}
    for tc, rts, r_rounds, r_pig, r_met, r_kry, r_spi, r_speq in stub_rows:
        ts_val = to_float(rts, 0.0)
        if ts_val <= 0.0:
            continue
        hb = int(ts_val // 3600.0) * 3600
        rnd = max(0, to_int(r_rounds, 0))
        pig = max(0, to_int(r_pig, 0))
        met = max(0, to_int(r_met, 0))
        kry = max(0, to_int(r_kry, 0))
        spi = max(0, to_int(r_spi, 0))
        acc = per_hb.setdefault(hb, [0.0, 0.0, 0.0, 0.0, 0.0, 0.0])
        if pig > 0 or met > 0 or kry > 0 or spi > 0:
            acc[0] += float(pig + met + kry + spi)
            continue
        ep, em, ek, es, _seq, used_fb = resolve_battle_row_with_history(
            target_coords=str(tc or ""),
            ts=ts_val,
            rounds=rnd,
            pig_iron=pig,
            metal=met,
            kryptonite=kry,
            spice=spi,
            loot_spice_eq=to_float(r_speq, 0.0),
            target_history_map=hist_map,
        )
        if used_fb:
            acc[1] += float(ep)
            acc[2] += float(em)
            acc[3] += float(ek)
            acc[4] += float(es)
            acc[5] += 1.0
    return {
        hb: (v[0], v[1], v[2], v[3], v[4], int(v[5])) for hb, v in per_hb.items() if (v[1] + v[2] + v[3] + v[4]) > 0.0
    }


def query_recent_missing_detail_battle_wins(
    session: Session,
    *,
    since_ts: float,
    now_ts: float,
) -> tuple[int, float, tuple[str, ...], float | None]:
    """Return `(count, loot_spice_eq_sum, sample_server_msg_ids, newest_ts)` for 0-booked-loot wins."""
    rows = session.execute(
        select(
            BattleReport.server_msg_id,
            BattleReport.ts,
            BattleReport.outcome,
            BattleReport.rounds,
            BattleReport.pig_iron,
            BattleReport.metal,
            BattleReport.kryptonite,
            BattleReport.spice,
            BattleReport.loot_spice_eq,
            BattleReport.raw_text,
        )
        .where(BattleReport.ts >= float(since_ts), BattleReport.ts <= float(now_ts))
        .order_by(BattleReport.ts.asc(), BattleReport.id.asc())
    ).all()
    count = 0
    speq_sum = 0.0
    sample_ids: list[str] = []
    newest_ts: float | None = None
    for row in rows:
        sid, ts_v, outcome, rnd, pig, met, kry, spi, speq, raw_t = (
            row[0],
            row[1],
            row[2],
            row[3],
            row[4],
            row[5],
            row[6],
            row[7],
            row[8],
            row[9],
        )
        if not is_missing_detail_battle_win(
            outcome=str(outcome or ""),
            rounds=to_int(rnd, 0),
            pig_iron=to_int(pig, 0),
            metal=to_int(met, 0),
            kryptonite=to_int(kry, 0),
            spice=to_int(spi, 0),
            raw_text=str(raw_t or ""),
        ):
            continue
        count += 1
        speq_sum += max(0.0, to_float(speq, 0.0))
        ts_f = to_float(ts_v, 0.0)
        if ts_f > 0.0 and (newest_ts is None or ts_f > newest_ts):
            newest_ts = ts_f
        clean_sid = str(sid or "").strip()
        if clean_sid and len(sample_ids) < 6:
            sample_ids.append(clean_sid)
    return (count, round(speq_sum, 3), tuple(sample_ids), newest_ts)


__all__ = [
    "TargetLootHistoryMap",
    "get_latest_target_full_battle_loot",
    "load_battle_stub_hourly_buckets",
    "load_target_reference_loot_history",
    "query_recent_missing_detail_battle_wins",
    "resolve_battle_row_with_history",
    "serialize_battle_reports_with_fallback",
]
