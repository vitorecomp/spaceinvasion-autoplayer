"""Dynamic check-cost (`open price`) floor for scheduled fleet page opens.

Each `internalFleet` page open risks triggering a captcha/anti-bot check that stops fleet and
build actions for `stop_hours`, costing the empire's measured normal-hour starbase production
rate (`value_plan`-weighted units per normal hour). An ordinary/spy fleet flight is economical
only when its `value_plan`-weighted expected value exceeds:

    open_price = hazard(mission_bucket, day_or_night) * stop_hours(day_or_night) * rate_wtd

Exempt actions (P0 escapes/recalls, hostile-alert origins, standing saves, colony escape
reserves, Hub surplus stations, starbase gather stations, manual queue entries, incomplete
tutorial milestones, and explicit manual API commands) always launch without open-price holds.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
import re
import statistics
import time

from backend.core import catalog
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.colony_escape_reserve import is_colony_escape_reserve_station
from backend.core.hostile_alerts import resolve_hostile_locked_planet_ids
from backend.core.hub_drain import is_hub_surplus_recycler_station
from backend.core.model import GameState, PlannedAction, Resources
from backend.core.quiet_hours import NIGHT_CHECK_LULL_WINDOW_UTC, is_quiet_hours_utc
from backend.core.standing_save import is_standing_save_reason
from backend.core.starbase_value import StarbaseValueWeights, coerce_resource_weights, weighted_resource_value

OPEN_PRICE_LOOKBACK_DAYS: int = 14
MIN_GATES_FOR_OPEN_PRICE: int = 3
MIN_BUCKET_OPENS: int = 15
MAX_OPEN_CHECK_HOURS: float = 24.0
MAX_HAZARD_PER_OPEN: float = 0.15

MIN_DAY_STOP_HOURS: float = 0.25
MIN_NIGHT_STOP_HOURS: float = 1.50

MIN_HAZARD_DAY_ORDINARY: float = 0.0010
MIN_HAZARD_DAY_SPY: float = 0.0040
MIN_HAZARD_NIGHT_ORDINARY: float = 0.0030
MIN_HAZARD_NIGHT_SPY: float = 0.0150

DEFAULT_UNSPIED_SPY_CONVERSION: float = 0.40
DEFAULT_RESPY_SPY_CONVERSION: float = 0.50

OPEN_PRICE_HOLD_PREFIX: str = "[Hold: open price"

# Canonical Imperial starbase (`s16`) cost: 3.0M Metal + 2.0M Kryptonite + 0.5M Spice.
STARBASE_UNIT_COST: Resources = Resources(pig_iron=0, metal=3_000_000, kryptonite=2_000_000, spice=500_000)

_DEFAULT_WEIGHTS: StarbaseValueWeights = StarbaseValueWeights(pig_iron=1.0, metal=1.0, kryptonite=1.0, spice=1.0)

_EXEMPT_KINDS: frozenset[str] = frozenset({"ESCAPE_FLIGHT", "RECALL_FLEET", "COLONIZE"})
_COMMANDER_CMDS: frozenset[str] = frozenset({"execute_next", "plan", ""})
_OPEN_PRICE_GATED_KINDS: frozenset[str] = frozenset({"ATTACK", "RECYCLE", "SPY", "TRANSPORT", "STATION"})
_FLEET_MISSION_CMDS: frozenset[str] = frozenset({"ATTACK", "RECYCLE", "SPY", "TRANSPORT", "STATION", "COLONIZE"})
_OPEN_PRICE_NIGHT_PRICING: ContextVar[bool | None] = ContextVar("open_price_night_pricing", default=None)
_OPEN_PRICE_FULL_BOOST: ContextVar[bool | None] = ContextVar("open_price_full_boost", default=None)


@contextmanager
def open_price_night_pricing_scope(enabled: bool, *, full_boost: bool | None = None) -> Iterator[None]:
    """Scope whether 23:00-06:00 UTC night open-price thresholds override daytime pricing (and Full Boost zeroing)."""
    tok = _OPEN_PRICE_NIGHT_PRICING.set(bool(enabled))
    fb_tok = _OPEN_PRICE_FULL_BOOST.set(bool(full_boost)) if full_boost is not None else None
    try:
        yield
    finally:
        if fb_tok is not None:
            _OPEN_PRICE_FULL_BOOST.reset(fb_tok)
        _OPEN_PRICE_NIGHT_PRICING.reset(tok)


def is_open_price_full_boost_enabled(*, full_boost: bool | None = None) -> bool:
    """Return True when Full Boost mode zeroes out anti-bot fleet `open_price` thresholds."""
    if full_boost is not None:
        return bool(full_boost)
    return bool(_OPEN_PRICE_FULL_BOOST.get())


def is_night_open_price_enabled(*, night_pricing: bool | None = None) -> bool:
    """Return True only when night-window open pricing is explicitly enabled."""
    if night_pricing is not None:
        return bool(night_pricing)
    return bool(_OPEN_PRICE_NIGHT_PRICING.get())


RESEARCH_SUPPLY_TAG: str = "[Research]"
_FOR_RESEARCH_RE = re.compile(r"\bfor\s+research(?!\s+lab\b)", re.IGNORECASE | re.ASCII)
_RESEARCH_NAMES_LOWER: frozenset[str] = frozenset(
    {
        *(
            str(info.get("name") or "").strip().lower()
            for info in catalog.RESEARCH_BY_ID.values()
            if str(info.get("name") or "").strip()
        ),
        "urplasma-extraction",
        "urplasma extraction",
    }
)


@dataclass(frozen=True)
class OpenPriceVerdict:
    """Result of comparing an action's weighted value against its fleet `open_price`."""

    allowed: bool
    exempt: bool
    active: bool
    window_label: str
    open_price_wtd: float
    value_wtd: float
    value_raw: float
    hold_reason: str = ""


