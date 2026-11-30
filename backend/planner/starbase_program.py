"""Imperial starbase (s16) hub/colony shipyard program, capacity expansion, first squadron, and sink."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.core import catalog
from backend.core.account_end import extract_account_end_utc, resolve_remaining_end_hours
from backend.core.coercion import coerce_int, coerce_optional_int
from backend.core.model import PlannedAction, Resources
from backend.core.ship_timing import clamp_ship_build_quantity, max_ship_order_quantity_before_end
from backend.planner._jit_reserve import compute_jit_action_reserve
from backend.planner._starbase_capacity import (
    STARBASE_CAPACITY_PREFIX,
    STARBASE_STOCK_BACKLOG_DAYS,
    StarbaseCapacityChoice,
    StarbaseCapacitySnapshot,
    b17_energy_tech_target,
    capacity_unlock_in_reach,
    evaluate_starbase_capacity,
    select_starbase_capacity_upgrade,
    starbase_shipyard_rate_per_day,
    summarize_starbase_shipyards,
)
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
    count_planet_queued_starbases,
    count_queued_starbases,
    effective_hub_buildings_and_queue,
    eligible_sink_shipyard_planets,
    planet_has_queued_shipyard,
    program_unlock_active,
    resolve_hub_building_step,
    resources_from_dict,
    select_hub_planet,
    starbase_counts,
    starbases_ordered_in_ledger,
)
from backend.planner._starbase_gather import plan_starbase_gather_actions
from backend.planner._starbase_horizon import (
    STARBASE_SINK_PREFIX,
    cfg_starbase_horizon_hours,
    compute_sink_batch_order,
    estimate_queued_starbases_before_end,
    should_flush_starbases_to_horizon,
    summarize_shipyard_horizons,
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


def _find_planet(state: _StateProto, planet_id: int) -> _PlanetProto | None:
    return next((p for p in (state.planets or ()) if int(p.planet_id) == int(planet_id)), None)


def _format_step_reason(
    bid: int,
    bname: str,
    next_lvl: int,
    goal_lvl: int,
    coords: str,
    target_lvl: int,
    *,
    choice: StarbaseCapacityChoice | None,
) -> str:
    if choice is None:
        if bid == WEAPONS_FACTORY_ID:
            return f"{STARBASE_PROGRAM_PREFIX} {bname} {next_lvl}/{goal_lvl} at hub [{coords}]"
        return (
            f"{STARBASE_PROGRAM_PREFIX} {bname} {next_lvl}/{goal_lvl} at hub [{coords}] "
            f"(for Weapons factory {target_lvl}/{target_lvl})"
        )
    if bid == choice.target_building_id and next_lvl == choice.target_level:
        return choice.reason
    where = "hub" if choice.kind == "hub_b17" else f"[{coords}]"
    cap_info = catalog.BUILDING_BY_ID.get(choice.target_building_id)
    cap_name = (
        str(cap_info.get("name") or f"b{choice.target_building_id}")
        if isinstance(cap_info, Mapping)
        else f"b{choice.target_building_id}"
    )
    return (
        f"{STARBASE_CAPACITY_PREFIX} {bname} {next_lvl}/{goal_lvl} at {where} "
        f"(for {cap_name} {choice.target_level}, +{choice.added_per_day:.2f}/day)"
    )


def _build_planet_step_action(
    state: _StateProto,
    planet: _PlanetProto,
    config: object | None,
    target_bid: int,
    target_lvl: int,
    *,
    choice: StarbaseCapacityChoice | None = None,
) -> PlannedAction | None:
    eff_b, queue_slots = effective_hub_buildings_and_queue(state, planet)
    if eff_b.get(f"b{target_bid}", 0) >= target_lvl:
        return None
    resolved = resolve_hub_building_step(target_bid, target_lvl, eff_b, state.researches or {}, frozenset())
    if resolved is None:
        return None
    bid, bname, next_lvl, goal_lvl, res_unmet = resolved
    coords = str(planet.coords or "")
    reason = _format_step_reason(bid, bname, next_lvl, goal_lvl, coords, target_lvl, choice=choice)

    offers_by_id = {
        oid: off
        for off in (planet.building_offers or ())
        if (oid := coerce_optional_int(off.building_id, None)) is not None
    }
    offer = offers_by_id.get(bid)
    if offer is not None and coerce_int(offer.target_level, next_lvl) == next_lvl:
        cost = as_resources(offer.cost)
    else:
        cost = resources_from_dict(catalog.building_cost(bid, next_lvl))
    planet_res = as_resources(planet.resources)
    missing = planet_res.missing(cost)

    allow_multi = bool(getattr(config, "allow_multi_planet", True))
    is_remote = state.active_planet_id is not None and int(planet.planet_id) != int(state.active_planet_id)
    allow_planet = not is_remote or allow_multi
    f_max = max(0, coerce_int(planet.fields_max, 0))
    f_used = max(0, coerce_int(planet.fields_used, 0))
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
        allow_planet
        and has_fields
        and not queue_full
        and not res_unmet
        and offer_ok
        and (not cost.is_zero())
        and planet_res.can_afford(cost)
    )
    if not allow_planet:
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
        planet_id=int(planet.planet_id),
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


def _resolve_starbase_ship_offer(planet: _PlanetProto) -> tuple[Resources, bool]:
    raw_offers = getattr(planet, "ship_offers", ()) or ()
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


def compute_planet_reserved_cost(
    planet: _PlanetProto,
    existing_plan: Sequence[PlannedAction] = (),
    *,
    extra_reserved: object | None = None,
    state: object | None = None,
    plan_result: Mapping[str, object] | None = None,
    now_ts: float | None = None,
    apply_hub_jit: bool = False,
) -> Resources:
    """Return cost reserved for `planet`'s next planned `BUILD`/`WAIT_RESOURCES`, `RESEARCH`, and P1 `BUILD_SHIP` steps."""
    pid = int(planet.planet_id)
    totals = [0, 0, 0, 0]
    saw_build = False
    saw_research = False
    for act in existing_plan:
        if int(act.planet_id) != pid:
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
        if rsn.startswith((STARBASE_PROGRAM_PREFIX, STARBASE_SINK_PREFIX)) or "[Raid cargo target]" in rsn:
            continue
        cost = as_resources(act.cost)
        if cost.is_zero():
            continue
        mult = 1
        if act.kind in ("BUILD", "WAIT_RESOURCES") and not saw_build:
            saw_build = True
            if apply_hub_jit and not act.executable_now:
                cost = compute_jit_action_reserve(act, cost=cost, state=state, plan_result=plan_result, now_ts=now_ts)
        elif act.kind == "RESEARCH" and not saw_research:
            if "running" in rsn.lower():
                continue
            saw_research = True
            if apply_hub_jit and not act.executable_now:
                cost = compute_jit_action_reserve(act, cost=cost, state=state, plan_result=plan_result, now_ts=now_ts)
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


