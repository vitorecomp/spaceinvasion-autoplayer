#!/usr/bin/env python3
"""Compare plan periods on outcomes read from PostgreSQL: is the empire growing faster, and why.

Give one `--mark label=time` per change that started a period. Each period runs to the next mark, the
last one to `--until` (default: now). Times are ISO 8601, read as UTC unless they carry an offset.

    .venv/bin/python3 scripts/plan_outcomes_report.py \
        --mark "before=2026-11-19T01:26" --mark "plan v3=2026-11-19T18:26:36" \
        --mark "plan v4=2026-11-20T07:51:42"
    .venv/bin/python3 scripts/plan_outcomes_report.py --mark "v5=2026-11-22T10:00" --json

The connection comes from `--dsn`, else from `SPACEINVASION_DB_URL`, `SPACEINVASION_DB_NAME`, or
the `SPACEINVASION_PG_*` variables (default `127.0.0.1:5433`, the compose port). Pass `--db-name`
to target a specific universe database. The session is read-only.

What each line means is in docs/ai-strategy-plan/06-measurement-for-the-next-plan.md. Lines under
"plan evaluation samples" exist from database revision 0005 on; earlier periods show `-` there.

Exit codes: 0 report printed, 1 connection or SQL error, 2 bad arguments.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
import datetime as dt
import json
import logging
import math
from pathlib import Path
import sys
from typing import Protocol

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts._plan_outcomes_metrics import (  # noqa: E402
    RESOURCES,
    EmpireTimeline,
    Period,
    SeriesRow,
    SnapshotRow,
    StorageRow,
    build_periods,
    count_by_key,
    game_stats_delta,
    game_stats_report_lines,
    growth_pct_per_hour,
    mean_in_period,
    overlap_sum,
    page_report_lines,
    pages_by_purpose,
    parse_game_stats_json,
    parse_utc,
    running_stats,
    spend_by_group,
    storage_full_share,
    value_change_per_hour,
)

LOG = logging.getLogger("plan_outcomes_report")
EXIT_OK, EXIT_ERROR, EXIT_USAGE = 0, 1, 2
_LEAD_SECONDS: float = 7200.0  # rows read before the first mark, to know the state at its start


class _CursorLike(Protocol):
    def fetchall(self) -> list[tuple[object, ...]]: ...


class _ConnLike(Protocol):
    def execute(self, query: str, params: Sequence[object] | None = None) -> _CursorLike: ...


def _f(value: object, default: float = float("nan")) -> float:
    if isinstance(value, bool) or value is None:
        return default
    try:
        out = float(str(value))
    except ValueError:
        return default
    return out if math.isfinite(out) else default


def _json_map(value: object) -> dict[str, float]:
    raw: object = json.loads(value) if isinstance(value, str) else value
    return {str(k): _f(v, 0.0) for k, v in raw.items()} if isinstance(raw, Mapping) else {}


def _emit(line: str = "") -> None:
    sys.stdout.write(f"{line}\n")


def _json_safe(value: object) -> object:
    """Replace figures that could not be measured (NaN, infinity) by `null` so the JSON is strict."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