def _fmt_millions(amount: float) -> str:
    val = max(0.0, float(amount)) / 1_000_000.0
    if val >= 100.0:
        return f"{val:.0f}M"
    if val >= 10.0:
        return f"{val:.1f}M"
    return f"{val:.2f}M"


def _weights_to_dict(w: StarbaseValueWeights) -> dict[str, float]:
    return {
        "pig_iron": float(w.pig_iron),
        "metal": float(w.metal),
        "kryptonite": float(w.kryptonite),
        "spice": float(w.spice),
    }


def _coerce_weights_obj(raw: object) -> StarbaseValueWeights | None:
    if isinstance(raw, StarbaseValueWeights):
        return raw
    if isinstance(raw, Mapping):
        clean: dict[str, float] = {str(k): coerce_finite_float(v, 0.0) for k, v in raw.items()}
        return coerce_resource_weights(clean)
    return None


def format_open_price_hold_reason(
    *,
    open_price_wtd: float,
    value_wtd: float,
    value_raw: float,
    window_label: str,
) -> str:
    """Format canonical `[Hold: open price ...]` marker showing both weighted and raw values."""
    win = "night" if window_label == "night" else "day"
    p_txt = _fmt_millions(open_price_wtd)
    v_txt = _fmt_millions(value_wtd)
    r_txt = _fmt_millions(value_raw)
    return f"{OPEN_PRICE_HOLD_PREFIX} {p_txt} > value {v_txt} ({win}, raw {r_txt})]"


def resolve_open_price_weights(state_or_stats: object) -> StarbaseValueWeights:
    """Resolve `value_plan` resource weights from `GameState`, `raid_stats`, or `open_price_economics`."""
    rs: Mapping[str, object] = {}
    if isinstance(state_or_stats, GameState):
        if isinstance(state_or_stats.raid_stats, Mapping):
            rs = state_or_stats.raid_stats
    elif isinstance(state_or_stats, Mapping):
        inner = state_or_stats.get("raid_stats")
        rs = inner if isinstance(inner, Mapping) else state_or_stats

    econ = rs.get("open_price_economics")
    if isinstance(econ, Mapping):
        if (w := _coerce_weights_obj(econ.get("weights"))) is not None:
            return w

    vp = rs.get("value_plan")
    if isinstance(vp, Mapping):
        if (w := _coerce_weights_obj(vp.get("prices") or vp.get("weights"))) is not None:
            return w

    if (svw := _coerce_weights_obj(rs.get("starbase_value_weights"))) is not None:
        return svw
    return _DEFAULT_WEIGHTS


def resolve_open_price_weights_dict(state_or_stats: object) -> dict[str, float]:
    """Return resolved `value_plan` resource weights as a JSON-safe float dictionary."""
    return _weights_to_dict(resolve_open_price_weights(state_or_stats))


def is_night_open_price_hour(now_ts: float | None = None) -> bool:
    """Return True when UTC time at `now_ts` falls inside `NIGHT_CHECK_LULL_WINDOW_UTC` (`23:00-06:00`)."""
    ts = time.time() if now_ts is None else float(now_ts)
    return is_quiet_hours_utc(NIGHT_CHECK_LULL_WINDOW_UTC, now_ts=ts)


