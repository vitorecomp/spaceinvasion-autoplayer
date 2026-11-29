"""12h marginal shortfall payback evaluation for Transmitter (`s3`) cargo expansion."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math

from backend.combat._loot_split import (
    available_loot_tuple,
    marginal_loot_steps,
    weighted_resource_value,
)
from backend.combat._loot_split import (
    safe_int_float as _safe_int_float,
)
from backend.combat._loot_split import (
    safe_rate_per_hour as _safe_rate,
)
from backend.combat.flight import estimate_fleet_flight_seconds
from backend.core.config import StrategyConfig
from backend.core.event_income_horizon import (
    EventIncomeWindow,
    cap_battle_reports_24h_per_hour,
    event_income_horizon_factor,
    extract_event_income_windows_from_state,
    window_for_timestamp,
)
from backend.core.model import GameState, normalize_planet_type
from backend.planner.heuristics._raid_cargo_helpers import (
    _eligible_raid_target_entries,
    _safe_fraction_float,
    _won_raid_loot_24h,
)
from backend.planner.heuristics._raid_cargo_payback_rows import (
    ShortfallTrip,
)
from backend.planner.heuristics._raid_cargo_payback_rows import (
    shortfall_trip_from_row as _shortfall_trip_from_row,
)
from backend.planner.heuristics._raid_cargo_payback_rows import (
    target_stock_map as _target_stock_map,
)

MARGINAL_PAYBACK_HOURS: float = 12.0
_DAY_HOURS: float = 24.0
_DEFAULT_COLD_RT_H: float = 4.0
_MAX_SAFE_FLOAT: float = 1e300


def _cold_start_trips(
    state: GameState,
    cfg: StrategyConfig,
    *,
    ref_now: float,
    cargo_have: int,
    plunder_pct: int,
    resource_weights: Mapping[str, float] | None = None,
) -> list[ShortfallTrip]:
    entries = _eligible_raid_target_entries(state, cfg, now_ts=ref_now)
    if not entries:
        return []
    stocks = _target_stock_map(state)
    origins = [p for p in (getattr(state, "planets", ()) or ()) if normalize_planet_type(p) != "raid" and p.coords]
    scored: list[tuple[float, int, float, tuple[int, int, int, int] | None]] = []
    for norm_c, lootable in entries:
        if lootable <= 0:
            continue
        rt_h = _DEFAULT_COLD_RT_H
        if origins:
            rt_s = min(
                estimate_fleet_flight_seconds(p.coords, norm_c, {"s3": 1}, researches=state.researches, round_trip=True)
                for p in origins
            )
            rt_h = max(0.05, float(rt_s) / 3600.0)
        raw_res = stocks.get(norm_c)
        avail = available_loot_tuple(raw_res, plunder_percent=plunder_pct) if raw_res is not None else None
        rate = _safe_rate(
            weighted_resource_value(avail, resource_weights)
            if (avail is not None and resource_weights is not None)
            else lootable,
            rt_h,
        )
        scored.append((rate, lootable, rt_h, avail))
    scored.sort(key=lambda item: (-item[0], item[2], -item[1]))

    rem_cargo = max(0, cargo_have)
    trips: list[ShortfallTrip] = []
    for _rate, lootable, rt_h, avail in scored:
        if rem_cargo >= lootable:
            rem_cargo -= lootable
            continue
        trips.append(ShortfallTrip(shortfall=lootable - rem_cargo, rt_hours=rt_h, available=avail, base_cap=rem_cargo))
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
    resource_weights: Mapping[str, float] | None = None,
) -> tuple[list[ShortfallTrip], bool]:
    """Extract 24h hull-limited shortfall events from `raid_stats`, or cold-start target excess."""
    rs = getattr(state, "raid_stats", None)
    raw_sf = rs.get("raid_shortfalls") if isinstance(rs, Mapping) else None
    has_history, _won_24h = _won_raid_loot_24h(state, ref_now, resource_weights=resource_weights)
    if isinstance(raw_sf, Sequence) and not isinstance(raw_sf, (str, bytes)):
        trips = [
            trip
            for row in raw_sf
            if isinstance(row, Mapping)
            and (trip := _shortfall_trip_from_row(row, ref_now=ref_now, miner_spec=miner_spec, plunder_pct=plunder_pct))
            is not None
        ]
        if trips or has_history:
            return trips, True
    elif has_history:
        return [], True
    return _cold_start_trips(
        state, cfg, ref_now=ref_now, cargo_have=cargo_have, plunder_pct=plunder_pct, resource_weights=resource_weights
    ), False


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
    windows = extract_event_income_windows_from_state(state, now_ts=ref_now, lookback_hours=48.0)
    if windows and any(w.matches_class("raid") for w in windows):
        rs = getattr(state, "raid_stats", None)
        raw_br = rs.get("battle_reports") if isinstance(rs, Mapping) else None
        if isinstance(raw_br, Sequence) and not isinstance(raw_br, (str, bytes)):
            capped_h = cap_battle_reports_24h_per_hour(
                [r for r in raw_br if isinstance(r, Mapping)], windows, now_ts=ref_now, horizon_hours=payback_horizon_h
            )
            won_loot_24h = int(round(sum(capped_h) * 24.0))
        if won_loot_24h <= 0:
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


def _trip_event_rate_scale(
    trip: ShortfallTrip,
    windows: Sequence[EventIncomeWindow],
    *,
    ref_now: float,
    payback_horizon_h: float,
) -> float:
    if not windows:
        return 1.0
    ts_val = trip.ts if trip.ts > 0.0 else ref_now
    win = window_for_timestamp(windows, ts_val, income_class="raid")
    if win is None:
        return 1.0
    cap_f = event_income_horizon_factor(remaining_hours=win.remaining_hours(ref_now), horizon_hours=payback_horizon_h)
    return (1.0 - win.event_share) + win.event_share * cap_f


def _build_marginal_runs(
    trips: Sequence[ShortfallTrip],
    *,
    per_s3_cargo: int,
    headroom: int,
    resource_weights: Mapping[str, float] | None,
    event_windows: Sequence[EventIncomeWindow] = (),
    ref_now: float = 0.0,
    payback_horizon_h: float = MARGINAL_PAYBACK_HOURS,
) -> list[tuple[float, float, int]]:
    runs: list[tuple[float, float, int]] = []
    for trip in trips:
        scale = _trip_event_rate_scale(trip, event_windows, ref_now=ref_now, payback_horizon_h=payback_horizon_h)
        if scale <= 0.0:
            continue
        if trip.available is not None and resource_weights is not None:
            max_trip_steps = max(1, math.ceil((float(headroom) * _DAY_HOURS) / max(0.05, trip.rt_hours)))
            for gain_s, cnt in marginal_loot_steps(
                trip.available,
                base_cap=trip.base_cap,
                step_cap=per_s3_cargo,
                max_steps=max_trip_steps,
                resource_weights=resource_weights,
            ):
                runs.append((_safe_rate(gain_s, trip.rt_hours) * scale, trip.rt_hours, cnt))
            continue
        full_n, tail = divmod(max(0, trip.shortfall), per_s3_cargo)
        if full_n > 0:
            runs.append((_safe_rate(per_s3_cargo, trip.rt_hours) * scale, trip.rt_hours, full_n))
        if tail > 0:
            runs.append((_safe_rate(tail, trip.rt_hours) * scale, trip.rt_hours, 1))
    runs.sort(key=lambda item: (-item[0], item[1]))
    return runs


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
    resource_weights: Mapping[str, float] | None = None,
) -> tuple[int, int, float, float | None]:
    """Return `(settled_extra, additional_needed, loot_per_cargo_per_h, marginal_payback_h)` at `<= 12h`."""
    headroom = max(0, max_tx - max(0, s3_owned))
    if headroom <= 0 or per_s3_cargo <= 0:
        return 0, 0, 0.0, None
    trips, has_history = extract_shortfall_trips(
        state,
        cfg,
        ref_now=ref_now,
        cargo_have=cargo_have,
        miner_spec=miner_spec,
        plunder_pct=plunder_pct,
        resource_weights=resource_weights,
    )
    rs = getattr(state, "raid_stats", None)
    if not trips and has_history and not (isinstance(rs, Mapping) and isinstance(rs.get("raid_shortfalls"), Sequence)):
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
    ev_windows = extract_event_income_windows_from_state(state, now_ts=ref_now, lookback_hours=48.0)
    runs = _build_marginal_runs(
        trips,
        per_s3_cargo=per_s3_cargo,
        headroom=headroom,
        resource_weights=resource_weights,
        event_windows=ev_windows,
        ref_now=ref_now,
        payback_horizon_h=payback_horizon_h,
    )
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
