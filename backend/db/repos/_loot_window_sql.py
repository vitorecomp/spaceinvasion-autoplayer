"""Single-statement SQLAlchemy helpers for `loot_recycle_hourly` window reads and battle-stub overlay."""

from __future__ import annotations

from sqlalchemy import BigInteger, Float, Integer, cast, exists, func, literal, select, union_all
from sqlalchemy.orm import Session, aliased

from backend.core.battle_loot_fallback import has_unsplit_battle_loot
from backend.core.coords import normalize_coords
from backend.db.dto import LootRecycleHourlyRecord
from backend.db.models import BattleReport, LootRecycleHourly
from backend.db.repos._battle_loot import (
    TargetLootHistoryMap,
    load_target_reference_loot_history,
    resolve_battle_row_with_history,
)
from backend.db.repos._helpers import to_float, to_int

StubBucket = tuple[float, float, float, float, float, int]
RowTuple = tuple[object, ...]


def empty_loot_bucket_dto(hb: int) -> LootRecycleHourlyRecord:
    """Return a zeroed `LootRecycleHourlyRecord` for `hb`."""
    return LootRecycleHourlyRecord(
        hour_bucket=hb,
        stolen_pig_iron=0.0,
        stolen_metal=0.0,
        stolen_kryptonite=0.0,
        stolen_spice=0.0,
        stolen_total=0.0,
        recycled_pig_iron=0.0,
        recycled_metal=0.0,
        recycled_kryptonite=0.0,
        recycled_spice=0.0,
        recycled_total=0.0,
        attack_count=0,
        recycle_count=0,
        updated_at=0.0,
    )


def _hourly_row_to_dto(vals: RowTuple) -> LootRecycleHourlyRecord:
    return LootRecycleHourlyRecord(
        hour_bucket=int(to_int(vals[1], 0)),
        stolen_pig_iron=round(to_float(vals[2], 0.0), 1),
        stolen_metal=round(to_float(vals[3], 0.0), 1),
        stolen_kryptonite=round(to_float(vals[4], 0.0), 1),
        stolen_spice=round(to_float(vals[5], 0.0), 1),
        stolen_total=round(to_float(vals[6], 0.0), 1),
        recycled_pig_iron=round(to_float(vals[7], 0.0), 1),
        recycled_metal=round(to_float(vals[8], 0.0), 1),
        recycled_kryptonite=round(to_float(vals[9], 0.0), 1),
        recycled_spice=round(to_float(vals[10], 0.0), 1),
        recycled_total=round(to_float(vals[11], 0.0), 1),
        attack_count=max(0, int(to_int(vals[12], 0))),
        recycle_count=max(0, int(to_int(vals[13], 0))),
        updated_at=round(to_float(vals[14], 0.0), 3),
    )


def overlay_stub_loot_dto(dto: LootRecycleHourlyRecord, stub_info: StubBucket | None) -> LootRecycleHourlyRecord:
    """Add only the missing un-rebuilt stub gap to `dto` (zero double-counting)."""
    if stub_info is None:
        return dto
    booked_raw, sp, sm, sk, ss, stub_cnt = stub_info
    stub_raw = sp + sm + sk + ss
    if stub_raw <= 0.0:
        return dto
    gap = max(0.0, (booked_raw + stub_raw) - dto.stolen_total)
    if gap <= 1.0:
        return dto
    scale = min(1.0, gap / stub_raw)
    np = round(dto.stolen_pig_iron + sp * scale, 1)
    nm = round(dto.stolen_metal + sm * scale, 1)
    nk = round(dto.stolen_kryptonite + sk * scale, 1)
    ns = round(dto.stolen_spice + ss * scale, 1)
    return LootRecycleHourlyRecord(
        hour_bucket=dto.hour_bucket,
        stolen_pig_iron=np,
        stolen_metal=nm,
        stolen_kryptonite=nk,
        stolen_spice=ns,
        stolen_total=round(np + nm + nk + ns, 1),
        recycled_pig_iron=dto.recycled_pig_iron,
        recycled_metal=dto.recycled_metal,
        recycled_kryptonite=dto.recycled_kryptonite,
        recycled_spice=dto.recycled_spice,
        recycled_total=dto.recycled_total,
        attack_count=max(dto.attack_count, stub_cnt),
        recycle_count=dto.recycle_count,
        updated_at=dto.updated_at,
    )


