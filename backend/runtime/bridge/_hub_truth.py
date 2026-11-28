"""Bridge hub-truth Starbase weights (fast scale): hub stock above its reserve + trailing realized inflow."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import logging
import threading
import time
from typing import Protocol
from weakref import WeakKeyDictionary

from backend.core.coercion import coerce_finite_float
from backend.core.config import StrategyConfig
from backend.core.coords import normalize_coords
from backend.core.hostile_alerts import effective_now_ts
from backend.core.model import (
    GameState,
    PlanetState,
    PlannedAction,
    Resources,
    classify_queue_mission,
    is_in_flight_fleet_job,
    normalize_planet_type,
)
from backend.core.starbase_hub_truth import (
    HUB_TRUTH_MIN_COMPLETE_HOURS,
    HUB_TRUTH_TRAILING_HOURS,
    HubTruthHold,
    compute_hub_truth_weights,
    hub_truth_hold_from_mapping,
)
from backend.planner._starbase_counts import program_unlock_active, select_hub_planet
from backend.planner._starbase_prices import coerce_price_vector
from backend.planner._starbase_value_state import empire_pig_headroom
from backend.planner.starbase_program import compute_hub_reserved_cost
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS

HUB_TRUTH_SERIES_REFRESH_SECONDS: float = 300.0
HUB_TRUTH_HOLD_META_KEY: str = "hub_truth_hold"
HUB_TRUTH_WEIGHT_HISTORY_META_KEY: str = "hub_truth_weight_history"
HUB_TRUTH_WEIGHT_HISTORY_HOURS: int = 24
_RES_KEYS: tuple[str, str, str, str] = ("pig_iron", "metal", "kryptonite", "spice")
_LOG = logging.getLogger(__name__)


class HubInflowHourLike(Protocol):
    """One trailing hour of hub net-for-ships inflow (`backend.db.queries.hub_ledger.HubShipInflowHour`)."""

    @property
    def bucket_start(self) -> float: ...

    @property
    def complete(self) -> bool: ...

    @property
    def realized_net_for_ships_per_hour(self) -> Mapping[str, float]: ...

    @property
    def in_flight_cargo_end(self) -> Mapping[str, float]: ...


_EscapeQueueSig = tuple[tuple[str, float, float, float, float], ...]


@dataclass
class _HubTruthRuntime:
    series_mono: float = -1.0
    series_hub_pid: int = 0
    hours: tuple[HubInflowHourLike, ...] = ()
    hold: HubTruthHold | None = None
    hold_loaded: bool = False
    weight_history: dict[int, dict[str, float]] = field(default_factory=dict)
    weight_history_loaded: bool = False
    reserve_by_hub: dict[int, Resources] = field(default_factory=dict)
    last_hub_escape_sig: _EscapeQueueSig | None = None


_LOCK = threading.Lock()
_BY_CTX: WeakKeyDictionary[BridgeContext, _HubTruthRuntime] = WeakKeyDictionary()


def _rt(ctx: BridgeContext) -> _HubTruthRuntime:
    with _LOCK:
        rt = _BY_CTX.get(ctx)
        if rt is None:
            rt = _HubTruthRuntime()
            _BY_CTX[ctx] = rt
        return rt


def hub_truth_enabled(cfg: StrategyConfig) -> bool:
    """Return True when Starbase valuation is live (the same switch the gross-flow engine used)."""
    val_mode = str(cfg.planner_valuation or "starbase").strip().lower()
    return bool(cfg.starbase_value_enabled) and not bool(cfg.merchant_mode) and val_mode == "starbase"


def trailing_inflow_per_hour(hours: Sequence[HubInflowHourLike]) -> tuple[dict[str, float], int]:
    """Return the mean realized net-for-ships inflow per hour over complete hours, and their count."""
    complete = [h for h in hours if bool(h.complete)]
    if not complete:
        return dict.fromkeys(_RES_KEYS, 0.0), 0
    totals = dict.fromkeys(_RES_KEYS, 0.0)
    for hour in complete:
        raw = hour.realized_net_for_ships_per_hour
        for rk in _RES_KEYS:
            totals[rk] += coerce_finite_float(raw.get(rk), 0.0) if isinstance(raw, Mapping) else 0.0
    return {rk: totals[rk] / float(len(complete)) for rk in _RES_KEYS}, len(complete)


def _latest_in_flight_cargo(hours: Sequence[HubInflowHourLike]) -> dict[str, float]:
    if not hours:
        return dict.fromkeys(_RES_KEYS, 0.0)
    raw = hours[-1].in_flight_cargo_end
    if not isinstance(raw, Mapping):
        return dict.fromkeys(_RES_KEYS, 0.0)
    return {rk: max(0.0, coerce_finite_float(raw.get(rk), 0.0)) for rk in _RES_KEYS}


def _live_hub_escape_queue_cargo(
    state: GameState, hub_coords: str
) -> tuple[dict[str, float], int, bool, _EscapeQueueSig]:
    """Sum live `q.cargo` across our own airborne hub `ESCAPE_FLIGHT` queues (outbound and returning)."""
    totals = dict.fromkeys(_RES_KEYS, 0.0)
    hub_c = normalize_coords(hub_coords)
    if not hub_c:
        return totals, 0, False, ()
    count = 0
    all_have_cargo = True
    sig_items: list[tuple[str, float, float, float, float]] = []
    for q in state.active_queues:
        if not is_in_flight_fleet_job(q) or classify_queue_mission(q) != "ESCAPE_FLIGHT":
            continue
        if normalize_coords(q.origin_coords) != hub_c:
            continue
        count += 1
        q_name = str(q.name or "")
        if q.cargo is None:
            all_have_cargo = False
            sig_items.append((q_name, -1.0, -1.0, -1.0, -1.0))
            continue
        vals = (
            max(0.0, coerce_finite_float(q.cargo.pig_iron, 0.0)),
            max(0.0, coerce_finite_float(q.cargo.metal, 0.0)),
            max(0.0, coerce_finite_float(q.cargo.kryptonite, 0.0)),
            max(0.0, coerce_finite_float(q.cargo.spice, 0.0)),
        )
        for rk, val in zip(_RES_KEYS, vals, strict=True):
            totals[rk] += val
        sig_items.append((q_name, vals[0], vals[1], vals[2], vals[3]))
    sig_items.sort()
    return totals, count, all_have_cargo, tuple(sig_items)


def _resolve_hub_in_flight_cargo(
    state: GameState, hub: PlanetState, hours: Sequence[HubInflowHourLike]
) -> dict[str, float]:
    """Return airborne hub escape/save cargo for the stock term: live `active_queues` first, PG ledger fallback."""
    ledger_cargo = _latest_in_flight_cargo(hours)
    q_cargo, q_count, all_have_cargo, _ = _live_hub_escape_queue_cargo(state, hub.coords)
    if q_count > 0:
        if all_have_cargo:
            return q_cargo
        return {rk: max(q_cargo[rk], ledger_cargo[rk]) for rk in _RES_KEYS}
    return ledger_cargo


def _hub_planet(state: GameState) -> PlanetState | None:
    hub_proto = select_hub_planet(state)
    if hub_proto is None:
        return None
    hub = next((p for p in state.planets if p.planet_id == int(hub_proto.planet_id)), None)
    return hub if hub is not None and normalize_planet_type(hub) == "normal" else None


def note_hub_truth_plan(ctx: BridgeContext, state: GameState, actions: Sequence[PlannedAction]) -> None:
    """Remember the hub's reserved cost from the latest live plan (the same function the starbase sink uses)."""
    hub = _hub_planet(state)
    if hub is None:
        return
    reserve = compute_hub_reserved_cost(hub, actions)
    rt = _rt(ctx)
    with _LOCK:
        rt.reserve_by_hub = {int(hub.planet_id): reserve}


