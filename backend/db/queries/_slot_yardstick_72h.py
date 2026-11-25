"""72h empirical surge CDF and weighted yield aggregation for `slot_cap_value`."""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
import math
import statistics

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.coords import normalize_coords
from backend.core.resource_weights import mean_resource_weight, normalize_resource_weights, weighted_resource_value
from backend.db.models import PlanEvalSample
from backend.db.repos._helpers import to_float, to_int

SLOT_VALUE_WINDOW_72H_S: float = 259_200.0
SLOT_VALUE_MIN_SPAN_S: float = SLOT_VALUE_WINDOW_72H_S - 1800.0
SLOT_VALUE_GRID_STEP_S: float = 300.0
SLOT_VALUE_HORIZONS_H: tuple[int, ...] = (2, 4, 6, 8, 10, 12, 14, 16, 20, 24, 28)
SLOT_VALUE_HIST_MAX_K: int = 20
SLOT_VALUE_MIN_ROWS: int = 5
_HIGH_KINDS: frozenset[str] = frozenset({"ATTACK", "TRANSPORT", "STATION"})
_VALUE_KINDS: frozenset[str] = frozenset({"ATTACK", "TRANSPORT"})


@dataclass(frozen=True)
class HighLaunch72h:
    """Normalized executed high-value fleet launch record inside trailing 72h."""

    ts: float
    kind: str
    pid: int
    coords: str
    rt_s: float
    rph_meq: float
    rph_raw: float = 0.0


def _parse_json_seq(raw: object) -> Sequence[object]:
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            return ()
        if isinstance(parsed, Sequence) and not isinstance(parsed, (str, bytes)):
            return parsed
    return ()


def launch_weighted_rph(
    details: Mapping[str, object],
    rt_s: float,
    resource_weights: Mapping[str, float] | None = None,
) -> float:
    """Compute resource-weighted yield (`meq/h`) for one executed `ATTACK` or `TRANSPORT` launch."""
    if rt_s <= 0.0:
        return 0.0
    res_src = details.get("resources") if isinstance(details.get("resources"), Mapping) else details.get("cost")
    if not isinstance(res_src, Mapping):
        plan_obj = details.get("plan")
        if isinstance(plan_obj, Mapping) and isinstance(plan_obj.get("cost"), Mapping):
            res_src = plan_obj.get("cost")
    if isinstance(res_src, Mapping):
        val_meq = weighted_resource_value(res_src, resource_weights)
    else:
        val_raw = to_float(details.get("value_total"), 0.0)
        if val_raw > 0.0:
            val_meq = val_raw * mean_resource_weight(resource_weights)
        else:
            rph_raw = to_float(details.get("value_per_slot_hour"), 0.0)
            val_meq = rph_raw * (rt_s / 3600.0) * mean_resource_weight(resource_weights)
    return val_meq / (rt_s / 3600.0) if val_meq > 0.0 else 0.0


def _grid_from_plan_eval(
    session: Session,
    *,
    since_72h: float,
    now: float,
    n_grid: int,
) -> tuple[dict[int, tuple[int, list[int]]], dict[int, str]] | None:
    pe_rows = session.execute(
        select(PlanEvalSample.ts, PlanEvalSample.colonies_json)
        .where(PlanEvalSample.ts >= since_72h - 3600.0, PlanEvalSample.ts <= now)
        .order_by(PlanEvalSample.ts.asc(), PlanEvalSample.id.asc())
    ).all()
    if len(pe_rows) < 2:
        return None
    per_pid: dict[int, list[tuple[float, int]]] = {}
    coords_by_pid: dict[int, str] = {}
    saw_slots = False
    earliest_slot_ts: float | None = None
    for raw_ts, raw_cols in pe_rows:
        t_val = to_float(raw_ts, 0.0)
        for item in _parse_json_seq(raw_cols):
            if not isinstance(item, Mapping):
                continue
            pid = to_int(item.get("planet_id"), 0)
            slots = item.get("slots")
            if pid <= 0 or not isinstance(slots, Mapping):
                continue
            missions = slots.get("missions")
            if not isinstance(missions, Mapping):
                continue
            saw_slots = True
            if earliest_slot_ts is None:
                earliest_slot_ts = t_val
            hi_cnt = (
                max(0, to_int(missions.get("attack"), 0))
                + max(0, to_int(missions.get("transport"), 0))
                + max(0, to_int(missions.get("station"), 0))
            )
            per_pid.setdefault(pid, []).append((t_val, hi_cnt))
            nc = normalize_coords(str(item.get("coords") or ""))
            if nc and pid not in coords_by_pid:
                coords_by_pid[pid] = nc
    if not saw_slots or earliest_slot_ts is None or (now - earliest_slot_ts) < SLOT_VALUE_MIN_SPAN_S:
        return None
    grids: dict[int, tuple[int, list[int]]] = {}
    for pid, series in per_pid.items():
        first_ts = series[0][0]
        start_gi = max(0, min(n_grid - 1, math.ceil((first_ts - since_72h) / SLOT_VALUE_GRID_STEP_S)))
        arr = [0] * n_grid
        j = 0
        for gi in range(n_grid):
            tc = since_72h + gi * SLOT_VALUE_GRID_STEP_S
            while j + 1 < len(series) and series[j + 1][0] <= tc:
                j += 1
            arr[gi] = series[j][1]
        grids[pid] = (start_gi, arr)
    return grids, coords_by_pid


