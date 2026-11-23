"""Pure period metrics for `plan_outcomes_report.py`: no database, no clock, plain rows in and numbers out.

A period is a half-open time range `[start, end)`. Every function takes rows already read from
PostgreSQL (tuples in time order) and returns the figure for one period, so each can be tested alone.
"""

from __future__ import annotations

import bisect
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import datetime as dt
import json
import math

RESOURCES: tuple[str, ...] = ("pig_iron", "metal", "kryptonite", "spice")
STOP_GAP_SECONDS: float = 300.0
BUILDING_GROUPS: dict[str, frozenset[str]] = {
    "mines": frozenset({"b1", "b3", "b4"}),
    "furnace": frozenset({"b2"}),
    "energy": frozenset({"b5", "b6"}),
    "warehouses": frozenset({"b11", "b12", "b13", "b14"}),
}

# (ts, active_builders, pig_iron/h, metal/h, kryptonite/h, spice/h): one row per recorded minute.
SeriesRow = tuple[float, int, float, float, float, float]
# (ts, planet_id, {building key: level}, Blast furnace % or None when the row did not say).
SnapshotRow = tuple[float, int, Mapping[str, int], int | None]
# (ts, {resource: stock}, {resource: warehouse capacity}) for one colony at one moment.
StorageRow = tuple[float, Mapping[str, float], Mapping[str, float]]
LevelUp = tuple[str, int, int]
# (ts, id of the process that took the sample, {purpose: pages that process has loaded since it started}).
PageSample = tuple[float, str, Mapping[str, float]]
# (ts, {counter_key: cumulative integer counter from action=internalStatistics}).
GameStatsSample = tuple[float, Mapping[str, float]]


@dataclass(frozen=True)
class Period:
    """A labelled half-open time range `[start, end)` in epoch seconds."""

    label: str
    start: float
    end: float

    @property
    def hours(self) -> float:
        return max(0.0, self.end - self.start) / 3600.0

    def holds(self, ts: float) -> bool:
        return self.start <= ts < self.end


def parse_utc(text: str) -> float:
    """Parse an ISO 8601 date-time as epoch seconds; a value without an offset is read as UTC."""
    parsed = dt.datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.timestamp()


def build_periods(marks: Sequence[tuple[str, float]], until: float) -> list[Period]:
    """Turn `label=time` marks into consecutive periods; the last one ends at `until`.

    A mark at or after `until` starts no period.
    """
    ordered = sorted((mark for mark in marks if mark[1] < until), key=lambda mark: mark[1])
    periods: list[Period] = []
    for idx, (label, start) in enumerate(ordered):
        end = ordered[idx + 1][1] if idx + 1 < len(ordered) else until
        if end > start:
            periods.append(Period(label, start, end))
    return periods


def running_stats(series: Sequence[SeriesRow], period: Period, *, gap_s: float = STOP_GAP_SECONDS) -> dict[str, float]:
    """Builders busy and Metal made per hour, weighted by time while the bot ran (gaps over 5 minutes left out)."""
    weighted_builders = weighted_metal = seconds = 0.0
    for cur, nxt in zip(series, series[1:], strict=False):
        step = nxt[0] - cur[0]
        if not period.holds(cur[0]) or step <= 0.0 or step > gap_s:
            continue
        weighted_builders += cur[1] * step
        weighted_metal += cur[3] * step
        seconds += step
    if seconds <= 0.0:
        return {"builders": float("nan"), "metal_per_hour": float("nan"), "running_hours": 0.0}
    return {
        "builders": weighted_builders / seconds,
        "metal_per_hour": weighted_metal / seconds,
        "running_hours": seconds / 3600.0,
    }


def growth_pct_per_hour(series: Sequence[SeriesRow], period: Period, column: int, *, window_s: float = 900.0) -> float:
    """Growth of one hourly rate over the period, in percent per hour, from the mean near each end."""
    times = [row[0] for row in series]

    def mean_near(ts: float) -> float:
        lo, hi = bisect.bisect_left(times, ts - window_s), bisect.bisect_right(times, ts + window_s)
        values = [series[i][column] for i in range(lo, hi)]
        return sum(values) / len(values) if values else float("nan")

    first, last = mean_near(period.start), mean_near(period.end)
    if not (first > 0.0) or last != last or period.hours <= 0.0:
        return float("nan")
    return 100.0 * (last / first - 1.0) / period.hours


