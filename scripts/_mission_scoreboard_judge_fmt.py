"""Side-by-side text table formatter for `scripts/mission_scoreboard.py --judge`."""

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


def _hm(ts: object) -> str:
    v = _f(ts)
    return "-" if not math.isfinite(v) else dt.datetime.fromtimestamp(v, dt.timezone.utc).strftime("%m-%d %H:%M")


def _compact(val: object, *, rate: bool = False) -> str:
    v = _f(val)
    if not math.isfinite(v):
        return "-"
    mag = abs(v)
    sign = "-" if v < 0 else ""
    if mag >= 1_000_000.0:
        s = f"{sign}{mag / 1_000_000.0:.2f}M"
    elif mag >= 10_000.0:
        s = f"{sign}{mag / 1_000.0:.1f}k"
    else:
        s = f"{sign}{int(round(mag)):,}"
    return f"{s}/h" if rate else s


def _fmt_hulls(raw: object) -> str:
    hm = _map(raw)
    if not hm:
        return "none"
    return ", ".join(f"{_i(v)}x {k}" for k, v in sorted(hm.items()))


def _fmt_short(raw: object) -> str:
    sh = _map(raw)
    parts = [
        f"{lbl} {_f(sh.get(rk), 0.0):.1f}h"
        for rk, lbl in (("metal", "M"), ("kryptonite", "K"), ("spice", "S"))
        if _f(sh.get(rk), 0.0) > 0.0
    ]
    return " ".join(parts) or "-"


def _fmt_loot_vec(raw: object) -> str:
    lm = _map(raw)
    return " / ".join(_compact(lm.get(k)) for k in ("pig_iron", "metal", "kryptonite", "spice"))


def _fmt_tx_sit(tx: Mapping[str, object]) -> str:
    if not bool(tx.get("has_snapshot")):
        return "-"
    return f"{_i(tx.get('sit_hub'))} / {_i(tx.get('sit_colonies'))} / {_i(tx.get('sit_in_flight'))} ({_i(tx.get('sit_total'))})"


def _opt_pct(val: object) -> str:
    v = _f(val)
    return "-" if not math.isfinite(v) else f"{v:.1f}%"


def _opt_u(val: object) -> str:
    v = _f(val)
    return "-" if not math.isfinite(v) else f"{v:.2f}u"


def _row(label: str, c_txt: str, p_txt: str, d_txt: str = "") -> str:
    return f"{label:<36} | {c_txt:<28} | {p_txt:<28} | {d_txt}"


def _delta_str(cur: object, prev: object, *, scale: float = 1.0, suffix: str = "") -> str:
    c, p = _f(cur), _f(prev)
    if not (math.isfinite(c) and math.isfinite(p)):
        return "-"
    diff = c - p
    sign = "+" if diff > 0 else ""
    pct = f" ({(diff / p) * 100.0:+.1f}%)" if p != 0.0 else ""
    mag = abs(diff)
    if scale == 1e6 or (mag >= 1_000_000.0 and suffix in ("", "/h")):
        return f"{sign}{diff / 1e6:.2f}M{suffix}{pct}"
    if mag >= 10_000.0 and suffix in ("", "/h"):
        return f"{sign}{diff / 1e3:.1f}k{suffix}{pct}"
    if scale == 1.0 and mag < 100.0 and (suffix in ("u", "pp", "%", "/h") or isinstance(cur, float)):
        return f"{sign}{diff:.2f}{suffix}{pct}"
    return f"{sign}{int(round(diff)):,}{suffix}{pct}"


