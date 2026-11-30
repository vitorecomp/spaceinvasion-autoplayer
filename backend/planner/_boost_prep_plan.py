"""Planner-side Phase 2 (1.5x-ROI warehouses) and Phase 4 (Blast furnace 100% lock) for `boost-prep`."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
import math

from backend.core import catalog
from backend.core.boost_prep import (
    BOOST_PREP_REASON_PREFIX,
    BoostPrepWarehouseNeed,
    compute_boost_prep_warehouse_needs,
    extract_economy_stacking_state,
    resolve_boost_prep_phase,
)
from backend.core.coercion import coerce_int, coerce_optional_int
from backend.core.config import StrategyConfig
from backend.core.coords import normalize_coords
from backend.core.economy_focus import uses_demand_driven_furnaces
from backend.core.model import (
    BuildingOffer,
    GameState,
    PlanetState,
    PlannedAction,
    Resources,
    normalize_planet_type,
)
from backend.planner._starbase_counts import select_hub_planet


def is_boost_prep_action(act: PlannedAction) -> bool:
    """Return True when `act` was emitted by the `boost-prep` planner."""
    return str(getattr(act, "reason", "") or "").startswith(BOOST_PREP_REASON_PREFIX)


def _subtract_resources(have: Resources, reserve: Resources) -> Resources:
    return Resources(
        pig_iron=max(0, coerce_int(have.pig_iron, 0) - coerce_int(reserve.pig_iron, 0)),
        metal=max(0, coerce_int(have.metal, 0) - coerce_int(reserve.metal, 0)),
        kryptonite=max(0, coerce_int(have.kryptonite, 0) - coerce_int(reserve.kryptonite, 0)),
        spice=max(0, coerce_int(have.spice, 0) - coerce_int(reserve.spice, 0)),
    )


def _add_scaled_cost(acc: list[int], cost: Resources, mult: int = 1) -> None:
    m = max(1, mult)
    acc[0] += max(0, coerce_int(cost.pig_iron, 0)) * m
    acc[1] += max(0, coerce_int(cost.metal, 0)) * m
    acc[2] += max(0, coerce_int(cost.kryptonite, 0)) * m
    acc[3] += max(0, coerce_int(cost.spice, 0)) * m


def _reserved_resources_for_planet(
    existing_plan: Sequence[PlannedAction],
    pid: int,
    *,
    is_hub: bool,
) -> Resources:
    """Sum higher-priority stock reservations on `pid` (`lab-jit` b8 + `RESEARCH` + `s16` on Hub; P0/P1 on all)."""
    acc = [0, 0, 0, 0]
    for act in existing_plan:
        if int(act.planet_id) != pid or is_boost_prep_action(act):
            continue
        if act.kind in ("BUILD", "WAIT_RESOURCES"):
            if act.target_id == 8 or act.priority in ("P0", "P1"):
                _add_scaled_cost(acc, act.cost)
        elif act.kind == "RESEARCH":
            if is_hub or act.priority in ("P0", "P1"):
                _add_scaled_cost(acc, act.cost)
        elif act.kind == "BUILD_SHIP" and (act.target_id == 16 or act.priority in ("P0", "P1")):
            _add_scaled_cost(acc, act.cost, max(1, coerce_int(act.target_level, 1)))
    return Resources(pig_iron=acc[0], metal=acc[1], kryptonite=acc[2], spice=acc[3])


def _count_building_queues_by_pid(state: GameState) -> dict[int, int]:
    counts: dict[int, int] = {}
    coords_to_pid = {normalize_coords(str(p.coords or "")): int(p.planet_id) for p in (state.planets or ()) if p.coords}
    for job in state.active_queues or ():
        if str(getattr(job, "category", "") or "").strip().lower() != "building":
            continue
        j_pid = coerce_int(getattr(job, "planet_id", 0), 0)
        if j_pid <= 0:
            j_coords = normalize_coords(
                str(getattr(job, "origin_coords", "") or getattr(job, "planet_coords", "") or "")
            )
            if j_coords:
                j_pid = coords_to_pid.get(j_coords, 0)
            elif state.active_planet_id is not None:
                j_pid = int(state.active_planet_id)
        if j_pid > 0:
            counts[j_pid] = counts.get(j_pid, 0) + 1
    return counts


def _build_warehouse_action(
    state: GameState,
    planet: PlanetState,
    need: BoostPrepWarehouseNeed,
    *,
    avail: Resources,
    is_hub: bool,
    target_utc: str,
    offers_by_id: Mapping[int, BuildingOffer],
    queue_full: bool,
    allow_multi_planet: bool,
    allow_build: bool,
) -> tuple[PlannedAction, bool]:
    is_remote = state.active_planet_id is not None and int(planet.planet_id) != int(state.active_planet_id)
    allow_planet = (not is_remote) or allow_multi_planet
    offer = offers_by_id.get(need.warehouse_id)
    wiki_cost = Resources(pig_iron=need.cost_pig_iron, metal=need.cost_metal)
    if offer is not None and coerce_optional_int(offer.target_level, need.target_level) == need.target_level:
        cost = offer.cost if not offer.cost.is_zero() else wiki_cost
        stale_ok = (not offer.can_build) and ("resource" in str(offer.status_text or "").lower()) and not cost.is_zero()
        can_exec = (
            allow_build
            and allow_planet
            and (not queue_full)
            and (bool(offer.can_build) or stale_ok)
            and avail.can_afford(cost)
        )
        href = (str(offer.build_href) or None) if (can_exec and offer.can_build and offer.build_href) else None
    else:
        cost = wiki_cost
        can_live_verify = (
            is_remote
            or (not offers_by_id)
            or (offer is not None and coerce_int(offer.target_level, 0) < need.target_level)
        )
        can_exec = (
            allow_build
            and allow_planet
            and (not queue_full)
            and can_live_verify
            and (not cost.is_zero())
            and avail.can_afford(cost)
        )
        href = None
    reason = (
        f"{BOOST_PREP_REASON_PREFIX} {need.warehouse_name} L{need.target_level} "
        f"(24h ROI {need.one_day_roi:.2f}x, cap {catalog.fmt_compact_int(need.current_cap)} -> "
        f"{catalog.fmt_compact_int(need.target_cap)}, before {target_utc})"
    )
    if not allow_build:
        reason += " (allow_build=false in Config)"
    elif not allow_planet:
        reason += " (multi-planet disabled)"
    elif queue_full:
        reason += " (build queue full)"
    elif is_hub and not avail.can_afford(cost) and planet.resources.can_afford(cost):
        reason += " (waiting for Hub lab-jit/Starbase reserve)"
    priority = "P3" if is_hub else ("P1" if can_exec else "P2")
    return (
        PlannedAction(
            priority=priority,
            kind="BUILD" if can_exec else "WAIT_RESOURCES",
            planet_id=int(planet.planet_id),
            planet_coords=str(planet.coords or ""),
            target_id=need.warehouse_id,
            target_name=need.warehouse_name,
            target_level=need.target_level,
            cost=cost,
            missing=avail.missing(cost),
            reason=reason,
            executable_now=can_exec,
            action_href=href,
        ),
        can_exec,
    )


def plan_boost_prep_warehouse_actions(
    state: GameState,
    cfg: StrategyConfig,
    *,
    existing_plan: Sequence[PlannedAction] = (),
    in_flight_buildings: Mapping[int, Mapping[str, int]] | None = None,
    planet_queue_counts: Mapping[int, int] | None = None,
    max_build_slots: int = 1,
    exclude_planet_ids: Collection[int] = (),
    now_ts: float | None = None,
) -> list[PlannedAction]:
    """Emit Phase 2 (T-24h..T-4h) dynamic 1.5x-ROI warehouse actions honoring Hub reserves and colony self-funding."""
    if not str(getattr(cfg, "boost_day_start_utc", "") or "").strip():
        return []
    phase = resolve_boost_prep_phase(cfg, extract_economy_stacking_state(state), now_ts=now_ts)
    if not phase.warehouses_active:
        return []
    needs = compute_boost_prep_warehouse_needs(
        state,
        cfg,
        prep_mode=phase.prep_mode,
        target_ts=phase.target_ts,
        in_flight_buildings=in_flight_buildings,
        now_ts=now_ts,
        include_all_levels=False,
    )
    if not needs:
        return []

    hub = select_hub_planet(state)
    hub_pid = int(hub.planet_id) if hub is not None else None
    planets_by_id = {int(p.planet_id): p for p in (state.planets or ())}
    existing_wh = {
        (int(a.planet_id), int(a.target_id))
        for a in existing_plan
        if a.kind in ("BUILD", "WAIT_RESOURCES") and a.target_id in (11, 12, 13, 14)
    }
    excluded = frozenset(int(p) for p in exclude_planet_ids)
    q_counts = planet_queue_counts if planet_queue_counts is not None else _count_building_queues_by_pid(state)
    allow_multi = bool(getattr(cfg, "allow_multi_planet", True))
    allow_build = bool(getattr(cfg, "allow_build", True))
    slots = max(1, int(max_build_slots))
    avail_by_pid: dict[int, Resources] = {}
    out: list[PlannedAction] = []

    for need in needs:
        pid = need.planet_id
        if not need.fits_before_start or not need.free_fields_ok or pid in excluded:
            continue
        if (pid, need.warehouse_id) in existing_wh:
            continue
        if not allow_multi and state.active_planet_id is not None and pid != int(state.active_planet_id):
            continue
        planet = planets_by_id.get(pid)
        if planet is None:
            continue
        has_hub_order = any(
            int(a.planet_id) == pid
            and (
                (a.kind in ("BUILD", "WAIT_RESOURCES") and a.target_id == 8)
                or (a.kind == "BUILD_SHIP" and a.target_id == 16)
            )
            for a in existing_plan
        )
        is_hub = (hub_pid is not None and pid == hub_pid) or has_hub_order
        if pid not in avail_by_pid:
            resv = _reserved_resources_for_planet(existing_plan, pid, is_hub=is_hub)
            avail_by_pid[pid] = _subtract_resources(planet.resources, resv)
        offers = {int(o.building_id): o for o in (planet.building_offers or ()) if o.building_id is not None}
        q_full = coerce_int(q_counts.get(pid, 0), 0) >= slots
        act, executed = _build_warehouse_action(
            state,
            planet,
            need,
            avail=avail_by_pid[pid],
            is_hub=is_hub,
            target_utc=phase.target_utc,
            offers_by_id=offers,
            queue_full=q_full,
            allow_multi_planet=allow_multi,
            allow_build=allow_build,
        )
        if executed:
            avail_by_pid[pid] = _subtract_resources(avail_by_pid[pid], act.cost)
        existing_wh.add((pid, need.warehouse_id))
        out.append(act)
    return out


def merge_boost_prep_warehouse_actions(
    state: GameState,
    cfg: StrategyConfig,
    actions: list[PlannedAction],
    *,
    in_flight_buildings: Mapping[int, Mapping[str, int]] | None = None,
    planet_queue_counts: Mapping[int, int] | None = None,
    max_build_slots: int = 1,
    exclude_planet_ids: Collection[int] = (),
    now_ts: float | None = None,
) -> list[PlannedAction]:
    """Insert ready colony `boost-prep` warehouses after P0/P1 guards and append Hub/waiting ones after existing steps."""
    bp_acts = plan_boost_prep_warehouse_actions(
        state,
        cfg,
        existing_plan=actions,
        in_flight_buildings=in_flight_buildings,
        planet_queue_counts=planet_queue_counts,
        max_build_slots=max_build_slots,
        exclude_planet_ids=exclude_planet_ids,
        now_ts=now_ts,
    )
    if not bp_acts:
        return actions
    ready_col = [a for a in bp_acts if a.priority == "P1"]
    deferred = [a for a in bp_acts if a.priority != "P1"]
    merged = list(actions)
    if ready_col:
        idx = next((i for i, a in enumerate(merged) if a.priority not in ("P0", "P1")), len(merged))
        merged[idx:idx] = ready_col
    merged.extend(deferred)
    return merged


def plan_boost_prep_furnace_lock(
    state: GameState,
    planet: PlanetState,
    cfg: StrategyConfig,
    *,
    cur_b2_pct: int,
    b2_lvl: int,
    e_prod: int,
    e_used: int,
    metal_is_full: bool,
    now_ts: float | None = None,
) -> tuple[bool, PlannedAction | None]:
    """Return `(lock_engaged, action)` for Phase 4 (`T-30m..T+24h`) or live surprise multi-production."""
    if uses_demand_driven_furnaces(cfg) or b2_lvl <= 0 or normalize_planet_type(planet) != "normal":
        return False, None
    stacking_state = extract_economy_stacking_state(state)
    if not str(getattr(cfg, "boost_day_start_utc", "") or "").strip() and not stacking_state:
        return False, None
    phase = resolve_boost_prep_phase(cfg, stacking_state, now_ts=now_ts)
    if not phase.furnace_lock_active:
        return False, None
    if metal_is_full or (e_prod > 0 and e_prod < e_used) or coerce_int(getattr(planet.energy, "net", 0), 0) < 0:
        return False, None
    if cur_b2_pct >= 100:
        return True, None
    extra_energy = int(math.ceil(catalog.mine_energy_needed(2, b2_lvl) * (100 - cur_b2_pct) / 100.0))
    energy_ok = (e_prod <= 0 and e_used <= 0) or (e_prod - e_used) >= extra_energy
    if not energy_ok:
        return True, None
    label = "live multi-prod active" if phase.phase == "active_live" else f"{phase.phase} ({phase.target_utc})"
    return True, PlannedAction(
        priority="P1",
        kind="THROTTLE_BUILDING",
        planet_id=int(planet.planet_id),
        planet_coords=str(planet.coords or ""),
        target_id=2,
        target_name="Blast furnace 100%",
        target_level=100,
        reason=f"{BOOST_PREP_REASON_PREFIX} lock Blast furnace at 100% ({cur_b2_pct}% -> 100%, {label})",
        executable_now=True,
    )


def plan_boost_prep_furnace_lock_for_planet(
    state: GameState,
    planet: PlanetState,
    cfg: StrategyConfig,
    *,
    now_ts: float | None = None,
) -> tuple[bool, PlannedAction | None]:
    """Convenience wrapper extracting live `b2` level, throttle %, energy, and Metal fill from `planet`."""
    b2_lvl = planet.building_level(2)
    if b2_lvl <= 0:
        return False, None
    rates = getattr(planet, "economy_rates", None) or {}
    sto_met = coerce_int(getattr(planet.storage, "metal", 0), 0)
    res_met = coerce_int(getattr(planet.resources, "metal", 0), 0)
    return plan_boost_prep_furnace_lock(
        state,
        planet,
        cfg,
        cur_b2_pct=max(0, min(100, coerce_int(rates.get("resource2", 100), 100))),
        b2_lvl=b2_lvl,
        e_prod=coerce_int(getattr(planet.energy, "produced", 0), 0),
        e_used=coerce_int(getattr(planet.energy, "used", 0), 0),
        metal_is_full=bool(sto_met > 0 and res_met >= sto_met),
        now_ts=now_ts,
    )


__all__ = [
    "is_boost_prep_action",
    "merge_boost_prep_warehouse_actions",
    "plan_boost_prep_furnace_lock",
    "plan_boost_prep_furnace_lock_for_planet",
    "plan_boost_prep_warehouse_actions",
]
