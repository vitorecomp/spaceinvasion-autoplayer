"""Pure per-UTC-day and gate-economics metrics for `scripts/mission_scoreboard.py`.

Every function takes plain tuples already read from PostgreSQL in chronological order and returns
deterministic dicts/floats with zero database or wall-clock access, so each rule is unit-testable.
"""

from __future__ import annotations

import bisect
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import datetime as dt
import math
import statistics

from scripts._plan_outcomes_metrics import (
    RESOURCES,
    STOP_GAP_SECONDS,
    PageSample,
    Period,
    SeriesRow,
    count_by_key,
    overlap_sum,
    pages_by_purpose,
    parse_utc,
    running_stats,
)

WAIT_RESOURCE_BY_STATE: dict[str, str] = {
    "waiting_pig_iron": "pig_iron",
    "waiting_metal": "metal",
    "waiting_kryptonite": "kryptonite",
    "waiting_spice": "spice",
}
CHURN_RETURN_WINDOW_SECONDS: float = 21_600.0
DEFAULT_MANUAL_SETTINGS_BASELINE_UTC: str = "2026-11-24T21:28:26Z"

StarbaseOrderRow = tuple[float, int]
# (ts, docked, in_flight, queued, phase, idle_funded)
StarbaseSampleRow = tuple[float, int, int, int, str, bool]
# (ts, outcome, pig_iron, metal, kryptonite, spice, attacker_lost_spice)
BattleRow = tuple[float, str, float, float, float, float, float]
# (hour_bucket, stolen_total, recycled_total)
LootBucketRow = tuple[float, float, float]
# (ts, planet_id, coords, state, missing_by_resource)
ColonySampleRow = tuple[float, int, str, str, Mapping[str, float]]
GateEventRow = tuple[float, str]
# (detected_ts, end_ts, is_cleared)
GateInterval = tuple[float, float, bool]
# (ts, slot_yardstick_map, fleet_missions_count_map)
SlotSampleRow = tuple[float, Mapping[str, float], Mapping[str, float]]
# (ts, origin_pid, origin_coords, dest_pid, dest_coords, kind_class, cargo_by_res, round_trip_s)
TransportRow = tuple[float, int, str, int, str, str, Mapping[str, float], float]
ConfigHistoryRow = tuple[int, float, Mapping[str, object]]
ManualConfigChange = tuple[float, dict[str, tuple[object, object]]]
RaidWaitRow = tuple[float, float]


def default_since_for_days(until: float, days: int) -> float:
    """Return UTC midnight `days - 1` calendar days before `until`'s UTC date."""
    if days < 1:
        raise ValueError(f"--days must be >= 1, got {days}")
    until_dt = dt.datetime.fromtimestamp(until, dt.timezone.utc)
    midnight = until_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    return (midnight - dt.timedelta(days=days - 1)).timestamp()


def build_utc_days(since: float, until: float) -> list[Period]:
    """Partition `[since, until)` into consecutive per-UTC-day `Period` slices (`YYYY-MM-DD`)."""
    if not (math.isfinite(since) and math.isfinite(until)) or since >= until:
        return []
    days: list[Period] = []
    cur = since
    while cur < until:
        cur_dt = dt.datetime.fromtimestamp(cur, dt.timezone.utc)
        next_midnight = (cur_dt.replace(hour=0, minute=0, second=0, microsecond=0) + dt.timedelta(days=1)).timestamp()
        seg_end = min(until, next_midnight)
        if seg_end > cur:
            days.append(Period(cur_dt.strftime("%Y-%m-%d"), cur, seg_end))
        cur = seg_end
    return days