def _grid_from_action_history(
    launches: Sequence[HighLaunch72h],
    *,
    since_72h: float,
    now: float,
    n_grid: int,
) -> tuple[dict[int, tuple[int, list[int]]], dict[int, str]] | None:
    if not launches:
        return None
    earliest_ts = min(row.ts for row in launches)
    if (now - earliest_ts) < SLOT_VALUE_MIN_SPAN_S:
        return None
    ivs_by_pid: dict[int, list[tuple[float, float]]] = {}
    coords_by_pid: dict[int, str] = {}
    for row in launches:
        ivs_by_pid.setdefault(row.pid, []).append((row.ts, row.ts + row.rt_s))
        if row.coords and row.pid not in coords_by_pid:
            coords_by_pid[row.pid] = row.coords
    grids: dict[int, tuple[int, list[int]]] = {}
    for pid, ivs in ivs_by_pid.items():
        arr = [0] * n_grid
        for gi in range(n_grid):
            tc = since_72h + gi * SLOT_VALUE_GRID_STEP_S
            arr[gi] = sum(1 for t0, t1 in ivs if t0 <= tc < t1)
        grids[pid] = (0, arr)
    return grids, coords_by_pid


def _horizon_exceedance_cdfs(
    arr: Sequence[int],
    *,
    start_gi: int,
    w_steps: int,
    max_k: int = SLOT_VALUE_HIST_MAX_K,
) -> tuple[list[float], list[float], float] | None:
    n_grid = len(arr)
    end_gi = n_grid - w_steps
    n_obs = end_gi - start_gi
    if n_obs <= 0:
        return None
    d_ge = [0] * (max_k + 1)
    p_ge = [0] * (max_k + 1)
    dq: deque[int] = deque()
    for i in range(start_gi, n_grid):
        val = arr[i]
        while dq and arr[dq[-1]] <= val:
            dq.pop()
        dq.append(i)
        u = i - w_steps
        if u >= start_gi:
            while dq[0] < u:
                dq.popleft()
            pk = arr[dq[0]]
            dh = min(max_k, max(0, pk - arr[u]))
            ch = min(max_k, max(0, pk))
            for k in range(dh + 1):
                d_ge[k] += 1
            for k in range(ch + 1):
                p_ge[k] += 1
    win_h = max(1.0, (n_obs * SLOT_VALUE_GRID_STEP_S) / 3600.0)
    return (
        [round(d_ge[k] / n_obs, 6) for k in range(max_k + 1)],
        [round(p_ge[k] / n_obs, 6) for k in range(max_k + 1)],
        round(win_h, 3),
    )


def _colony_value_bucket(
    *,
    start_gi: int,
    arr: Sequence[int],
    rph_vals: Sequence[float],
    rph_raw_vals: Sequence[float] = (),
    rt_h_vals: Sequence[float],
    emp_h_hi: float,
) -> dict[str, object]:
    h_hi = (sum(rt_h_vals) / len(rt_h_vals)) if len(rt_h_vals) >= SLOT_VALUE_MIN_ROWS else emp_h_hi
    med_w = float(statistics.median(rph_vals)) if rph_vals else 0.0
    med_n = float(statistics.median(rph_raw_vals)) if rph_raw_vals else 0.0
    r_hi_meq = round(max(med_w, med_n), 2) if (rph_vals or rph_raw_vals) else None
    surge_ge: dict[str, list[float]] = {}
    peak_ge: dict[str, list[float]] = {}
    win_h_map: dict[str, float] = {}
    for hw in SLOT_VALUE_HORIZONS_H:
        w_steps = max(1, math.ceil((hw * 3600.0) / SLOT_VALUE_GRID_STEP_S))
        res = _horizon_exceedance_cdfs(arr, start_gi=start_gi, w_steps=w_steps)
        if res is None:
            continue
        hk = str(hw)
        surge_ge[hk], peak_ge[hk], win_h_map[hk] = res
    return {
        "r_hi_meq": r_hi_meq,
        "r_hi_meq_count": max(len(rph_vals), len(rph_raw_vals)),
        "h_hi": round(max(0.0, h_hi), 4),
        "surge_ge": surge_ge,
        "peak_ge": peak_ge,
        "win_h_by_hw": win_h_map,
    }


