"""Telemetry-side event-income-horizon extraction and realized-loot overlay helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import time
from typing import Protocol, runtime_checkable

from backend.core import catalog as game_data
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.event_income_horizon import (
    EventIncomeWindow,
    classify_loot_recycle_buckets,
    extract_event_income_windows_from_state,
    split_aggregate_loot_by_events,
    split_battle_reports_24h_by_events,
)
from backend.planner.ai._sim_types import Vec4
from backend.planner.ai._types import REALIZED_INCOME_BASIS
from backend.planner.config_optimizer import RESOURCE_KEYS

_RES4: tuple[str, str, str, str] = ("pig_iron", "metal", "kryptonite", "spice")
_ZERO4: Vec4 = (0.0, 0.0, 0.0, 0.0)
_SLOT_SAT_LOOKBACK_S: float = 48.0 * 3600.0


def vec4_from_map(raw: object) -> Vec4:
    """Extract non-negative `(pig, metal, kry, spice)` tuple from a mapping or 4-sequence."""
    if isinstance(raw, Mapping):
        c = coerce_finite_float
        return (
            max(0.0, c(raw.get("pig_iron"), 0.0)),
            max(0.0, c(raw.get("metal"), 0.0)),
            max(0.0, c(raw.get("kryptonite"), 0.0)),
            max(0.0, c(raw.get("spice"), 0.0)),
        )
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes, bytearray)) and len(raw) >= 4:
        c = coerce_finite_float
        return (
            max(0.0, c(raw[0], 0.0)),
            max(0.0, c(raw[1], 0.0)),
            max(0.0, c(raw[2], 0.0)),
            max(0.0, c(raw[3], 0.0)),
        )
    return _ZERO4


@runtime_checkable
class _TimestampStateLike(Protocol):
    @property
    def timestamp(self) -> float: ...


@runtime_checkable
class _RaidStatsStateLike(Protocol):
    @property
    def raid_stats(self) -> Mapping[str, object] | None: ...


def resolve_ref_now(state: object, now_ts: float | None = None) -> float:
    """Resolve reference wall timestamp from explicit `now_ts`, `state.timestamp`, or `time.time()`."""
    if now_ts is not None and (v := coerce_finite_float(now_ts, 0.0)) > 0.0:
        return v
    st_ts = coerce_finite_float(state.timestamp, 0.0) if isinstance(state, _TimestampStateLike) else 0.0
    return st_ts if st_ts > 0.0 else time.time()


def _class_remaining_in_lookback(
    windows: Sequence[EventIncomeWindow], *, now_ts: float, income_class: str
) -> float | None:
    cutoff = now_ts - _SLOT_SAT_LOOKBACK_S
    matching = [
        w for w in windows if w.matches_class(income_class) and w.start_ts <= now_ts + 60.0 and w.end_ts >= cutoff
    ]
    return round(max(w.remaining_hours(now_ts) for w in matching), 4) if matching else None


def _scale_streams(streams: Sequence[Mapping[str, object]], scale: float) -> list[dict[str, object]]:
    out: list[dict[str, object]] = []
    for st in streams:
        v = vec4_from_map(st.get("hourly_loot"))
        out.append({**st, "hourly_loot": {rk: round(v[i] * scale, 4) for i, rk in enumerate(_RES4)}})
    return out


def _infer_raid_and_recycle_hourly(telemetry: Mapping[str, object]) -> tuple[dict[str, float], dict[str, float]]:
    hl = vec4_from_map(telemetry.get("hourly_loot"))
    raw_raid, raw_rec = telemetry.get("raid_hourly_loot"), telemetry.get("recycle_hourly_loot")
    if isinstance(raw_raid, Mapping) or isinstance(raw_rec, Mapping):
        r_v, c_v = vec4_from_map(raw_raid), vec4_from_map(raw_rec)
        return ({rk: r_v[i] for i, rk in enumerate(_RES4)}, {rk: c_v[i] for i, rk in enumerate(_RES4)})
    basis = str(telemetry.get("income_basis") or "").strip().lower()
    won = vec4_from_map(telemetry.get("won_loot_24h_per_hour"))
    if basis == "realized_24h" and sum(hl) > 0.0 and sum(won) > 0.0:
        raid_d = {rk: min(hl[i], won[i]) for i, rk in enumerate(_RES4)}
        return raid_d, {rk: max(0.0, hl[i] - raid_d[rk]) for i, rk in enumerate(_RES4)}
    return ({rk: hl[i] for i, rk in enumerate(_RES4)}, {rk: 0.0 for rk in _RES4})


def _split_won_loot_events(
    telemetry: Mapping[str, object],
    windows: Sequence[EventIncomeWindow],
    *,
    state: object,
    battle_rows: Sequence[Mapping[str, object]],
    ref_now: float,
) -> tuple[dict[str, float], list[dict[str, object]]]:
    eff_battles: Sequence[Mapping[str, object]] = battle_rows
    if not eff_battles and isinstance(state, _RaidStatsStateLike):
        rs = state.raid_stats
        raw_br = rs.get("battle_reports") if isinstance(rs, Mapping) else None
        if isinstance(raw_br, Sequence) and not isinstance(raw_br, (str, bytes)):
            eff_battles = [r for r in raw_br if isinstance(r, Mapping)]
    if eff_battles:
        return split_battle_reports_24h_by_events(eff_battles, windows, now_ts=ref_now)
    raw_won = telemetry.get("won_loot_24h_per_hour")
    won_split = split_aggregate_loot_by_events(
        raw_won if isinstance(raw_won, Mapping) else None, None, windows, now_ts=ref_now, window_hours=24.0
    )
    raw_bw = won_split.get("baseline_hourly_loot")
    base_won = (
        {rk: coerce_finite_float(raw_bw.get(rk), 0.0) for rk in _RES4}
        if isinstance(raw_bw, Mapping)
        else {rk: 0.0 for rk in _RES4}
    )
    raw_ws = won_split.get("event_streams")
    won_streams = [dict(s) for s in raw_ws if isinstance(s, Mapping)] if isinstance(raw_ws, Sequence) else []
    return base_won, won_streams


def build_event_horizon_payload(
    telemetry: Mapping[str, object],
    windows: Sequence[EventIncomeWindow],
    *,
    state: object,
    ref_now: float,
    raid_hourly: Mapping[str, object] | None = None,
    recycle_hourly: Mapping[str, object] | None = None,
    history_buckets: Sequence[Mapping[str, object]] | None = None,
    battle_rows: Sequence[Mapping[str, object]] = (),
    window_hours: float = 24.0,
) -> dict[str, object]:
    """Build JSON-safe `event_income_horizon` payload for AI-Planner telemetry and problem setup."""
    if history_buckets:
        split = classify_loot_recycle_buckets(history_buckets, windows, now_ts=ref_now, window_hours=window_hours)
    elif raid_hourly is not None or recycle_hourly is not None:
        split = split_aggregate_loot_by_events(
            raid_hourly, recycle_hourly, windows, now_ts=ref_now, window_hours=window_hours
        )
    else:
        inferred_raid, inferred_rec = _infer_raid_and_recycle_hourly(telemetry)
        split = split_aggregate_loot_by_events(
            inferred_raid, inferred_rec, windows, now_ts=ref_now, window_hours=window_hours
        )
    base_won, won_streams = _split_won_loot_events(
        telemetry, windows, state=state, battle_rows=battle_rows, ref_now=ref_now
    )
    inv_slots = 1.0 / float(max(1, coerce_int(telemetry.get("current_fleet_slots"), 1)))
    base_hl_v = vec4_from_map(split.get("baseline_hourly_loot"))
    raw_streams = split.get("event_streams")
    ev_streams = [dict(s) for s in raw_streams if isinstance(s, Mapping)] if isinstance(raw_streams, Sequence) else []
    return {
        "now_ts": round(ref_now, 3),
        "window_hours": round(max(1.0, float(window_hours)), 2),
        "windows": [w.to_dict(now_ts=ref_now) for w in windows],
        "baseline_hourly_loot": {rk: round(base_hl_v[i], 4) for i, rk in enumerate(_RES4)},
        "event_streams": ev_streams,
        "baseline_slot_income": {rk: round(base_hl_v[i] * inv_slots, 4) for i, rk in enumerate(_RES4)},
        "event_slot_streams": _scale_streams(ev_streams, inv_slots),
        "baseline_won_loot_24h_per_hour": {rk: round(base_won.get(rk, 0.0), 4) for rk in _RES4},
        "won_loot_event_streams": won_streams,
        "recycle_remaining_hours": _class_remaining_in_lookback(windows, now_ts=ref_now, income_class="recycle"),
        "raid_remaining_hours": _class_remaining_in_lookback(windows, now_ts=ref_now, income_class="raid"),
    }


def apply_realized_loot_overlay(
    realized_hourly_loot: Mapping[str, object] | None,
    realized_missions_per_hour: float | None,
    *,
    current_fleet_slots: int,
    hourly_loot: dict[str, float],
    income_per_slot_per_hour: dict[str, float],
    estimated_attacks_per_hour: float,
    attacks_per_slot_per_hour: float,
) -> tuple[dict[str, float], dict[str, float], float, float, dict[str, object]]:
    """Overlay realized 24h loot onto modelled telemetry rates when provided."""
    if not isinstance(realized_hourly_loot, Mapping):
        return hourly_loot, income_per_slot_per_hour, estimated_attacks_per_hour, attacks_per_slot_per_hour, {}
    modelled = dict(hourly_loot)
    realized = {r: max(0.0, coerce_finite_float(realized_hourly_loot.get(r), 0.0)) for r in RESOURCE_KEYS}
    slot_div = float(max(1, current_fleet_slots))
    slot_inc = {r: realized[r] / slot_div for r in RESOURCE_KEYS}
    out_hl = {**realized, "spice_eq": float(game_data.spice_equivalent(realized))}
    real_mph = coerce_finite_float(realized_missions_per_hour, -1.0)
    if realized_missions_per_hour is not None and real_mph >= 0.0:
        estimated_attacks_per_hour, attacks_per_slot_per_hour = real_mph, real_mph / slot_div
    extra: dict[str, object] = {
        "income_basis": REALIZED_INCOME_BASIS,
        "modelled_hourly_loot": {k: round(v, 2) for k, v in modelled.items()},
    }
    return out_hl, slot_inc, estimated_attacks_per_hour, attacks_per_slot_per_hour, extra


def attach_event_income_horizon_to_telemetry(
    telemetry: dict[str, object],
    *,
    state: object,
    raid_hourly: Mapping[str, object] | None = None,
    recycle_hourly: Mapping[str, object] | None = None,
    history_buckets: Sequence[Mapping[str, object]] | None = None,
    battle_rows: Sequence[Mapping[str, object]] = (),
    window_hours: float = 24.0,
    now_ts: float | None = None,
) -> dict[str, object]:
    """Attach `event_income_horizon` metadata onto `telemetry` when any event window applies."""
    ref_now = resolve_ref_now(state, now_ts)
    windows = extract_event_income_windows_from_state(state, now_ts=ref_now, lookback_hours=48.0)
    if not windows:
        return telemetry
    payload = build_event_horizon_payload(
        telemetry,
        windows,
        state=state,
        ref_now=ref_now,
        raid_hourly=raid_hourly,
        recycle_hourly=recycle_hourly,
        history_buckets=history_buckets,
        battle_rows=battle_rows,
        window_hours=window_hours,
    )
    out = dict(telemetry)
    if isinstance(raid_hourly, Mapping):
        out["raid_hourly_loot"] = {
            rk: round(max(0.0, coerce_finite_float(raid_hourly.get(rk), 0.0)), 2) for rk in _RES4
        }
    if isinstance(recycle_hourly, Mapping):
        out["recycle_hourly_loot"] = {
            rk: round(max(0.0, coerce_finite_float(recycle_hourly.get(rk), 0.0)), 2) for rk in _RES4
        }
    out["event_income_horizon"] = payload
    return out


__all__ = [
    "apply_realized_loot_overlay",
    "attach_event_income_horizon_to_telemetry",
    "build_event_horizon_payload",
    "resolve_ref_now",
    "vec4_from_map",
]
