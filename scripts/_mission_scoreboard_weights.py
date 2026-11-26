"""Weighted Metal-equivalent resource valuation & rendering helpers for `scripts/mission_scoreboard.py`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import math

from scripts._plan_outcomes_metrics import RESOURCES, STOP_GAP_SECONDS, Period, SeriesRow, overlap_sum, running_stats

LootBucketWeightedRow = tuple[float, float, float, float, float, float, float, float, float, float, float]
LootBucketRow = tuple[float, float, float] | LootBucketWeightedRow
NEUTRAL_RESOURCE_WEIGHTS: dict[str, float] = dict.fromkeys(RESOURCES, 1.0)


def normalized_resource_weights(weights: Mapping[str, float] | None) -> tuple[float, float, float, float]:
    """Return non-negative `(pig_iron, metal, kryptonite, spice)` weight tuple (`1,1,1,1` when None)."""
    if not weights:
        return (1.0, 1.0, 1.0, 1.0)
    return (
        max(0.0, float(weights.get("pig_iron", 1.0))),
        max(0.0, float(weights.get("metal", 1.0))),
        max(0.0, float(weights.get("kryptonite", 1.0))),
        max(0.0, float(weights.get("spice", 1.0))),
    )


def weighted_resource_sum(
    amounts: Mapping[str, float],
    weights: Mapping[str, float] | None = None,
) -> float:
    """Weighted Metal-equivalent sum across the four resources (neutral `1:1:1:1` when `weights` is None)."""
    w_p, w_m, w_k, w_s = normalized_resource_weights(weights)
    return (
        max(0.0, float(amounts.get("pig_iron", 0.0) or 0.0)) * w_p
        + max(0.0, float(amounts.get("metal", 0.0) or 0.0)) * w_m
        + max(0.0, float(amounts.get("kryptonite", 0.0) or 0.0)) * w_k
        + max(0.0, float(amounts.get("spice", 0.0) or 0.0)) * w_s
    )


def loot_bucket_weighted_pair(row: Sequence[float], weights: tuple[float, float, float, float]) -> tuple[float, float]:
    """Return `(stolen_weighted_meq, recycled_weighted_meq)` from a 3-tuple or 11-tuple loot bucket row."""
    w_p, w_m, w_k, w_s = weights
    if len(row) >= 11:
        stolen_w = max(0.0, row[3]) * w_p + max(0.0, row[4]) * w_m + max(0.0, row[5]) * w_k + max(0.0, row[6]) * w_s
        recycled_w = max(0.0, row[7]) * w_p + max(0.0, row[8]) * w_m + max(0.0, row[9]) * w_k + max(0.0, row[10]) * w_s
        return stolen_w, recycled_w
    mean_w = 0.25 * (w_p + w_m + w_k + w_s)
    return max(0.0, row[1]) * mean_w, max(0.0, row[2]) * mean_w


def running_income_stats(
    series: Sequence[SeriesRow],
    loot: Sequence[LootBucketRow],
    period: Period,
    *,
    gap_s: float = STOP_GAP_SECONDS,
    weights: Mapping[str, float] | None = None,
) -> dict[str, float]:
    """Compute running hours plus raw & Metal-equivalent mine, fleet (raids + recycles), and total income/run h."""
    run = running_stats(series, period, gap_s=gap_s)
    running_h = run["running_hours"]
    w_tuple = normalized_resource_weights(weights)
    w_p, w_m, w_k, w_s = w_tuple
    weighted_mines = weighted_mines_meq = seconds = 0.0
    for cur, nxt in zip(series, series[1:], strict=False):
        step = nxt[0] - cur[0]
        if not period.holds(cur[0]) or step <= 0.0 or step > gap_s:
            continue
        weighted_mines += (cur[2] + cur[3] + cur[4] + cur[5]) * step
        weighted_mines_meq += (cur[2] * w_p + cur[3] * w_m + cur[4] * w_k + cur[5] * w_s) * step
        seconds += step
    stolen = overlap_sum([(r[0], r[1]) for r in loot], period)
    recycled = overlap_sum([(r[0], r[2]) for r in loot], period)
    weighted_pairs = [(r[0], *loot_bucket_weighted_pair(r, w_tuple)) for r in loot]
    stolen_meq = overlap_sum([(ts, sw) for ts, sw, _ in weighted_pairs], period)
    recycled_meq = overlap_sum([(ts, rw) for ts, _, rw in weighted_pairs], period)
    if running_h <= 0.0 or seconds <= 0.0:
        return {
            "running_hours": 0.0,
            "mines_per_running_hour": float("nan"),
            "fleet_per_running_hour": float("nan"),
            "total_per_running_hour": float("nan"),
            "mines_weighted_meq_per_running_hour": float("nan"),
            "fleet_weighted_meq_per_running_hour": float("nan"),
            "total_weighted_meq_per_running_hour": float("nan"),
            "recycled_total": recycled,
            "recycled_weighted_meq": recycled_meq,
        }
    mines_h = weighted_mines / seconds
    fleet_h = (stolen + recycled) / running_h
    mines_meq_h = weighted_mines_meq / seconds
    fleet_meq_h = (stolen_meq + recycled_meq) / running_h
    return {
        "running_hours": running_h,
        "mines_per_running_hour": mines_h,
        "fleet_per_running_hour": fleet_h,
        "total_per_running_hour": mines_h + fleet_h,
        "mines_weighted_meq_per_running_hour": mines_meq_h,
        "fleet_weighted_meq_per_running_hour": fleet_meq_h,
        "total_weighted_meq_per_running_hour": mines_meq_h + fleet_meq_h,
        "recycled_total": recycled,
        "recycled_weighted_meq": recycled_meq,
    }


def _safe_json_obj(value: object) -> dict[str, object]:
    if isinstance(value, Mapping):
        return {str(k): v for k, v in value.items()}
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except ValueError:
            return {}
        if isinstance(parsed, Mapping):
            return {str(k): v for k, v in parsed.items()}
    return {}


def resolve_scoreboard_starbase_weights(
    raw: Mapping[str, Sequence[tuple[object, ...]]],
    cfg_rows: Sequence[tuple[int, float, Mapping[str, object]]],
    *,
    until: float,
    explicit_weights: Mapping[str, float] | None = None,
) -> tuple[dict[str, object], Mapping[str, float] | None]:
    """Resolve active Starbase value weights from override or latest state snapshot."""
    if explicit_weights is not None:
        w = {r: round(max(0.0, float(explicit_weights.get(r, 1.0))), 4) for r in RESOURCES}
        return {"active": True, "binding": "custom", "source": "override", "weights": w}, w
    snap_rows = raw.get("latest_snapshot") or ()
    if snap_rows:
        state_obj = _safe_json_obj(snap_rows[0][0])
        if state_obj:
            try:
                from backend.core._model_codec import game_state_from_dict
                from backend.core.config import StrategyConfig, strategy_config_from_dict
                from backend.planner._starbase_value_state import compute_state_starbase_value

                state = game_state_from_dict(state_obj)
                cfg = strategy_config_from_dict(dict(cfg_rows[-1][2])) if cfg_rows else StrategyConfig()
                sv = compute_state_starbase_value(state, cfg, now_ts=until)
                if sv.active:
                    w_map = sv.weights.as_mapping()
                    return (
                        {
                            "active": True,
                            "binding": str(sv.meta.get("binding") or "metal"),
                            "source": "starbase_value",
                            "weights": w_map,
                        },
                        w_map,
                    )
            except (KeyError, TypeError, ValueError):
                pass
    return (
        {
            "active": False,
            "binding": "neutral",
            "source": "neutral",
            "weights": dict(NEUTRAL_RESOURCE_WEIGHTS),
        },
        None,
    )


def build_day_income_record(inc: Mapping[str, float]) -> dict[str, float]:
    """Serialize raw and weighted Metal-equivalent hourly income & recycle totals for one day."""
    return {
        "mines": inc["mines_per_running_hour"],
        "fleet": inc["fleet_per_running_hour"],
        "total": inc["total_per_running_hour"],
        "mines_weighted_meq": inc["mines_weighted_meq_per_running_hour"],
        "fleet_weighted_meq": inc["fleet_weighted_meq_per_running_hour"],
        "total_weighted_meq": inc["total_weighted_meq_per_running_hour"],
        "recycled_total": inc["recycled_total"],
        "recycled_weighted_meq": inc["recycled_weighted_meq"],
    }


def _fmt_f(value: object, *, scale: float = 1.0, digits: int = 0, suffix: str = "") -> str:
    if isinstance(value, bool) or value is None:
        return "-"
    try:
        val = float(str(value))
    except ValueError:
        return "-"
    return "-" if not math.isfinite(val) else f"{val / scale:,.{digits}f}{suffix}"


def _fmt_i(value: object) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    try:
        val = float(str(value))
    except ValueError:
        return 0
    return int(val) if math.isfinite(val) else 0


def format_day_income_and_raids(
    inc: Mapping[str, object],
    sb: Mapping[str, object],
    raids: Mapping[str, object],
) -> list[str]:
    """Format the per-day income, starbases, and raids/recycle lines with raw and M-eq columns."""
    docked = "-" if sb.get("docked_end") is None else str(_fmt_i(sb.get("docked_end")))
    sb_tail = (
        f"in flight {_fmt_i(sb.get('in_flight_end'))}, queued {_fmt_i(sb.get('queued_end'))}, "
        f"{sb.get('phase_end') or '-'}"
        if sb.get("docked_end") is not None
        else "-"
    )
    return [
        f"  income / run h               mines {_fmt_f(inc.get('mines'), scale=1e6, digits=2, suffix='M')} raw / "
        f"{_fmt_f(inc.get('mines_weighted_meq'), scale=1e6, digits=2, suffix='M')} M-eq; "
        f"fleet {_fmt_f(inc.get('fleet'), scale=1e6, digits=2, suffix='M')} raw / "
        f"{_fmt_f(inc.get('fleet_weighted_meq'), scale=1e6, digits=2, suffix='M')} M-eq; "
        f"total {_fmt_f(inc.get('total'), scale=1e6, digits=2, suffix='M')} raw / "
        f"{_fmt_f(inc.get('total_weighted_meq'), scale=1e6, digits=2, suffix='M')} M-eq",
        f"  starbases                    ordered {_fmt_i(sb.get('ordered'))}, "
        f"finished {_fmt_i(sb.get('finished'))}, docked {docked} ({sb_tail}); "
        f"idle funded {_fmt_f(sb.get('idle_funded_hours'), digits=2)} h",
        f"  raids & loot                 {_fmt_f(raids.get('loot_total'), scale=1e6, digits=2, suffix='M')} loot "
        f"({_fmt_f(raids.get('loot_weighted_meq'), scale=1e6, digits=2, suffix='M')} M-eq; "
        f"{_fmt_f(raids.get('loot_per_win'))}/win, {_fmt_f(raids.get('loot_weighted_per_win'))} M-eq/win); "
        f"recycled {_fmt_f(inc.get('recycled_total'), scale=1e6, digits=2, suffix='M')} "
        f"({_fmt_f(inc.get('recycled_weighted_meq'), scale=1e6, digits=2, suffix='M')} M-eq); "
        f"won {_fmt_i(raids.get('battles_won'))}, "
        f"lost {_fmt_i(raids.get('battles_lost'))}; {_fmt_i(raids.get('attacks_launched'))} attacks launched",
    ]


__all__ = [
    "NEUTRAL_RESOURCE_WEIGHTS",
    "LootBucketRow",
    "LootBucketWeightedRow",
    "build_day_income_record",
    "format_day_income_and_raids",
    "loot_bucket_weighted_pair",
    "normalized_resource_weights",
    "resolve_scoreboard_starbase_weights",
    "running_income_stats",
    "weighted_resource_sum",
]
