"""P0 survival, undersized-colony abandon, and P1 negative-energy guards for plan assembly."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence

from backend.core import catalog
from backend.core.config import StrategyConfig
from backend.core.model import (
    BuildingOffer,
    GameState,
    PlanetState,
    is_undersized_fresh_colony,
)
from backend.core.shipyard_ledger import clamp_planet_ship_order_before_end
from backend.planner.heuristics._actions import _make_build_action, _pick_best_power_building
from backend.planner.heuristics._assembly_escape import (
    _build_planet_hostile_escape_action as _build_planet_hostile_escape_action,
)
from backend.planner.heuristics._assembly_escape import (
    append_hostile_escape_actions as append_hostile_escape_actions,
)
from backend.planner.heuristics._assembly_escape import (
    hold_hostile_locked_fleet_actions as hold_hostile_locked_fleet_actions,
)
from backend.planner.heuristics._common import (
    _apply_queue_cap_if_full,
    _is_building_allowed_on_planet,
    _planet_has_free_building_fields,
    _resources_from_dict,
    _safe_strategy_int,
    _safe_strategy_str,
    _ship_offer_map,
)
from backend.planner.heuristics._queues import (
    _eff_level,
    _effective_building_levels_and_energy,
    queued_solar_cells_for_planet,
)
from backend.planner.heuristics._solar_power import plan_solar_cells_power_actions
from backend.planner.heuristics._tutorial_tasks import _tutorial_colonize_task
from backend.planner.heuristics._types import SOLAR_CELLS_ID, WEAPONS_FACTORY, PlannedAction


def select_planets_and_abandon_actions(
    state: GameState,
    active: PlanetState,
    cfg: StrategyConfig,
    plan: list[PlannedAction],
) -> list[PlanetState]:
    """Emit P1 `ABANDON_COLONY` actions for undersized fresh colonies and return ordered planets to check."""
    min_fields = max(50, _safe_strategy_int(getattr(cfg, "min_colony_fields", 300), 300))
    undersized = [p for p in state.planets if is_undersized_fresh_colony(p, state, min_fields)]
    undersized_pids = {p.planet_id for p in undersized}
    if undersized and (cfg.allow_colonize or _tutorial_colonize_task(state) is not None):
        for uc in undersized:
            uc_coords = _safe_strategy_str(uc.coords)
            hold_uc = "" if cfg.allow_colonize else " [Hold: allow_colonize=false in Config]"
            plan.append(
                PlannedAction(
                    priority="P1",
                    kind="ABANDON_COLONY",
                    planet_id=uc.planet_id,
                    planet_coords=uc_coords,
                    target_level=min_fields,
                    target_name=f"Delete colony {uc_coords} ({uc.fields_max}/{min_fields} fields)",
                    reason=(
                        f"Settled colony {uc_coords} rolled {uc.fields_max} fields "
                        f"(< {min_fields} minimum) — delete in Settings to re-colonize{hold_uc}"
                    ),
                    executable_now=bool(cfg.allow_colonize),
                )
            )

    raw_planets = list(state.planets) if cfg.allow_multi_planet else [active]
    planets_to_check = [p for p in raw_planets if p.planet_id not in undersized_pids]
    if not planets_to_check and state.planets:
        fallback_p = next((p for p in state.planets if p.planet_id not in undersized_pids), None)
        if fallback_p is not None:
            planets_to_check = [fallback_p]
    planets_to_check.sort(key=lambda p: 0 if p.planet_id == active.planet_id else 1)
    return planets_to_check


def _append_asteroid_solar_guard(
    state: GameState,
    planet: PlanetState,
    solar_base_raw: object,
    cfg: StrategyConfig,
    plan: list[PlannedAction],
) -> None:
    solar_offer = _ship_offer_map(planet).get(SOLAR_CELLS_ID)
    if planet.building_level(WEAPONS_FACTORY) < 1:
        return
    if clamp_planet_ship_order_before_end(state, planet, 1, SOLAR_CELLS_ID, cfg) <= 0:
        return
    solar_cost = (
        solar_offer.cost
        if (solar_offer is not None and not solar_offer.cost.is_zero())
        else _resources_from_dict(solar_base_raw)
    )
    can_exec_s9 = bool(
        cfg.allow_shipyard
        and solar_offer is not None
        and solar_offer.can_build
        and planet.resources.can_afford(solar_cost)
    )
    plan.append(
        PlannedAction(
            priority="P1",
            kind="BUILD_SHIP",
            planet_id=planet.planet_id,
            planet_coords=_safe_strategy_str(planet.coords),
            target_id=SOLAR_CELLS_ID,
            target_name=(_safe_strategy_str(solar_offer.name) if solar_offer else "") or "Solar cells",
            target_level=1,
            cost=solar_cost,
            missing=planet.resources.missing(solar_cost),
            reason=(
                f"Negative energy on asteroid ({catalog.fmt_compact_int(planet.energy.produced)}/"
                f"{catalog.fmt_compact_int(planet.energy.used)}); build Solar cells (0 fields)"
            ),
            executable_now=can_exec_s9,
        )
    )


def _try_append_planetary_hot_solar_guard(
    state: GameState,
    planet: PlanetState,
    *,
    solar_enabled: bool,
    forbid_solar: bool,
    solar_base_raw: Mapping[str, object],
    cfg: StrategyConfig,
    plan: list[PlannedAction],
) -> bool:
    if solar_enabled or forbid_solar or not cfg.allow_shipyard or planet.building_level(WEAPONS_FACTORY) < 1:
        return False
    if clamp_planet_ship_order_before_end(state, planet, 1, SOLAR_CELLS_ID, cfg) <= 0:
        return False
    solar_offer = _ship_offer_map(planet).get(SOLAR_CELLS_ID)
    if solar_offer is None or not solar_offer.can_build:
        return False
    f_rem = _safe_strategy_int(planet.fields_remaining, 0)
    hot_tight = (
        _safe_strategy_int(planet.fields_max, 0) > 0
        and 0 < f_rem <= _safe_strategy_int(cfg.min_free_fields_warning, 20)
        and _safe_strategy_int(planet.temperature, 0) >= _safe_strategy_int(cfg.hot_planet_solar_temp_threshold, 40)
    )
    if _planet_has_free_building_fields(planet) and not hot_tight:
        return False
    solar_cost = solar_offer.cost if not solar_offer.cost.is_zero() else _resources_from_dict(solar_base_raw)
    plan.append(
        PlannedAction(
            priority="P1",
            kind="BUILD_SHIP",
            planet_id=planet.planet_id,
            planet_coords=_safe_strategy_str(planet.coords),
            target_id=SOLAR_CELLS_ID,
            target_name=_safe_strategy_str(solar_offer.name) or "Solar cells",
            target_level=1,
            cost=solar_cost,
            missing=planet.resources.missing(solar_cost),
            reason=(
                f"Negative energy ({catalog.fmt_compact_int(planet.energy.produced)}/"
                f"{catalog.fmt_compact_int(planet.energy.used)}) with 0 free building fields; build Solar cells (0 fields)"
            ),
            executable_now=bool(planet.resources.can_afford(solar_cost)),
        )
    )
    return True


def append_negative_energy_guard(
    state: GameState,
    planet: PlanetState,
    offers: Mapping[int, BuildingOffer],
    eff_buildings: Mapping[str, int],
    *,
    ptype_now: str,
    queue_full: bool,
    allow_remote: bool,
    cfg: StrategyConfig,
    plan: list[PlannedAction],
    projected_net: int | None = None,
) -> None:
    """Emit P1 negative-energy recovery (Solar cells on solar-enabled/asteroids/full hot planets; power building otherwise)."""
    live_net = _safe_strategy_int(planet.energy.net, 0)
    is_active = planet.planet_id == state.active_planet_id
    proj_net = (
        projected_net
        if projected_net is not None
        else _effective_building_levels_and_energy(state, planet, is_active_planet=is_active)[1]
    )
    if live_net >= 0 and proj_net >= 0:
        return
    queued_s9 = queued_solar_cells_for_planet(state, planet, is_active_planet=is_active)
    if queued_s9 > 0 and proj_net >= 0:
        return

    solar_enabled = catalog.solar_cells_planet_enabled(cfg, planet.planet_id)
    if solar_enabled and ptype_now != "raid":
        if proj_net >= 0:
            return
        solar_acts = plan_solar_cells_power_actions(
            priority="P1",
            state=state,
            planet=planet,
            offers=offers,
            ship_offers=_ship_offer_map(planet),
            eff_buildings=eff_buildings,
            energy_needed=float(max(0, -live_net, -proj_net)),
            queue_full=queue_full,
            allow_remote_build=allow_remote,
            config=cfg,
            context_label=(
                f"Negative energy {catalog.fmt_compact_int(planet.energy.produced)}/"
                f"{catalog.fmt_compact_int(planet.energy.used)}"
            ),
        )
        if solar_acts:
            plan.extend(solar_acts)
            return

    solar_base_raw = (catalog.SHIPS.get("solar-cells") or {}).get("base_cost", {})
    if ptype_now == "asteroid":
        _append_asteroid_solar_guard(state, planet, solar_base_raw, cfg, plan)
        return
    if ptype_now == "raid":
        return

    forbid_solar = bool(getattr(cfg, "forbid_planetary_solar", False))
    if _try_append_planetary_hot_solar_guard(
        state,
        planet,
        solar_enabled=solar_enabled,
        forbid_solar=forbid_solar,
        solar_base_raw=solar_base_raw,
        cfg=cfg,
        plan=plan,
    ):
        return

    power_bid, power_name, _ = _pick_best_power_building(
        planet, eff_buildings, state.researches, forbid_planetary_solar=forbid_solar, config=cfg
    )
    if _is_building_allowed_on_planet(planet, power_bid, offers):
        plan.append(
            _apply_queue_cap_if_full(
                _make_build_action(
                    "P1",
                    planet,
                    power_bid,
                    power_name,
                    f"Negative energy ({catalog.fmt_compact_int(planet.energy.produced)}/{catalog.fmt_compact_int(planet.energy.used)}); mines throttled",
                    offers,
                    effective_level=_eff_level(planet, eff_buildings, power_bid),
                    researches=state.researches,
                    allow_remote_colony_build=allow_remote,
                ),
                queue_full,
            )
        )


def _append_post_throttle_actions(
    plan: list[PlannedAction],
    state_for_plan: GameState,
    cfg: StrategyConfig,
    *,
    merchant_status: Mapping[str, object] | None,
    space_pass_status: Mapping[str, object] | None,
    now_ts: float | None,
) -> None:
    from backend.planner import merchant, space_pass
    from backend.planner._boost_prep_plan import plan_boost_prep_warehouse_actions

    plan.extend(plan_boost_prep_warehouse_actions(state_for_plan, cfg, existing_plan=plan, now_ts=now_ts))
    plan.extend(
        merchant.plan_merchant_actions(
            state_for_plan, cfg, existing_plan=plan, merchant_status=merchant_status, now_ts=now_ts
        )
    )
    plan.extend(
        space_pass.plan_space_pass_claim_actions(
            state_for_plan, cfg, space_pass_status=space_pass_status, merchant_status=merchant_status, now_ts=now_ts
        )
    )


def _apply_plan_throttles(
    state: GameState,
    planets_to_check: Sequence[PlanetState],
    plan: list[PlannedAction],
    cfg: StrategyConfig,
    *,
    throttle_cooldowns: Mapping[int, float] | None,
    throttle_events: Mapping[int, object] | None,
    warn_ratio: float,
    pre_throttle_plan_fn: Callable[..., tuple[list[PlannedAction], list[PlanetState]]],
    now_ts: float | None,
) -> None:
    """Append Blast-furnace throttle advisories for planets whose storage exceeds warn thresholds."""
    if not (cfg.auto_throttle_blast_furnace and not cfg.merchant_mode):
        return
    from backend.planner.heuristics.blast_furnace import _plan_blast_furnace_throttle

    cooldown_map = throttle_cooldowns or {}
    for planet in planets_to_check:
        throttle_act = _plan_blast_furnace_throttle(
            state,
            planet,
            plan,
            cfg,
            last_throttle_ts=cooldown_map.get(planet.planet_id),
            now_ts=now_ts,
            storage_warn_ratio=warn_ratio,
            pre_throttle_plan_fn=pre_throttle_plan_fn,
            throttle_events=throttle_events,
        )
        if throttle_act is not None:
            plan.append(throttle_act)