def read_rows(conn: _ConnLike, lo: float, hi: float) -> dict[str, list[tuple[object, ...]]]:
    """Read every table the report needs for `[lo, hi)` in one pass (read-only session)."""
    span: Sequence[object] = (lo - _LEAD_SECONDS, hi)
    exact: Sequence[object] = (lo, hi)
    queries: dict[str, tuple[str, Sequence[object]]] = {
        "series": (
            "SELECT recorded_at, active_builders, pig_iron_per_hour, metal_per_hour, kryptonite_per_hour, "
            "spice_per_hour FROM hourly_production_history WHERE recorded_at >= %s AND recorded_at < %s "
            "ORDER BY minute_bucket",
            span,
        ),
        "snapshots": (
            "SELECT ts, planet_id, buildings_json::text, economy_rates_json->>'resource2', "
            "pig_iron + metal + kryptonite + spice FROM planet_snapshots "
            "WHERE planet_type = 'normal' AND ts >= %s AND ts < %s ORDER BY ts, id",
            span,
        ),
        "storage": (
            "SELECT s.ts, (pl->'resources')::text, (pl->'storage')::text FROM state_snapshots s, "
            "jsonb_array_elements(s.state_json->'planets') pl "
            "WHERE s.ts >= %s AND s.ts < %s AND coalesce(pl->>'planet_type', 'normal') = 'normal' ORDER BY s.ts",
            exact,
        ),
        "loot": (
            "SELECT hour_bucket, stolen_total, recycled_total, attack_count FROM loot_recycle_hourly "
            "WHERE hour_bucket >= %s AND hour_bucket < %s ORDER BY hour_bucket",
            span,
        ),
        "rank": (
            "SELECT ts, server_points FROM rank_snapshots WHERE server_points IS NOT NULL AND ts >= %s AND ts < %s "
            "ORDER BY ts",
            span,
        ),
        "actions": (
            "SELECT ts, kind, coalesce(details_json->'plan'->>'tag', '') FROM action_history "
            "WHERE executed = 1 AND dry_run = 0 AND ts >= %s AND ts < %s ORDER BY ts",
            exact,
        ),
        "samples": (
            "SELECT ts, active_builders, total_colonies, idle_with_affordable, lost_per_hour, metal_per_hour, "
            "furnace_capacity_per_hour, coalesce(empire_json->>'binding', '') FROM plan_eval_samples "
            "WHERE ts >= %s AND ts < %s ORDER BY ts",
            exact,
        ),
        "states": (
            "SELECT s.ts, coalesce(c->>'state', '') FROM plan_eval_samples s, jsonb_array_elements(s.colonies_json) c "
            "WHERE s.ts >= %s AND s.ts < %s ORDER BY s.ts",
            exact,
        ),
        "events": ("SELECT ts, kind FROM runtime_events WHERE ts >= %s AND ts < %s ORDER BY id", exact),
        "pages": (
            "SELECT ts, coalesce(empire_json->'runtime'->>'boot_id', ''), (empire_json->'pages'->'by_purpose')::text "
            "FROM plan_eval_samples WHERE empire_json->'pages' IS NOT NULL AND ts >= %s AND ts < %s ORDER BY ts",
            span,
        ),
        "game_stats": (
            "SELECT ts, (empire_json->'game_stats')::text FROM plan_eval_samples "
            "WHERE empire_json->'game_stats' IS NOT NULL AND ts >= %s AND ts < %s ORDER BY ts",
            exact,
        ),
        "starbases": (
            "SELECT ts, (empire_json->'starbases')::text "
            "FROM plan_eval_samples WHERE empire_json->'starbases' IS NOT NULL AND ts >= %s AND ts < %s ORDER BY ts",
            exact,
        ),
        "speed": ("SELECT state_json->>'speedup_factor' FROM state_snapshots ORDER BY id DESC LIMIT 1", ()),
    }
    return {name: conn.execute(sql, params).fetchall() for name, (sql, params) in queries.items()}


def _stock_change_per_hour(snapshots: Sequence[tuple[object, ...]], period: Period) -> float:
    """Change per hour of the resources held on the colonies, from the last snapshot of each colony."""
    held: dict[int, float] = {}
    at_start: float | None = None
    for row in snapshots:
        ts = _f(row[0], 0.0)
        if ts >= period.end:
            break
        if ts >= period.start and at_start is None:
            at_start = sum(held.values())
        held[int(_f(row[1], 0.0))] = _f(row[4], 0.0)
    if at_start is None or period.hours <= 0.0:
        return float("nan")
    return (sum(held.values()) - at_start) / period.hours