def running_income_stats(
    series: Sequence[SeriesRow],
    loot: Sequence[LootBucketRow],
    period: Period,
    *,
    gap_s: float = STOP_GAP_SECONDS,
) -> dict[str, float]:
    """Compute running hours plus mine, fleet (raids + recycles), and total income per running hour."""
    run = running_stats(series, period, gap_s=gap_s)
    running_h = run["running_hours"]
    weighted_mines = seconds = 0.0
    for cur, nxt in zip(series, series[1:], strict=False):
        step = nxt[0] - cur[0]
        if not period.holds(cur[0]) or step <= 0.0 or step > gap_s:
            continue
        weighted_mines += (cur[2] + cur[3] + cur[4] + cur[5]) * step
        seconds += step
    stolen = overlap_sum([(r[0], r[1]) for r in loot], period)
    recycled = overlap_sum([(r[0], r[2]) for r in loot], period)
    if running_h <= 0.0 or seconds <= 0.0:
        return {
            "running_hours": 0.0,
            "mines_per_running_hour": float("nan"),
            "fleet_per_running_hour": float("nan"),
            "total_per_running_hour": float("nan"),
        }
    mines_h = weighted_mines / seconds
    fleet_h = (stolen + recycled) / running_h
    return {
        "running_hours": running_h,
        "mines_per_running_hour": mines_h,
        "fleet_per_running_hour": fleet_h,
        "total_per_running_hour": mines_h + fleet_h,
    }


def starbases_for_day(
    orders: Sequence[StarbaseOrderRow],
    samples: Sequence[StarbaseSampleRow],
    period: Period,
    *,
    gap_s: float = STOP_GAP_SECONDS,
) -> dict[str, object]:
    """Starbases ordered, finished, docked, and idle-funded shipyard hours inside `period`."""
    day_orders = [qty for ts, qty in orders if period.holds(ts)]
    ordered = sum(max(1, int(q)) for q in day_orders)
    finished = 0
    prev_owned: int | None = None
    docked_start: int | None = None
    owned_start: int | None = None
    last_sample: StarbaseSampleRow | None = None
    for row in samples:
        ts, docked, in_flight, _queued, _phase, _idle = row
        if ts >= period.end:
            break
        owned = max(0, int(docked)) + max(0, int(in_flight))
        if period.holds(ts):
            if docked_start is None:
                docked_start = last_sample[1] if last_sample is not None else int(docked)
                owned_start = (
                    (max(0, int(last_sample[1])) + max(0, int(last_sample[2]))) if last_sample is not None else owned
                )
            if prev_owned is not None and owned > prev_owned:
                finished += owned - prev_owned
        prev_owned = owned
        last_sample = row

    idle_s = 0.0
    for cur, nxt in zip(samples, samples[1:], strict=False):
        step = nxt[0] - cur[0]
        if period.holds(cur[0]) and 0.0 < step <= gap_s and cur[5]:
            idle_s += step

    if last_sample is None:
        return {
            "ordered": ordered,
            "order_actions": len(day_orders),
            "finished": finished,
            "docked_start": None,
            "docked_end": None,
            "in_flight_end": None,
            "owned_start": None,
            "owned_end": None,
            "queued_end": None,
            "phase_end": None,
            "idle_funded_hours": idle_s / 3600.0,
        }
    docked_end = int(last_sample[1])
    in_flight_end = int(last_sample[2])
    owned_end = max(0, docked_end) + max(0, in_flight_end)
    return {
        "ordered": ordered,
        "order_actions": len(day_orders),
        "finished": finished,
        "docked_start": docked_start if docked_start is not None else docked_end,
        "docked_end": docked_end,
        "in_flight_end": in_flight_end,
        "owned_start": owned_start if owned_start is not None else owned_end,
        "owned_end": owned_end,
        "queued_end": int(last_sample[3]),
        "phase_end": last_sample[4] or None,
        "idle_funded_hours": idle_s / 3600.0,
    }


def raids_for_day(
    attack_ts: Sequence[float],
    battles: Sequence[BattleRow],
    period: Period,
    *,
    missing_detail_events: Sequence[tuple[float, float]] = (),
) -> dict[str, object]:
    """Executed ATTACK launches, battle wins/losses, and captured loot inside `period`."""
    launches = sum(1 for ts in attack_ts if period.holds(ts))
    by_res = dict.fromkeys(RESOURCES, 0.0)
    wins = losses = 0
    lost_spice = 0.0
    for ts, outcome, pig, met, kry, spi, att_lost in battles:
        if not period.holds(ts):
            continue
        out_l = outcome.strip().lower()
        if out_l == "win":
            wins += 1
        elif out_l == "loss":
            losses += 1
        by_res["pig_iron"] += max(0.0, pig)
        by_res["metal"] += max(0.0, met)
        by_res["kryptonite"] += max(0.0, kry)
        by_res["spice"] += max(0.0, spi)
        lost_spice += max(0.0, att_lost)
    miss_rows = [(ts, est) for ts, est in missing_detail_events if period.holds(ts)]
    miss_cnt = len(miss_rows)
    miss_raw = sum(max(0.0, est) for _ts, est in miss_rows)
    loot_total = sum(by_res.values())
    return {
        "attacks_launched": launches,
        "battles_won": wins,
        "battles_lost": losses,
        "loot_total": round(loot_total),
        "loot_by_resource": {k: round(v) for k, v in by_res.items()},
        "loot_per_win": loot_total / wins if wins > 0 else float("nan"),
        "attacker_lost_spice": round(lost_spice),
        "detail_missing_count": miss_cnt,
        "detail_missing_raw": round(miss_raw),
    }


