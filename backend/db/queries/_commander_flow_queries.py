"""Commander flow telemetry and own-battle debris system ORM queries."""

from __future__ import annotations

from collections.abc import Sequence
import json
import math
import statistics

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.core.coords import normalize_coords
from backend.core.page_cost import STOP_GAP_SECONDS
from backend.db.models import (
    ActionHistory,
    BattleReport,
    GalaxyScanHistory,
    GalaxySlot,
    HourlyProductionHistory,
    RuntimeEvent,
)
from backend.db.repos._helpers import to_float, to_int

EVENT_SWEEP_DEFERRED_TICK = "sweep_deferred_tick"


def _parse_gal_sys(coords: str) -> tuple[int, int] | None:
    norm = normalize_coords(coords)
    if not norm:
        return None
    parts = norm.split(":")
    if len(parts) != 3:
        return None
    try:
        gal, sys_n = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    if gal >= 1 and 1 <= sys_n <= 400:
        return (gal, sys_n)
    return None


def _percentile(sorted_vals: Sequence[float], pct: float) -> float | None:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    pos = max(0.0, min(1.0, float(pct))) * (len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(sorted_vals[lo])
    frac = pos - lo
    return float(sorted_vals[lo] + frac * (sorted_vals[hi] - sorted_vals[lo]))


def _extract_ready_wait_seconds(raw_details: object) -> float | None:
    parsed: object = raw_details
    if isinstance(raw_details, str) and raw_details.strip():
        try:
            parsed = json.loads(raw_details)
        except ValueError:
            return None
    if not isinstance(parsed, dict):
        return None
    raw_val = parsed.get("ready_wait_seconds")
    if isinstance(raw_val, bool) or raw_val is None:
        return None
    val = to_float(raw_val, float("nan"))
    if not math.isfinite(val) or val < 0.0:
        return None
    return val


def query_recent_own_battle_debris_systems(
    session: Session,
    *,
    since_ts: float,
) -> set[tuple[int, int]]:
    """Return `(galaxy, system)` pairs whose only fresh debris comes from our own recent battle reports."""
    cutoff = to_float(since_ts, 0.0)
    br_rows = session.execute(
        select(BattleReport.target_coords).where(
            BattleReport.ts >= cutoff,
            (BattleReport.debris_pig_iron + BattleReport.debris_metal) > 0,
        )
    ).all()
    own_coords_by_sys: dict[tuple[int, int], set[str]] = {}
    for (raw_c,) in br_rows:
        norm = normalize_coords(str(raw_c or ""))
        gs = _parse_gal_sys(norm)
        if norm and gs is not None:
            own_coords_by_sys.setdefault(gs, set()).add(norm)
    if not own_coords_by_sys:
        return set()

    galaxies = sorted({g for g, _ in own_coords_by_sys})
    systems = sorted({s for _, s in own_coords_by_sys})
    slot_rows = session.execute(
        select(GalaxySlot.galaxy, GalaxySlot.system, GalaxySlot.coords).where(
            GalaxySlot.has_debris == 1,
            GalaxySlot.galaxy.in_(galaxies),
            GalaxySlot.system.in_(systems),
        )
    ).all()
    external_debris_sys: set[tuple[int, int]] = set()
    for gal, sys_n, raw_c in slot_rows:
        gs = (to_int(gal, 0), to_int(sys_n, 0))
        if gs not in own_coords_by_sys:
            continue
        norm = normalize_coords(str(raw_c or ""))
        if norm and norm not in own_coords_by_sys[gs]:
            external_debris_sys.add(gs)
    return set(own_coords_by_sys.keys()) - external_debris_sys


def query_commander_flow_metrics(
    session: Session,
    *,
    now_ts: float,
    window_seconds: float = 86_400.0,
) -> dict[str, object]:
    """Compute 24h Commander throughput, raid ready-to-launch wait (med/p90), and sweep deferrals."""
    until = to_float(now_ts, 0.0)
    win = max(60.0, to_float(window_seconds, 86_400.0))
    since = until - win

    act_rows = session.execute(
        select(ActionHistory.kind, ActionHistory.details_json).where(
            ActionHistory.executed == 1,
            ActionHistory.dry_run == 0,
            ActionHistory.kind != "SCAN_GALAXY",
            ActionHistory.ts >= since,
            ActionHistory.ts <= until,
        )
    ).all()
    actions_cnt = len(act_rows)
    raids_cnt = 0
    raid_waits_min: list[float] = []
    for raw_kind, raw_details in act_rows:
        if str(raw_kind or "").strip().upper() == "ATTACK":
            raids_cnt += 1
            wait_s = _extract_ready_wait_seconds(raw_details)
            if wait_s is not None:
                raid_waits_min.append(wait_s / 60.0)

    series_rows = session.execute(
        select(HourlyProductionHistory.recorded_at)
        .where(
            HourlyProductionHistory.recorded_at >= since,
            HourlyProductionHistory.recorded_at <= until,
        )
        .order_by(HourlyProductionHistory.recorded_at.asc())
    ).all()
    run_s = 0.0
    prev_ts: float | None = None
    for (raw_t,) in series_rows:
        cur_t = to_float(raw_t, 0.0)
        if prev_ts is not None:
            step = cur_t - prev_ts
            if 0.0 < step <= STOP_GAP_SECONDS:
                run_s += step
        prev_ts = cur_t
    running_h = run_s / 3600.0
    eff_hours = running_h if running_h >= (1.0 / 60.0) else (win / 3600.0)

    deferred_cnt = to_int(
        session.execute(
            select(func.count())
            .select_from(RuntimeEvent)
            .where(
                RuntimeEvent.kind == EVENT_SWEEP_DEFERRED_TICK,
                RuntimeEvent.ts >= since,
                RuntimeEvent.ts <= until,
            )
        ).scalar_one_or_none(),
        0,
    )

    raid_waits_min.sort()
    med_min = round(float(statistics.median(raid_waits_min)), 2) if raid_waits_min else None
    p90_raw = _percentile(raid_waits_min, 0.90)
    p90_min = round(p90_raw, 2) if p90_raw is not None else None
    return {
        "actions_24h": actions_cnt,
        "raids_24h": raids_cnt,
        "running_hours_24h": round(running_h, 2),
        "actions_per_hour": round(actions_cnt / eff_hours, 2) if eff_hours > 0.0 else 0.0,
        "raids_per_hour": round(raids_cnt / eff_hours, 2) if eff_hours > 0.0 else 0.0,
        "raid_wait_median_minutes": med_min,
        "raid_wait_p90_minutes": p90_min,
        "raid_wait_samples": len(raid_waits_min),
        "sweep_deferred_ticks_24h": max(0, deferred_cnt),
    }


def query_galaxy_scan_count_since(
    session: Session,
    *,
    since_ts: float,
) -> int:
    """Count `galaxy_scan_history` rows recorded strictly after `since_ts` (or all rows if `since_ts <= 0`)."""
    cutoff = to_float(since_ts, 0.0)
    stmt = select(func.count()).select_from(GalaxyScanHistory)
    if cutoff > 0.0:
        stmt = stmt.where(GalaxyScanHistory.ts > cutoff)
    return max(0, to_int(session.execute(stmt).scalar_one_or_none(), 0))


__all__ = [
    "EVENT_SWEEP_DEFERRED_TICK",
    "query_commander_flow_metrics",
    "query_galaxy_scan_count_since",
    "query_recent_own_battle_debris_systems",
]
