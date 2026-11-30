"""Bridge wiring for `value-plan`: 7-day hub-ledger slow AI payback prices, realized furnace duty, and dashboard state."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import logging
from typing import Protocol, runtime_checkable

from backend.core.coercion import coerce_finite_float
from backend.core.economy_focus import effective_payback_window_days, is_rank_economy_focus
from backend.core.event_income_horizon import (
    EventIncomeWindow,
    extract_event_income_windows,
)
from backend.core.hostile_alerts import effective_now_ts
from backend.core.model import GameState, normalize_planet_type
from backend.core.starbase_value_plan import (
    VALUE_PLAN_FORWARD_HOURS,
    VALUE_PLAN_HALF_LIFE_HOURS,
    VALUE_PLAN_LOOKBACK_HOURS,
    VALUE_PLAN_META_KEY,
    VALUE_PLAN_STATE_META_KEY,
    compute_slow_hub_target_w123,
    value_plan_smooth_state_from_mapping,
)
from backend.planner._starbase_counts import program_unlock_active, select_hub_planet
from backend.planner.ai._value_plan_prices import VALUE_PLAN_CONTEXT_PARAM_KEY
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS
from backend.runtime.bridge._hub_truth import hub_truth_enabled
from backend.runtime.bridge.merchant_status import get_merchant_status

_LOG = logging.getLogger(__name__)


@runtime_checkable
class _HubEventInflowsDb(Protocol):
    def get_hub_event_inflows(
        self,
        *,
        hub_planet_id: int,
        since_ts: float,
        until_ts: float,
        windows: Sequence[EventIncomeWindow],
    ) -> dict[int, list[dict[str, object]]]: ...


def _resolve_value_plan_event_windows(
    ctx: BridgeContext,
    state: GameState,
    *,
    now_ts: float,
) -> tuple[EventIncomeWindow, ...]:
    rs = state.raid_stats if isinstance(state.raid_stats, Mapping) else {}
    ev_cal = rs.get("event_calendar")
    if not isinstance(ev_cal, Mapping) or not ev_cal:
        uni = rs.get("universe_status")
        ev_cal = uni.get("event_calendar") if isinstance(uni, Mapping) else None
    if (not isinstance(ev_cal, Mapping) or not ev_cal) and isinstance(ctx.universe_status, Mapping):
        ev_cal = ctx.universe_status.get("event_calendar")
    tx_state = rs.get("transmitter_status")
    if (not isinstance(tx_state, Mapping) or not tx_state) and ctx.db is not None:
        try:
            raw_tx = ctx.db.load_meta_json("transmitter_state")
            if isinstance(raw_tx, Mapping):
                tx_state = raw_tx
        except BRIDGE_RUNTIME_ERRORS:
            tx_state = None
    return extract_event_income_windows(
        ev_cal, transmitter_state=tx_state, now_ts=now_ts, lookback_hours=VALUE_PLAN_LOOKBACK_HOURS
    )


def _hub_planet_id(state: GameState) -> int | None:
    hub_proto = select_hub_planet(state)
    if hub_proto is None:
        return None
    hub = next((p for p in state.planets if p.planet_id == int(hub_proto.planet_id)), None)
    return int(hub.planet_id) if hub is not None and normalize_planet_type(hub) == "normal" else None


def _load_persisted_payload(ctx: BridgeContext) -> dict[str, object] | None:
    if ctx.db is None:
        return None
    try:
        raw = ctx.db.load_meta_json(VALUE_PLAN_STATE_META_KEY)
    except BRIDGE_RUNTIME_ERRORS as exc:
        _LOG.warning("[VALUE-PLAN] load_meta_json failed: %s", exc)
        return None
    return dict(raw) if isinstance(raw, Mapping) else None


def _extract_smooth_state(payload: Mapping[str, object] | None) -> dict[str, object] | None:
    if not isinstance(payload, Mapping):
        return None
    raw_sm = payload.get("smoothing")
    sm = value_plan_smooth_state_from_mapping(raw_sm if isinstance(raw_sm, Mapping) else payload)
    return sm.as_mapping() if sm is not None else None


def build_value_plan_context_for_ai(
    ctx: BridgeContext,
    state: GameState,
    *,
    now_ts: float | None = None,
    payback_window_days: float | None = None,
) -> dict[str, object] | None:
    """Build transient `value_plan_context` for `run_ai_planner`; `None` keeps E1 baseline on cold start."""
    cfg = ctx.strategy_config
    if ctx.db is None or not hub_truth_enabled(cfg) or not program_unlock_active(state, cfg):
        return None
    hub_pid = _hub_planet_id(state)
    if hub_pid is None:
        return None
    wall = effective_now_ts(state, now_ts=now_ts)
    since_ts = wall - VALUE_PLAN_LOOKBACK_HOURS * 3600.0
    try:
        series = ctx.db.get_hub_ship_inflow(hub_planet_id=hub_pid, since_ts=since_ts, until_ts=wall)
    except BRIDGE_RUNTIME_ERRORS as exc:
        _LOG.warning("[VALUE-PLAN] 7-day hub inflow query failed: %s", exc)
        return None
    windows = _resolve_value_plan_event_windows(ctx, state, now_ts=wall)
    event_inflows: dict[int, list[dict[str, object]]] = {}
    if isinstance(ctx.db, _HubEventInflowsDb):
        try:
            event_inflows = ctx.db.get_hub_event_inflows(
                hub_planet_id=hub_pid, since_ts=since_ts, until_ts=wall, windows=windows
            )
        except BRIDGE_RUNTIME_ERRORS as exc:
            _LOG.warning("[VALUE-PLAN] 7-day hub event inflows query failed: %s", exc)
            event_inflows = {}
    pb_days = (
        max(0.0, coerce_finite_float(payback_window_days, 14.0))
        if payback_window_days is not None
        else max(0.0, effective_payback_window_days(cfg, default=14.0))
    )
    ev_horizon_h = max(VALUE_PLAN_FORWARD_HOURS, pb_days * 24.0) if pb_days > 0.0 else VALUE_PLAN_FORWARD_HOURS
    target = compute_slow_hub_target_w123(
        series.hours,
        now_ts=wall,
        event_inflows_by_bucket=event_inflows or None,
        event_horizon_hours=ev_horizon_h if event_inflows else None,
    )
    if target is None:
        return None

    duty_ratio = 0.0
    real_m_hr = 0.0
    real_p_hr = 0.0
    try:
        duty = ctx.db.get_realized_furnace_duty(
            since_ts=since_ts,
            until_ts=wall,
            half_life_hours=VALUE_PLAN_HALF_LIFE_HOURS,
            speedup_factor=max(0.1, coerce_finite_float(state.speedup_factor, 1.0)),
        )
        duty_ratio = duty.duty_ratio
        real_m_hr = duty.realized_metal_per_hour
        real_p_hr = duty.realized_pig_burn_per_hour
    except BRIDGE_RUNTIME_ERRORS as exc:
        _LOG.warning("[VALUE-PLAN] realized furnace duty query failed: %s", exc)

    persisted = _load_persisted_payload(ctx)
    vp_out: dict[str, object] = {
        "target_w123": list(target.w123),
        "binding": target.binding,
        "supply_units": dict(target.supply_units),
        "active_hours": target.active_hours,
        "complete_hours": target.complete_hours,
        "prev_smooth_state": _extract_smooth_state(persisted),
        "realized_furnace_duty": duty_ratio,
        "realized_metal_per_hour": real_m_hr,
        "realized_pig_burn_per_hour": real_p_hr,
        "half_life_hours": VALUE_PLAN_HALF_LIFE_HOURS,
        "now_ts": wall,
    }
    if windows or event_inflows:
        vp_out["event_income_horizon"] = {
            "horizon_hours": round(ev_horizon_h, 2),
            "event_buckets": len(event_inflows),
            "windows": [w.to_dict(now_ts=wall) for w in windows],
        }
    return vp_out


_TRANSIENT_AI_PARAM_KEYS: frozenset[str] = frozenset(
    {"warm_start_genes", "prev_starbase_prices", VALUE_PLAN_CONTEXT_PARAM_KEY, "merchant_status"}
)


def strip_transient_ai_params(params: Mapping[str, object]) -> dict[str, object]:
    """Return a copy of AI-Planner params without transient runtime-only keys."""
    return {k: v for k, v in params.items() if k not in _TRANSIENT_AI_PARAM_KEYS}


def attach_value_plan_context(
    ctx: BridgeContext,
    state: GameState,
    params: Mapping[str, object],
    *,
    now_ts: float | None = None,
) -> dict[str, object]:
    """Return a shallow copy of `params` enriched with `value_plan_context` (and active Merchant in `rank` mode)."""
    out = dict(params)
    if is_rank_economy_focus(ctx.strategy_config) and "merchant_status" not in out:
        out["merchant_status"] = get_merchant_status(ctx, now_ts=now_ts)
    raw_pb = params.get("payback_window_days")
    pb_override = coerce_finite_float(raw_pb, -1.0) if raw_pb is not None else -1.0
    if (
        vp_ctx := build_value_plan_context_for_ai(
            ctx, state, now_ts=now_ts, payback_window_days=pb_override if pb_override >= 0.0 else None
        )
    ) is not None:
        out[VALUE_PLAN_CONTEXT_PARAM_KEY] = vp_ctx
    return out


def _extract_value_plan_summary(ai_result: Mapping[str, object] | None) -> Mapping[str, object] | None:
    if not isinstance(ai_result, Mapping):
        return None
    summary = ai_result.get("summary")
    if not isinstance(summary, Mapping) and isinstance(res := ai_result.get("result"), Mapping):
        summary = res.get("summary")
    if not isinstance(summary, Mapping):
        return None
    vp = summary.get(VALUE_PLAN_META_KEY)
    return vp if isinstance(vp, Mapping) else None


def note_value_plan_result(
    ctx: BridgeContext, ai_result: Mapping[str, object] | None, *, run_id: int | None = None
) -> None:
    """Persist `summary['value_plan']` (slow prices, raw target, smoothing state, update ts) to PG `meta`."""
    if ctx.db is None:
        return
    vp = _extract_value_plan_summary(ai_result)
    if vp is None:
        try:
            active = ctx.db.get_active_ai_planner()
        except BRIDGE_RUNTIME_ERRORS as exc:
            _LOG.warning("[VALUE-PLAN] failed reading active AI run for value_plan_state: %s", exc)
            return
        if isinstance(active, Mapping):
            if run_id is not None and run_id > 0:
                act_id = active.get("run_id")
                if isinstance(act_id, int) and act_id != run_id:
                    return
            vp = _extract_value_plan_summary(active)
    if vp is None:
        return
    ts = coerce_finite_float(vp.get("last_update_ts"), coerce_finite_float(vp.get("evaluated_ts"), 0.0))
    try:
        ctx.db.save_meta_json(VALUE_PLAN_STATE_META_KEY, dict(vp), ts=ts if ts > 0.0 else None)
    except BRIDGE_RUNTIME_ERRORS as exc:
        _LOG.warning("[VALUE-PLAN] failed persisting value_plan_state: %s", exc)


def get_value_plan_dashboard_payload(ctx: BridgeContext, state: GameState) -> dict[str, object] | None:
    """Return persisted slow `value_plan` dashboard payload when Starbase valuation & program unlock are active."""
    cfg = ctx.strategy_config
    if ctx.db is None or not hub_truth_enabled(cfg) or not program_unlock_active(state, cfg):
        return None
    persisted = _load_persisted_payload(ctx)
    if persisted is None:
        return None
    return persisted if isinstance(persisted.get("prices"), Mapping) else None


__all__ = [
    "attach_value_plan_context",
    "build_value_plan_context_for_ai",
    "get_value_plan_dashboard_payload",
    "note_value_plan_result",
    "strip_transient_ai_params",
]
