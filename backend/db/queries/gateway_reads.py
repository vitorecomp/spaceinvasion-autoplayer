"""Focused ORM read queries supporting `RuntimeDatabaseGateway` without leaking SQLAlchemy."""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.catalog import cap_json_int
from backend.core.merchant_status import parse_assistant_duration_seconds, shortest_duration_for_source
from backend.db.dto import ActionHistoryRecord, SpyTargetRecord
from backend.db.models import (
    ActionHistory,
    BattleReport,
    LootRecycleHourly,
    PlanetSnapshot,
    RaidHistory,
    RankSnapshot,
    RecycleReport,
    RuntimeEvent,
    SpyReportRecord,
    SpyTarget,
    StateSnapshot,
)
from backend.db.queries._blocked_targets import query_active_blocked_targets
from backend.db.queries._spy_opens import (
    query_spy_fleet_opens_since as query_spy_fleet_opens_since,
)
from backend.db.repos._helpers import (
    clamp_limit,
    loads_json_dict,
    normalize_coords,
    sanitize_text,
    to_float,
    to_int,
)
from backend.db.repos.intel import spy_target_to_dto


def _to_action_history_dto(r: ActionHistory) -> ActionHistoryRecord:
    return ActionHistoryRecord(
        id=to_int(r.id, 0),
        ts=to_float(r.ts, 0.0),
        source=r.source,
        command=r.command,
        priority=r.priority,
        kind=r.kind,
        planet_id=to_int(r.planet_id, 0) if r.planet_id is not None else None,
        planet_coords=r.planet_coords,
        target_id=to_int(r.target_id, 0) if r.target_id is not None else None,
        target_name=r.target_name,
        target_level=to_int(r.target_level, 0) if r.target_level is not None else None,
        executed=bool(r.executed),
        dry_run=bool(r.dry_run),
        reason=r.reason,
        message=r.message,
    )


def query_executed_transport_actions(
    session: Session,
    *,
    since_ts: float,
    limit: int = 60,
) -> tuple[ActionHistoryRecord, ...]:
    """List recent executed live `TRANSPORT` actions chronologically for fallback cargo intel."""
    lim = clamp_limit(limit, 60, max_limit=200)
    rows = (
        session.execute(
            select(ActionHistory)
            .where(
                ActionHistory.kind == "TRANSPORT",
                ActionHistory.executed == 1,
                ActionHistory.dry_run == 0,
                ActionHistory.ts >= to_float(since_ts, 0.0),
            )
            .order_by(ActionHistory.ts.asc(), ActionHistory.id.asc())
            .limit(lim)
        )
        .scalars()
        .all()
    )
    return tuple(_to_action_history_dto(r) for r in rows)


def query_executed_escape_actions(
    session: Session,
    *,
    since_ts: float,
    until_ts: float | None = None,
    limit: int = 40,
) -> tuple[ActionHistoryRecord, ...]:
    """List recent executed live `ESCAPE_FLIGHT` actions (newest first) for battle loss context."""
    lim = clamp_limit(limit, 40, max_limit=200)
    stmt = select(ActionHistory).where(
        ActionHistory.kind == "ESCAPE_FLIGHT",
        ActionHistory.executed == 1,
        ActionHistory.dry_run == 0,
        ActionHistory.ts >= to_float(since_ts, 0.0),
    )
    if until_ts is not None:
        stmt = stmt.where(ActionHistory.ts <= to_float(until_ts, 0.0))
    rows = session.execute(stmt.order_by(ActionHistory.ts.desc(), ActionHistory.id.desc()).limit(lim)).scalars().all()
    return tuple(_to_action_history_dto(r) for r in rows)