def default_open_price_economics() -> dict[str, object]:
    """Return conservative empty/inactive `open_price_economics` schema when PG history is sparse."""
    return {
        "using_default_open_price": True,
        "lookback_days": OPEN_PRICE_LOOKBACK_DAYS,
        "lull_window_utc": NIGHT_CHECK_LULL_WINDOW_UTC,
        "gates_used": 0,
        "open_checks_included": 0,
        "open_check_elapsed_hours": 0.0,
        "day_stop_hours": MIN_DAY_STOP_HOURS,
        "night_stop_hours": MIN_NIGHT_STOP_HOURS,
        "day_stop_samples": 0,
        "night_stop_samples": 0,
        "stop_hour_rate_wtd": 0.0,
        "stop_hour_rate_raw": 0.0,
        "rate_source": "none",
        "starbase_orders": 0,
        "normal_running_hours": 0.0,
        "weights": _weights_to_dict(_DEFAULT_WEIGHTS),
        "opens": {"day_ordinary": 0, "day_spy": 0, "night_ordinary": 0, "night_spy": 0},
        "fleet_gates": {"day_ordinary": 0, "day_spy": 0, "night_ordinary": 0, "night_spy": 0},
        "hazard": {
            "day_ordinary": MIN_HAZARD_DAY_ORDINARY,
            "day_spy": MIN_HAZARD_DAY_SPY,
            "night_ordinary": MIN_HAZARD_NIGHT_ORDINARY,
            "night_spy": MIN_HAZARD_NIGHT_SPY,
        },
        "open_price_wtd": {"day_ordinary": 0, "day_spy": 0, "night_ordinary": 0, "night_spy": 0},
        "avg_battle_loot_wtd": 0.0,
        "avg_battle_loot_raw": 0.0,
        "spy_conversion": {
            "unspied": DEFAULT_UNSPIED_SPY_CONVERSION,
            "respy": DEFAULT_RESPY_SPY_CONVERSION,
        },
    }


def _gate_overlap_seconds(intervals: Sequence[tuple[float, float, bool]], start_ts: float, end_ts: float) -> float:
    if end_ts <= start_ts or not intervals:
        return 0.0
    spans: list[tuple[float, float]] = []
    for s_ts, e_ts, _closed in intervals:
        lo = max(start_ts, float(s_ts))
        hi = min(end_ts, max(lo, float(e_ts)))
        if hi > lo:
            spans.append((lo, hi))
    if not spans:
        return 0.0
    spans.sort()
    merged_lo, merged_hi = spans[0]
    total = 0.0
    for lo, hi in spans[1:]:
        if lo <= merged_hi:
            merged_hi = max(merged_hi, hi)
        else:
            total += merged_hi - merged_lo
            merged_lo, merged_hi = lo, hi
    return total + (merged_hi - merged_lo)


def _pair_gate_windows(
    gate_events: Sequence[tuple[float, str, str, str]],
    *,
    now_ts: float,
    lookback_start: float,
) -> list[tuple[float, float, bool, str, str]]:
    """Pair `(ts, kind, requested_page, command_kind)` into `(start, end, is_closed, req_page, cmd_kind)`."""
    ordered = sorted(
        ((float(ts), str(ev), str(rp or ""), str(ck or "")) for ts, ev, rp, ck in gate_events),
        key=lambda r: r[0],
    )
    out: list[tuple[float, float, bool, str, str]] = []
    open_start: tuple[float, str, str] | None = None
    for ts, ev, req_page, cmd_kind in ordered:
        if ev == "gate_detected":
            if open_start is None:
                open_start = (ts, req_page, cmd_kind)
            elif not open_start[1] and req_page:
                open_start = (open_start[0], req_page, cmd_kind or open_start[2])
        elif ev == "gate_cleared" and open_start is not None:
            s_ts, s_page, s_cmd = open_start
            if ts > lookback_start and ts >= s_ts:
                dur_s = min(MAX_OPEN_CHECK_HOURS * 3600.0, max(0.0, ts - s_ts))
                if dur_s > 0.0:
                    out.append((s_ts, s_ts + dur_s, True, s_page, s_cmd))
            open_start = None
    if open_start is not None and now_ts >= open_start[0]:
        s_ts, s_page, s_cmd = open_start
        dur_s = min(MAX_OPEN_CHECK_HOURS * 3600.0, max(0.0, now_ts - s_ts))
        if now_ts > lookback_start and dur_s > 0.0:
            out.append((s_ts, s_ts + dur_s, False, s_page, s_cmd))
    return out


def _clamp_hazard(raw: float, *, floor: float) -> float:
    return round(max(floor, min(MAX_HAZARD_PER_OPEN, coerce_finite_float(raw, floor))), 5)


