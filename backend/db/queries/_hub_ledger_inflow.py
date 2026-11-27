"""Pure hub ship-inflow series builder, normalized ship-cost helpers, and dataclasses."""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
import re

from backend.core.catalog import SHIP_SLUG_BY_KEY, resolve_ship_slug, resolve_unit
from backend.db.repos._helpers import RESOURCE_KEYS, to_float, to_int

RES_KEYS: tuple[str, ...] = RESOURCE_KEYS
BOUNDARY_NEAREST_MAX_S: float = 900.0
BOUNDARY_SPAN_MAX_S: float = 1800.0
_DEFAULT_ESCAPE_RT_S: float = 14_400.0

_SLUG_TO_SHIP_KEY: dict[str, str] = {slug: key for key, slug in SHIP_SLUG_BY_KEY.items()}
_ORDERED_QTY_RE = re.compile(r"\bOrdered\s+([\d,]+)\s*x\b", re.IGNORECASE | re.ASCII)
_RT_TAG_RE = re.compile(r"\[RT:\s*(\d+(?:\.\d+)?)\s*s\]", re.IGNORECASE | re.ASCII)
_RT_TILDE_RE = re.compile(r"~([0-9.\s]*[hms][0-9.\shms]*)\s+RT\b", re.IGNORECASE | re.ASCII)
_DUR_PART_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([hms])", re.IGNORECASE | re.ASCII)


@dataclass(frozen=True)
class HubStockPoint:
    """Point-in-time on-planet resource stock observation for the hub."""

    ts: float
    stocks: dict[str, int]


@dataclass(frozen=True)
class HubShipOrderEvent:
    """Executed hub `BUILD_SHIP` order normalized to total batch spend."""

    ts: float
    spend: dict[str, int]
    starbase_count: int


@dataclass(frozen=True)
class HubCargoFlightEvent:
    """Executed hub escape/standing-save cargo interval `[launch_ts, return_ts)`."""

    launch_ts: float
    return_ts: float
    cargo: dict[str, int]


@dataclass(frozen=True)
class HubShipInflowHour:
    """Per-bucket realized hub stock, in-flight save cargo, ship spend, and net inflow."""

    bucket_start: float
    bucket_end: float
    complete: bool
    stock_start: dict[str, int]
    stock_end: dict[str, int]
    in_flight_cargo_start: dict[str, int]
    in_flight_cargo_end: dict[str, int]
    effective_stock_start: dict[str, int]
    effective_stock_end: dict[str, int]
    save_cargo_out: dict[str, int]
    save_cargo_in: dict[str, int]
    ship_spend: dict[str, int]
    starbases_spend: dict[str, int]
    starbases_ordered: int
    realized_net_for_ships: dict[str, int]
    realized_net_for_ships_per_hour: dict[str, float]


@dataclass(frozen=True)
class HubShipInflowSeries:
    """Hourly hub realized net-for-ships inflow series for an empire window."""

    hub_planet_id: int | None
    hub_coords: str
    since_ts: float
    until_ts: float
    bucket_seconds: int
    hours: tuple[HubShipInflowHour, ...]


def zero_res() -> dict[str, int]:
    """Return a zeroed 4-resource integer map."""
    return dict.fromkeys(RES_KEYS, 0)


def copy_res(src: Mapping[str, object] | None) -> dict[str, int]:
    """Copy a raw mapping into non-negative `int` resource buckets."""
    if not isinstance(src, Mapping):
        return zero_res()
    return {rk: max(0, to_int(src.get(rk, 0), 0)) for rk in RES_KEYS}


def resolve_ship_key(target_id: int | None, target_name: str | None) -> str:
    """Resolve a ship ID or display name to canonical `sK` key (`''` if unknown)."""
    if target_id is not None and f"s{int(target_id)}" in SHIP_SLUG_BY_KEY:
        return f"s{int(target_id)}"
    slug = resolve_ship_slug(str(target_name or ""))
    return _SLUG_TO_SHIP_KEY.get(slug, "") if slug else ""


def parse_ship_order_spend(
    target_id: int | None,
    target_name: str | None,
    target_level: int | None,
    message: str | None,
    details: Mapping[str, object],
) -> tuple[str, int, dict[str, int]]:
    """Return `(ship_key, quantity, total_spend)` fixing unit-cost `details_json['cost']`."""
    sk = resolve_ship_key(target_id, target_name)
    qty = to_int(details.get("quantity"), 0)
    if qty <= 0 and message and (m_ord := _ORDERED_QTY_RE.search(message)):
        qty = to_int(m_ord.group(1).replace(",", ""), 0)
    if qty <= 0:
        qty = max(1, to_int(target_level, 1))

    unit_cost = zero_res()
    if sk and (info := resolve_unit("ships", SHIP_SLUG_BY_KEY.get(sk, sk))):
        raw_bc = info.get("base_cost")
        if isinstance(raw_bc, Mapping):
            unit_cost = copy_res(raw_bc)

    raw_c = details.get("cost")
    det_cost = copy_res(raw_c if isinstance(raw_c, Mapping) else None)
    det_sum = sum(det_cost.values())
    unit_sum = sum(unit_cost.values())
    if det_sum > 0:
        if qty > 1 and (unit_sum == 0 or det_sum <= int(unit_sum * 1.05)):
            spend = {rk: det_cost[rk] * qty for rk in RES_KEYS}
        else:
            spend = det_cost
    else:
        spend = {rk: unit_cost[rk] * qty for rk in RES_KEYS}
    return sk, qty, spend


