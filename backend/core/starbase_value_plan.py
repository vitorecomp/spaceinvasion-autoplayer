"""Slow investment Starbase price weights from the hub ledger (`value-plan`, days time scale).

While `starbase_hub_truth` drives fast operational decisions (convoys, Blast furnaces, escape packing) on an
hours horizon, multi-day build investments (5–14 day payback mines) must not rewrite the build queue on every
short-term hub flip. This module reads the same realized hub ship-inflow ledger over a 7-day window:

1. Exponentially weighted active-hub supply (`half_life = 72h`, `forward = 72h`, `gamma = 3`), anchored by a
   scale-free `48h` unbiased `M = K` prior (`u_ref = 0.5*(u_M + u_K)`, `u_S >= 2.5*u_ref`) so missing Day-1
   Spice convoys never spike Spice to 1.0.
2. Time-based log-EMA smoothing (`half_life = 72h`, `alpha = 1 - 2**(-dt / 72h)`) over ALL FOUR components
   `(pig_iron, metal, kryptonite, spice)`, including `w_0` (Pig build-unblock value), keeping consecutive-run
   step churn strictly under 5% and invariant to replan frequency.

Zero imports from other `backend.*` packages except `backend.core.starbase_value` (itself stdlib-only).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import math
from typing import Protocol

from backend.core.starbase_value import STARBASE_RECIPE_COST, STARBASE_RESOURCE_KEYS

VALUE_PLAN_META_KEY: str = "value_plan"
VALUE_PLAN_STATE_META_KEY: str = "value_plan_state"
VALUE_PLAN_HALF_LIFE_HOURS: float = 72.0
VALUE_PLAN_FORWARD_HOURS: float = 72.0
VALUE_PLAN_PRIOR_HOURS: float = 48.0
VALUE_PLAN_LOOKBACK_HOURS: float = 168.0
VALUE_PLAN_GAMMA: float = 3.0
VALUE_PLAN_MIN_ACTIVE_HOURS: int = 12
VALUE_PLAN_MIN_ACTIVE_STOCK: float = 5_000_000.0
_METAL_RECIPE: float = float(STARBASE_RECIPE_COST["metal"])
_LOG_FLOOR: float = 1e-4
_UNIT_EPS: float = 1e-9
_RES4: tuple[str, str, str, str] = ("pig_iron", "metal", "kryptonite", "spice")


class SlowHubHourLike(Protocol):
    """Minimal hour shape from `backend.db.queries.hub_ledger.HubShipInflowHour`."""

    @property
    def bucket_end(self) -> float: ...

    @property
    def complete(self) -> bool: ...

    @property
    def effective_stock_end(self) -> Mapping[str, float]: ...

    @property
    def realized_net_for_ships_per_hour(self) -> Mapping[str, float]: ...


def _finite(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    val = float(value)
    return val if math.isfinite(val) else 0.0


def _nonneg(value: object) -> float:
    val = _finite(value)
    return val if val > 0.0 else 0.0


def _vec4_to_dict(vec: Sequence[float]) -> dict[str, float]:
    return {rk: round(_nonneg(vec[idx]), 6) for idx, rk in enumerate(_RES4)}


def _parse_vec4(raw: object) -> tuple[float, float, float, float] | None:
    if isinstance(raw, Mapping):
        vals = [_finite(raw.get(rk)) for rk in _RES4]
    elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes, bytearray)) and len(raw) == 4:
        vals = [_finite(v) for v in raw]
    else:
        return None
    if any(v < 0.0 for v in vals) or max(vals[1], vals[2], vals[3]) <= 0.0:
        return None
    return (vals[0], vals[1], vals[2], vals[3])


@dataclass(frozen=True)
class ValuePlanSmoothState:
    """Persisted log-EMA smoothing state across AI-Planner runs (restart-safe)."""

    prices: tuple[float, float, float, float]
    raw_target: tuple[float, float, float, float]
    last_update_ts: float
    alpha: float = 1.0
    half_life_hours: float = VALUE_PLAN_HALF_LIFE_HOURS

    def as_mapping(self) -> dict[str, object]:
        """Serialize into JSON-safe dict for PG `meta` persistence and dashboard display."""
        return {
            "prices": _vec4_to_dict(self.prices),
            "raw_target": _vec4_to_dict(self.raw_target),
            "last_update_ts": round(self.last_update_ts, 3),
            "alpha": round(max(0.0, min(1.0, self.alpha)), 6),
            "half_life_hours": round(max(1.0, self.half_life_hours), 2),
        }


def value_plan_smooth_state_from_mapping(raw: object) -> ValuePlanSmoothState | None:
    """Rebuild a persisted `ValuePlanSmoothState`, or `None` when absent or malformed."""
    if not isinstance(raw, Mapping):
        return None
    prices = _parse_vec4(raw.get("prices"))
    if prices is None:
        return None
    raw_tgt = _parse_vec4(raw.get("raw_target")) or prices
    ts = _nonneg(raw.get("last_update_ts"))
    if ts <= 0.0:
        return None
    hl = _nonneg(raw.get("half_life_hours")) or VALUE_PLAN_HALF_LIFE_HOURS
    alpha = max(0.0, min(1.0, _nonneg(raw.get("alpha"))))
    return ValuePlanSmoothState(prices=prices, raw_target=raw_tgt, last_update_ts=ts, alpha=alpha, half_life_hours=hl)


@dataclass(frozen=True)
class SlowHubTarget:
    """Unblended multi-day hub-ledger target `(w1, w2, w3)` and supply diagnostics."""

    w123: tuple[float, float, float]
    binding: str
    supply_units: dict[str, float]
    active_hours: int
    complete_hours: int


@dataclass(frozen=True)
class ValuePlanResult:
    """Complete `value-plan` slow-price evaluation for AI payback gating and dashboard inspection."""

    prices: tuple[float, float, float, float]
    raw_target: tuple[float, float, float, float]
    smooth_state: ValuePlanSmoothState
    binding: str
    supply_units: dict[str, float]
    realized_furnace_duty: float
    realized_metal_per_hour: float
    realized_pig_burn_per_hour: float
    active_hours: int
    complete_hours: int
    evaluated_ts: float
    meta: dict[str, object] = field(default_factory=dict)

    def as_mapping(self) -> dict[str, object]:
        """Serialize slow prices, raw target, smoothing state, furnace baseline, and update timestamp."""
        return {
            "prices": _vec4_to_dict(self.prices),
            "raw_target": _vec4_to_dict(self.raw_target),
            "smoothing": self.smooth_state.as_mapping(),
            "binding": self.binding,
            "supply_units": {k: round(v, 3) for k, v in self.supply_units.items()},
            "realized_furnace_duty": round(max(0.0, min(1.0, self.realized_furnace_duty)), 4),
            "realized_metal_per_hour": round(max(0.0, self.realized_metal_per_hour), 1),
            "realized_pig_burn_per_hour": round(max(0.0, self.realized_pig_burn_per_hour), 1),
            "active_hours": int(self.active_hours),
            "complete_hours": int(self.complete_hours),
            "last_update_ts": round(self.smooth_state.last_update_ts, 3),
            "evaluated_ts": round(self.evaluated_ts, 3),
            **self.meta,
        }


def _projected_bucket_flow(
    fl_val: float,
    rk: str,
    bucket_events: Sequence[Mapping[str, object]] | None,
    *,
    now_ts: float,
    fwd_h: float,
    horizon_h: float,
) -> float:
    if not bucket_events or fl_val <= 0.0 or fwd_h <= 0.0:
        return fl_val * fwd_h
    pairs: list[tuple[float, float]] = []
    tot_ev = 0.0
    for item in bucket_events:
        raw_ph = item.get("per_hour")
        if not isinstance(raw_ph, Mapping):
            continue
        ev_r = _nonneg(raw_ph.get(rk))
        if ev_r <= 0.0:
            continue
        ev_end = _finite(item.get("end_ts"))
        pairs.append((ev_r, ev_end))
        tot_ev += ev_r
    if tot_ev <= 0.0:
        return fl_val * fwd_h
    clamp = min(1.0, fl_val / tot_ev)
    base_fl = max(0.0, fl_val - tot_ev * clamp)
    eff_horizon = max(fwd_h, horizon_h)
    proj = base_fl * fwd_h
    for ev_r, ev_end in pairs:
        rem_h = max(0.0, (ev_end - now_ts) / 3600.0)
        cap_f = min(1.0, rem_h / eff_horizon) if eff_horizon > 0.0 else 1.0
        proj += (ev_r * clamp) * fwd_h * cap_f
    return proj


def compute_slow_hub_target_w123(
    hours: Sequence[SlowHubHourLike],
    *,
    now_ts: float,
    half_life_hours: float = VALUE_PLAN_HALF_LIFE_HOURS,
    forward_hours: float = VALUE_PLAN_FORWARD_HOURS,
    prior_hours: float = VALUE_PLAN_PRIOR_HOURS,
    lookback_hours: float = VALUE_PLAN_LOOKBACK_HOURS,
    gamma: float = VALUE_PLAN_GAMMA,
    min_active_hours: int = VALUE_PLAN_MIN_ACTIVE_HOURS,
    min_active_stock: float = VALUE_PLAN_MIN_ACTIVE_STOCK,
    event_inflows_by_bucket: Mapping[int, Sequence[Mapping[str, object]]] | None = None,
    event_horizon_hours: float | None = None,
) -> SlowHubTarget | None:
    """Compute slow multi-day `(w_metal, w_kryptonite, w_spice)` target from trailing hub-ledger hours."""
    eff_now = _finite(now_ts)
    hl = max(1.0, _nonneg(half_life_hours) or VALUE_PLAN_HALF_LIFE_HOURS)
    fwd = _nonneg(forward_hours)
    ev_horizon = _nonneg(event_horizon_hours) if event_horizon_hours is not None else fwd
    prior_w = _nonneg(prior_hours)
    lookback_s = max(3600.0, (_nonneg(lookback_hours) or VALUE_PLAN_LOOKBACK_HOURS) * 3600.0)
    eff_gamma = max(0.0, _finite(gamma))
    tau_s = hl * 3600.0 / math.log(2.0)

    w_obs = 0.0
    u_obs: dict[str, float] = dict.fromkeys(STARBASE_RESOURCE_KEYS, 0.0)
    n_complete = 0
    n_active = 0
    for h in hours:
        if not bool(h.complete):
            continue
        b_end = _finite(h.bucket_end)
        if b_end > eff_now + 1.0:
            continue
        age = max(0.0, eff_now - b_end)
        if age > lookback_s:
            continue
        n_complete += 1
        st_map = h.effective_stock_end
        fl_map = h.realized_net_for_ships_per_hour
        st_vals = {rk: _nonneg(st_map.get(rk)) if isinstance(st_map, Mapping) else 0.0 for rk in STARBASE_RESOURCE_KEYS}
        if sum(st_vals.values()) < max(0.0, min_active_stock):
            continue
        fl_vals = {rk: _nonneg(fl_map.get(rk)) if isinstance(fl_map, Mapping) else 0.0 for rk in STARBASE_RESOURCE_KEYS}
        b_events: Sequence[Mapping[str, object]] | None = None
        if isinstance(event_inflows_by_bucket, Mapping) and event_inflows_by_bucket:
            b_end_i = int(round(b_end))
            b_events = event_inflows_by_bucket.get(b_end_i)
            if b_events is None:
                b_events = event_inflows_by_bucket.get(b_end_i - 3600)
        wt = math.exp(-age / tau_s)
        w_obs += wt
        n_active += 1
        for rk in STARBASE_RESOURCE_KEYS:
            proj_fl = _projected_bucket_flow(fl_vals[rk], rk, b_events, now_ts=eff_now, fwd_h=fwd, horizon_h=ev_horizon)
            u_obs[rk] += wt * (st_vals[rk] + proj_fl) / float(STARBASE_RECIPE_COST[rk])

    if n_active < max(1, int(min_active_hours)) or w_obs <= 0.0:
        return None
    obs_mean = {rk: u_obs[rk] / w_obs for rk in STARBASE_RESOURCE_KEYS}
    u_ref = max(_UNIT_EPS, 0.5 * (obs_mean["metal"] + obs_mean["kryptonite"]))
    prior = {"metal": u_ref, "kryptonite": u_ref, "spice": max(obs_mean["spice"], 2.5 * u_ref)}
    denom = w_obs + prior_w
    units = {rk: max(_UNIT_EPS, (u_obs[rk] + prior_w * prior[rk]) / denom) for rk in STARBASE_RESOURCE_KEYS}
    binding = min(STARBASE_RESOURCE_KEYS, key=lambda rk: (units[rk], STARBASE_RESOURCE_KEYS.index(rk)))
    u_min = units[binding]
    raw = {
        rk: (_METAL_RECIPE / float(STARBASE_RECIPE_COST[rk])) * ((units[rk] / u_min) ** (-eff_gamma))
        for rk in STARBASE_RESOURCE_KEYS
    }
    top = max(raw["metal"], raw["kryptonite"], raw["spice"], _UNIT_EPS)
    w123 = (round(raw["metal"] / top, 6), round(raw["kryptonite"] / top, 6), round(raw["spice"] / top, 6))
    return SlowHubTarget(
        w123=w123,
        binding=binding,
        supply_units=units,
        active_hours=n_active,
        complete_hours=n_complete,
    )


def smooth_value_plan_prices(
    prev: ValuePlanSmoothState | None,
    raw_target4: Sequence[float],
    *,
    now_ts: float,
    half_life_hours: float = VALUE_PLAN_HALF_LIFE_HOURS,
) -> tuple[tuple[float, float, float, float], ValuePlanSmoothState]:
    """Apply time-based log-EMA (`alpha = 1 - 2^(-dt/hl)`) across all 4 weights `(pig, M, K, S)`."""
    parsed_tgt = _parse_vec4(raw_target4)
    if parsed_tgt is None:
        parsed_tgt = (0.5, 0.666667, 1.0, 0.2)
    top_t = max(parsed_tgt[1], parsed_tgt[2], parsed_tgt[3], _UNIT_EPS)
    tgt = (
        round(parsed_tgt[0] / top_t, 6),
        round(parsed_tgt[1] / top_t, 6),
        round(parsed_tgt[2] / top_t, 6),
        round(parsed_tgt[3] / top_t, 6),
    )
    eff_now = _finite(now_ts)
    hl = max(1.0, _nonneg(half_life_hours) or VALUE_PLAN_HALF_LIFE_HOURS)
    if prev is None:
        st = ValuePlanSmoothState(prices=tgt, raw_target=tgt, last_update_ts=eff_now, alpha=1.0, half_life_hours=hl)
        return tgt, st
    dt_s = eff_now - prev.last_update_ts
    if dt_s <= 0.0:
        st = ValuePlanSmoothState(
            prices=prev.prices,
            raw_target=tgt,
            last_update_ts=prev.last_update_ts,
            alpha=0.0,
            half_life_hours=hl,
        )
        return prev.prices, st
    alpha = 1.0 - math.pow(2.0, -dt_s / (hl * 3600.0))
    blended = [
        math.exp((1.0 - alpha) * math.log(max(_LOG_FLOOR, p)) + alpha * math.log(max(_LOG_FLOOR, t)))
        if (p > 0.0 or t > 0.0)
        else 0.0
        for p, t in zip(prev.prices, tgt, strict=True)
    ]
    top_b = max(blended[1], blended[2], blended[3], _UNIT_EPS)
    final4 = (
        round(blended[0] / top_b, 6),
        round(blended[1] / top_b, 6),
        round(blended[2] / top_b, 6),
        round(blended[3] / top_b, 6),
    )
    st = ValuePlanSmoothState(prices=final4, raw_target=tgt, last_update_ts=eff_now, alpha=alpha, half_life_hours=hl)
    return final4, st


__all__ = [
    "VALUE_PLAN_FORWARD_HOURS",
    "VALUE_PLAN_GAMMA",
    "VALUE_PLAN_HALF_LIFE_HOURS",
    "VALUE_PLAN_LOOKBACK_HOURS",
    "VALUE_PLAN_META_KEY",
    "VALUE_PLAN_MIN_ACTIVE_HOURS",
    "VALUE_PLAN_MIN_ACTIVE_STOCK",
    "VALUE_PLAN_PRIOR_HOURS",
    "VALUE_PLAN_STATE_META_KEY",
    "SlowHubHourLike",
    "SlowHubTarget",
    "ValuePlanResult",
    "ValuePlanSmoothState",
    "compute_slow_hub_target_w123",
    "smooth_value_plan_prices",
    "value_plan_smooth_state_from_mapping",
]
