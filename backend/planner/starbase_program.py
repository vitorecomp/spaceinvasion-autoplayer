"""Imperial starbase (s16) hub construction program, first squadron, and surplus sink."""

from __future__ import annotations

from collections.abc import Sequence

from backend.core import catalog
from backend.core.coercion import coerce_int, coerce_optional_int
from backend.core.model import PlannedAction, Resources
from backend.planner._starbase_counts import (
    BLACK_HOLE_KEY,
    BLACK_HOLE_REQUIRED_LEVEL,
    STARBASE_PROGRAM_PREFIX,
    STARBASE_SHIP_ID,
    STARBASE_SHIP_KEY,
    STARBASE_SHIP_SLUG,
    WEAPONS_FACTORY_ID,
    _PlanetProto,
    _StateProto,
    as_resources,
    cfg_bool,
    cfg_int,
    count_docked_starbases,
    count_in_flight_starbases,
    count_queued_starbases,
    effective_hub_buildings_and_queue,
    program_unlock_active,
    resolve_hub_building_step,
    resources_from_dict,
    select_hub_planet,
    starbase_counts,
    summarize_starbases,
)

_DEFAULT_MIN_WF: int = 13
_DEFAULT_FIRST_SQUADRON: int = 3
_STALE_BLOCKING_TOKENS: tuple[str, ...] = (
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


def _build_factory_step_action(
    state: _StateProto,
    hub: _PlanetProto,
    config: object | None,
    min_wf: int,
) -> PlannedAction | None:
    eff_b, queue_slots = effective_hub_buildings_and_queue(state, hub)
    if eff_b.get(f"b{WEAPONS_FACTORY_ID}", 0) >= min_wf:
        return None
    resolved = resolve_hub_building_step(WEAPONS_FACTORY_ID, min_wf, eff_b, state.researches or {}, frozenset())
    if resolved is None:
        return None
    bid, bname, next_lvl, goal_lvl, res_unmet = resolved
    coords = str(hub.coords or "")
    if bid == WEAPONS_FACTORY_ID:
        reason = f"{STARBASE_PROGRAM_PREFIX} {bname} {next_lvl}/{goal_lvl} at hub [{coords}]"
    else:
        reason = (
            f"{STARBASE_PROGRAM_PREFIX} {bname} {next_lvl}/{goal_lvl} at hub [{coords}] "
            f"(for Weapons factory {min_wf}/{min_wf})"
        )

    offers_by_id = {
        oid: off
        for off in (hub.building_offers or ())
        if (oid := coerce_optional_int(off.building_id, None)) is not None
    }
    offer = offers_by_id.get(bid)
    if offer is not None and coerce_int(offer.target_level, next_lvl) == next_lvl:
        cost = as_resources(offer.cost)
    else:
        cost = resources_from_dict(catalog.building_cost(bid, next_lvl))
    hub_res = as_resources(hub.resources)
    missing = hub_res.missing(cost)

    allow_multi = bool(getattr(config, "allow_multi_planet", True))
    is_remote = state.active_planet_id is not None and int(hub.planet_id) != int(state.active_planet_id)
    allow_hub = not is_remote or allow_multi
    f_max = max(0, coerce_int(hub.fields_max, 0))
    f_used = max(0, coerce_int(hub.fields_used, 0))
    has_fields = f_max <= 0 or (f_max - f_used) > 0
    max_slots = max(1, coerce_int(getattr(config, "max_build_queue_slots", 1), 1))
    queue_full = queue_slots >= max_slots

    offer_ok = True
    href: str | None = None
    if offer is not None and coerce_int(offer.target_level, next_lvl) == next_lvl:
        status_l = str(offer.status_text or "").strip().lower()
        stale_res_ok = (not offer.can_build) and (not any(tok in status_l for tok in _STALE_BLOCKING_TOKENS))
        offer_ok = bool(offer.can_build) or (is_remote and stale_res_ok)
        if offer.can_build and offer.build_href:
            href = str(offer.build_href) or None

    can_exec = (
        allow_hub
        and has_fields
        and not queue_full
        and not res_unmet
        and offer_ok
        and (not cost.is_zero())
        and hub_res.can_afford(cost)
    )
    if not allow_hub:
        reason += " (multi-planet disabled)"
    elif res_unmet:
        req = res_unmet[0]
        reason += f" (requires {req.get('name', 'research')} {req.get('current', 0)}/{req.get('required', 1)})"
    elif not has_fields:
        reason += " (no free building fields)"
    elif queue_full:
        reason += " (build queue full)"

    return PlannedAction(
        priority="P1",
        kind="BUILD" if can_exec else "WAIT_RESOURCES",
        planet_id=int(hub.planet_id),
        planet_coords=coords,
        target_id=bid,
        target_name=bname,
        target_level=next_lvl,
        cost=cost,
        missing=missing,
        reason=reason,
        executable_now=can_exec,
        action_href=href if can_exec else None,
    )


def _resolve_starbase_ship_offer(hub: _PlanetProto) -> tuple[Resources, bool]:
    raw_offers = getattr(hub, "ship_offers", ()) or ()
    offer = next((o for o in raw_offers if getattr(o, "unit_id", None) == STARBASE_SHIP_ID), None)
    if offer is not None and not as_resources(getattr(offer, "cost", None)).is_zero():
        cost = as_resources(getattr(offer, "cost", None))
    else:
        cost = resources_from_dict((catalog.SHIPS.get(STARBASE_SHIP_SLUG) or {}).get("base_cost", {}))
    if offer is None:
        return cost, True
    status_l = str(getattr(offer, "status_text", "") or "").strip().lower()
    stale_ok = status_l in ("", "locked / insufficient")
    return cost, bool(getattr(offer, "can_build", False)) or stale_ok


def compute_hub_reserved_cost(
    hub: _PlanetProto,
    existing_plan: Sequence[PlannedAction] = (),
    *,
    extra_reserved: object | None = None,
) -> Resources:
    """Return cost reserved for the hub's next planned `BUILD`/`WAIT_RESOURCES`, `RESEARCH`, and P1 `BUILD_SHIP` steps."""
    hub_pid = int(hub.planet_id)
    totals = [0, 0, 0, 0]
    saw_build = False
    saw_research = False
    for act in existing_plan:
        if int(act.planet_id) != hub_pid:
            continue
        rsn = str(act.reason or "")
        if act.priority in ("P0", "P1") and "[Raid cargo target]" in rsn:
            rc_cost = as_resources(act.cost)
            mult = max(1, coerce_int(act.target_level, 1)) if act.kind == "BUILD_SHIP" else 1
            totals[0] += rc_cost.pig_iron * mult
            totals[1] += rc_cost.metal * mult
            totals[2] += rc_cost.kryptonite * mult
            totals[3] += rc_cost.spice * mult
            continue
        if rsn.startswith(STARBASE_PROGRAM_PREFIX) or "[Raid cargo target]" in rsn:
            continue
        cost = as_resources(act.cost)
        if cost.is_zero():
            continue
        mult = 1
        if act.kind in ("BUILD", "WAIT_RESOURCES") and not saw_build:
            saw_build = True
        elif act.kind == "RESEARCH" and not saw_research:
            if "running" in rsn.lower():
                continue
            saw_research = True
        elif act.kind == "BUILD_SHIP" and str(act.priority or "").strip().upper() == "P1":
            mult = max(1, coerce_int(act.target_level, 1))
        else:
            continue
        totals[0] += cost.pig_iron * mult
        totals[1] += cost.metal * mult
        totals[2] += cost.kryptonite * mult
        totals[3] += cost.spice * mult
    if extra_reserved is not None:
        ex = as_resources(extra_reserved)
        totals[0] += ex.pig_iron
        totals[1] += ex.metal
        totals[2] += ex.kryptonite
        totals[3] += ex.spice
    return Resources(*totals)


def _fmt_millions(amount: int) -> str:
    return f"{max(0, amount) / 1_000_000.0:.1f}M"


def _build_squadron_action(
    state: _StateProto,
    hub: _PlanetProto,
    config: object | None,
    *,
    total: int,
    first_sq: int,
    queued: int,
) -> PlannedAction | None:
    if queued > 0:
        return None
    cost, offer_ok = _resolve_starbase_ship_offer(hub)
    hub_res = as_resources(hub.resources)
    missing = hub_res.missing(cost)
    allow_shipyard = bool(getattr(config, "allow_shipyard", True))
    allow_multi = bool(getattr(config, "allow_multi_planet", True))
    allow_hub = state.active_planet_id is None or int(hub.planet_id) == int(state.active_planet_id) or allow_multi
    can_exec = allow_shipyard and allow_hub and offer_ok and (not cost.is_zero()) and hub_res.can_afford(cost)
    coords = str(hub.coords or "")
    reason = f"{STARBASE_PROGRAM_PREFIX} Imperial starbase first squadron {total}/{first_sq} at hub [{coords}]"
    if not allow_shipyard:
        reason += " [Hold: allow_shipyard=false in Config]"
    elif not allow_hub:
        reason += " (multi-planet disabled)"
    return PlannedAction(
        priority="P1",
        kind="BUILD_SHIP",
        planet_id=int(hub.planet_id),
        planet_coords=coords,
        target_id=STARBASE_SHIP_ID,
        target_name="Imperial starbase",
        target_level=1,
        cost=cost,
        missing=missing,
        reason=reason,
        executable_now=can_exec,
    )


def _build_sink_action(
    state: _StateProto,
    hub: _PlanetProto,
    config: object | None,
    *,
    queued: int,
    existing_plan: Sequence[PlannedAction],
    reserved_cost: object | None,
) -> PlannedAction | None:
    if queued > 0 or not cfg_bool(config, "starbase_sink_enabled", True):
        return None
    allow_shipyard = bool(getattr(config, "allow_shipyard", True))
    allow_multi = bool(getattr(config, "allow_multi_planet", True))
    allow_hub = state.active_planet_id is None or int(hub.planet_id) == int(state.active_planet_id) or allow_multi
    if not (allow_shipyard and allow_hub):
        return None
    cost, offer_ok = _resolve_starbase_ship_offer(hub)
    if cost.is_zero() or not offer_ok:
        return None
    reserve = compute_hub_reserved_cost(hub, existing_plan, extra_reserved=reserved_cost)
    hub_res = as_resources(hub.resources)
    above = Resources(
        pig_iron=max(0, hub_res.pig_iron - reserve.pig_iron),
        metal=max(0, hub_res.metal - reserve.metal),
        kryptonite=max(0, hub_res.kryptonite - reserve.kryptonite),
        spice=max(0, hub_res.spice - reserve.spice),
    )
    if not above.can_afford(cost):
        return None
    coords = str(hub.coords or "")
    reason = (
        f"{STARBASE_PROGRAM_PREFIX} sink: hub stock "
        f"{_fmt_millions(above.metal)}/{_fmt_millions(above.kryptonite)}/{_fmt_millions(above.spice)} "
        f"above reserve at hub [{coords}]"
    )
    return PlannedAction(
        priority="P2",
        kind="BUILD_SHIP",
        planet_id=int(hub.planet_id),
        planet_coords=coords,
        target_id=STARBASE_SHIP_ID,
        target_name="Imperial starbase",
        target_level=1,
        cost=cost,
        missing=Resources(),
        reason=reason,
        executable_now=True,
    )


def plan_starbase_program_actions(
    state: _StateProto,
    config: object | None,
    *,
    existing_plan: Sequence[PlannedAction] = (),
    reserved_cost: object | None = None,
    include_factory: bool = True,
    include_squadron: bool = True,
    include_sink: bool = True,
) -> list[PlannedAction]:
    """Emit the next Imperial starbase program action(s): factory L13, first squadron, or P2 sink."""
    if not program_unlock_active(state, config):
        return []
    hub = select_hub_planet(state)
    if hub is None:
        return []
    min_wf = cfg_int(config, "starbase_min_weapons_factory_level", _DEFAULT_MIN_WF, min_val=1)
    hub_b9 = max(0, coerce_int(hub.building_level(WEAPONS_FACTORY_ID), 0))
    if hub_b9 < min_wf:
        if not include_factory:
            return []
        f_act = _build_factory_step_action(state, hub, config, min_wf)
        return [f_act] if f_act is not None else []

    r15 = max(0, coerce_int((state.researches or {}).get(BLACK_HOLE_KEY, 0), 0))
    if r15 < BLACK_HOLE_REQUIRED_LEVEL:
        return []

    docked, in_flight, queued = starbase_counts(state)
    total = docked + in_flight + queued
    first_sq = cfg_int(config, "starbase_first_squadron", _DEFAULT_FIRST_SQUADRON, min_val=0)
    if total < first_sq:
        if not include_squadron:
            return []
        sq_act = _build_squadron_action(state, hub, config, total=total, first_sq=first_sq, queued=queued)
        return [sq_act] if sq_act is not None else []

    if not include_sink:
        return []
    sink_act = _build_sink_action(
        state,
        hub,
        config,
        queued=queued,
        existing_plan=existing_plan,
        reserved_cost=reserved_cost,
    )
    return [sink_act] if sink_act is not None else []


__all__ = [
    "BLACK_HOLE_KEY",
    "BLACK_HOLE_REQUIRED_LEVEL",
    "STARBASE_PROGRAM_PREFIX",
    "STARBASE_SHIP_ID",
    "STARBASE_SHIP_KEY",
    "STARBASE_SHIP_SLUG",
    "WEAPONS_FACTORY_ID",
    "compute_hub_reserved_cost",
    "count_docked_starbases",
    "count_in_flight_starbases",
    "count_queued_starbases",
    "plan_starbase_program_actions",
    "program_unlock_active",
    "select_hub_planet",
    "starbase_counts",
    "summarize_starbases",
]