def _window_cols(w: Mapping[str, object]) -> dict[str, str]:
    conv = _map(w.get("convoys"))
    sb_u = _map(w.get("hub_starbase_units"))
    raids = _map(w.get("raids"))
    esc = _map(w.get("escapes"))
    tx = _map(w.get("transmitters"))
    pg = _map(w.get("pages"))
    pg_tot = _f(pg.get("total"))
    pg_h = _f(pg.get("per_running_hour"))
    return {
        "conv_rate": f"{_compact(conv.get('delivered_kryptonite_per_hour'), rate=True)} / {_compact(conv.get('delivered_metal_per_hour'), rate=True)}",
        "conv_fill": f"{_i(conv.get('dispatched_count'))} / {_opt_pct(conv.get('overall_fill_pct'))}",
        "conv_hulls": _fmt_hulls(conv.get("hulls")),
        "idle_u": f"{_opt_u(sb_u.get('idle_metal_sb_units_mean'))} / {_opt_u(sb_u.get('idle_kryptonite_sb_units_mean'))}",
        "short_h": _fmt_short(sb_u.get("short_hours")),
        "sb": str(_i(w.get("starbases_ordered"))),
        "br": f"{_i(w.get('builds_started'))} / {_i(w.get('researches_started'))}",
        "raids": f"{_f(raids.get('raids_per_hour'), 0.0):.2f}/h ({_i(raids.get('attacks_launched'))})",
        "loot_tot": _compact(raids.get("loot_total_per_hour"), rate=True),
        "loot_vec": _fmt_loot_vec(raids.get("loot_per_hour_by_resource")),
        "esc": f"{_i(esc.get('count'))} / {_opt_pct(esc.get('share_mks_lifted_pct'))}",
        "esc_ev": f"{_i(esc.get('escape_recalled_rows'))} / {_i(esc.get('escape_left_behind_rows'))}",
        "tx_ord": str(_i(tx.get("ordered"))),
        "tx_sit": _fmt_tx_sit(tx),
        "pages": f"{pg_h:.1f}/h ({int(round(pg_tot)):,})" if math.isfinite(pg_h) and math.isfinite(pg_tot) else "-",
    }