def compute_hub_reserved_cost(
    hub: _PlanetProto,
    existing_plan: Sequence[PlannedAction] = (),
    *,
    extra_reserved: object | None = None,
    state: object | None = None,
    plan_result: Mapping[str, object] | None = None,
    now_ts: float | None = None,
) -> Resources:
    """Return cost reserved for the hub's next planned `BUILD`/`WAIT_RESOURCES`, `RESEARCH`, and P1 `BUILD_SHIP` steps."""
    return compute_planet_reserved_cost(
        hub,
        existing_plan,
        extra_reserved=extra_reserved,
        state=state,
        plan_result=plan_result,
        now_ts=now_ts,
        apply_hub_jit=(state is not None or plan_result is not None),
    )


def _fmt_millions(amount: int) -> str:
    return f"{max(0, amount) / 1_000_000.0:.1f}M"


def _build_squadron_action(
    state: _StateProto,
    hub: _PlanetProto,
    config: object | None,
    *,
    total: int,
    first_sq: int,
    hub_queued: bool,
    now_ts: float | None = None,
) -> PlannedAction | None:
    if hub_queued:
        return None
    rem_end_h = resolve_remaining_end_hours(state, config, now_ts=now_ts)
    if rem_end_h is not None and rem_end_h <= 0.0:
        return None
    cost, offer_ok = _resolve_starbase_ship_offer(hub)
    hub_res = as_resources(hub.resources)
    need = max(1, first_sq - total)
    b9_lvl = max(0, coerce_int(hub.building_level(WEAPONS_FACTORY_ID), 0))
    b17_lvl = max(0, coerce_int(hub.building_level(17), 0))
    sp_raw = getattr(state, "speedup_factor", 1.0)
    speedup = (
        float(sp_raw) if isinstance(sp_raw, (int, float)) and not isinstance(sp_raw, bool) and sp_raw > 0.0 else 1.0
    )
    max_pack = clamp_ship_build_quantity(need, STARBASE_SHIP_ID, wf_level=b9_lvl, micro_level=b17_lvl, speedup=speedup)
    payable = _max_affordable_units(hub_res, cost)
    order_qty = min(max_pack, payable) if payable >= 1 else max_pack
    max_fit_end = max_ship_order_quantity_before_end(
        STARBASE_SHIP_ID,
        wf_level=b9_lvl,
        micro_level=b17_lvl,
        speedup=speedup,
        queued_hours=0.0,
        rem_end_hours=rem_end_h,
    )
    if max_fit_end is not None:
        if max_fit_end < 1:
            return None
        order_qty = min(order_qty, max_fit_end)
    total_cost = Resources(
        pig_iron=cost.pig_iron * order_qty,
        metal=cost.metal * order_qty,
        kryptonite=cost.kryptonite * order_qty,
        spice=cost.spice * order_qty,
    )
    missing = hub_res.missing(total_cost)
    allow_shipyard = bool(getattr(config, "allow_shipyard", True))
    allow_multi = bool(getattr(config, "allow_multi_planet", True))
    allow_hub = state.active_planet_id is None or int(hub.planet_id) == int(state.active_planet_id) or allow_multi
    can_exec = allow_shipyard and allow_hub and offer_ok and (not cost.is_zero()) and payable >= 1
    coords = str(hub.coords or "")
    reason = (
        f"{STARBASE_PROGRAM_PREFIX} Imperial starbase first squadron {total}/{first_sq} "
        f"(order {order_qty}) at hub [{coords}]"
    )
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
        target_level=order_qty,
        cost=cost,
        missing=missing,
        reason=reason,
        executable_now=can_exec,
    )