def query_battle_debris_fallbacks(
    session: Session,
    missing_coords: Sequence[str],
) -> dict[str, tuple[int, int, int, int]]:
    """Read newest non-zero `(pig, metal, 0, 0)` debris amounts from `battle_reports`."""
    if not missing_coords:
        return {}
    missing_set = {nc for c in missing_coords if (nc := normalize_coords(c))}
    if not missing_set:
        return {}
    stmt = select(BattleReport.target_coords, BattleReport.debris_pig_iron, BattleReport.debris_metal).where(
        (BattleReport.debris_pig_iron > 0) | (BattleReport.debris_metal > 0)
    )
    if len(missing_set) <= 100:
        stmt = stmt.where(BattleReport.target_coords.in_(sorted(missing_set)))
    rows = session.execute(stmt.order_by(BattleReport.ts.desc(), BattleReport.id.desc())).all()
    out: dict[str, tuple[int, int, int, int]] = {}
    for row in rows:
        nc = normalize_coords(str(row[0] or ""))
        if nc and nc in missing_set and nc not in out:
            dp = cap_json_int(max(0, int(row[1] or 0)))
            dm = cap_json_int(max(0, int(row[2] or 0)))
            if dp + dm > 0:
                out[nc] = (dp, dm, 0, 0)
    return out


def query_recycle_debris_candidates(
    session: Session,
    missing_coords: Sequence[str],
) -> tuple[tuple[str, int, int, int, int, str], ...]:
    """Read newest `recycle_reports` debris rows as `(coords, avail_pig, avail_met, harv_pig, harv_met, raw_text)`."""
    if not missing_coords:
        return ()
    missing_set = {nc for c in missing_coords if (nc := normalize_coords(c))}
    if not missing_set:
        return ()
    stmt = select(
        RecycleReport.coords,
        RecycleReport.debris_avail_pig,
        RecycleReport.debris_avail_metal,
        RecycleReport.harvested_pig_iron,
        RecycleReport.harvested_metal,
        RecycleReport.raw_text,
    )
    if len(missing_set) <= 100:
        stmt = stmt.where(RecycleReport.coords.in_(sorted(missing_set)))
    rows = session.execute(stmt.order_by(RecycleReport.ts.desc(), RecycleReport.id.desc())).all()
    return tuple(
        (
            normalize_coords(str(r[0] or "")),
            max(0, int(r[1] or 0)),
            max(0, int(r[2] or 0)),
            max(0, int(r[3] or 0)),
            max(0, int(r[4] or 0)),
            str(r[5] or ""),
        )
        for r in rows
    )


def query_spy_research_observations(session: Session) -> tuple[tuple[str, str, str], ...]:
    """List chronological `(target_coords, owner, researches_json)` rows from `spy_reports`."""
    rows = session.execute(
        select(SpyReportRecord.target_coords, SpyReportRecord.owner, SpyReportRecord.researches_json)
        .where(SpyReportRecord.researches_json != "{}")
        .order_by(SpyReportRecord.ts.asc(), SpyReportRecord.id.asc())
    ).all()
    return tuple((normalize_coords(str(r[0] or "")), sanitize_text(r[1] or ""), str(r[2] or "{}")) for r in rows)


def query_latest_own_researches_and_nick(session: Session) -> tuple[str, str]:
    """Return `(latest_researches_json, latest_nonempty_nickname)` for research-max refresh."""
    res_json = (
        session.execute(
            select(PlanetSnapshot.researches_json).order_by(PlanetSnapshot.id.desc()).limit(1)
        ).scalar_one_or_none()
        or ""
    )
    nick = (
        session.execute(
            select(RankSnapshot.nickname).where(RankSnapshot.nickname != "").order_by(RankSnapshot.id.desc()).limit(1)
        ).scalar_one_or_none()
        or ""
    )
    return (str(res_json), sanitize_text(nick))


def query_recent_raids_for_bash(
    session: Session,
    *,
    cutoff_ts: float,
) -> tuple[tuple[str, float, bool], ...]:
    """Return chronological `(target_coords, attacked_ts, is_exempt)` rows since `cutoff_ts`.

    A raid on a Spacia is never exempt: it counts toward the three attacks in 24 hours the server
    allows, also when its row was written as exempt before 2026-11-21.
    """
    rows = session.execute(
        select(RaidHistory.target_coords, RaidHistory.attacked_ts, RaidHistory.is_exempt, SpyTarget.is_spacia)
        .outerjoin(SpyTarget, SpyTarget.coords == RaidHistory.target_coords)
        .where(RaidHistory.attacked_ts >= to_float(cutoff_ts, 0.0))
        .order_by(RaidHistory.attacked_ts.asc(), RaidHistory.id.asc())
    ).all()
    return tuple((normalize_coords(str(r[0] or "")), to_float(r[1], 0.0), bool(r[2]) and not bool(r[3])) for r in rows)


