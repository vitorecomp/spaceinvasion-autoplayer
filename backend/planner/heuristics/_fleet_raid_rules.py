"""Rule evaluation and empire cargo-room floor helpers for raid target pairing."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from backend.combat.cargo import fleet_cargo_capacity
from backend.combat.raid_fleet import capped_target_cargo_floor
from backend.combat.slot_yardstick import extract_recycle_median_rph_48h
from backend.core._view_price_weighted import view_price_weight_scale
from backend.core.config import StrategyConfig
from backend.core.model import GameState
from backend.core.page_cost import enforcement_view_price_res, extract_attack_page_cost_params
from backend.core.raid_ships import RAID_CARGO_HULL_KEYS
from backend.planner.heuristics._cargo_helpers import _in_flight_ship_counts
from backend.planner.heuristics._common import _safe_strategy_float, _safe_strategy_int
from backend.planner.heuristics._fleet_context import _FleetContext


@dataclass(frozen=True)
class _RaidRules:
    min_loot: float
    min_rph: float
    safety_margin: float
    capped_floor: int
    page_cost_threshold: float = 0.0
    recycle_floor_48h: float = 0.0
    view_price_res: int = 3_500
    resource_weights: Mapping[str, float] | None = None


def _raid_cargo_room(state: GameState, ctx: _FleetContext) -> int:
    """Return the cargo room of every raid cargo hull the empire owns: docked at a raid origin or in flight."""
    hulls = dict.fromkeys(RAID_CARGO_HULL_KEYS, 0)
    for _planet, ships in ctx.pools.attack_planets:
        for key in RAID_CARGO_HULL_KEYS:
            hulls[key] += max(0, ships.get(key, 0))
    in_flight = _in_flight_ship_counts(state).get("empire_in_flight")
    if isinstance(in_flight, Mapping):
        for key in RAID_CARGO_HULL_KEYS:
            hulls[key] += max(0, _safe_strategy_int(in_flight.get(key, 0), 0))
    return fleet_cargo_capacity({key: count for key, count in hulls.items() if count > 0})


def _raid_rules(
    cfg: StrategyConfig,
    state: GameState,
    ctx: _FleetContext,
    *,
    resource_weights: Mapping[str, float] | None = None,
) -> _RaidRules:
    margin = _safe_strategy_float(getattr(cfg, "combat_safety_margin", 1.4), 1.4)
    scale = view_price_weight_scale(state, resource_weights) if resource_weights is not None else 1.0
    _pc_on, _pc_price, _est_atk, pc_thresh = extract_attack_page_cost_params(
        state, cfg, resource_weights=resource_weights
    )
    raw_min_rph = max(0.0, _safe_strategy_float(getattr(cfg, "attack_min_res_per_hour", 0.0), 0.0))
    return _RaidRules(
        min_loot=max(0.0, _safe_strategy_float(getattr(cfg, "raid_min_loot_spice_eq", 1500.0), 1500.0)),
        min_rph=raw_min_rph * scale,
        safety_margin=margin if margin > 0.0 else 1.4,
        capped_floor=capped_target_cargo_floor(_raid_cargo_room(state, ctx)),
        page_cost_threshold=pc_thresh,
        recycle_floor_48h=extract_recycle_median_rph_48h(state, resource_weights=resource_weights),
        view_price_res=enforcement_view_price_res(
            state, cfg=cfg, now_ts=ctx.ref_now, resource_weights=resource_weights
        )[0],
        resource_weights=resource_weights,
    )