@dataclass
class _ColonyWaitAcc:
    planet_id: int
    coords: str
    samples: int = 0
    building: int = 0
    waiting: int = 0
    inbound: int = 0
    waiting_by_resource: dict[str, int] = field(default_factory=lambda: dict.fromkeys(RESOURCES, 0))
    shortfall_by_resource: dict[str, int] = field(default_factory=lambda: dict.fromkeys(RESOURCES, 0))


def builder_waits_for_day(
    colonies: Sequence[ColonySampleRow],
    bindings: Sequence[tuple[float, str]],
    period: Period,
) -> dict[str, object]:
    """Per-colony builder resource-wait shares and missing resources inside `period`."""
    per_col: dict[str, _ColonyWaitAcc] = {}
    emp_waiting_res = dict.fromkeys(RESOURCES, 0)
    emp_shortfall_res = dict.fromkeys(RESOURCES, 0)
    total_n = build_n = wait_n = inbound_n = 0

    for ts, pid, coords, state, missing in colonies:
        if not period.holds(ts):
            continue
        label = coords.strip() or f"planet_{pid}"
        bucket = per_col.get(label)
        if bucket is None:
            bucket = _ColonyWaitAcc(planet_id=pid, coords=label)
            per_col[label] = bucket
        bucket.samples += 1
        total_n += 1
        if state == "building":
            bucket.building += 1
            build_n += 1
            continue
        wait_res = WAIT_RESOURCE_BY_STATE.get(state)
        if wait_res is not None:
            bucket.waiting += 1
            wait_n += 1
            bucket.waiting_by_resource[wait_res] += 1
            emp_waiting_res[wait_res] += 1
        elif state == "transport_inbound":
            bucket.inbound += 1
            inbound_n += 1
        for res in RESOURCES:
            if float(missing.get(res, 0.0) or 0.0) > 0.0:
                bucket.shortfall_by_resource[res] += 1
                emp_shortfall_res[res] += 1

    ranked = sorted(
        per_col.values(),
        key=lambda b: (-b.waiting / max(1, b.samples), -b.inbound / max(1, b.samples), b.coords),
    )
    colony_out: list[dict[str, object]] = []
    over_10 = 0
    for b in ranked:
        n = max(1, b.samples)
        w_share = b.waiting / n
        ib_share = b.inbound / n
        if w_share >= 0.10:
            over_10 += 1
        colony_out.append(
            {
                "planet_id": b.planet_id,
                "coords": b.coords,
                "samples": n,
                "building_share": b.building / n,
                "wait_share": w_share,
                "inbound_wait_share": ib_share,
                "total_resource_wait_share": (b.waiting + b.inbound) / n,
                "waiting_by_resource": {k: v for k, v in b.waiting_by_resource.items() if v > 0},
                "shortfall_by_resource": {k: v for k, v in b.shortfall_by_resource.items() if v > 0},
            }
        )
    if total_n == 0 or not ranked:
        return {
            "colony_samples": 0,
            "building_share": float("nan"),
            "wait_share": float("nan"),
            "inbound_wait_share": float("nan"),
            "total_resource_wait_share": float("nan"),
            "max_colony_wait_share": float("nan"),
            "worst_colony": None,
            "colonies_over_10pct": 0,
            "waiting_by_resource": {},
            "shortfall_by_resource": {},
            "empire_binding": {},
            "per_colony": [],
        }
    worst = ranked[0]
    return {
        "colony_samples": total_n,
        "building_share": build_n / total_n,
        "wait_share": wait_n / total_n,
        "inbound_wait_share": inbound_n / total_n,
        "total_resource_wait_share": (wait_n + inbound_n) / total_n,
        "max_colony_wait_share": worst.waiting / max(1, worst.samples),
        "worst_colony": worst.coords,
        "colonies_over_10pct": over_10,
        "waiting_by_resource": {k: v for k, v in emp_waiting_res.items() if v > 0},
        "shortfall_by_resource": {k: v for k, v in emp_shortfall_res.items() if v > 0},
        "empire_binding": count_by_key([(ts, b or "none") for ts, b in bindings], period),
        "per_colony": colony_out,
    }