def _max_affordable_units(above: Resources, unit_cost: Resources) -> int:
    caps: list[int] = []
    for avail_v, cost_v in (
        (above.pig_iron, unit_cost.pig_iron),
        (above.metal, unit_cost.metal),
        (above.kryptonite, unit_cost.kryptonite),
        (above.spice, unit_cost.spice),
    ):
        if cost_v > 0:
            caps.append(max(0, avail_v) // cost_v)
    return min(caps) if caps else 0


def _build_planet_sink_action(
    state: _StateProto,
    planet: _PlanetProto,
    config: object | None,
    *,
    is_hub: bool,
    min_wf: int,
    existing_plan: Sequence[PlannedAction],
    reserved_cost: object | None,
    plan_result: Mapping[str, object] | None = None,
    now_ts: float | None = None,
) -> PlannedAction | None:
    if not cfg_bool(config, "starbase_sink_enabled", True):
        return None
    allow_shipyard = bool(getattr(config, "allow_shipyard", True))
    allow_multi = bool(getattr(config, "allow_multi_planet", True))
    allow_planet = state.active_planet_id is None or int(planet.planet_id) == int(state.active_planet_id) or allow_multi
    if not (allow_shipyard and allow_planet):
        return None
    cost, offer_ok = _resolve_starbase_ship_offer(planet)
    if cost.is_zero() or not offer_ok:
        return None
    reserve = compute_planet_reserved_cost(
        planet,
        existing_plan,
        extra_reserved=reserved_cost if is_hub else None,
        state=state,
        plan_result=plan_result,
        now_ts=now_ts,
        apply_hub_jit=is_hub,
    )
    res = as_resources(planet.resources)
    above = Resources(
        pig_iron=max(0, res.pig_iron - reserve.pig_iron),
        metal=max(0, res.metal - reserve.metal),
        kryptonite=max(0, res.kryptonite - reserve.kryptonite),
        spice=max(0, res.spice - reserve.spice),
    )
    payable = _max_affordable_units(above, cost)
    if payable < 1:
        return None
    order = compute_sink_batch_order(
        state,
        planet,
        config,
        payable=payable,
        min_wf=min_wf,
        existing_plan=existing_plan,
        now_ts=now_ts,
        flush_to_horizon=should_flush_starbases_to_horizon(state, planet, config, now_ts=now_ts),
    )
    if order is None:
        return None
    qty, _rate_hr, queued_h, after_h, horizon_h = order
    coords = str(planet.coords or "")
    if horizon_h > 0.0:
        where_s = "hub" if is_hub else f"colony [{coords}]"
        reason = (
            f"{STARBASE_SINK_PREFIX} {qty} × Imperial starbase at {where_s}, "
            f"queue {queued_h:.1f} h -> {after_h:.1f} h of {horizon_h:g} h horizon, stock pays {payable}"
        )
    else:
        scope = "hub" if is_hub else "colony"
        where = f"hub [{coords}]" if is_hub else f"[{coords}]"
        reason = (
            f"{STARBASE_PROGRAM_PREFIX} sink: {scope} stock "
            f"{_fmt_millions(above.metal)}/{_fmt_millions(above.kryptonite)}/{_fmt_millions(above.spice)} "
            f"above reserve at {where}"
        )
    return PlannedAction(
        priority="P2",
        kind="BUILD_SHIP",
        planet_id=int(planet.planet_id),
        planet_coords=coords,
        target_id=STARBASE_SHIP_ID,
        target_name="Imperial starbase",
        target_level=qty,
        cost=cost,
        missing=Resources(),
        reason=reason,
        executable_now=True,
    )


def _estimate_expected_starbases_at_end(
    state: _StateProto,
    config: object | None,
    *,
    docked: int,
    in_flight: int,
    min_wf: int,
    rem_end_h: float | None,
    now_ts: float | None,
    ai_planner_summary: Mapping[str, object] | None = None,
) -> tuple[str, float | None, int | None]:
    end_utc = extract_account_end_utc(config)
    if not end_utc or rem_end_h is None:
        return "", None, None
    hours_left = round(max(0.0, float(rem_end_h)), 2)
    if isinstance(ai_planner_summary, Mapping):
        ai_utc = str(ai_planner_summary.get("account_end_utc") or "").strip()
        raw_exp = ai_planner_summary.get("expected_starbases_at_end")
        if ai_utc == end_utc and isinstance(raw_exp, (int, float)) and not isinstance(raw_exp, bool):
            return end_utc, hours_left, max(docked + in_flight, int(raw_exp))
    if state is None:
        return end_utc, hours_left, 0
    q_done, cap_left = estimate_queued_starbases_before_end(state, rem_end_h=rem_end_h, min_wf=min_wf, ref_now=now_ts)
    from backend.planner._starbase_capacity import _FLOW_BLDGS, _MINE_BLDGS
    from backend.planner._starbase_prices import STARBASE_RECIPE
    from backend.planner.config_optimizer import building_level_flows, solar_cell_energy_per_unit, technology_multiplier

    res_map = state.researches or {}
    r1 = max(0, coerce_int(res_map.get("r1", 0), 0))
    r2 = max(0, coerce_int(res_map.get("r2", 0), 0))
    r2_mult = float(technology_multiplier("r2", r2))
    sp_raw = getattr(state, "speedup_factor", 1.0)
    speedup = (
        float(sp_raw) if isinstance(sp_raw, (int, float)) and not isinstance(sp_raw, bool) and sp_raw > 0.0 else 1.0
    )
    stock_p = stock_m = stock_k = stock_s = 0.0
    mined_pig_hr = b2_cap_hr = kry_hr = spice_hr = 0.0
    for p in state.planets or ():
        if str(getattr(p, "planet_type", "normal") or "normal").strip().lower() not in ("normal", ""):
            continue
        pr = as_resources(p.resources)
        stock_p += pr.pig_iron
        stock_m += pr.metal
        stock_k += pr.kryptonite
        stock_s += pr.spice
        lvls = getattr(p, "buildings", None) or {}
        temp = coerce_int(getattr(p, "temperature", 0), 0)
        solar = max(0, coerce_int((getattr(p, "ships", None) or {}).get("s9", 0), 0))
        totals = [0.0] * 8
        for bk in _FLOW_BLDGS:
            lvl = max(0, coerce_int(lvls.get(bk, 0), 0))
            if lvl <= 0:
                continue
            flows = building_level_flows(
                bk,
                lvl,
                {
                    "speedup_factor": speedup,
                    "planet_temperature_c": temp,
                    "r1_mining_tech": r1 if bk in _MINE_BLDGS else 0,
                    "r2_energy_tech": r2,
                },
            )
            for pos, fv in enumerate(flows):
                totals[pos] += float(fv)
        if solar > 0:
            totals[6] += float(solar) * float(solar_cell_energy_per_unit(temp)) * r2_mult
        pwr = min(1.0, totals[6] / totals[7]) if totals[7] > 0.0 else 1.0
        mined_pig_hr += totals[0] * pwr
        b2_cap_hr += totals[1] * pwr
        kry_hr += totals[2] * pwr
        spice_hr += totals[3] * pwr - totals[5]
    smelted_m = min(b2_cap_hr * rem_end_h, 0.5 * (stock_p + mined_pig_hr * rem_end_h))
    proj_m = max(0.0, stock_m + smelted_m)
    proj_k = max(0.0, stock_k + kry_hr * rem_end_h)
    proj_s = max(0.0, stock_s + spice_hr * rem_end_h)
    payable = min(
        int(proj_m // float(STARBASE_RECIPE[1])),
        int(proj_k // float(STARBASE_RECIPE[2])),
        int(proj_s // float(STARBASE_RECIPE[3])),
    )
    return end_utc, hours_left, max(docked + in_flight, docked + in_flight + q_done + min(cap_left, max(0, payable)))


def summarize_starbases(
    state: _StateProto | None,
    config: object | None = None,
    *,
    now_ts: float | None = None,
    ai_planner_summary: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Summarize starbase counts, hub `b9`, program `phase`, queue horizon, and optional end-date forecast."""
    horizon_h = round(cfg_starbase_horizon_hours(config), 2)
    end_utc = extract_account_end_utc(config)
    rem_end_h = resolve_remaining_end_hours(state, config, now_ts=now_ts)
    if state is None:
        return {
            "docked": 0,
            "in_flight": 0,
            "owned": 0,
            "queued": 0,
            "hub_planet_id": None,
            "hub_b9": 0,
            "phase": "waiting_research",
            "horizon_hours": round(min(horizon_h, rem_end_h) if rem_end_h is not None else horizon_h, 2),
            "queued_hours": 0.0,
            "shipyards": [],
            "account_end_utc": end_utc,
            "end_hours_left": round(rem_end_h, 2) if rem_end_h is not None else None,
            "expected_starbases_at_end": 0 if (end_utc and rem_end_h is not None) else None,
        }
    docked, in_flight, queued = starbase_counts(state, now_ts=now_ts)
    hub = select_hub_planet(state)
    hub_pid = int(hub.planet_id) if hub is not None else None
    hub_b9 = max(0, coerce_int(hub.building_level(WEAPONS_FACTORY_ID), 0)) if hub is not None else 0
    min_wf = cfg_int(config, "starbase_min_weapons_factory_level", _DEFAULT_MIN_WF, min_val=1)
    first_sq = cfg_int(config, "starbase_first_squadron", _DEFAULT_FIRST_SQUADRON, min_val=0)
    r15 = max(0, coerce_int((state.researches or {}).get(BLACK_HOLE_KEY, 0), 0))
    total = max(docked + in_flight + queued, starbases_ordered_in_ledger(state, now_ts=now_ts))

    if hub is not None and hub_b9 >= min_wf and r15 >= BLACK_HOLE_REQUIRED_LEVEL:
        phase = "sink" if total >= first_sq else "squadron"
    elif program_unlock_active(state, config) and hub is not None and hub_b9 < min_wf:
        phase = "factory"
    else:
        phase = "waiting_research"

    horizon_out, total_queued_h, shipyard_rows = summarize_shipyard_horizons(
        state,
        config,
        hub=hub,
        min_wf=min_wf,
        now_ts=now_ts,
    )
    res_end_utc, end_h_left, exp_end = _estimate_expected_starbases_at_end(
        state,
        config,
        docked=docked,
        in_flight=in_flight,
        min_wf=min_wf,
        rem_end_h=rem_end_h,
        now_ts=now_ts,
        ai_planner_summary=ai_planner_summary,
    )
    return {
        "docked": docked,
        "in_flight": in_flight,
        "owned": docked + in_flight,
        "queued": queued,
        "hub_planet_id": hub_pid,
        "hub_b9": hub_b9,
        "phase": phase,
        "horizon_hours": horizon_out,
        "queued_hours": total_queued_h,
        "shipyards": shipyard_rows,
        "account_end_utc": res_end_utc,
        "end_hours_left": end_h_left,
        "expected_starbases_at_end": exp_end,
    }


def _plan_capacity_step(
    state: _StateProto,
    config: object | None,
    existing_plan: Sequence[PlannedAction],
    *,
    now_ts: float | None = None,
) -> PlannedAction | None:
    choice = select_starbase_capacity_upgrade(state, config, existing_plan=existing_plan, now_ts=now_ts)
    if choice is None:
        return None
    target_planet = _find_planet(state, choice.planet_id)
    if target_planet is None:
        return None
    return _build_planet_step_action(
        state,
        target_planet,
        config,
        choice.target_building_id,
        choice.target_level,
        choice=choice,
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
    include_gather: bool = False,
    now_ts: float | None = None,
    station_cooldowns: Mapping[int, float] | None = None,
    plan_result: Mapping[str, object] | None = None,
) -> list[PlannedAction]:
    """Emit Imperial starbase program actions: factory/capacity P1, first squadron P1, multi-shipyard sink P2, gather."""
    if not program_unlock_active(state, config):
        return []
    rem_end_h = resolve_remaining_end_hours(state, config, now_ts=now_ts)
    if rem_end_h is not None and rem_end_h <= 0.0:
        return []
    hub = select_hub_planet(state)
    if hub is None:
        return []
    min_wf = cfg_int(config, "starbase_min_weapons_factory_level", _DEFAULT_MIN_WF, min_val=1)
    hub_b9 = max(0, coerce_int(hub.building_level(WEAPONS_FACTORY_ID), 0))
    out: list[PlannedAction] = []

    if hub_b9 < min_wf:
        if include_factory:
            f_act = _build_planet_step_action(state, hub, config, WEAPONS_FACTORY_ID, min_wf)
            if f_act is not None:
                return [f_act]
            if (cap_act := _plan_capacity_step(state, config, existing_plan, now_ts=now_ts)) is not None:
                return [cap_act]
        return out

    if include_factory and (cap_act := _plan_capacity_step(state, config, existing_plan, now_ts=now_ts)) is not None:
        out.append(cap_act)

    r15 = max(0, coerce_int((state.researches or {}).get(BLACK_HOLE_KEY, 0), 0))
    if r15 < BLACK_HOLE_REQUIRED_LEVEL:
        return out

    docked, in_flight, queued = starbase_counts(state, now_ts=now_ts)
    total = max(docked + in_flight + queued, starbases_ordered_in_ledger(state, now_ts=now_ts))
    first_sq = cfg_int(config, "starbase_first_squadron", _DEFAULT_FIRST_SQUADRON, min_val=0)
    if total < first_sq:
        if include_squadron:
            sq_act = _build_squadron_action(
                state,
                hub,
                config,
                total=total,
                first_sq=first_sq,
                hub_queued=planet_has_queued_shipyard(state, hub, now_ts=now_ts),
                now_ts=now_ts,
            )
            if sq_act is not None:
                out.append(sq_act)
    elif include_sink:
        hub_pid = int(hub.planet_id)
        sink_context = [*existing_plan, *out]
        for p in eligible_sink_shipyard_planets(state, hub, config, min_wf, now_ts=now_ts):
            sink_act = _build_planet_sink_action(
                state,
                p,
                config,
                is_hub=int(p.planet_id) == hub_pid,
                min_wf=min_wf,
                existing_plan=sink_context,
                reserved_cost=reserved_cost,
                plan_result=plan_result,
                now_ts=now_ts,
            )
            if sink_act is not None:
                out.append(sink_act)

    if include_gather:
        out.extend(
            plan_starbase_gather_actions(
                state,
                config,
                existing_plan=[*existing_plan, *out],
                now_ts=now_ts,
                station_cooldowns=station_cooldowns,
            )
        )
    return out


__all__ = [
    "BLACK_HOLE_KEY",
    "BLACK_HOLE_REQUIRED_LEVEL",
    "STARBASE_CAPACITY_PREFIX",
    "STARBASE_PROGRAM_PREFIX",
    "STARBASE_SHIP_ID",
    "STARBASE_SHIP_KEY",
    "STARBASE_SHIP_SLUG",
    "STARBASE_SINK_PREFIX",
    "STARBASE_STOCK_BACKLOG_DAYS",
    "StarbaseCapacityChoice",
    "StarbaseCapacitySnapshot",
    "WEAPONS_FACTORY_ID",
    "b17_energy_tech_target",
    "capacity_unlock_in_reach",
    "compute_hub_reserved_cost",
    "compute_planet_reserved_cost",
    "count_docked_starbases",
    "count_in_flight_starbases",
    "count_planet_queued_starbases",
    "count_queued_starbases",
    "evaluate_starbase_capacity",
    "plan_starbase_gather_actions",
    "plan_starbase_program_actions",
    "program_unlock_active",
    "select_hub_planet",
    "select_starbase_capacity_upgrade",
    "starbase_counts",
    "starbase_shipyard_rate_per_day",
    "summarize_starbase_shipyards",
    "summarize_starbases",
]