def build_value_gate_72h(
    session: Session,
    *,
    now: float,
    launches_72h: Sequence[HighLaunch72h],
    coords_by_pid: Mapping[int, str],
    resource_weights: Mapping[str, float] | None = None,
) -> dict[str, object] | None:
    """Build trailing-72h empirical surge CDF & `R_hi_meq` payload, or `None` on cold start."""
    since_72h = max(0.0, float(now) - SLOT_VALUE_WINDOW_72H_S)
    n_grid = int(SLOT_VALUE_WINDOW_72H_S / SLOT_VALUE_GRID_STEP_S) + 1
    grid_res = _grid_from_plan_eval(session, since_72h=since_72h, now=float(now), n_grid=n_grid)
    if grid_res is None:
        grid_res = _grid_from_action_history(launches_72h, since_72h=since_72h, now=float(now), n_grid=n_grid)
    if grid_res is None:
        return None
    grids, pe_coords = grid_res

    emp_rt_h: list[float] = []
    emp_rph_meq: list[float] = []
    emp_rph_raw: list[float] = []
    by_pid_rt_h: dict[int, list[float]] = {}
    by_pid_rph: dict[int, list[float]] = {}
    by_pid_rph_raw: dict[int, list[float]] = {}
    for row in launches_72h:
        if row.kind not in _HIGH_KINDS or row.rt_s <= 0.0:
            continue
        rt_h = row.rt_s / 3600.0
        emp_rt_h.append(rt_h)
        by_pid_rt_h.setdefault(row.pid, []).append(rt_h)
        if row.kind in _VALUE_KINDS:
            if row.rph_meq > 0.0:
                emp_rph_meq.append(row.rph_meq)
                by_pid_rph.setdefault(row.pid, []).append(row.rph_meq)
            raw_v = row.rph_raw if row.rph_raw > 0.0 else (row.rph_meq if resource_weights is None else 0.0)
            if raw_v > 0.0:
                emp_rph_raw.append(raw_v)
                by_pid_rph_raw.setdefault(row.pid, []).append(raw_v)

    emp_h_hi = (sum(emp_rt_h) / len(emp_rt_h)) if len(emp_rt_h) >= SLOT_VALUE_MIN_ROWS else 2.0
    emp_med_w = float(statistics.median(emp_rph_meq)) if emp_rph_meq else 0.0
    emp_med_n = float(statistics.median(emp_rph_raw)) if emp_rph_raw else 0.0
    emp_r_hi_meq = round(max(emp_med_w, emp_med_n), 2) if (emp_rph_meq or emp_rph_raw) else None

    by_planet: dict[str, dict[str, object]] = {}
    for pid in sorted(set(grids) | set(by_pid_rph) | set(by_pid_rph_raw)):
        start_gi, arr = grids.get(pid, (0, [0] * n_grid))
        bucket = _colony_value_bucket(
            start_gi=start_gi,
            arr=arr,
            rph_vals=by_pid_rph.get(pid, ()),
            rph_raw_vals=by_pid_rph_raw.get(pid, ()),
            rt_h_vals=by_pid_rt_h.get(pid, ()),
            emp_h_hi=emp_h_hi,
        )
        by_planet[str(pid)] = bucket
        c_key = pe_coords.get(pid) or coords_by_pid.get(pid)
        if c_key and c_key not in by_planet:
            by_planet[c_key] = bucket

    return {
        "window_hours": 72.0,
        "step_seconds": SLOT_VALUE_GRID_STEP_S,
        "horizons_h": list(SLOT_VALUE_HORIZONS_H),
        "resource_weights": normalize_resource_weights(resource_weights) if resource_weights is not None else None,
        "empire": {
            "r_hi_meq": emp_r_hi_meq,
            "r_hi_meq_count": max(len(emp_rph_meq), len(emp_rph_raw)),
            "h_hi": round(max(0.0, emp_h_hi), 4),
        },
        "by_planet": by_planet,
    }


__all__ = [
    "HighLaunch72h",
    "SLOT_VALUE_GRID_STEP_S",
    "SLOT_VALUE_HIST_MAX_K",
    "SLOT_VALUE_HORIZONS_H",
    "SLOT_VALUE_MIN_ROWS",
    "SLOT_VALUE_MIN_SPAN_S",
    "SLOT_VALUE_WINDOW_72H_S",
    "build_value_gate_72h",
    "launch_weighted_rph",
]