def _active_ai_pig_value_ratio(ctx: BridgeContext) -> float:
    from backend.runtime.bridge._planner_jobs_state import get_active_ai_planner

    rec = get_active_ai_planner(ctx)
    res = rec.get("result") if isinstance(rec, Mapping) else None
    summary = res.get("summary") if isinstance(res, Mapping) else None
    if not isinstance(summary, Mapping) and isinstance(rec, Mapping):
        summary = rec.get("summary")
    vec = coerce_price_vector(summary.get("prices")) if isinstance(summary, Mapping) else None
    if vec is None or vec[1] <= 0.0:
        return 0.0
    return max(0.0, vec[0] / vec[1])


def _series_payload(hours: Sequence[HubInflowHourLike]) -> list[dict[str, object]]:
    out: list[dict[str, object]] = []
    for hour in hours:
        raw = hour.realized_net_for_ships_per_hour
        out.append(
            {
                "bucket_start": round(coerce_finite_float(hour.bucket_start, 0.0), 3),
                "complete": bool(hour.complete),
                "realized_per_hour": {
                    rk: round(coerce_finite_float(raw.get(rk), 0.0), 1) if isinstance(raw, Mapping) else 0.0
                    for rk in _RES_KEYS
                },
            }
        )
    return out


def _update_trailing_weights(
    ctx: BridgeContext,
    rt: _HubTruthRuntime,
    weights: Mapping[str, float],
    *,
    now_ts: float,
) -> dict[str, float]:
    """Record live hub-truth weights per hour bucket (24h rolling) and return their mean."""
    if not rt.weight_history_loaded:
        rt.weight_history_loaded = True
        raw_saved = ctx.db.load_meta_json(HUB_TRUTH_WEIGHT_HISTORY_META_KEY) if ctx.db is not None else None
        if isinstance(raw_saved, Mapping):
            for k_str, raw_row in raw_saved.items():
                if str(k_str).isdigit() and isinstance(raw_row, Mapping):
                    rt.weight_history[int(k_str)] = {
                        rk: max(0.0, coerce_finite_float(raw_row.get(rk), 0.0)) for rk in _RES_KEYS
                    }
    bucket = max(0, int(coerce_finite_float(now_ts, 0.0) // 3600.0))
    cur = {rk: round(max(0.0, coerce_finite_float(weights.get(rk), 0.0)), 6) for rk in _RES_KEYS}
    prev = rt.weight_history.get(bucket)
    changed = prev is None or any(abs(cur[rk] - prev.get(rk, 0.0)) >= 0.01 for rk in _RES_KEYS)
    rt.weight_history[bucket] = cur
    cutoff = bucket - HUB_TRUTH_WEIGHT_HISTORY_HOURS + 1
    for old_b in [b for b in rt.weight_history if b < cutoff]:
        rt.weight_history.pop(old_b, None)
        changed = True
    if changed and ctx.db is not None:
        ctx.db.save_meta_json(
            HUB_TRUTH_WEIGHT_HISTORY_META_KEY,
            {str(b): vals for b, vals in sorted(rt.weight_history.items())},
            ts=now_ts,
        )
    count = float(len(rt.weight_history)) or 1.0
    return {rk: round(sum(row.get(rk, 0.0) for row in rt.weight_history.values()) / count, 6) for rk in _RES_KEYS}


def evaluate_hub_truth(
    ctx: BridgeContext,
    state: GameState,
    hours: Sequence[HubInflowHourLike],
    *,
    now_ts: float,
) -> dict[str, object] | None:
    """Evaluate hub-truth weights for `state` from trailing `hours`; `None` keeps today's fallback."""
    hub = _hub_planet(state)
    if hub is None:
        return None
    inflow, n_complete = trailing_inflow_per_hour(hours)
    if n_complete < HUB_TRUTH_MIN_COMPLETE_HOURS:
        return None
    rt = _rt(ctx)
    if not rt.hold_loaded:
        rt.hold_loaded = True
        if ctx.db is not None:
            rt.hold = hub_truth_hold_from_mapping(ctx.db.load_meta_json(HUB_TRUTH_HOLD_META_KEY))
    hub_pid = int(hub.planet_id)
    with _LOCK:
        reserve = rt.reserve_by_hub.get(hub_pid)
    result = compute_hub_truth_weights(
        hub_stock=hub.resources,
        inflow_per_hour=inflow,
        now_ts=now_ts,
        hub_reserved=reserve,
        hub_in_flight=_resolve_hub_in_flight_cargo(state, hub, hours),
        prev_hold=rt.hold,
        pig_build_value=_active_ai_pig_value_ratio(ctx),
        pig_headroom=empire_pig_headroom(state),
    )
    if ctx.db is not None and result.hold != rt.hold:
        ctx.db.save_meta_json(HUB_TRUTH_HOLD_META_KEY, result.hold.as_mapping(), ts=now_ts)
    rt.hold = result.hold
    trailing_w = _update_trailing_weights(ctx, rt, result.weights.as_mapping(), now_ts=now_ts)
    return {
        **result.as_mapping(),
        "trailing_weights": trailing_w,
        "hub_planet_id": hub_pid,
        "reserve_known": reserve is not None,
        "trailing_hours": HUB_TRUTH_TRAILING_HOURS,
        "complete_hours": n_complete,
        "evaluated_ts": round(now_ts, 3),
        "series": _series_payload(hours),
    }


def _refresh_series(
    ctx: BridgeContext,
    rt: _HubTruthRuntime,
    hub_pid: int,
    *,
    wall: float,
    mono: float,
    escape_sig: _EscapeQueueSig,
) -> None:
    sig_changed = rt.last_hub_escape_sig is not None and rt.last_hub_escape_sig != escape_sig
    fresh = (
        not sig_changed
        and rt.series_hub_pid == hub_pid
        and rt.series_mono >= 0.0
        and 0.0 <= mono - rt.series_mono < HUB_TRUTH_SERIES_REFRESH_SECONDS
    )
    rt.last_hub_escape_sig = escape_sig
    if fresh or ctx.db is None:
        return
    rt.series_mono, rt.series_hub_pid = mono, hub_pid
    try:
        series = ctx.db.get_hub_ship_inflow(
            hub_planet_id=hub_pid,
            since_ts=wall - HUB_TRUTH_TRAILING_HOURS * 3600.0,
            until_ts=wall,
        )
    except BRIDGE_RUNTIME_ERRORS as exc:
        _LOG.warning("[HUB-TRUTH] hub inflow query failed: %s", exc)
        series = None
    rt.hours = tuple(series.hours) if series is not None else ()


def refresh_hub_truth_for_ctx(
    ctx: BridgeContext,
    state: GameState,
    *,
    now_ts: float | None = None,
    now_mono: float | None = None,
) -> dict[str, object] | None:
    """Return the hub-truth payload for `state` (series cached 5 min); `None` keeps today's fallback."""
    cfg = ctx.strategy_config
    if ctx.db is None or not hub_truth_enabled(cfg) or not program_unlock_active(state, cfg):
        return None
    hub = _hub_planet(state)
    if hub is None:
        return None
    rt = _rt(ctx)
    wall = effective_now_ts(state, now_ts=now_ts)
    mono = time.monotonic() if now_mono is None else float(now_mono)
    _, _, _, escape_sig = _live_hub_escape_queue_cargo(state, hub.coords)
    _refresh_series(ctx, rt, int(hub.planet_id), wall=wall, mono=mono, escape_sig=escape_sig)
    return evaluate_hub_truth(ctx, state, rt.hours, now_ts=wall)


__all__ = [
    "HUB_TRUTH_HOLD_META_KEY",
    "HUB_TRUTH_SERIES_REFRESH_SECONDS",
    "HubInflowHourLike",
    "evaluate_hub_truth",
    "hub_truth_enabled",
    "note_hub_truth_plan",
    "refresh_hub_truth_for_ctx",
    "trailing_inflow_per_hour",
]