PAGE_CUT_1_STEPPER_COUNTED_TS: float = parse_utc("2026-11-25T06:46:47Z")


def pages_with_galaxy_for_period(
    page_samples: Sequence[PageSample],
    gscan_ts: Sequence[float],
    period: Period,
    *,
    running_hours: float,
) -> dict[str, object]:
    """Pages by purpose inside `period`, folding pre-`page-cut-1` uncounted stepper loads into `galaxy`."""
    has_ledger = any(period.holds(ts) for ts, _, _ in page_samples)
    ledger = pages_by_purpose(page_samples, period)
    gscan_rows = sum(1 for ts in gscan_ts if period.holds(ts))
    if not has_ledger:
        return {
            "has_page_ledger": False,
            "total": float("nan"),
            "ledger_total": float("nan"),
            "galaxy_scan_rows": gscan_rows,
            "galaxy_stepper_added": float("nan"),
            "per_running_hour": float("nan"),
            "untagged_share": float("nan"),
            "by_purpose": {},
        }
    by_purpose = dict(ledger)
    uncounted_gscan = sum(1 for ts in gscan_ts if period.holds(ts) and ts < PAGE_CUT_1_STEPPER_COUNTED_TS)
    ledger_galaxy = (
        by_purpose.get("galaxy", 0.0) + by_purpose.get("scan_galaxy", 0.0) + by_purpose.get("galaxy_sweep", 0.0)
    )
    stepper_added = max(0.0, float(uncounted_gscan) - ledger_galaxy)
    if stepper_added > 0.0:
        by_purpose["galaxy"] = by_purpose.get("galaxy", 0.0) + stepper_added
    ordered = dict(sorted(by_purpose.items(), key=lambda item: (-item[1], item[0])))
    total = sum(ordered.values())
    return {
        "has_page_ledger": True,
        "total": total,
        "ledger_total": sum(ledger.values()),
        "galaxy_scan_rows": gscan_rows,
        "galaxy_stepper_added": stepper_added,
        "per_running_hour": total / running_hours if running_hours > 0.0 and total > 0.0 else float("nan"),
        "untagged_share": ordered.get("untagged", 0.0) / total if total > 0.0 else 0.0,
        "by_purpose": ordered,
    }


_SWEEP_GALAXY_PURPOSES: frozenset[str] = frozenset(
    {"galaxy", "scan_galaxy", "galaxy_sweep", "auto_sweep", "manual_sweep", "sweep"}
)


def normalize_galaxy_view_kind(purpose: str) -> str:
    """Bucket a raw `page_purpose` label into `sweep`, `recycle`, `attack`, `spy`, `alien`, or `other`."""
    low = str(purpose or "").strip().lower()
    if low in _SWEEP_GALAXY_PURPOSES:
        return "sweep"
    if low in ("recycle", "attack", "spy"):
        return low
    if low.startswith("alien"):
        return "alien"
    return "other"


def galaxy_views_for_period(
    galaxy_page_samples: Sequence[PageSample],
    period: Period,
) -> dict[str, object]:
    """Per-UTC-day `internalGalaxy` hits broken down by normalized caller kind + non-sweep total."""
    has_ledger = any(period.holds(ts) for ts, _, _ in galaxy_page_samples)
    if not has_ledger:
        return {
            "has_galaxy_views_ledger": False,
            "total": float("nan"),
            "non_sweep_total": float("nan"),
            "by_kind": {},
        }
    raw_by_p = pages_by_purpose(galaxy_page_samples, period)
    by_kind: dict[str, float] = {}
    for raw_k, cnt in raw_by_p.items():
        bucket = normalize_galaxy_view_kind(raw_k)
        by_kind[bucket] = by_kind.get(bucket, 0.0) + float(cnt)
    ordered = dict(sorted(by_kind.items(), key=lambda item: (-item[1], item[0])))
    total = sum(ordered.values())
    non_sweep = total - ordered.get("sweep", 0.0)
    return {
        "has_galaxy_views_ledger": True,
        "total": total,
        "non_sweep_total": non_sweep,
        "by_kind": ordered,
    }


