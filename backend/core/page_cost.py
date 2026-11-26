"""Rolling 7-day gate/page economics and flight page-cost guard helpers (stdlib only)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import datetime as dt
import math
import statistics

from backend.core._view_price import (
    DEFAULT_AWAKE_STOP_HOURS,
    DEFAULT_DAY_VIEW_PRICE_RES,
    DEFAULT_NIGHT_VIEW_PRICE_RES,
    DEFAULT_QUIET_HOURS_UTC,
    DEFAULT_QUIET_STOP_HOURS,
    DEFAULT_SWEEP_BLOCK_SYSTEMS,
    DEFAULT_SWEEP_EXPECTED_NEW_LOOT_RES,
    DEFAULT_VIEWS_PER_CHECK,
    MAX_VIEW_PRICE_RES,
    MIN_BUCKET_STOPS_FOR_VIEW_PRICE,
    MIN_VIEW_PRICE_RES,
    MIN_VIEWS_PER_CHECK,
    SWEEP_MAX_COST_TO_LOOT_RATIO,
    SWEEP_NEW_LOOT_SHARE,
    UNMEASURED_DEBRIS_HIGH_COST_RES,
    compute_view_price_metrics,
    effective_quiet_window_utc,
    enforcement_view_price_res,
    evaluate_sweep_view_price_cadence,
    extract_view_price_economics,
    is_quiet_bucket_active,
    is_timestamp_in_quiet_window,
    minute_in_quiet_window,
    normalize_quiet_hours_utc,
    parse_quiet_window_minutes,
    partition_gate_stop_hours,
    resolve_recycle_view_price_gate,
    safe_normalize_quiet_hours_utc,
    should_defer_sweep_by_view_price,
    should_hold_attack_candidate,
    should_hold_yellow_raid_by_view_price,
    should_reject_recycle_by_view_price,
    should_reject_recycle_candidate,
    should_skip_discovery_probe_by_view_price,
    view_price_res_for_hour,
)
from backend.core.coercion import coerce_finite_float, coerce_int

DEFAULT_PAGE_PRICE_RES: float = 4_000.0
MIN_PAGE_PRICE_RES: float = 1_500.0
MAX_PAGE_PRICE_RES: float = 12_000.0
MIN_GATES_FOR_PAGE_PRICE: int = 3
MIN_FLIGHTS_FOR_EST_PAGES: int = 3
PAGE_COST_WINDOW_SECONDS: float = 7.0 * 86_400.0
STOP_GAP_SECONDS: float = 300.0
PAGE_CUT_1_STEPPER_COUNTED_TS: float = dt.datetime(2026, 11, 25, 6, 46, 47, tzinfo=dt.timezone.utc).timestamp()
PAGE_COST_TRACKED_KINDS: tuple[str, ...] = ("RECYCLE", "ATTACK", "TRANSPORT", "SPY")
PAGE_COST_GATED_KINDS: frozenset[str] = frozenset({"RECYCLE"})

# (ts, boot_id, {purpose: cumulative_pages})
PageSample = tuple[float, str, Mapping[str, float]]
# (ts, kind in {'gate_detected', 'gate_cleared'})
GateEventRow = tuple[float, str]
# (detected_ts, end_ts, is_cleared)
GateInterval = tuple[float, float, bool]
# (hour_bucket, stolen_total, recycled_total)
LootBucketRow = tuple[float, float, float]


def default_page_cost_economics() -> dict[str, object]:
    """Return empty/default rolling 7-day page-cost economics structure."""
    return {
        "window_days": 7,
        "gates_used": 0,
        "median_stop_hours": None,
        "pages_per_gate": None,
        "fleet_res_per_run_hour": None,
        "raw_page_price_res": None,
        "page_price_res": int(DEFAULT_PAGE_PRICE_RES),
        "using_default_price": True,
        "views_per_check": round(DEFAULT_VIEWS_PER_CHECK, 1),
        "day_stop_hours": DEFAULT_AWAKE_STOP_HOURS,
        "night_stop_hours": DEFAULT_QUIET_STOP_HOURS,
        "day_view_price_res": int(DEFAULT_DAY_VIEW_PRICE_RES),
        "night_view_price_res": int(DEFAULT_NIGHT_VIEW_PRICE_RES),
        "using_default_view_price": True,
        "quiet_bucket_window_utc": DEFAULT_QUIET_HOURS_UTC,
        "gate_stops": [],
        "est_pages": {kind: None for kind in PAGE_COST_TRACKED_KINDS},
        "sample_flights": {kind: 0 for kind in PAGE_COST_TRACKED_KINDS},
        "sample_pages": {kind: 0.0 for kind in PAGE_COST_TRACKED_KINDS},
    }


def _pages_by_purpose_in_window(
    samples: Sequence[PageSample],
    start: float,
    end: float,
) -> dict[str, float]:
    pages: dict[str, float] = {}
    prev: PageSample | None = None
    for cur in samples:
        if prev is not None and start <= cur[0] < end:
            base = prev[2] if prev[1] == cur[1] else {}
            for purpose, count in cur[2].items():
                gained = float(count) - float(base.get(purpose, 0.0))
                if gained > 0.0:
                    pages[purpose] = pages.get(purpose, 0.0) + gained
        prev = cur
    return pages


def _total_pages_with_stepper(
    samples: Sequence[PageSample],
    gscan_ts: Sequence[float],
    start: float,
    end: float,
) -> tuple[dict[str, float], float]:
    ledger = _pages_by_purpose_in_window(samples, start, end)
    uncounted_gscan = sum(1 for ts in gscan_ts if start <= ts < end and ts < PAGE_CUT_1_STEPPER_COUNTED_TS)
    ledger_galaxy = ledger.get("galaxy", 0.0) + ledger.get("scan_galaxy", 0.0) + ledger.get("galaxy_sweep", 0.0)
    stepper_added = max(0.0, float(uncounted_gscan) - ledger_galaxy)
    return ledger, sum(ledger.values()) + stepper_added


def _pair_gate_intervals(events: Sequence[GateEventRow], *, until: float) -> list[GateInterval]:
    intervals: list[GateInterval] = []
    open_det: float | None = None
    for ts, kind in events:
        if ts >= until:
            break
        if kind == "gate_detected" and open_det is None:
            open_det = float(ts)
        elif kind == "gate_cleared" and open_det is not None and ts >= open_det:
            intervals.append((open_det, float(ts), True))
            open_det = None
    if open_det is not None:
        intervals.append((open_det, until, False))
    return intervals


def _running_hours_in_window(series_ts: Sequence[float], start: float, end: float) -> float:
    seconds = 0.0
    for cur_ts, nxt_ts in zip(series_ts, series_ts[1:], strict=False):
        step = float(nxt_ts) - float(cur_ts)
        if start <= cur_ts < end and 0.0 < step <= STOP_GAP_SECONDS:
            seconds += step
    return seconds / 3600.0


def _overlap_loot_sum(loot: Sequence[LootBucketRow], start: float, end: float) -> float:
    total = 0.0
    for hb, stolen, recycled in loot:
        b_start, b_end = float(hb), float(hb) + 3600.0
        ov = min(end, b_end) - max(start, b_start)
        if ov > 0.0:
            total += (max(0.0, float(stolen)) + max(0.0, float(recycled))) * (ov / 3600.0)
    return total


def _galaxy_views_in_span(
    samples: Sequence[PageSample],
    gscan_ts: Sequence[float],
    start: float,
    end: float,
) -> float:
    ledger = _pages_by_purpose_in_window(samples, start, end)
    ledger_galaxy = ledger.get("galaxy", 0.0) + ledger.get("scan_galaxy", 0.0) + ledger.get("galaxy_sweep", 0.0)
    gscan_cnt = float(sum(1 for ts in gscan_ts if start <= ts <= end))
    return max(ledger_galaxy, gscan_cnt)


def _collect_resolved_gate_stops(
    intervals: Sequence[GateInterval],
    *,
    eff_start: float,
    until: float,
) -> tuple[list[float], list[dict[str, object]]]:
    durations_h: list[float] = []
    stops: list[dict[str, object]] = []
    for t_det, t_end, is_clr in intervals:
        if is_clr and eff_start <= t_det < until and t_end > t_det:
            stop_h = max(0.0, t_end - t_det) / 3600.0
            durations_h.append(stop_h)
            det_dt = dt.datetime.fromtimestamp(float(t_det), tz=dt.timezone.utc)
            stops.append(
                {
                    "det_ts": round(float(t_det), 1),
                    "hour_utc": det_dt.hour,
                    "minute_utc": det_dt.hour * 60 + det_dt.minute,
                    "stop_hours": round(stop_h, 4),
                }
            )
    return durations_h, stops


def _collect_inter_gate_spans(
    intervals: Sequence[GateInterval],
    page_samples: Sequence[PageSample],
    gscan_ts: Sequence[float],
    gate_galaxy_views: Mapping[float, int] | None,
    *,
    eff_start: float,
    until: float,
) -> tuple[list[float], list[float]]:
    span_pages: list[float] = []
    span_galaxy_views: list[float] = []
    seen_det_ts: set[float] = set()
    gviews_map = gate_galaxy_views or {}
    for prev_iv, cur_iv in zip(intervals, intervals[1:], strict=False):
        if prev_iv[2] and prev_iv[1] >= eff_start and eff_start <= cur_iv[0] < until and cur_iv[0] > prev_iv[1]:
            _, sp_tot = _total_pages_with_stepper(page_samples, gscan_ts, prev_iv[1], cur_iv[0])
            if sp_tot > 0.0:
                span_pages.append(sp_tot)
            explicit_gv = coerce_int(gviews_map.get(cur_iv[0]), 0)
            gv_span = (
                float(explicit_gv)
                if explicit_gv > 0
                else _galaxy_views_in_span(page_samples, gscan_ts, prev_iv[1], cur_iv[0])
            )
            if gv_span > 0.0:
                span_galaxy_views.append(gv_span)
                seen_det_ts.add(cur_iv[0])
    for t_det, _t_end, is_clr in intervals:
        if is_clr and eff_start <= t_det < until and t_det not in seen_det_ts:
            explicit_gv = coerce_int(gviews_map.get(t_det), 0)
            if explicit_gv > 0:
                span_galaxy_views.append(float(explicit_gv))
    return span_pages, span_galaxy_views


def _compute_kind_page_estimates(
    action_counts_by_kind: Mapping[str, int],
    ledger_by_purpose: Mapping[str, float],
) -> tuple[dict[str, float | None], dict[str, int], dict[str, float]]:
    est_pages: dict[str, float | None] = {}
    sample_flights: dict[str, int] = {}
    sample_pages: dict[str, float] = {}
    for kind in PAGE_COST_TRACKED_KINDS:
        flights_n = max(0, coerce_int(action_counts_by_kind.get(kind, 0), 0))
        pages_n = max(0.0, float(ledger_by_purpose.get(kind.lower(), 0.0)))
        sample_flights[kind] = flights_n
        sample_pages[kind] = round(pages_n, 1)
        est_pages[kind] = (
            round(pages_n / flights_n, 2) if (flights_n >= MIN_FLIGHTS_FOR_EST_PAGES and pages_n > 0.0) else None
        )
    return est_pages, sample_flights, sample_pages


def compute_page_cost_economics(
    page_samples: Sequence[PageSample],
    gscan_ts: Sequence[float],
    gate_events: Sequence[GateEventRow],
    series_ts: Sequence[float],
    loot: Sequence[LootBucketRow],
    action_counts_by_kind: Mapping[str, int],
    *,
    now_ts: float,
    quiet_hours_utc: str = "",
    gate_galaxy_views: Mapping[float, int] | None = None,
) -> dict[str, object]:
    """Compute rolling 7-day gate page price, UTC day/night view prices, and pages per flight."""
    out = default_page_cost_economics()
    until = float(now_ts)
    win_start = until - PAGE_COST_WINDOW_SECONDS
    valid_sample_ts = [s[0] for s in page_samples if win_start <= s[0] < until]
    if not valid_sample_ts:
        return out
    eff_start = valid_sample_ts[0]
    if eff_start >= until:
        return out

    ledger_by_purpose, pages_total = _total_pages_with_stepper(page_samples, gscan_ts, eff_start, until)
    running_h = _running_hours_in_window(series_ts, eff_start, until)
    fleet_res_total = _overlap_loot_sum(loot, eff_start, until)
    fleet_h = (fleet_res_total / running_h) if running_h > 0.0 else None

    intervals = _pair_gate_intervals(gate_events, until=until)
    gate_durations_h, gate_stops = _collect_resolved_gate_stops(intervals, eff_start=eff_start, until=until)
    gates_used = len(gate_durations_h)
    med_stop_h = float(statistics.median(gate_durations_h)) if gate_durations_h else None

    span_pages, span_galaxy_views = _collect_inter_gate_spans(
        intervals, page_samples, gscan_ts, gate_galaxy_views, eff_start=eff_start, until=until
    )
    views_per_check = (
        max(MIN_VIEWS_PER_CHECK, float(statistics.median(span_galaxy_views)))
        if (gates_used >= MIN_GATES_FOR_PAGE_PRICE and len(span_galaxy_views) >= 2)
        else DEFAULT_VIEWS_PER_CHECK
    )
    view_metrics = compute_view_price_metrics(
        gate_stops, views_per_check, fleet_h, gates_used, quiet_window=quiet_hours_utc
    )

    span_ppg = (sum(span_pages) / len(span_pages)) if span_pages else None
    win_ppg = (pages_total / gates_used) if (gates_used > 0 and pages_total > 0.0) else None
    ref_ppg = span_ppg if (span_ppg is not None and span_ppg > 0.0) else win_ppg

    raw_price: float | None = None
    if (
        gates_used >= MIN_GATES_FOR_PAGE_PRICE
        and fleet_h is not None
        and fleet_h > 0.0
        and med_stop_h is not None
        and med_stop_h > 0.0
        and ref_ppg is not None
        and ref_ppg > 0.0
    ):
        cand_price = fleet_h * med_stop_h / ref_ppg
        if math.isfinite(cand_price) and cand_price > 0.0:
            raw_price = cand_price

    eff_price = (
        max(MIN_PAGE_PRICE_RES, min(MAX_PAGE_PRICE_RES, raw_price)) if raw_price is not None else DEFAULT_PAGE_PRICE_RES
    )
    using_default = raw_price is None
    est_pages, sample_flights, sample_pages = _compute_kind_page_estimates(action_counts_by_kind, ledger_by_purpose)

    out.update(
        {
            "gates_used": gates_used,
            "median_stop_hours": round(med_stop_h, 2) if med_stop_h is not None else None,
            "pages_per_gate": round(ref_ppg, 1) if ref_ppg is not None else None,
            "fleet_res_per_run_hour": round(fleet_h, 1) if fleet_h is not None else None,
            "raw_page_price_res": round(raw_price, 1) if raw_price is not None else None,
            "page_price_res": int(round(eff_price)),
            "using_default_price": using_default,
            **view_metrics,
            "est_pages": est_pages,
            "sample_flights": sample_flights,
            "sample_pages": sample_pages,
        }
    )
    return out


def extract_page_cost_economics(state_or_stats: object) -> dict[str, object]:
    """Normalize `page_cost_economics` mapping from `GameState` or `raid_stats` dict."""
    rs_obj = getattr(state_or_stats, "raid_stats", state_or_stats)
    rs = rs_obj if isinstance(rs_obj, Mapping) else {}
    raw = rs.get("page_cost_economics")
    base = default_page_cost_economics()
    if not isinstance(raw, Mapping):
        return base
    gates_used = max(0, coerce_int(raw.get("gates_used", 0), 0))
    med_raw = raw.get("median_stop_hours")
    med_h = coerce_finite_float(med_raw, -1.0) if med_raw is not None else -1.0
    ppg_raw = raw.get("pages_per_gate")
    ppg = coerce_finite_float(ppg_raw, -1.0) if ppg_raw is not None else -1.0
    fh_raw = raw.get("fleet_res_per_run_hour")
    fh = coerce_finite_float(fh_raw, -1.0) if fh_raw is not None else -1.0
    rp_raw = raw.get("raw_page_price_res")
    raw_p = coerce_finite_float(rp_raw, -1.0) if rp_raw is not None else -1.0
    price = coerce_finite_float(raw.get("page_price_res"), DEFAULT_PAGE_PRICE_RES)
    if price <= 0.0:
        price = DEFAULT_PAGE_PRICE_RES
    price = max(MIN_PAGE_PRICE_RES, min(MAX_PAGE_PRICE_RES, price))
    using_default = bool(raw.get("using_default_price", gates_used < MIN_GATES_FOR_PAGE_PRICE or raw_p <= 0.0))

    raw_est = raw.get("est_pages")
    est_map: dict[str, float | None] = {}
    for kind in PAGE_COST_TRACKED_KINDS:
        v = raw_est.get(kind) if isinstance(raw_est, Mapping) else None
        fv = coerce_finite_float(v, -1.0) if v is not None else -1.0
        est_map[kind] = round(fv, 2) if fv > 0.0 else None

    sf_raw = raw.get("sample_flights")
    sp_raw = raw.get("sample_pages")
    vp = extract_view_price_economics(raw)
    raw_stops = raw.get("gate_stops")
    gate_stops = [dict(row) for row in raw_stops if isinstance(row, Mapping)] if isinstance(raw_stops, Sequence) else []
    return {
        "window_days": max(1, coerce_int(raw.get("window_days", 7), 7)),
        "gates_used": gates_used,
        "median_stop_hours": round(med_h, 2) if med_h >= 0.0 else None,
        "pages_per_gate": round(ppg, 1) if ppg > 0.0 else None,
        "fleet_res_per_run_hour": round(fh, 1) if fh >= 0.0 else None,
        "raw_page_price_res": round(raw_p, 1) if raw_p > 0.0 else None,
        "page_price_res": int(round(price)),
        "using_default_price": using_default,
        "views_per_check": vp["views_per_check"],
        "day_stop_hours": vp["day_stop_hours"],
        "night_stop_hours": vp["night_stop_hours"],
        "day_view_price_res": vp["day_view_price_res"],
        "night_view_price_res": vp["night_view_price_res"],
        "using_default_view_price": vp["using_default_view_price"],
        "quiet_bucket_window_utc": vp["quiet_bucket_window_utc"],
        "gate_stops": gate_stops,
        "est_pages": est_map,
        "sample_flights": dict(sf_raw) if isinstance(sf_raw, Mapping) else base["sample_flights"],
        "sample_pages": dict(sp_raw) if isinstance(sp_raw, Mapping) else base["sample_pages"],
    }


def _extract_kind_page_cost_params(
    state_or_stats: object,
    cfg: object | None,
    mission_kind: str,
    *,
    resource_weights: Mapping[str, float] | None = None,
) -> tuple[bool, float, float | None, float]:
    """Return `(enabled, page_price_res, est_pages_kind, threshold_res)` for `mission_kind`."""
    from backend.core._view_price_weighted import view_price_weight_scale

    enabled = bool(getattr(cfg, "flight_page_cost_enabled", True)) if cfg is not None else True
    econ = extract_page_cost_economics(state_or_stats)
    raw_price = float(coerce_finite_float(econ.get("page_price_res"), DEFAULT_PAGE_PRICE_RES))
    scale = view_price_weight_scale(state_or_stats, resource_weights) if resource_weights is not None else 1.0
    price = round(raw_price * scale, 2) if abs(scale - 1.0) > 1e-9 else raw_price
    est_raw = econ.get("est_pages")
    est_kind_raw = est_raw.get(mission_kind) if isinstance(est_raw, Mapping) else None
    est_kind = coerce_finite_float(est_kind_raw, 0.0) if est_kind_raw is not None else 0.0
    est_val: float | None = round(est_kind, 2) if est_kind > 0.0 else None
    threshold = round(price * est_val, 2) if (enabled and est_val is not None) else 0.0
    return enabled, price, est_val, threshold


def extract_recycle_page_cost_params(
    state_or_stats: object,
    cfg: object | None = None,
    *,
    resource_weights: Mapping[str, float] | None = None,
) -> tuple[bool, float, float | None, float]:
    """Return `(enabled, page_price_res, est_pages_recycle, threshold_res)` for `RECYCLE` filtering."""
    return _extract_kind_page_cost_params(state_or_stats, cfg, "RECYCLE", resource_weights=resource_weights)


def extract_attack_page_cost_params(
    state_or_stats: object,
    cfg: object | None = None,
    *,
    resource_weights: Mapping[str, float] | None = None,
) -> tuple[bool, float, float | None, float]:
    """Return `(enabled, page_price_res, est_pages_attack, threshold_res)` for `ATTACK` page-price holds."""
    return _extract_kind_page_cost_params(state_or_stats, cfg, "ATTACK", resource_weights=resource_weights)


def should_reject_recycle_by_page_cost(
    *,
    known_debris: int,
    exp_rubble: int,
    threshold_res: float,
    is_event: bool = False,
    is_tutorial: bool = False,
) -> bool:
    """Return True when a non-event, known-amount `RECYCLE` haul is worth less than its page cost."""
    if threshold_res <= 0.0 or is_event or is_tutorial or known_debris <= 0:
        return False
    return float(exp_rubble) < float(threshold_res) - 1e-6


def _weighted_loot_scalar(
    expected_loot: int | float,
    *,
    loot_resources: object = None,
    resource_weights: Mapping[str, float] | None = None,
) -> float:
    if resource_weights is None or loot_resources is None:
        return float(expected_loot)
    keys = ("pig_iron", "metal", "kryptonite", "spice")
    total = 0.0
    for key in keys:
        raw_w = resource_weights.get(key, 0.0)
        w = float(raw_w) if isinstance(raw_w, (int, float)) and not isinstance(raw_w, bool) else 0.0
        if not math.isfinite(w) or w <= 0.0:
            continue
        raw_amt = loot_resources.get(key, 0) if isinstance(loot_resources, Mapping) else getattr(loot_resources, key, 0)
        amt = max(0, coerce_int(raw_amt, 0))
        if amt > 0:
            total += float(min(amt, 10**300)) * w
    return total


def should_hold_attack_by_page_cost(
    *,
    expected_loot: int | float,
    threshold_res: float,
    has_known_stock: bool = True,
    is_tutorial: bool = False,
    loot_resources: object = None,
    resource_weights: Mapping[str, float] | None = None,
) -> bool:
    """Return True when a scouted `ATTACK` expects less loot than `est_pages['ATTACK'] * page_price_res`."""
    if threshold_res <= 0.0 or is_tutorial or not has_known_stock:
        return False
    loot_val = _weighted_loot_scalar(expected_loot, loot_resources=loot_resources, resource_weights=resource_weights)
    return loot_val < float(threshold_res) - 1e-6


__all__ = [
    "DEFAULT_AWAKE_STOP_HOURS",
    "DEFAULT_DAY_VIEW_PRICE_RES",
    "DEFAULT_NIGHT_VIEW_PRICE_RES",
    "DEFAULT_PAGE_PRICE_RES",
    "DEFAULT_QUIET_HOURS_UTC",
    "DEFAULT_QUIET_STOP_HOURS",
    "DEFAULT_SWEEP_BLOCK_SYSTEMS",
    "DEFAULT_SWEEP_EXPECTED_NEW_LOOT_RES",
    "DEFAULT_VIEWS_PER_CHECK",
    "MAX_PAGE_PRICE_RES",
    "MAX_VIEW_PRICE_RES",
    "MIN_BUCKET_STOPS_FOR_VIEW_PRICE",
    "MIN_FLIGHTS_FOR_EST_PAGES",
    "MIN_GATES_FOR_PAGE_PRICE",
    "MIN_PAGE_PRICE_RES",
    "MIN_VIEWS_PER_CHECK",
    "MIN_VIEW_PRICE_RES",
    "PAGE_COST_GATED_KINDS",
    "PAGE_COST_TRACKED_KINDS",
    "PAGE_COST_WINDOW_SECONDS",
    "SWEEP_MAX_COST_TO_LOOT_RATIO",
    "SWEEP_NEW_LOOT_SHARE",
    "UNMEASURED_DEBRIS_HIGH_COST_RES",
    "compute_page_cost_economics",
    "compute_view_price_metrics",
    "default_page_cost_economics",
    "effective_quiet_window_utc",
    "enforcement_view_price_res",
    "evaluate_sweep_view_price_cadence",
    "extract_attack_page_cost_params",
    "extract_page_cost_economics",
    "extract_recycle_page_cost_params",
    "extract_view_price_economics",
    "is_quiet_bucket_active",
    "is_timestamp_in_quiet_window",
    "minute_in_quiet_window",
    "normalize_quiet_hours_utc",
    "parse_quiet_window_minutes",
    "partition_gate_stop_hours",
    "resolve_recycle_view_price_gate",
    "safe_normalize_quiet_hours_utc",
    "should_defer_sweep_by_view_price",
    "should_hold_attack_by_page_cost",
    "should_hold_attack_candidate",
    "should_hold_yellow_raid_by_view_price",
    "should_reject_recycle_by_page_cost",
    "should_reject_recycle_by_view_price",
    "should_reject_recycle_candidate",
    "should_skip_discovery_probe_by_view_price",
    "view_price_res_for_hour",
]
