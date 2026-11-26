"""Set-based SQLAlchemy read queries for espionage target filtering and debris ranking."""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import Integer, Select, and_, case, cast, func, literal, not_, or_, select, union_all
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from backend.core.target_blocks import (
    DISCOVERY_CONSECUTIVE_REFUSAL_LIMIT,
    DISCOVERY_PAUSED_REFUSALS_EVENT,
    evaluate_discovery_refusal_breaker,
    is_discovery_spy_attempt,
    utc_hour_bounds,
)
from backend.db.dto import SpyTargetRecord
from backend.db.models import ActionHistory, RuntimeEvent, SpyTarget
from backend.db.queries._hub_lender_inflows import parse_json_mapping
from backend.db.repos._helpers import clamp_limit, normalize_coords, parse_coords_gsp, to_float, to_int
from backend.db.repos.intel import spy_target_to_dto


def _coords_part_int(part_index: int) -> ColumnElement[int]:
    return cast(func.nullif(func.split_part(SpyTarget.coords, ":", part_index), ""), Integer)


def _empty_unprobed_free_expr() -> ColumnElement[bool]:
    return and_(
        SpyTarget.status_color == "free",
        SpyTarget.owner == "",
        SpyTarget.is_spacia == 0,
        SpyTarget.has_debris == 0,
        SpyTarget.last_spied_ts <= 0.0,
        SpyTarget.uninhabited_fields.is_(None),
        SpyTarget.colonize_max_fields.is_(None),
    )


def _query_spy_targets_bucketed(
    session: Session,
    *,
    extra_conds: list[ColumnElement[bool]],
    only_spied: bool,
    only_inactive_or_spacia: bool,
    only_debris: bool,
    eff_limit: int,
) -> list[SpyTarget]:
    """Execute 1 index-backed `UNION ALL` across discrete `(inactive, spacia, debris, spied)` buckets."""
    spied_modes: tuple[tuple[ColumnElement[bool], int], ...] = (
        ((SpyTarget.last_spied_ts > 0.0, 1),)
        if only_spied
        else ((SpyTarget.last_spied_ts > 0.0, 1), (SpyTarget.last_spied_ts <= 0.0, 0))
    )
    branches: list[Select[str, int, int, float, int | None]] = []
    for a in (1, 0):
        for b in (1, 0):
            if only_inactive_or_spacia and (a == 0 and b == 0):
                continue
            for c in (1, 0):
                if only_debris and c == 0:
                    continue
                score_val = a + b + c
                for spied_cond, spied_flag in spied_modes:
                    branches.append(
                        select(
                            SpyTarget.coords.label("coords"),
                            literal(score_val).label("priority_score"),
                            literal(spied_flag).label("has_spy_flag"),
                            SpyTarget.last_scanned_ts.label("last_scanned_ts"),
                            SpyTarget.points.label("points"),
                        )
                        .where(
                            SpyTarget.merged_into == "",
                            SpyTarget.is_own_planet == 0,
                            SpyTarget.is_inactive == a,
                            SpyTarget.is_spacia == b,
                            SpyTarget.has_debris == c,
                            spied_cond,
                            *extra_conds,
                        )
                        .order_by(
                            SpyTarget.last_scanned_ts.desc(),
                            SpyTarget.points.desc().nulls_last(),
                            SpyTarget.coords.asc(),
                        )
                        .limit(eff_limit)
                    )
    ranked = union_all(*branches).subquery("spy_target_buckets")
    top = (
        select(ranked)
        .order_by(
            ranked.c.priority_score.desc(),
            ranked.c.has_spy_flag.desc(),
            ranked.c.last_scanned_ts.desc(),
            ranked.c.points.desc().nulls_last(),
            ranked.c.coords.asc(),
        )
        .limit(eff_limit)
        .subquery("top_spy_targets")
    )
    stmt = (
        select(SpyTarget)
        .join(top, SpyTarget.coords == top.c.coords)
        .order_by(
            top.c.priority_score.desc(),
            top.c.has_spy_flag.desc(),
            top.c.last_scanned_ts.desc(),
            top.c.points.desc().nulls_last(),
            top.c.coords.asc(),
        )
    )
    return list(session.execute(stmt).scalars().all())


