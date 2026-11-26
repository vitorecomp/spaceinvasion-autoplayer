"""Weighted Metal-equivalent view-price scaling helper for `_view_price.py` (stdlib only)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math

from backend.core.coercion import coerce_finite_float
from backend.core.starbase_value import (
    RESOURCE_KEYS,
    StarbaseValueWeights,
    coerce_resource_weights,
    weighted_resource_value,
)

MIN_WEIGHTED_VIEW_PRICE_RES: float = 500.0


def _raid_stats_from_source(state_or_stats: object) -> Mapping[str, object]:
    if isinstance(state_or_stats, Mapping):
        return state_or_stats
    rs = getattr(state_or_stats, "raid_stats", None)
    return rs if isinstance(rs, Mapping) else {}


def _extract_fleet_loot_totals(state_or_stats: object) -> tuple[float, float, float, float]:
    rs = _raid_stats_from_source(state_or_stats)
    totals = [0.0, 0.0, 0.0, 0.0]
    raw_battles = rs.get("battle_reports")
    if isinstance(raw_battles, Sequence) and not isinstance(raw_battles, (str, bytes)):
        for row in raw_battles:
            if not isinstance(row, Mapping):
                continue
            won_v = row.get("won")
            is_win = bool(won_v) if won_v is not None else str(row.get("outcome") or "").strip().lower() == "win"
            if not is_win:
                continue
            raw_l = row.get("loot")
            lmap: Mapping[str, object] = raw_l if isinstance(raw_l, Mapping) else row
            for idx, rk in enumerate(RESOURCE_KEYS):
                totals[idx] += max(0.0, coerce_finite_float(lmap.get(rk), 0.0))
    raw_rec = rs.get("recycle_reports")
    if isinstance(raw_rec, Sequence) and not isinstance(raw_rec, (str, bytes)):
        for row in raw_rec:
            if not isinstance(row, Mapping):
                continue
            raw_r = row.get("resources")
            rmap: Mapping[str, object] = raw_r if isinstance(raw_r, Mapping) else row
            for idx, rk in enumerate(RESOURCE_KEYS):
                val = coerce_finite_float(rmap.get(rk), -1.0)
                if val < 0.0:
                    val = coerce_finite_float(rmap.get(f"harvested_{rk}"), 0.0)
                totals[idx] += max(0.0, val)
    return (totals[0], totals[1], totals[2], totals[3])


def view_price_weight_scale(
    state_or_stats: object,
    resource_weights: StarbaseValueWeights | Mapping[str, float] | Sequence[float] | None,
) -> float:
    """Return dimensionless weighted-to-raw loot scale factor (exact `1.0` when `resource_weights` is `None`/neutral)."""
    w = coerce_resource_weights(resource_weights)
    if w is None:
        return 1.0
    if w.pig_iron == 1.0 and w.metal == 1.0 and w.kryptonite == 1.0 and w.spice == 1.0:
        return 1.0
    totals = _extract_fleet_loot_totals(state_or_stats)
    raw_sum = sum(totals)
    if raw_sum > 0.0:
        weighted_sum = weighted_resource_value(totals, w)
        if weighted_sum > 0.0 and math.isfinite(weighted_sum):
            return max(0.05, min(3.0, weighted_sum / raw_sum))
    avg_w = (w.pig_iron + w.metal + w.kryptonite + w.spice) / 4.0
    return max(0.05, min(3.0, avg_w))


def scale_view_price_res(
    raw_price: int | float,
    state_or_stats: object,
    resource_weights: StarbaseValueWeights | Mapping[str, float] | Sequence[float] | None,
    *,
    min_raw_price: float,
    max_price: float,
) -> int:
    """Convert raw `view_price_res` into weighted Metal-equivalent units when `resource_weights` is supplied."""
    if resource_weights is None:
        return int(round(float(raw_price)))
    scale = view_price_weight_scale(state_or_stats, resource_weights)
    if abs(scale - 1.0) <= 1e-9:
        return int(round(float(raw_price)))
    floor_v = max(MIN_WEIGHTED_VIEW_PRICE_RES, float(min_raw_price) * min(1.0, scale))
    scaled = max(floor_v, min(float(max_price), float(raw_price) * scale))
    return int(round(scaled))


__all__ = [
    "MIN_WEIGHTED_VIEW_PRICE_RES",
    "scale_view_price_res",
    "view_price_weight_scale",
]