def pair_gate_intervals(events: Sequence[GateEventRow], *, until: float) -> list[GateInterval]:
    """Pair chronological `gate_detected` / `gate_cleared` events into `[t_det, t_end)` intervals."""
    intervals: list[GateInterval] = []
    open_det: float | None = None
    for ts, kind in events:
        if ts >= until:
            break
        if kind == "gate_detected" and open_det is None:
            open_det = ts
        elif kind == "gate_cleared" and open_det is not None and ts >= open_det:
            intervals.append((open_det, ts, True))
            open_det = None
    if open_det is not None:
        intervals.append((open_det, until, False))
    return intervals


def gates_for_period(
    intervals: Sequence[GateInterval],
    action_ts: Sequence[float],
    period: Period,
    *,
    pages_total: float,
    fleet_income_per_run_h: float,
    total_income_per_run_h: float,
) -> dict[str, object]:
    """Gates detected/cleared, clipped stopped hours, resume latency, and gate/page resource cost."""
    detected = sum(1 for t_det, _, _ in intervals if period.holds(t_det))
    cleared = sum(1 for _, t_end, is_clr in intervals if is_clr and period.holds(t_end))
    stopped_s = sum(max(0.0, min(period.end, t_end) - max(period.start, t_det)) for t_det, t_end, _ in intervals)
    hours_stopped = stopped_s / 3600.0

    resume_latencies: list[float] = []
    for _, t_end, is_clr in intervals:
        if is_clr and period.holds(t_end):
            idx = bisect.bisect_left(action_ts, t_end)
            if idx < len(action_ts):
                resume_latencies.append(round(max(0.0, action_ts[idx] - t_end), 1))

    fleet_lost = fleet_income_per_run_h * hours_stopped
    total_lost = total_income_per_run_h * hours_stopped
    has_pages = math.isfinite(pages_total) and pages_total > 0.0
    return {
        "detected": detected,
        "cleared": cleared,
        "hours_stopped": hours_stopped,
        "hours_stopped_per_gate": hours_stopped / detected if detected > 0 else float("nan"),
        "pages_per_gate": pages_total / detected if detected > 0 and has_pages else float("nan"),
        "resources_lost_fleet": fleet_lost,
        "resources_lost_total": total_lost,
        "resources_lost_per_gate_fleet": fleet_lost / detected if detected > 0 else float("nan"),
        "resources_lost_per_gate_total": total_lost / detected if detected > 0 else float("nan"),
        "cost_per_page_fleet": fleet_lost / pages_total if has_pages else float("nan"),
        "cost_per_page_total": total_lost / pages_total if has_pages else float("nan"),
        "resume_to_first_action_max_s": max(resume_latencies) if resume_latencies else float("nan"),
        "resume_to_first_action_seconds": resume_latencies,
    }


