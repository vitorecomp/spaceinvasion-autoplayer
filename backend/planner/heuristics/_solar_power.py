"""Shared priority-mode orbital Solar cells (``s9``) decision and batch-planning helper."""

from __future__ import annotations

from collections.abc import Mapping

from backend.core import catalog
from backend.core.config import StrategyConfig
from backend.core.model import (
    BuildingOffer,
    GameState,
    PlanetState,
    ResearchOffer,
    Resources,
    UnitOffer,
)
from backend.core.ship_timing import clamp_ship_build_quantity
from backend.core.shipyard_ledger import clamp_planet_ship_order_before_end
from backend.planner import research_program
from backend.planner.heuristics._actions import _make_build_action, _make_research_action
from backend.planner.heuristics._common import (
    _apply_queue_cap_if_full,
    _is_building_allowed_on_planet,
    _norm_planet_type,
    _resources_from_dict,
    _safe_strategy_int,
    _safe_strategy_str,
)
from backend.planner.heuristics._queues import _eff_level, queued_solar_cells_for_planet
from backend.planner.heuristics._types import (
    FUSION_PLANT,
    RESEARCH_LAB,
    SOLAR_CELLS_ID,
    WEAPONS_FACTORY,
    PlannedAction,
)


def _solar_unit_cost(ship_offers: Mapping[int, UnitOffer]) -> tuple[UnitOffer | None, Resources]:
    offer = ship_offers.get(SOLAR_CELLS_ID)
    if offer is not None and not offer.cost.is_zero():
        return offer, offer.cost
    wiki_cost = (catalog.SHIPS.get(catalog.SOLAR_CELL_SLUG) or {}).get("base_cost", {})
    return offer, _resources_from_dict(wiki_cost if isinstance(wiki_cost, Mapping) else {})


def _unlock_weapons_factory_for_solar(
    *,
    priority: str,
    state: GameState,
    planet: PlanetState,
    offers: Mapping[int, BuildingOffer],
    research_offers: Mapping[str, ResearchOffer] | None,
    eff_buildings: Mapping[str, int],
    queue_full: bool,
    research_queue_busy: bool,
    allow_remote_build: bool,
    config: StrategyConfig,
    reason_core: str,
) -> list[PlannedAction]:
    if not _is_building_allowed_on_planet(planet, WEAPONS_FACTORY, offers):
        return []
    unmet = catalog.missing_prerequisites(
        "buildings", WEAPONS_FACTORY, buildings=eff_buildings, researches=state.researches
    )
    out: list[PlannedAction] = []
    for req in unmet:
        cur_s = catalog.fmt_compact_int(_safe_strategy_int(req.get("current", 0), 0))
        req_s = catalog.fmt_compact_int(_safe_strategy_int(req.get("required", 0), 0))
        if req.get("category") == "buildings":
            req_info = catalog.resolve_unit("buildings", str(req.get("slug") or ""))
            if not req_info or req_info.get("id") is None:
                continue
            bid = int(req_info["id"])
            if not _is_building_allowed_on_planet(planet, bid, offers):
                continue
            act = _make_build_action(
                priority,
                planet,
                bid,
                str(req.get("name") or f"Building {bid}"),
                f"Unlock Weapons factory 1 ({cur_s}/{req_s}) for {reason_core}",
                offers,
                effective_level=_eff_level(planet, eff_buildings, bid),
                researches=state.researches,
                allow_remote_colony_build=allow_remote_build,
            )
            out.append(_apply_queue_cap_if_full(act, queue_full))
        elif (
            req.get("category") == "research"
            and config.allow_research
            and _eff_level(planet, eff_buildings, RESEARCH_LAB) >= 1
            and research_offers is not None
            and not research_program.program_blocks_other_research(state, config)
        ):
            res_info = catalog.resolve_unit("research", str(req.get("slug") or ""))
            rkey = str((res_info or {}).get("id") or catalog.ENERGY_TECH_KEY)
            out.append(
                _make_research_action(
                    priority,
                    planet,
                    state,
                    rkey,
                    f"Unlock Weapons factory 1 ({cur_s}/{req_s}) for {reason_core}",
                    research_offers,
                    research_queue_busy,
                    allow_live=config.allow_research,
                )
            )
    if out:
        return out
    wf_act = _make_build_action(
        priority,
        planet,
        WEAPONS_FACTORY,
        "Weapons factory",
        f"Unlock Weapons factory 1 for {reason_core}",
        offers,
        effective_level=0,
        researches=state.researches,
        allow_remote_colony_build=allow_remote_build,
    )
    return [_apply_queue_cap_if_full(wf_act, queue_full)]