def _parse_duration_text_seconds(raw: str) -> float:
    total = 0.0
    matched = False
    for num_s, unit in _DUR_PART_RE.findall(raw):
        val = to_float(num_s, 0.0)
        if val <= 0.0:
            continue
        matched = True
        u = unit.lower()
        total += val * (3600.0 if u == "h" else (60.0 if u == "m" else 1.0))
    return total if matched and total > 0.0 else 0.0


def extract_inspection_map(details: Mapping[str, object]) -> Mapping[str, object]:
    """Return nested `details['inspection']` mapping when present, else `{}`."""
    insp = details.get("inspection")
    return insp if isinstance(insp, Mapping) else {}


def extract_escape_cargo(details: Mapping[str, object]) -> Mapping[str, object] | None:
    """Return `escape_cargo` dict from top-level `details_json` or nested `details_json['inspection']`."""
    esc = details.get("escape_cargo")
    if isinstance(esc, Mapping):
        return esc
    nested = extract_inspection_map(details).get("escape_cargo")
    return nested if isinstance(nested, Mapping) else None


def parse_escape_rt_seconds(details: Mapping[str, object], reason: str) -> float:
    """Extract round-trip duration in seconds from `details_json` (or nested `inspection`) or `reason` text."""
    explicit = parse_explicit_escape_rt_seconds(details, reason)
    return explicit if explicit is not None else _DEFAULT_ESCAPE_RT_S


def parse_explicit_escape_rt_seconds(details: Mapping[str, object], reason: str) -> float | None:
    """Extract explicit round-trip duration in seconds from `details_json` / `reason`, or ``None``."""
    rt_val = to_float(details.get("flight_seconds_round_trip"), 0.0)
    if rt_val <= 0.0:
        rt_val = to_float(extract_inspection_map(details).get("flight_seconds_round_trip"), 0.0)
    if rt_val > 0.0:
        return rt_val
    plan_raw = details.get("plan")
    plan_rsn = str(plan_raw.get("reason") or "") if isinstance(plan_raw, Mapping) else ""
    for txt in (reason, plan_rsn):
        if not txt:
            continue
        if m_tag := _RT_TAG_RE.search(txt):
            parsed = to_float(m_tag.group(1), 0.0)
            if parsed > 0.0:
                return parsed
        if m_tilde := _RT_TILDE_RE.search(txt):
            parsed = _parse_duration_text_seconds(m_tilde.group(1))
            if parsed > 0.0:
                return parsed
    return None


def eval_stock_boundary(
    points: Sequence[HubStockPoint], ts_list: Sequence[float], target: float
) -> tuple[dict[str, int], bool]:
    """Interpolate/clamp stock at `target` timestamp and report boundary completeness."""
    if not points:
        return zero_res(), False
    idx = bisect_left(ts_list, target)
    if idx < len(ts_list) and ts_list[idx] == target:
        return copy_res(points[idx].stocks), True
    if idx == 0:
        p0 = points[0]
        return copy_res(p0.stocks), (p0.ts - target) <= BOUNDARY_NEAREST_MAX_S
    if idx >= len(ts_list):
        p0 = points[-1]
        return copy_res(p0.stocks), (target - p0.ts) <= BOUNDARY_NEAREST_MAX_S
    left, right = points[idx - 1], points[idx]
    span = right.ts - left.ts
    if span <= 0.0:
        return copy_res(right.stocks), abs(target - right.ts) <= BOUNDARY_NEAREST_MAX_S
    alpha = (target - left.ts) / span
    interp = {
        rk: int(round(left.stocks.get(rk, 0) + alpha * (right.stocks.get(rk, 0) - left.stocks.get(rk, 0))))
        for rk in RES_KEYS
    }
    nearest = min(target - left.ts, right.ts - target)
    return interp, (nearest <= BOUNDARY_NEAREST_MAX_S and span <= BOUNDARY_SPAN_MAX_S)


def _cargo_in_flight_at(flights: Sequence[HubCargoFlightEvent], target_ts: float) -> dict[str, int]:
    acc = zero_res()
    for fl in flights:
        if fl.launch_ts <= target_ts < fl.return_ts:
            for rk in RES_KEYS:
                acc[rk] += max(0, int(fl.cargo.get(rk, 0)))
    return acc


