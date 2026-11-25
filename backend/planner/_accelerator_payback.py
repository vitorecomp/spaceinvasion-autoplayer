"""Measured payback valuation for Microsystem accelerator (`b17`) and Development center (`b7`)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math
from typing import Protocol, runtime_checkable

from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.config import safe_cfg_bool
from backend.core.model import normalize_planet_type
from backend.core.shipyard_ledger import simulate_planet_shipyard_queue
from backend.planner._starbase_capacity import starbase_shipyard_rate_per_day, summarize_starbase_shipyards
from backend.planner._starbase_counts import (
    cfg_bool,
    select_hub_planet,
)
from backend.planner._starbase_horizon import cfg_starbase_horizon_hours
from backend.planner._starbase_prices import STARBASE_RECIPE


@runtime_checkable
class _AccelPlanetProto(Protocol):
    planet_id: int
    planet_type: str
    fields_max: int
    fields_used: int

    def building_level(self, building_id: int) -> int: ...


@runtime_checkable
class _AccelStateProto(Protocol):
    planets: Sequence[_AccelPlanetProto]


Vec4 = tuple[float, float, float, float]
_ZERO4: Vec4 = (0.0, 0.0, 0.0, 0.0)
TELEPORTER_ACCEL_BUILDING_ID: int = 17
TELEPORTER_BUILDING_ID: int = 18
TELEPORTER_ACCEL_REQUIRED_LEVEL: int = 2
TELEPORTER_PAIR_COUNT: int = 2
MIN_DEV_CENTER_FOR_B17: int = 12
MIN_ENERGY_TECH_FOR_B17: int = 10


@runtime_checkable
class AcceleratorPaybackConfigLike(Protocol):
    """Structural config interface exposing ``ai_accelerator_payback_enabled``."""

    ai_accelerator_payback_enabled: bool


def resolve_accelerator_payback_enabled(source: object, *, default: bool = True) -> bool:
    """Resolve ``ai_accelerator_payback_enabled`` from config object or params mapping."""
    if isinstance(source, AcceleratorPaybackConfigLike):
        return bool(source.ai_accelerator_payback_enabled)
    if isinstance(source, Mapping):
        if "ai_accelerator_payback_enabled" in source:
            return safe_cfg_bool(source.get("ai_accelerator_payback_enabled"), default)
        return default
    return default


def accelerator_payback_settings_effective_key(source: object) -> bool:
    """Return canonical ``ai_accelerator_payback_enabled`` switch (legacy missing key -> ``False``)."""
    if isinstance(source, AcceleratorPaybackConfigLike):
        return bool(source.ai_accelerator_payback_enabled)
    if isinstance(source, Mapping):
        return (
            safe_cfg_bool(source.get("ai_accelerator_payback_enabled"), True)
            if "ai_accelerator_payback_enabled" in source
            else False
        )
    return False


def compute_teleporter_b17_prereq_levels(state: object, config: object | None) -> dict[int, int]:
    """Return ``{planet_id: 2}`` for up to two Teleporter pair candidates needing `b17 >= 2`."""
    if not cfg_bool(config, "teleporter_pair_auto", True):
        return {}
    if not isinstance(state, _AccelStateProto):
        return {}
    normal = [p for p in (state.planets or ()) if normalize_planet_type(p) == "normal"]
    if len(normal) < TELEPORTER_PAIR_COUNT:
        return {}
    b18_count = sum(1 for p in normal if max(0, coerce_int(p.building_level(TELEPORTER_BUILDING_ID), 0)) >= 1)
    if b18_count >= TELEPORTER_PAIR_COUNT:
        return {}
    hub = select_hub_planet(state)  # type: ignore[arg-type]
    hub_pid = int(hub.planet_id) if hub is not None else -1

    def _free_fields(p: _AccelPlanetProto) -> int:
        f_max = coerce_int(getattr(p, "fields_max", 0), 0)
        f_used = max(0, coerce_int(getattr(p, "fields_used", 0), 0))
        return (f_max - f_used) if f_max > 0 else 100

    ranked = sorted(
        normal,
        key=lambda p: (
            0 if int(p.planet_id) == hub_pid else 1,
            0 if max(0, coerce_int(p.building_level(TELEPORTER_BUILDING_ID), 0)) >= 1 else 1,
            -min(
                TELEPORTER_ACCEL_REQUIRED_LEVEL, max(0, coerce_int(p.building_level(TELEPORTER_ACCEL_BUILDING_ID), 0))
            ),
            0 if _free_fields(p) > 0 else 1,
            int(p.planet_id),
        ),
    )
    prereqs: dict[int, int] = {}
    for p in ranked[:TELEPORTER_PAIR_COUNT]:
        pid = int(p.planet_id)
        if pid > 0:
            prereqs[pid] = TELEPORTER_ACCEL_REQUIRED_LEVEL
    return prereqs


def compute_shipyard_ledger_b17_gain(
    state: object,
    config: object | None,
    *,
    planet: object,
    from_b17: int,
    to_b17: int,
) -> Vec4:
    """Return hourly Starbase resource gain from `+b17` only when the 72h shipyard ledger binds."""
    if not isinstance(planet, _AccelPlanetProto) or to_b17 <= max(0, int(from_b17)):
        return _ZERO4
    b9 = max(0, coerce_int(planet.building_level(9), 0))
    if b9 <= 0:
        return _ZERO4
    horizon_h = cfg_starbase_horizon_hours(config)
    q_model = simulate_planet_shipyard_queue(state, planet)
    if horizon_h > 0.0:
        queue_binds = q_model.queued_hours >= (0.5 * horizon_h) or (q_model.is_busy and q_model.has_unknown_end)
    else:
        queue_binds = bool(q_model.is_busy)
    if not queue_binds:
        return _ZERO4
    summary = summarize_starbase_shipyards(state, config)
    demand_d = max(0.0, coerce_finite_float(summary.get("demand_per_day"), 0.0))
    cap_d = max(0.0, coerce_finite_float(summary.get("total_s16_per_day"), 0.0))
    unmet_d = max(0.0, demand_d - cap_d)
    if unmet_d <= 0.0:
        return _ZERO4
    speedup = max(0.1, coerce_finite_float(getattr(state, "speedup_factor", 1.0), 1.0))
    rate_before = starbase_shipyard_rate_per_day(b9, max(0, int(from_b17)), speedup, min_wf=1)
    rate_after = starbase_shipyard_rate_per_day(b9, int(to_b17), speedup, min_wf=1)
    delta_hr = min(unmet_d, max(0.0, rate_after - rate_before)) / 24.0
    if delta_hr <= 0.0:
        return _ZERO4
    return (
        0.0,
        delta_hr * float(STARBASE_RECIPE[1]),
        delta_hr * float(STARBASE_RECIPE[2]),
        delta_hr * float(STARBASE_RECIPE[3]),
    )


def evaluate_accelerator_builder_payback(
    viable_steps: Sequence[tuple[float, Vec4, float]],
    *,
    faster: float,
    acc_hours: float,
    acc_price: float,
    price_weights: Vec4,
    window_hours: float,
    share_rate_w: float,
    stock_share_w: float = 0.0,
    shipyard_hr_vec: Vec4 = _ZERO4,
) -> Vec4:
    """Compute equivalent hourly resource gain from shipyard binding + queue/funding-paced builder speedup.

    Returns a 4-tuple whose Starbase weighted dot product equals `(shipyard_val_w + builder_val_w) / (W - acc_hours)`
    so `evaluate_payback_hours(...) <= W` holds iff total net value gained within `[0, W]` covers `acc_price`.
    """
    eff_w = float(window_hours)
    eff_rem = eff_w - max(0.0, float(acc_hours))
    if eff_w <= 0.0 or eff_rem <= 1e-6 or float(faster) <= 1.0:
        return _ZERO4
    rate_w = max(1e-6, float(share_rate_w))
    stk_w = max(0.0, float(stock_share_w))

    builder_net = [0.0, 0.0, 0.0, 0.0]
    t0_b = 0.0
    spent0 = 0.0
    t1_b = max(0.0, float(acc_hours))
    spent1 = max(0.0, float(acc_price))

    for dur_h, step_gain, step_cost_w in viable_steps:
        d = max(0.0, float(dur_h))
        cw = max(0.0, float(step_cost_w))
        t0_b += d
        spent0 += cw
        t0_r = max(t0_b, max(0.0, spent0 - stk_w) / rate_w)

        t1_b += d / float(faster)
        spent1 += cw
        t1_r = max(t1_b, max(0.0, spent1 - stk_w) / rate_w)

        dw = max(0.0, eff_w - t1_r) - max(0.0, eff_w - t0_r)
        if dw != 0.0:
            for idx in range(4):
                builder_net[idx] += dw * float(step_gain[idx])

    ship_mult = eff_rem
    total_vec: Vec4 = (
        builder_net[0] + ship_mult * float(shipyard_hr_vec[0]),
        builder_net[1] + ship_mult * float(shipyard_hr_vec[1]),
        builder_net[2] + ship_mult * float(shipyard_hr_vec[2]),
        builder_net[3] + ship_mult * float(shipyard_hr_vec[3]),
    )
    total_w = sum(float(price_weights[i]) * total_vec[i] for i in range(4))
    if not math.isfinite(total_w) or total_w <= 0.0:
        return _ZERO4
    return (
        total_vec[0] / eff_rem,
        total_vec[1] / eff_rem,
        total_vec[2] / eff_rem,
        total_vec[3] / eff_rem,
    )


__all__ = [
    "AcceleratorPaybackConfigLike",
    "MIN_DEV_CENTER_FOR_B17",
    "MIN_ENERGY_TECH_FOR_B17",
    "TELEPORTER_ACCEL_BUILDING_ID",
    "TELEPORTER_ACCEL_REQUIRED_LEVEL",
    "TELEPORTER_BUILDING_ID",
    "TELEPORTER_PAIR_COUNT",
    "accelerator_payback_settings_effective_key",
    "compute_shipyard_ledger_b17_gain",
    "compute_teleporter_b17_prereq_levels",
    "evaluate_accelerator_builder_payback",
    "resolve_accelerator_payback_enabled",
]
