"""Precomputed per-plan `open_price` evaluation helpers for high-frequency raid and spy loops."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import math

from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.model import GameState, Resources
from backend.core.open_price import (
    OpenPriceVerdict,
    extract_open_price_economics,
    fleet_open_price_res,
    format_open_price_hold_reason,
    resolve_open_price_weights,
    resolve_spy_conversion_rates,
)
from backend.core.starbase_value import StarbaseValueWeights, weighted_resource_value
from backend.planner.heuristics._common import _safe_strategy_int
from backend.planner.heuristics._fleet_context import _FleetContext


@dataclass(frozen=True)
class _OpenPriceFastContext:
    """Precomputed per-plan `open_price` parameters shared across thousands of raid/spy checks."""

    miner_spec: int
    global_exempt_attack: bool
    global_exempt_spy: bool
    hostile_locked_pids: frozenset[int]
    active: bool
    window_label: str
    attack_price_wtd: float
    spy_price_wtd: float
    weights: StarbaseValueWeights
    w_p: float
    w_m: float
    w_k: float
    w_s: float
    conv_u: float
    conv_r: float
    overall_avg_wtd: float
    overall_avg_raw: float
    exempt_verdict: OpenPriceVerdict


def _weighted_4_fast(p: int, m: int, k: int, s: int, op_ctx: _OpenPriceFastContext) -> float:
    if p < 10**290 and m < 10**290 and k < 10**290 and s < 10**290:
        return op_ctx.w_p * p + op_ctx.w_m * m + op_ctx.w_k * k + op_ctx.w_s * s
    return weighted_resource_value((p, m, k, s), op_ctx.weights)


def build_open_price_fast_context(
    state: GameState,
    ctx: _FleetContext,
    *,
    night_pricing: bool | None = None,
) -> _OpenPriceFastContext:
    """Precompute `open_price` weights, thresholds, conversion rates, and exemptions once per plan."""
    eff_now = float(ctx.ref_now)
    atk_price, win_label, active = fleet_open_price_res(state, "ATTACK", now_ts=eff_now, night_pricing=night_pricing)
    spy_price, _, _ = fleet_open_price_res(state, "SPY", now_ts=eff_now, night_pricing=night_pricing)
    weights = resolve_open_price_weights(state)
    conv_u, conv_r = resolve_spy_conversion_rates(state)
    econ = extract_open_price_economics(state)
    avg_wtd = coerce_finite_float(econ.get("avg_battle_loot_wtd"), 0.0)
    avg_raw = coerce_finite_float(econ.get("avg_battle_loot_raw"), 0.0)
    if avg_wtd <= 0.0:
        rs = state.raid_stats if isinstance(state.raid_stats, Mapping) else {}
        ov = rs.get("overall") if isinstance(rs, Mapping) else None
        avg_l = ov.get("avg_loot") if isinstance(ov, Mapping) else None
        if isinstance(avg_l, Mapping):
            raw_sum = float(
                sum(max(0, coerce_int(avg_l.get(rk), 0)) for rk in ("pig_iron", "metal", "kryptonite", "spice"))
            )
            if raw_sum > 0.0:
                avg_wtd, avg_raw = weighted_resource_value(avg_l, weights), raw_sum
    tut_incomplete = bool(state.tutorial is not None and not state.tutorial.can_complete)
    miner_spec = min(100_000, max(0, _safe_strategy_int((getattr(state, "specs", None) or {}).get("miner", 0), 0)))
    return _OpenPriceFastContext(
        miner_spec=miner_spec,
        global_exempt_attack=bool(ctx.tutorial_fight_pending or tut_incomplete),
        global_exempt_spy=bool(ctx.tutorial_spy_pending or tut_incomplete),
        hostile_locked_pids=ctx.hostile_locked_pids,
        active=active,
        window_label=win_label,
        attack_price_wtd=atk_price,
        spy_price_wtd=spy_price,
        weights=weights,
        w_p=float(weights.pig_iron),
        w_m=float(weights.metal),
        w_k=float(weights.kryptonite),
        w_s=float(weights.spice),
        conv_u=conv_u,
        conv_r=conv_r,
        overall_avg_wtd=avg_wtd,
        overall_avg_raw=avg_raw,
        exempt_verdict=OpenPriceVerdict(
            allowed=True,
            exempt=True,
            active=False,
            window_label=win_label,
            open_price_wtd=0.0,
            value_wtd=0.0,
            value_raw=0.0,
        ),
    )


def eval_attack_open_price_hold_fast(
    op_ctx: _OpenPriceFastContext,
    *,
    planet_id: int,
    loot_t: tuple[int, int, int, int],
    raw_cargo_cap: int,
) -> str:
    """Fast exact-parity equivalent of `resolve_attack_open_price_hold` using precomputed `_OpenPriceFastContext`."""
    if (
        op_ctx.global_exempt_attack
        or not op_ctx.active
        or op_ctx.attack_price_wtd <= 0.0
        or planet_id in op_ctx.hostile_locked_pids
    ):
        return ""
    p = loot_t[0] if loot_t[0] > 0 else 0
    m = loot_t[1] if loot_t[1] > 0 else 0
    k = loot_t[2] if loot_t[2] > 0 else 0
    s = loot_t[3] if loot_t[3] > 0 else 0
    tot_raw = float(p + m + k + s)
    base_wtd = _weighted_4_fast(p, m, k, s, op_ctx) if tot_raw > 0.0 else 0.0
    cap = raw_cargo_cap
    if cap > 0 and op_ctx.miner_spec > 0:
        try:
            cap = int(cap * (1.0 + 0.05 * op_ctx.miner_spec))
        except OverflowError:
            cap = (cap * (100 + 5 * op_ctx.miner_spec)) // 100
    if cap > 0 and tot_raw > float(cap):
        scale = float(cap) / tot_raw
        val_wtd, val_raw = base_wtd * scale, float(cap)
    else:
        val_wtd, val_raw = base_wtd, tot_raw
    eff_wtd = val_wtd if (math.isfinite(val_wtd) and val_wtd > 0.0) else 0.0
    if eff_wtd > op_ctx.attack_price_wtd:
        return ""
    eff_raw = val_raw if (math.isfinite(val_raw) and val_raw > 0.0) else 0.0
    return format_open_price_hold_reason(
        open_price_wtd=op_ctx.attack_price_wtd,
        value_wtd=eff_wtd,
        value_raw=eff_raw,
        window_label=op_ctx.window_label,
    )


def eval_spy_open_price_fast(
    op_ctx: _OpenPriceFastContext,
    *,
    probe_pid: int,
    raw: Mapping[str, object],
    plunder_pct: int,
    is_respy: bool,
    spied_res: Resources | None = None,
    res: Resources | None = None,
) -> OpenPriceVerdict:
    """Fast exact-parity equivalent of `resolve_spy_open_price_verdict` using precomputed `_OpenPriceFastContext`."""
    if op_ctx.global_exempt_spy or probe_pid in op_ctx.hostile_locked_pids:
        return op_ctx.exempt_verdict
    conv = op_ctx.conv_r if is_respy else op_ctx.conv_u
    base_wtd = 0.0
    base_raw = 0.0
    found_base = False
    if is_respy and res is not None and spied_res is not None:
        pct = max(0.0, float(plunder_pct)) / 100.0
        eff_stock = res if not res.is_zero() else spied_res
        p = round(max(0, eff_stock.pig_iron) * pct)
        m = round(max(0, eff_stock.metal) * pct)
        k = round(max(0, eff_stock.kryptonite) * pct)
        s = round(max(0, eff_stock.spice) * pct)
        p_raw = float(max(0, p) + max(0, m) + max(0, k) + max(0, s))
        if p_raw > 0.0:
            base_wtd = _weighted_4_fast(max(0, p), max(0, m), max(0, k), max(0, s), op_ctx)
            base_raw = p_raw
            found_base = True
    if not found_base:
        avg_loot = raw.get("avg_attack_loot")
        if isinstance(avg_loot, Mapping):
            ap = max(0, coerce_int(avg_loot.get("pig_iron"), 0))
            am = max(0, coerce_int(avg_loot.get("metal"), 0))
            ak = max(0, coerce_int(avg_loot.get("kryptonite"), 0))
            as_ = max(0, coerce_int(avg_loot.get("spice"), 0))
            a_raw = float(ap + am + ak + as_)
            if a_raw > 0.0:
                base_wtd = _weighted_4_fast(ap, am, ak, as_, op_ctx)
                base_raw = a_raw
                found_base = True
    if not found_base and not is_respy:
        base_wtd, base_raw = op_ctx.overall_avg_wtd, op_ctx.overall_avg_raw
    eff_wtd = max(0.0, coerce_finite_float(conv * base_wtd, 0.0))
    eff_raw = max(0.0, coerce_finite_float(conv * base_raw, 0.0))
    price = op_ctx.spy_price_wtd
    if not op_ctx.active or price <= 0.0:
        return OpenPriceVerdict(True, False, op_ctx.active, op_ctx.window_label, price, eff_wtd, eff_raw)
    if eff_wtd > price:
        return OpenPriceVerdict(True, False, True, op_ctx.window_label, price, eff_wtd, eff_raw)
    return OpenPriceVerdict(
        False,
        False,
        True,
        op_ctx.window_label,
        price,
        eff_wtd,
        eff_raw,
        hold_reason=format_open_price_hold_reason(
            open_price_wtd=price, value_wtd=eff_wtd, value_raw=eff_raw, window_label=op_ctx.window_label
        ),
    )


__all__ = [
    "_OpenPriceFastContext",
    "build_open_price_fast_context",
    "eval_attack_open_price_hold_fast",
    "eval_spy_open_price_fast",
]
