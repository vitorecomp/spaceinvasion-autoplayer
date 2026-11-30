"""Per-UTC-day `economy_focus` mode, loan-short >24h waits, growth steps, and per-planet CO goals."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import math

from backend.core.economy_focus import (
    DEFAULT_ECONOMY_FOCUS,
    ECONOMY_FOCUS_SAMPLE_EVENT_KIND,
    normalize_economy_focus,
)
from scripts._mission_scoreboard_metrics import ConfigHistoryRow
from scripts._plan_outcomes_metrics import Period
from scripts.mission_scoreboard_furnace import fmt_num, safe_float

# (ts, short_gt24h_count, oldest_short_hours, starved_pid, growth_done, growth_total,
#  plan_done, plan_total, buildout_complete, co_reached, co_total_planets, planets)
EconomyFocusSampleRow = tuple[
    float,
    int,
    float,
    int | None,
    int,
    int,
    int,
    int,
    bool,
    int,
    int,
    tuple[dict[str, object], ...],
]


def sample_query(span: Sequence[object]) -> tuple[str, Sequence[object]]:
    """Return `(sql, params)` for reading `economy_focus_loan_wait_sample` runtime events in `span`."""
    return (
        "SELECT ts, kind, details_json::text AS details_txt FROM runtime_events "
        f"WHERE kind = '{ECONOMY_FOCUS_SAMPLE_EVENT_KIND}' AND ts >= %s AND ts < %s ORDER BY ts, id",
        span,
    )


def _parse_json_obj(raw: object) -> dict[str, object]:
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


def _unpack_sample_planets(raw: object) -> tuple[dict[str, object], ...]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return ()
    out: list[dict[str, object]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        out.append(
            {
                "planet_id": max(0, int(safe_float(item.get("planet_id"), 0.0))),
                "coords": str(item.get("coords") or ""),
                "name": str(item.get("name") or ""),
                "optimizer_goals_reached": bool(item.get("reached", item.get("optimizer_goals_reached", False))),
                "has_optimizer_goals": bool(item.get("has_goals", item.get("has_optimizer_goals", False))),
                "optimizer_levels_remaining": max(
                    0, int(safe_float(item.get("rem", item.get("optimizer_levels_remaining")), 0.0))
                ),
                "plan_steps_done": max(0, int(safe_float(item.get("plan_done", item.get("plan_steps_done")), 0.0))),
                "plan_steps_total": max(0, int(safe_float(item.get("plan_total", item.get("plan_steps_total")), 0.0))),
            }
        )
    return tuple(out)


def unpack_economy_focus_samples(raw_rows: Sequence[tuple[object, ...]]) -> list[EconomyFocusSampleRow]:
    """Unpack `runtime_events` rows of kind `economy_focus_loan_wait_sample`."""
    out: list[EconomyFocusSampleRow] = []
    for row in raw_rows:
        if len(row) < 3 or str(row[1] or "").strip() != ECONOMY_FOCUS_SAMPLE_EVENT_KIND:
            continue
        ts = safe_float(row[0], 0.0)
        det = _parse_json_obj(row[2])
        short_gt24 = max(0, int(safe_float(det.get("short_gt24h_count"), 0.0)))
        oldest_h = max(0.0, safe_float(det.get("oldest_short_hours"), 0.0))
        raw_spid = det.get("starved_planet_id")
        starved_pid = (
            int(raw_spid) if isinstance(raw_spid, int) and not isinstance(raw_spid, bool) and raw_spid > 0 else None
        )
        p_done = max(0, int(safe_float(det.get("plan_steps_completed"), 0.0)))
        p_total = max(0, int(safe_float(det.get("plan_steps_total"), 0.0)))
        g_done = max(0, int(safe_float(det.get("growth_steps_done", p_done), float(p_done))))
        g_total = max(0, int(safe_float(det.get("growth_steps_total", p_total), float(p_total))))
        complete = bool(det.get("buildout_complete", False))
        co_reached = max(0, int(safe_float(det.get("optimizer_goals_reached_count"), 0.0)))
        co_total = max(0, int(safe_float(det.get("optimizer_goals_total_planets"), 0.0)))
        planets = _unpack_sample_planets(det.get("planets"))
        out.append(
            (
                ts,
                short_gt24,
                oldest_h,
                starved_pid,
                g_done,
                g_total,
                p_done,
                p_total,
                complete,
                co_reached,
                co_total,
                planets,
            )
        )
    return out


def _modes_for_day(cfg_rows: Sequence[ConfigHistoryRow], day: Period) -> tuple[str, str, list[str]]:
    ordered = sorted(cfg_rows, key=lambda r: (r[1], r[0]))
    cur_mode = DEFAULT_ECONOMY_FOCUS
    seen_before = False
    for _cid, ts, cfg_map in ordered:
        if ts < day.start:
            cur_mode = normalize_economy_focus(cfg_map.get("economy_focus"))
            seen_before = True
    modes: list[str] = [cur_mode] if seen_before else []
    for _cid, ts, cfg_map in ordered:
        if day.start <= ts < day.end:
            m = normalize_economy_focus(cfg_map.get("economy_focus"))
            if not modes or modes[-1] != m:
                modes.append(m)
            cur_mode = m
    if not modes:
        modes = [DEFAULT_ECONOMY_FOCUS]
    return cur_mode, "->".join(modes), modes


def economy_focus_for_day(
    cfg_rows: Sequence[ConfigHistoryRow],
    samples: Sequence[EconomyFocusSampleRow],
    day: Period,
) -> dict[str, object]:
    """Compute UTC-day active `economy_focus` mode, loan-short >24h stats, growth steps, and CO goals."""
    active_mode, mode_display, modes = _modes_for_day(cfg_rows, day)
    in_day = [s for s in samples if day.start <= s[0] < day.end]
    if not in_day:
        return {
            "mode": active_mode,
            "mode_display": mode_display,
            "modes": modes,
            "samples": 0,
            "loan_short_gt24h_max": None,
            "loan_short_gt24h_end": None,
            "oldest_short_hours_max": float("nan"),
            "oldest_short_hours_end": float("nan"),
            "fifo1_starved_samples": 0,
            "growth_steps_done": None,
            "growth_steps_total": None,
            "buildout_complete": False,
            "plan_steps_completed": None,
            "plan_steps_total": None,
            "optimizer_goals_reached_count": None,
            "optimizer_goals_total_planets": None,
            "planets": [],
        }
    in_day.sort(key=lambda s: s[0])
    last = in_day[-1]
    has_g = last[5] > 0 or last[8]
    has_co = last[10] > 0
    return {
        "mode": active_mode,
        "mode_display": mode_display,
        "modes": modes,
        "samples": len(in_day),
        "loan_short_gt24h_max": max(s[1] for s in in_day),
        "loan_short_gt24h_end": last[1],
        "oldest_short_hours_max": round(max(s[2] for s in in_day), 2),
        "oldest_short_hours_end": round(last[2], 2),
        "fifo1_starved_samples": sum(1 for s in in_day if s[3] is not None),
        "growth_steps_done": last[4] if has_g else None,
        "growth_steps_total": last[5] if has_g else None,
        "buildout_complete": bool(last[8]),
        "plan_steps_completed": last[6] if last[7] > 0 else None,
        "plan_steps_total": last[7] if last[7] > 0 else None,
        "optimizer_goals_reached_count": last[9] if has_co else None,
        "optimizer_goals_total_planets": last[10] if has_co else None,
        "planets": [dict(p) for p in last[11]],
    }


def _format_planets_co_line(planets: object) -> str:
    if not isinstance(planets, Sequence) or isinstance(planets, (str, bytes)):
        return ""
    bits: list[str] = []
    for item in planets:
        if not isinstance(item, Mapping) or not bool(item.get("has_optimizer_goals", False)):
            continue
        coords = str(item.get("coords") or item.get("name") or "?")
        if bool(item.get("optimizer_goals_reached", False)):
            bits.append(f"{coords}=reached")
        else:
            rem = max(0, int(safe_float(item.get("optimizer_levels_remaining"), 0.0)))
            bits.append(f"{coords}=-{rem}lv")
    if not bits:
        return ""
    return "\n    optimizer goals by planet  " + ", ".join(bits)


def format_economy_focus_day_line(ef: Mapping[str, object]) -> str:
    """Render scoreboard lines for daily `economy_focus`, loan-short >24h waits, growth steps, and CO goals."""
    mode_disp = str(ef.get("mode_display") or ef.get("mode") or DEFAULT_ECONOMY_FOCUS)
    gt24 = ef.get("loan_short_gt24h_max")
    gt24_txt = "-" if gt24 is None else str(int(safe_float(gt24, 0.0)))
    oldest = safe_float(ef.get("oldest_short_hours_max"))
    oldest_txt = fmt_num(oldest, digits=1, suffix=" h") if math.isfinite(oldest) else "-"
    g_done = ef.get("growth_steps_done", ef.get("plan_steps_completed"))
    g_tot = ef.get("growth_steps_total", ef.get("plan_steps_total"))
    complete = bool(ef.get("buildout_complete", False))
    if g_done is not None and g_tot is not None and (int(safe_float(g_tot, 0.0)) > 0 or complete):
        done_i = int(safe_float(g_done, 0.0))
        tot_i = int(safe_float(g_tot, 0.0))
        pct = 100.0 if complete else (100.0 * done_i / tot_i if tot_i > 0 else 0.0)
        done_tag = " [build-out complete]" if complete else f" ({pct:.1f}%)"
        steps_txt = f"{done_i} / {tot_i}{done_tag}"
    else:
        steps_txt = "-"
    co_r = ef.get("optimizer_goals_reached_count")
    co_t = ef.get("optimizer_goals_total_planets")
    co_txt = (
        f"{int(safe_float(co_r, 0.0))} / {int(safe_float(co_t, 0.0))}"
        if co_r is not None and co_t is not None and int(safe_float(co_t, 0.0)) > 0
        else "-"
    )
    main = (
        f"  economy focus                {mode_disp}; "
        f"loan-short >24h: {gt24_txt} (oldest {oldest_txt}); "
        f"growth steps {steps_txt}; optimizer goals reached {co_txt}"
    )
    return main + _format_planets_co_line(ef.get("planets"))


__all__ = [
    "EconomyFocusSampleRow",
    "Period",
    "economy_focus_for_day",
    "format_economy_focus_day_line",
    "sample_query",
    "unpack_economy_focus_samples",
]
