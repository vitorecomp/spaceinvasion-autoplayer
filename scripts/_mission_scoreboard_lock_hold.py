"""Pure parsing, aggregation, and table formatting for `meta['lock_hold_stats']` in `mission_scoreboard.py`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import math

LOCK_HOLD_BUCKETS: tuple[str, ...] = ("<5", "5-15", "15-30", "30-45", "45-60", ">60")
_LONG_BUCKETS: tuple[str, ...] = ("30-45", "45-60", ">60")


def _f(value: object, default: float = 0.0) -> float:
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, (int, float)):
        val = float(value)
        return val if math.isfinite(val) else default
    if isinstance(value, str):
        try:
            val = float(value.strip())
            return val if math.isfinite(val) else default
        except ValueError:
            return default
    return default


def _i(value: object, default: int = 0) -> int:
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, int):
        return value
    val = _f(value, float(default))
    return int(val) if math.isfinite(val) else default


def _json_obj(raw: object) -> dict[str, object]:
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


def _empty_entry() -> dict[str, object]:
    return {"count": 0, "sum": 0.0, "max": 0.0, "buckets": {b: 0 for b in LOCK_HOLD_BUCKETS}}


def _normalize_entry(raw: object) -> dict[str, object]:
    obj = _json_obj(raw)
    raw_b = _json_obj(obj.get("buckets"))
    return {
        "count": max(0, _i(obj.get("count"), 0)),
        "sum": round(max(0.0, _f(obj.get("sum"), 0.0)), 3),
        "max": round(max(0.0, _f(obj.get("max"), 0.0)), 3),
        "buckets": {b: max(0, _i(raw_b.get(b), 0)) for b in LOCK_HOLD_BUCKETS},
    }


def _merge_entries(dst: dict[str, object], src: Mapping[str, object]) -> None:
    dst["count"] = _i(dst.get("count"), 0) + max(0, _i(src.get("count"), 0))
    dst["sum"] = round(_f(dst.get("sum"), 0.0) + max(0.0, _f(src.get("sum"), 0.0)), 3)
    dst["max"] = round(max(_f(dst.get("max"), 0.0), max(0.0, _f(src.get("max"), 0.0))), 3)
    dst_b = _json_obj(dst.get("buckets"))
    src_b = _json_obj(src.get("buckets"))
    dst["buckets"] = {b: max(0, _i(dst_b.get(b), 0)) + max(0, _i(src_b.get(b), 0)) for b in LOCK_HOLD_BUCKETS}


def _summarize_section(entries: Mapping[str, Mapping[str, object]]) -> dict[str, object]:
    tot = _empty_entry()
    for entry in entries.values():
        _merge_entries(tot, entry)
    buckets = _json_obj(tot.get("buckets"))
    ge_30s = sum(max(0, _i(buckets.get(b), 0)) for b in _LONG_BUCKETS)
    return {
        "count": tot["count"],
        "sum": tot["sum"],
        "max": tot["max"],
        "ge_30s": ge_30s,
        "buckets": buckets,
    }


def parse_lock_hold_stats(
    raw_rows: Sequence[tuple[object, ...]],
) -> dict[str, dict[str, dict[str, dict[str, object]]]]:
    """Parse PostgreSQL `meta['lock_hold_stats']` rows into normalized per-UTC-day dicts."""
    if not raw_rows or not raw_rows[0]:
        return {}
    payload = _json_obj(raw_rows[0][0])
    raw_days = _json_obj(payload.get("days"))
    parsed: dict[str, dict[str, dict[str, dict[str, object]]]] = {}
    for day_key, day_raw in raw_days.items():
        day_obj = _json_obj(day_raw)
        if not day_obj:
            continue
        cmds_out: dict[str, dict[str, object]] = {}
        for cmd, entry_raw in _json_obj(day_obj.get("commands")).items():
            norm = _normalize_entry(entry_raw)
            if _i(norm.get("count"), 0) > 0:
                cmds_out[str(cmd)] = norm
        p0_out: dict[str, dict[str, object]] = {}
        for cmd, entry_raw in _json_obj(day_obj.get("p0_waits")).items():
            norm = _normalize_entry(entry_raw)
            if _i(norm.get("count"), 0) > 0:
                p0_out[str(cmd)] = norm
        if cmds_out or p0_out:
            parsed[str(day_key)] = {"commands": cmds_out, "p0_waits": p0_out}
    return parsed


def lock_hold_stats_for_day(
    parsed_days: Mapping[str, Mapping[str, Mapping[str, Mapping[str, object]]]],
    day_label: str,
) -> dict[str, object]:
    """Return per-UTC-day lock-hold stats block matching `mission_scoreboard.py` JSON output."""
    day_obj = parsed_days.get(day_label)
    if not isinstance(day_obj, Mapping):
        return {
            "has_lock_hold_stats": False,
            "commands": {},
            "p0_waits": {},
            "totals": _summarize_section({}),
            "p0_wait_totals": _summarize_section({}),
        }
    cmds = {str(k): _normalize_entry(v) for k, v in _json_obj(day_obj.get("commands")).items()}
    p0s = {str(k): _normalize_entry(v) for k, v in _json_obj(day_obj.get("p0_waits")).items()}
    return {
        "has_lock_hold_stats": bool(cmds or p0s),
        "commands": cmds,
        "p0_waits": p0s,
        "totals": _summarize_section(cmds),
        "p0_wait_totals": _summarize_section(p0s),
    }


def lock_hold_stats_summary(
    parsed_days: Mapping[str, Mapping[str, Mapping[str, Mapping[str, object]]]],
    day_labels: Sequence[str],
) -> dict[str, object]:
    """Aggregate `meta['lock_hold_stats']` across `day_labels` in `[since, until)`."""
    merged_cmds: dict[str, dict[str, object]] = {}
    merged_p0s: dict[str, dict[str, object]] = {}
    matched_days: list[str] = []
    for label in day_labels:
        day_obj = parsed_days.get(label)
        if not isinstance(day_obj, Mapping):
            continue
        matched_days.append(label)
        for cmd, entry_raw in _json_obj(day_obj.get("commands")).items():
            norm = _normalize_entry(entry_raw)
            dst = merged_cmds.setdefault(str(cmd), _empty_entry())
            _merge_entries(dst, norm)
        for cmd, entry_raw in _json_obj(day_obj.get("p0_waits")).items():
            norm = _normalize_entry(entry_raw)
            dst = merged_p0s.setdefault(str(cmd), _empty_entry())
            _merge_entries(dst, norm)
    return {
        "has_lock_hold_stats": bool(merged_cmds or merged_p0s),
        "days_present": matched_days,
        "commands": merged_cmds,
        "p0_waits": merged_p0s,
        "totals": _summarize_section(merged_cmds),
        "p0_wait_totals": _summarize_section(merged_p0s),
    }


def _format_table_row(name: str, entry: Mapping[str, object]) -> str:
    buckets = _json_obj(entry.get("buckets"))
    b_cols = " ".join(f"{_i(buckets.get(b), 0):>6d}" for b in LOCK_HOLD_BUCKETS)
    sum_s = f"{_f(entry.get('sum'), 0.0):.1f}s"
    max_s = f"{_f(entry.get('max'), 0.0):.1f}s"
    return f"  {name:<24} {_i(entry.get('count'), 0):>6d} {sum_s:>9} {max_s:>8} {b_cols}"


def _sorted_entries(entries: Mapping[str, object]) -> list[tuple[str, dict[str, object]]]:
    items = [(str(k), _normalize_entry(v)) for k, v in entries.items()]
    items.sort(key=lambda kv: (-_f(kv[1].get("sum"), 0.0), -_i(kv[1].get("count"), 0), kv[0]))
    return items


def format_lock_hold_day_line(day_stats: Mapping[str, object]) -> str:
    """Render a one-line per-UTC-day lock-hold summary matching `_format_day` indentation."""
    if not bool(day_stats.get("has_lock_hold_stats")):
        return "  lock holds                   -"
    tot = _json_obj(day_stats.get("totals"))
    p0_tot = _json_obj(day_stats.get("p0_wait_totals"))
    return (
        f"  lock holds                   {_i(tot.get('count'), 0)} holds "
        f"({_f(tot.get('sum'), 0.0):.1f}s total, max {_f(tot.get('max'), 0.0):.1f}s, "
        f">=30s {_i(tot.get('ge_30s'), 0)}); "
        f"P0 waits {_i(p0_tot.get('count'), 0)} (max {_f(p0_tot.get('max'), 0.0):.1f}s)"
    )


def format_lock_hold_table(summary: Mapping[str, object], *, day_labels: Sequence[str] = ()) -> list[str]:
    """Render per-command lock holds and P0 lock waits as a fixed-width CLI table."""
    if not bool(summary.get("has_lock_hold_stats")):
        return ["Lock hold stats: -", ""]
    span = f"{day_labels[0]}..{day_labels[-1]}" if len(day_labels) > 1 else (day_labels[0] if day_labels else "window")
    b_hdr = " ".join(f"{b:>6}" for b in LOCK_HOLD_BUCKETS)
    hdr = f"  {'command':<24} {'count':>6} {'sum_s':>9} {'max_s':>8} {b_hdr}"
    lines = [f"Lock hold stats (browser lock, UTC {span}):", hdr]
    for cmd, entry in _sorted_entries(_json_obj(summary.get("commands"))):
        lines.append(_format_table_row(cmd, entry))
    lines.append(_format_table_row("TOTAL", _json_obj(summary.get("totals"))))
    p0_items = _sorted_entries(_json_obj(summary.get("p0_waits")))
    lines.append("  P0 lock waits:")
    if not p0_items:
        lines.append("    (none)")
    else:
        for cmd, entry in p0_items:
            lines.append(_format_table_row(cmd, entry))
    lines.append("")
    return lines


def format_scoreboard_with_lock_hold(
    base_lines: list[str],
    scoreboard: Mapping[str, object],
) -> str:
    """Append lock-hold summary table to rendered scoreboard lines."""
    raw_days = scoreboard.get("days")
    day_labels = (
        [str(rec["date"]) for rec in raw_days if isinstance(rec, Mapping) and rec.get("date")]
        if isinstance(raw_days, Sequence) and not isinstance(raw_days, (str, bytes))
        else []
    )
    base_lines.extend(format_lock_hold_table(_json_obj(scoreboard.get("lock_hold_stats")), day_labels=day_labels))
    return "\n".join(base_lines)


def build_lock_hold_scoreboard_fields(
    raw_rows: Sequence[tuple[object, ...]],
    day_labels: Sequence[str],
) -> tuple[dict[str, dict[str, object]], dict[str, object]]:
    """Return `(per_day_stats, window_summary)` for `meta['lock_hold_stats']` rows."""
    by_day = parse_lock_hold_stats(raw_rows)
    per_day = {label: lock_hold_stats_for_day(by_day, label) for label in day_labels}
    return per_day, lock_hold_stats_summary(by_day, day_labels)


__all__ = [
    "LOCK_HOLD_BUCKETS",
    "build_lock_hold_scoreboard_fields",
    "format_lock_hold_day_line",
    "format_lock_hold_table",
    "format_scoreboard_with_lock_hold",
    "json_obj",
    "lock_hold_stats_for_day",
    "lock_hold_stats_summary",
    "parse_lock_hold_stats",
]

json_obj = _json_obj