def _compute_stop_hour_stats(
    windows: Sequence[tuple[float, float, bool, str, str]],
) -> tuple[float, float, int, int, int, int, float]:
    day_stops: list[float] = []
    night_stops: list[float] = []
    open_checks = 0
    open_elapsed_h = 0.0
    for s_ts, e_ts, is_closed, _rp, _ck in windows:
        dur_h = min(MAX_OPEN_CHECK_HOURS, max(0.0, (e_ts - s_ts) / 3600.0))
        if dur_h <= 0.0:
            continue
        if not is_closed:
            open_checks += 1
            open_elapsed_h += dur_h
        if is_night_open_price_hour(s_ts):
            night_stops.append(dur_h)
        else:
            day_stops.append(dur_h)
    all_stops = [*day_stops, *night_stops]
    all_mean = statistics.mean(all_stops) if all_stops else 0.0
    day_stop_h = round(
        max(MIN_DAY_STOP_HOURS, min(MAX_OPEN_CHECK_HOURS, statistics.mean(day_stops) if day_stops else all_mean)),
        3,
    )
    night_stop_h = round(
        max(MIN_NIGHT_STOP_HOURS, min(MAX_OPEN_CHECK_HOURS, statistics.mean(night_stops) if night_stops else all_mean)),
        3,
    )
    return day_stop_h, night_stop_h, len(day_stops), len(night_stops), len(all_stops), open_checks, open_elapsed_h


def _compute_open_price_hazards(
    windows: Sequence[tuple[float, float, bool, str, str]],
    fleet_opens: Sequence[tuple[float, str]],
    *,
    window_start: float,
) -> tuple[dict[str, int], dict[str, int], dict[str, float]]:
    has_attribution = any(bool(rp) for _, _, _, rp, _ in windows)
    attr_start = min((s for s, _, _, rp, _ in windows if rp), default=window_start) if has_attribution else window_start
    if has_attribution:
        attr_start = max(window_start, attr_start - 3600.0)

    sorted_opens = sorted((float(ts), str(k or "").upper()) for ts, k in fleet_opens if float(ts) >= attr_start)
    opens_counts = {"day_ordinary": 0, "day_spy": 0, "night_ordinary": 0, "night_spy": 0}
    for ts, k in sorted_opens:
        tod = "night" if is_night_open_price_hour(ts) else "day"
        bkt = "spy" if k == "SPY" else "ordinary"
        opens_counts[f"{tod}_{bkt}"] += 1

    fleet_gates = {"day_ordinary": 0, "day_spy": 0, "night_ordinary": 0, "night_spy": 0}
    for s_ts, _e_ts, _closed, req_page, cmd_kind in windows:
        if s_ts < attr_start or (has_attribution and req_page != "internalFleet"):
            continue
        eff_cmd = str(cmd_kind or "").upper()
        if eff_cmd not in _FLEET_MISSION_CMDS:
            eff_cmd = ""
        if not eff_cmd and sorted_opens:
            for ots, ok in reversed(sorted_opens):
                if 0.0 <= (s_ts - ots) <= 300.0:
                    eff_cmd = ok
                    break
        tod = "night" if is_night_open_price_hour(s_ts) else "day"
        bkt = "spy" if eff_cmd == "SPY" else "ordinary"
        fleet_gates[f"{tod}_{bkt}"] += 1

    tot_opens = sum(opens_counts.values())
    tot_fg = sum(fleet_gates.values())
    global_rate = tot_fg / tot_opens if tot_opens > 0 else 0.0
    day_opens = opens_counts["day_ordinary"] + opens_counts["day_spy"]
    night_opens = opens_counts["night_ordinary"] + opens_counts["night_spy"]
    day_rate = (fleet_gates["day_ordinary"] + fleet_gates["day_spy"]) / day_opens if day_opens > 0 else global_rate
    night_rate = (
        (fleet_gates["night_ordinary"] + fleet_gates["night_spy"]) / night_opens if night_opens > 0 else global_rate
    )

    def _bucket_haz(key: str, tod_rate: float, floor: float) -> float:
        n_open = opens_counts[key]
        raw = (fleet_gates[key] / n_open) if n_open >= MIN_BUCKET_OPENS else (tod_rate or global_rate)
        return _clamp_hazard(raw, floor=floor)

    hazards = {
        "day_ordinary": _bucket_haz("day_ordinary", day_rate, MIN_HAZARD_DAY_ORDINARY),
        "day_spy": _bucket_haz("day_spy", day_rate, MIN_HAZARD_DAY_SPY),
        "night_ordinary": _bucket_haz("night_ordinary", night_rate, MIN_HAZARD_NIGHT_ORDINARY),
        "night_spy": _bucket_haz("night_spy", night_rate, MIN_HAZARD_NIGHT_SPY),
    }
    return opens_counts, fleet_gates, hazards


