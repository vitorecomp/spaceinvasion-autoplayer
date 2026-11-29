"""Config Optimizer ``b10`` payback context extraction and planet-plan record serialization."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol, TypedDict, runtime_checkable

from backend.core.coercion import coerce_finite_float, coerce_int
from backend.planner._slot_saturation import B10ClampDecision, clamp_config_opt_b10_decision
from backend.planner.config_optimizer._protocols import PlanetLike
from backend.planner.config_optimizer.params import normalize_planet_name


@runtime_checkable
class _PaybackStateConfigLike(Protocol):
    planner_valuation: str
    payback_window_days: float
    colony_escape_reserved_slots: int


@runtime_checkable
class _PaybackStateRaidStatsLike(Protocol):
    raid_stats: Mapping[str, object] | None


@runtime_checkable
class _PaybackStateWithConfigLike(Protocol):
    config: object


class CoPaybackContext(TypedDict):
    """Typed runtime payback and escape-reserve kwargs for ``build_planet_plans``."""

    planner_valuation: str
    payback_window_days: float
    colony_escape_reserved_slots: int | None
    speedup_factor: float | None
    starbase_prices: object
    prev_starbase_prices: object


def resolve_co_payback_context(
    state: object | None,
    cfg: Mapping[str, object],
    *,
    speedup_factor: float | None = None,
) -> CoPaybackContext:
    """Extract payback and escape-slot kwargs for ``build_planet_plans`` from ``cfg`` or ``state``."""
    rs = state.raid_stats if isinstance(state, _PaybackStateRaidStatsLike) else None
    rs_pb_raw = rs.get("config_payback") if isinstance(rs, Mapping) else None
    rs_pb: Mapping[str, object] = rs_pb_raw if isinstance(rs_pb_raw, Mapping) else {}
    st_cfg = state.config if isinstance(state, _PaybackStateWithConfigLike) else None
    cfg_proto = st_cfg if isinstance(st_cfg, _PaybackStateConfigLike) else None

    val_raw = (
        cfg.get("planner_valuation")
        or rs_pb.get("planner_valuation")
        or (cfg_proto.planner_valuation if cfg_proto is not None else "starbase")
    )
    win_raw = cfg.get("payback_window_days")
    if win_raw is None:
        win_raw = rs_pb.get("payback_window_days")
        if win_raw is None and cfg_proto is not None:
            win_raw = cfg_proto.payback_window_days
    resv_raw = cfg.get("colony_escape_reserved_slots")
    if resv_raw is None:
        resv_raw = rs_pb.get("colony_escape_reserved_slots")
        if resv_raw is None and cfg_proto is not None:
            resv_raw = cfg_proto.colony_escape_reserved_slots
    sb_raw = cfg.get("starbase_prices") if "starbase_prices" in cfg else rs_pb.get("starbase_prices")
    prev_raw = cfg.get("prev_starbase_prices") if "prev_starbase_prices" in cfg else rs_pb.get("prev_starbase_prices")
    return {
        "planner_valuation": str(val_raw or "starbase"),
        "payback_window_days": coerce_finite_float(win_raw, 14.0) if win_raw is not None else 14.0,
        "colony_escape_reserved_slots": (coerce_int(resv_raw, 1) if resv_raw is not None else None),
        "speedup_factor": speedup_factor,
        "starbase_prices": sb_raw,
        "prev_starbase_prices": prev_raw,
    }


def serialize_b10_goal_detail(b10_dec: B10ClampDecision) -> dict[str, object]:
    """Serialize a ``B10ClampDecision`` into JSON-ready planet-plan metadata."""
    return {
        "wanted_level": b10_dec.wanted_b10,
        "target_level": b10_dec.target_b10,
        "floor_level": b10_dec.floor_b10,
        "held_below_wanted": b10_dec.held_below_wanted,
        "hold_reason": b10_dec.hold_reason,
        "sat_share": round(b10_dec.sat_detail.share, 6),
        "sat_samples": int(b10_dec.sat_detail.sat_samples),
        "samples": int(b10_dec.sat_detail.samples),
        "min_samples": int(b10_dec.sat_detail.min_samples),
        "usable_slots": int(b10_dec.sat_detail.usable_slots),
        "mean_flights": round(b10_dec.sat_detail.mean_flights, 2),
        "peak_flights": int(b10_dec.sat_detail.peak_flights),
        "window_hours": round(b10_dec.sat_detail.window_hours, 2),
        "payback_days": b10_dec.payback.payback_days if b10_dec.payback is not None else None,
        "payback_passes": b10_dec.payback.passes if b10_dec.payback is not None else None,
        "payback_window_days": (
            coerce_finite_float(b10_dec.payback.window_days, 0.0) if b10_dec.payback is not None else None
        ),
    }


def assemble_planet_plan_dict(
    *,
    slot_index: int,
    planet: PlanetLike,
    is_placeholder: bool,
    display_name: str | None,
    game_name: str | None,
    built: Mapping[str, int],
    reserved_nonzero: Mapping[str, int],
    locked_spec: str,
    fixed_levels: Mapping[str, int],
    min_levels: Mapping[str, int],
    max_levels: Mapping[str, int],
    locked_by: Mapping[str, str],
    wh_min_levels: Mapping[str, int],
    wh_min_set_by: Mapping[str, str],
    capacity_needed: Mapping[str, float],
    capacity_needed_for: Mapping[str, str],
    is_central: bool,
    solar_cells: int,
    fleet_missing: Mapping[str, int],
    fleet_cost_spice_eq: float,
    b10_dec: B10ClampDecision | None,
) -> dict[str, object]:
    """Assemble the canonical per-planet plan dictionary returned by ``build_planet_plan``."""
    fixed_fields = sum(fixed_levels.values())
    fields_max = max(int(planet.fields_max), sum(built.values()))
    resolved_game_name = normalize_planet_name(game_name) or normalize_planet_name(planet.name) or str(planet.coords)
    resolved_name = (
        normalize_planet_name(display_name)
        or normalize_planet_name(planet.name)
        or resolved_game_name
        or str(planet.coords)
    )
    return {
        "slot_index": int(slot_index),
        "slot": int(slot_index),
        "planet_id": int(planet.planet_id),
        "coords": str(planet.coords),
        "name": resolved_name,
        "game_name": resolved_game_name,
        "planet_status": "empty_colony_slot" if is_placeholder else "colonized",
        "is_placeholder": bool(is_placeholder),
        "temperature_c": int(planet.temperature),
        "temperature": int(planet.temperature),
        "fields_max": fields_max,
        "fields_used_current": int(planet.fields_used),
        "fixed_fields": fixed_fields,
        "free_fields": fields_max - fixed_fields,
        "built_levels": built,
        "reserved_floors": reserved_nonzero,
        "locked_specialization": locked_spec,
        "fixed_levels": fixed_levels,
        "min_levels": min_levels,
        "max_levels": max_levels,
        "locked_by": locked_by,
        "warehouse_min_levels": wh_min_levels,
        "warehouse_min_set_by": wh_min_set_by,
        "capacity_needed": capacity_needed,
        "capacity_needed_for": capacity_needed_for,
        "is_central_planet": is_central,
        "pays_for_research": False,
        "solar_cells": solar_cells,
        "fleet_missing": fleet_missing,
        "fleet_cost_spice_eq": fleet_cost_spice_eq,
        **({"b10_goal_detail": serialize_b10_goal_detail(b10_dec)} if b10_dec is not None else {}),
    }


def clamp_misc_b10_for_planet(
    misc_levels: Mapping[str, int],
    built: Mapping[str, int],
    reserved: Mapping[str, int],
    planet: PlanetLike,
    is_placeholder: bool,
    sat_state: object | None,
    sat_enabled: bool,
    *,
    valuation_mode: str = "starbase",
    payback_window_days: float = 14.0,
    colony_reserved: int | None = None,
    speedup_factor: float | None = None,
    starbase_prices: object = None,
    prev_starbase_prices: object = None,
) -> tuple[dict[str, int], B10ClampDecision | None]:
    """Apply slot-saturation + payback gating onto ``misc_levels['b10']`` for one planet."""
    eff_misc = dict(misc_levels)
    decision: B10ClampDecision | None = None
    if sat_enabled and "b10" in eff_misc:
        decision = clamp_config_opt_b10_decision(
            sat_state,
            planet,
            int(eff_misc["b10"]),
            built_b10=built.get("b10", 0),
            reserved_b10=reserved.get("b10", 0),
            is_placeholder=is_placeholder,
            slot_saturation_enabled=True,
            valuation_mode=valuation_mode,
            payback_window_days=payback_window_days,
            colony_reserved=colony_reserved,
            speedup_factor=speedup_factor,
            starbase_prices=starbase_prices,
            prev_starbase_prices=prev_starbase_prices,
        )
        eff_misc["b10"] = decision.target_b10
    return eff_misc, decision


__all__ = [
    "CoPaybackContext",
    "assemble_planet_plan_dict",
    "clamp_misc_b10_for_planet",
    "resolve_co_payback_context",
    "serialize_b10_goal_detail",
]
