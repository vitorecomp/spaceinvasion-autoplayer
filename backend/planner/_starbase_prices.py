"""Pure Starbase bottleneck pricing weights shared across planner rules and AI-Planner."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math

from backend.core.coercion import coerce_finite_float

type PriceVec4 = tuple[float, float, float, float]

STARBASE_RECIPE: PriceVec4 = (0.0, 3_000_000.0, 2_000_000.0, 500_000.0)
STARBASE_PRICE_GAMMA: float = 3.0
STARBASE_PRICE_BLEND: float = 0.5
STARBASE_PIG_METAL_RATIO: float = 0.5
STARBASE_RESERVE_GUARD_MAX_PIG_RATIO: float = 0.49
_RESOURCE_KEYS: tuple[str, str, str, str] = ("pig_iron", "metal", "kryptonite", "spice")
_SUPPLY_EPS: float = 1e-6


def coerce_price_vector(raw: object) -> PriceVec4 | None:
    """Coerce a stored 4-element resource weight vector from list/tuple/mapping, or return ``None``."""
    vals: list[float] | None = None
    if isinstance(raw, Mapping):
        vals = [coerce_finite_float(raw.get(rk), float("nan")) for rk in _RESOURCE_KEYS]
    elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes, bytearray)) and len(raw) == 4:
        vals = [coerce_finite_float(v, float("nan")) for v in raw]
    if not vals or any(not math.isfinite(v) or v < 0.0 for v in vals):
        return None
    if max(vals[1], vals[2], vals[3]) <= 0.0:
        return None
    return (float(vals[0]), float(vals[1]), float(vals[2]), float(vals[3]))


def prices_dict(weights: PriceVec4) -> dict[str, float]:
    """Serialize a 4-resource weight tuple into rounded ``{pig_iron, metal, kryptonite, spice}`` JSON."""
    return {rk: round(float(weights[idx]), 6) for idx, rk in enumerate(_RESOURCE_KEYS)}


def compute_starbase_price_vector(
    *,
    mined_pig_per_hour: float,
    b2_metal_cap_per_hour: float,
    kryptonite_per_hour: float,
    spice_per_hour: float,
    spare_pig_stock: float = 0.0,
    won_loot_24h_per_hour: PriceVec4 = (0.0, 0.0, 0.0, 0.0),
    prev_prices: object = None,
    gamma: float = STARBASE_PRICE_GAMMA,
    blend: float = STARBASE_PRICE_BLEND,
    build_pig_value: float = 0.0,
    hub_metal_reserve_shortfall: float = 0.0,
    blend_zero_pig: bool = False,
) -> tuple[PriceVec4, dict[str, object]]:
    """Compute bottleneck-weighted Starbase resource prices ``w = (w0, w1, w2, w3)`` with Pig value and blend."""
    pig_supply_hr = max(0.0, float(mined_pig_per_hour)) + max(0.0, float(spare_pig_stock)) / 24.0
    smelt_metal_hr = min(max(0.0, float(b2_metal_cap_per_hour)), 0.5 * pig_supply_hr)
    cap_pig = 2.0 * max(0.0, float(b2_metal_cap_per_hour))
    idle_drain = max(0.0, float(spare_pig_stock)) / 24.0
    headroom = (
        max(0.0, min(1.0, (cap_pig - max(0.0, float(mined_pig_per_hour)) - idle_drain) / max(cap_pig, 1.0)))
        if cap_pig > 0.0
        else 0.0
    )
    supply: PriceVec4 = (
        max(0.0, float(mined_pig_per_hour) - 2.0 * smelt_metal_hr) + max(0.0, float(won_loot_24h_per_hour[0])),
        smelt_metal_hr + max(0.0, float(won_loot_24h_per_hour[1])),
        max(0.0, float(kryptonite_per_hour)) + max(0.0, float(won_loot_24h_per_hour[2])),
        max(0.0, float(spice_per_hour)) + max(0.0, float(won_loot_24h_per_hour[3])),
    )
    u_vals = tuple(max(supply[q], _SUPPLY_EPS) / STARBASE_RECIPE[q] for q in (1, 2, 3))
    u_min = min(u_vals)
    r_vals = tuple(u_val / max(u_min, 1e-18) for u_val in u_vals)
    tilde = tuple((1.0 / STARBASE_RECIPE[q]) * (r_vals[q - 1] ** (-gamma)) for q in (1, 2, 3))
    t_max = max(tilde)
    raw_w123 = tuple(t / max(t_max, 1e-18) for t in tilde)
    w0_smelt = STARBASE_PIG_METAL_RATIO * raw_w123[0] * headroom if headroom > 0.0 else 0.0
    w0_build = max(0.0, float(build_pig_value))
    raw_w0 = max(w0_smelt, w0_build)
    reserve_shortfall = max(0.0, float(hub_metal_reserve_shortfall))
    if reserve_shortfall > 0.0:
        raw_w0 = min(raw_w0, STARBASE_RESERVE_GUARD_MAX_PIG_RATIO * raw_w123[0])
    raw_w: PriceVec4 = (raw_w0, raw_w123[0], raw_w123[1], raw_w123[2])
    prev_vec = coerce_price_vector(prev_prices)
    alpha = max(0.0, min(1.0, float(blend)))
    if prev_vec is not None and alpha < 1.0:
        b123 = tuple(alpha * raw_w[q] + (1.0 - alpha) * prev_vec[q] for q in (1, 2, 3))
        norm = max(max(b123), 1e-18)
        keep_pig = headroom > 0.0 or w0_build > 0.0 or bool(blend_zero_pig)
        b0 = (alpha * raw_w[0] + (1.0 - alpha) * prev_vec[0]) / norm if keep_pig else 0.0
        if reserve_shortfall > 0.0:
            b0 = min(b0, STARBASE_RESERVE_GUARD_MAX_PIG_RATIO * (b123[0] / norm))
        final_w: PriceVec4 = (b0, b123[0] / norm, b123[1] / norm, b123[2] / norm)
    else:
        final_w = raw_w
    potential_per_day = 24.0 * min(supply[q] / STARBASE_RECIPE[q] for q in (1, 2, 3))
    meta: dict[str, object] = {
        "supply_per_hour": {rk: round(supply[i], 2) for i, rk in enumerate(_RESOURCE_KEYS)},
        "pig_headroom": round(headroom, 6),
        "pig_build_value": round(w0_build, 6),
        "hub_metal_reserve_shortfall": round(reserve_shortfall, 2),
        "potential_starbases_per_day": round(max(0.0, potential_per_day), 4),
        "blended_with_previous": prev_vec is not None,
    }
    return final_w, meta


__all__ = [
    "STARBASE_PIG_METAL_RATIO",
    "STARBASE_PRICE_BLEND",
    "STARBASE_PRICE_GAMMA",
    "STARBASE_RECIPE",
    "STARBASE_RESERVE_GUARD_MAX_PIG_RATIO",
    "PriceVec4",
    "coerce_price_vector",
    "compute_starbase_price_vector",
    "prices_dict",
]