def _compute_stop_hour_rate(
    *,
    starbase_orders: Sequence[tuple[float, int]],
    fleet_inflows: Sequence[tuple[float, tuple[int, int, int, int]]],
    intervals: Sequence[tuple[float, float, bool]],
    weights: StarbaseValueWeights,
    eff_now: float,
    window_start: float,
    starbase_unlock_ts: float | None,
    min_activity_ts: float | None,
) -> tuple[float, float, str, int, float]:
    sb_unit_wtd = weighted_resource_value(STARBASE_UNIT_COST, weights)
    sb_unit_raw = float(STARBASE_UNIT_COST.total())
    sb_start = max(window_start, float(starbase_unlock_ts)) if starbase_unlock_ts is not None else window_start
    if min_activity_ts is not None:
        sb_start = max(sb_start, float(min_activity_ts))
    sb_orders_in_win = [max(1, int(q)) for ots, q in starbase_orders if sb_start <= float(ots) <= eff_now]
    sb_total_qty = sum(sb_orders_in_win)
    if sb_total_qty >= 3:
        gated_s = _gate_overlap_seconds(intervals, sb_start, eff_now)
        normal_h = max(1.0, (eff_now - sb_start - gated_s) / 3600.0)
        return (
            (sb_total_qty * sb_unit_wtd) / normal_h,
            (sb_total_qty * sb_unit_raw) / normal_h,
            "starbase_orders",
            sb_total_qty,
            normal_h,
        )
    if fleet_inflows:
        inf_ts = [float(ts) for ts, _ in fleet_inflows if window_start <= float(ts) <= eff_now]
        inf_start = max(window_start, min(inf_ts)) if inf_ts else window_start
        gated_s = _gate_overlap_seconds(intervals, inf_start, eff_now)
        normal_h = max(1.0, (eff_now - inf_start - gated_s) / 3600.0)
        tot_wtd = 0.0
        tot_raw = 0.0
        for its, bundle in fleet_inflows:
            if window_start <= float(its) <= eff_now:
                tot_wtd += weighted_resource_value(bundle, weights)
                tot_raw += sum(max(0.0, float(v)) for v in bundle)
        return tot_wtd / normal_h, tot_raw / normal_h, "fleet_income", sb_total_qty, normal_h
    return 0.0, 0.0, "none", sb_total_qty, 0.0


def compute_open_price_economics(
    *,
    gate_events: Sequence[tuple[float, str, str, str]],
    fleet_opens: Sequence[tuple[float, str]],
    starbase_orders: Sequence[tuple[float, int]],
    fleet_inflows: Sequence[tuple[float, tuple[int, int, int, int]]],
    weights: StarbaseValueWeights | Mapping[str, float] | None,
    now_ts: float,
    lookback_days: int = OPEN_PRICE_LOOKBACK_DAYS,
    starbase_unlock_ts: float | None = None,
    spy_conversion: tuple[float, float] | None = None,
    min_activity_ts: float | None = None,
    battle_loots: Sequence[tuple[int, int, int, int]] = (),
) -> dict[str, object]:
    """Recompute dynamic stop durations, bucket hazards, starbase rate, and `open_price` table."""
    eff_now = float(now_ts)
    eff_days = max(1, int(lookback_days))
    window_start = eff_now - eff_days * 86400.0
    eff_weights = _coerce_weights_obj(weights) or _DEFAULT_WEIGHTS
    windows = _pair_gate_windows(gate_events, now_ts=eff_now, lookback_start=window_start)
    intervals = [(s, e, c) for s, e, c, _, _ in windows]
    day_stop_h, night_stop_h, n_day_s, n_night_s, gates_used, open_checks, open_elapsed_h = _compute_stop_hour_stats(
        windows
    )
    opens_counts, fleet_gates, hazards = _compute_open_price_hazards(windows, fleet_opens, window_start=window_start)
    rate_wtd, rate_raw, rate_source, sb_total_qty, normal_h = _compute_stop_hour_rate(
        starbase_orders=starbase_orders,
        fleet_inflows=fleet_inflows,
        intervals=intervals,
        weights=eff_weights,
        eff_now=eff_now,
        window_start=window_start,
        starbase_unlock_ts=starbase_unlock_ts,
        min_activity_ts=min_activity_ts,
    )
    active = gates_used >= MIN_GATES_FOR_OPEN_PRICE and rate_wtd > 0.0
    prices = {
        "day_ordinary": round(hazards["day_ordinary"] * day_stop_h * rate_wtd) if active else 0,
        "day_spy": round(hazards["day_spy"] * day_stop_h * rate_wtd) if active else 0,
        "night_ordinary": round(hazards["night_ordinary"] * night_stop_h * rate_wtd) if active else 0,
        "night_spy": round(hazards["night_spy"] * night_stop_h * rate_wtd) if active else 0,
    }
    conv_u, conv_r = (
        spy_conversion if spy_conversion is not None else (DEFAULT_UNSPIED_SPY_CONVERSION, DEFAULT_RESPY_SPY_CONVERSION)
    )
    win_loots_wtd = [
        weighted_resource_value(bl, eff_weights) for bl in battle_loots if sum(max(0, int(v)) for v in bl) > 0
    ]
    win_loots_raw = [float(s) for bl in battle_loots if (s := sum(max(0, int(v)) for v in bl)) > 0]
    avg_bl_wtd = statistics.mean(win_loots_wtd) if win_loots_wtd else 0.0
    avg_bl_raw = statistics.mean(win_loots_raw) if win_loots_raw else 0.0
    return {
        "using_default_open_price": not active,
        "lookback_days": eff_days,
        "lull_window_utc": NIGHT_CHECK_LULL_WINDOW_UTC,
        "gates_used": gates_used,
        "open_checks_included": open_checks,
        "open_check_elapsed_hours": round(open_elapsed_h, 3),
        "day_stop_hours": day_stop_h,
        "night_stop_hours": night_stop_h,
        "day_stop_samples": n_day_s,
        "night_stop_samples": n_night_s,
        "stop_hour_rate_wtd": round(rate_wtd, 2),
        "stop_hour_rate_raw": round(rate_raw, 2),
        "rate_source": rate_source,
        "starbase_orders": sb_total_qty,
        "normal_running_hours": round(normal_h, 3),
        "weights": _weights_to_dict(eff_weights),
        "opens": opens_counts,
        "fleet_gates": fleet_gates,
        "hazard": hazards,
        "open_price_wtd": prices,
        "avg_battle_loot_wtd": round(avg_bl_wtd, 2),
        "avg_battle_loot_raw": round(avg_bl_raw, 2),
        "spy_conversion": {
            "unspied": round(max(0.05, min(1.0, coerce_finite_float(conv_u, DEFAULT_UNSPIED_SPY_CONVERSION))), 4),
            "respy": round(max(0.05, min(1.0, coerce_finite_float(conv_r, DEFAULT_RESPY_SPY_CONVERSION))), 4),
        },
    }


