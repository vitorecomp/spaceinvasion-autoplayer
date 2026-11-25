"""Exact SpaceInvasion quarter-pass plunder distribution and resource-weighted valuation."""

from __future__ import annotations

from collections.abc import Mapping
from fractions import Fraction
import math

from backend.core.model import Resources

RESOURCE_KEYS: tuple[str, str, str, str] = ("pig_iron", "metal", "kryptonite", "spice")
NEUTRAL_RESOURCE_WEIGHTS: tuple[float, float, float, float] = (1.0, 1.0, 1.0, 1.0)
_MAX_SAFE_FLOAT: float = 1e300
_MAX_MARGINAL_STEPS: int = 5_000


def _nonneg_int(raw: object) -> int:
    if isinstance(raw, bool):
        return 0
    if isinstance(raw, int):
        return max(0, raw)
    if isinstance(raw, float):
        if not math.isfinite(raw) or raw <= 0.0:
            return 0
        return int(raw)
    if isinstance(raw, (str, bytes, bytearray)):
        txt = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else raw
        try:
            return max(0, int(txt.strip()))
        except ValueError:
            return 0
    return 0


def _nonneg_weight(raw: object) -> float:
    if isinstance(raw, bool):
        return 0.0
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if (math.isfinite(val) and val > 0.0) else 0.0
    if isinstance(raw, str):
        try:
            val = float(raw.strip())
        except ValueError:
            return 0.0
        return val if (math.isfinite(val) and val > 0.0) else 0.0
    return 0.0


def normalize_resource_weights(
    resource_weights: Mapping[str, float] | None = None,
) -> tuple[float, float, float, float]:
    """Return non-negative finite weights ``(pig_iron, metal, kryptonite, spice)``."""
    if resource_weights is None:
        return NEUTRAL_RESOURCE_WEIGHTS
    return (
        _nonneg_weight(resource_weights.get("pig_iron", 0.0)),
        _nonneg_weight(resource_weights.get("metal", 0.0)),
        _nonneg_weight(resource_weights.get("kryptonite", 0.0)),
        _nonneg_weight(resource_weights.get("spice", 0.0)),
    )


def resources_tuple(resources: object) -> tuple[int, int, int, int]:
    """Extract non-negative ``(pig_iron, metal, kryptonite, spice)`` integer counts."""
    if isinstance(resources, Resources):
        return (
            max(0, int(resources.pig_iron)),
            max(0, int(resources.metal)),
            max(0, int(resources.kryptonite)),
            max(0, int(resources.spice)),
        )
    if isinstance(resources, Mapping):
        return (
            _nonneg_int(resources.get("pig_iron", 0)),
            _nonneg_int(resources.get("metal", 0)),
            _nonneg_int(resources.get("kryptonite", 0)),
            _nonneg_int(resources.get("spice", 0)),
        )
    if isinstance(resources, tuple) and len(resources) == 4:
        return (
            _nonneg_int(resources[0]),
            _nonneg_int(resources[1]),
            _nonneg_int(resources[2]),
            _nonneg_int(resources[3]),
        )
    return (
        _nonneg_int(getattr(resources, "pig_iron", 0)),
        _nonneg_int(getattr(resources, "metal", 0)),
        _nonneg_int(getattr(resources, "kryptonite", 0)),
        _nonneg_int(getattr(resources, "spice", 0)),
    )


def weighted_resource_value(
    resources: object,
    resource_weights: Mapping[str, float] | None = None,
) -> float:
    """Compute finite non-negative weighted resource value (defaults to 1:1:1:1)."""
    vals = resources_tuple(resources)
    if resource_weights is None:
        raw_total = sum(vals)
        try:
            val_f = float(raw_total)
        except OverflowError:
            return _MAX_SAFE_FLOAT
        return val_f if (math.isfinite(val_f) and val_f < _MAX_SAFE_FLOAT) else _MAX_SAFE_FLOAT
    weights = normalize_resource_weights(resource_weights)
    total = 0.0
    for amt, w in zip(vals, weights, strict=True):
        if amt <= 0 or w <= 0.0:
            continue
        try:
            term = float(amt) * w
        except OverflowError:
            return _MAX_SAFE_FLOAT
        if not math.isfinite(term):
            return _MAX_SAFE_FLOAT
        total += term
        if not math.isfinite(total) or total >= _MAX_SAFE_FLOAT:
            return _MAX_SAFE_FLOAT
    return total


def available_loot_tuple(
    resources: object,
    *,
    plunder_ratio: float = 0.5,
    plunder_percent: int | None = None,
) -> tuple[int, int, int, int]:
    """Compute integer per-resource plunderable stock `(P, M, K, S)` without float drift."""
    vals = resources_tuple(resources)
    if plunder_percent is not None:
        pct = max(0, int(plunder_percent))
        return (
            (vals[0] * pct) // 100,
            (vals[1] * pct) // 100,
            (vals[2] * pct) // 100,
            (vals[3] * pct) // 100,
        )
    ratio_f = (
        float(plunder_ratio) if isinstance(plunder_ratio, (int, float)) and not isinstance(plunder_ratio, bool) else 0.0
    )
    if not math.isfinite(ratio_f) or ratio_f <= 0.0:
        return (0, 0, 0, 0)
    pct_round = round(ratio_f * 100.0)
    if abs(ratio_f * 100.0 - float(pct_round)) < 1e-9:
        pct = max(0, int(pct_round))
        return (
            (vals[0] * pct) // 100,
            (vals[1] * pct) // 100,
            (vals[2] * pct) // 100,
            (vals[3] * pct) // 100,
        )
    frac = Fraction(ratio_f).limit_denominator(100_000)
    num, den = frac.numerator, frac.denominator
    return (
        (vals[0] * num) // den,
        (vals[1] * num) // den,
        (vals[2] * num) // den,
        (vals[3] * num) // den,
    )


