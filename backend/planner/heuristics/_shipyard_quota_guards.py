"""Empire-wide shipyard quota guards: deduplication, hub Starbase reserves, colony local surplus, and flight counts."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace

from backend.core import catalog
from backend.core._inflight import parse_ship_counts_text
from backend.core.coercion import coerce_int
from backend.core.model import GameState, PlanetState, PlannedAction, Resources, UnitOffer, is_in_flight_fleet_job
from backend.core.shipyard_ledger import PlanetShipyardQueueModel
from backend.planner._starbase_counts import (
    BLACK_HOLE_KEY,
    BLACK_HOLE_REQUIRED_LEVEL,
    STARBASE_PROGRAM_PREFIX,
    STARBASE_SHIP_ID,
    as_resources,
    cfg_bool,
    program_unlock_active,
    select_hub_planet,
)
from backend.planner._starbase_horizon import STARBASE_SINK_PREFIX
from backend.planner.heuristics._common import (
    _norm_planet_type,
    _resources_from_dict,
    _safe_strategy_int,
    _safe_strategy_str,
)
from backend.planner.heuristics._queues import queued_solar_cells_for_planet
from backend.planner.heuristics._types import (
    AI_ALIEN_FLEET_TAG,
    AI_INFRA_CARGO_TAG,
    AI_RAID_CARGO_TAG,
)
from backend.planner.starbase_program import _resolve_starbase_ship_offer, compute_planet_reserved_cost

HUB_SINK_HOLD_TAG = " (hold: hub Starbase sink Metal/Kryptonite reserve)"
LOCAL_RESERVE_HOLD_TAG = " (hold: reserved for local build/plan)"


def count_station_and_escape_inflight(state: GameState) -> dict[str, int]:
    """Count friendly in-flight ships on `STATION`, `ESCAPE_FLIGHT`, or returning flights regardless of `adaptive`."""
    out: dict[str, int] = {}
    for q in getattr(state, "active_queues", ()) or ():
        if not is_in_flight_fleet_job(q) or bool(getattr(q, "hostile", False)):
            continue
        name_s = _safe_strategy_str(getattr(q, "name", ""))
        detail_s = _safe_strategy_str(getattr(q, "detail", ""))
        comb = f"{name_s} {detail_s}".lower()
        if any(tok in comb for tok in ("hostile", "enemy", "feind")) or comb.lstrip().startswith("incoming"):
            continue
        if not (
            "station" in comb
            or "escape" in comb
            or "fleet save" in comb
            or "↩" in name_s
            or detail_s.strip().lower().startswith("returning")
        ):
            continue
        for skey, qty in parse_ship_counts_text(detail_s).items():
            if qty > 0:
                out[skey] = out.get(skey, 0) + qty
    return out


def planet_quota_local_surplus(
    planet: PlanetState,
    existing_plan: Sequence[PlannedAction] = (),
    *,
    extra_reserved: Resources | None = None,
) -> Resources:
    """Return `planet`'s resources remaining above its own `BUILD`/`WAIT_RESOURCES`/`RESEARCH`/`P1` reservations."""
    res = as_resources(getattr(planet, "resources", None))
    reserve = compute_planet_reserved_cost(planet, existing_plan, extra_reserved=extra_reserved)
    return Resources(
        pig_iron=max(0, res.pig_iron - reserve.pig_iron),
        metal=max(0, res.metal - reserve.metal),
        kryptonite=max(0, res.kryptonite - reserve.kryptonite),
        spice=max(0, res.spice - reserve.spice),
    )


def _planned_hub_s16_cost(hub_pid: int, existing_plan: Sequence[PlannedAction]) -> tuple[int, int]:
    """Return `(metal, kryptonite)` already allocated to planned executable hub `s16` builds."""
    metal = kryp = 0
    for a in existing_plan:
        if (
            a.kind == "BUILD_SHIP"
            and a.target_id == STARBASE_SHIP_ID
            and int(a.planet_id) == hub_pid
            and a.executable_now
        ):
            qty = max(1, coerce_int(a.target_level, 1))
            c = as_resources(a.cost)
            metal += c.metal * qty
            kryp += c.kryptonite * qty
    return metal, kryp