def query_needs_loot_recycle_backfill(session: Session) -> bool:
    """Return True when `loot_recycle_hourly` is empty while battle or recycle reports exist."""
    has_hourly = session.execute(select(LootRecycleHourly.hour_bucket).limit(1)).first() is not None
    if has_hourly:
        return False
    has_battle = session.execute(select(BattleReport.id).where(BattleReport.ts > 0.0).limit(1)).first() is not None
    if has_battle:
        return True
    return session.execute(select(RecycleReport.id).where(RecycleReport.ts > 0.0).limit(1)).first() is not None


def query_active_debris_targets_raw(
    session: Session,
    *,
    include_own: bool = False,
    limit: int | None = None,
) -> tuple[SpyTargetRecord, ...]:
    """Return active `has_debris = 1` targets ordered newest-scanned first for debris-enriched ranking."""
    stmt = select(SpyTarget).where(SpyTarget.merged_into == "", SpyTarget.has_debris == 1)
    if not include_own:
        stmt = stmt.where(SpyTarget.is_own_planet == 0)
    ordered = stmt.order_by(SpyTarget.last_scanned_ts.desc())
    if limit is not None:
        ordered = ordered.limit(clamp_limit(limit, 2000))
    rows = session.execute(ordered).scalars().all()
    return tuple(spy_target_to_dto(r) for r in rows)


def _rewards_match_assistant_pack(raw_rewards: object) -> str | None:
    if isinstance(raw_rewards, str):
        low = raw_rewards.lower()
        return raw_rewards if ("assistant pack" in low or "merchant" in low) else None
    if isinstance(raw_rewards, Sequence) and not isinstance(raw_rewards, (str, bytes)):
        for item in raw_rewards:
            if isinstance(item, str) and ("assistant pack" in item.lower() or "merchant" in item.lower()):
                return item
    return None


def _extract_assistant_pack_duration(details_json: str | None, message: str | None) -> tuple[bool, float | None]:
    details = loads_json_dict(details_json or "")
    found_reward_field = False
    candidates: list[dict[str, object]] = [details]
    insp = details.get("inspection")
    if isinstance(insp, dict):
        candidates.append(insp)
        for sub_key in ("task", "after_task"):
            sub = insp.get(sub_key)
            if isinstance(sub, dict):
                candidates.append(sub)
    for sub_key in ("task", "after_task"):
        sub = details.get(sub_key)
        if isinstance(sub, dict):
            candidates.append(sub)
    for container in candidates:
        for rew_key in ("free_rewards", "rewards"):
            if rew_key in container:
                found_reward_field = True
                matched = _rewards_match_assistant_pack(container.get(rew_key))
                if matched is not None:
                    return True, parse_assistant_duration_seconds(matched) or shortest_duration_for_source("space_pass")
    if not found_reward_field and isinstance(message, str) and "assistant pack" in message.lower():
        return True, parse_assistant_duration_seconds(message) or shortest_duration_for_source("space_pass")
    return False, None


def query_latest_assistant_pack_claim_info(
    session: Session,
    *,
    since_ts: float,
    now_ts: float | None = None,
    limit: int = 50,
) -> tuple[float, float | None] | None:
    """Return `(ts, duration_seconds)` of newest live `SPACE_PASS_CLAIM` granting an Assistant pack."""
    lim = clamp_limit(limit, 50, max_limit=200)
    stmt = select(ActionHistory.ts, ActionHistory.details_json, ActionHistory.message).where(
        ActionHistory.kind == "SPACE_PASS_CLAIM",
        ActionHistory.executed == 1,
        ActionHistory.dry_run == 0,
        ActionHistory.ts >= to_float(since_ts, 0.0),
    )
    if now_ts is not None:
        stmt = stmt.where(ActionHistory.ts <= to_float(now_ts, 0.0) + 60.0)
    rows = session.execute(stmt.order_by(ActionHistory.ts.desc(), ActionHistory.id.desc()).limit(lim)).all()
    for row in rows:
        matched, dur = _extract_assistant_pack_duration(row[1], row[2])
        if matched:
            ts_val = to_float(row[0], 0.0)
            if ts_val > 0.0:
                return round(ts_val, 3), dur
    return None


