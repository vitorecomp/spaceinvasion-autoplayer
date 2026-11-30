"""Private section summarizers for `query_full_history_summary`."""

from __future__ import annotations

from collections.abc import Sequence
import copy

from sqlalchemy import Float, case, cast, func, select
from sqlalchemy import text as sa_text
from sqlalchemy.orm import InstrumentedAttribute, Session
from sqlalchemy.sql import ColumnElement

from backend.core.catalog import cap_json_int, safe_key
from backend.core.model import normalize_planet_type
from backend.db.models import ActionHistory, PlanetSnapshot, RankSnapshot, SpyTarget
from backend.db.queries._query_watermark_cache import WatermarkedValueCache, cached_table_call
from backend.db.repos._helpers import (
    loads_json_dict,
    sanitize_text,
    spice_equivalent_from_counts,
    to_float,
    to_int,
)

_PLANET_SNAP_SUMMARY_CACHE = WatermarkedValueCache()
_RANK_SNAP_SUMMARY_CACHE = WatermarkedValueCache()


def _clamped_nonneg_float(col: InstrumentedAttribute[int]) -> ColumnElement[float]:
    return case((col <= 0, cast(0.0, Float)), else_=cast(col, Float))


def summarize_spy_targets(session: Session) -> tuple[int, dict[str, object]]:
    """Aggregate spy target counts and known stored resources in Spice equivalents."""
    agg = session.execute(
        select(
            func.count(),
            func.coalesce(func.sum(case((SpyTarget.is_inactive != 0, 1), else_=0)), 0),
            func.coalesce(func.sum(case((SpyTarget.is_spacia != 0, 1), else_=0)), 0),
            func.coalesce(func.sum(case((SpyTarget.last_spied_ts > 0.0, 1), else_=0)), 0),
            func.coalesce(
                func.sum(
                    _clamped_nonneg_float(SpyTarget.pig_iron) / 6.0
                    + _clamped_nonneg_float(SpyTarget.metal) / 2.5
                    + _clamped_nonneg_float(SpyTarget.kryptonite) / 3.0
                    + _clamped_nonneg_float(SpyTarget.spice)
                ),
                0.0,
            ),
        )
    ).one()
    spy_count = int(agg[0] or 0)
    inact_cnt = int(agg[1] or 0)
    spacia_cnt = int(agg[2] or 0)
    spied_cnt = int(agg[3] or 0)
    known_sp = to_float(agg[4], 0.0)
    return spy_count, {
        "count": spy_count,
        "inactive_count": inact_cnt,
        "spacia_count": spacia_cnt,
        "spied_count": spied_cnt,
        "total_known_resources_spice_eq": round(known_sp, 3),
    }


def _fetch_planet_boundary_rows(session: Session) -> list[PlanetSnapshot]:
    raw_pids: Sequence[object] = (
        session.execute(
            sa_text(
                """
                WITH RECURSIVE pids AS (
                    (SELECT planet_id FROM planet_snapshots ORDER BY planet_id ASC LIMIT 1)
                    UNION ALL
                    SELECT (
                        SELECT ps.planet_id FROM planet_snapshots ps
                        WHERE ps.planet_id > pids.planet_id
                        ORDER BY ps.planet_id ASC LIMIT 1
                    )
                    FROM pids WHERE pids.planet_id IS NOT NULL
                )
                SELECT planet_id FROM pids WHERE planet_id IS NOT NULL
                """
            )
        )
        .scalars()
        .all()
    )
    pids: list[int] = [to_int(p, 0) for p in raw_pids if p is not None]
    p_rows: list[PlanetSnapshot] = []
    for pid_val in pids:
        r_first = session.execute(
            select(PlanetSnapshot)
            .where(PlanetSnapshot.planet_id == int(pid_val))
            .order_by(PlanetSnapshot.ts.asc(), PlanetSnapshot.id.asc())
            .limit(1)
        ).scalar_one_or_none()
        r_last = session.execute(
            select(PlanetSnapshot)
            .where(PlanetSnapshot.planet_id == int(pid_val))
            .order_by(PlanetSnapshot.ts.desc(), PlanetSnapshot.id.desc())
            .limit(1)
        ).scalar_one_or_none()
        if r_first is not None:
            p_rows.append(r_first)
        if r_last is not None and (r_first is None or int(r_last.id) != int(r_first.id)):
            p_rows.append(r_last)
    p_rows.sort(key=lambda row: (to_float(row.ts, 0.0), int(row.id or 0)))
    return p_rows