def gate_economics_summary(
    page_samples: Sequence[PageSample],
    gscan_ts: Sequence[float],
    intervals: Sequence[GateInterval],
    action_ts: Sequence[float],
    series: Sequence[SeriesRow],
    loot: Sequence[LootBucketRow],
    *,
    since: float,
    until: float,
) -> dict[str, object]:
    """Window-level pages/gate, hours stopped/gate, resources lost/gate, and cost of 1 page in resources."""
    in_bounds = [s[0] for s in page_samples if s[0] < until]
    if not in_bounds or since >= until:
        return {"has_page_ledger": False}
    first_ledger_ts = in_bounds[0]
    eff_start = max(since, first_ledger_ts)
    if eff_start >= until:
        return {"has_page_ledger": False}

    window = Period("ledger_window", eff_start, until)
    inc = running_income_stats(series, loot, window)
    pg = pages_with_galaxy_for_period(page_samples, gscan_ts, window, running_hours=inc["running_hours"])
    raw_total = pg["total"]
    pages_total = float(raw_total) if isinstance(raw_total, (int, float)) else float("nan")
    gt = gates_for_period(
        intervals,
        action_ts,
        window,
        pages_total=pages_total,
        fleet_income_per_run_h=inc["fleet_per_running_hour"],
        total_income_per_run_h=inc["total_per_running_hour"],
    )

    span_pages: list[float] = []
    for prev_iv, cur_iv in zip(intervals, intervals[1:], strict=False):
        if prev_iv[2] and prev_iv[1] >= first_ledger_ts and eff_start <= cur_iv[0] < until and cur_iv[0] > prev_iv[1]:
            sp = Period("span", prev_iv[1], cur_iv[0])
            sp_pg = pages_with_galaxy_for_period(page_samples, gscan_ts, sp, running_hours=0.0)
            raw_sp = sp_pg["total"]
            if isinstance(raw_sp, (int, float)) and math.isfinite(float(raw_sp)):
                span_pages.append(float(raw_sp))

    gate_durations_h = [
        max(0.0, t_end - t_det) / 3600.0 for t_det, t_end, _ in intervals if window.holds(t_det) and t_end > t_det
    ]
    med_stop_h = float(statistics.median(gate_durations_h)) if gate_durations_h else float("nan")
    span_ppg = sum(span_pages) / len(span_pages) if span_pages else float("nan")
    raw_ppg = gt["pages_per_gate"]
    win_ppg = float(raw_ppg) if isinstance(raw_ppg, (int, float)) else float("nan")
    ref_ppg = span_ppg if math.isfinite(span_ppg) and span_ppg > 0.0 else win_ppg
    med_fleet_page = (
        inc["fleet_per_running_hour"] * med_stop_h / ref_ppg
        if math.isfinite(med_stop_h) and math.isfinite(ref_ppg) and ref_ppg > 0.0
        else float("nan")
    )
    med_total_page = (
        inc["total_per_running_hour"] * med_stop_h / ref_ppg
        if math.isfinite(med_stop_h) and math.isfinite(ref_ppg) and ref_ppg > 0.0
        else float("nan")
    )

    return {
        "has_page_ledger": True,
        "start": eff_start,
        "end": until,
        "running_hours": inc["running_hours"],
        "mines_income_per_running_hour": inc["mines_per_running_hour"],
        "fleet_income_per_running_hour": inc["fleet_per_running_hour"],
        "total_income_per_running_hour": inc["total_per_running_hour"],
        "pages_total": pages_total,
        "galaxy_stepper_added": pg["galaxy_stepper_added"],
        "gates_detected": gt["detected"],
        "hours_stopped": gt["hours_stopped"],
        "pages_per_gate": gt["pages_per_gate"],
        "complete_inter_gate_spans": len(span_pages),
        "complete_span_pages_per_gate": span_ppg,
        "hours_stopped_per_gate": gt["hours_stopped_per_gate"],
        "median_hours_stopped_per_gate": med_stop_h,
        "resources_lost_per_gate_fleet": gt["resources_lost_per_gate_fleet"],
        "resources_lost_per_gate_total": gt["resources_lost_per_gate_total"],
        "cost_per_page_fleet": gt["cost_per_page_fleet"],
        "cost_per_page_total": gt["cost_per_page_total"],
        "cost_per_page_fleet_median_stop": med_fleet_page,
        "cost_per_page_total_median_stop": med_total_page,
    }