def extract_open_price_economics(state_or_stats: object) -> dict[str, object]:
    """Normalize `open_price_economics` dict from `GameState`, `raid_stats`, or `open_price_economics`."""
    out = default_open_price_economics()
    if state_or_stats is None:
        return out
    rs: Mapping[str, object] | None = None
    if isinstance(state_or_stats, GameState):
        rs = state_or_stats.raid_stats if isinstance(state_or_stats.raid_stats, Mapping) else None
    elif isinstance(state_or_stats, Mapping):
        if "open_price_wtd" in state_or_stats or "using_default_open_price" in state_or_stats:
            rs = {"open_price_economics": state_or_stats}
        elif isinstance(inner := state_or_stats.get("raid_stats"), Mapping):
            rs = inner
        else:
            rs = state_or_stats
    raw = rs.get("open_price_economics") if isinstance(rs, Mapping) else None
    if not isinstance(raw, Mapping):
        return out
    out.update(raw)
    return out


def is_open_price_active(state_or_stats: object, *, full_boost: bool | None = None) -> bool:
    """Return True when empirical `open_price_economics` is populated and active."""
    if is_open_price_full_boost_enabled(full_boost=full_boost):
        return False
    econ = extract_open_price_economics(state_or_stats)
    if bool(econ.get("using_default_open_price", True)):
        return False
    return (
        coerce_int(econ.get("gates_used"), 0) >= MIN_GATES_FOR_OPEN_PRICE
        and coerce_finite_float(econ.get("stop_hour_rate_wtd"), 0.0) > 0.0
    )


def fleet_open_price_res(
    state_or_stats: object,
    kind: str,
    *,
    now_ts: float | None = None,
    night_pricing: bool | None = None,
    full_boost: bool | None = None,
) -> tuple[float, str, bool]:
    """Return `(open_price_wtd, window_label, active)` for `kind` at `now_ts`."""
    eff_now = time.time() if now_ts is None else float(now_ts)
    use_night = is_night_open_price_enabled(night_pricing=night_pricing) and is_night_open_price_hour(eff_now)
    win = "night" if use_night else "day"
    if is_open_price_full_boost_enabled(full_boost=full_boost) or not is_open_price_active(
        state_or_stats, full_boost=full_boost
    ):
        return 0.0, win, False
    econ = extract_open_price_economics(state_or_stats)
    bkt = "spy" if str(kind or "").upper() == "SPY" else "ordinary"
    key = f"{win}_{bkt}"
    prices = econ.get("open_price_wtd")
    if isinstance(prices, Mapping) and (p_val := coerce_finite_float(prices.get(key), 0.0)) > 0.0:
        return p_val, win, True
    haz_map = econ.get("hazard")
    haz = coerce_finite_float(haz_map.get(key), 0.0) if isinstance(haz_map, Mapping) else 0.0
    stop_h = coerce_finite_float(econ.get(f"{win}_stop_hours"), 0.0)
    rate_wtd = coerce_finite_float(econ.get("stop_hour_rate_wtd"), 0.0)
    return round(max(0.0, haz * stop_h * rate_wtd)), win, True


