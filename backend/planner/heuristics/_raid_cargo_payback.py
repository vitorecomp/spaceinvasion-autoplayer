"""12h marginal shortfall payback evaluation for Transmitter (`s3`) cargo expansion."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math

from backend.combat.cargo import fleet_cargo_capacity
from backend.combat.flight import estimate_fleet_flight_seconds
from backend.core.config import StrategyConfig
from backend.core.model import GameState, normalize_planet_type
from backend.planner.heuristics._common import _safe_strategy_float, _safe_strategy_int
from backend.planner.heuristics._raid_cargo_helpers import (
    _eligible_raid_target_entries,
    _safe_fraction_float,
    _won_raid_loot_24h,
)

MARGINAL_PAYBACK_HOURS: float = 12.0
_DAY_HOURS: float = 24.0
_HULL_FILL_NUM: int = 98
_HULL_FILL_DEN: int = 100
_DEFAULT_COLD_RT_H: float = 4.0
_MAX_SAFE_FLOAT: float = 1e300
_RES_KEYS: tuple[str, ...] = ("pig_iron", "metal", "kryptonite", "spice")


def _safe_int_float(value: int) -> float:
    if value == 0:
        return 0.0
    try:
        out = float(value)
    except OverflowError:
        return _MAX_SAFE_FLOAT if value > 0 else -_MAX_SAFE_FLOAT
    return out if math.isfinite(out) else (_MAX_SAFE_FLOAT if value > 0 else -_MAX_SAFE_FLOAT)


def _safe_rate(num: int, den_hours: float) -> float:
    if num <= 0 or den_hours <= 0.0 or not math.isfinite(den_hours):
        return 0.0
    raw = _safe_int_float(num) / den_hours
    return raw if (math.isfinite(raw) and raw >= 0.0) else _MAX_SAFE_FLOAT


@dataclass(frozen=True)
class ShortfallTrip:
    """Single 24h hull-limited raid shortfall event or cold-start target excess."""

    shortfall: int
    rt_hours: float


def _parse_int_map(raw: object) -> dict[str, int]:
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, int] = {}
    for k, v in raw.items():
        val = _safe_strategy_int(v, 0)
        if val > 0:
            out[str(k)] = val
    return out


def _extract_row_won_total(row: Mapping[str, object]) -> int | None:
    if "won_total" in row:
        return max(0, _safe_strategy_int(row.get("won_total"), 0))
    won_loot = row.get("won_loot")
    if isinstance(won_loot, Mapping):
        return sum(max(0, _safe_strategy_int(won_loot.get(k), 0)) for k in _RES_KEYS)
    if "won_loot" in row:
        return max(0, _safe_strategy_int(row.get("won_loot"), 0))
    return None


def _shortfall_trip_from_row(
    row: Mapping[str, object],
    *,
    ref_now: float,
    miner_spec: int,
    plunder_pct: int,
) -> ShortfallTrip | None:
    ts = _safe_strategy_float(row.get("ts"), 0.0)
    if ts > 0.0 and (ts < ref_now - 86_400.0 or ts > ref_now + 60.0):
        return None
    rt_hours = _safe_strategy_float(row.get("rt_hours"), 0.0)
    if rt_hours <= 0.0:
        rt_hours = _safe_strategy_float(row.get("rt_s"), 0.0) / 3600.0
    if rt_hours <= 0.0 or not math.isfinite(rt_hours):
        return None

    ships = _parse_int_map(row.get("ships"))
    if ships:
        cargo_sent = fleet_cargo_capacity(ships, miner_spec_level=miner_spec)
    else:
        cargo_sent = max(0, _safe_strategy_int(row.get("cargo_sent"), 0))

    stock_raw = row.get("remaining_stock")
    if isinstance(stock_raw, Mapping):
        lootable_share = sum((max(0, _safe_strategy_int(stock_raw.get(k), 0)) * plunder_pct) // 100 for k in _RES_KEYS)
        shortfall = max(0, lootable_share - cargo_sent)
    elif "lootable_share" in row:
        lootable_share = max(0, _safe_strategy_int(row.get("lootable_share"), 0))
        shortfall = max(0, lootable_share - cargo_sent)
    else:
        shortfall = max(0, _safe_strategy_int(row.get("shortfall"), 0))

    if shortfall <= 0:
        return None
    won_total = _extract_row_won_total(row)
    if won_total is not None and cargo_sent > 0 and (won_total * _HULL_FILL_DEN) < (_HULL_FILL_NUM * cargo_sent):
        return None
    return ShortfallTrip(shortfall=shortfall, rt_hours=rt_hours)


def _cold_start_trips(
    state: GameState,
    cfg: StrategyConfig,
    *,
    ref_now: float,
    cargo_have: int,
) -> list[ShortfallTrip]:
    entries = _eligible_raid_target_entries(state, cfg, now_ts=ref_now)
    if not entries:
        return []
    origins = [p for p in (getattr(state, "planets", ()) or ()) if normalize_planet_type(p) != "raid" and p.coords]
    scored: list[tuple[float, int, float]] = []
    for norm_c, lootable in entries:
        if lootable <= 0:
            continue
        if origins:
            rt_s = min(
                estimate_fleet_flight_seconds(p.coords, norm_c, {"s3": 1}, researches=state.researches, round_trip=True)
                for p in origins
            )
            rt_h = max(0.05, float(rt_s) / 3600.0)
        else:
            rt_h = _DEFAULT_COLD_RT_H
        scored.append((_safe_rate(lootable, rt_h), lootable, rt_h))
    scored.sort(key=lambda item: (-item[0], item[2], -item[1]))

    rem_cargo = max(0, cargo_have)
    trips: list[ShortfallTrip] = []
    for _rate, lootable, rt_h in scored:
        if rem_cargo >= lootable:
            rem_cargo -= lootable
            continue
        trips.append(ShortfallTrip(shortfall=lootable - rem_cargo, rt_hours=rt_h))
        rem_cargo = 0
    return trips


def extract_shortfall_trips(
    state: GameState,
    cfg: StrategyConfig,
    *,
    ref_now: float,
    cargo_have: int,
    miner_spec: int,
    plunder_pct: int,
) -> tuple[list[ShortfallTrip], bool]:
    """Extract 24h hull-limited shortfall events from `raid_stats`, or cold-start target excess."""
    rs = getattr(state, "raid_stats", None)
    raw_sf = rs.get("raid_shortfalls") if isinstance(rs, Mapping) else None
    has_history, _won_24h = _won_raid_loot_24h(state, ref_now)

    if isinstance(raw_sf, Sequence) and not isinstance(raw_sf, (str, bytes)):
        trips: list[ShortfallTrip] = []
        for row in raw_sf:
            if not isinstance(row, Mapping):
                continue
            trip = _shortfall_trip_from_row(row, ref_now=ref_now, miner_spec=miner_spec, plunder_pct=plunder_pct)
            if trip is not None:
                trips.append(trip)
        if trips or has_history:
            return trips, True
        return _cold_start_trips(state, cfg, ref_now=ref_now, cargo_have=cargo_have), False

    if has_history:
        return [], True
    return _cold_start_trips(state, cfg, ref_now=ref_now, cargo_have=cargo_have), False


def _legacy_fallback_target(
    state: GameState,
    *,
    ref_now: float,
    lootable_now: int,
    cargo_have: int,
    per_s3_cargo: int,
    unit_cost_mk: int,
    s3_queued: int,
    headroom: int,
    payback_horizon_h: float,
) -> tuple[int, int, float, float | None]:
    has_history, won_loot_24h = _won_raid_loot_24h(state, ref_now)
    if not has_history or cargo_have <= 0 or won_loot_24h <= 0:
        return 0, 0, 0.0, None
    loot_per_cargo_h = _safe_fraction_float(won_loot_24h, 24 * cargo_have)
    hull_rph = loot_per_cargo_h * _safe_int_float(per_s3_cargo)
    if not math.isfinite(hull_rph):
        hull_rph = _MAX_SAFE_FLOAT
    if hull_rph <= 0.0:
        return 0, 0, 0.0, None
    payback_h = (_safe_int_float(unit_cost_mk) / hull_rph) if unit_cost_mk > 0 else 0.0
    if not math.isfinite(payback_h):
        payback_h = _MAX_SAFE_FLOAT
    if payback_h > payback_horizon_h or lootable_now <= cargo_have:
        return 0, 0, loot_per_cargo_h, payback_h
    needed = min(headroom, ((lootable_now - cargo_have) + per_s3_cargo - 1) // per_s3_cargo)
    additional = max(0, needed - max(0, s3_queued))
    return needed, additional, loot_per_cargo_h, payback_h


def _score_marginal_runs(
    runs: Sequence[tuple[float, float, int]],
    *,
    headroom: int,
    queued_s3: int,
    min_rate_per_h: float,
) -> tuple[int, float]:
    settled_extra = 0
    next_rph = 0.0
    run_idx = 0
    run_used = 0
    slot_acc = 0.0
    k = 1

    while k <= headroom:
        if run_idx >= len(runs):
            break
        rate_s, rt_h, count = runs[run_idx]
        rem_cnt = count - run_used
        if rem_cnt <= 0:
            run_idx += 1
            run_used = 0
            continue
        u0 = _DAY_HOURS * float(k - 1)
        u1 = _DAY_HOURS * float(k)

        if k > queued_s3 + 1 and slot_acc >= u0 - 1e-12:
            avail_h = _safe_int_float(rem_cnt) * rt_h
            if not math.isfinite(avail_h):
                avail_h = _MAX_SAFE_FLOAT
            end_h = slot_acc + avail_h
            whole_days = min(headroom - k + 1, int(max(0.0, end_h - u0) // _DAY_HOURS))
            if whole_days >= 2:
                if rate_s > 0.0 and rate_s + 1e-9 >= min_rate_per_h:
                    settled_extra = k + whole_days - 1
                    target_u = u0 + float(whole_days) * _DAY_HOURS
                    used_items = min(rem_cnt, max(0, int((target_u - slot_acc) // rt_h)))
                    slot_acc += float(used_items) * rt_h
                    run_used += used_items
                    if run_used >= count:
                        run_idx += 1
                        run_used = 0
                    k += whole_days
                    continue
                break

        gain_k = 0.0
        while run_idx < len(runs) and slot_acc < u1:
            rate_s, rt_h, count = runs[run_idx]
            rem_cnt = count - run_used
            if rem_cnt <= 0:
                run_idx += 1
                run_used = 0
                continue
            if slot_acc < u0:
                s_end = slot_acc + rt_h
                ov = min(s_end, u1) - max(slot_acc, u0)
                if ov > 0.0:
                    gain_k += rate_s * ov
                if s_end <= u1 + 1e-12:
                    slot_acc = s_end
                    run_used += 1
                    if run_used >= count:
                        run_idx += 1
                        run_used = 0
                else:
                    break
            else:
                fit = min(rem_cnt, max(0, int((u1 + 1e-12 - slot_acc) // rt_h)))
                if fit > 0:
                    gain_k += rate_s * (rt_h * float(fit))
                    slot_acc += rt_h * float(fit)
                    run_used += fit
                    if run_used >= count:
                        run_idx += 1
                        run_used = 0
                else:
                    ov = max(0.0, u1 - slot_acc)
                    if ov > 0.0:
                        gain_k += rate_s * ov
                    break

        rph_k = (gain_k / _DAY_HOURS) if math.isfinite(gain_k) else _MAX_SAFE_FLOAT
        if k == queued_s3 + 1:
            next_rph = rph_k
        if rph_k > 0.0 and rph_k + 1e-9 >= min_rate_per_h:
            settled_extra = k
        else:
            if k <= queued_s3:
                settled_extra = min(settled_extra, queued_s3)
            break
        k += 1

    return settled_extra, next_rph


def evaluate_marginal_s3_need(
    state: GameState,
    cfg: StrategyConfig,
    *,
    ref_now: float,
    lootable_now: int,
    cargo_have: int,
    per_s3_cargo: int,
    unit_cost_mk: int,
    s3_owned: int,
    s3_queued: int,
    max_tx: int,
    miner_spec: int,
    plunder_pct: int,
    payback_horizon_h: float = MARGINAL_PAYBACK_HOURS,
) -> tuple[int, int, float, float | None]:
    """Return `(settled_extra, additional_needed, loot_per_cargo_per_h, marginal_payback_h)` at `<= 12h`."""
    headroom = max(0, max_tx - max(0, s3_owned))
    if headroom <= 0 or per_s3_cargo <= 0:
        return 0, 0, 0.0, None

    trips, has_history = extract_shortfall_trips(
        state, cfg, ref_now=ref_now, cargo_have=cargo_have, miner_spec=miner_spec, plunder_pct=plunder_pct
    )
    rs = getattr(state, "raid_stats", None)
    explicit_sf_key = isinstance(rs, Mapping) and isinstance(rs.get("raid_shortfalls"), Sequence)
    if not trips and has_history and not explicit_sf_key:
        return _legacy_fallback_target(
            state,
            ref_now=ref_now,
            lootable_now=lootable_now,
            cargo_have=cargo_have,
            per_s3_cargo=per_s3_cargo,
            unit_cost_mk=unit_cost_mk,
            s3_queued=s3_queued,
            headroom=headroom,
            payback_horizon_h=payback_horizon_h,
        )
    if not trips:
        return 0, 0, 0.0, None

    runs: list[tuple[float, float, int]] = []
    for trip in trips:
        full_n, tail = divmod(max(0, trip.shortfall), per_s3_cargo)
        if full_n > 0:
            runs.append((_safe_rate(per_s3_cargo, trip.rt_hours), trip.rt_hours, full_n))
        if tail > 0:
            runs.append((_safe_rate(tail, trip.rt_hours), trip.rt_hours, 1))
    runs.sort(key=lambda item: (-item[0], item[1]))

    min_rate_per_h = (
        (_safe_int_float(unit_cost_mk) / payback_horizon_h) if (unit_cost_mk > 0 and payback_horizon_h > 0.0) else 0.0
    )
    queued_s3 = max(0, s3_queued)
    settled_extra, next_rph = _score_marginal_runs(
        runs, headroom=headroom, queued_s3=queued_s3, min_rate_per_h=min_rate_per_h
    )
    additional = max(0, settled_extra - queued_s3)
    eval_rph = (
        next_rph if (next_rph > 0.0 and math.isfinite(next_rph)) else (_MAX_SAFE_FLOAT if next_rph > 0.0 else 0.0)
    )
    loot_per_cargo_h = eval_rph / _safe_int_float(per_s3_cargo)
    if not math.isfinite(loot_per_cargo_h):
        loot_per_cargo_h = _MAX_SAFE_FLOAT if eval_rph > 0.0 else 0.0
    payback_h = (_safe_int_float(unit_cost_mk) / eval_rph) if eval_rph > 0.0 else None
    if payback_h is not None and not math.isfinite(payback_h):
        payback_h = _MAX_SAFE_FLOAT
    return settled_extra, additional, loot_per_cargo_h, payback_h