def slots_for_day(slot_rows: Sequence[SlotSampleRow], period: Period) -> dict[str, object]:
    """Sampled slot yardstick class counts (`high` / `low` / `event` / `max_slots`) and mission breakdown."""
    in_day = [(ys, ms) for ts, ys, ms in slot_rows if period.holds(ts)]
    ys_rows = [ys for ys, _ in in_day if ys]

    def _mean(key: str) -> float:
        vals = [float(ys[key]) for ys in ys_rows if key in ys and math.isfinite(float(ys[key]))]
        return sum(vals) / len(vals) if vals else float("nan")

    def _peak(key: str) -> int | None:
        vals = [int(round(float(ys[key]))) for ys in ys_rows if key in ys and math.isfinite(float(ys[key]))]
        return max(vals) if vals else None

    mission_sums: dict[str, float] = {}
    ms_count = 0
    for _, ms in in_day:
        if not ms:
            continue
        ms_count += 1
        for k, v in ms.items():
            if math.isfinite(v):
                mission_sums[k] = mission_sums.get(k, 0.0) + float(v)
    missions_mean = (
        dict(sorted(((k, round(v / ms_count, 2)) for k, v in mission_sums.items()), key=lambda kv: (-kv[1], kv[0])))
        if ms_count > 0
        else {}
    )
    return {
        "yardstick_samples": len(ys_rows),
        "max_slots_mean": _mean("max_slots"),
        "in_flight_high_mean": _mean("in_flight_high"),
        "in_flight_high_peak": _peak("in_flight_high"),
        "in_flight_low_mean": _mean("in_flight_low"),
        "in_flight_low_peak": _peak("in_flight_low"),
        "in_flight_event_mean": _mean("in_flight_event"),
        "in_flight_event_peak": _peak("in_flight_event"),
        "low_cap_mean": _mean("low_cap"),
        "r_hi_mean": _mean("R_hi"),
        "raid_r_hi_mean": _mean("raid_R_hi"),
        "missions_mean": missions_mean,
    }


def hub_logistics_for_day(transports: Sequence[TransportRow], period: Period) -> dict[str, object]:
    """Executed Hub loans vs Hub convoys (flights, cargo, and 6h return churn) inside `period`."""
    loan_res = dict.fromkeys(RESOURCES, 0.0)
    convoy_res = dict.fromkeys(RESOURCES, 0.0)
    loans = convoys = other = 0
    day_loans: list[tuple[float, int, str]] = []
    all_convoys: list[tuple[float, int, str]] = [
        (ts, orig_pid, orig_coords) for ts, orig_pid, orig_coords, _, _, cls, _, _ in transports if cls == "convoy"
    ]
    for ts, _opid, _ocoords, dpid, dcoords, cls, cargo, rt_s in transports:
        if not period.holds(ts):
            continue
        if cls == "loan":
            loans += 1
            for r in RESOURCES:
                loan_res[r] += max(0.0, float(cargo.get(r, 0.0) or 0.0))
            landed = ts + (rt_s / 2.0 if rt_s > 0.0 else 0.0)
            day_loans.append((landed, dpid, dcoords))
        elif cls == "convoy":
            convoys += 1
            for r in RESOURCES:
                convoy_res[r] += max(0.0, float(cargo.get(r, 0.0) or 0.0))
        else:
            other += 1

    returned_6h = 0
    for landed_ts, d_pid, d_coords in day_loans:
        if any(
            ((d_pid > 0 and c_pid == d_pid) or (bool(d_coords) and c_coords == d_coords))
            and (landed_ts - 1e-6) <= c_ts <= (landed_ts + CHURN_RETURN_WINDOW_SECONDS)
            for c_ts, c_pid, c_coords in all_convoys
        ):
            returned_6h += 1

    return {
        "loans": loans,
        "loans_cargo_total": round(sum(loan_res.values())),
        "loans_cargo_by_resource": {k: round(v) for k, v in loan_res.items()},
        "loans_returned_within_6h": returned_6h,
        "convoys": convoys,
        "convoys_cargo_total": round(sum(convoy_res.values())),
        "convoys_cargo_by_resource": {k: round(v) for k, v in convoy_res.items()},
        "other_transports": other,
    }


def extract_manual_config_changes(rows: Sequence[ConfigHistoryRow]) -> tuple[list[ManualConfigChange], int]:
    """Separate operator `update_config`/`apply_profile` edits from boot-time schema hydrations."""
    manual: list[ManualConfigChange] = []
    hydrations = 0
    prev_cfg: Mapping[str, object] | None = None
    for _row_id, ts, cfg in rows:
        if prev_cfg is None:
            prev_cfg = cfg
            continue
        changed: dict[str, tuple[object, object]] = {
            str(k): (prev_cfg[k], cfg[k]) for k in sorted(prev_cfg.keys() & cfg.keys()) if prev_cfg[k] != cfg[k]
        }
        if (
            set(changed.keys()) == {"autonomy_profile"}
            and not prev_cfg.get("autonomy_profile")
            and cfg.get("autonomy_profile") == "custom"
        ):
            changed.clear()
        if changed:
            manual.append((ts, changed))
        elif set(cfg.keys()) != set(prev_cfg.keys()):
            hydrations += 1
        prev_cfg = cfg
    return manual, hydrations


