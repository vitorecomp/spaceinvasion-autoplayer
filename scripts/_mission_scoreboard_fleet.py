"""Fleet-page (`internalFleet`) load and check-per-1k-loads scoreboard metrics and formatters."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math

from scripts import mission_scoreboard_furnace as _msf
import scripts._mission_scoreboard_lock_hold as _lh_mod
from scripts._mission_scoreboard_metrics import (
    LootBucketRow,
    gates_for_period,
    pages_with_galaxy_for_period,
    running_income_stats,
)
from scripts._plan_outcomes_metrics import PageSample, Period, SeriesRow, pages_by_purpose

_f = _msf.safe_float
_num = _msf.fmt_num
_json_obj = _lh_mod.json_obj

GateInterval = tuple[float, float, bool]


def extract_fleet_page_samples(empire_rows: Sequence[tuple[object, ...]], *, col_idx: int = 12) -> list[PageSample]:
    """Extract chronological `(ts, boot_id, fleet_views.by_purpose)` samples from `empire_samples` rows."""
    out: list[PageSample] = []
    for erow in empire_rows:
        if len(erow) > col_idx and erow[col_idx] is not None:
            raw_map = _json_obj(erow[col_idx])
            out.append((_f(erow[0], 0.0), str(erow[2] or ""), {k: _f(v, 0.0) for k, v in raw_map.items()}))
    return out


def fleet_views_for_period(
    fleet_page_samples: Sequence[PageSample],
    period: Period,
    *,
    gates_detected: int,
    running_hours: float,
) -> dict[str, object]:
    """Per-UTC-day `internalFleet` loads by purpose plus rate and checks per 1,000 loads."""
    if not any(period.holds(ts) for ts, _, _ in fleet_page_samples):
        return {
            "has_fleet_views_ledger": False,
            "total": float("nan"),
            "per_running_hour": float("nan"),
            "checks_per_1k_loads": float("nan"),
            "by_kind": {},
        }
    ordered = pages_by_purpose(fleet_page_samples, period)
    total = sum(ordered.values())
    return {
        "has_fleet_views_ledger": True,
        "total": total,
        "per_running_hour": total / running_hours if running_hours > 0.0 and total > 0.0 else float("nan"),
        "checks_per_1k_loads": (1000.0 * float(gates_detected) / total) if total > 0.0 else float("nan"),
        "by_kind": ordered,
    }


def fleet_views_window_summary(
    fleet_page_samples: Sequence[PageSample],
    intervals: Sequence[GateInterval],
    *,
    until: float,
) -> dict[str, object]:
    """Window-level `internalFleet` loads/day and checks per 1,000 loads across measured ledger span."""
    in_bounds = [s[0] for s in fleet_page_samples if s[0] < until]
    if not in_bounds:
        return {"has_fleet_views_ledger": False}
    eff_start = in_bounds[0]
    days_measured = max(0.0, until - eff_start) / 86_400.0
    if days_measured <= 0.0:
        return {"has_fleet_views_ledger": False}
    win = Period("fleet_ledger_window", eff_start, until)
    ordered = pages_by_purpose(fleet_page_samples, win)
    total = sum(ordered.values())
    gates_detected = sum(1 for t_det, _, _ in intervals if win.holds(t_det))
    return {
        "has_fleet_views_ledger": True,
        "start": eff_start,
        "end": until,
        "days_measured": days_measured,
        "total": total,
        "loads_per_day": total / days_measured,
        "gates_detected": gates_detected,
        "checks_per_1k_loads": (1000.0 * float(gates_detected) / total) if total > 0.0 else float("nan"),
        "by_kind": ordered,
    }


def format_fleet_views_header_line(scoreboard: Mapping[str, object]) -> str:
    """Format window-level `fleet-page loads` line showing daily rate and checks per 1,000 loads."""
    fv = _json_obj(scoreboard.get("fleet_views"))
    if not bool(fv.get("has_fleet_views_ledger")):
        return "    fleet-page loads           - (-/d, - checks/1k loads)"
    loads_d = _f(fv.get("loads_per_day"))
    rate_txt = f"{loads_d:.1f}/d" if math.isfinite(loads_d) else "-/d"
    return (
        f"    fleet-page loads           {rate_txt} "
        f"({_num(fv.get('total'))} loads over {_num(fv.get('days_measured'), digits=2)} d, "
        f"{int(_f(fv.get('gates_detected'), 0.0))} checks = {_num(fv.get('checks_per_1k_loads'), digits=2)}/1k loads)"
    )


def format_fleet_views_day_line(rec: Mapping[str, object]) -> str:
    """Format per-UTC-day `fleet-page loads` line with checks/1k loads and top mission breakdown."""
    fv = _json_obj(rec.get("fleet_views"))
    if not bool(fv.get("has_fleet_views_ledger")):
        return "  fleet-page loads             -"
    fv_by_k = _json_obj(fv.get("by_kind"))
    parts = ", ".join(f"{k} {int(_f(v, 0.0)):,}" for k, v in list(fv_by_k.items())[:6]) or "-"
    return (
        f"  fleet-page loads             {_num(fv.get('total'))}/d "
        f"({_num(fv.get('per_running_hour'), digits=1)}/run h, "
        f"{_num(fv.get('checks_per_1k_loads'), digits=2)} checks/1k loads): {parts}"
    )


def day_income_pages_gates(
    day: Period,
    *,
    series: Sequence[SeriesRow],
    loot: Sequence[LootBucketRow],
    win_inc: Mapping[str, float],
    page_samples: Sequence[PageSample],
    gscan_ts: Sequence[float],
    intervals: Sequence[GateInterval],
    all_action_ts: Sequence[float],
) -> tuple[dict[str, float], dict[str, object], dict[str, object]]:
    """Compute per-day running income, page totals, and gate stats using window income fallback."""
    inc = running_income_stats(series, loot, day)
    pg = pages_with_galaxy_for_period(page_samples, gscan_ts, day, running_hours=inc["running_hours"])
    fl_h, tot_h = win_inc["fleet_per_running_hour"], win_inc["total_per_running_hour"]
    gt = gates_for_period(
        intervals,
        all_action_ts,
        day,
        pages_total=_f(pg.get("total")),
        fleet_income_per_run_h=fl_h if math.isfinite(fl_h) else inc["fleet_per_running_hour"],
        total_income_per_run_h=tot_h if math.isfinite(tot_h) else inc["total_per_running_hour"],
    )
    return inc, pg, gt


__all__ = [
    "day_income_pages_gates",
    "extract_fleet_page_samples",
    "fleet_views_for_period",
    "fleet_views_window_summary",
    "format_fleet_views_day_line",
    "format_fleet_views_header_line",
]
