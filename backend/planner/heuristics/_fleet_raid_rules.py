"""Rule evaluation and empire cargo-room floor helpers for raid target pairing."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from backend.combat.cargo import fleet_cargo_capacity
from backend.combat.raid_fleet import capped_target_cargo_floor
from backend.combat.slot_yardstick import extract_recycle_median_rph_48h
from backend.core.config import StrategyConfig
from backend.core.model import GameState
from backend.core.page_cost import enforcement_view_price_res, extract_attack_page_cost_params
from backend.core.raid_ships import RAID_CARGO_HULL_KEYS
from backend.core.universe_profile import is_speed_universe_profile, resolve_universe_profile
from backend.planner.eta import estimate_hourly_economy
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
    _pc_on, _pc_price, _est_atk, pc_thresh = extract_attack_page_cost_params(state, cfg)
    base_min_loot = max(0.0, _safe_strategy_float(getattr(cfg, "raid_min_loot_spice_eq", 1500.0), 1500.0))
    base_min_rph = max(0.0, _safe_strategy_float(getattr(cfg, "attack_min_res_per_hour", 0.0), 0.0))
    base_vp = enforcement_view_price_res(state, cfg=cfg, now_ts=ctx.ref_now)[0]
    prof = resolve_universe_profile(state=state)
    speed_mult = max(1.0, float(prof.universe_speed))
    eff_min_loot = base_min_loot
    eff_min_rph = base_min_rph
    eff_vp = base_vp
    if is_speed_universe_profile(prof) and speed_mult > 1.0:
        econ = estimate_hourly_economy(state)
        emp_hr = max(
            0.0,
            _safe_strategy_float(econ.get("pig_iron_per_hr"), 0.0)
            + _safe_strategy_float(econ.get("metal_per_hr"), 0.0)
            + _safe_strategy_float(econ.get("kryptonite_per_hr"), 0.0)
            + _safe_strategy_float(econ.get("spice_per_hr"), 0.0),
        )
        eff_min_loot = max(base_min_loot, min(base_min_loot * speed_mult, max(base_min_loot * 10.0, emp_hr * 0.15)))
        eff_min_rph = (
            base_min_rph * speed_mult if base_min_rph > 0.0 else max(0.0, min(60_000.0 * speed_mult, emp_hr * 0.25))
        )
        eff_vp = int(round(float(base_vp) * min(speed_mult, max(1.0, emp_hr / 10_000.0))))
    return _RaidRules(
        min_loot=eff_min_loot,
        min_rph=eff_min_rph,
        safety_margin=margin if margin > 0.0 else 1.4,
        capped_floor=capped_target_cargo_floor(_raid_cargo_room(state, ctx)),
        page_cost_threshold=pc_thresh,
        recycle_floor_48h=extract_recycle_median_rph_48h(state),
        view_price_res=eff_vp,
        resource_weights=resource_weights,
    )
