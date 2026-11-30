"""SQLAlchemy startup maintenance queries: `spy_targets` repair and `game_messages` report backfill."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from backend.db.models import (
    GalaxySlot,
    GameMessage,
    MetaEntry,
    PlanetSnapshot,
    SpyReportRecord,
    SpyTarget,
)
from backend.db.queries._startup_backfill import (
    SPY_TARGETS_REPAIR_META_KEY,
    GameMessageBackfillUpdate,
    SpyBackfillUpdate,
    apply_game_message_backfill,
    format_backfill_json,
    probe_spy_repair_current,
    read_spy_repair_watermark,
    rebuild_hot_tables_sql,
    reconcile_spy_targets_from_galaxy_slots,
    stamp_spy_repair_watermark,
)
from backend.db.repos._helpers import (
    clamp_int64,
    normalize_coords,
    parse_coords_gsp,
    round_ts,
    sanitize_text,
    to_float,
    to_int,
)
from backend.db.repos._hot_refresh import refresh_colony_candidates_hot, refresh_galaxy_sectors_hot
from backend.db.repos._target_block_sql import attackable_slot_sql, cant_attack_reason_sql

_POISON_PATTERNS: tuple[str, ...] = (
    "%fleet return%",
    "%flottenrückkehr%",
    "%flottenrueckkehr%",
    "%returning from duty%",
    "%were unloaded%",
    "%the assignment was to:%",
)


@dataclass(frozen=True)
class GameMessageBackfillRow:
    """Minimal `game_messages` row returned for non-destructive parser backfill."""

    id: int
    ingested_ts: float
    msg_uid: str
    server_msg_id: str
    folder_type: str
    category: str
    msg_date_text: str
    sender: str
    subject: str
    coords: str
    body_text: str
    raw_html: str


def _restore_poisoned_target(
    session: Session,
    p_coords: str,
    *,
    is_non_spy_fn: Callable[[str], bool],
) -> bool:
    rep_rows = (
        session.execute(
            select(SpyReportRecord)
            .where(SpyReportRecord.target_coords == p_coords)
            .order_by(SpyReportRecord.ts.desc(), SpyReportRecord.id.desc())
        )
        .scalars()
        .all()
    )
    if not rep_rows or not is_non_spy_fn(str(rep_rows[0].raw_text or "")):
        return False
    valid_rep = next((rr for rr in rep_rows if not is_non_spy_fn(str(rr.raw_text or ""))), None)
    gs_row = session.get(GalaxySlot, p_coords)
    if valid_rep is not None:
        v_is_spacia = 1 if (gs_row.is_spacia if gs_row is not None else valid_rep.is_spacia) else 0
        v_status = (
            sanitize_text(gs_row.status_color) if gs_row is not None else ("yellow" if v_is_spacia else "light_red")
        )
        v_inactive = (
            (1 if gs_row.is_inactive else 0)
            if gs_row is not None
            else (1 if v_is_spacia or v_status == "yellow" else 0)
        )
        v_scanned = max(
            to_float(gs_row.last_scanned_ts, 0.0) if gs_row is not None else 0.0,
            to_float(valid_rep.ts, 0.0),
        )
        session.execute(
            update(SpyTarget)
            .where(SpyTarget.coords == p_coords)
            .values(
                owner=sanitize_text(gs_row.owner) if gs_row is not None else sanitize_text(valid_rep.owner),
                planet_name=sanitize_text(gs_row.planet_name)
                if gs_row is not None
                else sanitize_text(valid_rep.planet_name),
                status_color=v_status,
                is_inactive=v_inactive,
                is_spacia=v_is_spacia,
                has_debris=(1 if gs_row.has_debris else 0) if gs_row is not None else 0,
                pig_iron=clamp_int64(to_int(valid_rep.pig_iron, 0)),
                metal=clamp_int64(to_int(valid_rep.metal, 0)),
                kryptonite=clamp_int64(to_int(valid_rep.kryptonite, 0)),
                spice=clamp_int64(to_int(valid_rep.spice, 0)),
                fleet_json=str(valid_rep.fleet_json or "{}"),
                defense_json=str(valid_rep.defense_json or "{}"),
                dug_in=1 if valid_rep.dug_in else 0,
                last_scanned_ts=v_scanned,
                last_spied_ts=to_float(valid_rep.ts, 0.0),
            )
        )
        return True
    r_status = sanitize_text(gs_row.status_color) if gs_row is not None else "free"
    r_scanned = to_float(gs_row.last_scanned_ts, 0.0) if gs_row is not None else 0.0
    clear_blk = r_status == "free"
    session.execute(
        update(SpyTarget)
        .where(SpyTarget.coords == p_coords)
        .values(
            owner=sanitize_text(gs_row.owner) if gs_row is not None else "",
            planet_name=sanitize_text(gs_row.planet_name) if gs_row is not None else "",
            status_color=r_status,
            is_inactive=(1 if gs_row.is_inactive else 0) if gs_row is not None else 0,
            is_spacia=(1 if gs_row.is_spacia else 0) if gs_row is not None else 0,
            has_debris=(1 if gs_row.has_debris else 0) if gs_row is not None else 0,
            pig_iron=0,
            metal=0,
            kryptonite=0,
            spice=0,
            fleet_json="{}",
            defense_json="{}",
            dug_in=0,
            last_scanned_ts=r_scanned if r_scanned > 0.0 else SpyTarget.last_scanned_ts,
            last_spied_ts=0.0,
            blocked_until_ts=0.0 if clear_blk else SpyTarget.blocked_until_ts,
            block_reason="" if clear_blk else SpyTarget.block_reason,
        )
    )
    return True


def _repair_empty_yellow_and_stale_blocks(session: Session) -> set[str]:
    touched: set[str] = set()
    r1 = (
        session.execute(
            update(SpyTarget)
            .where(
                SpyTarget.owner == "",
                SpyTarget.planet_name == "",
                SpyTarget.is_spacia == 0,
                SpyTarget.status_color == "yellow",
            )
            .values(status_color="free", is_inactive=0)
            .returning(SpyTarget.coords)
        )
        .scalars()
        .all()
    )
    touched.update(str(c) for c in r1 if c)

    cant_atk_cond = cant_attack_reason_sql(SpyTarget.block_reason)
    r2 = (
        session.execute(
            update(SpyTarget)
            .where(
                cant_atk_cond,
                SpyTarget.is_own_planet == 0,
                or_(
                    (
                        (SpyTarget.status_color == "free")
                        & (SpyTarget.owner == "")
                        & (SpyTarget.planet_name == "")
                        & (SpyTarget.is_spacia == 0)
                    ),
                    (
                        (SpyTarget.last_scanned_ts > SpyTarget.last_blocked_ts)
                        & attackable_slot_sql(
                            status_col=SpyTarget.status_color,
                            owner_col=SpyTarget.owner,
                            is_spacia_col=SpyTarget.is_spacia,
                        )
                    ),
                ),
            )
            .values(blocked_until_ts=0.0, block_reason="")
            .returning(SpyTarget.coords)
        )
        .scalars()
        .all()
    )
    touched.update(str(c) for c in r2 if c)
    return touched


def repair_spy_targets_sql(
    session: Session,
    *,
    is_non_spy_fn: Callable[[str], bool],
    ts: float | None = None,
    use_watermark: bool = True,
) -> int:
    """Repair empty yellow slots, stale blocks, poisoned non-spy targets, and hot-table caches incrementally."""
    cur = probe_spy_repair_current(session)
    if not cur.has_targets and cur.max_spy_report_id <= 0:
        return 0
    prev = read_spy_repair_watermark(session) if use_watermark else None
    count_changed = prev is None or prev.target_count != cur.target_count
    galaxy_advanced = prev is None or cur.max_galaxy_scan_ts > prev.max_galaxy_scan_ts
    target_scan_advanced = prev is None or cur.max_target_scan_ts > prev.max_target_scan_ts
    blocked_advanced = prev is None or cur.max_target_blocked_ts > prev.max_target_blocked_ts
    need_targets = count_changed or galaxy_advanced or target_scan_advanced or blocked_advanced
    need_poison = prev is None or cur.max_spy_report_id > prev.max_spy_report_id
    if prev is not None and not need_targets and not need_poison:
        return 0

    touched: set[str] = set()
    if need_targets:
        touched.update(_repair_empty_yellow_and_stale_blocks(session))
    if need_poison:
        p_stmt = (
            select(SpyTarget.coords)
            .distinct()
            .join(SpyReportRecord, SpyReportRecord.target_coords == SpyTarget.coords)
            .where(
                SpyTarget.is_own_planet == 0,
                or_(*(func.lower(SpyReportRecord.raw_text).like(pat) for pat in _POISON_PATTERNS)),
            )
        )
        if prev is not None and prev.max_spy_report_id > 0:
            p_stmt = p_stmt.where(SpyReportRecord.id > prev.max_spy_report_id)
        for raw_c in session.execute(p_stmt).scalars().all():
            p_coords = str(raw_c or "").strip()
            if p_coords and _restore_poisoned_target(session, p_coords, is_non_spy_fn=is_non_spy_fn):
                touched.add(p_coords)
    if count_changed:
        touched.update(reconcile_spy_targets_from_galaxy_slots(session))
    elif prev is not None and (galaxy_advanced or target_scan_advanced):
        touched.update(
            reconcile_spy_targets_from_galaxy_slots(
                session,
                min_scanned_ts=prev.max_galaxy_scan_ts if galaxy_advanced else 0.0,
                min_target_scanned_ts=prev.max_target_scan_ts if target_scan_advanced else 0.0,
            )
        )

    now_ts = round_ts(ts)
    if touched:
        refresh_colony_candidates_hot(session, sorted(touched), ts=now_ts)
        sectors = sorted(
            {
                (gsp[0], gsp[1])
                for c in touched
                if (gsp := parse_coords_gsp(c)) is not None and 1 <= gsp[0] <= 14 and 1 <= gsp[1] <= 400
            }
        )
        if sectors:
            refresh_galaxy_sectors_hot(session, sectors, ts=now_ts)
    if use_watermark:
        final_wm = probe_spy_repair_current(session) if touched else cur
        stamp_spy_repair_watermark(session, final_wm, ts=now_ts)
    return len(touched)


def load_game_messages_for_backfill(
    session: Session,
) -> tuple[int, tuple[GameMessageBackfillRow, ...], frozenset[str]]:
    """Return `(max_id, messages, own_coords)` for rows strictly newer than `reports_backfill_v2`.

    When `reports_backfill_v2` is absent (or `<= 0`), performs the one-time full historical backfill.
    Once stamped at `prev_id > 0`, scans only rows with `GameMessage.id > prev_id` so routine reloads
    after new inbox messages never re-parse thousands of already-backfilled historical HTML rows.
    """
    max_id = to_int(session.execute(select(func.coalesce(func.max(GameMessage.id), 0))).scalar_one(), 0)
    if max_id <= 0:
        return 0, (), frozenset()
    meta_row = session.get(MetaEntry, "reports_backfill_v2")
    prev_id = to_int(meta_row.value, 0) if meta_row is not None else 0
    if prev_id >= max_id:
        return 0, (), frozenset()

    own_coords: set[str] = set()
    for raw_c in session.execute(select(PlanetSnapshot.coords).distinct()).scalars().all():
        if nc := normalize_coords(str(raw_c or "")):
            own_coords.add(nc)
    for raw_c in session.execute(select(SpyTarget.coords).where(SpyTarget.is_own_planet == 1)).scalars().all():
        if nc := normalize_coords(str(raw_c or "")):
            own_coords.add(nc)

    stmt = select(GameMessage).where(~GameMessage.msg_uid.like("id:msg-%"))
    if prev_id > 0:
        stmt = stmt.where(GameMessage.id > prev_id)
    msg_rows = session.execute(stmt.order_by(GameMessage.id.asc())).scalars().all()
    items = tuple(
        GameMessageBackfillRow(
            id=to_int(r.id, 0),
            ingested_ts=to_float(r.ingested_ts, 0.0),
            msg_uid=str(r.msg_uid or ""),
            server_msg_id=str(r.server_msg_id or ""),
            folder_type=str(r.folder_type or ""),
            category=str(r.category or ""),
            msg_date_text=str(r.msg_date_text or ""),
            sender=str(r.sender or ""),
            subject=str(r.subject or ""),
            coords=str(r.coords or ""),
            body_text=str(r.body_text or ""),
            raw_html=str(r.raw_html or ""),
        )
        for r in msg_rows
    )
    return max_id, items, frozenset(own_coords)


__all__ = [
    "SPY_TARGETS_REPAIR_META_KEY",
    "GameMessageBackfillRow",
    "GameMessageBackfillUpdate",
    "SpyBackfillUpdate",
    "apply_game_message_backfill",
    "format_backfill_json",
    "load_game_messages_for_backfill",
    "rebuild_hot_tables_sql",
    "repair_spy_targets_sql",
]
