"""Per-UTC-day points gained, Pig iron smelted, and PMK spent by sink for `mission_scoreboard.py`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import math

from backend.core import catalog as game_data
from scripts._plan_outcomes_metrics import Period, SeriesRow
from scripts.mission_scoreboard_furnace import FurnaceSampleRow, fmt_num, safe_float

# (ts, server_points | None, estimated_points)
RankSnapshotRow = tuple[float, int | None, float]
# (ts, sink, pmk_spent, spice_eq_spent)
SpendActionRow = tuple[float, str, float, float]

_STARBASE_SHIP_ID: int = 16
_SINK_KEYS: tuple[str, ...] = ("buildings", "research", "starbases", "other_ships")
_MAX_EDGE_EXTRAPOLATION_S: float = 1800.0
_RATES_SPICE = game_data.MERCHANT_RATES_IN_SPICE


def rank_snapshots_query(span: Sequence[object]) -> tuple[str, Sequence[object]]:
    """Return `(sql, params)` for reading `rank_snapshots` rows covering `span`."""
    return (
        "SELECT ts, server_points, estimated_points FROM rank_snapshots WHERE ts >= %s AND ts < %s ORDER BY ts, id",
        span,
    )


def _parse_details_obj(raw: object) -> dict[str, object]:
    if isinstance(raw, Mapping):
        return {str(k): v for k, v in raw.items()}
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        if isinstance(parsed, Mapping):
            return {str(k): v for k, v in parsed.items()}
    return {}


def unpack_rank_snapshots(raw_rows: Sequence[tuple[object, ...]]) -> list[RankSnapshotRow]:
    """Unpack `(ts, server_points, estimated_points)` rows from `rank_snapshots`."""
    out: list[RankSnapshotRow] = []
    for row in raw_rows:
        if len(row) < 3:
            continue
        ts = safe_float(row[0], 0.0)
        if ts <= 0.0:
            continue
        raw_sp = row[1]
        sp = int(raw_sp) if isinstance(raw_sp, int) and not isinstance(raw_sp, bool) and raw_sp >= 0 else None
        if sp is None and raw_sp is not None and not isinstance(raw_sp, bool):
            fv = safe_float(raw_sp)
            if math.isfinite(fv) and fv >= 0.0:
                sp = int(round(fv))
        est = max(0.0, safe_float(row[2], 0.0))
        out.append((ts, sp, est))
    out.sort(key=lambda r: r[0])
    return out


def _cost_vec_from_map(raw: object) -> tuple[float, float, float, float] | None:
    if not isinstance(raw, Mapping):
        return None
    vec = (
        max(0.0, safe_float(raw.get("pig_iron"), 0.0)),
        max(0.0, safe_float(raw.get("metal"), 0.0)),
        max(0.0, safe_float(raw.get("kryptonite"), 0.0)),
        max(0.0, safe_float(raw.get("spice"), 0.0)),
    )
    return vec if sum(vec) > 0.0 else None


def _research_level_cost(res_id: int, level: int) -> tuple[float, float, float, float] | None:
    if res_id <= 0 or level <= 0:
        return None
    unit = game_data.resolve_unit("research", f"r{res_id}")
    if not isinstance(unit, Mapping):
        return None
    levels = unit.get("levels")
    if isinstance(levels, Mapping):
        lvl_row = levels.get(level) or levels.get(str(level))
        if isinstance(lvl_row, Mapping):
            vec = _cost_vec_from_map(lvl_row.get("cost"))
            if vec is not None:
                return vec
    base = _cost_vec_from_map(unit.get("base_cost"))
    if base is None:
        return None
    scale = float(2 ** (level - 1))
    return (base[0] * scale, base[1] * scale, base[2] * scale, base[3] * scale)


def _ship_or_defense_cost(
    kind: str, unit_id: int, qty: int, target_name: str
) -> tuple[str, tuple[float, float, float, float]] | None:
    n = max(1, qty)
    if kind == "BUILD_DEFENSE":
        slug = game_data.DEFENSE_SLUG_BY_KEY.get(f"d{unit_id}", "")
        info = game_data.DEFENSES.get(slug) if slug else None
        base = _cost_vec_from_map(info.get("base_cost") if isinstance(info, Mapping) else None)
        return ("other_ships", (base[0] * n, base[1] * n, base[2] * n, base[3] * n)) if base is not None else None
    is_sb = unit_id == _STARBASE_SHIP_ID or "starbase" in target_name.lower()
    sink = "starbases" if is_sb else "other_ships"
    slug = game_data.SHIP_SLUG_BY_KEY.get(f"s{unit_id}", "")
    if not slug and is_sb:
        slug = game_data.SHIP_SLUG_BY_KEY.get(f"s{_STARBASE_SHIP_ID}", "")
    info = game_data.SHIPS.get(slug) if slug else None
    base = _cost_vec_from_map(info.get("base_cost") if isinstance(info, Mapping) else None)
    return (sink, (base[0] * n, base[1] * n, base[2] * n, base[3] * n)) if base is not None else None


def _cost_to_pmk_and_speq(cost: tuple[float, float, float, float]) -> tuple[float, float]:
    pmk = cost[0] + cost[1] + cost[2]
    speq = (
        cost[0] / _RATES_SPICE["pig_iron"]
        + cost[1] / _RATES_SPICE["metal"]
        + cost[2] / _RATES_SPICE["kryptonite"]
        + cost[3] / _RATES_SPICE["spice"]
    )
    return pmk, speq


def unpack_spend_actions(raw_action_rows: Sequence[tuple[object, ...]]) -> list[SpendActionRow]:
    """Extract executed PMK/SpiceEq spend rows by sink (`buildings`, `research`, `starbases`, `other_ships`)."""
    out: list[SpendActionRow] = []
    for row in raw_action_rows:
        if len(row) < 9:
            continue
        ts = safe_float(row[0], 0.0)
        kind = str(row[1] or "").strip().upper()
        if kind not in ("BUILD", "RESEARCH", "BUILD_SHIP", "BUILD_DEFENSE"):
            continue
        tid = int(safe_float(row[4], 0.0))
        tlvl = int(safe_float(row[5], 0.0))
        tname = str(row[6] or "")
        details = _parse_details_obj(row[8])
        cost = _cost_vec_from_map(details.get("cost"))
        sink = "buildings"
        if kind == "BUILD":
            if cost is None and tid > 0 and tlvl > 0:
                cost = _cost_vec_from_map(game_data.building_cost(tid, tlvl))
        elif kind == "RESEARCH":
            sink = "research"
            if cost is None:
                cost = _research_level_cost(tid, tlvl)
        else:
            ship_id = int(safe_float(details.get("ship_id"), float(tid)))
            qty = max(1, int(safe_float(details.get("quantity"), float(max(1, tlvl)))))
            is_sb = kind == "BUILD_SHIP" and (ship_id == _STARBASE_SHIP_ID or "starbase" in tname.lower())
            sink = "starbases" if is_sb else "other_ships"
            if cost is None:
                resolved = _ship_or_defense_cost(kind, ship_id, qty, tname)
                if resolved is not None:
                    sink, cost = resolved
        if cost is None:
            continue
        pmk, speq = _cost_to_pmk_and_speq(cost)
        if pmk > 0.0 or speq > 0.0:
            out.append((ts, sink, pmk, speq))
    return out


def _integrate_pig_smelted_for_day(
    furn_samples: Sequence[FurnaceSampleRow],
    day: Period,
) -> float:
    """Integrate `2.0 * realized metal_per_hour dt` across `day` (`0.0` when all furnaces idle)."""
    ordered = sorted(furn_samples, key=lambda r: r[0])
    in_day = [s for s in ordered if day.start <= s[0] < day.end]
    if not in_day:
        return float("nan")
    if all(s[3] <= 0.0 for s in in_day):
        return 0.0
    prev = [s for s in ordered if (day.start - 7200.0) <= s[0] < day.start]
    points: list[tuple[float, float]] = []
    if prev:
        points.append((day.start, prev[-1][3]))
    else:
        lead = min(in_day[0][0] - day.start, _MAX_EDGE_EXTRAPOLATION_S)
        if lead > 0.0:
            points.append((in_day[0][0] - lead, in_day[0][3]))
    for s in in_day:
        points.append((s[0], s[3]))
    tail = min(day.end - in_day[-1][0], _MAX_EDGE_EXTRAPOLATION_S)
    if tail > 0.0:
        points.append((in_day[-1][0] + tail, in_day[-1][3]))
    metal_total = 0.0
    for idx in range(len(points) - 1):
        t0, m0 = points[idx]
        t1, m1 = points[idx + 1]
        dt_h = max(0.0, t1 - t0) / 3600.0
        metal_total += 0.5 * (m0 + m1) * dt_h
    return 2.0 * metal_total


def _estimate_gross_pig_mined_for_day(series_rows: Sequence[SeriesRow], day: Period) -> float:
    in_day = [r for r in series_rows if day.start <= r[0] < day.end]
    if not in_day:
        return float("nan")
    gross_hr_mean = sum(max(0.0, r[2] + 2.0 * max(0.0, r[3])) for r in in_day) / float(len(in_day))
    return gross_hr_mean * max(0.0, day.hours)


def _points_delta_from_snapshots(
    rank_snaps: Sequence[RankSnapshotRow],
    day: Period,
) -> float | None:
    with_pts = [(ts, sp) for ts, sp, _est in rank_snaps if sp is not None]
    in_day = [(ts, sp) for ts, sp in with_pts if day.start <= ts < day.end]
    if not in_day:
        return None
    before = [(ts, sp) for ts, sp in with_pts if (day.start - 86_400.0) <= ts <= day.start]
    start_ts, start_pts = before[-1] if before else in_day[0]
    end_ts, end_pts = in_day[-1]
    if end_ts <= start_ts:
        return None
    return float(end_pts - start_pts)


def rank_metrics_for_day(
    rank_snaps: Sequence[RankSnapshotRow],
    furn_samples: Sequence[FurnaceSampleRow],
    series_rows: Sequence[SeriesRow],
    spend_actions: Sequence[SpendActionRow],
    day: Period,
) -> dict[str, object]:
    """Compute daily points gained, Pig iron smelted, and PMK spent by sink for `day`."""
    pmk_by_sink = {k: 0.0 for k in _SINK_KEYS}
    speq_total = 0.0
    for ts, sink, pmk, speq in spend_actions:
        if day.start <= ts < day.end:
            pmk_by_sink[sink] = pmk_by_sink.get(sink, 0.0) + pmk
            speq_total += speq
    pmk_total = sum(pmk_by_sink.values())

    snap_delta = _points_delta_from_snapshots(rank_snaps, day)
    if snap_delta is not None:
        pts_gained = snap_delta
        pts_source = "rank_snapshots"
    elif pmk_total > 0.0:
        pts_gained = pmk_total / 2000.0
        pts_source = "pmk_spend_fallback"
    else:
        pts_gained = float("nan")
        pts_source = "none"

    pig_smelted = _integrate_pig_smelted_for_day(furn_samples, day)
    gross_pig = _estimate_gross_pig_mined_for_day(series_rows, day)
    pig_smelt_pct = (
        (100.0 * pig_smelted / gross_pig)
        if math.isfinite(pig_smelted) and math.isfinite(gross_pig) and gross_pig > 0.0
        else float("nan")
    )
    smelt_pts_lost = (pig_smelted / 4000.0) if math.isfinite(pig_smelted) else float("nan")
    pts_per_1k_speq = (
        (pts_gained / (speq_total / 1000.0)) if math.isfinite(pts_gained) and speq_total > 0.0 else float("nan")
    )
    return {
        "points_gained": pts_gained,
        "points_source": pts_source,
        "pig_smelted": pig_smelted,
        "pig_smelted_pct": pig_smelt_pct,
        "smelting_points_lost": smelt_pts_lost,
        "pmk_spent": {**pmk_by_sink, "total": pmk_total},
        "spice_eq_spent_total": speq_total,
        "pts_per_1k_speq": pts_per_1k_speq,
    }


def format_rank_metrics_day_line(rm: Mapping[str, object]) -> str:
    """Render scoreboard lines for daily points gained, Pig iron smelted, and PMK spent by sink."""
    pts = fmt_num(rm.get("points_gained"), digits=0)
    src = str(rm.get("points_source") or "none")
    src_tag = " [PMK/2000 est]" if src == "pmk_spend_fallback" else ""
    smelt = fmt_num(rm.get("pig_smelted"), scale=1e6, digits=2, suffix="M")
    smelt_pct = fmt_num(rm.get("pig_smelted_pct"), digits=1, suffix="%")
    smelt_loss = fmt_num(rm.get("smelting_points_lost"), digits=0, suffix=" pts lost")
    raw_pmk = rm.get("pmk_spent")
    pmk = raw_pmk if isinstance(raw_pmk, Mapping) else {}
    tot = fmt_num(pmk.get("total"), scale=1e6, digits=2, suffix="M")
    bld = fmt_num(pmk.get("buildings"), scale=1e6, digits=2, suffix="M")
    res = fmt_num(pmk.get("research"), scale=1e6, digits=2, suffix="M")
    sb = fmt_num(pmk.get("starbases"), scale=1e6, digits=2, suffix="M")
    oth = fmt_num(pmk.get("other_ships"), scale=1e6, digits=2, suffix="M")
    eff = fmt_num(rm.get("pts_per_1k_speq"), digits=2, suffix=" pts/1k SpEq")
    line1 = (
        f"  points & smelting            +{pts} pts{src_tag}; "
        f"Pig smelted {smelt} ({smelt_pct}, {smelt_loss}); realized {eff}"
    )
    line2 = f"    PMK spent by sink          total {tot} (buildings {bld}, research {res}, starbases {sb}, other {oth})"
    return f"{line1}\n{line2}"


__all__ = [
    "RankSnapshotRow",
    "SpendActionRow",
    "format_rank_metrics_day_line",
    "rank_metrics_for_day",
    "rank_snapshots_query",
    "unpack_rank_snapshots",
    "unpack_spend_actions",
]
