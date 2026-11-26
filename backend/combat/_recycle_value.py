"""Per-resource debris extraction and Metal-equivalent recycle valuation helpers."""

from __future__ import annotations

from collections.abc import Mapping

from backend.core.catalog import safe_int
from backend.core.model import Resources
from backend.core.starbase_value import coerce_resource_weights, weighted_resource_value


def debris_known_resources(target: Mapping[str, object]) -> Resources:
    """Extract per-resource debris breakdown (`pig_iron`, `metal`, `kryptonite`, `spice`) from a target dict."""
    flat = Resources(
        pig_iron=max(0, safe_int(target.get("debris_pig_iron", 0), 0)),
        metal=max(0, safe_int(target.get("debris_metal", 0), 0)),
        kryptonite=max(0, safe_int(target.get("debris_kryptonite", 0), 0)),
        spice=max(0, safe_int(target.get("debris_spice", 0), 0)),
    )
    nested_raw = target.get("debris")
    if isinstance(nested_raw, Mapping):
        nested = Resources(
            pig_iron=max(0, safe_int(nested_raw.get("pig_iron", 0), 0)),
            metal=max(0, safe_int(nested_raw.get("metal", 0), 0)),
            kryptonite=max(0, safe_int(nested_raw.get("kryptonite", 0), 0)),
            spice=max(0, safe_int(nested_raw.get("spice", 0), 0)),
        )
        if nested.total() > flat.total():
            return nested
    return flat


def weighted_debris_value(
    *,
    known_debris: int,
    exp_rubble: int,
    debris_res: Resources | None = None,
    resource_weights: Mapping[str, float] | None = None,
) -> float:
    """Return weighted Metal-equivalent value of an expected recycler haul (`float(exp_rubble)` when neutral/None)."""
    w = coerce_resource_weights(resource_weights)
    if w is None or (w.pig_iron == 1.0 and w.metal == 1.0 and w.kryptonite == 1.0 and w.spice == 1.0):
        return float(max(0, int(exp_rubble)))
    if debris_res is not None and not debris_res.is_zero():
        denom = max(1, int(debris_res.total()))
        scale = min(1.0, float(max(0, int(exp_rubble))) / float(denom))
        return scale * weighted_resource_value(debris_res, w)
    if known_debris <= 0:
        # Unmeasured debris: scale expected rubble by mean of non-Pig rubble resources (Metal + Kryptonite).
        return float(max(0, int(exp_rubble))) * (0.5 * (w.metal + w.kryptonite))
    return float(max(0, int(exp_rubble))) * (0.5 * (w.metal + w.kryptonite))


__all__ = ["debris_known_resources", "weighted_debris_value"]
