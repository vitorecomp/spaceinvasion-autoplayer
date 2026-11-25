"""Teleporter (b18) level-1 pair planner rule (`teleporter_pair_auto`, P2 from surplus above P0/P1 needs)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.core import catalog
from backend.core.coercion import coerce_int, coerce_optional_int
from backend.core.model import GameState, PlanetState, PlannedAction, Resources, normalize_planet_type
from backend.planner._starbase_counts import (
    _PlanetProto,
    as_resources,
    cfg_bool,
    is_active_construction_status,
    resources_from_dict,
    select_hub_planet,
)
from backend.planner.heuristics._queues import _count_planet_building_queues, _max_build_slots, _queued_building_counts

TELEPORTER_EXPERIMENT_PREFIX: str = "Teleporter experiment:"
TELEPORTER_BUILDING_ID: int = 18
TELEPORTER_ACCEL_BUILDING_ID: int = 17
TELEPORTER_RESEARCH_KEY: str = "r14"
TELEPORTER_RESEARCH_REQUIRED_LEVEL: int = 6
TELEPORTER_ACCEL_REQUIRED_LEVEL: int = 2
TELEPORTER_MAX_LEVEL: int = 1
TELEPORTER_PAIR_COUNT: int = 2

_BLOCKING_OFFER_TOKENS: tuple[str, ...] = (
    "in progress",
    "construction",
    "queue",
    "full",
    "require",
    "prereq",
    "locked",
    "blocked",
    "field",
    "max",
    "unmet",
    "demolish",
    "research",
    "occupied",
    "already",
    "not allowed",
    "unavailable",
)


def _has_free_fields(planet: PlanetState) -> bool:
    f_max = coerce_int(getattr(planet, "fields_max", 0), 0)
    if f_max <= 0:
        return True
    f_used = max(0, coerce_int(getattr(planet, "fields_used", 0), 0))
    return f_used < f_max


def _planet_has_queued_b18(state: GameState, planet: PlanetState, *, is_active: bool) -> bool:
    if _queued_building_counts(state, planet, is_active_planet=is_active).get(TELEPORTER_BUILDING_ID, 0) > 0:
        return True
    return any(
        coerce_optional_int(o.building_id, None) == TELEPORTER_BUILDING_ID
        and is_active_construction_status(o.status_text)
        for o in (planet.building_offers or ())
    )


def _planet_p01_reserved_cost(
    planet_id: int,
    existing_plan: Sequence[PlannedAction],
    *,
    extra_reserved: Resources | None = None,
) -> Resources:
    """Return sum of P0 and P1 needs committed on `planet_id` so P2 Teleporter never starves P0/P1."""
    totals = [0, 0, 0, 0]
    saw_build = False
    saw_research = False
    for act in existing_plan:
        if int(act.planet_id) != int(planet_id) or act.priority not in ("P0", "P1"):
            continue
        if act.kind in ("MERCHANT_TRADE", "TRANSPORT"):
            continue
        cost = as_resources(act.cost)
        if cost.is_zero():
            continue
        mult = 1
        rsn = str(act.reason or "")
        if "[Raid cargo target]" in rsn:
            mult = max(1, coerce_int(act.target_level, 1)) if act.kind == "BUILD_SHIP" else 1
        elif act.kind in ("BUILD", "WAIT_RESOURCES") and not saw_build:
            saw_build = True
        elif act.kind == "RESEARCH" and not saw_research:
            if "running" in rsn.lower():
                continue
            saw_research = True
        elif act.kind == "BUILD_SHIP":
            mult = max(1, coerce_int(act.target_level, 1))
        else:
            continue
        totals[0] += cost.pig_iron * mult
        totals[1] += cost.metal * mult
        totals[2] += cost.kryptonite * mult
        totals[3] += cost.spice * mult
    if extra_reserved is not None:
        totals[0] += max(0, int(extra_reserved.pig_iron))
        totals[1] += max(0, int(extra_reserved.metal))
        totals[2] += max(0, int(extra_reserved.kryptonite))
        totals[3] += max(0, int(extra_reserved.spice))
    return Resources(*totals)


def _resolve_b18_offer_and_cost(
    planet: PlanetState,
    *,
    is_remote: bool,
) -> tuple[Resources, bool, str | None]:
    offer = next(
        (
            o
            for o in (planet.building_offers or ())
            if coerce_optional_int(o.building_id, None) == TELEPORTER_BUILDING_ID
        ),
        None,
    )
    wiki_cost = resources_from_dict(catalog.building_cost(TELEPORTER_BUILDING_ID, 1))
    if offer is None:
        can_live_verify = is_remote or not bool(planet.building_offers)
        return wiki_cost, can_live_verify, None
    offer_cost = as_resources(offer.cost)
    cost = offer_cost if not offer_cost.is_zero() else wiki_cost
    tgt = coerce_optional_int(offer.target_level, None)
    if tgt is not None and tgt > TELEPORTER_MAX_LEVEL:
        return cost, False, None
    status_l = str(offer.status_text or "").strip().lower()
    stale_ok = is_remote and (not offer.can_build) and (not any(tok in status_l for tok in _BLOCKING_OFFER_TOKENS))
    offer_ok = bool(offer.can_build) or stale_ok
    href = (str(offer.build_href) or None) if (offer.can_build and offer.build_href) else None
    return cost, offer_ok, href


def plan_teleporter_pair_actions(
    state: GameState,
    config: object | None = None,
    *,
    existing_plan: Sequence[PlannedAction] = (),
    extra_reserved_by_pid: Mapping[int, Resources] | None = None,
) -> list[PlannedAction]:
    """Emit at most one level-1 Teleporter pair (hub + first eligible colony) at P2 from P0/P1 surplus."""
    if not cfg_bool(config, "teleporter_pair_auto", True):
        return []
    r14_lvl = max(0, coerce_int((state.researches or {}).get(TELEPORTER_RESEARCH_KEY, 0), 0))
    if r14_lvl < TELEPORTER_RESEARCH_REQUIRED_LEVEL:
        return []

    normal_planets = [p for p in (state.planets or ()) if normalize_planet_type(p) == "normal"]
    if len(normal_planets) < TELEPORTER_PAIR_COUNT:
        return []

    active_pid = state.active_planet_id
    b18_present_pids: set[int] = set()
    eligible_pids: set[int] = set()
    capable_pids: set[int] = set()

    for planet in normal_planets:
        is_active = active_pid is not None and int(planet.planet_id) == int(active_pid)
        built_b18 = max(0, planet.building_level(TELEPORTER_BUILDING_ID))
        queued_b18 = _planet_has_queued_b18(state, planet, is_active=is_active)
        if built_b18 >= 1 or queued_b18:
            b18_present_pids.add(int(planet.planet_id))
            capable_pids.add(int(planet.planet_id))
            continue
        if max(
            0, planet.building_level(TELEPORTER_ACCEL_BUILDING_ID)
        ) >= TELEPORTER_ACCEL_REQUIRED_LEVEL and _has_free_fields(planet):
            eligible_pids.add(int(planet.planet_id))
            capable_pids.add(int(planet.planet_id))

    if len(b18_present_pids) >= TELEPORTER_PAIR_COUNT or len(capable_pids) < TELEPORTER_PAIR_COUNT:
        return []

    hub: _PlanetProto | None = select_hub_planet(state)
    hub_pid = int(hub.planet_id) if hub is not None else None
    ordered_candidates: list[PlanetState] = []
    if hub_pid is not None:
        hub_norm = next((p for p in normal_planets if int(p.planet_id) == hub_pid), None)
        if hub_norm is not None and int(hub_norm.planet_id) in eligible_pids:
            ordered_candidates.append(hub_norm)
    for planet in normal_planets:
        pid = int(planet.planet_id)
        if pid in eligible_pids and (hub_pid is None or pid != hub_pid):
            ordered_candidates.append(planet)

    slots_left = TELEPORTER_PAIR_COUNT - len(b18_present_pids)
    targets = ordered_candidates[:slots_left]
    if not targets:
        return []

    allow_multi = cfg_bool(config, "allow_multi_planet", True)
    actions: list[PlannedAction] = []
    for planet in targets:
        pid = int(planet.planet_id)
        is_active = active_pid is None or pid == int(active_pid)
        if not is_active and not allow_multi:
            continue
        if _count_planet_building_queues(state, planet, is_active_planet=is_active) >= _max_build_slots(planet, state):
            continue
        cost, offer_ok, href = _resolve_b18_offer_and_cost(planet, is_remote=(active_pid is not None and not is_active))
        if not offer_ok or cost.is_zero():
            continue
        extra_res = extra_reserved_by_pid.get(pid) if isinstance(extra_reserved_by_pid, Mapping) else None
        reserve = _planet_p01_reserved_cost(pid, existing_plan, extra_reserved=extra_res)
        stock = as_resources(planet.resources)
        above = Resources(
            pig_iron=max(0, stock.pig_iron - reserve.pig_iron),
            metal=max(0, stock.metal - reserve.metal),
            kryptonite=max(0, stock.kryptonite - reserve.kryptonite),
            spice=max(0, stock.spice - reserve.spice),
        )
        if not above.can_afford(cost):
            continue
        role = "hub" if (hub_pid is not None and pid == hub_pid) else "colony"
        coords = str(planet.coords or "")
        actions.append(
            PlannedAction(
                priority="P2",
                kind="BUILD",
                planet_id=pid,
                planet_coords=coords,
                target_id=TELEPORTER_BUILDING_ID,
                target_name="Teleporter",
                target_level=TELEPORTER_MAX_LEVEL,
                cost=cost,
                missing=Resources(),
                reason=f"{TELEPORTER_EXPERIMENT_PREFIX} {role} Teleporter 1/1 [{coords}] (above P0/P1 stock, 0.15 starbase pair)",
                executable_now=True,
                action_href=href,
            )
        )
    return actions


__all__ = [
    "TELEPORTER_ACCEL_BUILDING_ID",
    "TELEPORTER_ACCEL_REQUIRED_LEVEL",
    "TELEPORTER_BUILDING_ID",
    "TELEPORTER_EXPERIMENT_PREFIX",
    "TELEPORTER_MAX_LEVEL",
    "TELEPORTER_PAIR_COUNT",
    "TELEPORTER_RESEARCH_KEY",
    "TELEPORTER_RESEARCH_REQUIRED_LEVEL",
    "plan_teleporter_pair_actions",
]