def format_judge_board(board: Mapping[str, object]) -> str:
    """Format `--judge` current vs 24 h earlier landing comparison as aligned text."""
    cur = _map(board.get("current"))
    prev = _map(board.get("prior_24h"))
    cc, pc = _window_cols(cur), _window_cols(prev)
    c_conv, p_conv = _map(cur.get("convoys")), _map(prev.get("convoys"))
    c_sbu, p_sbu = _map(cur.get("hub_starbase_units")), _map(prev.get("hub_starbase_units"))
    c_raids, p_raids = _map(cur.get("raids")), _map(prev.get("raids"))
    c_esc, p_esc = _map(cur.get("escapes")), _map(prev.get("escapes"))
    c_tx, p_tx = _map(cur.get("transmitters")), _map(prev.get("transmitters"))
    c_pg, p_pg = _map(cur.get("pages")), _map(prev.get("pages"))

    lines = [
        f"Judge Scoreboard [{board.get('hub_coords') or '-'}] (hub_planet_id={board.get('hub_planet_id')}, miner_spec={board.get('miner_spec_level', 0)})",
        f"  Current:     {_hm(cur.get('since'))} -> {_hm(cur.get('until'))} UTC ({_f(cur.get('hours'), 0.0):.2f}h, {_f(cur.get('running_hours'), 0.0):.2f}h run)",
        f"  24h earlier: {_hm(prev.get('since'))} -> {_hm(prev.get('until'))} UTC ({_f(prev.get('hours'), 0.0):.2f}h, {_f(prev.get('running_hours'), 0.0):.2f}h run)",
        "",
        _row("Metric", "Current", "24h earlier", "Delta"),
        "-" * 116,
        _row(
            "Convoy delivered K / M per h",
            cc["conv_rate"],
            pc["conv_rate"],
            f"K {_delta_str(c_conv.get('delivered_kryptonite_per_hour'), p_conv.get('delivered_kryptonite_per_hour'), suffix='/h')}; "
            f"M {_delta_str(c_conv.get('delivered_metal_per_hour'), p_conv.get('delivered_metal_per_hour'), suffix='/h')}",
        ),
        _row(
            "Convoys (count / overall fill)",
            cc["conv_fill"],
            pc["conv_fill"],
            f"{_delta_str(c_conv.get('dispatched_count'), p_conv.get('dispatched_count'))}, {_delta_str(c_conv.get('overall_fill_pct'), p_conv.get('overall_fill_pct'), suffix='pp')}",
        ),
        _row("Convoy hulls", cc["conv_hulls"], pc["conv_hulls"]),
        _row(
            "Hub idle Metal / Krypt (SB units)",
            cc["idle_u"],
            pc["idle_u"],
            f"M {_delta_str(c_sbu.get('idle_metal_sb_units_mean'), p_sbu.get('idle_metal_sb_units_mean'), suffix='u')}, K {_delta_str(c_sbu.get('idle_kryptonite_sb_units_mean'), p_sbu.get('idle_kryptonite_sb_units_mean'), suffix='u')}",
        ),
        _row("Resource short (hours M / K / S)", cc["short_h"], pc["short_h"]),
        _row(
            "Starbases ordered",
            cc["sb"],
            pc["sb"],
            _delta_str(cur.get("starbases_ordered"), prev.get("starbases_ordered")),
        ),
        _row(
            "Builds / Researches started",
            cc["br"],
            pc["br"],
            f"B {_delta_str(cur.get('builds_started'), prev.get('builds_started'))}, R {_delta_str(cur.get('researches_started'), prev.get('researches_started'))}",
        ),
        _row(
            "Raids per h (launched)",
            cc["raids"],
            pc["raids"],
            _delta_str(c_raids.get("raids_per_hour"), p_raids.get("raids_per_hour"), suffix="/h"),
        ),
        _row(
            "Loot per h (total)",
            cc["loot_tot"],
            pc["loot_tot"],
            _delta_str(c_raids.get("loot_total_per_hour"), p_raids.get("loot_total_per_hour"), suffix="/h"),
        ),
        _row("  Loot / h (P / M / K / S)", cc["loot_vec"], pc["loot_vec"]),
        _row(
            "Escapes (count / M+K+S lifted)",
            cc["esc"],
            pc["esc"],
            _delta_str(c_esc.get("share_mks_lifted_pct"), p_esc.get("share_mks_lifted_pct"), suffix="pp"),
        ),
        _row("  escape_recalled / left_behind", cc["esc_ev"], pc["esc_ev"]),
        _row("Transmitters ordered", cc["tx_ord"], pc["tx_ord"], _delta_str(c_tx.get("ordered"), p_tx.get("ordered"))),
        _row(
            "Transmitters sit (hub/col/flight)",
            cc["tx_sit"],
            pc["tx_sit"],
            _delta_str(c_tx.get("sit_total"), p_tx.get("sit_total")),
        ),
        _row(
            "Pages per running h (total)",
            cc["pages"],
            pc["pages"],
            _delta_str(c_pg.get("per_running_hour"), p_pg.get("per_running_hour"), suffix="/h"),
        ),
        "",
        "Verification Checks:",
    ]
    checks = board.get("checks")
    if isinstance(checks, Sequence) and not isinstance(checks, (str, bytes)):
        for chk in checks:
            cm = _map(chk)
            tag = "PASS" if bool(cm.get("ok")) else "WARN"
            lines.append(f"  [{tag}] {cm.get('name')}: {cm.get('detail')}")
    return "\n".join(lines)


def emit_judge_json(board: Mapping[str, object]) -> str:
    """Serialize judge board cleanly as strict JSON."""

    def _clean(v: object) -> object:
        if isinstance(v, float):
            return v if math.isfinite(v) else None
        if isinstance(v, Mapping):
            return {str(k): _clean(val) for k, val in v.items()}
        if isinstance(v, (list, tuple)):
            return [_clean(val) for val in v]
        return v

    return json.dumps(_clean(board), indent=2, sort_keys=True, allow_nan=False)


__all__ = ["emit_judge_json", "format_judge_board"]