def hub_starbase_metal_kryp_shortfall(
    state: GameState,
    config: object | None,
    existing_plan: Sequence[PlannedAction] = (),
    *,
    planned_research_rows: Sequence[Mapping[str, object]] | None = None,
    now_ts: float | None = None,
) -> tuple[bool, int | None]:
    """Return `(shortfall, hub_planet_id)` when active hub Starbase sink lacks Metal or Kryptonite for `s16`."""
    r15 = max(0, coerce_int((getattr(state, "researches", None) or {}).get(BLACK_HOLE_KEY, 0), 0))
    if not (
        cfg_bool(config, "starbase_program_enabled", True)
        and cfg_bool(config, "starbase_sink_enabled", True)
        and r15 >= BLACK_HOLE_REQUIRED_LEVEL
        and program_unlock_active(state, config)
    ):
        return False, None
    hub = select_hub_planet(state)
    if hub is None:
        return False, None
    s16_cost, _ = _resolve_starbase_ship_offer(hub)
    if s16_cost.metal <= 0 and s16_cost.kryptonite <= 0:
        return False, int(hub.planet_id)

    from backend.planner._urplasma_co import compute_hub_research_reserved_total

    hub_res_extra = compute_hub_research_reserved_total(
        state, config, planned_research_rows=planned_research_rows, existing_plan=existing_plan, now_ts=now_ts
    )
    reserve = compute_planet_reserved_cost(hub, existing_plan, extra_reserved=hub_res_extra)
    planned_m, planned_k = _planned_hub_s16_cost(int(hub.planet_id), existing_plan)
    hub_res = as_resources(getattr(hub, "resources", None))
    above_m = max(0, hub_res.metal - reserve.metal - planned_m)
    above_k = max(0, hub_res.kryptonite - reserve.kryptonite - planned_k)
    short = (s16_cost.metal > 0 and above_m < s16_cost.metal) or (
        s16_cost.kryptonite > 0 and above_k < s16_cost.kryptonite
    )
    return short, int(hub.planet_id)


def urgent_ship_flags_from_state(
    state: GameState, spare_budget: Mapping[str, object] | None = None
) -> tuple[bool, bool]:
    """Return `(urg_s10, urg_tr)` matching zero-hull urgent replacement thresholds."""
    urgent_map = spare_budget.get("urgent_replacements") if isinstance(spare_budget, Mapping) else None
    if isinstance(urgent_map, Mapping):
        return bool(urgent_map.get("s10", False)), bool(urgent_map.get("s1", False) or urgent_map.get("s2", False))
    non_raid = [p for p in (getattr(state, "planets", ()) or ()) if _norm_planet_type(p) != "raid"]
    in_f = count_station_and_escape_inflight(state)
    total_s10 = sum(max(0, _safe_strategy_int((p.ships or {}).get("s10", 0), 0)) for p in non_raid) + in_f.get("s10", 0)
    total_tr = (
        sum(
            max(0, _safe_strategy_int((p.ships or {}).get("s1", 0), 0))
            + max(0, _safe_strategy_int((p.ships or {}).get("s2", 0), 0))
            for p in non_raid
        )
        + in_f.get("s1", 0)
        + in_f.get("s2", 0)
    )
    return total_s10 == 0, total_tr == 0


def is_static_quota_ship_action(act: PlannedAction) -> bool:
    """Return True when `act` is a non-infra, non-tutorial, non-tag `BUILD_SHIP` from static `shipyard_targets`."""
    if act.kind != "BUILD_SHIP" or act.manual_queue_id is not None:
        return False
    rsn = _safe_strategy_str(act.reason)
    if (
        rsn.startswith((STARBASE_PROGRAM_PREFIX, STARBASE_SINK_PREFIX, "Tutorial:"))
        or AI_INFRA_CARGO_TAG in rsn
        or AI_RAID_CARGO_TAG in rsn
        or AI_ALIEN_FLEET_TAG in rsn
    ):
        return False
    if act.target_id == STARBASE_SHIP_ID:
        return False
    return _safe_strategy_str(act.priority).upper() != "P1"


def dedupe_empire_quota_ship_actions(actions: Sequence[PlannedAction]) -> list[PlannedAction]:
    """Deduplicate static `shipyard_targets` `BUILD_SHIP` orders across yards (keep best executable, else 1 wait)."""
    static_indices_by_sid: dict[int, list[int]] = {}
    for idx, act in enumerate(actions):
        if is_static_quota_ship_action(act) and act.target_id is not None:
            static_indices_by_sid.setdefault(int(act.target_id), []).append(idx)

    drop_indices: set[int] = set()
    for idxs in static_indices_by_sid.values():
        if len(idxs) <= 1:
            continue
        exec_idxs = [i for i in idxs if actions[i].executable_now]
        keep = exec_idxs[0] if exec_idxs else min(idxs, key=lambda i: catalog.spice_equivalent(actions[i].missing))
        drop_indices.update(i for i in idxs if i != keep)
    return [act for idx, act in enumerate(actions) if idx not in drop_indices]


