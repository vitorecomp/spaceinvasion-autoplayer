"""SQLAlchemy startup backfill application and hot-table rebuild queries."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json

from sqlalchemy import case, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from backend.db.models import (
    ColonyCandidateHot,
    EmpirePlanetHot,
    GalaxyScan,
    GalaxySectorHot,
    GalaxySlot,
    GameMessage,
    MetaEntry,
    SpyReportRecord,
    SpyTarget,
)
from backend.db.repos._helpers import (
    clamp_int64,
    dumps_json,
    normalize_coords,
    parse_coords_gsp,
    round_ts,
    sanitize_text,
    to_float,
    to_int,
    to_opt_int,
)
from backend.db.repos._hot_refresh import refresh_colony_candidates_hot, refresh_galaxy_sectors_hot
from backend.db.repos._message_ingest import RecycleReportInput
from backend.db.repos._telemetry_rollups import refresh_loot_recycle
from backend.db.repos.messages import MessagesRepository
from backend.db.repos.raids import BattleReportInput, RaidsRepository


@dataclass(frozen=True)
class GameMessageBackfillUpdate:
    """Re-classified metadata update to apply to one `game_messages` row."""

    row_id: int
    category: str
    coords: str
    body_text: str
    parsed_json: str


@dataclass(frozen=True)
class SpyBackfillUpdate:
    """Structured spy-report field updates parsed from an archived `game_messages` row."""

    server_msg_id: str
    coords: str
    planet_name: str
    pig_iron: int
    metal: int
    kryptonite: int
    spice: int
    buildings_json: str
    fleet_json: str
    defense_json: str
    researches_json: str
    uninhabited_fields: int | None


def _apply_spy_backfill_updates(session: Session, spy_updates: Sequence[SpyBackfillUpdate]) -> None:
    for su in spy_updates:
        if not su.server_msg_id:
            continue
        pname = sanitize_text(su.planet_name, 80)
        pig = clamp_int64(max(0, su.pig_iron))
        met = clamp_int64(max(0, su.metal))
        kry = clamp_int64(max(0, su.kryptonite))
        spi = clamp_int64(max(0, su.spice))
        uninh = to_opt_int(su.uninhabited_fields)
        session.execute(
            update(SpyReportRecord)
            .where(SpyReportRecord.server_msg_id == su.server_msg_id)
            .values(
                planet_name=pname if pname else SpyReportRecord.planet_name,
                pig_iron=pig if pig > 0 else SpyReportRecord.pig_iron,
                metal=met if met > 0 else SpyReportRecord.metal,
                kryptonite=kry if kry > 0 else SpyReportRecord.kryptonite,
                spice=spi if spi > 0 else SpyReportRecord.spice,
                buildings_json=su.buildings_json if su.buildings_json != "{}" else SpyReportRecord.buildings_json,
                fleet_json=su.fleet_json if su.fleet_json != "{}" else SpyReportRecord.fleet_json,
                defense_json=su.defense_json if su.defense_json != "{}" else SpyReportRecord.defense_json,
                researches_json=su.researches_json if su.researches_json != "{}" else SpyReportRecord.researches_json,
                uninhabited_fields=func.coalesce(uninh, SpyReportRecord.uninhabited_fields)
                if uninh is not None
                else SpyReportRecord.uninhabited_fields,
            )
        )
        if su.coords and (pig + met + kry + spi) > 0:
            session.execute(
                update(SpyTarget)
                .where(SpyTarget.coords == su.coords)
                .values(
                    planet_name=case(
                        ((SpyTarget.planet_name == "") & (pname != ""), pname), else_=SpyTarget.planet_name
                    ),
                    pig_iron=case((SpyTarget.pig_iron == 0, pig), else_=SpyTarget.pig_iron),
                    metal=case((SpyTarget.metal == 0, met), else_=SpyTarget.metal),
                    kryptonite=case((SpyTarget.kryptonite == 0, kry), else_=SpyTarget.kryptonite),
                    spice=case((SpyTarget.spice == 0, spi), else_=SpyTarget.spice),
                )
            )


def apply_game_message_backfill(
    session: Session,
    *,
    max_id: int,
    msg_updates: Sequence[GameMessageBackfillUpdate],
    battle_inputs: Sequence[BattleReportInput],
    recycle_inputs: Sequence[RecycleReportInput],
    spy_updates: Sequence[SpyBackfillUpdate],
    ts: float | None = None,
) -> None:
    """Apply parsed backfill updates to `game_messages` and report tables and stamp `reports_backfill_v2`."""
    now_ts = round_ts(ts)
    for upd in msg_updates:
        session.execute(
            update(GameMessage)
            .where(GameMessage.id == upd.row_id)
            .values(
                category=upd.category,
                coords=upd.coords if upd.coords else GameMessage.coords,
                body_text=upd.body_text if upd.body_text else GameMessage.body_text,
                parsed_json=upd.parsed_json if upd.parsed_json != "{}" else GameMessage.parsed_json,
            )
        )
    if battle_inputs:
        RaidsRepository(session).upsert_battle_reports(battle_inputs, ts=now_ts)
    if recycle_inputs:
        MessagesRepository(session).upsert_recycle_reports(recycle_inputs, ts=now_ts)
    if spy_updates:
        _apply_spy_backfill_updates(session, spy_updates)
    if battle_inputs or recycle_inputs:
        refresh_loot_recycle(session, ts=now_ts)
    stmt = pg_insert(MetaEntry).values(key="reports_backfill_v2", value=str(max_id), updated_ts=now_ts)
    session.execute(
        stmt.on_conflict_do_update(
            index_elements=[MetaEntry.key],
            set_={"value": stmt.excluded.value, "updated_ts": stmt.excluded.updated_ts},
        )
    )


def format_backfill_json(payload: object) -> str:
    """Serialize a backfill JSON mapping via the canonical DB JSON serializer."""
    return dumps_json(payload)


def rebuild_hot_tables_sql(session: Session, *, ts: float | None = None) -> dict[str, int]:
    """Idempotently rebuild `colony_candidates_hot` and `galaxy_sector_hot` from source tables."""
    now_ts = round_ts(ts)
    all_coords: set[str] = set()
    sectors: set[tuple[int, int]] = set()
    for raw_c in session.execute(select(GalaxySlot.coords)).scalars().all():
        if nc := normalize_coords(str(raw_c or "")):
            all_coords.add(nc)
            if (gsp := parse_coords_gsp(nc)) is not None and 1 <= gsp[0] <= 14 and 1 <= gsp[1] <= 400:
                sectors.add((gsp[0], gsp[1]))
    for raw_c in session.execute(select(SpyTarget.coords).where(SpyTarget.merged_into == "")).scalars().all():
        if nc := normalize_coords(str(raw_c or "")):
            all_coords.add(nc)
            if (gsp := parse_coords_gsp(nc)) is not None and 1 <= gsp[0] <= 14 and 1 <= gsp[1] <= 400:
                sectors.add((gsp[0], gsp[1]))
    for raw_c in session.execute(select(SpyReportRecord.target_coords).distinct()).scalars().all():
        if nc := normalize_coords(str(raw_c or "")):
            all_coords.add(nc)
    for g, s in session.execute(select(GalaxyScan.galaxy, GalaxyScan.system)).all():
        gi, si = to_int(g, 0), to_int(s, 0)
        if 1 <= gi <= 14 and 1 <= si <= 400:
            sectors.add((gi, si))
    if all_coords:
        refresh_colony_candidates_hot(session, sorted(all_coords), ts=now_ts)
    if sectors:
        refresh_galaxy_sectors_hot(session, sorted(sectors), ts=now_ts)
    emp_cnt = to_int(
        session.execute(
            select(func.count()).select_from(EmpirePlanetHot).where(EmpirePlanetHot.is_active == 1)
        ).scalar_one(),
        0,
    )
    sec_cnt = to_int(session.execute(select(func.count()).select_from(GalaxySectorHot)).scalar_one(), 0)
    col_cnt = to_int(
        session.execute(
            select(func.count()).select_from(ColonyCandidateHot).where(ColonyCandidateHot.is_active == 1)
        ).scalar_one(),
        0,
    )
    return {
        "empire_planets_hot": emp_cnt,
        "galaxy_sector_hot": sec_cnt,
        "colony_candidates_hot": col_cnt,
    }


SPY_TARGETS_REPAIR_META_KEY: str = "spy_targets_repair_v1"


@dataclass(frozen=True)
class SpyRepairWatermark:
    """High-water marks persisted in `meta['spy_targets_repair_v1']` for incremental startup repair."""

    max_spy_report_id: int
    max_galaxy_scan_ts: float
    max_target_scan_ts: float
    max_target_blocked_ts: float
    target_count: int = 0
    has_targets: bool = True


def read_spy_repair_watermark(session: Session) -> SpyRepairWatermark | None:
    """Return the persisted `spy_targets_repair_v1` watermark, or `None` if absent/unparseable."""
    row = session.get(MetaEntry, SPY_TARGETS_REPAIR_META_KEY)
    if row is None or not str(row.value or "").strip():
        return None
    try:
        raw = json.loads(str(row.value))
    except (ValueError, TypeError):
        return None
    if not isinstance(raw, Mapping):
        return None
    return SpyRepairWatermark(
        max_spy_report_id=to_int(raw.get("sr"), 0),
        max_galaxy_scan_ts=to_float(raw.get("gs"), 0.0),
        max_target_scan_ts=to_float(raw.get("st_scan"), 0.0),
        max_target_blocked_ts=to_float(raw.get("st_blk"), 0.0),
        target_count=to_int(raw.get("st_cnt"), -1),
        has_targets=True,
    )


def probe_spy_repair_current(session: Session) -> SpyRepairWatermark:
    """Measure current high-water marks across `spy_reports`, `galaxy_slots`, and `spy_targets`."""
    max_sr = to_int(session.execute(select(func.coalesce(func.max(SpyReportRecord.id), 0))).scalar_one(), 0)
    st_row = session.execute(
        select(
            func.count(SpyTarget.coords),
            func.coalesce(func.max(SpyTarget.last_scanned_ts), 0.0),
            func.coalesce(func.max(SpyTarget.last_blocked_ts), 0.0),
        )
    ).one()
    target_cnt = to_int(st_row[0], 0)
    max_st_scan = round(to_float(st_row[1], 0.0), 3)
    max_st_blk = round(to_float(st_row[2], 0.0), 3)
    max_gs = round(
        to_float(session.execute(select(func.coalesce(func.max(GalaxySlot.last_scanned_ts), 0.0))).scalar_one(), 0.0),
        3,
    )
    return SpyRepairWatermark(
        max_spy_report_id=max_sr,
        max_galaxy_scan_ts=max_gs,
        max_target_scan_ts=max_st_scan,
        max_target_blocked_ts=max_st_blk,
        target_count=target_cnt,
        has_targets=target_cnt > 0,
    )


def stamp_spy_repair_watermark(session: Session, wm: SpyRepairWatermark, *, ts: float | None = None) -> None:
    """Persist `spy_targets_repair_v1` high-water marks atomically in `meta`."""
    payload = dumps_json(
        {
            "sr": int(wm.max_spy_report_id),
            "gs": round(float(wm.max_galaxy_scan_ts), 3),
            "st_scan": round(float(wm.max_target_scan_ts), 3),
            "st_blk": round(float(wm.max_target_blocked_ts), 3),
            "st_cnt": int(wm.target_count),
        }
    )
    stmt = pg_insert(MetaEntry).values(
        key=SPY_TARGETS_REPAIR_META_KEY,
        value=payload,
        updated_ts=round_ts(ts),
    )
    session.execute(
        stmt.on_conflict_do_update(
            index_elements=[MetaEntry.key],
            set_={"value": stmt.excluded.value, "updated_ts": stmt.excluded.updated_ts},
        )
    )


_RECONCILE_STATUSES: tuple[str, ...] = ("free", "blue", "green", "white", "dark_red")


def reconcile_spy_targets_from_galaxy_slots(
    session: Session,
    *,
    min_scanned_ts: float = 0.0,
    min_target_scanned_ts: float = 0.0,
) -> list[str]:
    """Reconcile stale `spy_targets` metadata against newer `galaxy_slots` rows."""
    stmt = (
        select(
            SpyTarget.coords,
            GalaxySlot.owner,
            GalaxySlot.planet_name,
            GalaxySlot.status_color,
            GalaxySlot.is_inactive,
            GalaxySlot.is_spacia,
            GalaxySlot.has_debris,
        )
        .join(GalaxySlot, GalaxySlot.coords == SpyTarget.coords)
        .where(
            SpyTarget.is_own_planet == 0,
            GalaxySlot.last_scanned_ts >= SpyTarget.last_scanned_ts,
            GalaxySlot.status_color.in_(_RECONCILE_STATUSES),
            or_(
                SpyTarget.status_color != GalaxySlot.status_color,
                SpyTarget.owner != GalaxySlot.owner,
                SpyTarget.planet_name != GalaxySlot.planet_name,
                SpyTarget.is_inactive != GalaxySlot.is_inactive,
                SpyTarget.is_spacia != GalaxySlot.is_spacia,
                SpyTarget.has_debris != GalaxySlot.has_debris,
            ),
        )
    )
    if min_scanned_ts > 0.0 and min_target_scanned_ts > 0.0:
        stmt = stmt.where(
            or_(GalaxySlot.last_scanned_ts > min_scanned_ts, SpyTarget.last_scanned_ts > min_target_scanned_ts)
        )
    elif min_scanned_ts > 0.0:
        stmt = stmt.where(GalaxySlot.last_scanned_ts > min_scanned_ts)
    elif min_target_scanned_ts > 0.0:
        stmt = stmt.where(SpyTarget.last_scanned_ts > min_target_scanned_ts)
    rows = session.execute(stmt).all()
    touched: list[str] = []
    for r in rows:
        coords = str(r[0] or "")
        if not coords:
            continue
        session.execute(
            update(SpyTarget)
            .where(SpyTarget.coords == coords)
            .values(
                owner=str(r[1] or ""),
                planet_name=str(r[2] or ""),
                status_color=str(r[3] or "free"),
                is_inactive=to_int(r[4], 0),
                is_spacia=to_int(r[5], 0),
                has_debris=to_int(r[6], 0),
            )
        )
        touched.append(coords)
    return touched


__all__ = [
    "SPY_TARGETS_REPAIR_META_KEY",
    "GameMessageBackfillUpdate",
    "SpyBackfillUpdate",
    "SpyRepairWatermark",
    "apply_game_message_backfill",
    "format_backfill_json",
    "probe_spy_repair_current",
    "read_spy_repair_watermark",
    "rebuild_hot_tables_sql",
    "reconcile_spy_targets_from_galaxy_slots",
    "stamp_spy_repair_watermark",
]