def resolve_spy_conversion_rates(state_or_stats: object) -> tuple[float, float]:
    """Return `(unspied_conversion_prob, respy_conversion_prob)` from `open_price_economics`."""
    econ = extract_open_price_economics(state_or_stats)
    conv = econ.get("spy_conversion")
    if not isinstance(conv, Mapping):
        return DEFAULT_UNSPIED_SPY_CONVERSION, DEFAULT_RESPY_SPY_CONVERSION
    return (
        max(0.05, min(1.0, coerce_finite_float(conv.get("unspied"), DEFAULT_UNSPIED_SPY_CONVERSION))),
        max(0.05, min(1.0, coerce_finite_float(conv.get("respy"), DEFAULT_RESPY_SPY_CONVERSION))),
    )


def is_starbase_gather_station(action: PlannedAction) -> bool:
    """Return True when `action` is a Hub/colony Imperial Starbase gather `STATION` flight."""
    if action.kind != "STATION":
        return False
    low = str(action.reason or "").lower()
    tlow = str(action.target_name or "").lower()
    return "gather" in low or "starbase" in low or "[s16]" in tlow


def is_research_supply_action(*, kind: str, priority: str, reason: str | None) -> bool:
    """Return True when a `P0`/`P1` `TRANSPORT` or Hub loan supplies an active `RESEARCH` step."""
    if str(kind or "").upper() != "TRANSPORT":
        return False
    if str(priority or "").upper() not in ("P0", "P1"):
        return False
    low = str(reason or "").lower()
    if not low:
        return False
    if (
        "[research]" in low
        or "feeds research" in low
        or "research:" in low
        or "research step" in low
        or "research program" in low
        or _FOR_RESEARCH_RE.search(low) is not None
    ):
        return True
    return any(rname in low for rname in _RESEARCH_NAMES_LOWER)


def is_open_price_exempt(
    action: PlannedAction,
    *,
    state: GameState | None = None,
    cmd: str = "execute_next",
    now_ts: float | None = None,
    hostile_locked_pids: frozenset[int] | None = None,
) -> bool:
    """Return True when `action` is permanently exempt from `open_price` gating."""
    if str(cmd or "") not in _COMMANDER_CMDS:
        return True
    if state is not None and state.tutorial is not None and not state.tutorial.can_complete:
        return True
    if str(action.priority or "").upper() == "P0" or action.manual_queue_id is not None:
        return True
    if str(action.kind or "").upper() in _EXEMPT_KINDS:
        return True
    reason = str(action.reason or "")
    low = reason.lower()
    if is_standing_save_reason(reason) or "standing save" in low or "[manual queue]" in low or "manual queue" in low:
        return True
    if is_colony_escape_reserve_station(action) or is_hub_surplus_recycler_station(action):
        return True
    if is_starbase_gather_station(action):
        return True
    if is_research_supply_action(kind=action.kind, priority=action.priority, reason=reason):
        return True
    if action.kind in _OPEN_PRICE_GATED_KINDS:
        locked = hostile_locked_pids
        if locked is None and state is not None:
            locked = resolve_hostile_locked_planet_ids(state, now_ts=now_ts)
        if locked and int(action.planet_id or 0) in locked:
            return True
    return False


def evaluate_value_against_open_price(
    state_or_stats: object,
    *,
    kind: str,
    value_wtd: float,
    value_raw: float,
    now_ts: float | None = None,
    night_pricing: bool | None = None,
    full_boost: bool | None = None,
) -> OpenPriceVerdict:
    """Evaluate raw + weighted expected value for non-exempt fleet mission `kind`."""
    eff_wtd = max(0.0, coerce_finite_float(value_wtd, 0.0))
    eff_raw = max(0.0, coerce_finite_float(value_raw, 0.0))
    price, win, active = fleet_open_price_res(
        state_or_stats, kind, now_ts=now_ts, night_pricing=night_pricing, full_boost=full_boost
    )
    if not active or price <= 0.0 or kind.upper() not in _OPEN_PRICE_GATED_KINDS:
        return OpenPriceVerdict(
            allowed=True,
            exempt=False,
            active=active,
            window_label=win,
            open_price_wtd=price,
            value_wtd=eff_wtd,
            value_raw=eff_raw,
        )
    if eff_wtd > price:
        return OpenPriceVerdict(
            allowed=True,
            exempt=False,
            active=True,
            window_label=win,
            open_price_wtd=price,
            value_wtd=eff_wtd,
            value_raw=eff_raw,
        )
    return OpenPriceVerdict(
        allowed=False,
        exempt=False,
        active=True,
        window_label=win,
        open_price_wtd=price,
        value_wtd=eff_wtd,
        value_raw=eff_raw,
        hold_reason=format_open_price_hold_reason(
            open_price_wtd=price, value_wtd=eff_wtd, value_raw=eff_raw, window_label=win
        ),
    )