def _history_metrics(rows: Mapping[str, list[tuple[object, ...]]], period: Period) -> dict[str, object]:
    """Figures that every period has: they come from tables kept since before revision 0005."""
    from backend.core import catalog as game_data

    series: list[SeriesRow] = [
        (_f(r[0], 0.0), int(_f(r[1], 0.0)), _f(r[2], 0.0), _f(r[3], 0.0), _f(r[4], 0.0), _f(r[5], 0.0))
        for r in rows["series"]
    ]
    snapshots: list[SnapshotRow] = [
        (
            _f(r[0], 0.0),
            int(_f(r[1], 0.0)),
            {k: int(v) for k, v in _json_map(r[2]).items()},
            int(_f(r[3])) if r[3] is not None else None,
        )
        for r in rows["snapshots"]
    ]
    storage: list[StorageRow] = [(_f(r[0], 0.0), _json_map(r[1]), _json_map(r[2])) for r in rows["storage"]]
    speed = _f(rows["speed"][0][0], 1.0) if rows["speed"] else 1.0
    timeline = EmpireTimeline(snapshots)
    run = running_stats(series, period)
    spend = spend_by_group(
        timeline.level_ups(period),
        lambda key, level: {k: float(v) for k, v in game_data.building_cost(int(key[1:]), level).items()},
    )
    furnace = timeline.furnace(period, lambda level: float(game_data.mine_production_per_hour(2, level)) * speed)
    raids = overlap_sum([(_f(r[0], 0.0), _f(r[3], 0.0)) for r in rows["loot"]], period)
    stolen = overlap_sum([(_f(r[0], 0.0), _f(r[1], 0.0)) for r in rows["loot"]], period)
    hours = period.hours or float("nan")
    return {
        "hours": period.hours,
        "running_hours": run["running_hours"],
        "builders": run["builders"],
        "metal_per_hour": run["metal_per_hour"],
        "resources_into_buildings_per_hour": spend["resources"] / hours,
        "warehouse_share_of_spend": spend["warehouses_resources"] / spend["resources"]
        if spend["resources"]
        else float("nan"),
        "levels_per_hour": spend["levels"] / hours,
        "warehouse_levels": spend["warehouses_levels"],
        "levels": spend["levels"],
        "furnace_capacity_per_hour": furnace["capacity"],
        "furnace_share_on": furnace["share_on"],
        "kryptonite_growth_pct_per_hour": growth_pct_per_hour(series, period, 4),
        "spice_growth_pct_per_hour": growth_pct_per_hour(series, period, 5),
        "server_points_per_hour": value_change_per_hour([(_f(r[0], 0.0), _f(r[1])) for r in rows["rank"]], period),
        "loot_per_hour": stolen / hours,
        "loot_per_raid": stolen / raids if raids > 0.0 else float("nan"),
        "recycled_per_hour": overlap_sum([(_f(r[0], 0.0), _f(r[2], 0.0)) for r in rows["loot"]], period) / hours,
        "warehouse_full": {k: v for k, v in storage_full_share(storage, period).items() if k != "samples"},
        "stock_change_per_hour": _stock_change_per_hour(rows["snapshots"], period),
        "actions_by_kind": count_by_key([(_f(r[0], 0.0), str(r[1])) for r in rows["actions"]], period),
    }


def _starbase_summary(rows: Sequence[tuple[object, ...]], period: Period) -> dict[str, object] | None:
    parsed: list[dict[str, object]] = []
    for row in rows:
        if len(row) < 2 or not period.holds(_f(row[0], 0.0)):
            continue
        raw: object = json.loads(row[1]) if isinstance(row[1], str) else row[1]
        if isinstance(raw, Mapping) and raw:
            parsed.append(dict(raw))
    if not parsed:
        return None
    first, last = parsed[0], parsed[-1]
    docked_start = int(_f(first.get("docked"), 0.0))
    docked = int(_f(last.get("docked"), 0.0))
    return {
        "docked_start": docked_start,
        "docked": docked,
        "docked_delta": docked - docked_start,
        "in_flight": int(_f(last.get("in_flight"), 0.0)),
        "queued": int(_f(last.get("queued"), 0.0)),
        "hub_b9": int(_f(last.get("hub_b9"), 0.0)),
        "phase": str(last.get("phase") or "waiting_research"),
    }


def _sample_metrics(rows: Mapping[str, list[tuple[object, ...]]], period: Period) -> dict[str, object]:
    """Figures from plan evaluation samples, runtime events and action provenance (revision 0005 on)."""
    samples = [r for r in rows["samples"] if period.holds(_f(r[0], 0.0))]
    colony_samples = sum(_f(r[2], 0.0) for r in samples)
    made = mean_in_period([(_f(r[0], 0.0), _f(r[5])) for r in samples], period)
    capacity = mean_in_period([(_f(r[0], 0.0), _f(r[6])) for r in samples], period)
    tagged = [(_f(r[0], 0.0), str(r[2])) for r in rows["actions"] if str(r[2])]
    return {
        "samples": len(samples),
        "idle_with_affordable_share": (
            sum(_f(r[3], 0.0) for r in samples) / colony_samples if colony_samples else float("nan")
        ),
        "lost_per_hour": mean_in_period([(_f(r[0], 0.0), _f(r[4])) for r in samples], period),
        "furnace_use": made / capacity if capacity and capacity == capacity else float("nan"),
        "binding": count_by_key([(_f(r[0], 0.0), str(r[7]) or "none") for r in samples], period),
        "idle_states": count_by_key([(_f(r[0], 0.0), str(r[1]) or "unknown") for r in rows["states"]], period),
        "actions_by_rule": count_by_key(tagged, period),
        "events": count_by_key([(_f(r[0], 0.0), str(r[1])) for r in rows["events"]], period),
        "pages": pages_by_purpose([(_f(r[0], 0.0), str(r[1]), _json_map(r[2])) for r in rows["pages"]], period),
        "game_stats": game_stats_delta(
            [(_f(r[0], 0.0), parse_game_stats_json(r[1])) for r in rows["game_stats"]], period
        ),
        "starbases": _starbase_summary(rows.get("starbases", ()), period),
    }


