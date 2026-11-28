"""Yard allocation, in-flight coverage, and Weapons factory unlocks for Rubblefields event fleet scaling."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass

from backend.combat.cargo import extract_target_debris_resources
from backend.combat.flight import estimate_fleet_flight_seconds
from backend.combat.harvest_floor import MAX_RECYCLE_OUTBOUND_SECONDS
from backend.core import catalog
from backend.core._inflight import parse_ship_counts_text
from backend.core.config import StrategyConfig
from backend.core.coords import extract_coords_from_text, normalize_coords
from backend.core.model import (
    BuildingOffer,
    GameState,
    PlanetState,
    PlannedAction,
    Resources,
    UnitOffer,
    classify_queue_mission,
    is_in_flight_fleet_job,
)
from backend.core.ship_timing import MAX_SHIPYARD_QUEUE_SECONDS, ship_unit_build_seconds
from backend.core.shipyard_ledger import clamp_planet_ship_order_before_end
from backend.planner.heuristics._actions import _make_build_action
from backend.planner.heuristics._common import (
    _apply_queue_cap_if_full,
    _is_building_allowed_on_planet,
    _norm_planet_type,
    _planet_has_free_building_fields,
    _resources_from_dict,
    _safe_strategy_float,
    _safe_strategy_int,
    _safe_strategy_str,
)
from backend.planner.heuristics._queues import (
    _count_planet_building_queues,
    _eff_level,
    _effective_building_levels_and_energy,
    _max_build_slots,
)
from backend.planner.heuristics._raid_cargo import _max_affordable, _planet_next_build_reserve
from backend.planner.heuristics._shipyard_quota_guards import resolve_ship_offer_meta
from backend.planner.heuristics._types import DEVELOPMENT_CENTER, RUBBLE_FLEET_ORDER_TAG, WEAPONS_FACTORY

RECYCLER_SHIP_ID: int = 11
RUBBLE_WF_TARGET_LEVEL: int = 4
_MIN_KNOWN_DEBRIS: int = 1
_MAX_SIMULATED_ADD_UNITS: int = 20_000


@dataclass
class _DebrisBucket:
    coords: str
    rem_debris: float
    rt_h: float
    rem_work_h: float


def _drain_work_hours(pool: Sequence[_DebrisBucket], work_hours: float, per_rec_cap: int) -> None:
    left = max(0.0, work_hours)
    for bkt in pool:
        if left <= 0.0:
            break
        take_h = min(left, bkt.rem_work_h)
        left -= take_h
        bkt.rem_work_h = max(0.0, bkt.rem_work_h - take_h)
        if bkt.rt_h > 0.0:
            bkt.rem_debris = max(0.0, (bkt.rem_work_h / bkt.rt_h) * float(per_rec_cap))


def _simulate_additional_needed(
    buckets: Sequence[_DebrisBucket],
    *,
    emp_owned_s11: int,
    per_rec_cap: int,
    rem_event_h: float,
    queue_delay_h: float,
    unit_build_h: float,
    min_extra_harvest: float,
) -> tuple[int, list[_DebrisBucket]]:
    after_owned = [
        _DebrisBucket(coords=b.coords, rem_debris=b.rem_debris, rt_h=b.rt_h, rem_work_h=b.rem_work_h) for b in buckets
    ]
    _drain_work_hours(after_owned, float(max(0, emp_owned_s11)) * rem_event_h, per_rec_cap)
    sim_pool = [
        _DebrisBucket(coords=b.coords, rem_debris=b.rem_debris, rt_h=b.rt_h, rem_work_h=b.rem_work_h)
        for b in after_owned
    ]
    added = 0
    for k in range(1, _MAX_SIMULATED_ADD_UNITS + 1):
        avail_h = rem_event_h - queue_delay_h - float(k) * unit_build_h
        if avail_h <= 0.0:
            break
        harvested = 0.0
        left_h = avail_h
        for bkt in sim_pool:
            if left_h <= 1e-6:
                break
            if bkt.rem_work_h <= 1e-6 or bkt.rt_h > avail_h + 1e-9:
                continue
            take_h = min(left_h, bkt.rem_work_h)
            harvested += (take_h / max(1e-6, bkt.rt_h)) * float(per_rec_cap)
            left_h -= take_h
            bkt.rem_work_h = max(0.0, bkt.rem_work_h - take_h)
        if harvested <= min_extra_harvest:
            break
        added += 1
    return added, [b for b in after_owned if b.rem_work_h > 1e-6]


def _in_flight_recycle_coverage(state: GameState, per_rec_cap: int) -> tuple[dict[str, int], dict[str, int], int]:
    """Return `(covered_res_by_coords, in_flight_by_orig_coords, total_recycle_fleets)`."""
    active = state.active_planet()
    active_c = normalize_coords(_safe_strategy_str(active.coords)) if active is not None else ""
    covered: dict[str, int] = {}
    used_by_orig: dict[str, int] = {}
    rec_fleets = 0
    for job in state.active_queues or ():
        if not is_in_flight_fleet_job(job):
            continue
        orig_c = normalize_coords(_safe_strategy_str(getattr(job, "origin_coords", ""))) or active_c
        if orig_c:
            used_by_orig[orig_c] = used_by_orig.get(orig_c, 0) + 1
        if classify_queue_mission(job) != "RECYCLE":
            continue
        rec_fleets += 1
        q_name = _safe_strategy_str(getattr(job, "name", ""))
        dest_part = (
            q_name.split("→", 1)[1] if "→" in q_name else (q_name.split("->", 1)[1] if "->" in q_name else q_name)
        )
        tc = normalize_coords(extract_coords_from_text(dest_part) or extract_coords_from_text(q_name))
        if not tc:
            continue
        ships = parse_ship_counts_text(_safe_strategy_str(getattr(job, "detail", "")))
        s11_cnt = max(0, _safe_strategy_int(ships.get("s11", 0), 0))
        add_cov = s11_cnt * per_rec_cap if s11_cnt > 0 else 10**12
        covered[tc] = covered.get(tc, 0) + add_cov
    return covered, used_by_orig, rec_fleets


def _uncovered_debris_targets(state: GameState, covered_by_coords: Mapping[str, int]) -> list[tuple[str, int]]:
    own_coords = {normalize_coords(_safe_strategy_str(p.coords)) for p in (state.planets or ()) if p.coords}
    out: list[tuple[str, int]] = []
    seen: set[str] = set()
    for raw in state.raid_targets or ():
        if not isinstance(raw, Mapping):
            continue
        known = extract_target_debris_resources(raw)
        if known < _MIN_KNOWN_DEBRIS:
            continue
        tc = normalize_coords(_safe_strategy_str(raw.get("coords") or raw.get("target_coords") or ""))
        if not tc or tc in own_coords or tc in seen:
            continue
        seen.add(tc)
        rem = known - max(0, covered_by_coords.get(tc, 0))
        if rem > 0:
            out.append((tc, rem))
    return out


def _building_build_hours(
    building_id: int,
    level: int,
    *,
    dev_level: int,
    micro_level: int,
    speedup: float,
) -> float:
    row = catalog.building_level_stats(building_id, level)
    base_s = _safe_strategy_float(row.get("base_time_s", 0.0), 0.0) if isinstance(row, Mapping) else 0.0
    if base_s <= 0.0:
        return 0.0
    div = max(1.0, float(min(max(0, dev_level), 1_000_000) + 1) * float(2 ** min(max(0, micro_level), 60)) * speedup)
    return (base_s / div) / 3600.0


def _planet_one_unit_harvest_from_pool(
    state: GameState,
    planet: PlanetState,
    uncovered_pool: Sequence[_DebrisBucket],
    *,
    per_rec_cap: int,
    avail_h: float,
) -> float:
    if avail_h <= 0.0 or not planet.coords:
        return 0.0
    total = 0.0
    left_h = avail_h
    scored: list[tuple[float, float]] = []
    researches = state.researches or {}
    for bkt in uncovered_pool:
        out_s = estimate_fleet_flight_seconds(
            planet.coords, bkt.coords, {"s11": 1}, researches=researches, round_trip=False
        )
        if out_s <= 0.0 or out_s > MAX_RECYCLE_OUTBOUND_SECONDS:
            continue
        rt_h = (2.0 * out_s) / 3600.0
        if rt_h <= avail_h + 1e-9:
            scored.append((rt_h, bkt.rem_debris))
    scored.sort(key=lambda item: item[0])
    for rt_h, rem_d in scored:
        if left_h <= 1e-6:
            break
        need_h = (rem_d / float(per_rec_cap)) * rt_h
        take_h = min(left_h, need_h)
        total += (take_h / max(1e-6, rt_h)) * float(per_rec_cap)
        left_h -= take_h
    return total


def _make_recycler_order(
    yard: PlanetState,
    qty: int,
    unit_cost: Resources,
    offer: UnitOffer | None,
    tname: str,
    missing: Resources,
    *,
    executable_now: bool,
    rem_event_h: float,
) -> PlannedAction:
    href = _safe_strategy_str(getattr(offer, "href", "")) if offer is not None else ""
    reason = f"Build {tname} x{qty} (backlog pays >2x in {rem_event_h:.1f}h) {RUBBLE_FLEET_ORDER_TAG}"
    return PlannedAction(
        priority="P2",
        kind="BUILD_SHIP",
        planet_id=yard.planet_id,
        planet_coords=_safe_strategy_str(yard.coords),
        target_id=RECYCLER_SHIP_ID,
        target_level=max(1, int(qty)),
        target_name=tname,
        cost=unit_cost,
        missing=missing,
        action_href=href or None,
        reason=reason,
        executable_now=executable_now,
    )


def _emit_yard_recycler_orders(
    state: GameState,
    cfg: StrategyConfig,
    yards: Sequence[PlanetState],
    *,
    q_models: Mapping[int, object],
    desired_additional: int,
    existing_plan: Sequence[PlannedAction],
    priority_resource_need: Mapping[int, object] | None,
    rem_event_h: float,
    ref_now: float,
) -> list[PlannedAction]:
    if desired_additional <= 0 or not yards:
        return []
    orders: list[PlannedAction] = []
    remaining = desired_additional
    busy_urgent_ship = {
        act.planet_id for act in existing_plan if act.kind == "BUILD_SHIP" and act.priority in ("P0", "P1")
    }
    speedup = max(1.0, float(state.speedup_factor or 1.0))

    best_wait_cand: tuple[float, PlannedAction] | None = None
    for yard in yards:
        if remaining <= 0:
            break
        if yard.planet_id in busy_urgent_ship:
            continue
        offers = {o.unit_id: o for o in (yard.ship_offers or ())}
        offer = offers.get(RECYCLER_SHIP_ID)
        tname, unit_cost = resolve_ship_offer_meta("recycler", offer)
        if unit_cost.is_zero():
            continue
        reserve = _planet_next_build_reserve(yard, existing_plan, priority_resource_need)
        surplus = reserve.missing(yard.resources)
        affordable = _max_affordable(surplus, unit_cost)
        wf_lvl = max(1, yard.building_level(WEAPONS_FACTORY))
        micro_lvl = max(0, yard.building_level(17))
        unit_s = ship_unit_build_seconds(RECYCLER_SHIP_ID, wf_level=wf_lvl, micro_level=micro_lvl, speedup=speedup)
        q_model = q_models.get(yard.planet_id)
        queued_h = _safe_strategy_float(getattr(q_model, "queued_hours", 0.0), 0.0)
        cap_48h = int(max(0.0, (MAX_SHIPYARD_QUEUE_SECONDS / 3600.0 - queued_h) * 3600.0) // max(1.0, unit_s or 1.0))
        fit_end = clamp_planet_ship_order_before_end(
            state, yard, min(remaining, max(1, cap_48h)), RECYCLER_SHIP_ID, cfg, now_ts=ref_now
        )
        qty = min(remaining, affordable, max(0, cap_48h), max(0, fit_end))
        if qty >= 1:
            orders.append(
                _make_recycler_order(
                    yard, qty, unit_cost, offer, tname, Resources(), executable_now=True, rem_event_h=rem_event_h
                )
            )
            remaining -= qty
        elif cap_48h >= 1 and fit_end >= 1:
            missing = surplus.missing(unit_cost)
            miss_sp = float(catalog.spice_equivalent(missing))
            if best_wait_cand is None or miss_sp < best_wait_cand[0]:
                best_wait_cand = (
                    miss_sp,
                    _make_recycler_order(
                        yard, 1, unit_cost, offer, tname, missing, executable_now=False, rem_event_h=rem_event_h
                    ),
                )
    if not orders and best_wait_cand is not None:
        orders.append(best_wait_cand[1])
    return orders


def _plan_colony_weapons_factory_builds(
    state: GameState,
    *,
    uncovered_pool: Sequence[_DebrisBucket],
    per_rec_cap: int,
    unit_res: float,
    min_extra_harvest: float,
    rem_event_h: float,
    existing_plan: Sequence[PlannedAction],
    priority_resource_need: Mapping[int, object] | None,
    locked_pids: AbstractSet[int],
) -> list[PlannedAction]:
    if not uncovered_pool or unit_res <= 0.0:
        return []
    active = state.active_planet()
    active_pid = getattr(active, "planet_id", None)
    speedup = max(1.0, float(state.speedup_factor or 1.0))
    already_wf = {
        act.planet_id
        for act in existing_plan
        if act.kind in ("BUILD", "WAIT_RESOURCES") and act.target_id == WEAPONS_FACTORY
    }
    builds: list[PlannedAction] = []
    for planet in state.planets or ():
        if _norm_planet_type(planet) == "raid" or planet.planet_id in locked_pids or planet.planet_id in already_wf:
            continue
        is_act = planet.planet_id == active_pid
        eff_b, _ = _effective_building_levels_and_energy(state, planet, is_active_planet=is_act)
        cur_wf = _eff_level(planet, eff_b, WEAPONS_FACTORY)
        if cur_wf >= RUBBLE_WF_TARGET_LEVEL:
            continue
        offers: dict[int, BuildingOffer] = {o.building_id: o for o in (planet.building_offers or ())}
        if not _is_building_allowed_on_planet(planet, WEAPONS_FACTORY, offers):
            continue
        if not _planet_has_free_building_fields(planet):
            continue
        need_fields = RUBBLE_WF_TARGET_LEVEL - cur_wf
        if planet.fields_max > 0 and (planet.fields_max - planet.fields_used) < need_fields:
            continue
        if catalog.missing_prerequisites(
            "buildings", WEAPONS_FACTORY, buildings=eff_b, researches=state.researches or {}
        ):
            continue
        hypo_b = {**eff_b, f"b{WEAPONS_FACTORY}": RUBBLE_WF_TARGET_LEVEL, "weapons-factory": RUBBLE_WF_TARGET_LEVEL}
        if catalog.missing_prerequisites("ships", "recycler", buildings=hypo_b, researches=state.researches or {}):
            continue

        nxt_lvl = cur_wf + 1
        offer = offers.get(WEAPONS_FACTORY)
        nxt_cost = (
            offer.cost
            if (offer is not None and offer.target_level == nxt_lvl and not offer.cost.is_zero())
            else _resources_from_dict(catalog.building_cost(WEAPONS_FACTORY, nxt_lvl))
        )
        reserve = _planet_next_build_reserve(planet, existing_plan, priority_resource_need)
        if not reserve.missing(planet.resources).can_afford(nxt_cost):
            continue

        dev_lvl = _eff_level(planet, eff_b, DEVELOPMENT_CENTER)
        micro_lvl = _eff_level(planet, eff_b, 17)
        wf_h = sum(
            _building_build_hours(WEAPONS_FACTORY, lvl, dev_level=dev_lvl, micro_level=micro_lvl, speedup=speedup)
            for lvl in range(nxt_lvl, RUBBLE_WF_TARGET_LEVEL + 1)
        )
        one_s11_s = ship_unit_build_seconds(
            RECYCLER_SHIP_ID, wf_level=RUBBLE_WF_TARGET_LEVEL, micro_level=micro_lvl, speedup=speedup
        )
        avail_h = rem_event_h - wf_h - ((one_s11_s or 0.0) / 3600.0)
        col_harvest = _planet_one_unit_harvest_from_pool(
            state, planet, uncovered_pool, per_rec_cap=per_rec_cap, avail_h=avail_h
        )
        if col_harvest <= min_extra_harvest:
            continue

        queue_full = _count_planet_building_queues(state, planet, is_active_planet=is_act) >= _max_build_slots(
            planet, state
        )
        act = _make_build_action(
            "P2",
            planet,
            WEAPONS_FACTORY,
            "Weapons factory",
            f"Unlock local Recycler shipyard ({cur_wf}->{RUBBLE_WF_TARGET_LEVEL}) {RUBBLE_FLEET_ORDER_TAG}",
            offers,
            effective_level=cur_wf,
            researches=state.researches,
            allow_remote_colony_build=True,
        )
        builds.append(_apply_queue_cap_if_full(act, queue_full))
    return builds
