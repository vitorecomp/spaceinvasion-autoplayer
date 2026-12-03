"""Rule evaluation and empire cargo-room floor helpers for raid target pairing."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from backend.combat.cargo import fleet_cargo_capacity
from backend.combat.raid_fleet import capped_target_cargo_floor
from backend.combat.scanner import resolve_home_galaxy
from backend.combat.slot_yardstick import extract_recycle_median_rph_48h
from backend.core.config import StrategyConfig
from backend.core.model import GameState
from backend.core.page_cost import enforcement_view_price_res, extract_attack_page_cost_params
from backend.core.raid_ships import RAID_CARGO_HULL_KEYS
from backend.planner.heuristics._cargo_helpers import _in_flight_ship_counts
from backend.planner.heuristics._common import _parse_gal_sys_pos, _safe_strategy_float, _safe_strategy_int
from backend.planner.heuristics._fleet_context import _AttackEntry, _FleetContext


def is_stage0_enabled(cfg: StrategyConfig) -> bool:
    """Return True when `inactive_raid_stage` is `'stage0'`."""
    return str(getattr(cfg, "inactive_raid_stage", "off") or "off").strip().lower() == "stage0"


def is_stage0_yellow_target(
    *,
    is_spacia: bool,
    status_color: str,
    coords: str,
    cfg: StrategyConfig,
    home_galaxy: int,
    tutorial_fight_pending: bool = False,
) -> bool:
    """Return True for non-Spacia yellow targets inside `home_galaxy` when `inactive_raid_stage == 'stage0'`."""
    if tutorial_fight_pending or not is_stage0_enabled(cfg) or is_spacia or status_color != "yellow":
        return False
    t_gal, _, _ = _parse_gal_sys_pos(coords)
    return t_gal == home_galaxy


def is_stage0_entry(
    entry: _AttackEntry,
    cfg: StrategyConfig,
    *,
    home_galaxy: int,
    tutorial_fight_pending: bool = False,
) -> bool:
    """Return True when `entry` is a Stage-0 home-galaxy undefended yellow inactive."""
    return is_stage0_yellow_target(
        is_spacia=entry.slot.is_spacia,
        status_color=entry.slot.status_color,
        coords=entry.norm_coords,
        cfg=cfg,
        home_galaxy=home_galaxy,
        tutorial_fight_pending=tutorial_fight_pending,
    )


@dataclass(frozen=True)
class _RaidRules:
    min_loot: float
    min_rph: float
    safety_margin: float
    capped_floor: int
    page_cost_threshold: float = 0.0
    page_cost_enabled: bool = True
    page_price_res: float = 0.0
    recycle_floor_48h: float = 0.0
    view_price_res: int = 3_500
    resource_weights: Mapping[str, float] | None = None
    home_galaxy: int = 1
    inactive_raid_stage: str = "off"
    full_events_mode: bool = False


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
    pc_on, pc_price, _est_atk, pc_thresh = extract_attack_page_cost_params(state, cfg)
    return _RaidRules(
        min_loot=max(0.0, _safe_strategy_float(getattr(cfg, "raid_min_loot_spice_eq", 1500.0), 1500.0)),
        min_rph=max(0.0, _safe_strategy_float(getattr(cfg, "attack_min_res_per_hour", 0.0), 0.0)),
        safety_margin=margin if margin > 0.0 else 1.4,
        capped_floor=capped_target_cargo_floor(_raid_cargo_room(state, ctx)),
        page_cost_threshold=pc_thresh,
        page_cost_enabled=bool(pc_on),
        page_price_res=float(pc_price),
        recycle_floor_48h=extract_recycle_median_rph_48h(state),
        view_price_res=enforcement_view_price_res(state, cfg=cfg, now_ts=ctx.ref_now)[0],
        resource_weights=resource_weights,
        home_galaxy=resolve_home_galaxy(state),
        inactive_raid_stage=str(getattr(cfg, "inactive_raid_stage", "off") or "off").strip().lower(),
        full_events_mode=bool(getattr(cfg, "full_events_mode", False)),
    )