def query_latest_assistant_pack_claim_ts(
    session: Session,
    *,
    since_ts: float,
    now_ts: float | None = None,
    limit: int = 50,
) -> float | None:
    """Return `ts` of the newest executed live `SPACE_PASS_CLAIM` whose task rewards mention `'Assistant pack'`."""
    info = query_latest_assistant_pack_claim_info(session, since_ts=since_ts, now_ts=now_ts, limit=limit)
    return info[0] if info is not None else None


def query_recent_executed_action_kinds(session: Session, *, limit: int = 5) -> tuple[str, ...]:
    """Return up to `limit` newest executed non-dry-run action kinds (newest first)."""
    lim = clamp_limit(limit, 5, max_limit=50)
    rows = session.execute(
        select(ActionHistory.kind)
        .where(
            ActionHistory.executed == 1,
            ActionHistory.dry_run == 0,
        )
        .order_by(ActionHistory.ts.desc(), ActionHistory.id.desc())
        .limit(lim)
    ).all()
    return tuple(sanitize_text(r[0], max_len=64) for r in rows if isinstance(r[0], str) and r[0].strip())


def query_latest_shop_claim_free_ts(session: Session) -> float:
    """Return `ts` of the newest executed non-dry-run `SHOP_CLAIM_FREE` action, or `0.0`."""
    raw = session.execute(
        select(ActionHistory.ts)
        .where(
            ActionHistory.kind == "SHOP_CLAIM_FREE",
            ActionHistory.executed == 1,
            ActionHistory.dry_run == 0,
        )
        .order_by(ActionHistory.ts.desc(), ActionHistory.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    return round(max(0.0, to_float(raw, 0.0)), 3)


def query_latest_runtime_event(
    session: Session,
    *,
    kinds: Sequence[str] = (),
) -> dict[str, object] | None:
    """Return the single newest `runtime_events` row matching `kinds`, or `None`."""
    stmt = select(RuntimeEvent)
    clean_kinds = tuple(str(k).strip() for k in kinds if str(k).strip())
    if clean_kinds:
        stmt = stmt.where(RuntimeEvent.kind.in_(clean_kinds))
    row = session.execute(stmt.order_by(RuntimeEvent.ts.desc(), RuntimeEvent.id.desc()).limit(1)).scalar_one_or_none()
    if row is None:
        return None
    return {
        "id": cap_json_int(to_int(row.id, 0)),
        "ts": round(to_float(row.ts, 0.0), 3),
        "kind": sanitize_text(row.kind, max_len=64),
        "source": sanitize_text(row.source, max_len=64),
        "plan_run_id": cap_json_int(to_int(row.plan_run_id, 0)) if row.plan_run_id is not None else None,
        "message": sanitize_text(row.message, max_len=500),
        "details": loads_json_dict(row.details_json),
    }


def query_state_snapshot_stamp(session: Session, row_id: int) -> tuple[int, float] | None:
    """Return persisted `(id, ts)` for `state_snapshots` row `row_id`, if present."""
    row = session.execute(
        select(StateSnapshot.id, StateSnapshot.ts).where(StateSnapshot.id == to_int(row_id, 0))
    ).first()
    return (to_int(row[0], 0), to_float(row[1], 0.0)) if row is not None else None


__all__ = [
    "query_active_blocked_targets",
    "query_active_debris_targets_raw",
    "query_battle_debris_fallbacks",
    "query_executed_escape_actions",
    "query_executed_transport_actions",
    "query_latest_assistant_pack_claim_ts",
    "query_latest_own_researches_and_nick",
    "query_latest_runtime_event",
    "query_latest_shop_claim_free_ts",
    "query_needs_loot_recycle_backfill",
    "query_recent_executed_action_kinds",
    "query_recent_raids_for_bash",
    "query_recycle_debris_candidates",
    "query_spy_fleet_opens_since",
    "query_spy_research_observations",
    "query_state_snapshot_stamp",
]
