"""Pending manual-queue step resolution and queue-window filtering for hub pad reserves (`pad-reserve`)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import heapq
import time

from backend.combat._points_helpers import safe_speedup_factor
from backend.core import catalog
from backend.core._inflight import parse_ship_counts_text
from backend.core.coercion import coerce_finite_float, coerce_int, coerce_optional_int
from backend.core.config import StrategyConfig
from backend.core.coords import normalize_coords
from backend.core.model import (
    GameState,
    PlanetState,
    PlannedAction,
    QueueJob,
    Resources,
    is_building_allowed_on_planet_type,
    is_in_flight_fleet_job,
    normalize_planet_type,
)
from backend.core.save_cargo import parse_save_rt_note
from backend.core.standing_save import STARBASE_SAVE_DEFAULT_RT_HOURS, is_standing_save_reason
from backend.core.transport_hulls import transport_hulls_available
from backend.planner._eta_helpers import research_level_stats

_PRIO_RANK: dict[str, int] = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}


def _res_from_cost_dict(raw: object) -> Resources:
    if not isinstance(raw, Mapping):
        return Resources()
    return Resources(
        pig_iron=max(0, coerce_int(raw.get("pig_iron", 0), 0)),
        metal=max(0, coerce_int(raw.get("metal", 0), 0)),
        kryptonite=max(0, coerce_int(raw.get("kryptonite", 0), 0)),
        spice=max(0, coerce_int(raw.get("spice", 0), 0)),
    )


def _resolve_now_ts(state: GameState) -> float:
    ts = coerce_finite_float(getattr(state, "timestamp", 0.0), 0.0)
    return ts if ts > 0.0 else time.time()


def _job_matches_hub(state: GameState, hub: PlanetState, job: QueueJob, now_ts: float) -> bool:
    fin_ts = coerce_finite_float(getattr(job, "finish_ts", 0.0), 0.0)
    if fin_ts > 0.0 and now_ts > 0.0 and fin_ts <= now_ts:
        return False
    origin = normalize_coords(getattr(job, "origin_coords", ""))
    if origin:
        hub_coords = normalize_coords(hub.coords)
        return bool(hub_coords and origin == hub_coords)
    active = state.active_planet() or (state.planets[0] if state.planets else None)
    return active is not None and coerce_int(active.planet_id, 0) == coerce_int(hub.planet_id, 0)


def _initial_build_slots(state: GameState, hub: PlanetState, now_ts: float) -> tuple[int, list[float]]:
    has_cmd = coerce_int((state.specs or {}).get("construction_commander", 0), 0) > 0
    b_cap = 1 if normalize_planet_type(hub) == "asteroid" else (6 if has_cmd else 5)
    slots: list[float] = []
    for job in state.active_queues or ():
        if getattr(job, "category", "") != "building" or not _job_matches_hub(state, hub, job, now_ts):
            continue
        rem_s = coerce_optional_int(getattr(job, "remaining_seconds", None), None)
        if rem_s is None and (fin_ts := coerce_finite_float(getattr(job, "finish_ts", 0.0), 0.0)) > 0.0:
            rem_s = max(0, int(round(fin_ts - now_ts)))
        slots.append(float(max(0, rem_s or 0)))
    heapq.heapify(slots)
    return b_cap, slots


def _initial_research_busy(state: GameState, now_ts: float) -> float:
    busy = 0.0
    for job in state.active_queues or ():
        if getattr(job, "category", "") != "research":
            continue
        fin_ts = coerce_finite_float(getattr(job, "finish_ts", 0.0), 0.0)
        if fin_ts > 0.0 and now_ts > 0.0 and fin_ts <= now_ts:
            continue
        rem_s = coerce_optional_int(getattr(job, "remaining_seconds", None), None)
        if rem_s is None and fin_ts > 0.0:
            rem_s = max(0, int(round(fin_ts - now_ts)))
        busy = max(busy, float(max(0, rem_s or 0)))
    return busy


def _claim_slot_wait(slots: list[float], cap: int, dur_s: float) -> float:
    if cap <= 0:
        return 0.0
    if len(slots) < cap:
        heapq.heappush(slots, max(0.0, dur_s))
        return 0.0
    earliest = heapq.heappop(slots)
    heapq.heappush(slots, earliest + max(0.0, dur_s))
    return max(0.0, earliest)


def _step_building_duration_s(state: GameState, hub: PlanetState, bid: int, step_lvl: int) -> float:
    base_s = coerce_finite_float(catalog.building_level_stats(bid, step_lvl).get("base_time_s", 0.0), 0.0)
    dev_lvl = max(0, hub.building_level(7))
    micro_lvl = max(0, hub.building_level(17))
    speedup = safe_speedup_factor(getattr(state, "speedup_factor", 1.0))
    div = max(1.0, float(dev_lvl + 1) * float(2 ** min(micro_lvl, 60)) * speedup)
    return max(0.0, base_s / div)


def _step_research_duration_s(
    state: GameState,
    hub: PlanetState,
    r_info: Mapping[str, object],
    step_lvl: int,
) -> float:
    base_s = coerce_finite_float(research_level_stats(r_info, step_lvl).get("base_time_s", 0.0), 0.0)
    speedup = safe_speedup_factor(getattr(state, "speedup_factor", 1.0))
    return max(0.0, catalog.research_seconds(base_s, max(1, hub.building_level(8)), speedup))


def _resolve_item_planet_id(
    state: GameState,
    item: Mapping[str, object],
    planets_by_id: Mapping[int, PlanetState],
    planets_by_coords: Mapping[str, PlanetState],
    active_pid: int,
) -> int:
    pid_req = coerce_int(item.get("planet_id"), 0)
    if pid_req in planets_by_id:
        return pid_req
    pcoords = normalize_coords(item.get("planet_coords"))
    if pcoords and pcoords in planets_by_coords:
        return int(planets_by_coords[pcoords].planet_id)
    return active_pid


def _manual_build_cost_and_dur(
    state: GameState,
    hub: PlanetState,
    item: Mapping[str, object],
    sim_b_lvl: dict[int, int],
) -> tuple[Resources, float]:
    bid = coerce_int(item.get("target_id"), 0)
    if bid <= 0 or not catalog.resolve_unit("buildings", bid):
        return Resources(), 0.0
    cur_lvl = hub.building_level(bid)
    goal_lvl = coerce_optional_int(item.get("target_level"), None)
    if goal_lvl is not None and goal_lvl > 0 and cur_lvl >= goal_lvl:
        return Resources(), 0.0
    b_offers = {o.building_id: o for o in (hub.building_offers or ())}
    offer = b_offers.get(bid)
    offer_tgt = coerce_optional_int(offer.target_level, None) if offer is not None else None
    if goal_lvl is not None and offer_tgt is not None and offer_tgt > goal_lvl:
        return Resources(), 0.0
    if catalog.missing_prerequisites("buildings", bid, buildings=hub.buildings, researches=state.researches or {}):
        return Resources(), 0.0
    has_b8 = 8 in b_offers
    if not is_building_allowed_on_planet_type(hub, bid, has_b8_offer=has_b8):
        return Resources(), 0.0
    base_eff = max(cur_lvl, (offer_tgt - 1) if (offer_tgt is not None and offer_tgt > cur_lvl) else cur_lvl)
    eff_cur = max(base_eff, sim_b_lvl.get(bid, base_eff))
    if goal_lvl is not None and goal_lvl > 0 and eff_cur >= goal_lvl:
        return Resources(), 0.0
    step_lvl = eff_cur + 1
    sim_b_lvl[bid] = step_lvl
    if offer is not None and offer_tgt == step_lvl and not offer.cost.is_zero():
        cost = offer.cost
    else:
        cost = _res_from_cost_dict(catalog.building_cost(bid, step_lvl))
    return cost, _step_building_duration_s(state, hub, bid, step_lvl)


def _manual_research_cost_and_dur(
    state: GameState,
    hub: PlanetState,
    item: Mapping[str, object],
    sim_r_lvl: dict[int, int],
) -> tuple[Resources, float]:
    rid = coerce_int(item.get("target_id"), 0)
    rkey = f"r{rid}"
    r_info = catalog.resolve_unit("research", rkey) if rid > 0 else None
    if rid <= 0 or not r_info or hub.building_level(8) < 1:
        return Resources(), 0.0
    cur_lvl = max(0, coerce_int((state.researches or {}).get(rkey, 0), 0))
    goal_lvl = coerce_optional_int(item.get("target_level"), None)
    if goal_lvl is not None and goal_lvl > 0 and cur_lvl >= goal_lvl:
        return Resources(), 0.0
    if catalog.missing_prerequisites("research", rkey, buildings=hub.buildings, researches=state.researches or {}):
        return Resources(), 0.0
    eff_cur = max(cur_lvl, sim_r_lvl.get(rid, cur_lvl))
    if goal_lvl is not None and goal_lvl > 0 and eff_cur >= goal_lvl:
        return Resources(), 0.0
    step_lvl = eff_cur + 1
    sim_r_lvl[rid] = step_lvl
    r_off = next((o for o in (state.research_offers or ()) if o.research_key == rkey), None)
    if (
        r_off is not None
        and not bool(r_off.active)
        and coerce_optional_int(r_off.target_level, None) == step_lvl
        and not r_off.cost.is_zero()
    ):
        cost = r_off.cost
    else:
        cost = _res_from_cost_dict(research_level_stats(r_info, step_lvl).get("cost"))
    return cost, _step_research_duration_s(state, hub, r_info, step_lvl)


def _manual_ship_cost(state: GameState, hub: PlanetState, cfg: StrategyConfig, item: Mapping[str, object]) -> Resources:
    sid = coerce_int(item.get("target_id"), 0)
    slug = catalog.SHIP_SLUG_BY_KEY.get(f"s{sid}", f"s{sid}")
    s_info = (
        catalog.resolve_unit("ships", slug)
        or catalog.resolve_unit("ships", f"s{sid}")
        or catalog.resolve_unit("ships", sid)
        if sid > 0
        else None
    )
    if sid <= 0 or not s_info or hub.building_level(9) < 1:
        return Resources()
    if sid == 9 and bool(getattr(cfg, "forbid_planetary_solar", False)) and normalize_planet_type(hub) != "asteroid":
        return Resources()
    raw_slug = s_info.get("slug")
    ship_slug = raw_slug if isinstance(raw_slug, str) and raw_slug else f"s{sid}"
    if catalog.missing_prerequisites("ships", ship_slug, buildings=hub.buildings, researches=state.researches or {}):
        return Resources()
    qty = max(1, coerce_int(item.get("target_level"), 1))
    s_off = next((o for o in (hub.ship_offers or ()) if o.unit_id == sid), None)
    unit = s_off.cost if s_off is not None else _res_from_cost_dict(s_info.get("base_cost"))
    return Resources(unit.pig_iron * qty, unit.metal * qty, unit.kryptonite * qty, unit.spice * qty)


def _manual_transport_cost(
    hub: PlanetState,
    item: Mapping[str, object],
    planets_by_coords: Mapping[str, PlanetState],
) -> Resources:
    tc = normalize_coords(item.get("target_coords") or item.get("target_name"))
    dest = planets_by_coords.get(tc) if tc else None
    if dest is None or dest.planet_id == hub.planet_id or not transport_hulls_available(hub.ships or {}):
        return Resources()
    return _res_from_cost_dict(item.get("resources"))


def _collect_manual_queue_costs(
    state: GameState,
    hub: PlanetState,
    cfg: StrategyConfig,
    manual_queue: Sequence[Mapping[str, object]],
    *,
    b_cap: int,
    b_slots: list[float],
    r_busy: float,
    flight_s: float,
) -> list[Resources]:
    planets_by_id = {int(p.planet_id): p for p in state.planets}
    planets_by_coords = {c: p for p in state.planets if (c := normalize_coords(p.coords))}
    active = state.active_planet() or state.planets[0]
    sorted_items = sorted(
        (m for m in manual_queue if isinstance(m, Mapping) and str(m.get("status", "pending")).lower() == "pending"),
        key=lambda m: (
            _PRIO_RANK.get(str(m.get("priority") or "P1").strip().upper(), 1),
            coerce_int(m.get("sort_rank"), 1000),
            coerce_int(m.get("id"), 0),
        ),
    )
    costs: list[Resources] = []
    sim_b: dict[int, int] = {}
    sim_r: dict[int, int] = {}
    saw_next = False
    for item in sorted_items:
        if coerce_int(item.get("id"), 0) <= 0:
            continue
        prio = str(item.get("priority") or "P1").strip().upper()
        if prio not in ("P0", "P1"):
            continue
        if _resolve_item_planet_id(state, item, planets_by_id, planets_by_coords, active.planet_id) != hub.planet_id:
            continue
        kind = str(item.get("kind") or "").strip().upper()
        start_wait = 0.0
        cost = Resources()
        if kind == "BUILD":
            cost, dur = _manual_build_cost_and_dur(state, hub, item, sim_b)
            if not cost.is_zero():
                start_wait = _claim_slot_wait(b_slots, b_cap, dur)
        elif kind == "RESEARCH":
            cost, dur = _manual_research_cost_and_dur(state, hub, item, sim_r)
            if not cost.is_zero():
                start_wait = r_busy
                r_busy += dur
        elif kind == "BUILD_SHIP":
            cost = _manual_ship_cost(state, hub, cfg, item)
        elif kind == "TRANSPORT":
            cost = _manual_transport_cost(hub, item, planets_by_coords)
        if cost.is_zero():
            continue
        if not saw_next or start_wait <= flight_s:
            costs.append(cost)
            saw_next = True
    return costs


def _collect_planned_action_costs(
    state: GameState,
    hub: PlanetState,
    actions: Sequence[PlannedAction],
    *,
    b_cap: int,
    b_slots: list[float],
    r_busy: float,
    flight_s: float,
) -> list[Resources]:
    mq_acts = sorted(
        (
            a
            for a in actions
            if a.manual_queue_id is not None
            and coerce_int(a.planet_id, 0) == hub.planet_id
            and str(a.priority or "").strip().upper() in ("P0", "P1")
        ),
        key=lambda a: (
            _PRIO_RANK.get(str(a.priority or "P1").strip().upper(), 1),
            coerce_int(a.manual_sort_rank, 1000),
            coerce_int(a.manual_queue_id, 0),
        ),
    )
    act_costs: list[Resources] = []
    sim_b_a: dict[int, int] = {}
    sim_r_a: dict[int, int] = {}
    saw_next_a = False
    b_offers = {o.building_id: o for o in (hub.building_offers or ())}
    for act in mq_acts:
        if act.cost is None or act.cost.is_zero():
            continue
        kind = str(act.kind or "").strip().upper()
        cost = act.cost
        opt_wait: float | None = (
            max(0.0, coerce_finite_float(act.wait_seconds, 0.0)) if act.wait_seconds is not None else None
        )
        if kind == "BUILD" and act.target_id is not None:
            bid = coerce_int(act.target_id, 0)
            offer = b_offers.get(bid)
            offer_tgt = coerce_optional_int(offer.target_level, None) if offer is not None else None
            base_eff = max(
                hub.building_level(bid),
                (offer_tgt - 1)
                if (offer_tgt is not None and offer_tgt > hub.building_level(bid))
                else hub.building_level(bid),
            )
            eff_cur = max(base_eff, sim_b_a.get(bid, base_eff))
            step_lvl = eff_cur + 1
            sim_b_a[bid] = step_lvl
            if (
                step_lvl > base_eff + 1
                and (cat_cost := _res_from_cost_dict(catalog.building_cost(bid, step_lvl)))
                and not cat_cost.is_zero()
            ):
                cost = cat_cost
            slot_wait = _claim_slot_wait(b_slots, b_cap, _step_building_duration_s(state, hub, bid, step_lvl))
            opt_wait = max(slot_wait, opt_wait or 0.0)
        elif kind == "RESEARCH" and act.target_id is not None:
            rid = coerce_int(act.target_id, 0)
            rkey = f"r{rid}"
            cur_r = max(0, coerce_int((state.researches or {}).get(rkey, 0), 0))
            eff_r = max(cur_r, sim_r_a.get(rid, cur_r))
            step_lvl = eff_r + 1
            sim_r_a[rid] = step_lvl
            r_info = catalog.resolve_unit("research", rkey) or {}
            if step_lvl > cur_r + 1 and isinstance(r_info, Mapping):
                cat_r = _res_from_cost_dict(research_level_stats(r_info, step_lvl).get("cost"))
                if not cat_r.is_zero():
                    cost = cat_r
            dur = _step_research_duration_s(state, hub, r_info, step_lvl)
            opt_wait = max(r_busy, opt_wait or 0.0)
            r_busy += dur
        elif kind == "BUILD_SHIP":
            qty = max(1, coerce_int(act.target_level, 1))
            cost = Resources(cost.pig_iron * qty, cost.metal * qty, cost.kryptonite * qty, cost.spice * qty)
        if not saw_next_a or opt_wait is None or opt_wait <= flight_s:
            act_costs.append(cost)
            saw_next_a = True
    return act_costs


def compute_manual_queue_pad_reserve_costs(
    state: GameState,
    hub_id: int,
    cfg: StrategyConfig,
    *,
    manual_queue: Sequence[Mapping[str, object]] = (),
    actions: Sequence[PlannedAction] = (),
    flight_seconds: float,
) -> list[Resources]:
    """Return P0/P1 pending manual-queue reserve costs on ``hub_id``.

    Policy (`#935`): the next pending P0/P1 cost-bearing item on the hub is reserved in full
    regardless of queue delay; subsequent items behind it are reserved in full when their queue
    slot opens before ``flight_seconds`` returns (simulating cumulative building/research steps).
    """
    hub = next((p for p in (state.planets or ()) if coerce_int(p.planet_id, 0) == hub_id), None)
    if hub is None:
        return []
    now_ts = _resolve_now_ts(state)
    b_cap, b_slots = _initial_build_slots(state, hub, now_ts)
    r_busy = _initial_research_busy(state, now_ts)
    flight_s = max(0.0, coerce_finite_float(flight_seconds, 0.0))
    if manual_queue:
        return _collect_manual_queue_costs(
            state, hub, cfg, manual_queue, b_cap=b_cap, b_slots=b_slots, r_busy=r_busy, flight_s=flight_s
        )
    return _collect_planned_action_costs(
        state, hub, actions, b_cap=b_cap, b_slots=b_slots, r_busy=r_busy, flight_s=flight_s
    )


def has_active_hub_standing_save_state(
    state: GameState,
    hub: PlanetState,
    actions: Sequence[PlannedAction],
    cfg: StrategyConfig,
) -> tuple[bool, float]:
    """Return ``(active, flight_seconds)`` for whether hub standing save applies or is currently in flight."""
    default_rt_h = coerce_finite_float(
        getattr(cfg, "starbase_save_round_trip_hours", STARBASE_SAVE_DEFAULT_RT_HOURS),
        STARBASE_SAVE_DEFAULT_RT_HOURS,
    )
    default_rt_s = max(3600.0, min(48.0 * 3600.0, default_rt_h * 3600.0))

    for act in actions:
        if (
            act.kind == "ESCAPE_FLIGHT"
            and coerce_int(act.planet_id, 0) == int(hub.planet_id)
            and is_standing_save_reason(act.reason)
        ):
            rt_s = parse_save_rt_note(act.reason)
            return True, (rt_s if rt_s is not None and rt_s > 0.0 else default_rt_s)
    if not bool(getattr(cfg, "starbase_standing_save_enabled", True)):
        return False, default_rt_s
    docked_s16 = max(0, coerce_int((hub.ships or {}).get("s16", 0), 0))
    if docked_s16 > 0:
        return True, default_rt_s
    now_ts = _resolve_now_ts(state)
    for job in state.active_queues or ():
        if not is_in_flight_fleet_job(job) or not _job_matches_hub(state, hub, job, now_ts):
            continue
        if parse_ship_counts_text(str(getattr(job, "detail", "") or "")).get("s16", 0) > 0:
            return True, default_rt_s
    return False, default_rt_s


__all__ = [
    "compute_manual_queue_pad_reserve_costs",
    "has_active_hub_standing_save_state",
]