def manual_settings_for_day(changes: Sequence[ManualConfigChange], period: Period) -> dict[str, object]:
    """Count and detail hand-changed settings inside `period`."""
    in_day = [(ts, diff) for ts, diff in changes if period.holds(ts)]
    keys = sorted({k for _, diff in in_day for k in diff})
    return {
        "count": len(in_day),
        "keys_changed": keys,
        "changes": [
            {
                "ts": ts,
                "keys": {k: [old, new] for k, (old, new) in diff.items()},
            }
            for ts, diff in in_day
        ],
    }


def manual_settings_streak(
    changes: Sequence[ManualConfigChange],
    *,
    until: float,
    baseline_ts: float | None = None,
) -> dict[str, object]:
    """Days elapsed without a hand-changed setting up to `until` (for Goal G5)."""
    base = parse_utc(DEFAULT_MANUAL_SETTINGS_BASELINE_UTC) if baseline_ts is None else baseline_ts
    prior = [ts for ts, _ in changes if ts <= until]
    last_ts = prior[-1] if prior else None
    anchor = max(base, last_ts) if last_ts is not None else base
    clean_days = max(0.0, until - anchor) / 86_400.0
    return {
        "last_manual_change_ts": last_ts,
        "anchor_ts": anchor,
        "clean_days": clean_days,
    }


def commander_flow_for_day(
    action_ts: Sequence[float],
    attack_ts: Sequence[float],
    raid_waits: Sequence[RaidWaitRow],
    sweep_deferred_ts: Sequence[float],
    period: Period,
    *,
    running_hours: float,
) -> dict[str, object]:
    """Per-day Commander throughput, raid ready-to-launch wait (median/p90), and sweep-deferred ticks."""
    actions = sum(1 for ts in action_ts if period.holds(ts))
    raids = sum(1 for ts in attack_ts if period.holds(ts))
    waits_min = sorted(w_s / 60.0 for ts, w_s in raid_waits if period.holds(ts) and math.isfinite(w_s) and w_s >= 0.0)
    med_min = float(statistics.median(waits_min)) if waits_min else float("nan")
    p90_min = (
        waits_min[min(len(waits_min) - 1, max(0, math.ceil(0.9 * len(waits_min)) - 1))] if waits_min else float("nan")
    )
    deferred = sum(1 for ts in sweep_deferred_ts if period.holds(ts))
    has_run = math.isfinite(running_hours) and running_hours > 0.0
    return {
        "actions": actions,
        "raids": raids,
        "actions_per_hour": actions / running_hours if has_run else float("nan"),
        "raids_per_hour": raids / running_hours if has_run else float("nan"),
        "raid_wait_median_minutes": med_min,
        "raid_wait_p90_minutes": p90_min,
        "raid_wait_samples": len(waits_min),
        "sweep_deferred_ticks": deferred,
    }


__all__ = [
    "CHURN_RETURN_WINDOW_SECONDS",
    "DEFAULT_MANUAL_SETTINGS_BASELINE_UTC",
    "WAIT_RESOURCE_BY_STATE",
    "BattleRow",
    "ColonySampleRow",
    "ConfigHistoryRow",
    "GateEventRow",
    "GateInterval",
    "LootBucketRow",
    "ManualConfigChange",
    "RaidWaitRow",
    "SlotSampleRow",
    "StarbaseOrderRow",
    "StarbaseSampleRow",
    "TransportRow",
    "build_utc_days",
    "builder_waits_for_day",
    "commander_flow_for_day",
    "default_since_for_days",
    "extract_manual_config_changes",
    "galaxy_views_for_period",
    "gate_economics_summary",
    "gates_for_period",
    "hub_logistics_for_day",
    "manual_settings_for_day",
    "manual_settings_streak",
    "normalize_galaxy_view_kind",
    "pages_with_galaxy_for_period",
    "pair_gate_intervals",
    "parse_utc",
    "raids_for_day",
    "running_income_stats",
    "slots_for_day",
    "starbases_for_day",
]