def _summarize_planet_snapshots_uncached(session: Session) -> tuple[int, dict[str, object]]:
    """Summarize first and latest planet snapshot trends via PostgreSQL index skip scans."""
    p_count = int(session.execute(select(func.count()).select_from(PlanetSnapshot)).scalar_one() or 0)
    first_ts: float | None = None
    latest_ts: float | None = None
    first_by_pid: dict[int, dict[str, object]] = {}
    latest_by_pid: dict[int, dict[str, object]] = {}
    first_res_sp = 0.0
    latest_res_sp = 0.0

    if p_count > 0:
        first_ts_raw = session.execute(
            select(PlanetSnapshot.ts).order_by(PlanetSnapshot.ts.asc(), PlanetSnapshot.id.asc()).limit(1)
        ).scalar_one_or_none()
        latest_ts_raw = session.execute(
            select(PlanetSnapshot.ts).order_by(PlanetSnapshot.ts.desc(), PlanetSnapshot.id.desc()).limit(1)
        ).scalar_one_or_none()
        first_ts = to_float(first_ts_raw, 0.0) if first_ts_raw is not None else None
        latest_ts = to_float(latest_ts_raw, 0.0) if latest_ts_raw is not None else None

        p_rows = _fetch_planet_boundary_rows(session)
        first_sp_map: dict[int, float] = {}
        latest_sp_map: dict[int, float] = {}
        for row in p_rows:
            pid = cap_json_int(int(row.planet_id or 0))
            bld_map = loads_json_dict(str(row.buildings_json or "{}"))
            shp_map = loads_json_dict(str(row.ships_json or "{}"))
            econ_map = loads_json_dict(str(row.economy_rates_json or "{}"))
            pig, met, kry, spi = (
                cap_json_int(int(row.pig_iron or 0)),
                cap_json_int(int(row.metal or 0)),
                cap_json_int(int(row.kryptonite or 0)),
                cap_json_int(int(row.spice or 0)),
            )
            res_sp = round(spice_equivalent_from_counts(pig, met, kry, spi), 3)
            snap_info: dict[str, object] = {
                "planet_id": pid,
                "coords": sanitize_text(row.coords or ""),
                "planet_type": sanitize_text(normalize_planet_type(str(row.planet_type or "normal") or "normal")),
                "fields_used": cap_json_int(int(row.fields_used or 0)),
                "fields_max": cap_json_int(int(row.fields_max or 0)),
                "resources": {"pig_iron": pig, "metal": met, "kryptonite": kry, "spice": spi},
                "energy_produced": cap_json_int(int(row.energy_produced or 0)),
                "energy_used": cap_json_int(int(row.energy_used or 0)),
                "buildings_total_levels": cap_json_int(sum(to_int(v, 0) for v in bld_map.values())),
                "ships_total": cap_json_int(sum(to_int(v, 0) for v in shp_map.values())),
                "economy_rates": {sanitize_text(safe_key(k)): cap_json_int(to_int(v, 0)) for k, v in econ_map.items()},
            }
            if pid not in first_by_pid:
                first_by_pid[pid] = snap_info
                first_sp_map[pid] = res_sp
            latest_by_pid[pid] = snap_info
            latest_sp_map[pid] = res_sp
        first_res_sp = round(sum(first_sp_map.values()), 3)
        latest_res_sp = round(sum(latest_sp_map.values()), 3)

    first_bld = sum(to_int(v["buildings_total_levels"], 0) for v in first_by_pid.values())
    latest_bld = sum(to_int(v["buildings_total_levels"], 0) for v in latest_by_pid.values())
    first_fld = sum(to_int(v["fields_used"], 0) for v in first_by_pid.values())
    latest_fld = sum(to_int(v["fields_used"], 0) for v in latest_by_pid.values())
    latest_enet = sum(to_int(v["energy_produced"], 0) - to_int(v["energy_used"], 0) for v in latest_by_pid.values())
    return p_count, {
        "count": p_count,
        "distinct_planets": len(latest_by_pid),
        "first_ts": first_ts,
        "latest_ts": latest_ts,
        "latest_by_planet": {str(pid): info for pid, info in latest_by_pid.items()},
        "trend": {
            "first_total_buildings_levels": first_bld,
            "latest_total_buildings_levels": latest_bld,
            "building_levels_delta": latest_bld - first_bld,
            "first_fields_used": first_fld,
            "latest_fields_used": latest_fld,
            "fields_used_delta": latest_fld - first_fld,
            "latest_energy_net": latest_enet,
            "first_resources_spice_eq": first_res_sp,
            "latest_resources_spice_eq": latest_res_sp,
            "resources_spice_eq_delta": round(latest_res_sp - first_res_sp, 3),
        },
    }