def evaluate_action_open_price(
    state: GameState | None,
    action: PlannedAction,
    *,
    cmd: str = "execute_next",
    now_ts: float | None = None,
    hostile_locked_pids: frozenset[int] | None = None,
    night_pricing: bool | None = None,
    full_boost: bool | None = None,
) -> OpenPriceVerdict:
    """Evaluate an emitted `PlannedAction` (`cost`/`missing`) against `open_price`."""
    eff_now = time.time() if now_ts is None else float(now_ts)
    use_night = is_night_open_price_enabled(night_pricing=night_pricing) and is_night_open_price_hour(eff_now)
    win = "night" if use_night else "day"
    if is_open_price_exempt(action, state=state, cmd=cmd, now_ts=eff_now, hostile_locked_pids=hostile_locked_pids):
        return OpenPriceVerdict(True, True, False, win, 0.0, 0.0, 0.0)
    if state is None or action.kind not in _OPEN_PRICE_GATED_KINDS:
        return OpenPriceVerdict(True, False, False, win, 0.0, 0.0, 0.0)
    weights = resolve_open_price_weights(state)
    res_obj = action.cost if action.cost.total() > 0 else action.missing
    val_wtd = weighted_resource_value(res_obj, weights) if res_obj.total() > 0 else 0.0
    val_raw = float(res_obj.total()) if res_obj.total() > 0 else 0.0
    return evaluate_value_against_open_price(
        state,
        kind=action.kind,
        value_wtd=val_wtd,
        value_raw=val_raw,
        now_ts=eff_now,
        night_pricing=night_pricing,
        full_boost=full_boost,
    )


def has_open_price_hold_marker(reason: str | None) -> bool:
    """Return True when `reason` already carries an `[Hold: open price ...]` marker."""
    return OPEN_PRICE_HOLD_PREFIX in str(reason or "")


def append_open_price_hold(action: PlannedAction, verdict: OpenPriceVerdict) -> PlannedAction:
    """Return non-executable `PlannedAction` annotated with `verdict.hold_reason`."""
    if verdict.allowed or not verdict.hold_reason:
        return action
    base = str(action.reason or "").strip()
    new_reason = base if OPEN_PRICE_HOLD_PREFIX in base else f"{base} {verdict.hold_reason}".strip()
    return replace(action, reason=new_reason, executable_now=False)


__all__ = [
    "DEFAULT_RESPY_SPY_CONVERSION",
    "DEFAULT_UNSPIED_SPY_CONVERSION",
    "MAX_HAZARD_PER_OPEN",
    "MAX_OPEN_CHECK_HOURS",
    "MIN_BUCKET_OPENS",
    "MIN_DAY_STOP_HOURS",
    "MIN_GATES_FOR_OPEN_PRICE",
    "MIN_HAZARD_DAY_ORDINARY",
    "MIN_HAZARD_DAY_SPY",
    "MIN_HAZARD_NIGHT_ORDINARY",
    "MIN_HAZARD_NIGHT_SPY",
    "MIN_NIGHT_STOP_HOURS",
    "OPEN_PRICE_HOLD_PREFIX",
    "OPEN_PRICE_LOOKBACK_DAYS",
    "RESEARCH_SUPPLY_TAG",
    "STARBASE_UNIT_COST",
    "OpenPriceVerdict",
    "append_open_price_hold",
    "compute_open_price_economics",
    "default_open_price_economics",
    "evaluate_action_open_price",
    "evaluate_value_against_open_price",
    "extract_open_price_economics",
    "fleet_open_price_res",
    "format_open_price_hold_reason",
    "has_open_price_hold_marker",
    "is_night_open_price_enabled",
    "is_night_open_price_hour",
    "is_open_price_active",
    "is_open_price_exempt",
    "is_open_price_full_boost_enabled",
    "is_research_supply_action",
    "is_starbase_gather_station",
    "open_price_night_pricing_scope",
    "resolve_open_price_weights",
    "resolve_open_price_weights_dict",
    "resolve_spy_conversion_rates",
]