class EmpireTimeline:
    """Building levels and furnace settings of every colony over time, rebuilt from colony snapshots."""

    def __init__(self, snapshots: Sequence[SnapshotRow]) -> None:
        self._times: list[float] = []
        self._levels: list[dict[int, dict[str, int]]] = []
        self._furnace_pct: list[dict[int, int]] = []
        self._level_ups: list[tuple[float, LevelUp]] = []
        levels: dict[int, dict[str, int]] = {}
        pct: dict[int, int] = {}
        for ts, planet_id, buildings, furnace_pct in snapshots:
            previous = levels.get(planet_id)
            if previous is not None:
                for key, level in buildings.items():
                    if level > previous.get(key, 0):
                        self._level_ups.append((ts, (key, previous.get(key, 0), level)))
            levels = {**levels, planet_id: dict(buildings)}
            if furnace_pct is not None:
                pct = {**pct, planet_id: max(0, min(100, furnace_pct))}
            self._times.append(ts)
            self._levels.append(levels)
            self._furnace_pct.append(pct)

    def level_ups(self, period: Period) -> list[LevelUp]:
        """Every `(building, from level, to level)` seen to rise inside the period."""
        return [step for ts, step in self._level_ups if period.holds(ts)]

    def furnace(self, period: Period, capacity_of: Callable[[int], float]) -> dict[str, float]:
        """Time-weighted furnace capacity and the part of it switched on; `capacity_of` maps a level to Metal/h."""
        capacity = switched_on = seconds = 0.0
        idx = max(0, bisect.bisect_right(self._times, period.start) - 1)
        while idx < len(self._times) and self._times[idx] < period.end:
            start = max(period.start, self._times[idx])
            end = min(period.end, self._times[idx + 1]) if idx + 1 < len(self._times) else period.end
            if end > start:
                pct = self._furnace_pct[idx]
                for planet_id, buildings in self._levels[idx].items():
                    cap = capacity_of(buildings.get("b2", 0))
                    capacity += cap * (end - start)
                    switched_on += cap * pct.get(planet_id, 100) / 100.0 * (end - start)
                seconds += end - start
            idx += 1
        if seconds <= 0.0 or capacity <= 0.0:
            return {"capacity": float("nan"), "on": float("nan"), "share_on": float("nan")}
        return {"capacity": capacity / seconds, "on": switched_on / seconds, "share_on": switched_on / capacity}


def spend_by_group(
    level_ups: Sequence[LevelUp], cost_of: Callable[[str, int], Mapping[str, float]]
) -> dict[str, float]:
    """Levels gained and resources put into them, in total and per building group; `cost_of(building, level)`."""
    out: dict[str, float] = {"levels": 0.0, "resources": 0.0, "metal": 0.0}
    for name in (*BUILDING_GROUPS, "other"):
        out[f"{name}_levels"] = 0.0
        out[f"{name}_resources"] = 0.0
    for key, low, high in level_ups:
        group = next((name for name, keys in BUILDING_GROUPS.items() if key in keys), "other")
        for level in range(low + 1, high + 1):
            cost = cost_of(key, level)
            total = sum(float(cost.get(res, 0.0) or 0.0) for res in RESOURCES)
            out["levels"] += 1.0
            out["resources"] += total
            out["metal"] += float(cost.get("metal", 0.0) or 0.0)
            out[f"{group}_levels"] += 1.0
            out[f"{group}_resources"] += total
    return out