def build_report(conn: _ConnLike, periods: Sequence[Period]) -> list[dict[str, object]]:
    """Compute every figure of every period from one read of the database."""
    rows = read_rows(conn, periods[0].start, periods[-1].end)
    out: list[dict[str, object]] = []
    for period in periods:
        out.append({"label": period.label, "start": period.start, "end": period.end, **_history_metrics(rows, period)})
        out[-1].update(_sample_metrics(rows, period))
    return out


def _num(value: object, *, scale: float = 1.0, digits: int = 0, suffix: str = "") -> str:
    val = _f(value)
    if val != val:
        return "-"
    return f"{val / scale:,.{digits}f}{suffix}"


def _shares(value: object, *, top: int = 4) -> str:
    if not isinstance(value, Mapping) or not value:
        return "-"
    total = sum(_f(v, 0.0) for v in value.values()) or 1.0
    return ", ".join(f"{k} {100.0 * _f(v, 0.0) / total:.0f}%" for k, v in list(value.items())[:top])


def _counts(value: object, *, top: int = 5) -> str:
    if not isinstance(value, Mapping) or not value:
        return "-"
    return ", ".join(f"{k} {int(_f(v, 0.0))}" for k, v in list(value.items())[:top])


def _starbase_line(raw: object) -> str:
    if not isinstance(raw, Mapping) or not raw:
        return "    starbases                    -"
    docked = int(_f(raw.get("docked"), 0.0))
    delta = int(_f(raw.get("docked_delta"), 0.0))
    in_flight = int(_f(raw.get("in_flight"), 0.0))
    queued = int(_f(raw.get("queued"), 0.0))
    hub_b9 = int(_f(raw.get("hub_b9"), 0.0))
    phase = str(raw.get("phase") or "waiting_research")
    delta_txt = f" ({delta:+d})" if delta != 0 else ""
    return f"    starbases                    {docked} docked{delta_txt}, {in_flight} in flight, {queued} queued, hub b9 L{hub_b9} ({phase})"


