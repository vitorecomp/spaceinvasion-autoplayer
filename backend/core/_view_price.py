"""Dynamic UTC-hour galaxy view pricing (`view_price_res`) and consumer gates (stdlib only)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import datetime as dt
import math
import statistics
import time

from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.galaxy_budget import GALAXY_HIT_DAY_PRICE_RES, GALAXY_HIT_NIGHT_PRICE_RES
from backend.core.quiet_hours import (
    minute_in_quiet_window,
    normalize_quiet_hours_utc,
    parse_quiet_window_minutes,
)

MIN_VIEW_PRICE_RES: float = 1_500.0
MAX_VIEW_PRICE_RES: float = 300_000.0
DEFAULT_DAY_VIEW_PRICE_RES: int = int(GALAXY_HIT_DAY_PRICE_RES)
DEFAULT_NIGHT_VIEW_PRICE_RES: int = int(GALAXY_HIT_NIGHT_PRICE_RES)
DEFAULT_AWAKE_STOP_HOURS: float = 0.15
DEFAULT_QUIET_STOP_HOURS: float = 6.0
DEFAULT_VIEWS_PER_CHECK: float = 500.0
MIN_VIEWS_PER_CHECK: float = 100.0
MIN_BUCKET_STOPS_FOR_VIEW_PRICE: int = 2
MIN_GATES_FOR_VIEW_PRICE: int = 3
DEFAULT_QUIET_HOURS_UTC: str = "00:00-08:00"
UNMEASURED_DEBRIS_HIGH_COST_RES: float = 20_000.0
DEFAULT_SWEEP_BLOCK_SYSTEMS: int = 400
SWEEP_NEW_LOOT_SHARE: float = 0.25
SWEEP_MAX_COST_TO_LOOT_RATIO: float = 0.50
DEFAULT_SWEEP_EXPECTED_NEW_LOOT_RES: float = 5_000_000.0


def read_cfg_value(cfg: object | None, key: str, default: object) -> object:
    """Safely read one config attribute from a Mapping, dataclass, or SimpleNamespace."""
    if cfg is None:
        return default
    if isinstance(cfg, Mapping):
        return cfg.get(key, default)
    try:
        mapping = vars(cfg)
    except TypeError:
        return default
    return mapping.get(key, default)


def safe_normalize_quiet_hours_utc(raw: object) -> str:
    """Return canonical `'HH:MM-HH:MM'` string or `''` on invalid input."""
    try:
        return normalize_quiet_hours_utc(raw)
    except ValueError:
        return ""


def is_timestamp_in_quiet_window(
    now_ts: float | None,
    window: object,
    *,
    default_window: str = "",
) -> bool:
    """Return True iff UTC timestamp `now_ts` falls inside `window` (or `default_window` if empty)."""
    if now_ts is None or isinstance(now_ts, bool) or not math.isfinite(float(now_ts)) or float(now_ts) <= 0.0:
        return False
    eff_win = safe_normalize_quiet_hours_utc(window) or safe_normalize_quiet_hours_utc(default_window)
    if not eff_win:
        return False
    utc_dt = dt.datetime.fromtimestamp(float(now_ts), tz=dt.timezone.utc)
    return minute_in_quiet_window(utc_dt.hour * 60 + utc_dt.minute, eff_win)


def effective_quiet_window_utc(
    cfg: object | None = None,
    quiet_hours_utc: str | None = None,
) -> tuple[str, str]:
    """Return `(effective_window_utc, configured_window_utc)`, falling back to `00:00-08:00` when empty."""
    raw = quiet_hours_utc if quiet_hours_utc is not None else read_cfg_value(cfg, "operator_quiet_hours_utc", "")
    configured = safe_normalize_quiet_hours_utc(raw)
    return (configured or DEFAULT_QUIET_HOURS_UTC), configured


def _clamp_view_price(raw_val: float) -> int:
    clamped = max(MIN_VIEW_PRICE_RES, min(MAX_VIEW_PRICE_RES, float(raw_val)))
    return int(round(clamped))


def partition_gate_stop_hours(
    gate_stops: Sequence[Mapping[str, object]],
    *,
    quiet_window: str,
) -> tuple[float, float, int, int]:
    """Partition resolved gate durations into `(day_stop_h, night_stop_h, awake_n, quiet_n)`."""
    eff_win = safe_normalize_quiet_hours_utc(quiet_window) or DEFAULT_QUIET_HOURS_UTC
    awake: list[float] = []
    quiet: list[float] = []
    for row in gate_stops:
        if not isinstance(row, Mapping):
            continue
        stop_h = coerce_finite_float(row.get("stop_hours"), -1.0)
        if stop_h <= 0.0:
            continue
        raw_min = row.get("minute_utc")
        if raw_min is not None and not isinstance(raw_min, bool):
            minute_utc = coerce_int(raw_min, -1)
        else:
            raw_hr = row.get("hour_utc")
            minute_utc = (coerce_int(raw_hr, 0) % 24) * 60 if raw_hr is not None else -1
        if minute_utc < 0:
            continue
        if minute_in_quiet_window(minute_utc, eff_win):
            quiet.append(stop_h)
        else:
            awake.append(stop_h)

    day_h = (
        round(float(statistics.median(awake)), 4)
        if len(awake) >= MIN_BUCKET_STOPS_FOR_VIEW_PRICE
        else DEFAULT_AWAKE_STOP_HOURS
    )
    night_h = (
        round(float(statistics.median(quiet)), 4)
        if len(quiet) >= MIN_BUCKET_STOPS_FOR_VIEW_PRICE
        else DEFAULT_QUIET_STOP_HOURS
    )
    return day_h, night_h, len(awake), len(quiet)


def compute_view_price_metrics(
    gate_stops: Sequence[Mapping[str, object]],
    views_per_check: float,
    fleet_h: float | None,
    gates_used: int,
    *,
    quiet_window: str = "",
) -> dict[str, object]:
    """Compute day/night view prices and bucket stop durations from resolved gate data."""
    eff_win = safe_normalize_quiet_hours_utc(quiet_window) or DEFAULT_QUIET_HOURS_UTC
    eff_vpc = (
        max(MIN_VIEWS_PER_CHECK, float(views_per_check))
        if (views_per_check > 0.0 and math.isfinite(views_per_check))
        else DEFAULT_VIEWS_PER_CHECK
    )
    day_stop_h, night_stop_h, _awake_n, _quiet_n = partition_gate_stop_hours(gate_stops, quiet_window=eff_win)
    bootstrapped = (
        gates_used >= MIN_GATES_FOR_VIEW_PRICE
        and fleet_h is not None
        and math.isfinite(float(fleet_h))
        and float(fleet_h) > 0.0
    )
    if bootstrapped and fleet_h is not None:
        day_price = _clamp_view_price(float(fleet_h) * day_stop_h / eff_vpc)
        night_price = _clamp_view_price(float(fleet_h) * night_stop_h / eff_vpc)
        using_default = False
    else:
        day_price = DEFAULT_DAY_VIEW_PRICE_RES
        night_price = DEFAULT_NIGHT_VIEW_PRICE_RES
        using_default = True
    return {
        "views_per_check": round(eff_vpc, 1),
        "day_stop_hours": day_stop_h,
        "night_stop_hours": night_stop_h,
        "day_view_price_res": day_price,
        "night_view_price_res": night_price,
        "using_default_view_price": using_default,
        "quiet_bucket_window_utc": eff_win,
        "gate_stops": [dict(row) for row in gate_stops if isinstance(row, Mapping)],
    }


def _resolve_utc_minute(
    state_or_stats: object,
    *,
    hour_utc: int | None = None,
    now_ts: float | None = None,
) -> int:
    if hour_utc is not None and not isinstance(hour_utc, bool):
        return (int(hour_utc) % 24) * 60
    eff_ts = 0.0
    if now_ts is not None and not isinstance(now_ts, bool) and math.isfinite(float(now_ts)) and float(now_ts) > 0.0:
        eff_ts = float(now_ts)
    else:
        state_ts = coerce_finite_float(getattr(state_or_stats, "timestamp", 0.0), 0.0)
        if state_ts > 0.0:
            eff_ts = state_ts
        elif isinstance(state_or_stats, Mapping):
            map_ts = coerce_finite_float(state_or_stats.get("timestamp"), 0.0)
            if map_ts > 0.0:
                eff_ts = map_ts
    if eff_ts <= 0.0:
        eff_ts = time.time()
    utc_dt = dt.datetime.fromtimestamp(eff_ts, tz=dt.timezone.utc)
    return utc_dt.hour * 60 + utc_dt.minute


def _raw_page_cost_map(state_or_stats: object) -> Mapping[str, object]:
    if isinstance(state_or_stats, Mapping):
        inner = state_or_stats.get("page_cost_economics")
        if isinstance(inner, Mapping):
            return inner
        return state_or_stats
    rs = getattr(state_or_stats, "raid_stats", None)
    if isinstance(rs, Mapping):
        inner = rs.get("page_cost_economics")
        if isinstance(inner, Mapping):
            return inner
    return {}


def is_quiet_bucket_active(
    *,
    now_ts: float | None = None,
    hour_utc: int | None = None,
    cfg: object | None = None,
    quiet_hours_utc: str | None = None,
) -> bool:
    """Return True when hour/timestamp falls inside configured quiet hours (or `00:00-08:00Z` fallback)."""
    eff_win, _ = effective_quiet_window_utc(cfg, quiet_hours_utc)
    minute_utc = _resolve_utc_minute(None, hour_utc=hour_utc, now_ts=now_ts)
    return minute_in_quiet_window(minute_utc, eff_win)


def extract_view_price_economics(
    state_or_stats: object,
    *,
    cfg: object | None = None,
    quiet_hours_utc: str | None = None,
    hour_utc: int | None = None,
    now_ts: float | None = None,
) -> dict[str, object]:
    """Return normalized view-price metrics (re-partitioned against active quiet hours when gate stops exist)."""
    raw = _raw_page_cost_map(state_or_stats)
    eff_win, configured_win = effective_quiet_window_utc(cfg, quiet_hours_utc)
    stored_win = safe_normalize_quiet_hours_utc(raw.get("quiet_bucket_window_utc")) or DEFAULT_QUIET_HOURS_UTC
    gates_used = max(0, coerce_int(raw.get("gates_used", 0), 0))
    fh_raw = raw.get("fleet_res_per_run_hour")
    fleet_h = coerce_finite_float(fh_raw, -1.0) if fh_raw is not None else -1.0
    vpc_raw = raw.get("views_per_check")
    vpc = coerce_finite_float(vpc_raw, DEFAULT_VIEWS_PER_CHECK) if vpc_raw is not None else DEFAULT_VIEWS_PER_CHECK
    vpc = max(MIN_VIEWS_PER_CHECK, vpc) if vpc > 0.0 else DEFAULT_VIEWS_PER_CHECK

    raw_stops = raw.get("gate_stops")
    gate_stops = [row for row in raw_stops if isinstance(row, Mapping)] if isinstance(raw_stops, Sequence) else []
    if gate_stops:
        day_stop_h, night_stop_h, _aw_n, _qt_n = partition_gate_stop_hours(gate_stops, quiet_window=eff_win)
    else:
        ds_raw = raw.get("day_stop_hours")
        ns_raw = raw.get("night_stop_hours")
        day_stop_h = (
            coerce_finite_float(ds_raw, DEFAULT_AWAKE_STOP_HOURS)
            if ds_raw is not None and eff_win == stored_win
            else DEFAULT_AWAKE_STOP_HOURS
        )
        night_stop_h = (
            coerce_finite_float(ns_raw, DEFAULT_QUIET_STOP_HOURS)
            if ns_raw is not None and eff_win == stored_win
            else DEFAULT_QUIET_STOP_HOURS
        )
        if day_stop_h <= 0.0:
            day_stop_h = DEFAULT_AWAKE_STOP_HOURS
        if night_stop_h <= 0.0:
            night_stop_h = DEFAULT_QUIET_STOP_HOURS

    if gates_used >= MIN_GATES_FOR_VIEW_PRICE and fleet_h > 0.0:
        day_price = _clamp_view_price(fleet_h * day_stop_h / vpc)
        night_price = _clamp_view_price(fleet_h * night_stop_h / vpc)
        using_default = False
    else:
        dp_raw = raw.get("day_view_price_res")
        np_raw = raw.get("night_view_price_res")
        day_price = (
            _clamp_view_price(coerce_finite_float(dp_raw, float(DEFAULT_DAY_VIEW_PRICE_RES)))
            if dp_raw is not None and bool(raw.get("using_default_view_price", True)) is False
            else DEFAULT_DAY_VIEW_PRICE_RES
        )
        night_price = (
            _clamp_view_price(coerce_finite_float(np_raw, float(DEFAULT_NIGHT_VIEW_PRICE_RES)))
            if np_raw is not None and bool(raw.get("using_default_view_price", True)) is False
            else DEFAULT_NIGHT_VIEW_PRICE_RES
        )
        using_default = bool(raw.get("using_default_view_price", True))

    minute_utc = _resolve_utc_minute(state_or_stats, hour_utc=hour_utc, now_ts=now_ts)
    is_quiet = minute_in_quiet_window(minute_utc, eff_win)
    cur_price = night_price if is_quiet else day_price
    return {
        "gates_used": gates_used,
        "fleet_res_per_run_hour": round(fleet_h, 1) if fleet_h > 0.0 else None,
        "views_per_check": round(vpc, 1),
        "day_stop_hours": day_stop_h,
        "night_stop_hours": night_stop_h,
        "day_view_price_res": day_price,
        "night_view_price_res": night_price,
        "current_view_price_res": cur_price,
        "is_quiet_bucket": is_quiet,
        "quiet_bucket_window_utc": eff_win,
        "configured_quiet_hours_utc": configured_win,
        "using_default_view_price": using_default,
    }


def view_price_res_for_hour(
    state_or_stats: object,
    *,
    hour_utc: int | None = None,
    now_ts: float | None = None,
    cfg: object | None = None,
    quiet_hours_utc: str | None = None,
) -> int:
    """Return canonical galaxy-hit price in resources for `hour_utc` / `now_ts`, bounded `[1_500, 300_000]`."""
    econ = extract_view_price_economics(
        state_or_stats,
        cfg=cfg,
        quiet_hours_utc=quiet_hours_utc,
        hour_utc=hour_utc,
        now_ts=now_ts,
    )
    return int(coerce_int(econ.get("current_view_price_res", DEFAULT_DAY_VIEW_PRICE_RES), DEFAULT_DAY_VIEW_PRICE_RES))


def _resolve_state_speedup(state_or_stats: object) -> float | None:
    raw_sp = (
        state_or_stats.get("speedup_factor")
        if isinstance(state_or_stats, Mapping)
        else getattr(state_or_stats, "speedup_factor", None)
    )
    sp = coerce_finite_float(raw_sp, -1.0) if raw_sp is not None and not isinstance(raw_sp, bool) else -1.0
    return sp if sp > 0.0 else None


def enforcement_view_price_res(
    state_or_stats: object,
    *,
    cfg: object | None = None,
    now_ts: float | None = None,
    hour_utc: int | None = None,
) -> tuple[int, bool]:
    """Return `(view_price_res, is_quiet_active)` for live gating (cold unconfigured epochs default to awake)."""
    econ = extract_view_price_economics(state_or_stats, cfg=cfg, hour_utc=hour_utc, now_ts=now_ts)
    night_allowed = (not bool(econ["using_default_view_price"])) or bool(
        str(econ.get("configured_quiet_hours_utc") or "").strip()
    )
    is_quiet_active = bool(econ["is_quiet_bucket"]) and night_allowed
    if (
        state_or_stats is not None
        and is_quiet_active
        and bool(econ["using_default_view_price"])
        and econ.get("fleet_res_per_run_hour") is None
    ):
        sp = _resolve_state_speedup(state_or_stats)
        eff_sp = sp if sp is not None else 20.0
        cold_scale = max(0.05, min(1.0, eff_sp / 20.0))
        cold_night = int(round(max(MIN_VIEW_PRICE_RES, min(30_000.0, 20_000.0 * cold_scale))))
        return cold_night, True
    price = int(
        coerce_int(
            econ["night_view_price_res"] if is_quiet_active else econ["day_view_price_res"],
            DEFAULT_DAY_VIEW_PRICE_RES,
        )
    )
    return price, is_quiet_active


def resolve_recycle_view_price_gate(
    state_or_stats: object,
    cfg: object | None = None,
    *,
    now_ts: float | None = None,
    hour_utc: int | None = None,
) -> tuple[bool, int, bool]:
    """Return `(enabled, view_price_res, is_quiet_active)` for non-event RECYCLE 1-hit gating."""
    fallback_en = bool(read_cfg_value(cfg, "flight_page_cost_enabled", True))
    enabled = bool(read_cfg_value(cfg, "recycle_hit_price_enabled", fallback_en))
    price, is_quiet = enforcement_view_price_res(state_or_stats, cfg=cfg, hour_utc=hour_utc, now_ts=now_ts)
    return enabled, (price if enabled else 0), is_quiet


def should_reject_recycle_by_view_price(
    *,
    known_debris: int | float,
    exp_rubble: float | None = None,
    view_price_res: float,
    is_quiet_bucket: bool = False,
    is_event: bool = False,
    is_tutorial: bool = False,
    enabled: bool = True,
) -> bool:
    """Hold non-event RECYCLE when debris < `view_price_res(h)` or unmeasured during high-cost quiet hours."""
    if not enabled or is_event or is_tutorial or float(view_price_res) <= 0.0:
        return False
    known_val = coerce_finite_float(known_debris, 0.0)
    if known_val <= 0.0:
        return bool(is_quiet_bucket and float(view_price_res) >= UNMEASURED_DEBRIS_HIGH_COST_RES)
    eff_val = coerce_finite_float(exp_rubble, known_val) if exp_rubble is not None else known_val
    return eff_val < float(view_price_res) - 1e-6


def should_hold_yellow_raid_by_view_price(
    *,
    expected_loot: int | float,
    view_price_res: float,
    is_spacia: bool = False,
    status_color: str = "yellow",
    has_known_stock: bool = True,
    is_tutorial: bool = False,
    enabled: bool = True,
) -> bool:
    """Hold yellow player 1-hit ATTACK when `expected_loot < view_price_res(h)` (fresh Spacia = 0 hits)."""
    if not enabled or is_tutorial or is_spacia or not has_known_stock or float(view_price_res) <= 0.0:
        return False
    if str(status_color or "").strip().lower() != "yellow":
        return False
    return coerce_finite_float(expected_loot, 0.0) < float(view_price_res) - 1e-6


def should_reject_recycle_candidate(
    *,
    known_debris: int | float,
    exp_rubble: float,
    page_threshold: float,
    vp_price: int,
    vp_quiet: bool,
    vp_enabled: bool,
    is_event: bool = False,
    is_tutorial: bool = False,
) -> bool:
    """Return True if known debris fails either 7d page-cost floor or hourly view-price gate."""
    if not is_event and not is_tutorial and page_threshold > 0.0 and coerce_finite_float(known_debris, 0.0) > 0.0:
        if float(exp_rubble) < float(page_threshold) - 1e-6:
            return True
    return should_reject_recycle_by_view_price(
        known_debris=known_debris,
        exp_rubble=exp_rubble,
        view_price_res=vp_price,
        is_quiet_bucket=vp_quiet,
        is_event=is_event,
        is_tutorial=is_tutorial,
        enabled=vp_enabled,
    )


def should_hold_attack_candidate(
    *,
    expected_loot: int | float,
    page_threshold: float,
    view_price_res: int,
    is_spacia: bool = False,
    status_color: str = "yellow",
    has_known_stock: bool = True,
    is_tutorial: bool = False,
) -> float:
    """Return holding threshold (> 0) if `ATTACK` fails page-cost or yellow view-price gate, else `0.0`."""
    hold_v = 0.0
    if not is_tutorial and has_known_stock and page_threshold > 0.0:
        if float(expected_loot) < float(page_threshold) - 1e-6:
            hold_v = max(hold_v, float(page_threshold))
    if should_hold_yellow_raid_by_view_price(
        expected_loot=expected_loot,
        view_price_res=view_price_res,
        is_spacia=is_spacia,
        status_color=status_color,
        has_known_stock=has_known_stock,
        is_tutorial=is_tutorial,
    ):
        hold_v = max(hold_v, float(view_price_res))
    return hold_v


def should_skip_discovery_probe_by_view_price(
    *,
    expected_loot: int | float,
    view_price_res: float,
    spy_via_galaxy_bar: bool = False,
    is_tutorial: bool = False,
    enabled: bool = True,
) -> bool:
    """Gate 2-hit galaxy-bar discovery probes on `expected_loot >= 2 * view_price_res(h)`; 0-hit internalFleet passes."""
    if not enabled or is_tutorial or not spy_via_galaxy_bar or float(view_price_res) <= 0.0:
        return False
    return coerce_finite_float(expected_loot, 0.0) < (2.0 * float(view_price_res)) - 1e-6


def evaluate_sweep_view_price_cadence(
    state_or_stats: object,
    cfg: object | None = None,
    *,
    block_systems: int = DEFAULT_SWEEP_BLOCK_SYSTEMS,
    base_max_age_minutes: int = 4320,
    now_ts: float | None = None,
    hour_utc: int | None = None,
) -> dict[str, object]:
    """Compare `block_systems * view_price_res(h)` vs newly discovered sweep loot and scale cadence."""
    econ = extract_view_price_economics(state_or_stats, cfg=cfg, hour_utc=hour_utc, now_ts=now_ts)
    price = int(coerce_int(econ.get("current_view_price_res", DEFAULT_DAY_VIEW_PRICE_RES), DEFAULT_DAY_VIEW_PRICE_RES))
    n_sys = max(1, int(block_systems))
    block_cost = n_sys * price
    raw_fh = econ.get("fleet_res_per_run_hour")
    fleet_h = coerce_finite_float(raw_fh, 0.0) if raw_fh is not None else 0.0
    base_mins = max(5, min(10_080, int(base_max_age_minutes)))
    cycle_h = max(1.0, min(24.0, float(base_mins) / 60.0))
    if fleet_h > 0.0:
        hourly_new_loot = fleet_h * SWEEP_NEW_LOOT_SHARE
        expected_new_loot = hourly_new_loot * cycle_h
        has_economy = True
    else:
        sp = _resolve_state_speedup(state_or_stats)
        if sp is not None:
            expected_new_loot = min(
                DEFAULT_SWEEP_EXPECTED_NEW_LOOT_RES,
                max(50_000.0, DEFAULT_SWEEP_EXPECTED_NEW_LOOT_RES * (max(1.0, sp) / 20.0)),
            )
        else:
            expected_new_loot = DEFAULT_SWEEP_EXPECTED_NEW_LOOT_RES
        hourly_new_loot = expected_new_loot / 24.0
        has_economy = False

    max_affordable_cost = expected_new_loot * SWEEP_MAX_COST_TO_LOOT_RATIO
    hourly_budget = max(1.0, hourly_new_loot * SWEEP_MAX_COST_TO_LOOT_RATIO)
    payback_hours = float(block_cost) / hourly_budget
    scaled_minutes = max(base_mins, min(10_080, int(round(payback_hours * 60.0))))
    using_default = bool(econ.get("using_default_view_price", True))
    gate_active = (not using_default) or has_economy
    deferred = bool(gate_active and float(block_cost) > max_affordable_cost + 1e-6)
    return {
        "view_price_res": price,
        "block_systems": n_sys,
        "block_cost_res": block_cost,
        "expected_new_loot_res": round(expected_new_loot),
        "max_affordable_cost_res": round(max_affordable_cost),
        "scaled_max_age_minutes": scaled_minutes if gate_active else base_mins,
        "deferred": deferred,
        "is_quiet_bucket": bool(econ.get("is_quiet_bucket", False)),
    }


def should_defer_sweep_by_view_price(
    state_or_stats: object,
    cfg: object | None = None,
    *,
    block_systems: int = DEFAULT_SWEEP_BLOCK_SYSTEMS,
    base_max_age_minutes: int = 4320,
    now_ts: float | None = None,
    hour_utc: int | None = None,
) -> tuple[bool, str]:
    """Return `(True, reason)` when `block_systems * view_price_res(h)` exceeds newly discovered sweep value."""
    info = evaluate_sweep_view_price_cadence(
        state_or_stats,
        cfg=cfg,
        block_systems=block_systems,
        base_max_age_minutes=base_max_age_minutes,
        now_ts=now_ts,
        hour_utc=hour_utc,
    )
    if not bool(info["deferred"]):
        return False, ""
    price = coerce_int(info["view_price_res"], 0)
    cost = coerce_int(info["block_cost_res"], 0)
    budget = coerce_int(info["max_affordable_cost_res"], 0)
    n_sys = coerce_int(info["block_systems"], DEFAULT_SWEEP_BLOCK_SYSTEMS)
    return (
        True,
        f"Deferred automatic galaxy sweep by view_price ({n_sys} hits x {price:,} = {cost:,} > budget {budget:,} res).",
    )


__all__ = [
    "DEFAULT_AWAKE_STOP_HOURS",
    "DEFAULT_DAY_VIEW_PRICE_RES",
    "DEFAULT_NIGHT_VIEW_PRICE_RES",
    "DEFAULT_QUIET_HOURS_UTC",
    "DEFAULT_QUIET_STOP_HOURS",
    "DEFAULT_SWEEP_BLOCK_SYSTEMS",
    "DEFAULT_SWEEP_EXPECTED_NEW_LOOT_RES",
    "DEFAULT_VIEWS_PER_CHECK",
    "MAX_VIEW_PRICE_RES",
    "MIN_BUCKET_STOPS_FOR_VIEW_PRICE",
    "MIN_GATES_FOR_VIEW_PRICE",
    "MIN_VIEWS_PER_CHECK",
    "MIN_VIEW_PRICE_RES",
    "SWEEP_MAX_COST_TO_LOOT_RATIO",
    "SWEEP_NEW_LOOT_SHARE",
    "UNMEASURED_DEBRIS_HIGH_COST_RES",
    "compute_view_price_metrics",
    "effective_quiet_window_utc",
    "enforcement_view_price_res",
    "evaluate_sweep_view_price_cadence",
    "extract_view_price_economics",
    "is_quiet_bucket_active",
    "is_timestamp_in_quiet_window",
    "minute_in_quiet_window",
    "normalize_quiet_hours_utc",
    "parse_quiet_window_minutes",
    "partition_gate_stop_hours",
    "read_cfg_value",
    "resolve_recycle_view_price_gate",
    "safe_normalize_quiet_hours_utc",
    "should_defer_sweep_by_view_price",
    "should_hold_attack_candidate",
    "should_hold_yellow_raid_by_view_price",
    "should_reject_recycle_by_view_price",
    "should_reject_recycle_candidate",
    "should_skip_discovery_probe_by_view_price",
    "view_price_res_for_hour",
]