def summarize_planet_snapshots(session: Session) -> tuple[int, dict[str, object]]:
    """Summarize first and latest planet snapshot trends (cached by table watermark)."""
    return copy.deepcopy(
        cached_table_call(
            _PLANET_SNAP_SUMMARY_CACHE,
            session,
            PlanetSnapshot.id,
            PlanetSnapshot.ts,
            lambda: _summarize_planet_snapshots_uncached(session),
        )
    )


def _load_rank_bounds_and_tail(
    session: Session,
    rk_count: int,
) -> tuple[RankSnapshot | None, list[RankSnapshot], object, object, object, object]:
    if rk_count <= 0:
        return None, [], None, None, None, None
    first_row = session.execute(
        select(RankSnapshot).order_by(RankSnapshot.ts.asc(), RankSnapshot.id.asc()).limit(1)
    ).scalar_one()
    last_rows = list(
        session.execute(select(RankSnapshot).order_by(RankSnapshot.ts.desc(), RankSnapshot.id.desc()).limit(240))
        .scalars()
        .all()
    )
    last_rows.reverse()
    first_sp = session.execute(
        select(RankSnapshot.server_points)
        .where(RankSnapshot.server_points.is_not(None))
        .order_by(RankSnapshot.ts.asc(), RankSnapshot.id.asc())
        .limit(1)
    ).scalar_one_or_none()
    last_sp = session.execute(
        select(RankSnapshot.server_points)
        .where(RankSnapshot.server_points.is_not(None))
        .order_by(RankSnapshot.ts.desc(), RankSnapshot.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    first_sr = session.execute(
        select(RankSnapshot.server_rank)
        .where(RankSnapshot.server_rank.is_not(None))
        .order_by(RankSnapshot.ts.asc(), RankSnapshot.id.asc())
        .limit(1)
    ).scalar_one_or_none()
    last_sr = session.execute(
        select(RankSnapshot.server_rank)
        .where(RankSnapshot.server_rank.is_not(None))
        .order_by(RankSnapshot.ts.desc(), RankSnapshot.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    return first_row, last_rows, first_sp, last_sp, first_sr, last_sr


def _summarize_rank_snapshots_uncached(session: Session) -> tuple[int, int, float, float, float, dict[str, object]]:
    agg = session.execute(
        select(
            func.count(),
            func.min(RankSnapshot.estimated_points),
            func.max(RankSnapshot.estimated_points),
            func.min(RankSnapshot.server_points),
            func.max(RankSnapshot.server_points),
            func.min(RankSnapshot.server_rank),
            func.max(RankSnapshot.server_rank),
            func.min(RankSnapshot.pts_per_hr),
            func.max(RankSnapshot.pts_per_hr),
            func.avg(RankSnapshot.pts_per_hr),
        )
    ).one()
    rk_count = int(agg[0] or 0)
    first_row, last_rows, first_sp, last_sp, first_sr, last_sr = _load_rank_bounds_and_tail(session, rk_count)
    last_row = last_rows[-1] if last_rows else None

    first_est = to_float(first_row.estimated_points, 0.0) if first_row is not None else 0.0
    last_est = to_float(last_row.estimated_points, 0.0) if last_row is not None else 0.0
    est_delta = round(last_est - first_est, 3) if rk_count >= 1 else 0.0

    fsp = cap_json_int(to_int(first_sp, 0)) if first_sp is not None else None
    lsp = cap_json_int(to_int(last_sp, 0)) if last_sp is not None else None
    fsr = cap_json_int(to_int(first_sr, 0)) if first_sr is not None else None
    lsr = cap_json_int(to_int(last_sr, 0)) if last_sr is not None else None

    srv_pts_delta = (lsp - fsp) if (fsp is not None and lsp is not None) else 0
    rank_climbed = (fsr - lsr) if (fsr is not None and lsr is not None) else 0

    first_pph = to_float(first_row.pts_per_hr, 0.0) if first_row is not None else 0.0
    last_pph = to_float(last_row.pts_per_hr, 0.0) if last_row is not None else 0.0
    latest_pph = round(last_pph, 3) if rk_count >= 1 else 0.0
    pph_delta = round(last_pph - first_pph, 3) if rk_count >= 1 else 0.0
    first_spice = to_float(first_row.spice_value, 0.0) if first_row is not None else 0.0
    last_spice = to_float(last_row.spice_value, 0.0) if last_row is not None else 0.0

    trajectory = [
        {
            "ts": to_float(r.ts, 0.0),
            "estimated_points": to_float(r.estimated_points, 0.0),
            "server_points": cap_json_int(to_int(r.server_points, 0)) if r.server_points is not None else None,
            "server_rank": cap_json_int(to_int(r.server_rank, 0)) if r.server_rank is not None else None,
            "pts_per_hr": to_float(r.pts_per_hr, 0.0),
            "spice_value": to_float(r.spice_value, 0.0),
            "planets": cap_json_int(max(1, to_int(r.planets, 1))),
        }
        for r in last_rows
    ]
    return (
        rk_count,
        srv_pts_delta,
        est_delta,
        latest_pph,
        pph_delta,
        {
            "count": rk_count,
            "first_ts": to_float(first_row.ts, 0.0) if first_row is not None else None,
            "latest_ts": to_float(last_row.ts, 0.0) if last_row is not None else None,
            "first_estimated_points": round(first_est, 3) if rk_count else 0.0,
            "latest_estimated_points": round(last_est, 3) if rk_count else 0.0,
            "min_estimated_points": round(to_float(agg[1], 0.0), 3) if rk_count else 0.0,
            "max_estimated_points": round(to_float(agg[2], 0.0), 3) if rk_count else 0.0,
            "estimated_points_delta": est_delta,
            "first_server_points": fsp,
            "latest_server_points": lsp,
            "min_server_points": cap_json_int(to_int(agg[3], 0)) if agg[3] is not None else None,
            "max_server_points": cap_json_int(to_int(agg[4], 0)) if agg[4] is not None else None,
            "server_points_delta": srv_pts_delta,
            "first_server_rank": fsr,
            "latest_server_rank": lsr,
            "best_server_rank": cap_json_int(to_int(agg[5], 0)) if agg[5] is not None else None,
            "worst_server_rank": cap_json_int(to_int(agg[6], 0)) if agg[6] is not None else None,
            "rank_climbed": rank_climbed,
            "first_pts_per_hr": round(first_pph, 3) if rk_count else 0.0,
            "latest_pts_per_hr": latest_pph,
            "min_pts_per_hr": round(to_float(agg[7], 0.0), 3) if rk_count else 0.0,
            "max_pts_per_hr": round(to_float(agg[8], 0.0), 3) if rk_count else 0.0,
            "avg_pts_per_hr": round(to_float(agg[9], 0.0), 3) if rk_count else 0.0,
            "pts_per_hr_delta": pph_delta,
            "latest_spice_value": round(last_spice, 3) if rk_count else 0.0,
            "spice_value_delta": round(last_spice - first_spice, 3) if rk_count else 0.0,
            "trajectory": trajectory,
        },
    )


def summarize_rank_snapshots(session: Session) -> tuple[int, int, float, float, float, dict[str, object]]:
    """Summarize rank progression and return `(count, srv_delta, est_delta, latest_pph, pph_delta, payload)`."""
    return copy.deepcopy(
        cached_table_call(
            _RANK_SNAP_SUMMARY_CACHE,
            session,
            RankSnapshot.id,
            RankSnapshot.ts,
            lambda: _summarize_rank_snapshots_uncached(session),
        )
    )


def summarize_actions(session: Session) -> tuple[int, int, float, dict[str, object]]:
    """Aggregate commander action success rates grouped by action kind."""
    rows = session.execute(
        select(ActionHistory.kind, ActionHistory.executed, ActionHistory.dry_run, func.count()).group_by(
            ActionHistory.kind, ActionHistory.executed, ActionHistory.dry_run
        )
    ).all()
    total = executed = failed = dry = 0
    by_kind: dict[str, dict[str, int]] = {}
    for r in rows:
        cnt = int(r[3] or 0)
        kind = sanitize_text(r[0] or "UNKNOWN") or "UNKNOWN"
        ex, is_dry = bool(r[1]), bool(r[2])
        total += cnt
        bucket = by_kind.setdefault(kind, {"total": 0, "executed": 0, "failed": 0, "dry_run": 0})
        bucket["total"] += cnt
        if ex:
            executed += cnt
            bucket["executed"] += cnt
        elif is_dry:
            dry += cnt
            bucket["dry_run"] += cnt
        else:
            failed += cnt
            bucket["failed"] += cnt
    live_attempts = total - dry
    sr = round(executed / max(1, live_attempts), 4) if live_attempts > 0 else 0.0
    return (
        total,
        executed,
        sr,
        {
            "total": total,
            "executed": executed,
            "failed": failed,
            "dry_run": dry,
            "success_rate": sr,
            "by_kind": by_kind,
        },
    )


__all__ = [
    "summarize_actions",
    "summarize_planet_snapshots",
    "summarize_rank_snapshots",
    "summarize_spy_targets",
]