def storage_full_share(rows: Sequence[StorageRow], period: Period, *, full_ratio: float = 0.99) -> dict[str, float]:
    """Share of colony samples whose warehouse of each resource was full (a full warehouse cuts the mine to 5%)."""
    samples = 0
    full = dict.fromkeys(RESOURCES, 0)
    for ts, stock, caps in rows:
        if not period.holds(ts):
            continue
        samples += 1
        for res in RESOURCES:
            cap = float(caps.get(res, 0.0) or 0.0)
            if cap > 0.0 and float(stock.get(res, 0.0) or 0.0) >= cap * full_ratio:
                full[res] += 1
    return {res: (full[res] / samples if samples else float("nan")) for res in RESOURCES} | {"samples": float(samples)}


def overlap_sum(buckets: Sequence[tuple[float, float]], period: Period, *, width_s: float = 3600.0) -> float:
    """Sum hourly-bucket values over the period, splitting a bucket by the share of it inside the period."""
    total = 0.0
    for start, value in buckets:
        shared = min(period.end, start + width_s) - max(period.start, start)
        if shared > 0.0:
            total += value * shared / width_s
    return total


def value_change_per_hour(rows: Sequence[tuple[float, float]], period: Period) -> float:
    """Change per hour of a running total (server points) between the last readings at or before each end."""
    times = [row[0] for row in rows]

    def at(ts: float) -> float:
        idx = bisect.bisect_right(times, ts) - 1
        return rows[idx][1] if idx >= 0 else float("nan")

    first, last = at(period.start), at(period.end)
    if first != first or last != last or period.hours <= 0.0:
        return float("nan")
    return (last - first) / period.hours


def count_by_key(rows: Sequence[tuple[float, str]], period: Period) -> dict[str, int]:
    """Count rows inside the period by their key (action kind, plan rule, idle state, event kind)."""
    counts: dict[str, int] = {}
    for ts, key in rows:
        if period.holds(ts):
            counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items(), key=lambda item: (-item[1], item[0])))


def mean_in_period(rows: Sequence[tuple[float, float]], period: Period) -> float:
    """Plain mean of the sampled values inside the period (evaluation samples are evenly spaced while running)."""
    values = [value for ts, value in rows if period.holds(ts) and value == value]
    return sum(values) / len(values) if values else float("nan")


def pages_by_purpose(samples: Sequence[PageSample], period: Period) -> dict[str, float]:
    """Pages loaded inside the period by purpose, from the running counters in the evaluation samples.

    A sample holds the pages its process has loaded since it started. The pages between two samples
    of one process are the difference of the two. The first sample of a new process counts whole:
    its counters started at zero after the sample before it. The very first sample read is only a
    base, because nothing says when its process started.
    """
    pages: dict[str, float] = {}
    prev: PageSample | None = None
    for cur in samples:
        if prev is not None and period.holds(cur[0]):
            base = prev[2] if prev[1] == cur[1] else {}
            for purpose, count in cur[2].items():
                gained = count - base.get(purpose, 0.0)
                if gained > 0.0:
                    pages[purpose] = pages.get(purpose, 0.0) + gained
        prev = cur
    return dict(sorted(pages.items(), key=lambda item: (-item[1], item[0])))


def page_report_lines(rec: Mapping[str, object]) -> list[str]:
    """Render the page ledger of one period: pages by purpose, per executed action, and what a page brought in."""
    raw = rec.get("pages")
    pages = {str(k): float(v) for k, v in raw.items()} if isinstance(raw, Mapping) else {}
    total = sum(pages.values())
    if total <= 0.0:
        return ["  pages loaded                   -"]

    def number(key: str) -> float:
        value = rec.get(key)
        return float(value) if isinstance(value, (int, float)) and value == value else 0.0

    hours, running = number("hours"), number("running_hours")
    raw_kinds = rec.get("actions_by_kind")
    kinds = {str(k).lower(): float(v) for k, v in raw_kinds.items()} if isinstance(raw_kinds, Mapping) else {}
    per_action = [f"{k} {pages[k] / n:.1f}" for k, n in kinds.items() if n > 0 and pages.get(k, 0.0) > 0.0]
    brought = (
        ("attack", "loot", number("loot_per_hour") * hours),
        ("recycle", "recycled", number("recycled_per_hour") * hours),
        ("build", "into buildings", number("resources_into_buildings_per_hour") * hours),
    )
    per_page = [f"{k} {amount / pages[k]:,.0f} {what}" for k, what, amount in brought if pages.get(k, 0.0) > 0.0]
    rate = f" ({total / running:,.0f} per running hour)" if running > 0.0 else ""
    share = 100.0 * pages.get("untagged", 0.0) / total
    return [
        f"  pages loaded                   {total:,.0f}{rate}, {share:.1f}% without a purpose",
        "    by purpose                   " + ", ".join(f"{k} {v:,.0f}" for k, v in list(pages.items())[:12]),
        "    per executed action          " + (", ".join(per_action[:8]) or "-"),
        "    brought in per page          " + (", ".join(per_page) or "-"),
    ]


