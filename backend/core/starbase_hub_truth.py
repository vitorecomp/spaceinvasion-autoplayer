"""Hub-truth Starbase resource weights from hub stock plus trailing realized net-for-ships inflow.

The hub is where Imperial starbases (`s16`, 3M Metal : 2M Kryptonite : 0.5M Spice) are ordered. Gross empire
production overstates what reaches the yards: builds, research, and hub loans consume most of the Kryptonite
before any starbase can use it. This module values a unit of each resource by what the hub actually received
for ships over a trailing window (`stock change + ship spend`), projected `forward_hours` ahead and added to the
hub's current stock, using the same γ=3 bottleneck curve as the AI-Planner price engine.

Weights use the starbase-equivalent scale `w_q = (3M / recipe_q) * max(1, u_q / u_bind) ** -γ`: Metal is 1.0
when Metal binds and Kryptonite is 1.5 when Kryptonite binds, so one starbase share is always worth 3M M-eq.
The binding resource switches only after a challenger stays below `held / band` for `hold_seconds`.

Zero imports from other `backend.*` packages except `backend.core.starbase_value` (itself stdlib-only).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import math

from backend.core.starbase_value import (
    STARBASE_RECIPE_COST,
    STARBASE_RESOURCE_KEYS,
    STARBASE_VALUE_WEIGHT_CAP,
    StarbaseValueWeights,
)

HUB_TRUTH_META_KEY: str = "hub_truth"
HUB_TRUTH_FORWARD_HOURS: float = 6.0
HUB_TRUTH_TRAILING_HOURS: float = 12.0
HUB_TRUTH_MIN_COMPLETE_HOURS: int = 6
HUB_TRUTH_GAMMA: float = 3.0
HUB_TRUTH_SWITCH_BAND: float = 1.15
HUB_TRUTH_HOLD_SECONDS: float = 3600.0
_METAL_RECIPE: float = float(STARBASE_RECIPE_COST["metal"])
_UNIT_EPS: float = 1e-12


def _nonneg(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    val = float(value)
    return val if (math.isfinite(val) and val > 0.0) else 0.0


def _finite(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    val = float(value)
    return val if math.isfinite(val) else 0.0


def _bundle(raw: object) -> dict[str, float]:
    if isinstance(raw, Mapping):
        return {rk: _finite(raw.get(rk)) for rk in ("pig_iron", *STARBASE_RESOURCE_KEYS)}
    return {rk: _finite(getattr(raw, rk, 0.0)) for rk in ("pig_iron", *STARBASE_RESOURCE_KEYS)}


@dataclass(frozen=True)
class HubTruthHold:
    """Hysteresis state: held binding resource and a pending challenger with its first-seen timestamp."""

    binding: str = ""
    challenger: str = ""
    challenger_since_ts: float = 0.0
    last_flip_ts: float = 0.0

    def as_mapping(self) -> dict[str, object]:
        """Return a JSON-safe mapping for dashboards and persistence."""
        return {
            "binding": self.binding,
            "challenger": self.challenger,
            "challenger_since_ts": round(self.challenger_since_ts, 3),
            "last_flip_ts": round(self.last_flip_ts, 3),
        }


def hub_truth_hold_from_mapping(raw: object) -> HubTruthHold | None:
    """Rebuild a persisted `HubTruthHold`, or `None` when absent or malformed."""
    if not isinstance(raw, Mapping):
        return None
    binding = str(raw.get("binding") or "")
    if binding not in STARBASE_RESOURCE_KEYS:
        return None
    challenger = str(raw.get("challenger") or "")
    return HubTruthHold(
        binding=binding,
        challenger=challenger if challenger in STARBASE_RESOURCE_KEYS and challenger != binding else "",
        challenger_since_ts=_nonneg(raw.get("challenger_since_ts")),
        last_flip_ts=_nonneg(raw.get("last_flip_ts")),
    )


@dataclass(frozen=True)
class HubTruthResult:
    """Hub-truth weights (starbase-equivalent scale) with units, binding, and hysteresis diagnostics."""

    weights: StarbaseValueWeights
    binding: str
    raw_binding: str
    hold: HubTruthHold
    flipped: bool
    stock_units: dict[str, float]
    supply_units: dict[str, float]
    inflow_per_hour: dict[str, float]
    reserved: dict[str, float]
    in_flight: dict[str, float]
    pig_headroom: float
    pig_build_value: float
    meta: dict[str, object] = field(default_factory=dict)

    def price_vector(self) -> tuple[float, float, float, float]:
        """Return the AI-Planner max-normalized `(pig, metal, kryptonite, spice)` price vector."""
        w = self.weights
        top = max(w.metal, w.kryptonite, w.spice, _UNIT_EPS)
        return (w.pig_iron / top, w.metal / top, w.kryptonite / top, w.spice / top)

    def as_mapping(self) -> dict[str, object]:
        """Return JSON-safe dashboard diagnostics next to the weights."""
        return {
            "weights": self.weights.as_mapping(),
            "binding": self.binding,
            "raw_binding": self.raw_binding,
            "flipped": self.flipped,
            "hold": self.hold.as_mapping(),
            "stock_units": {k: round(v, 4) for k, v in self.stock_units.items()},
            "supply_units": {k: round(v, 4) for k, v in self.supply_units.items()},
            "inflow_per_hour": {k: round(v, 2) for k, v in self.inflow_per_hour.items()},
            "reserved": {k: round(v, 1) for k, v in self.reserved.items()},
            "in_flight": {k: round(v, 1) for k, v in self.in_flight.items()},
            "pig_headroom": round(self.pig_headroom, 6),
            "pig_build_value": round(self.pig_build_value, 6),
            **self.meta,
        }


def hub_truth_weights_from_raid_stats(raid_stats: object) -> tuple[StarbaseValueWeights, Mapping[str, object]] | None:
    """Return `(weights, payload)` from `raid_stats[HUB_TRUTH_META_KEY]`, or `None` when absent or malformed."""
    if not isinstance(raid_stats, Mapping):
        return None
    payload = raid_stats.get(HUB_TRUTH_META_KEY)
    if not isinstance(payload, Mapping):
        return None
    raw_w = payload.get("weights")
    if not isinstance(raw_w, Mapping):
        return None
    vals = {rk: _finite(raw_w.get(rk)) for rk in ("pig_iron", *STARBASE_RESOURCE_KEYS)}
    if any(v < 0.0 for v in vals.values()) or max(vals["metal"], vals["kryptonite"], vals["spice"]) <= 0.0:
        return None
    return StarbaseValueWeights(**vals), payload


def scale_to_metal_equivalent(price_vector: Sequence[float]) -> float:
    """Return the factor converting a max-normalized price vector to the starbase-equivalent (M-eq) scale."""
    if len(price_vector) != 4:
        return 1.0
    best_q, best_score = "metal", -1.0
    for idx, rk in enumerate(STARBASE_RESOURCE_KEYS, start=1):
        score = _nonneg(price_vector[idx]) * float(STARBASE_RECIPE_COST[rk])
        if score > best_score:
            best_q, best_score = rk, score
    w_bind = _nonneg(price_vector[STARBASE_RESOURCE_KEYS.index(best_q) + 1])
    if w_bind <= 0.0:
        return 1.0
    return (_METAL_RECIPE / float(STARBASE_RECIPE_COST[best_q])) / w_bind


def _advance_hold(
    prev: HubTruthHold | None,
    supply_units: Mapping[str, float],
    raw_binding: str,
    *,
    now_ts: float,
    band: float,
    hold_seconds: float,
) -> tuple[HubTruthHold, bool]:
    if prev is None or prev.binding not in STARBASE_RESOURCE_KEYS:
        return HubTruthHold(binding=raw_binding, last_flip_ts=now_ts), False
    if now_ts < max(prev.last_flip_ts, prev.challenger_since_ts):
        return prev, False
    if raw_binding == prev.binding:
        return HubTruthHold(binding=prev.binding, last_flip_ts=prev.last_flip_ts), False
    held_u = max(_UNIT_EPS, supply_units[prev.binding])
    beyond_band = supply_units[raw_binding] < held_u / max(1.0, band)
    if not beyond_band:
        return HubTruthHold(binding=prev.binding, last_flip_ts=prev.last_flip_ts), False
    since = prev.challenger_since_ts if prev.challenger == raw_binding and prev.challenger_since_ts > 0.0 else now_ts
    if now_ts - since >= max(0.0, hold_seconds):
        return HubTruthHold(binding=raw_binding, last_flip_ts=now_ts), True
    return (
        HubTruthHold(
            binding=prev.binding,
            challenger=raw_binding,
            challenger_since_ts=since,
            last_flip_ts=prev.last_flip_ts,
        ),
        False,
    )


def compute_hub_truth_weights(
    *,
    hub_stock: object,
    inflow_per_hour: object,
    now_ts: float,
    hub_reserved: object = None,
    hub_in_flight: object = None,
    prev_hold: HubTruthHold | None = None,
    pig_build_value: float = 0.0,
    pig_headroom: float = 0.0,
    forward_hours: float = HUB_TRUTH_FORWARD_HOURS,
    gamma: float = HUB_TRUTH_GAMMA,
    band: float = HUB_TRUTH_SWITCH_BAND,
    hold_seconds: float = HUB_TRUTH_HOLD_SECONDS,
    weight_cap: float = STARBASE_VALUE_WEIGHT_CAP,
) -> HubTruthResult:
    """Compute hub-truth starbase-equivalent weights from hub stock and realized net-for-ships inflow.

    Cargo riding in the hub's own standing-save or escape holds (`hub_in_flight`) counts as hub stock so
    save flights are neutral to both stock and inflow. Only effective hub stock above `hub_reserved` (the cost
    the starbase sink holds back for the hub's next planned build, research, and P1 ship steps) counts as supply.
    `pig_build_value` is Pig's building value per unit of Metal (`w_pig / w_metal`); Pig is worth
    `w_metal * max(pig_build_value, 0.5 * pig_headroom)`, so a K-binding hour with `pig_build_value < 0.5`
    keeps `2 * w_pig < w_metal` and never switches colony Blast furnaces off.
    """
    stock = _bundle(hub_stock)
    in_flight = (
        {rk: max(0.0, v) for rk, v in _bundle(hub_in_flight).items()}
        if hub_in_flight is not None
        else dict.fromkeys(("pig_iron", *STARBASE_RESOURCE_KEYS), 0.0)
    )
    reserved = (
        {rk: max(0.0, v) for rk, v in _bundle(hub_reserved).items()}
        if hub_reserved is not None
        else dict.fromkeys(("pig_iron", *STARBASE_RESOURCE_KEYS), 0.0)
    )
    inflow = _bundle(inflow_per_hour)
    fwd = _nonneg(forward_hours)
    eff_gamma = max(0.0, _finite(gamma))
    cap = max(1.0, _nonneg(weight_cap) or STARBASE_VALUE_WEIGHT_CAP)
    stock_units: dict[str, float] = {}
    supply_units: dict[str, float] = {}
    for rk in STARBASE_RESOURCE_KEYS:
        recipe = float(STARBASE_RECIPE_COST[rk])
        eff_stock = max(0.0, stock[rk]) + in_flight[rk]
        above = max(0.0, eff_stock - reserved[rk])
        stock_units[rk] = above / recipe
        supply_units[rk] = (above + max(0.0, inflow[rk]) * fwd) / recipe
    raw_binding = min(STARBASE_RESOURCE_KEYS, key=lambda rk: (supply_units[rk], STARBASE_RESOURCE_KEYS.index(rk)))
    hold, flipped = _advance_hold(
        prev_hold, supply_units, raw_binding, now_ts=_finite(now_ts), band=band, hold_seconds=hold_seconds
    )
    bind = hold.binding
    u_bind = max(_UNIT_EPS, supply_units[bind])
    w: dict[str, float] = {}
    for rk in STARBASE_RESOURCE_KEYS:
        base = _METAL_RECIPE / float(STARBASE_RECIPE_COST[rk])
        ratio = 1.0 if rk == bind else max(1.0, max(_UNIT_EPS, supply_units[rk]) / u_bind)
        w[rk] = min(cap, base * ratio ** (-eff_gamma))
    headroom = max(0.0, min(1.0, _finite(pig_headroom)))
    build_v = _nonneg(pig_build_value)
    w_metal_r = round(w["metal"], 6)
    pig_ratio = max(build_v, 0.5 * headroom)
    w_pig_r = round(min(cap, w["metal"] * pig_ratio), 6)
    if pig_ratio < 0.5 and w_metal_r > 0.0 and 2.0 * w_pig_r >= w_metal_r:
        w_pig_r = max(0.0, round(w_pig_r - 1e-6, 6))
    weights = StarbaseValueWeights(
        pig_iron=w_pig_r,
        metal=w_metal_r,
        kryptonite=round(w["kryptonite"], 6),
        spice=round(w["spice"], 6),
    )
    return HubTruthResult(
        weights=weights,
        binding=bind,
        raw_binding=raw_binding,
        hold=hold,
        flipped=flipped,
        stock_units=stock_units,
        supply_units=supply_units,
        inflow_per_hour={rk: inflow[rk] for rk in ("pig_iron", *STARBASE_RESOURCE_KEYS)},
        reserved=reserved,
        in_flight=in_flight,
        pig_headroom=headroom,
        pig_build_value=build_v,
        meta={"forward_hours": fwd, "gamma": eff_gamma, "band": band, "hold_seconds": hold_seconds},
    )


__all__ = [
    "HUB_TRUTH_FORWARD_HOURS",
    "HUB_TRUTH_GAMMA",
    "HUB_TRUTH_HOLD_SECONDS",
    "HUB_TRUTH_META_KEY",
    "HUB_TRUTH_MIN_COMPLETE_HOURS",
    "HUB_TRUTH_SWITCH_BAND",
    "HUB_TRUTH_TRAILING_HOURS",
    "HubTruthHold",
    "HubTruthResult",
    "compute_hub_truth_weights",
    "hub_truth_hold_from_mapping",
    "hub_truth_weights_from_raid_stats",
    "scale_to_metal_equivalent",
]