def query_spy_targets(
    session: Session,
    *,
    limit: int = 50,
    include_own: bool = False,
    only_spied: bool = False,
    only_inactive_or_spacia: bool = False,
    only_debris: bool = False,
    exclude_blocked_at_ts: float | None = None,
    galaxy: int | None = None,
) -> tuple[SpyTargetRecord, ...]:
    """Filter and rank `spy_targets` in 1 SQL query with explicit `NULLS LAST` ordering."""
    eff_limit = clamp_limit(limit, 50)
    extra_conds: list[ColumnElement[bool]] = [not_(_empty_unprobed_free_expr())]
    if exclude_blocked_at_ts is not None:
        extra_conds.append(SpyTarget.blocked_until_ts <= to_float(exclude_blocked_at_ts, 0.0))
    if galaxy is not None and to_int(galaxy, 0) > 0:
        extra_conds.append(SpyTarget.coords.like(f"{to_int(galaxy, 0):02d}:%"))

    if not include_own:
        rows = _query_spy_targets_bucketed(
            session,
            extra_conds=extra_conds,
            only_spied=only_spied,
            only_inactive_or_spacia=only_inactive_or_spacia,
            only_debris=only_debris,
            eff_limit=eff_limit,
        )
        return tuple(spy_target_to_dto(r) for r in rows)

    stmt = select(SpyTarget).where(SpyTarget.merged_into == "", *extra_conds)
    if only_spied:
        stmt = stmt.where(SpyTarget.last_spied_ts > 0.0)
    if only_inactive_or_spacia:
        stmt = stmt.where((SpyTarget.is_inactive == 1) | (SpyTarget.is_spacia == 1))
    if only_debris:
        stmt = stmt.where(SpyTarget.has_debris == 1)

    priority_score: ColumnElement[int] = SpyTarget.is_inactive + SpyTarget.is_spacia + SpyTarget.has_debris
    has_spy_flag: ColumnElement[int] = case((SpyTarget.last_spied_ts > 0.0, 1), else_=0)
    rows = list(
        session.execute(
            stmt.order_by(
                priority_score.desc(),
                has_spy_flag.desc(),
                SpyTarget.last_scanned_ts.desc(),
                SpyTarget.points.desc().nulls_last(),
                SpyTarget.coords.asc(),
            ).limit(eff_limit)
        )
        .scalars()
        .all()
    )
    return tuple(spy_target_to_dto(r) for r in rows)


def query_active_debris_targets(
    session: Session,
    *,
    origin_coords: Sequence[str] = (),
    limit: int = 100,
    include_own: bool = False,
) -> tuple[SpyTargetRecord, ...]:
    """Rank active debris fields (`has_debris = 1`) by proximity to `origin_coords` in 1 SQL query."""
    parsed_origins: list[tuple[int, int, int]] = []
    seen: set[str] = set()
    for raw in origin_coords:
        nc = normalize_coords(raw)
        gsp = parse_coords_gsp(nc)
        if gsp is not None and nc not in seen:
            seen.add(nc)
            parsed_origins.append(gsp)

    stmt = select(SpyTarget).where(SpyTarget.merged_into == "", SpyTarget.has_debris == 1)
    if not include_own:
        stmt = stmt.where(SpyTarget.is_own_planet == 0)

    if parsed_origins:
        g_col = func.coalesce(_coords_part_int(1), 0)
        s_col = func.coalesce(_coords_part_int(2), 0)
        p_col = func.coalesce(_coords_part_int(3), 0)
        dist_terms: list[ColumnElement[int]] = [
            case((g_col == og, 0), else_=1_000_000)
            + func.abs(g_col - og) * 100_000
            + func.least(func.abs(s_col - osys), func.greatest(0, 400 - func.abs(s_col - osys))) * 100
            + func.abs(p_col - opos)
            for og, osys, opos in parsed_origins
        ]
        best_dist: ColumnElement[int] = dist_terms[0] if len(dist_terms) == 1 else func.least(*dist_terms)
        ordered = stmt.order_by(
            best_dist.asc(),
            SpyTarget.last_scanned_ts.desc(),
            SpyTarget.points.desc().nulls_last(),
            SpyTarget.coords.asc(),
        )
    else:
        ordered = stmt.order_by(
            SpyTarget.last_scanned_ts.desc(),
            SpyTarget.points.desc().nulls_last(),
            SpyTarget.coords.asc(),
        )

    rows = session.execute(ordered.limit(clamp_limit(limit, 100))).scalars().all()
    return tuple(spy_target_to_dto(r) for r in rows)


def query_planner_raid_targets(
    session: Session,
    *,
    include_light_red: bool = False,
    include_free_colonies: bool = True,
    free_limit: int = 200,
) -> tuple[SpyTargetRecord, ...]:
    """Load all eligible raid/spy targets across all galaxies without `limit=100`, plus bounded free colony slots."""
    preds: list[ColumnElement[bool]] = [
        SpyTarget.is_inactive == 1,
        SpyTarget.is_spacia == 1,
        SpyTarget.status_color == "yellow",
        SpyTarget.last_spied_ts > 0.0,
    ]
    if include_light_red:
        preds.append(SpyTarget.status_color == "light_red")
    if include_free_colonies:
        preds.append(and_(SpyTarget.status_color == "free", SpyTarget.uninhabited_fields.is_not(None)))
    stmt = (
        select(SpyTarget)
        .where(SpyTarget.merged_into == "", SpyTarget.is_own_planet == 0, or_(*preds))
        .order_by(SpyTarget.coords.asc())
    )
    rows = list(session.execute(stmt).scalars().all())
    if include_free_colonies and free_limit > 0:
        seen = {str(r.coords or "") for r in rows}
        free_stmt = (
            select(SpyTarget)
            .where(
                SpyTarget.merged_into == "",
                SpyTarget.is_own_planet == 0,
                SpyTarget.status_color == "free",
                SpyTarget.colonize_max_fields.is_not(None),
            )
            .order_by(
                SpyTarget.uninhabited_fields.desc().nulls_last(),
                SpyTarget.colonize_max_fields.desc().nulls_last(),
                SpyTarget.last_scanned_ts.desc(),
                SpyTarget.coords.asc(),
            )
            .limit(max(1, int(free_limit)))
        )
        for fr in session.execute(free_stmt).scalars().all():
            if str(fr.coords or "") not in seen:
                rows.append(fr)
    return tuple(spy_target_to_dto(r) for r in rows)