def _build_solar_batch_action(
    *,
    priority: str,
    planet: PlanetState,
    ship_offers: Mapping[int, UnitOffer],
    batch_qty: int,
    b9_live: int,
    allow_remote_build: bool,
    reason: str,
) -> list[PlannedAction]:
    solar_offer, unit_cost = _solar_unit_cost(ship_offers)
    total_cost = Resources(
        pig_iron=unit_cost.pig_iron * batch_qty,
        metal=unit_cost.metal * batch_qty,
        kryptonite=unit_cost.kryptonite * batch_qty,
        spice=unit_cost.spice * batch_qty,
    )
    missing = planet.resources.missing(total_cost)
    if b9_live < 1:
        return [
            PlannedAction(
                priority=priority,
                kind="BUILD_SHIP",
                planet_id=planet.planet_id,
                planet_coords=_safe_strategy_str(planet.coords),
                target_id=SOLAR_CELLS_ID,
                target_name="Solar cells",
                target_level=batch_qty,
                cost=unit_cost,
                missing=missing,
                reason=f"{reason} (waiting for Weapons factory L1 in construction)",
                executable_now=False,
            )
        ]
    offer_ready = solar_offer.can_build if solar_offer is not None else (allow_remote_build or not planet.ship_offers)
    can_exec = (not unit_cost.is_zero()) and offer_ready and bool(planet.resources.can_afford(total_cost))
    return [
        PlannedAction(
            priority=priority,
            kind="BUILD_SHIP",
            planet_id=planet.planet_id,
            planet_coords=_safe_strategy_str(planet.coords),
            target_id=SOLAR_CELLS_ID,
            target_name=(_safe_strategy_str(solar_offer.name) if solar_offer else "") or "Solar cells",
            target_level=batch_qty,
            cost=unit_cost,
            missing=missing,
            reason=reason,
            executable_now=can_exec,
        )
    ]


def plan_solar_cells_power_actions(
    *,
    priority: str,
    state: GameState,
    planet: PlanetState,
    offers: Mapping[int, BuildingOffer],
    ship_offers: Mapping[int, UnitOffer],
    eff_buildings: Mapping[str, int],
    energy_needed: float,
    queue_full: bool,
    allow_remote_build: bool,
    config: StrategyConfig,
    research_offers: Mapping[str, ResearchOffer] | None = None,
    research_queue_busy: bool = False,
    context_label: str = "",
) -> list[PlannedAction]:
    """Return cost-compared Solar cells (``s9``) or ``b9 1`` unlock actions, else ``[]`` for Fusion fallback."""
    if not catalog.solar_cells_planet_enabled(config, planet.planet_id) or _norm_planet_type(planet) == "raid":
        return []
    if energy_needed <= 0.0 or not config.allow_shipyard:
        return []

    solar_settings = catalog.resolve_solar_params(config)
    stationed_s9 = max(0, _safe_strategy_int((planet.ships or {}).get("s9", 0), 0))
    is_active = planet.planet_id == state.active_planet_id
    queued_s9 = queued_solar_cells_for_planet(state, planet, is_active_planet=is_active)
    remaining_cap = max(0, solar_settings.max_per_planet - stationed_s9 - queued_s9)
    if remaining_cap <= 0:
        return []

    temp_i = _safe_strategy_int(planet.temperature, 0)
    r2_lvl = max(0, _safe_strategy_int((state.researches or {}).get("r2", 0), 0))
    b5_eff = _eff_level(planet, eff_buildings, FUSION_PLANT)
    b9_live = planet.building_level(WEAPONS_FACTORY)
    b9_eff = _eff_level(planet, eff_buildings, WEAPONS_FACTORY)

    cmp = catalog.compare_solar_vs_fusion(
        temp_i,
        b5_eff,
        r2_lvl,
        vs_fusion_cost_ratio=solar_settings.vs_fusion_cost_ratio,
        include_weapons_factory_unlock=(b9_eff < 1),
        energy_needed=energy_needed,
    )
    fusion_allowed = _is_building_allowed_on_planet(planet, FUSION_PLANT, offers)
    if not cmp.solar_wins and fusion_allowed:
        return []

    wanted_qty = min(max(1, cmp.cells_needed), remaining_cap)
    batch_qty = clamp_ship_build_quantity(
        wanted_qty,
        SOLAR_CELLS_ID,
        wf_level=max(1, b9_live),
        micro_level=max(0, planet.building_level(17)),
        speedup=max(1.0, float(state.speedup_factor or 1.0)),
    )
    if b9_eff >= 1:
        batch_qty = clamp_planet_ship_order_before_end(state, planet, batch_qty, SOLAR_CELLS_ID, config)
        if batch_qty <= 0:
            return []
    reason_core = catalog.solar_advantage_reason(cmp, cells=batch_qty)
    reason = f"{reason_core} ({context_label})" if context_label else reason_core

    if b9_eff < 1:
        return _unlock_weapons_factory_for_solar(
            priority=priority,
            state=state,
            planet=planet,
            offers=offers,
            research_offers=research_offers,
            eff_buildings=eff_buildings,
            queue_full=queue_full,
            research_queue_busy=research_queue_busy,
            allow_remote_build=allow_remote_build,
            config=config,
            reason_core=reason_core,
        )

    return _build_solar_batch_action(
        priority=priority,
        planet=planet,
        ship_offers=ship_offers,
        batch_qty=batch_qty,
        b9_live=b9_live,
        allow_remote_build=allow_remote_build,
        reason=reason,
    )