def _compute_stub_buckets(b_rows: list[RowTuple], r_rows: list[RowTuple]) -> dict[int, StubBucket]:
    if not b_rows:
        return {}
    has_stub = any(
        has_unsplit_battle_loot(
            rounds=max(0, to_int(r[12], 0)),
            pig_iron=max(0, to_int(r[2], 0)),
            metal=max(0, to_int(r[3], 0)),
            kryptonite=max(0, to_int(r[4], 0)),
            spice=max(0, to_int(r[5], 0)),
            loot_spice_eq=to_float(r[6], 0.0),
        )
        for r in b_rows
    )
    if not has_stub:
        return {}
    hist_map: TargetLootHistoryMap = {}
    for rr in sorted(r_rows, key=lambda x: (to_float(x[14], 0.0), to_int(x[1], 0))):
        nc = normalize_coords(str(rr[15] or ""))
        ts_val = to_float(rr[14], 0.0)
        if nc and ts_val > 0.0:
            counts = (
                max(0, to_int(rr[2], 0)),
                max(0, to_int(rr[3], 0)),
                max(0, to_int(rr[4], 0)),
                max(0, to_int(rr[5], 0)),
            )
            if sum(counts) > 0:
                hist_map.setdefault(nc, []).append((ts_val, counts))
    per_hb: dict[int, list[float]] = {}
    for r in sorted(b_rows, key=lambda x: (to_float(x[14], 0.0), to_int(x[1], 0))):
        ts_val = to_float(r[14], 0.0)
        if ts_val <= 0.0:
            continue
        hb = int(ts_val // 3600.0) * 3600
        rnd = max(0, to_int(r[12], 0))
        pig, met, kry, spi = (
            max(0, to_int(r[2], 0)),
            max(0, to_int(r[3], 0)),
            max(0, to_int(r[4], 0)),
            max(0, to_int(r[5], 0)),
        )
        acc = per_hb.setdefault(hb, [0.0, 0.0, 0.0, 0.0, 0.0, 0.0])
        if pig > 0 or met > 0 or kry > 0 or spi > 0:
            acc[0] += float(pig + met + kry + spi)
            continue
        ep, em, ek, es, _seq, used_fb = resolve_battle_row_with_history(
            target_coords=str(r[15] or ""),
            ts=ts_val,
            rounds=rnd,
            pig_iron=pig,
            metal=met,
            kryptonite=kry,
            spice=spi,
            loot_spice_eq=to_float(r[6], 0.0),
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


def load_loot_recycle_window_single_query(
    session: Session,
    *,
    start_bucket: int,
    end_bucket: int,
) -> tuple[dict[int, LootRecycleHourlyRecord], dict[int, StubBucket]]:
    """Fetch `loot_recycle_hourly` rows and unsplit battle stub deltas in exactly 1 SQL statement."""
    win_end = float(end_bucket + 3600)
    stub_br = aliased(BattleReport)
    q_hourly = select(
        literal("h").label("rec_kind"),
        cast(LootRecycleHourly.hour_bucket, BigInteger).label("bucket"),
        cast(LootRecycleHourly.stolen_pig_iron, Float).label("v1"),
        cast(LootRecycleHourly.stolen_metal, Float).label("v2"),
        cast(LootRecycleHourly.stolen_kryptonite, Float).label("v3"),
        cast(LootRecycleHourly.stolen_spice, Float).label("v4"),
        cast(LootRecycleHourly.stolen_total, Float).label("v5"),
        cast(LootRecycleHourly.recycled_pig_iron, Float).label("v6"),
        cast(LootRecycleHourly.recycled_metal, Float).label("v7"),
        cast(LootRecycleHourly.recycled_kryptonite, Float).label("v8"),
        cast(LootRecycleHourly.recycled_spice, Float).label("v9"),
        cast(LootRecycleHourly.recycled_total, Float).label("v10"),
        cast(LootRecycleHourly.attack_count, Integer).label("c1"),
        cast(LootRecycleHourly.recycle_count, Integer).label("c2"),
        cast(LootRecycleHourly.updated_at, Float).label("t1"),
        literal("").label("s1"),
    ).where(LootRecycleHourly.hour_bucket >= int(start_bucket), LootRecycleHourly.hour_bucket <= int(end_bucket))
    q_battles = select(
        literal("b"),
        cast(BattleReport.id, BigInteger),
        cast(BattleReport.pig_iron, Float),
        cast(BattleReport.metal, Float),
        cast(BattleReport.kryptonite, Float),
        cast(BattleReport.spice, Float),
        cast(BattleReport.loot_spice_eq, Float),
        cast(literal(0.0), Float),
        cast(literal(0.0), Float),
        cast(literal(0.0), Float),
        cast(literal(0.0), Float),
        cast(literal(0.0), Float),
        cast(BattleReport.rounds, Integer),
        cast(literal(0), Integer),
        cast(BattleReport.ts, Float),
        func.coalesce(BattleReport.target_coords, ""),
    ).where(BattleReport.ts >= float(start_bucket), BattleReport.ts < win_end)
    q_refs = select(
        literal("r"),
        cast(BattleReport.id, BigInteger),
        cast(BattleReport.pig_iron, Float),
        cast(BattleReport.metal, Float),
        cast(BattleReport.kryptonite, Float),
        cast(BattleReport.spice, Float),
        cast(literal(0.0), Float),
        cast(literal(0.0), Float),
        cast(literal(0.0), Float),
        cast(literal(0.0), Float),
        cast(literal(0.0), Float),
        cast(literal(0.0), Float),
        cast(BattleReport.rounds, Integer),
        cast(literal(0), Integer),
        cast(BattleReport.ts, Float),
        func.coalesce(BattleReport.target_coords, ""),
    ).where(
        BattleReport.rounds > 0,
        (BattleReport.pig_iron + BattleReport.metal + BattleReport.kryptonite + BattleReport.spice) > 0,
        exists(
            select(literal(1))
            .select_from(stub_br)
            .where(
                stub_br.ts >= float(start_bucket),
                stub_br.ts < win_end,
                stub_br.rounds == 0,
                (stub_br.pig_iron + stub_br.metal + stub_br.kryptonite + stub_br.spice) == 0,
                func.coalesce(stub_br.loot_spice_eq, 0.0) > 0.0,
            )
        ),
    )
    by_bucket: dict[int, LootRecycleHourlyRecord] = {}
    b_rows: list[RowTuple] = []
    r_rows: list[RowTuple] = []
    for row in session.execute(union_all(q_hourly, q_battles, q_refs)).all():
        vals = tuple(row)
        kind = str(vals[0] or "")
        if kind == "h":
            dto = _hourly_row_to_dto(vals)
            by_bucket[dto.hour_bucket] = dto
        elif kind == "b":
            b_rows.append(vals)
        elif kind == "r":
            r_rows.append(vals)
    return by_bucket, _compute_stub_buckets(b_rows, r_rows)


def accumulate_battle_hourly_buckets(session: Session) -> dict[int, list[float]]:
    """Aggregate battle report loot into hourly buckets using read-time fallback splits."""
    b_rows = session.execute(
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
        .where(BattleReport.ts > 0)
        .order_by(BattleReport.ts.asc(), BattleReport.id.asc())
    ).all()
    stub_coords = {
        str(r[0] or "")
        for r in b_rows
        if has_unsplit_battle_loot(
            rounds=to_int(r[2], 0),
            pig_iron=to_int(r[3], 0),
            metal=to_int(r[4], 0),
            kryptonite=to_int(r[5], 0),
            spice=to_int(r[6], 0),
            loot_spice_eq=to_float(r[7], 0.0),
        )
    }
    hist_map = load_target_reference_loot_history(session, target_coords=stub_coords) if stub_coords else {}
    buckets: dict[int, list[float]] = {}
    for tc, b_ts_raw, rnd, pig, met, kry, spi, speq in b_rows:
        b_ts = to_float(b_ts_raw, 0.0)
        if b_ts <= 0.0:
            continue
        hb = int(b_ts // 3600.0) * 3600
        ep, em, ek, es, _seq, _fb = resolve_battle_row_with_history(
            target_coords=str(tc or ""),
            ts=b_ts,
            rounds=to_int(rnd, 0),
            pig_iron=to_int(pig, 0),
            metal=to_int(met, 0),
            kryptonite=to_int(kry, 0),
            spice=to_int(spi, 0),
            loot_spice_eq=to_float(speq, 0.0),
            target_history_map=hist_map,
        )
        acc = buckets.setdefault(hb, [0.0] * 10)
        acc[0] += float(ep)
        acc[1] += float(em)
        acc[2] += float(ek)
        acc[3] += float(es)
        acc[8] += 1.0
    return buckets


__all__ = [
    "StubBucket",
    "accumulate_battle_hourly_buckets",
    "empty_loot_bucket_dto",
    "load_loot_recycle_window_single_query",
    "overlay_stub_loot_dto",
]