def format_report(report: Sequence[Mapping[str, object]]) -> str:
    """Render one block per period; a figure that could not be measured prints as `-`."""
    lines: list[str] = []
    for rec in report:
        start = dt.datetime.fromtimestamp(_f(rec["start"], 0.0), dt.timezone.utc)
        end = dt.datetime.fromtimestamp(_f(rec["end"], 0.0), dt.timezone.utc)
        full = rec["warehouse_full"] if isinstance(rec["warehouse_full"], Mapping) else {}
        lines += [
            f"{rec['label']}: {start:%Y-%m-%d %H:%M} to {end:%Y-%m-%d %H:%M} UTC, "
            f"{_num(rec['hours'], digits=1)} h ({_num(rec['running_hours'], digits=1)} h running)",
            f"  resources put into buildings   {_num(rec['resources_into_buildings_per_hour'], scale=1e6, digits=2, suffix='M')}"
            f" per hour, {_num(rec['warehouse_share_of_spend'], scale=0.01, suffix='%')} of it warehouses",
            f"  building levels                {_num(rec['levels_per_hour'], digits=2)} per hour"
            f" ({_num(rec['levels'])} levels, {_num(rec['warehouse_levels'])} of them warehouses)",
            f"  builders busy                  {_num(rec['builders'], digits=2)}",
            f"  mine output growth             Kryptonite {_num(rec['kryptonite_growth_pct_per_hour'], digits=2, suffix='%')}"
            f", Spice {_num(rec['spice_growth_pct_per_hour'], digits=2, suffix='%')} per hour",
            f"  server points                  {_num(rec['server_points_per_hour'])} per hour",
            f"  Metal made                     {_num(rec['metal_per_hour'])} per hour; furnace capacity "
            f"{_num(rec['furnace_capacity_per_hour'])}, {_num(rec['furnace_share_on'], scale=0.01, suffix='%')} switched on",
            f"  loot                           {_num(rec['loot_per_hour'])} per hour ({_num(rec['loot_per_raid'])} per raid); "
            f"recycled {_num(rec['recycled_per_hour'])} per hour",
            "  warehouse full (colony samples) "
            + ", ".join(f"{res} {_num(full.get(res), scale=0.01, suffix='%')}" for res in RESOURCES),
            f"  stock on the colonies          {_num(rec['stock_change_per_hour'], scale=1e6, digits=2, suffix='M')} per hour",
            f"  executed actions by kind       {_counts(rec['actions_by_kind'], top=8)}",
            *page_report_lines(rec),
            *game_stats_report_lines(rec),
            f"  plan evaluation samples        {_num(rec['samples'])}",
            f"    idle with an affordable step {_num(rec['idle_with_affordable_share'], scale=0.01, suffix='%')} of colony time",
            f"    lost to full warehouses      {_num(rec['lost_per_hour'])} per hour",
            f"    furnace use                  {_num(rec['furnace_use'], scale=0.01, suffix='%')} of capacity",
            f"    next steps short of          {_shares(rec['binding'])}",
            f"    colony time by state         {_shares(rec['idle_states'], top=6)}",
            f"    executed actions by rule     {_counts(rec['actions_by_rule'], top=9)}",
            _starbase_line(rec.get("starbases")),
            f"    runtime events               {_counts(rec['events'], top=6)}",
            "",
        ]
    return "\n".join(lines)


def _parse_marks(raw: Sequence[str]) -> list[tuple[str, float]]:
    marks: list[tuple[str, float]] = []
    for item in raw:
        label, sep, when = item.partition("=")
        if not sep or not label.strip():
            raise ValueError(f"--mark needs label=time, got {item!r}")
        marks.append((label.strip(), parse_utc(when)))
    return marks


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    parser.add_argument("--mark", action="append", default=[], metavar="LABEL=TIME", help="start of a period")
    parser.add_argument("--until", default=None, help="end of the last period (default: now)")
    parser.add_argument(
        "--dsn",
        default=None,
        help="PostgreSQL DSN (default: SPACEINVASION_DB_URL / SPACEINVASION_DB_NAME / SPACEINVASION_PG_*)",
    )
    parser.add_argument(
        "--db-name",
        default=None,
        help="Override target PostgreSQL database name (default: SPACEINVASION_DB_NAME / SPACEINVASION_PG_DB)",
    )
    parser.add_argument("--connect-timeout", type=int, default=10)
    parser.add_argument("--json", action="store_true", help="print the figures as JSON")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)
    args = build_parser().parse_args(argv)
    try:
        until = parse_utc(args.until) if args.until else dt.datetime.now(dt.timezone.utc).timestamp()
        periods = build_periods(_parse_marks(args.mark), until)
    except ValueError as exc:
        LOG.error("%s", exc)
        return EXIT_USAGE
    if not periods:
        LOG.error("give at least one --mark label=time that lies before --until")
        return EXIT_USAGE
    try:
        import psycopg
    except ImportError:
        LOG.error("psycopg is not installed for this interpreter; run the script with .venv/bin/python3")
        return EXIT_ERROR
    from backend.db.dsn import build_default_postgres_url, redact_db_url, replace_db_name
    from backend.runtime.postgres_ctl import get_process_env

    dsn = str(args.dsn) if args.dsn else build_default_postgres_url(get_process_env())
    if args.db_name:
        dsn = replace_db_name(dsn, str(args.db_name))
    LOG.info("PostgreSQL: %s", redact_db_url(dsn))
    try:
        with psycopg.connect(dsn, connect_timeout=int(args.connect_timeout), autocommit=True) as conn:
            conn.execute("SET default_transaction_read_only = on")
            report = build_report(conn, periods)
    except psycopg.Error as exc:
        LOG.error("database error: %s", str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__)
        return EXIT_ERROR
    if args.json:
        _emit(json.dumps(_json_safe(report), indent=2, sort_keys=True, allow_nan=False))
    else:
        _emit(format_report(report))
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