def parse_game_stats_json(value: object) -> dict[str, float]:
    """Decode `empire_json->'game_stats'`, keeping only finite numeric counters (excluding `read_ts`)."""
    raw: object = json.loads(value) if isinstance(value, str) else value
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, float] = {}
    for key, val in raw.items():
        k_str = str(key)
        if k_str == "read_ts" or isinstance(val, bool) or not isinstance(val, (int, float)):
            continue
        fval = float(val)
        if math.isfinite(fval):
            out[k_str] = fval
    return out


def game_stats_delta(samples: Sequence[GameStatsSample], period: Period) -> dict[str, float]:
    """Difference between the first and last sample inside `period` that carry `game_stats`."""
    valid: list[dict[str, float]] = []
    for ts, stats in samples:
        if not period.holds(ts):
            continue
        clean = {
            str(k): float(v)
            for k, v in stats.items()
            if str(k) != "read_ts"
            and not isinstance(v, bool)
            and isinstance(v, (int, float))
            and math.isfinite(float(v))
        }
        if clean:
            valid.append(clean)
    if len(valid) < 2:
        return {}
    first, last = valid[0], valid[-1]
    return {k: last[k] - first[k] for k in sorted(first.keys() & last.keys())}


def game_stats_report_lines(rec: Mapping[str, object]) -> list[str]:
    """Render game statistics deltas (battles won/lost, units lost, captured & recycled resources)."""
    raw = rec.get("game_stats")
    stats = (
        {
            str(k): float(v)
            for k, v in raw.items()
            if not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(float(v))
        }
        if isinstance(raw, Mapping)
        else {}
    )
    if not stats:
        return ["  game statistics                -"]

    def fmt(key: str) -> str:
        return f"{stats[key]:,.0f}" if key in stats else "-"

    def res(raw_key: str, spice_key: str) -> str:
        if raw_key in stats and spice_key in stats:
            return f"{stats[raw_key]:,.0f} ({stats[spice_key]:,.0f} Spice)"
        if raw_key in stats:
            return f"{stats[raw_key]:,.0f}"
        if spice_key in stats:
            return f"{stats[spice_key]:,.0f} Spice"
        return "-"

    return [
        f"  game statistics                battles won {fmt('battles_won')}, lost {fmt('battles_lost')}; "
        f"units lost {fmt('units_lost_attack')}",
        f"    captured / recycled          captured {res('captured_resources', 'captured_resources_spice')}; "
        f"recycled {res('recycled_resources', 'recycled_resources_spice')}",
    ]


__all__ = [
    "BUILDING_GROUPS",
    "RESOURCES",
    "STOP_GAP_SECONDS",
    "EmpireTimeline",
    "GameStatsSample",
    "LevelUp",
    "PageSample",
    "Period",
    "SeriesRow",
    "SnapshotRow",
    "StorageRow",
    "build_periods",
    "count_by_key",
    "game_stats_delta",
    "game_stats_report_lines",
    "growth_pct_per_hour",
    "mean_in_period",
    "overlap_sum",
    "page_report_lines",
    "pages_by_purpose",
    "parse_game_stats_json",
    "parse_utc",
    "running_stats",
    "spend_by_group",
    "storage_full_share",
    "value_change_per_hour",
]
