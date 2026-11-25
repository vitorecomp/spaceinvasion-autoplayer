#!/usr/bin/env python3
"""Read-only opening progress report against `opening_table.json` checkpoints from PostgreSQL.

Reads a universe database (default `SPACEINVASION_DB_URL` / `SPACEINVASION_DB_NAME` / `SPACEINVASION_PG_*`,
overridable with `--dsn` or `--db-name`) in a read-only transaction and compares the four opening
checkpoints used by `backend/planner/opening/replay.py` against `opening_table.json`:

  1. Time to Rocket engine 8 (`r4 == 8`)
  2. Time to first Colony ship (`s8`) launch
  3. Time to reach the effective normal planet cap
  4. Spice-eq per hour at 96 h (alongside live current Spice-eq/h before 96 h)

Exit codes: 0 report printed, 1 connection or SQL error, 2 bad arguments.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
import datetime as dt
from functools import lru_cache
import json
import logging
import math
from pathlib import Path
import sys
from typing import Protocol

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.core.planet_limit import DEFAULT_MAX_PLANETS, resolve_effective_max_planets  # noqa: E402
from scripts._plan_outcomes_metrics import parse_utc  # noqa: E402

OPENING_TABLE_PATH: Path = REPO_ROOT / "backend" / "planner" / "opening" / "opening_table.json"

LOG = logging.getLogger("opening_progress")
EXIT_OK, EXIT_ERROR, EXIT_USAGE = 0, 1, 2
HORIZON_HOURS: float = 96.0
MARK_FIRST_S8_H: float = 30.0
MARK_PLANET_CAP_H: float = 60.0
_SPEQ_96H_WINDOW_S: float = 6.0 * 3600.0


class _CursorLike(Protocol):
    def fetchall(self) -> list[tuple[object, ...]]: ...


class _ConnLike(Protocol):
    def execute(self, query: str, params: Sequence[object] | None = None) -> _CursorLike: ...


class _CfgStub:
    def __init__(self, max_planets: int, planet_limit_from_universe: bool) -> None:
        self.max_planets = max_planets
        self.planet_limit_from_universe = planet_limit_from_universe


def _emit(line: str = "") -> None:
    sys.stdout.write(f"{line}\n")


def _f(value: object, default: float = float("nan")) -> float:
    if isinstance(value, bool) or value is None:
        return default
    try:
        out = float(str(value))
    except ValueError:
        return default
    return out if math.isfinite(out) else default


def _i(value: object, default: int = 0) -> int:
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, int):
        return value
    val = _f(value, float("nan"))
    return int(val) if val == val else default


def _json_obj(value: object) -> dict[str, object]:
    if isinstance(value, Mapping):
        return {str(k): v for k, v in value.items()}
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        if isinstance(parsed, Mapping):
            return {str(k): v for k, v in parsed.items()}
    return {}


def _json_safe(value: object) -> object:
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


def parse_t0(raw: str) -> float:
    """Parse CLI `--t0` as Unix epoch seconds or ISO 8601 UTC timestamp."""
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("--t0 must not be empty")
    try:
        num = float(cleaned)
    except ValueError:
        ts = parse_utc(cleaned)
    else:
        if not math.isfinite(num) or num <= 0.0:
            raise ValueError(f"--t0 must be a positive finite timestamp, got {raw!r}")
        ts = num
    if not math.isfinite(ts) or ts <= 0.0:
        raise ValueError(f"--t0 must be positive, got {raw!r}")
    return ts


def read_opening_rows(conn: _ConnLike) -> dict[str, list[tuple[object, ...]]]:
    """Read opening telemetry and config metadata in a read-only pass."""
    queries: dict[str, str] = {
        "snapshots": (
            "SELECT id, ts, universe_id, "
            "coalesce(state_json->'researches'->>'r4', '0'), "
            "coalesce(state_json->>'speedup_factor', ''), "
            "CASE WHEN jsonb_typeof(state_json->'planets') = 'array' "
            "THEN (SELECT count(*) FROM jsonb_array_elements(state_json->'planets') pl "
            "WHERE coalesce(pl->>'planet_type', 'normal') = 'normal') "
            "ELSE planet_count END "
            "FROM state_snapshots ORDER BY ts ASC, id ASC"
        ),
        "planet_bounds": "SELECT min(ts), max(ts) FROM planet_snapshots",
        "planet_r4_8": (
            "SELECT min(ts) FROM planet_snapshots "
            "WHERE coalesce(researches_json->>'r4', '') ~ '^[0-9]+$' "
            "AND (researches_json->>'r4')::int >= 8"
        ),
        "colonize_actions": (
            "SELECT ts FROM action_history WHERE kind = 'COLONIZE' AND executed = 1 AND dry_run = 0 ORDER BY ts ASC"
        ),
        "colony_attempts": "SELECT ts, lower(event_type) FROM colony_attempts ORDER BY ts ASC, id ASC",
        "prod_series": (
            "SELECT recorded_at, speq_per_hour, pig_iron_per_hour, metal_per_hour, "
            "kryptonite_per_hour, spice_per_hour, planet_count "
            "FROM hourly_production_history ORDER BY minute_bucket ASC"
        ),
        "config": "SELECT config_json::text FROM strategy_config_store ORDER BY id DESC LIMIT 1",
        "meta": (
            "SELECT key, value FROM meta WHERE key IN ("
            "'universe_status', 'bridge_runtime_state', 'program_phase_latched', "
            "'specialization_state', 'colony_refusal_state', 'db_universe_stamp')"
        ),
        "tutorial": "SELECT max(step), max(total_steps), bool_or(completed_ts IS NOT NULL) FROM tutorial_progress",
        "action_bounds": "SELECT min(ts), max(ts) FROM action_history",
    }
    return {name: conn.execute(sql).fetchall() for name, sql in queries.items()}


def _pos_ts(raw: object) -> float | None:
    val = _f(raw)
    return val if (val == val and val > 0.0) else None


def _resolve_time_bounds(
    rows: Mapping[str, Sequence[tuple[object, ...]]],
    *,
    t0_override: float | None,
) -> tuple[float | None, float | None, str]:
    starts: list[float] = []
    ends: list[float] = []
    for key, idx in (("snapshots", 1), ("colonize_actions", 0), ("colony_attempts", 0), ("prod_series", 0)):
        seq = rows.get(key) or ()
        for r in seq:
            if (ts := _pos_ts(r[idx])) is not None:
                starts.append(ts)
                break
        for r in reversed(seq):
            if (ts := _pos_ts(r[idx])) is not None:
                ends.append(ts)
                break
    for key in ("planet_bounds", "action_bounds"):
        seq = rows.get(key) or ()
        if seq and len(seq[0]) >= 2:
            if (lo_ts := _pos_ts(seq[0][0])) is not None:
                starts.append(lo_ts)
            if (hi_ts := _pos_ts(seq[0][1])) is not None:
                ends.append(hi_ts)
    t0: float | None
    if t0_override is not None:
        t0, source = float(t0_override), "cli"
    else:
        t0 = min(starts) if starts else None
        source = "earliest_db" if t0 is not None else "none"
    latest = max(ends) if ends else t0
    if t0 is not None and latest is not None and latest < t0:
        latest = t0
    return t0, latest, source


def _parse_meta_map(rows: Sequence[tuple[object, ...]]) -> dict[str, object]:
    out: dict[str, object] = {}
    for row in rows:
        if len(row) < 2:
            continue
        key = str(row[0] or "").strip()
        raw = row[1]
        if not key:
            continue
        if isinstance(raw, str):
            txt = raw.strip()
            if txt.startswith("{") or txt.startswith("[") or txt in ("true", "false"):
                try:
                    out[key] = json.loads(txt)
                    continue
                except json.JSONDecodeError:
                    pass
        out[key] = raw
    return out


def _hours_since(ts: float | None, t0: float | None) -> float | None:
    if ts is None or t0 is None:
        return None
    return round(max(0.0, (ts - t0) / 3600.0), 3)


def _dedupe_launch_timestamps(action_ts: Sequence[float], attempt_ts: Sequence[float]) -> list[float]:
    deduped: list[float] = []
    for ts in sorted([*action_ts, *attempt_ts]):
        if not deduped or ts - deduped[-1] > 15.0:
            deduped.append(ts)
    return deduped


def _find_planet_cap_ts(snapshots: Sequence[tuple[object, ...]], cap: int) -> tuple[float | None, int, int]:
    parsed = [(ts, max(0, _i(r[5], 0))) for r in snapshots if (ts := _pos_ts(r[1])) is not None]
    if not parsed:
        return None, 0, 0
    current = parsed[-1][1]
    peak = max(cnt for _ts, cnt in parsed)
    reached_ts: float | None = None
    if current >= cap:
        for ts, cnt in reversed(parsed):
            if cnt >= cap:
                reached_ts = ts
            else:
                break
    return reached_ts, current, peak


def _find_96h_speq(
    prod_series: Sequence[tuple[object, ...]],
    *,
    t0: float | None,
    latest_ts: float | None,
) -> dict[str, object]:
    rows = [(ts, max(0.0, _f(r[1], 0.0))) for r in prod_series if (ts := _pos_ts(r[0])) is not None]
    if not rows or t0 is None:
        return {"latest_speq_per_h": None, "latest_h": None, "speq_per_h_96h": None, "sample_h": None}
    latest_row_ts, latest_speq = rows[-1]
    t96 = t0 + HORIZON_HOURS * 3600.0
    speq_96: float | None = None
    sample_96_h: float | None = None
    if latest_ts is not None and latest_ts >= t96 - 300.0:
        near = [(abs(ts - t96), ts, val) for ts, val in rows if abs(ts - t96) <= _SPEQ_96H_WINDOW_S]
        if near:
            _dist, best_ts, best_val = min(near, key=lambda item: (item[0], item[1]))
            speq_96 = round(best_val, 1)
            sample_96_h = _hours_since(best_ts, t0)
    return {
        "latest_speq_per_h": round(latest_speq, 1),
        "latest_h": _hours_since(latest_row_ts, t0),
        "speq_per_h_96h": speq_96,
        "sample_h": sample_96_h,
    }


@lru_cache(maxsize=1)
def _load_opening_table() -> dict[str, object]:
    parsed = json.loads(OPENING_TABLE_PATH.read_text(encoding="utf-8"))
    return parsed if isinstance(parsed, dict) else {}


def _select_benchmark(cap: int, benchmark_override: str | None) -> tuple[str, float, dict[str, float]]:
    table = _load_opening_table()
    benchmarks = table.get("benchmarks")
    bmap = benchmarks if isinstance(benchmarks, Mapping) else {}
    bench_speed = _f(table.get("benchmark_speedup"), 20.0)
    key = (
        benchmark_override
        if benchmark_override is not None
        else ("fourteen_planets" if cap >= 13 else "eleven_planets")
    )
    raw_entry = bmap.get(key)
    entry_map = raw_entry if isinstance(raw_entry, Mapping) else {}
    cleaned = {str(k): _f(v, 0.0) for k, v in entry_map.items() if _f(v, -1.0) >= 0.0}
    return key, (bench_speed if bench_speed == bench_speed else 20.0), cleaned


def _build_checkpoint_entry(
    name: str,
    *,
    actual: float | None,
    table_val: float | None,
    mark: float | None = None,
    higher_is_better: bool = False,
) -> dict[str, object]:
    delta: float | None = None
    rel_pct: float | None = None
    within_mark: bool | None = None
    if actual is not None and table_val is not None:
        delta = round(actual - table_val, 3 if abs(table_val) < 1000.0 else 1)
        if table_val > 0.0:
            rel_pct = round(100.0 * (actual - table_val) / table_val, 2)
    if actual is not None and mark is not None:
        within_mark = actual >= mark if higher_is_better else actual <= mark
    return {
        "name": name,
        "achieved": actual is not None,
        "actual": actual,
        "table": round(table_val, 3 if abs(table_val) < 1000.0 else 1) if table_val is not None else None,
        "mark": mark,
        "within_mark": within_mark,
        "delta": delta,
        "rel_pct": rel_pct,
    }


def _extract_colony_progress(
    rows: Mapping[str, Sequence[tuple[object, ...]]],
    snapshots: Sequence[tuple[object, ...]],
    eff_cap: int,
) -> dict[str, object]:
    r4_levels = [(ts, max(0, _i(r[3], 0))) for r in snapshots if (ts := _pos_ts(r[1])) is not None]
    r4_snap_ts = next((ts for ts, lvl in r4_levels if lvl >= 8), None)
    pr_rows = rows.get("planet_r4_8") or ()
    r4_planet_ts = _pos_ts(pr_rows[0][0]) if pr_rows and pr_rows[0] else None
    r4_ts_list = [t for t in (r4_snap_ts, r4_planet_ts) if t is not None]

    act_s8 = [ts for r in (rows.get("colonize_actions") or ()) if (ts := _pos_ts(r[0])) is not None]
    att_rows = [
        (ts, str(r[1] or "").strip().lower())
        for r in (rows.get("colony_attempts") or ())
        if (ts := _pos_ts(r[0])) is not None
    ]
    all_launches = _dedupe_launch_timestamps(act_s8, [ts for ts, ev in att_rows if ev == "dispatched"])
    cap_ts, cur_planets, peak_planets = _find_planet_cap_ts(snapshots, eff_cap)
    return {
        "current_r4": max((lvl for _ts, lvl in r4_levels), default=0),
        "r4_8_ts": min(r4_ts_list) if r4_ts_list else None,
        "first_s8_ts": all_launches[0] if all_launches else None,
        "cap_ts": cap_ts,
        "planets_current": cur_planets,
        "planets_peak": peak_planets,
        "launches": len(all_launches),
        "kept": sum(1 for _ts, ev in att_rows if ev in ("kept", "settled")),
        "deleted_undersized": sum(1 for _ts, ev in att_rows if ev == "deleted_undersized"),
        "refused": sum(1 for _ts, ev in att_rows if ev == "refused"),
    }


def compute_opening_progress(
    rows: Mapping[str, Sequence[tuple[object, ...]]],
    *,
    t0_override: float | None = None,
    cap_override: int | None = None,
    benchmark_override: str | None = None,
) -> dict[str, object]:
    """Compute opening status and the 4 replay checkpoints from read-only DB rows."""
    t0, latest_ts, t0_source = _resolve_time_bounds(rows, t0_override=t0_override)
    snapshots = rows.get("snapshots") or ()
    cfg = _json_obj(rows["config"][0][0]) if rows.get("config") else {}
    meta = _parse_meta_map(rows.get("meta") or ())
    uni_status, refusal_state = _json_obj(meta.get("universe_status")), _json_obj(meta.get("colony_refusal_state"))
    rt_state, spec_state = _json_obj(meta.get("bridge_runtime_state")), _json_obj(meta.get("specialization_state"))
    stamp = _json_obj(meta.get("db_universe_stamp"))

    cfg_stub = _CfgStub(
        max(1, _i(cfg.get("max_planets"), DEFAULT_MAX_PLANETS)),
        bool(cfg.get("planet_limit_from_universe", True)),
    )
    eff_cap = (
        max(1, int(cap_override))
        if cap_override is not None
        else resolve_effective_max_planets(
            cfg_stub,
            universe_status=uni_status or None,
            refusal_cap=refusal_state or None,
            now_ts=latest_ts if latest_ts is not None else 0.0,
        )
    )
    bench_key, bench_speedup, bench_vals = _select_benchmark(eff_cap, benchmark_override)
    col = _extract_colony_progress(rows, snapshots, eff_cap)
    speq_info = _find_96h_speq(rows.get("prod_series") or (), t0=t0, latest_ts=latest_ts)
    tut_rows = rows.get("tutorial") or ()

    universe_id = next((_i(r[2], 0) for r in reversed(snapshots) if _i(r[2], 0) > 0), _i(stamp.get("universe_id"), 0))
    speedup = next((_f(r[4]) for r in reversed(snapshots) if _f(r[4]) == _f(r[4]) and _f(r[4]) > 0.0), float("nan"))
    checkpoints = {
        "t_r4_8_h": _build_checkpoint_entry(
            "t_r4_8_h",
            actual=_hours_since(_pos_ts(col["r4_8_ts"]), t0),
            table_val=bench_vals.get("t_r4_8_h"),
        ),
        "t_first_s8_launch_h": _build_checkpoint_entry(
            "t_first_s8_launch_h",
            actual=_hours_since(_pos_ts(col["first_s8_ts"]), t0),
            table_val=bench_vals.get("t_first_s8_launch_h"),
            mark=MARK_FIRST_S8_H,
        ),
        "t_planet_cap_h": _build_checkpoint_entry(
            "t_planet_cap_h",
            actual=_hours_since(_pos_ts(col["cap_ts"]), t0),
            table_val=bench_vals.get("t_planet_cap_h"),
            mark=MARK_PLANET_CAP_H,
        ),
        "speq_per_h_96h": _build_checkpoint_entry(
            "speq_per_h_96h",
            actual=_f(speq_info["speq_per_h_96h"]) if speq_info["speq_per_h_96h"] is not None else None,
            table_val=bench_vals.get("speq_per_h_96h"),
            higher_is_better=True,
        ),
    }
    return {
        "has_data": t0 is not None and latest_ts is not None,
        "t0": t0,
        "t0_source": t0_source,
        "latest_ts": latest_ts,
        "elapsed_h": _hours_since(latest_ts, t0),
        "universe_id": universe_id or None,
        "speedup_factor": round(speedup, 2) if speedup == speedup else None,
        "benchmark": bench_key,
        "benchmark_speedup": bench_speedup,
        "effective_cap": eff_cap,
        "universe_planet_limit": _i(uni_status.get("planet_limit"), 0) or None,
        "planets_current": col["planets_current"],
        "planets_peak": col["planets_peak"],
        "current_r4": col["current_r4"],
        "profile": str(cfg.get("autonomy_profile") or ""),
        "planner_mode": str(cfg.get("planner_mode") or ""),
        "opening_table_enabled": bool(cfg.get("opening_table_enabled", False)) if cfg else None,
        "ai_planner_latched": bool(rt_state.get("ai_planner_latched", False)) if rt_state else False,
        "program_phase_latched": bool(meta.get("program_phase_latched", False)),
        "specialization": {
            "tiers": _json_obj(spec_state.get("tiers")),
            "free_points": _i(spec_state.get("free_points"), 0),
        },
        "tutorial": {
            "step": _i(tut_rows[0][0], 0) if tut_rows and tut_rows[0] else 0,
            "total_steps": _i(tut_rows[0][1], 0) if tut_rows and tut_rows[0] else 0,
            "completed": bool(tut_rows[0][2]) if tut_rows and tut_rows[0] and tut_rows[0][2] is not None else False,
        },
        "colonization": {
            "launches": col["launches"],
            "kept": col["kept"],
            "deleted_undersized": col["deleted_undersized"],
            "refused": col["refused"],
        },
        "production": speq_info,
        "checkpoints": checkpoints,
    }


def _fmt_utc(ts: object) -> str:
    val = _f(ts)
    if val != val or val <= 0.0:
        return "-"
    return dt.datetime.fromtimestamp(val, dt.timezone.utc).strftime("%Y-%m-%d %H:%M")


def _fmt_delta_and_status(
    cp: Mapping[str, object],
    *,
    is_speq: bool,
    pending_detail: str,
    elapsed_h: float | None,
) -> str:
    if not cp.get("achieved"):
        mark = _f(cp.get("mark"))
        if mark == mark and elapsed_h is not None and elapsed_h == elapsed_h:
            rem = mark - elapsed_h
            tail = f"{rem:.1f} h before mark" if rem >= 0.0 else f"{abs(rem):.1f} h PAST mark"
            return f"pending ({tail})"
        return f"pending ({pending_detail})" if pending_detail else "pending"
    delta, rel, within = _f(cp.get("delta")), _f(cp.get("rel_pct")), cp.get("within_mark")
    tag = "OK" if within is True else ("OVER MARK" if within is False else "done")
    if delta != delta or rel != rel:
        return f"[{tag}]"
    delta_txt = f"{delta:+,.0f}/h" if is_speq else f"{delta:+.2f} h"
    return f"{delta_txt} ({rel:+.1f}%) [{tag}]"


def _map_obj(value: object) -> dict[str, object]:
    return {str(k): v for k, v in value.items()} if isinstance(value, Mapping) else {}


def format_opening_progress(report: Mapping[str, object]) -> str:
    """Render the opening progress summary and 4-checkpoint comparison table."""
    if not report.get("has_data"):
        return "Opening progress: no telemetry rows recorded in this database yet."
    uid = report.get("universe_id")
    uid_txt = f"u{uid}" if uid else "u?"
    spd, bench_spd = report.get("speedup_factor"), report.get("benchmark_speedup", 20.0)
    spd_txt = f"{spd:g}x" if isinstance(spd, (int, float)) else "?x"
    cap, elapsed_h = report.get("effective_cap"), _f(report.get("elapsed_h"))
    elapsed_txt = f"{elapsed_h:.2f} h" if elapsed_h == elapsed_h else "-"
    lines = [
        f"Opening progress ({uid_txt}, speedup={spd_txt}, cap={cap} planets, "
        f"benchmark={report.get('benchmark')} @ {bench_spd:g}x)",
        f"  window      {_fmt_utc(report.get('t0'))} -> {_fmt_utc(report.get('latest_ts'))} UTC "
        f"(elapsed {elapsed_txt}; t0 from {report.get('t0_source')})",
    ]
    if (
        isinstance(spd, (int, float))
        and isinstance(bench_spd, (int, float))
        and abs(float(spd) - float(bench_spd)) > 0.1
    ):
        lines.append(f"  note        live speedup {spd:g}x differs from {bench_spd:g}x opening_table benchmark")
    if isinstance(cap, int) and cap not in (11, 14):
        lines.append(f"  note        live cap {cap} planets differs from 11/14 opening_table benchmarks")
    ot_flag = report.get("opening_table_enabled")
    ot_txt = "on" if ot_flag is True else ("off" if ot_flag is False else "-")
    lines.append(
        f"  status      profile={report.get('profile') or '-'}, opening_table={ot_txt}, "
        f"r4=L{report.get('current_r4')}, planets={report.get('planets_current')}/{cap}, "
        f"ai_latched={'on' if report.get('ai_planner_latched') else 'off'}, "
        f"program={'on' if report.get('program_phase_latched') else 'off'}"
    )
    col = _map_obj(report.get("colonization"))
    prod = _map_obj(report.get("production"))
    live_speq, live_h = _f(prod.get("latest_speq_per_h")), _f(prod.get("latest_h"))
    live_txt = f"{live_speq:,.0f}/h (at {live_h:.1f} h)" if (live_speq == live_speq and live_h == live_h) else "-"
    lines.append(
        f"  colonies    {col.get('launches', 0)} launches, {col.get('kept', 0)} kept, "
        f"{col.get('deleted_undersized', 0)} undersized, {col.get('refused', 0)} refused; live Spice-eq={live_txt}"
    )
    tut = _map_obj(report.get("tutorial"))
    if tut.get("total_steps"):
        lines.append(
            f"  tutorial    step {tut.get('step', 0)}/{tut.get('total_steps')} "
            f"({'complete' if tut.get('completed') else 'in progress'})"
        )
    lines += [
        "",
        "Checkpoint                 Actual         Table    Mark     Delta / Status",
        "-------------------------  -------------  -------  -------  ------------------------------",
    ]
    cps = _map_obj(report.get("checkpoints"))
    specs = (
        ("t_r4_8_h", "Rocket engine 8 (r4=8)", "h", False, f"L{report.get('current_r4')}/8"),
        ("t_first_s8_launch_h", "First colony ship launch", "h", False, "not launched"),
        ("t_planet_cap_h", f"Planet cap ({cap} planets)", "h", False, f"{report.get('planets_current')}/{cap}"),
        ("speq_per_h_96h", "Spice-eq/h at 96 h", "speq", True, f"live {live_txt}"),
    )
    for key, label, unit, is_speq, pending_detail in specs:
        cp = _map_obj(cps.get(key))
        act_v, tbl_v, mrk_v = _f(cp.get("actual")), _f(cp.get("table")), _f(cp.get("mark"))
        if act_v == act_v:
            act_s = f"{act_v / 1000.0:,.1f}k/h" if is_speq else f"{act_v:.2f} {unit}"
        elif key == "t_planet_cap_h":
            act_s = f"pending {report.get('planets_current')}/{cap}"
        elif key == "t_r4_8_h":
            act_s = f"pending L{report.get('current_r4')}/8"
        else:
            act_s = "pending"
        tbl_s = (f"{tbl_v / 1000.0:,.1f}k" if is_speq else f"{tbl_v:.1f} {unit}") if tbl_v == tbl_v else "-"
        mrk_s = f"<={mrk_v:.0f} h" if mrk_v == mrk_v else "-"
        status_s = _fmt_delta_and_status(cp, is_speq=is_speq, pending_detail=pending_detail, elapsed_h=elapsed_h)
        lines.append(f"{label:<25}  {act_s:<13}  {tbl_s:<7}  {mrk_s:<7}  {status_s}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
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
    parser.add_argument(
        "--t0",
        default=None,
        help="Override universe opening start timestamp (ISO 8601 UTC or Unix epoch; default: earliest DB telemetry)",
    )
    parser.add_argument("--cap", type=int, default=None, help="Override target normal planet cap")
    parser.add_argument(
        "--benchmark",
        choices=("eleven_planets", "fourteen_planets"),
        default=None,
        help="Override opening_table.json benchmark key (auto-selected from effective planet cap by default)",
    )
    parser.add_argument("--connect-timeout", type=int, default=10)
    parser.add_argument("--json", action="store_true", help="print the report as strict JSON")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)
    args = build_parser().parse_args(argv)
    t0_override: float | None = None
    if args.t0 is not None:
        try:
            t0_override = parse_t0(str(args.t0))
        except ValueError as exc:
            LOG.error("%s", exc)
            return EXIT_USAGE
    if args.cap is not None and args.cap < 1:
        LOG.error("--cap must be >= 1, got %r", args.cap)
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
            rows = read_opening_rows(conn)
    except psycopg.Error as exc:
        LOG.error("database error: %s", str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__)
        return EXIT_ERROR
    report = compute_opening_progress(
        rows,
        t0_override=t0_override,
        cap_override=args.cap,
        benchmark_override=args.benchmark,
    )
    if args.json:
        _emit(json.dumps(_json_safe(report), indent=2, sort_keys=True, allow_nan=False))
    else:
        _emit(format_opening_progress(report))
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
