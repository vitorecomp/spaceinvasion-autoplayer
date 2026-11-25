"""Resource-weight adapter for fleet-slot value gating backed by `backend.core.starbase_value`."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

from backend.core.coercion import coerce_finite_float
from backend.core.model import Resources
from backend.core.starbase_value import (
    NEUTRAL_RESOURCE_WEIGHTS as _STARBASE_NEUTRAL_RESOURCE_WEIGHTS,
)
from backend.core.starbase_value import (
    RESOURCE_KEYS as RESOURCE_WEIGHT_KEYS,
)
from backend.core.starbase_value import (
    weighted_resource_value as _starbase_weighted_resource_value,
)

NEUTRAL_RESOURCE_WEIGHTS: Mapping[str, float] = MappingProxyType(dict(_STARBASE_NEUTRAL_RESOURCE_WEIGHTS))


def normalize_resource_weights(resource_weights: Mapping[str, float] | None = None) -> dict[str, float]:
    """Return non-negative finite weights for `(pig_iron, metal, kryptonite, spice)` (`None` -> neutral 1.0)."""
    if resource_weights is None:
        return dict(NEUTRAL_RESOURCE_WEIGHTS)
    return {k: max(0.0, coerce_finite_float(resource_weights.get(k, 1.0), 1.0)) for k in RESOURCE_WEIGHT_KEYS}


def mean_resource_weight(resource_weights: Mapping[str, float] | None = None) -> float:
    """Return unweighted mean of the four active resource weights (used for legacy scalar fallback rows)."""
    weights = normalize_resource_weights(resource_weights)
    return sum(weights.values()) / float(len(RESOURCE_WEIGHT_KEYS))


def weighted_resource_value(
    resources: Resources | Mapping[str, object] | None,
    resource_weights: Mapping[str, float] | None = None,
) -> float:
    """Compute weighted resource value (`meq`) via `starbase_value` (`None` weights -> raw 1:1 sum)."""
    if resources is None or (not isinstance(resources, (Resources, Mapping))):
        return 0.0
    if resource_weights is None:
        return float(_starbase_weighted_resource_value(resources, None))
    weights = normalize_resource_weights(resource_weights)
    if max(weights.values()) <= 0.0:
        return 0.0
    return float(_starbase_weighted_resource_value(resources, weights))


def resolve_slot_value_weights(
    resource_weights: Mapping[str, float] | None = None,
) -> Mapping[str, float] | None:
    """Return explicit weights or `None` for neutral `{1, 1, 1, 1}` evaluation."""
    if resource_weights is None:
        return None
    return normalize_resource_weights(resource_weights)


__all__ = [
    "NEUTRAL_RESOURCE_WEIGHTS",
    "RESOURCE_WEIGHT_KEYS",
    "mean_resource_weight",
    "normalize_resource_weights",
    "resolve_slot_value_weights",
    "weighted_resource_value",
]