def compute_quarter_pass_loot(
    available: tuple[int, int, int, int],
    cap: int,
) -> tuple[int, int, int, int]:
    """Split cargo capacity across `[P, M, K, S]` using SpaceInvasion's exact quarter-pass law."""
    rem = max(0, int(cap))
    avail = [max(0, int(v)) for v in available]
    if rem <= 0:
        return (0, 0, 0, 0)
    total_avail = avail[0] + avail[1] + avail[2] + avail[3]
    if rem >= total_avail:
        return (avail[0], avail[1], avail[2], avail[3])
    taken = [0, 0, 0, 0]
    while rem >= 4:
        share = rem // 4
        took_pass = 0
        for idx in range(4):
            if avail[idx] >= share:
                taken[idx] += share
                avail[idx] -= share
                took_pass += share
        if took_pass == 0:
            break
        rem -= took_pass
    return (taken[0], taken[1], taken[2], taken[3])


def marginal_loot_steps(
    available: tuple[int, int, int, int],
    *,
    base_cap: int,
    step_cap: int,
    max_steps: int,
    resource_weights: Mapping[str, float] | None = None,
) -> list[tuple[float, int]]:
    """Return non-increasing marginal `(weighted_gain_per_step, step_count)` blocks above `base_cap`."""
    if step_cap <= 0 or max_steps <= 0:
        return []
    weights = normalize_resource_weights(resource_weights) if resource_weights is not None else None
    avail = (
        max(0, int(available[0])),
        max(0, int(available[1])),
        max(0, int(available[2])),
        max(0, int(available[3])),
    )
    total_avail = avail[0] + avail[1] + avail[2] + avail[3]
    safe_base = max(0, int(base_cap))
    if safe_base >= total_avail:
        return []
    max_val = weighted_resource_value(avail, resource_weights if weights is not None else None)
    prev_val = weighted_resource_value(
        compute_quarter_pass_loot(avail, safe_base),
        resource_weights if weights is not None else None,
    )
    if max_val <= prev_val + 1e-9:
        return []

    limit_steps = min(max(0, int(max_steps)), _MAX_MARGINAL_STEPS)
    best_val = prev_val
    deltas: list[float] = []
    for idx in range(1, limit_steps + 1):
        cur_cap = safe_base + idx * step_cap
        cur_loot = compute_quarter_pass_loot(avail, cur_cap)
        cur_val = weighted_resource_value(cur_loot, resource_weights if weights is not None else None)
        delta = max(0.0, cur_val - best_val)
        if cur_val > best_val:
            best_val = cur_val
        deltas.append(delta)
        if best_val >= max_val - 1e-9 or cur_cap >= total_avail:
            break

    while deltas and deltas[-1] <= 1e-9:
        deltas.pop()
    if not deltas:
        return []

    blocks: list[tuple[float, int]] = []
    for delta in deltas:
        blocks.append((delta, 1))
        while len(blocks) >= 2 and blocks[-2][0] < blocks[-1][0]:
            g1, c1 = blocks.pop()
            g0, c0 = blocks.pop()
            blocks.append(((g0 * c0 + g1 * c1) / float(c0 + c1), c0 + c1))
    return [(gain, cnt) for gain, cnt in blocks if gain > 1e-9 and cnt > 0]


def safe_int_float(value: int | float) -> float:
    """Convert arbitrarily large ints or floats cleanly to a finite float capped at `_MAX_SAFE_FLOAT`."""
    if isinstance(value, float):
        return value if math.isfinite(value) else (_MAX_SAFE_FLOAT if value > 0 else -_MAX_SAFE_FLOAT)
    if value == 0:
        return 0.0
    try:
        out = float(value)
    except OverflowError:
        return _MAX_SAFE_FLOAT if value > 0 else -_MAX_SAFE_FLOAT
    return out if math.isfinite(out) else (_MAX_SAFE_FLOAT if value > 0 else -_MAX_SAFE_FLOAT)


def safe_rate_per_hour(num: int | float, den_hours: float) -> float:
    """Compute finite non-negative `num / den_hours` safely."""
    if num <= 0 or den_hours <= 0.0 or not math.isfinite(den_hours):
        return 0.0
    raw = safe_int_float(num) / den_hours
    return raw if (math.isfinite(raw) and raw >= 0.0) else _MAX_SAFE_FLOAT


def s3_unit_cost_value(
    unit_cost: object,
    resource_weights: Mapping[str, float] | None = None,
) -> int:
    """Return weighted integer capital cost of one `s3` ship (defaults to Metal + Kryptonite)."""
    if resource_weights is not None:
        return int(round(weighted_resource_value(unit_cost, resource_weights)))
    vals = resources_tuple(unit_cost)
    return vals[1] + vals[2]


__all__ = [
    "NEUTRAL_RESOURCE_WEIGHTS",
    "RESOURCE_KEYS",
    "available_loot_tuple",
    "compute_quarter_pass_loot",
    "marginal_loot_steps",
    "normalize_resource_weights",
    "resources_tuple",
    "s3_unit_cost_value",
    "safe_int_float",
    "safe_rate_per_hour",
    "weighted_resource_value",
]
