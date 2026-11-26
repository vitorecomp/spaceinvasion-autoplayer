"""Read-only realized Blast furnace (`b2`) duty query for honest AI-Planner Pig/Metal baselines (`value-plan`)."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
import math

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.catalog import mine_production_per_hour
from backend.db.models import PlanetSnapshot
from backend.db.queries._hub_lender_inflows import parse_json_mapping
from backend.db.repos._helpers import round_ts, to_float, to_int

_MAX_STEP_HOURS: float = 0.5
_SNAPSHOT_PAD_S: float = 3600.0


@dataclass(frozen=True)
class FurnaceDutySample:
    """One observed normal-planet Blast furnace state point."""

    ts: float
    planet_id: int
    b2_level: int
    b2_pct: int
    b2_metal_cap_per_hour: float


@dataclass(frozen=True)
class FurnaceDutySummary:
    """Capacity-weighted EWMA realized furnace duty and implied Pig burn / Metal output per hour."""

    duty_ratio: float
    realized_metal_per_hour: float
    realized_pig_burn_per_hour: float
    total_cap_metal_per_hour: float
    sample_hours: float


def compute_realized_furnace_duty(
    samples: Sequence[FurnaceDutySample],
    *,
    since_ts: float,
    until_ts: float,
    half_life_hours: float = 72.0,
) -> FurnaceDutySummary:
    """Compute capacity-weighted EWMA Blast furnace duty in `[0, 1]` over `[since_ts, until_ts]`."""
    eff_since = float(since_ts)
    eff_until = float(until_ts)
    if not (math.isfinite(eff_since) and math.isfinite(eff_until)) or eff_until <= eff_since or not samples:
        return FurnaceDutySummary(0.0, 0.0, 0.0, 0.0, 0.0)
    hl = max(1.0, float(half_life_hours))
    tau_s = hl * 3600.0 / math.log(2.0)

    by_pid: dict[int, list[FurnaceDutySample]] = defaultdict(list)
    for row in samples:
        if row.planet_id > 0 and math.isfinite(row.ts):
            by_pid[int(row.planet_id)].append(row)

    on_weighted = 0.0
    cap_weighted = 0.0
    total_dt_h = 0.0
    latest_cap_by_pid: dict[int, float] = {}

    for pid, rows in by_pid.items():
        rows.sort(key=lambda r: r.ts)
        for row in rows:
            if row.ts <= eff_until and row.b2_level > 0 and row.b2_metal_cap_per_hour > 0.0:
                latest_cap_by_pid[pid] = float(row.b2_metal_cap_per_hour)
        for idx in range(1, len(rows)):
            prev = rows[idx - 1]
            nxt = rows[idx]
            if nxt.ts <= eff_since or prev.ts >= eff_until:
                continue
            if prev.b2_level <= 0 or prev.b2_metal_cap_per_hour <= 0.0:
                continue
            lo_t = max(prev.ts, eff_since)
            hi_t = min(nxt.ts, eff_until)
            dt_h = min(_MAX_STEP_HOURS, max(0.0, (hi_t - lo_t) / 3600.0))
            if dt_h <= 0.0:
                continue
            age = max(0.0, eff_until - hi_t)
            wt = math.exp(-age / tau_s)
            pct = max(0, min(100, int(prev.b2_pct))) / 100.0
            cap_part = prev.b2_metal_cap_per_hour * dt_h
            cap_weighted += wt * cap_part
            on_weighted += wt * cap_part * pct
            total_dt_h += dt_h

    if cap_weighted <= 0.0:
        return FurnaceDutySummary(0.0, 0.0, 0.0, sum(latest_cap_by_pid.values()), 0.0)
    duty = max(0.0, min(1.0, on_weighted / cap_weighted))
    tot_cap = sum(latest_cap_by_pid.values())
    real_metal = tot_cap * duty
    return FurnaceDutySummary(
        duty_ratio=round(duty, 6),
        realized_metal_per_hour=round(real_metal, 2),
        realized_pig_burn_per_hour=round(2.0 * real_metal, 2),
        total_cap_metal_per_hour=round(tot_cap, 2),
        sample_hours=round(total_dt_h / max(1, len(latest_cap_by_pid)), 2),
    )


def query_realized_furnace_duty(
    session: Session,
    *,
    since_ts: float,
    until_ts: float | None = None,
    half_life_hours: float = 72.0,
    speedup_factor: float = 1.0,
) -> FurnaceDutySummary:
    """Query normal-planet `planet_snapshots` for EWMA realized Blast furnace duty (`#844(1)`)."""
    eff_since = float(since_ts)
    eff_until = round_ts(until_ts)
    if eff_until <= eff_since:
        return FurnaceDutySummary(0.0, 0.0, 0.0, 0.0, 0.0)
    speed = max(0.1, float(speedup_factor))
    rows = session.execute(
        select(
            PlanetSnapshot.ts,
            PlanetSnapshot.planet_id,
            PlanetSnapshot.buildings_json,
            PlanetSnapshot.economy_rates_json,
        )
        .where(
            PlanetSnapshot.planet_type == "normal",
            PlanetSnapshot.ts >= max(0.0, eff_since - _SNAPSHOT_PAD_S),
            PlanetSnapshot.ts <= eff_until + _SNAPSHOT_PAD_S,
        )
        .order_by(PlanetSnapshot.ts.asc(), PlanetSnapshot.id.asc())
    ).all()
    if not rows:
        return FurnaceDutySummary(0.0, 0.0, 0.0, 0.0, 0.0)
    cap_cache: dict[int, float] = {}
    samples: list[FurnaceDutySample] = []
    for ts_r, pid_r, bldg_r, eco_r in rows:
        pid = to_int(pid_r, 0)
        if pid <= 0:
            continue
        b_map = parse_json_mapping(bldg_r)
        b2 = max(0, to_int(b_map.get("b2"), 0))
        if b2 <= 0:
            continue
        e_map = parse_json_mapping(eco_r)
        raw_pct = e_map.get("resource2")
        if raw_pct is None:
            continue
        pct = max(0, min(100, to_int(raw_pct, 0)))
        cap_hr = cap_cache.get(b2)
        if cap_hr is None:
            cap_hr = cap_cache[b2] = max(0.0, float(mine_production_per_hour(2, b2)) * speed)
        samples.append(
            FurnaceDutySample(
                ts=to_float(ts_r, 0.0),
                planet_id=pid,
                b2_level=b2,
                b2_pct=pct,
                b2_metal_cap_per_hour=cap_hr,
            )
        )
    return compute_realized_furnace_duty(
        samples, since_ts=eff_since, until_ts=eff_until, half_life_hours=half_life_hours
    )


__all__ = [
    "FurnaceDutySample",
    "FurnaceDutySummary",
    "compute_realized_furnace_duty",
    "query_realized_furnace_duty",
]
