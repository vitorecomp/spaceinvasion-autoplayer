"""Shipyard target `BUILD_SHIP` planners shared by economy unlocks and Fleet Planner."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from backend.core import catalog
from backend.core.account_end import resolve_remaining_end_hours
from backend.core.config import StrategyConfig
from backend.core.model import (
    GameState,
    PlanetState,
    Resources,
    UnitOffer,
    has_in_flight_fleet_from_planet,
)
from backend.core.shipyard_ledger import (
    PlanetShipyardQueueModel,
    empire_shipyard_queue_models,
    simulate_planet_shipyard_queue,
)
from backend.planner.heuristics._cargo_helpers import (
    _adaptive_execution_enabled,
    _in_flight_ship_counts,
    _max_affordable_units,
    compute_infra_transport_targets,
)
from backend.planner.heuristics._common import (
    _norm_planet_type,
    _safe_strategy_int,
    _safe_strategy_str,
)
from backend.planner.heuristics._end_date import (
    clamp_shipyard_target_for_end_date,
    resolve_end_date_shipyard_targets,
)
from backend.planner.heuristics._shipyard_quota_guards import (
    count_empire_or_infra_quota_owned,
    count_station_and_escape_inflight,
    hold_for_local_or_sink_guard,
    hub_starbase_metal_kryp_shortfall,
    resolve_ship_offer_meta,
    skip_forbidden_planetary_solar,
    urgent_ship_flags_from_state,
)
from backend.planner.heuristics._tutorial_tasks import _tutorial_target_ship_ids
from backend.planner.heuristics._types import (
    _SLUG_TO_SHIP_KEY,
    AI_INFRA_CARGO_TAG,
    INFRA_TRANSPORT_MAX_BATCH,
    WEAPONS_FACTORY,
    PlannedAction,
)

_IN_FLIGHT_HOLD_SHIP_IDS: frozenset[int] = frozenset({1, 2, 3, 4, 5, 6, 7, 13, 14, 15, 16})


def _extract_planet_flight_info(
    flights: Mapping[str, object],
    planet_id: int,
    *,
    adaptive: bool,
) -> tuple[Mapping[str, object], Mapping[str, object], bool]:
    if not adaptive:
        return {}, {}, False
    by_pid_raw = flights.get("by_planet_id")
    flying_raw = by_pid_raw.get(planet_id) if isinstance(by_pid_raw, Mapping) else None
    flying_here: Mapping[str, object] = flying_raw if isinstance(flying_raw, Mapping) else {}
    emp_raw = flights.get("empire_in_flight")
    empire_flying: Mapping[str, object] = emp_raw if isinstance(emp_raw, Mapping) else {}
    det_raw = flights.get("detail_complete_by_planet_id")
    detail_ok = bool(det_raw.get(planet_id, True)) if isinstance(det_raw, Mapping) else True
    return flying_here, empire_flying, detail_ok


@dataclass(frozen=True)
class _ShipQuotaCtx:
    state: GameState
    planet: PlanetState
    ship_offers: Mapping[int, UnitOffer]
    config: StrategyConfig
    tutorial_ship_ids: set[int]
    adaptive: bool
    flying_here: Mapping[str, object]
    empire_in_flight: Mapping[str, object]
    station_escape_in_flight: Mapping[str, int]
    planet_model: PlanetShipyardQueueModel
    planet_models: Mapping[int, PlanetShipyardQueueModel]
    empire_unfinished: Mapping[int, int]
    detail_ok: bool
    infra_slugs: set[str]
    configured_floor: Mapping[str, int] | None
    existing_plan: Sequence[PlannedAction] = ()
    hub_shortfall: tuple[bool, int | None] = (False, None)
    urg_s10: bool = False
    urg_tr: bool = False
    rem_end_h: float | None = None


def _count_ship_quota_owned(
    ctx: _ShipQuotaCtx,
    *,
    ship_slug: str,
    skey: str,
    sid_num: int,
    offer: UnitOffer | None,
) -> tuple[int, int | None, bool]:
    return count_empire_or_infra_quota_owned(
        state=ctx.state,
        planet=ctx.planet,
        config=ctx.config,
        ship_slug=ship_slug,
        skey=skey,
        sid_num=sid_num,
        offer=offer,
        adaptive=ctx.adaptive,
        flying_here=ctx.flying_here,
        empire_in_flight=ctx.empire_in_flight,
        station_escape_in_flight=ctx.station_escape_in_flight,
        planet_model=ctx.planet_model,
        planet_models=ctx.planet_models,
        empire_unfinished=ctx.empire_unfinished,
        infra_slugs=ctx.infra_slugs,
        configured_floor=ctx.configured_floor,
    )


def _format_shipyard_reason_and_qty(
    *,
    planet: PlanetState,
    ship_name: str,
    owned: int,
    target_cnt: int,
    need: int,
    cost: Resources,
    hold_for_in_flight: bool,
    missing_b: Sequence[Mapping[str, object]],
    can_exec: bool,
    is_infra: bool,
) -> tuple[str, int]:
    ship_reason = (
        f"Fleet build target ({catalog.fmt_compact_int(owned)}/{catalog.fmt_compact_int(target_cnt)} {ship_name})"
    )
    if hold_for_in_flight:
        ship_reason += " (hold while own fleet is in transit)"
    elif planet.building_level(WEAPONS_FACTORY) < 1:
        ship_reason += " (Weapons factory b9 required)"
    elif missing_b:
        first_req = missing_b[0]
        cur_s = catalog.fmt_compact_int(_safe_strategy_int(first_req.get("current", 0), 0))
        req_s = catalog.fmt_compact_int(_safe_strategy_int(first_req.get("required", 0), 0))
        ship_reason += f" (requires {first_req['name']} {cur_s}/{req_s})"

    order_qty = 1
    if is_infra:
        ship_reason += f" {AI_INFRA_CARGO_TAG}"
        if can_exec:
            order_qty = max(1, min(need, INFRA_TRANSPORT_MAX_BATCH, _max_affordable_units(planet.resources, cost)))
    return ship_reason, order_qty


def _build_shipyard_target_action(
    ctx: _ShipQuotaCtx,
    ship_slug: str,
    target_cnt: int,
) -> tuple[PlannedAction | None, bool, int]:
    state, planet = ctx.state, ctx.planet
    if target_cnt <= 0 or skip_forbidden_planetary_solar(planet, ctx.config, ship_slug, ctx.tutorial_ship_ids):
        return None, False, 0
    skey = _SLUG_TO_SHIP_KEY.get(ship_slug)
    if not skey or len(skey) > 8 or not skey[1:].isascii() or not skey[1:].isdigit():
        return None, False, 0
    sid_num = int(skey[1:])
    offer = ctx.ship_offers.get(sid_num)
    if offer is None and catalog.missing_prerequisites(
        "ships", ship_slug, buildings=planet.buildings, researches=state.researches
    ):
        return None, False, sid_num

    owned, solar_cap, is_infra = _count_ship_quota_owned(
        ctx, ship_slug=ship_slug, skey=skey, sid_num=sid_num, offer=offer
    )
    if solar_cap is not None:
        target_cnt = min(target_cnt, solar_cap)
    need = target_cnt - owned
    if need <= 0:
        return None, False, sid_num

    ship_name, cost = resolve_ship_offer_meta(ship_slug, offer)
    missing = planet.resources.missing(cost)
    missing_b: list[Mapping[str, object]] = [
        m
        for m in catalog.missing_prerequisites(
            "ships", ship_slug, buildings=planet.buildings, researches=state.researches
        )
        if m.get("category") == "buildings"
    ]
    hold_for_in_flight = (
        has_in_flight_fleet_from_planet(state, planet)
        and not ctx.detail_ok
        and sid_num not in ctx.tutorial_ship_ids
        and sid_num in _IN_FLIGHT_HOLD_SHIP_IDS
    )
    can_exec = (
        not hold_for_in_flight
        and planet.building_level(WEAPONS_FACTORY) >= 1
        and not missing_b
        and offer is not None
        and offer.can_build
        and planet.resources.can_afford(cost)
    )
    ship_reason, order_qty = _format_shipyard_reason_and_qty(
        planet=planet,
        ship_name=ship_name,
        owned=owned,
        target_cnt=target_cnt,
        need=need,
        cost=cost,
        hold_for_in_flight=hold_for_in_flight,
        missing_b=missing_b,
        can_exec=can_exec,
        is_infra=is_infra,
    )
    if ctx.rem_end_h is not None:
        order_qty = clamp_shipyard_target_for_end_date(
            order_qty, sid_num, planet, state, ctx.planet_model.queued_hours, ctx.rem_end_h
        )
        if order_qty <= 0:
            return None, False, sid_num
    act = PlannedAction(
        priority="P2",
        kind="BUILD_SHIP",
        planet_id=planet.planet_id,
        planet_coords=_safe_strategy_str(planet.coords),
        target_id=sid_num,
        target_name=ship_name,
        target_level=order_qty,
        cost=cost,
        missing=missing,
        reason=ship_reason,
        executable_now=can_exec,
    )
    if act.executable_now and not is_infra and sid_num not in ctx.tutorial_ship_ids:
        act = hold_for_local_or_sink_guard(
            act,
            planet=planet,
            existing_plan=ctx.existing_plan,
            hub_shortfall=ctx.hub_shortfall,
            urg_s10=ctx.urg_s10,
            urg_tr=ctx.urg_tr,
            cost=cost,
            qty=order_qty,
        )
    return act, act.executable_now, sid_num


def _plan_shipyard_target_entries(
    state: GameState,
    planet: PlanetState,
    ship_offers: Mapping[int, UnitOffer],
    config: StrategyConfig,
    *,
    norm_shipyard_targets: Mapping[str, int],
    adaptive: bool,
    flights: Mapping[str, object],
    infra_slugs: set[str],
    configured_floor: Mapping[str, int] | None,
    now_ts: float | None = None,
    planet_models: Mapping[int, PlanetShipyardQueueModel] | None = None,
    empire_unfinished: Mapping[int, int] | None = None,
    existing_plan: Sequence[PlannedAction] = (),
    planned_research_rows: Sequence[Mapping[str, object]] | None = None,
    hub_shortfall: tuple[bool, int | None] | None = None,
) -> list[PlannedAction]:
    rem_end_h = resolve_remaining_end_hours(state, config, now_ts=now_ts)
    tutorial_ship_ids = _tutorial_target_ship_ids(state)
    flying_here, empire_in_flight, detail_ok = _extract_planet_flight_info(flights, planet.planet_id, adaptive=adaptive)
    station_escape_in_flight = {} if adaptive else count_station_and_escape_inflight(state)
    if planet_models is None or empire_unfinished is None:
        planet_models, empire_unfinished = empire_shipyard_queue_models(state, now_ts=now_ts)
    planet_model = planet_models.get(planet.planet_id) or simulate_planet_shipyard_queue(state, planet, now_ts=now_ts)
    eff_shortfall = (
        hub_shortfall
        if hub_shortfall is not None
        else hub_starbase_metal_kryp_shortfall(
            state, config, existing_plan, planned_research_rows=planned_research_rows, now_ts=now_ts
        )
    )
    urg_s10, urg_tr = urgent_ship_flags_from_state(state)
    q_ctx = _ShipQuotaCtx(
        state=state,
        planet=planet,
        ship_offers=ship_offers,
        config=config,
        tutorial_ship_ids=tutorial_ship_ids,
        adaptive=adaptive,
        flying_here=flying_here,
        empire_in_flight=empire_in_flight,
        station_escape_in_flight=station_escape_in_flight,
        planet_model=planet_model,
        planet_models=planet_models,
        empire_unfinished=empire_unfinished,
        detail_ok=detail_ok,
        infra_slugs=infra_slugs,
        configured_floor=configured_floor,
        existing_plan=existing_plan,
        hub_shortfall=eff_shortfall,
        urg_s10=urg_s10,
        urg_tr=urg_tr,
        rem_end_h=rem_end_h,
    )
    out_ships: list[PlannedAction] = []
    waiting_ships: list[tuple[float, PlannedAction]] = []

    for ship_slug, target_cnt in norm_shipyard_targets.items():
        ship_act, can_exec, sid_num = _build_shipyard_target_action(q_ctx, ship_slug, target_cnt)
        if ship_act is None:
            continue
        if can_exec:
            out_ships.append(ship_act)
        elif sid_num not in tutorial_ship_ids:
            waiting_ships.append((catalog.spice_equivalent(ship_act.missing), ship_act))

    waiting_ships.sort(key=lambda pair: pair[0])
    for _, wait_act in waiting_ships[:3]:
        out_ships.append(wait_act)
    return out_ships


def _plan_planet_shipyard_targets(
    state: GameState,
    planet: PlanetState,
    ship_offers: Mapping[int, UnitOffer],
    config: StrategyConfig,
    *,
    transport_demand: Mapping[str, object] | None = None,
    in_flight_counts: Mapping[str, object] | None = None,
    infra_transport_targets: Mapping[int, Mapping[str, int]] | None = None,
    now_ts: float | None = None,
    planet_models: Mapping[int, PlanetShipyardQueueModel] | None = None,
    empire_unfinished: Mapping[int, int] | None = None,
    existing_plan: Sequence[PlannedAction] = (),
    planned_research_rows: Sequence[Mapping[str, object]] | None = None,
    hub_shortfall: tuple[bool, int | None] | None = None,
) -> list[PlannedAction]:
    """Emit Shipyard `BUILD_SHIP` target actions for a single non-raid planet with Weapons factory."""
    if planet.building_level(WEAPONS_FACTORY) < 1 or not config.allow_shipyard or _norm_planet_type(planet) == "raid":
        return []
    adaptive = _adaptive_execution_enabled(config)
    flights: Mapping[str, object] = {}
    if adaptive:
        flights = in_flight_counts if isinstance(in_flight_counts, Mapping) else _in_flight_ship_counts(state)
    if planet_models is None or empire_unfinished is None:
        planet_models, empire_unfinished = empire_shipyard_queue_models(state, now_ts=now_ts)

    rem_end_h = resolve_remaining_end_hours(state, config, now_ts=now_ts)
    norm_shipyard_targets = resolve_end_date_shipyard_targets(state, config, now_ts=now_ts, rem_end_h=rem_end_h)
    configured_shipyard_floor = dict(norm_shipyard_targets)
    infra_slugs: set[str] = set()
    if adaptive and (rem_end_h is None or rem_end_h > 0.0):
        if infra_transport_targets is None and isinstance(transport_demand, Mapping):
            infra_transport_targets = compute_infra_transport_targets(
                state, config, transport_demand, in_flight_counts=flights, now_ts=now_ts
            )
        for i_slug, i_target in ((infra_transport_targets or {}).get(planet.planet_id) or {}).items():
            i_val = _safe_strategy_int(i_target, 0)
            if i_val > norm_shipyard_targets.get(i_slug, 0):
                norm_shipyard_targets[i_slug] = i_val
                infra_slugs.add(i_slug)

    return _plan_shipyard_target_entries(
        state,
        planet,
        ship_offers,
        config,
        norm_shipyard_targets=norm_shipyard_targets,
        adaptive=adaptive,
        flights=flights,
        infra_slugs=infra_slugs,
        configured_floor=configured_shipyard_floor,
        now_ts=now_ts,
        planet_models=planet_models,
        empire_unfinished=empire_unfinished,
        existing_plan=existing_plan,
        planned_research_rows=planned_research_rows,
        hub_shortfall=hub_shortfall,
    )