def query_spy_budget_24h(session: Session, *, now: float) -> dict[str, int]:
    """Return trailing-24h executed raid `SPY` launch counts and trailing-1h discovery spy launches."""
    ref = max(0.0, float(now))
    since_24h = max(0.0, ref - 86_400.0)
    since_1h = max(0.0, ref - 3600.0)
    rows = session.execute(
        select(ActionHistory.ts, ActionHistory.reason, ActionHistory.details_json).where(
            ActionHistory.kind == "SPY",
            ActionHistory.executed == 1,
            ActionHistory.dry_run == 0,
            ActionHistory.ts >= since_24h,
        )
    ).all()
    unspied = 0
    respy = 0
    discovery_spies_1h = 0
    for raw_ts, raw_rsn, raw_det in rows:
        det = parse_json_mapping(raw_det)
        plan_obj = det.get("plan")
        plan_rsn = str(plan_obj.get("reason") or "") if isinstance(plan_obj, dict) else ""
        comb = f"{plan_rsn} {raw_rsn or ''}".lower()
        if "free slot" in comb or "colony" in comb:
            continue
        if "stale" in comb:
            respy += 1
        elif "before raiding" in comb or "tutorial spy" in comb:
            unspied += 1
            if float(raw_ts or 0.0) >= since_1h:
                discovery_spies_1h += 1
    return {"unspied": unspied, "respy": respy, "discovery_spies_1h": discovery_spies_1h}


def query_discovery_refusal_state(
    session: Session,
    *,
    now: float,
    limit: int = DISCOVERY_CONSECUTIVE_REFUSAL_LIMIT,
) -> dict[str, object]:
    """Return current-UTC-hour discovery `"can't be attacked"` refusal breaker state."""
    ref = max(0.0, float(now))
    hour_start, hour_end = utc_hour_bounds(ref)
    act_rows = session.execute(
        select(
            ActionHistory.ts,
            ActionHistory.executed,
            ActionHistory.reason,
            ActionHistory.message,
            ActionHistory.details_json,
        )
        .where(
            ActionHistory.kind == "SPY",
            ActionHistory.dry_run == 0,
            ActionHistory.ts >= hour_start,
            ActionHistory.ts <= ref,
            ActionHistory.ts < hour_end,
        )
        .order_by(ActionHistory.ts.asc(), ActionHistory.id.asc())
    ).all()
    attempts: list[tuple[float, bool, str]] = []
    for raw_ts, raw_exec, raw_rsn, raw_msg, raw_det in act_rows:
        det = parse_json_mapping(raw_det)
        plan_obj = det.get("plan")
        plan_rsn = str(plan_obj.get("reason") or "") if isinstance(plan_obj, dict) else ""
        if not is_discovery_spy_attempt(kind="SPY", dry_run=0, reason=raw_rsn, plan_reason=plan_rsn):
            continue
        attempts.append((float(raw_ts or 0.0), bool(to_int(raw_exec, 0)), f"{raw_msg or ''} {raw_rsn or ''}"))
    ev_rows = (
        session.execute(
            select(RuntimeEvent.ts)
            .where(
                RuntimeEvent.kind == DISCOVERY_PAUSED_REFUSALS_EVENT,
                RuntimeEvent.ts >= hour_start,
                RuntimeEvent.ts < hour_end,
            )
            .order_by(RuntimeEvent.ts.asc(), RuntimeEvent.id.asc())
        )
        .scalars()
        .all()
    )
    ev_ts = [float(t) for t in ev_rows if t is not None]
    paused, paused_until, streak = evaluate_discovery_refusal_breaker(attempts, ev_ts, now_ts=ref, limit=limit)
    return {
        "paused": paused,
        "paused_until_ts": paused_until,
        "consecutive_refusals": streak,
        "utc_hour_start": hour_start,
        "utc_hour_end": hour_end,
        "event_recorded": bool(ev_ts),
    }


__all__ = [
    "query_active_debris_targets",
    "query_discovery_refusal_state",
    "query_planner_raid_targets",
    "query_spy_budget_24h",
    "query_spy_targets",
]