def append_hold_reason(reason: str, tag: str) -> str:
    """Append `tag` once cleanly without duplicating existing suffix."""
    return reason if tag.strip() in reason else f"{reason}{tag}"


def hold_for_local_or_sink_guard(
    act: PlannedAction,
    *,
    planet: PlanetState | None,
    existing_plan: Sequence[PlannedAction],
    hub_shortfall: tuple[bool, int | None],
    urg_s10: bool,
    urg_tr: bool,
    cost: Resources,
    qty: int,
    check_local_reserve: bool = True,
) -> PlannedAction:
    """Enforce hub Starbase sink and colony local-surplus guards on a non-urgent static quota `BUILD_SHIP`."""
    if not act.executable_now or not is_static_quota_ship_action(act):
        return act
    sid = catalog.safe_optional_int(act.target_id, None)
    if (sid == 10 and urg_s10) or (sid in (1, 2) and urg_tr):
        return act
    short_sink, hub_pid = hub_shortfall
    if short_sink and hub_pid is not None and int(act.planet_id) == hub_pid and (cost.metal > 0 or cost.kryptonite > 0):
        return replace(
            act,
            executable_now=False,
            reason=append_hold_reason(_safe_strategy_str(act.reason), HUB_SINK_HOLD_TAG),
        )
    if check_local_reserve and planet is not None:
        total_cost = Resources(
            pig_iron=cost.pig_iron * qty,
            metal=cost.metal * qty,
            kryptonite=cost.kryptonite * qty,
            spice=cost.spice * qty,
        )
        surplus = planet_quota_local_surplus(planet, existing_plan)
        if not surplus.can_afford(total_cost):
            return replace(
                act,
                executable_now=False,
                missing=surplus.missing(total_cost),
                reason=append_hold_reason(_safe_strategy_str(act.reason), LOCAL_RESERVE_HOLD_TAG),
            )
    return act


def resolve_ship_offer_meta(ship_slug: str, offer: UnitOffer | None) -> tuple[str, Resources]:
    """Resolve display name and unit cost from a live `UnitOffer` or catalog entry."""
    if offer is not None:
        return _safe_strategy_str(offer.name) or ship_slug, offer.cost
    info = catalog.resolve_unit("ships", ship_slug) or {}
    return str(info.get("name") or ship_slug), _resources_from_dict(info.get("base_cost", {}))


def skip_forbidden_planetary_solar(
    planet: PlanetState,
    config: object,
    ship_slug: str,
    tutorial_ship_ids: set[int],
) -> bool:
    """Return True when `forbid_planetary_solar` suppresses `solar-cells` quota on non-asteroid `planet`."""
    return (
        ship_slug == "solar-cells"
        and _norm_planet_type(planet) != "asteroid"
        and bool(getattr(config, "forbid_planetary_solar", False))
        and not catalog.solar_cells_planet_enabled(config, planet.planet_id)
        and 9 not in tutorial_ship_ids
    )