def _build_single_inflow_hour(
    sorted_pts: Sequence[HubStockPoint],
    ts_list: Sequence[float],
    orders: Sequence[HubShipOrderEvent],
    flights: Sequence[HubCargoFlightEvent],
    cur: float,
    b_end: float,
) -> HubShipInflowHour:
    dur_h = max(1e-9, (b_end - cur) / 3600.0)
    st_s, ok_s = eval_stock_boundary(sorted_pts, ts_list, cur)
    st_e, ok_e = eval_stock_boundary(sorted_pts, ts_list, b_end)
    in_s = _cargo_in_flight_at(flights, cur)
    in_e = _cargo_in_flight_at(flights, b_end)
    eff_s = {rk: st_s[rk] + in_s[rk] for rk in RES_KEYS}
    eff_e = {rk: st_e[rk] + in_e[rk] for rk in RES_KEYS}

    c_out, c_in = zero_res(), zero_res()
    for fl in flights:
        if cur <= fl.launch_ts < b_end:
            for rk in RES_KEYS:
                c_out[rk] += max(0, int(fl.cargo.get(rk, 0)))
        if cur <= fl.return_ts < b_end:
            for rk in RES_KEYS:
                c_in[rk] += max(0, int(fl.cargo.get(rk, 0)))

    ship_sp, sb_sp, sb_cnt = zero_res(), zero_res(), 0
    for ord_ev in orders:
        if cur <= ord_ev.ts < b_end:
            for rk in RES_KEYS:
                val = max(0, int(ord_ev.spend.get(rk, 0)))
                ship_sp[rk] += val
                if ord_ev.starbase_count > 0:
                    sb_sp[rk] += val
            sb_cnt += max(0, int(ord_ev.starbase_count))

    realized = {rk: (eff_e[rk] - eff_s[rk]) + ship_sp[rk] for rk in RES_KEYS}
    realized_ph = {rk: round(realized[rk] / dur_h, 2) for rk in RES_KEYS}
    return HubShipInflowHour(
        bucket_start=cur,
        bucket_end=b_end,
        complete=bool(ok_s and ok_e),
        stock_start=st_s,
        stock_end=st_e,
        in_flight_cargo_start=in_s,
        in_flight_cargo_end=in_e,
        effective_stock_start=eff_s,
        effective_stock_end=eff_e,
        save_cargo_out=c_out,
        save_cargo_in=c_in,
        ship_spend=ship_sp,
        starbases_spend=sb_sp,
        starbases_ordered=sb_cnt,
        realized_net_for_ships=realized,
        realized_net_for_ships_per_hour=realized_ph,
    )


def build_hub_ship_inflow_hours(
    stock_points: Sequence[HubStockPoint],
    ship_orders: Sequence[HubShipOrderEvent],
    cargo_flights: Sequence[HubCargoFlightEvent],
    *,
    since_ts: float,
    until_ts: float,
    bucket_seconds: int = 3600,
) -> tuple[HubShipInflowHour, ...]:
    """Build fixed-width hourly hub realized net-for-ships inflow series from raw events."""
    eff_since = float(since_ts)
    eff_until = float(until_ts)
    eff_bsec = max(60, int(bucket_seconds))
    if not math.isfinite(eff_since) or not math.isfinite(eff_until) or eff_until <= eff_since or not stock_points:
        return ()

    dedup: dict[float, HubStockPoint] = {
        float(pt.ts): HubStockPoint(float(pt.ts), copy_res(pt.stocks)) for pt in stock_points
    }
    sorted_pts = [dedup[t] for t in sorted(dedup)]
    ts_list = [p.ts for p in sorted_pts]
    orders = sorted(ship_orders, key=lambda o: o.ts)
    flights = [
        fl for fl in cargo_flights if fl.return_ts > fl.launch_ts and any(fl.cargo.get(rk, 0) > 0 for rk in RES_KEYS)
    ]

    hours: list[HubShipInflowHour] = []
    cur = eff_since
    while cur < eff_until - 1.0:
        b_end = eff_until if (eff_until - (cur + eff_bsec)) < 1.0 else min(eff_until, cur + eff_bsec)
        hours.append(_build_single_inflow_hour(sorted_pts, ts_list, orders, flights, cur, b_end))
        cur = b_end
    return tuple(hours)


__all__ = [
    "BOUNDARY_NEAREST_MAX_S",
    "BOUNDARY_SPAN_MAX_S",
    "RES_KEYS",
    "HubCargoFlightEvent",
    "HubShipInflowHour",
    "HubShipInflowSeries",
    "HubShipOrderEvent",
    "HubStockPoint",
    "build_hub_ship_inflow_hours",
    "copy_res",
    "eval_stock_boundary",
    "extract_escape_cargo",
    "extract_inspection_map",
    "parse_escape_rt_seconds",
    "parse_explicit_escape_rt_seconds",
    "parse_ship_order_spend",
    "resolve_ship_key",
    "zero_res",
]
