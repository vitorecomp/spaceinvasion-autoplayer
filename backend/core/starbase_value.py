"""Pure stdlib Starbase marginal-output resource valuation weights.

Computes Metal-normalized marginal Imperial starbase (`s16`, 3M Metal : 2M Kryptonite : 0.5M Spice)
resource weights `(w_pig, w_metal=1.0, w_kryptonite, w_spice)` from hub stock, expected inflow over
an evaluation window `W_h`, empire Pig-to-Metal furnace saturation, and unmet colony P0/P1 demand
above hub lendable stock.

Zero imports from other `backend.*` packages so every layer (`core`, `combat`, `planner`, `runtime`,
`scripts`) can consume weights and `weighted_resource_value` without layering violations.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import math

RESOURCE_KEYS: tuple[str, str, str, str] = ("pig_iron", "metal", "kryptonite", "spice")
STARBASE_RESOURCE_KEYS: tuple[str, str, str] = ("metal", "kryptonite", "spice")

STARBASE_RECIPE_COST: dict[str, int] = {
    "pig_iron": 0,
    "metal": 3_000_000,
    "kryptonite": 2_000_000,
    "spice": 500_000,
}

NEUTRAL_RESOURCE_WEIGHTS: dict[str, float] = {
    "pig_iron": 1.0,
    "metal": 1.0,
    "kryptonite": 1.0,
    "spice": 1.0,
}

STARBASE_VALUE_GAMMA: float = 8.0
STARBASE_VALUE_WEIGHT_CAP: float = 3.0
STARBASE_VALUE_WEIGHT_FLOORS: dict[str, float] = {
    "metal": 0.05,
    "kryptonite": 0.05,
    "spice": 0.02,
}
STARBASE_VALUE_HYSTERESIS_DEADBAND: float = 0.05
STARBASE_VALUE_HYSTERESIS_ALPHA: float = 0.35
DEFAULT_STARBASE_WINDOW_HOURS: float = 168.0
_SUPPLY_EPS: float = 1.0
_LOG_EXP_CLAMP: float = 60.0


def _clean_nonneg_float(value: object, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        val = float(value)
        return val if (math.isfinite(val) and val >= 0.0) else default
    if isinstance(value, str):
        try:
            val = float(value.strip())
        except ValueError:
            return default
        return val if (math.isfinite(val) and val >= 0.0) else default
    return default


def _extract_bundle_4(raw: object) -> tuple[float, float, float, float]:
    """Extract non-negative `(pig_iron, metal, kryptonite, spice)` floats from mapping, sequence, or dataclass."""
    if raw is None:
        return (0.0, 0.0, 0.0, 0.0)
    if isinstance(raw, StarbaseValueWeights):
        return raw.as_tuple()
    if isinstance(raw, Mapping):
        return tuple(_clean_nonneg_float(raw.get(rk), 0.0) for rk in RESOURCE_KEYS)  # type: ignore[return-value]
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes, bytearray)) and len(raw) == 4:
        return tuple(_clean_nonneg_float(raw[i], 0.0) for i in range(4))  # type: ignore[return-value]
    return tuple(_clean_nonneg_float(getattr(raw, rk, 0.0), 0.0) for rk in RESOURCE_KEYS)  # type: ignore[return-value]


@dataclass(frozen=True)
class StarbaseValueWeights:
    """Metal-normalized resource weights (`metal = 1.0` when active; `1:1:1:1` when inactive/neutral)."""

    pig_iron: float = 1.0
    metal: float = 1.0
    kryptonite: float = 1.0
    spice: float = 1.0

    def as_mapping(self) -> dict[str, float]:
        """Return exact 4-key weight mapping (`pig_iron`, `metal`, `kryptonite`, `spice`)."""
        return {
            "pig_iron": float(self.pig_iron),
            "metal": float(self.metal),
            "kryptonite": float(self.kryptonite),
            "spice": float(self.spice),
        }

    def as_tuple(self) -> tuple[float, float, float, float]:
        """Return ordered `(pig_iron, metal, kryptonite, spice)` weight tuple."""
        return (float(self.pig_iron), float(self.metal), float(self.kryptonite), float(self.spice))

    def value_of(self, resources: object) -> float:
        """Return dot product `sum_q w_q * resources_q`."""
        return weighted_resource_value(resources, self)


NEUTRAL_WEIGHTS: StarbaseValueWeights = StarbaseValueWeights(1.0, 1.0, 1.0, 1.0)


@dataclass(frozen=True)
class StarbaseValueResult:
    """Full output of `starbase_value_weights` with diagnostics and Pig-smelt saturation share."""

    weights: StarbaseValueWeights
    pig_spend_weight: float
    active: bool
    smeltable_share: float
    window_hours: float
    meta: dict[str, object] = field(default_factory=dict)


def coerce_resource_weights(
    resource_weights: StarbaseValueWeights | Mapping[str, float] | Sequence[float] | None,
) -> StarbaseValueWeights | None:
    """Coerce mapping, 4-sequence, or `StarbaseValueWeights` into normalized non-negative weights (or `None`)."""
    if resource_weights is None:
        return None
    if isinstance(resource_weights, StarbaseValueWeights):
        vals = resource_weights.as_tuple()
    elif isinstance(resource_weights, Mapping):
        raw_vals = [resource_weights.get(rk) for rk in RESOURCE_KEYS]
        if any(v is None or isinstance(v, bool) for v in raw_vals):
            return None
        vals = tuple(_clean_nonneg_float(v, -1.0) for v in raw_vals)  # type: ignore[assignment]
    elif (
        isinstance(resource_weights, Sequence)
        and not isinstance(resource_weights, (str, bytes, bytearray))
        and len(resource_weights) == 4
    ):
        vals = tuple(_clean_nonneg_float(v, -1.0) for v in resource_weights)  # type: ignore[assignment]
    else:
        return None
    if any(v < 0.0 or not math.isfinite(v) for v in vals):
        return None
    if max(vals) <= 0.0:
        return None
    return StarbaseValueWeights(pig_iron=vals[0], metal=vals[1], kryptonite=vals[2], spice=vals[3])


def weighted_resource_value(
    resources: object,
    resource_weights: StarbaseValueWeights | Mapping[str, float] | Sequence[float] | None = None,
) -> float:
    """Return weighted sum of `(pig_iron, metal, kryptonite, spice)`; unweighted 1:1:1:1 sum when weights are `None`."""
    p, m, k, s = _extract_bundle_4(resources)
    if resource_weights is None:
        return p + m + k + s
    w = coerce_resource_weights(resource_weights)
    if w is None:
        return p + m + k + s
    return w.pig_iron * p + w.metal * m + w.kryptonite * k + w.spice * s


def _clamp_ratio_power(ratio: float, gamma: float) -> float:
    safe_r = max(1e-12, float(ratio))
    exponent = max(-_LOG_EXP_CLAMP, min(_LOG_EXP_CLAMP, -float(gamma) * math.log(safe_r)))
    return math.exp(exponent)


def _apply_hysteresis(
    raw: StarbaseValueWeights,
    prev_raw: StarbaseValueWeights | Mapping[str, float] | Sequence[float] | None,
    *,
    weight_cap: float,
    deadband: float,
    alpha: float,
    k_sat: bool = False,
    s_sat: bool = False,
) -> tuple[StarbaseValueWeights, bool, bool]:
    prev = coerce_resource_weights(prev_raw)
    if prev is None or prev.metal <= 0.0:
        return raw, False, False
    scale = prev.metal
    pm, pp, pk, ps = 1.0, prev.pig_iron / scale, prev.kryptonite / scale, prev.spice / scale
    db = max(0.0, float(deadband))
    force_zero = (k_sat and pk > 0.0) or (s_sat and ps > 0.0)
    within = (
        not force_zero
        and abs(raw.pig_iron - pp) <= db * max(1.0, pp)
        and abs(raw.kryptonite - pk) <= db * max(1.0, pk)
        and abs(raw.spice - ps) <= db * max(1.0, ps)
    )
    if within:
        return (
            StarbaseValueWeights(pig_iron=round(pp, 6), metal=pm, kryptonite=round(pk, 6), spice=round(ps, 6)),
            False,
            True,
        )

    a = max(0.0, min(1.0, float(alpha)))
    bp = max(0.0, min(0.5, a * raw.pig_iron + (1.0 - a) * pp))
    if raw.pig_iron <= 0.0 and bp < 1e-4:
        bp = 0.0
    bk = (
        0.0
        if k_sat
        else max(STARBASE_VALUE_WEIGHT_FLOORS["kryptonite"], min(weight_cap, a * raw.kryptonite + (1.0 - a) * pk))
    )
    bs = 0.0 if s_sat else max(STARBASE_VALUE_WEIGHT_FLOORS["spice"], min(weight_cap, a * raw.spice + (1.0 - a) * ps))
    return (
        StarbaseValueWeights(pig_iron=round(bp, 6), metal=1.0, kryptonite=round(bk, 6), spice=round(bs, 6)),
        True,
        False,
    )


def _compute_raw_starbase_weights(
    *,
    eff_w: float,
    hub_stock: object,
    hub_inflow_per_hour: object,
    empire_gross_pig_per_hour: float,
    empire_furnace_pig_cap_per_hour: float,
    empire_spare_pig_stock: float,
    colony_p01_need: object,
    hub_lendable: object,
    empire_stock: object,
    remaining_starbase_cap: int | None,
    gamma: float,
    weight_cap: float,
) -> tuple[StarbaseValueWeights, float, bool, bool, dict[str, object]]:
    _, stock_m, stock_k, stock_s = _extract_bundle_4(hub_stock)
    _, inflow_m, inflow_k, inflow_s = _extract_bundle_4(hub_inflow_per_hour)
    _, need_m, need_k, need_s = _extract_bundle_4(colony_p01_need)
    _, lend_m, lend_k, lend_s = _extract_bundle_4(hub_lendable)

    unmet = {
        "metal": max(0.0, need_m - lend_m),
        "kryptonite": max(0.0, need_k - lend_k),
        "spice": max(0.0, need_s - lend_s),
    }
    effective_supply = {
        "metal": max(_SUPPLY_EPS, stock_m + inflow_m * eff_w - unmet["metal"]),
        "kryptonite": max(_SUPPLY_EPS, stock_k + inflow_k * eff_w - unmet["kryptonite"]),
        "spice": max(_SUPPLY_EPS, stock_s + inflow_s * eff_w - unmet["spice"]),
    }
    units = {rk: effective_supply[rk] / float(STARBASE_RECIPE_COST[rk]) for rk in STARBASE_RESOURCE_KEYS}
    binding_res = min(STARBASE_RESOURCE_KEYS, key=lambda rk: units[rk])

    eff_gamma = max(0.0, _clean_nonneg_float(gamma, STARBASE_VALUE_GAMMA))
    u_m = max(1e-18, units["metal"])
    raw_k = (float(STARBASE_RECIPE_COST["metal"]) / float(STARBASE_RECIPE_COST["kryptonite"])) * _clamp_ratio_power(
        units["kryptonite"] / u_m, eff_gamma
    )
    raw_s = (float(STARBASE_RECIPE_COST["metal"]) / float(STARBASE_RECIPE_COST["spice"])) * _clamp_ratio_power(
        units["spice"] / u_m, eff_gamma
    )
    k_sat = s_sat = False
    cap_rem: int | None = None
    if remaining_starbase_cap is not None and not isinstance(remaining_starbase_cap, bool):
        cap_rem = max(0, int(remaining_starbase_cap))
        _, _, emp_k, emp_s = _extract_bundle_4(empire_stock if empire_stock is not None else hub_stock)
        k_sat = emp_k >= float(cap_rem) * float(STARBASE_RECIPE_COST["kryptonite"])
        s_sat = emp_s >= float(cap_rem) * float(STARBASE_RECIPE_COST["spice"])
    w_k = 0.0 if k_sat else max(STARBASE_VALUE_WEIGHT_FLOORS["kryptonite"], min(weight_cap, raw_k))
    w_s = 0.0 if s_sat else max(STARBASE_VALUE_WEIGHT_FLOORS["spice"], min(weight_cap, raw_s))

    furn_cap = _clean_nonneg_float(empire_furnace_pig_cap_per_hour, 0.0)
    gross_pig = _clean_nonneg_float(empire_gross_pig_per_hour, 0.0)
    spare_pig = _clean_nonneg_float(empire_spare_pig_stock, 0.0)
    if furn_cap > 0.0:
        if eff_w > 0.0:
            cap_window = furn_cap * eff_w
            smeltable_share = max(0.0, min(1.0, (cap_window - (gross_pig * eff_w + spare_pig)) / cap_window))
        else:
            smeltable_share = max(0.0, min(1.0, (furn_cap - gross_pig) / furn_cap))
    else:
        smeltable_share = 0.0

    raw_weights = StarbaseValueWeights(
        pig_iron=round(0.5 * smeltable_share, 6),
        metal=1.0,
        kryptonite=round(w_k, 6),
        spice=round(w_s, 6),
    )
    meta: dict[str, object] = {
        "binding_resource": binding_res,
        "effective_supply": {rk: round(effective_supply[rk], 2) for rk in STARBASE_RESOURCE_KEYS},
        "starbase_units": {rk: round(units[rk], 4) for rk in STARBASE_RESOURCE_KEYS},
        "unmet_colony_p01": {rk: round(unmet[rk], 2) for rk in STARBASE_RESOURCE_KEYS},
        "raw_weights": raw_weights.as_mapping(),
        "kryptonite_cap_saturated": k_sat,
        "spice_cap_saturated": s_sat,
        "remaining_starbase_cap": cap_rem,
    }
    return raw_weights, smeltable_share, k_sat, s_sat, meta


def starbase_value_weights(
    *,
    enabled: bool = True,
    starbase_unlocked: bool = True,
    has_hub: bool = True,
    hub_stock: object = None,
    hub_inflow_per_hour: object = None,
    window_hours: float | None = None,
    empire_gross_pig_per_hour: float = 0.0,
    empire_furnace_pig_cap_per_hour: float = 0.0,
    empire_spare_pig_stock: float = 0.0,
    colony_p01_need: object = None,
    hub_lendable: object = None,
    empire_stock: object = None,
    remaining_starbase_cap: int | None = None,
    prev_weights: StarbaseValueWeights | Mapping[str, float] | Sequence[float] | None = None,
    gamma: float = STARBASE_VALUE_GAMMA,
    weight_cap: float = STARBASE_VALUE_WEIGHT_CAP,
    deadband: float = STARBASE_VALUE_HYSTERESIS_DEADBAND,
    alpha: float = STARBASE_VALUE_HYSTERESIS_ALPHA,
) -> StarbaseValueResult:
    """Compute Metal-normalized Starbase scarcity weights and Pig furnace saturation share."""
    eff_w = (
        float(window_hours)
        if (
            window_hours is not None
            and not isinstance(window_hours, bool)
            and math.isfinite(window_hours)
            and float(window_hours) >= 0.0
        )
        else DEFAULT_STARBASE_WINDOW_HOURS
    )
    if not enabled or not starbase_unlocked or not has_hub:
        reason = "disabled" if not enabled else ("pre_unlock" if not starbase_unlocked else "no_hub")
        return StarbaseValueResult(
            weights=NEUTRAL_WEIGHTS,
            pig_spend_weight=1.0,
            active=False,
            smeltable_share=1.0,
            window_hours=eff_w,
            meta={"reason": reason},
        )
    eff_cap = max(1.0, _clean_nonneg_float(weight_cap, STARBASE_VALUE_WEIGHT_CAP))
    raw_weights, smeltable_share, k_sat, s_sat, meta = _compute_raw_starbase_weights(
        eff_w=eff_w,
        hub_stock=hub_stock,
        hub_inflow_per_hour=hub_inflow_per_hour,
        empire_gross_pig_per_hour=empire_gross_pig_per_hour,
        empire_furnace_pig_cap_per_hour=empire_furnace_pig_cap_per_hour,
        empire_spare_pig_stock=empire_spare_pig_stock,
        colony_p01_need=colony_p01_need,
        hub_lendable=hub_lendable,
        empire_stock=empire_stock,
        remaining_starbase_cap=remaining_starbase_cap,
        gamma=gamma,
        weight_cap=eff_cap,
    )
    final_weights, blended, deadband_held = _apply_hysteresis(
        raw_weights,
        prev_weights,
        weight_cap=eff_cap,
        deadband=deadband,
        alpha=alpha,
        k_sat=k_sat,
        s_sat=s_sat,
    )
    meta["blended_with_previous"] = blended
    meta["deadband_held"] = deadband_held
    return StarbaseValueResult(
        weights=final_weights,
        pig_spend_weight=final_weights.pig_iron,
        active=True,
        smeltable_share=round(smeltable_share, 6),
        window_hours=eff_w,
        meta=meta,
    )


__all__ = [
    "DEFAULT_STARBASE_WINDOW_HOURS",
    "NEUTRAL_RESOURCE_WEIGHTS",
    "NEUTRAL_WEIGHTS",
    "RESOURCE_KEYS",
    "STARBASE_RECIPE_COST",
    "STARBASE_RESOURCE_KEYS",
    "STARBASE_VALUE_GAMMA",
    "STARBASE_VALUE_HYSTERESIS_ALPHA",
    "STARBASE_VALUE_HYSTERESIS_DEADBAND",
    "STARBASE_VALUE_WEIGHT_CAP",
    "STARBASE_VALUE_WEIGHT_FLOORS",
    "StarbaseValueResult",
    "StarbaseValueWeights",
    "coerce_resource_weights",
    "starbase_value_weights",
    "weighted_resource_value",
]