def count_empire_or_infra_quota_owned(
    *,
    state: GameState,
    planet: PlanetState,
    config: object,
    ship_slug: str,
    skey: str,
    sid_num: int,
    offer: UnitOffer | None,
    adaptive: bool,
    flying_here: Mapping[str, object],
    empire_in_flight: Mapping[str, object],
    station_escape_in_flight: Mapping[str, int],
    planet_model: PlanetShipyardQueueModel,
    planet_models: Mapping[int, PlanetShipyardQueueModel],
    empire_unfinished: Mapping[int, int],
    infra_slugs: set[str],
    configured_floor: Mapping[str, int] | None,
) -> tuple[int, int | None, bool]:
    """Count empire-wide owned hulls for static `shipyard_targets` and per-planet hulls for `infra` targets."""
    empire_planets = [p for p in (state.planets or ()) if _norm_planet_type(p) != "raid"]
    if _norm_planet_type(planet) != "raid" and all(p.planet_id != planet.planet_id for p in empire_planets):
        empire_planets.append(planet)
    emp_docked = sum(
        max(
            0,
            _safe_strategy_int(
                p.ships.get(skey, offer.owned if (p.planet_id == planet.planet_id and offer is not None) else 0), 0
            ),
        )
        for p in empire_planets
    )
    emp_queued = max(0, _safe_strategy_int(empire_unfinished.get(sid_num, 0), 0))
    if planet.planet_id not in planet_models:
        emp_queued += max(0, _safe_strategy_int(planet_model.unfinished_by_ship.get(sid_num, 0), 0))
    emp_in_flight = (
        max(0, _safe_strategy_int(empire_in_flight.get(skey, 0), 0))
        if adaptive
        else max(0, _safe_strategy_int(station_escape_in_flight.get(skey, 0), 0))
    )
    emp_owned = emp_docked + emp_queued + emp_in_flight

    solar_cap: int | None = None
    if skey == catalog.SOLAR_CELL_KEY and catalog.solar_cells_planet_enabled(config, planet.planet_id):
        solar_cap = catalog.resolve_solar_params(config).max_per_planet

    floor_val = configured_floor.get(ship_slug, 0) if configured_floor is not None else 0
    if configured_floor is not None and ship_slug in infra_slugs and emp_owned >= floor_val:
        docked_here = max(0, _safe_strategy_int(planet.ships.get(skey, offer.owned if offer is not None else 0), 0))
        queued_here = max(0, _safe_strategy_int(planet_model.unfinished_by_ship.get(sid_num, 0), 0))
        flying_h = max(0, _safe_strategy_int(flying_here.get(skey, 0), 0)) if adaptive else 0
        return docked_here + queued_here + flying_h, solar_cap, True

    if skey == catalog.SOLAR_CELL_KEY:
        emp_queued = max(
            emp_queued,
            queued_solar_cells_for_planet(state, planet, is_active_planet=(planet.planet_id == state.active_planet_id)),
        )
        emp_owned = emp_docked + emp_queued + emp_in_flight
    return emp_owned, solar_cap, False


def apply_economy_shipyard_quota_guards(
    state: GameState,
    advisories: list[PlannedAction],
    *,
    cfg: object | None,
    existing_plan: Sequence[PlannedAction],
    now_ts: float | None = None,
) -> list[PlannedAction]:
    """Enforce hub sink, colony local-surplus, and empire multi-yard deduping on economy `BUILD_SHIP` advisories."""
    hub_short = hub_starbase_metal_kryp_shortfall(state, cfg, existing_plan, now_ts=now_ts)
    hub = select_hub_planet(state)
    hub_pid = int(hub.planet_id) if hub is not None else None
    urg_s10, urg_tr = urgent_ship_flags_from_state(state)
    p_by_id = {p.planet_id: p for p in (state.planets or ())}
    guarded = [
        hold_for_local_or_sink_guard(
            act,
            planet=p_by_id.get(act.planet_id),
            existing_plan=existing_plan,
            hub_shortfall=hub_short,
            urg_s10=urg_s10,
            urg_tr=urg_tr,
            cost=as_resources(act.cost),
            qty=max(1, coerce_int(act.target_level, 1)),
            check_local_reserve=(hub_pid is None or int(act.planet_id) != hub_pid),
        )
        for act in advisories
    ]
    return dedupe_empire_quota_ship_actions(guarded)


def collect_empire_shipyard_targets(
    planets_for_ships: Sequence[PlanetState],
    *,
    rc_pids: set[int],
    state_for_plan: GameState,
    cfg: object,
    existing_plan: Sequence[PlannedAction],
    planned_research_rows: Sequence[Mapping[str, object]] | None,
    now_ts: float | None,
    plan_planet_fn: object,
    offer_map_fn: object,
    extra_kwargs: Mapping[str, object],
) -> list[PlannedAction]:
    """Plan and empire-deduplicate static `shipyard_targets` across all eligible shipyard planets."""
    hub_short = hub_starbase_metal_kryp_shortfall(
        state_for_plan, cfg, existing_plan, planned_research_rows=planned_research_rows, now_ts=now_ts
    )
    target_batch: list[PlannedAction] = []
    for planet in planets_for_ships:
        target_ships = plan_planet_fn(  # type: ignore[operator]
            state_for_plan,
            planet,
            offer_map_fn(planet),  # type: ignore[operator]
            cfg,
            existing_plan=existing_plan,
            planned_research_rows=planned_research_rows,
            hub_shortfall=hub_short,
            **extra_kwargs,
        )
        if planet.planet_id in rc_pids:
            target_ships = [a for a in target_ships if not (a.kind == "BUILD_SHIP" and a.target_id == 3)]
        target_batch.extend(target_ships)
    return dedupe_empire_quota_ship_actions(target_batch)
