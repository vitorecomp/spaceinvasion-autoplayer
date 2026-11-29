"""Single-line-per-check text and strict JSON formatters for `--gate-cost`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import datetime as dt
import json
import math


def _f(val: object, default: float = float("nan")) -> float:
    if isinstance(val, bool) or val is None:
        return default
    try:
        out = float(str(val))
    except ValueError:
        return default
    return out if math.isfinite(out) else default


def _i(val: object, default: int = 0) -> int:
    v = _f(val, float(default))
    return int(round(v)) if math.isfinite(v) else default


def _map(val: object) -> Mapping[str, object]:
    return val if isinstance(val, Mapping) else {}


def _seq(val: object) -> Sequence[object]:
    if isinstance(val, Sequence) and not isinstance(val, (str, bytes)):
        return val
    return ()


def _one_line_token(val: object) -> str:
    return " ".join(str(val or "").split())


def _compact(val: object) -> str:
    v = _f(val)
    if not math.isfinite(v):
        return "-"
    mag = abs(v)
    sign = "-" if v < 0 else ""
    if mag >= 1_000_000.0:
        return f"{sign}{mag / 1_000_000.0:.2f}M"
    if mag >= 10_000.0:
        return f"{sign}{mag / 1_000.0:.1f}k"
    return f"{sign}{int(round(mag)):,}"


def _short_utc(iso_str: object) -> str:
    txt = _one_line_token(iso_str)
    if not txt:
        return "OPEN"
    return txt[5:] if len(txt) >= 16 and txt[4] == "-" else txt


def _fmt_pad_stock(g: Mapping[str, object]) -> str:
    hub_coords = _one_line_token(g.get("hub_coords")) or "-"
    pad = _map(g.get("hub_pad_stock"))
    if not pad:
        return f"pad({hub_coords})=-"
    return (
        f"pad({hub_coords})={_compact(pad.get('total'))}"
        f"(M={_compact(pad.get('metal'))} K={_compact(pad.get('kryptonite'))} "
        f"S={_compact(pad.get('spice'))} P={_compact(pad.get('pig_iron'))})"
    )


def _fmt_starbases(g: Mapping[str, object]) -> str:
    docked = _i(g.get("starbases_docked"), 0)
    ret = _i(g.get("starbases_returning_standing_save"), 0)
    exposed = _i(g.get("starbases_exposed"), docked + ret)
    rets: list[str] = []
    for item in _seq(g.get("standing_save_returns")):
        rm = _map(item)
        ret_txt = _one_line_token(rm.get("return_utc"))
        hms = ret_txt.split()[-1] if ret_txt else "-"
        rets.append(f"{_i(rm.get('starbases'), 0)}@{hms}")
    ret_detail = f"[{','.join(rets)}]" if rets else ""
    return f"s16={docked}+{ret}={exposed}{ret_detail}"


def _fmt_docked_s11_s3(g: Mapping[str, object]) -> str:
    hub_pid = _i(g.get("hub_planet_id"), 0)
    s11_tot = _i(g.get("docked_s11_total"), 0)
    s3_tot = _i(g.get("docked_s3_total"), 0)
    planets = [_map(item) for item in _seq(g.get("docked_per_planet"))]
    name_counts: dict[str, int] = {}
    for pm in planets:
        nm = _one_line_token(pm.get("name"))
        if nm:
            name_counts[nm] = name_counts.get(nm, 0) + 1
    entries: list[str] = []
    for pm in planets:
        pid = _i(pm.get("planet_id"), 0)
        p11 = _i(pm.get("s11"), 0)
        p3 = _i(pm.get("s3"), 0)
        if p11 == 0 and p3 == 0 and pid != hub_pid:
            continue
        nm = _one_line_token(pm.get("name"))
        coords = _one_line_token(pm.get("coords"))
        if nm and name_counts.get(nm, 0) > 1 and coords:
            label = f"{nm}({coords})"
        else:
            label = nm or coords or f"p{pid}"
        entries.append(f"{label}:{p11}/{p3}")
    detail = f"[{', '.join(entries)}]" if entries else "[]"
    return f"dock(s11={s11_tot},s3={s3_tot})={detail}"


def _fmt_landed(g: Mapping[str, object]) -> str:
    lm = _map(g.get("landed_during_stop"))
    parts = [
        f"s11={_i(lm.get('recyclers_s11'), 0)}",
        f"s3={_i(lm.get('transmitters_s3'), 0)}",
        f"cargo={_compact(lm.get('cargo_total'))}",
    ]
    other_s16 = _i(lm.get("other_s16"), 0)
    if other_s16 > 0:
        parts.append(f"other_s16={other_s16}")
    return f"landed({','.join(parts)})"


def _fmt_wave(g: Mapping[str, object]) -> str:
    if not bool(g.get("is_cleared")):
        return "wave=OPEN"
    det = g.get("wave_after_clear_detected")
    if det is True:
        delay = _f(g.get("wave_after_clear_delay_minutes"), 0.0)
        att = _one_line_token(g.get("wave_after_clear_attacker")) or "?"
        return f"wave=YES(+{delay:.1f}m {att})"
    if bool(g.get("wave_active_at_clear")):
        return "wave=no(active)"
    return "wave=no"


def format_gate_cost_line(g: Mapping[str, object]) -> str:
    """Format a single gate check entry as strictly one output line."""
    idx = _i(g.get("index"), 0)
    opened = _short_utc(g.get("opened_utc"))
    cleared = _short_utc(g.get("cleared_utc")) if bool(g.get("is_cleared")) else "OPEN"
    mins = _f(g.get("minutes_stopped"), 0.0)
    local_time = _one_line_token(g.get("local_time_utc_minus_3"))[-5:] or "--:--"
    local_hr = _i(g.get("local_hour_utc_minus_3"), 0)
    tod = "night" if bool(g.get("is_night_start")) else "day"
    snap_age = _f(g.get("snapshot_age_seconds"))
    age_txt = f"{snap_age:.0f}s" if math.isfinite(snap_age) else "-"
    parts = [
        f"#{idx:02d}",
        f"{opened}->{cleared}",
        f"stop={mins:.1f}m",
        f"loc={local_time}-03(h={local_hr:02d},{tod})",
        f"snap=-{age_txt}",
        _fmt_starbases(g),
        _fmt_pad_stock(g),
        _fmt_docked_s11_s3(g),
        _fmt_landed(g),
        f"fleet_loss={_compact(g.get('fleet_resources_lost'))}",
        _fmt_wave(g),
    ]
    return " | ".join(_one_line_token(part) for part in parts)


def _fmt_bucket(b: Mapping[str, object]) -> str:
    gates = _i(b.get("gates_opened"), 0)
    mins = _f(b.get("minutes_stopped"), 0.0)
    hrs = _f(b.get("hours_stopped"), 0.0)
    loss = _compact(b.get("fleet_resources_lost"))
    return f"g={gates} {mins:.1f}m({hrs:.2f}h) loss={loss}"


def format_gate_cost_report(report: Mapping[str, object]) -> str:
    """Format `--gate-cost` header, one line per check, and UTC day/night summary."""
    since_v = _f(report.get("since"))
    until_v = _f(report.get("until"))
    since_iso = (
        dt.datetime.fromtimestamp(since_v, dt.timezone.utc).strftime("%Y-%m-%d %H:%MZ")
        if math.isfinite(since_v)
        else "-"
    )
    until_iso = (
        dt.datetime.fromtimestamp(until_v, dt.timezone.utc).strftime("%Y-%m-%d %H:%MZ")
        if math.isfinite(until_v)
        else "-"
    )
    inc = _compact(report.get("fleet_income_per_running_hour"))
    run_h = _f(report.get("running_hours"), 0.0)
    lines = [
        f"Gate cost ({since_iso} .. {until_iso}; fleet_income={inc}/run_h over {run_h:.2f}h run):",
    ]
    gates = _seq(report.get("gates"))
    if not gates:
        lines.append("  (no gate intervals overlapping window)")
    else:
        for gate in gates:
            lines.append(format_gate_cost_line(_map(gate)))
    lines.append("")
    lines.append("UTC day totals (night=23:00-06:00 UTC, day=06:00-23:00 UTC):")
    for day in _seq(report.get("days")):
        dm = _map(day)
        lines.append(
            f"  {dm.get('date', '-')} | day: {_fmt_bucket(_map(dm.get('day')))} "
            f"| night: {_fmt_bucket(_map(dm.get('night')))} "
            f"| total: {_fmt_bucket(_map(dm.get('total')))}"
        )
    tots = _map(report.get("totals"))
    lines.append(
        f"  TOTAL      | day: {_fmt_bucket(_map(tots.get('day')))} "
        f"| night: {_fmt_bucket(_map(tots.get('night')))} "
        f"| total: {_fmt_bucket(_map(tots.get('total')))}"
    )
    return "\n".join(lines)


def emit_gate_cost_json(report: Mapping[str, object]) -> str:
    """Serialize `--gate-cost` report cleanly as strict JSON."""

    def _clean(v: object) -> object:
        if isinstance(v, float):
            return v if math.isfinite(v) else None
        if isinstance(v, Mapping):
            return {str(k): _clean(val) for k, val in v.items()}
        if isinstance(v, (list, tuple)):
            return [_clean(val) for val in v]
        return v

    return json.dumps(_clean(report), indent=2, sort_keys=True, allow_nan=False)


__all__ = ["emit_gate_cost_json", "format_gate_cost_line", "format_gate_cost_report"]
