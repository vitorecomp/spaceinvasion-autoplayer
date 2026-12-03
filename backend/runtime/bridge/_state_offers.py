"""Offer merging, raid-target enrichment, and multi-planet queue stamping helpers for StateCacheService."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
import time

from backend.core import catalog as game_data
from backend.core.catalog.json_sanitize import PreSanitizedJsonDict
from backend.core.coords import normalize_coords
from backend.core.hostile_alerts import merge_hostile_attack_alerts
from backend.core.model import GameState, PlanetState, QueueJob, ResearchOffer
from backend.core.research_queue_state import active_research_queue_jobs, is_queue_job_finished
from backend.core.shipyard_ledger import is_shipyard_queue_job
from backend.core.standing_save_priority import (
    preserve_unlanded_standing_save_queues,
    prune_arrived_standing_save_queues,
)
from backend.planner.heuristics import _resources_from_dict
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import safe_api_float, sanitize_json_dict
from backend.runtime.bridge._hostile_lifecycle import (
    get_carried_hostile_alerts,
    resolve_bridge_now_wall,
    resolve_seconds_since_last_valid_home_observation,
)
from backend.runtime.bridge._hostile_unseen_ttl import filter_carried_active_alerts
from backend.runtime.bridge._state_raid_targets import enrich_raid_target_rows


def _rebuild_suppressed_research_offers(
    state: GameState,
    prev_offers: Sequence[ResearchOffer],
) -> tuple[ResearchOffer, ...]:
    active_p = state.active_planet()
    has_lab = active_p is not None and active_p.building_level(8) >= 1
    rebuilt: list[ResearchOffer] = []
    for offer in prev_offers:
        st_low = str(offer.status_text or "").lower()
        was_suppressed = offer.active or any(
            tok in st_low for tok in ("in research", "queue busy", "busy", "active", "cancel", "unavailable")
        )
        if not was_suppressed:
            rebuilt.append(offer)
            continue
        unmet = game_data.missing_prerequisites(
            "research",
            offer.research_key,
            buildings=active_p.buildings if active_p is not None else {},
            researches=state.researches,
        )
        check_cost = offer.cost
        if check_cost.is_zero() and offer.research_key:
            unit = game_data.resolve_unit("research", offer.research_key)
            raw_levels = unit.get("levels") if isinstance(unit, Mapping) else None
            level_entry = raw_levels.get(offer.target_level) if isinstance(raw_levels, Mapping) else None
            raw_cost = level_entry.get("cost") if isinstance(level_entry, Mapping) else None
            if isinstance(raw_cost, dict):
                check_cost = _resources_from_dict(raw_cost)
        can_afford = active_p is not None and active_p.resources.can_afford(check_cost)
        if has_lab and not unmet and can_afford and not check_cost.is_zero():
            rebuilt.append(replace(offer, cost=check_cost, active=False, can_research=True, status_text="Available"))
        elif has_lab and not unmet and not can_afford:
            rebuilt.append(
                replace(
                    offer,
                    cost=check_cost,
                    active=False,
                    can_research=False,
                    status_text="Not enough resources",
                )
            )
        else:
            rebuilt.append(
                replace(
                    offer,
                    cost=check_cost,
                    active=False,
                    can_research=False,
                    status_text="Prerequisites unmet" if unmet else "Unavailable",
                )
            )
    return tuple(rebuilt)


def merge_cached_offers_into_state(
    prev: GameState | None,
    state: GameState,
    *,
    now_ts: float | None = None,
) -> GameState:
    """Carry forward unchanged building, shipyard, and research offers from `prev` into `state`."""
    if prev is None:
        return state
    prev_by_id = {p.planet_id: p for p in prev.planets}
    prev_b_jobs = sum(1 for q in prev.active_queues if q.category == "building")
    cur_b_jobs = sum(1 for q in state.active_queues if q.category == "building")
    queues_same = prev_b_jobs == cur_b_jobs

    changed_planets = False
    new_planets: list[PlanetState] = []
    for planet in state.planets:
        old_p = prev_by_id.get(planet.planet_id)
        if old_p is None:
            new_planets.append(planet)
            continue
        b_offers = planet.building_offers
        s_offers = planet.ship_offers
        if (
            not b_offers
            and old_p.building_offers
            and planet.buildings == old_p.buildings
            and state.researches == prev.researches
            and (queues_same or planet.planet_id != state.active_planet_id)
        ):
            b_offers = old_p.building_offers
            changed_planets = True
        if (
            not s_offers
            and old_p.ship_offers
            and planet.building_level(9) == old_p.building_level(9)
            and state.researches == prev.researches
        ):
            s_offers = old_p.ship_offers
            changed_planets = True
        if b_offers is not planet.building_offers or s_offers is not planet.ship_offers:
            new_planets.append(replace(planet, building_offers=b_offers, ship_offers=s_offers))
        else:
            new_planets.append(planet)

    prev_b8 = {p.planet_id: p.building_level(8) for p in prev.planets}
    cur_b8 = {p.planet_id: p.building_level(8) for p in state.planets}
    res_offers = state.research_offers
    changed_state = False
    if (
        not res_offers
        and prev.research_offers
        and state.researches == prev.researches
        and state.active_planet_id == prev.active_planet_id
        and cur_b8 == prev_b8
    ):
        if active_research_queue_jobs(state, now_ts=now_ts):
            res_offers = prev.research_offers
        elif any(o.active for o in prev.research_offers):
            res_offers = _rebuild_suppressed_research_offers(state, prev.research_offers)
        else:
            res_offers = prev.research_offers
        changed_state = True
    if changed_planets or changed_state:
        return replace(
            state,
            planets=tuple(new_planets) if changed_planets else state.planets,
            research_offers=res_offers,
        )
    return state


def carry_forward_prev_queues_and_metadata(
    prev: GameState | None,
    state: GameState,
    *,
    fetched_buildings: bool,
    fetched_research: bool,
    fetched_home: bool,
    observed_active_planet: bool,
    ctx: BridgeContext | None = None,
) -> GameState:
    """Preserve prior active-planet ID, tutorial/alerts, and multi-slot queues across partial polls."""
    eff_now = resolve_bridge_now_wall(ctx, state) if ctx is not None else time.time()
    carried_active = get_carried_hostile_alerts(ctx, state, now_ts=eff_now) if ctx is not None else ()
    if prev is not None and (not fetched_home or not observed_active_planet):
        planet_ids = {p.planet_id for p in state.planets}
        active_pid = state.active_planet_id
        if not observed_active_planet and prev.active_planet_id is not None and prev.active_planet_id in planet_ids:
            active_pid = prev.active_planet_id
        tutorial, speedup, speed_bonus = state.tutorial, state.speedup_factor, state.speed_bonus
        newbie, alerts, queues = state.newbie_protection, state.fleet_alerts, state.active_queues
        if not fetched_home:
            tutorial = tutorial if tutorial is not None else prev.tutorial
            speedup = speedup if speedup is not None else prev.speedup_factor
            speed_bonus = speed_bonus if speed_bonus is not None else prev.speed_bonus
            alerts = filter_carried_active_alerts(ctx, alerts, now_ts=eff_now)
            prior_alerts = filter_carried_active_alerts(ctx, prev.fleet_alerts, now_ts=eff_now)
            alerts = merge_hostile_attack_alerts(
                alerts,
                [*prior_alerts, *carried_active],
                fetched_home=False,
                now_ts=eff_now,
            )
            if prev.active_queues:
                refreshed_cats: set[str] = set()
                if fetched_buildings:
                    refreshed_cats.add("building")
                has_research_job = any(q.category == "research" for q in queues)
                has_actionable_research = any(
                    o.can_research and bool(str(o.research_href or "").strip()) for o in state.research_offers
                )
                if fetched_research and (has_research_job or has_actionable_research):
                    refreshed_cats.add("research")
                cur_cats = {q.category for q in queues} | refreshed_cats
                extra_q = [
                    q
                    for q in prev.active_queues
                    if q.category not in cur_cats
                    and not (q.category in ("building", "research", "fleet") and is_queue_job_finished(q, eff_now))
                ]
                if extra_q:
                    queues = tuple(list(queues) + extra_q)
        state = replace(
            state,
            active_planet_id=active_pid,
            tutorial=tutorial,
            speedup_factor=speedup,
            speed_bonus=speed_bonus,
            newbie_protection=newbie,
            fleet_alerts=alerts,
            active_queues=queues,
        )
    elif not fetched_home and carried_active:
        merged_al = merge_hostile_attack_alerts(
            state.fleet_alerts,
            carried_active,
            fetched_home=False,
            now_ts=eff_now,
        )
        if merged_al != state.fleet_alerts:
            state = replace(state, fleet_alerts=merged_al)

    if prev is not None and not fetched_buildings and prev.active_queues:
        state = _preserve_tail_building_slots(prev, state)
    out_st = _stamp_and_merge_colony_building_queues(
        prev, state, fetched_buildings=fetched_buildings, fetched_home=fetched_home
    )
    if prev is not None and not fetched_home:
        out_st = preserve_unlanded_standing_save_queues(prev, out_st, now_wall=eff_now)
        out_st = prune_arrived_standing_save_queues(prev, out_st, now_wall=eff_now)
    return out_st


def _preserve_tail_building_slots(prev: GameState, state: GameState) -> GameState:
    ap_cur = state.active_planet()
    ap_prev = prev.active_planet()
    cur_norm_c = normalize_coords(ap_cur.coords or "") if ap_cur is not None else ""
    prev_norm_c = normalize_coords(ap_prev.coords or "") if ap_prev is not None else ""
    cur_b_jobs = [
        q
        for q in state.active_queues
        if q.category == "building"
        and (not normalize_coords(q.origin_coords) or normalize_coords(q.origin_coords) == cur_norm_c)
    ]
    prev_b_jobs = [
        q
        for q in prev.active_queues
        if q.category == "building"
        and ((normalize_coords(q.origin_coords) or prev_norm_c) == cur_norm_c if cur_norm_c else True)
    ]
    if len(cur_b_jobs) == 1 and len(prev_b_jobs) > 1:
        c0, p0 = cur_b_jobs[0], prev_b_jobs[0]
        same_head = (c0.building_id is not None and c0.building_id == p0.building_id) or (
            c0.target_level is not None and c0.target_level == p0.target_level and p0.name.lower() in c0.name.lower()
        )
        now_wall = time.time()
        tail_b = [
            pq for pq in prev_b_jobs[1:] if pq.queue_slot >= 2 and (pq.finish_ts is None or pq.finish_ts > now_wall)
        ]
        if same_head and tail_b:
            return replace(state, active_queues=tuple(list(state.active_queues) + tail_b))
    return state


def _stamp_and_merge_colony_building_queues(
    prev: GameState | None,
    state: GameState,
    *,
    fetched_buildings: bool,
    fetched_home: bool,
) -> GameState:
    ap_eff = state.active_planet()
    active_norm_coords = normalize_coords(ap_eff.coords or "") if ap_eff is not None else ""
    owned_coords = {normalize_coords(p.coords) for p in (state.planets or ()) if normalize_coords(p.coords)}
    stamped: list[QueueJob] = []
    changed = False
    stamp_active = bool(active_norm_coords and (fetched_buildings or fetched_home or prev is None))
    existing_slots: set[tuple[str, int]] = set()
    for job in state.active_queues or ():
        if job.category == "building" or is_shipyard_queue_job(job):
            q_orig = normalize_coords(job.origin_coords)
            if not q_orig and stamp_active:
                job = replace(job, origin_coords=active_norm_coords)
                q_orig = active_norm_coords
                changed = True
            elif q_orig and q_orig != job.origin_coords:
                job = replace(job, origin_coords=q_orig)
                changed = True
            if q_orig and job.category == "building":
                slot_sig = (q_orig, int(job.queue_slot or 1))
                if slot_sig in existing_slots:
                    changed = True
                    continue
                existing_slots.add(slot_sig)
        stamped.append(job)

    if prev is not None and prev.active_queues and active_norm_coords:
        now_wall = time.time()
        ap_prev = prev.active_planet()
        prev_active_norm = normalize_coords(ap_prev.coords or "") if ap_prev is not None else ""
        existing_sigs = {
            (
                normalize_coords(q.origin_coords),
                str(q.name or "").strip().lower(),
                q.target_level,
                int(q.queue_slot or 1),
            )
            for q in stamped
            if q.category == "building"
        }
        for pq in prev.active_queues:
            if pq.category != "building":
                continue
            pq_orig = normalize_coords(pq.origin_coords) or prev_active_norm
            if not pq_orig or pq_orig == active_norm_coords:
                continue
            if owned_coords and pq_orig not in owned_coords:
                continue
            if pq.finish_ts is not None:
                if safe_api_float(pq.finish_ts, 0.0) <= now_wall:
                    continue
            elif pq.remaining_seconds is not None and safe_api_float(pq.remaining_seconds, 0.0) <= 0.0:
                continue
            slot_sig_b = (pq_orig, int(pq.queue_slot or 1))
            sig_b = (pq_orig, str(pq.name or "").strip().lower(), pq.target_level, int(pq.queue_slot or 1))
            if slot_sig_b in existing_slots or sig_b in existing_sigs:
                continue
            existing_slots.add(slot_sig_b)
            existing_sigs.add(sig_b)
            stamped.append(replace(pq, origin_coords=pq_orig) if pq.origin_coords != pq_orig else pq)
            changed = True

    return replace(state, active_queues=tuple(stamped)) if changed else state


def refresh_cached_economy_for_ctx(
    ctx: BridgeContext,
    state: GameState,
    merge_economy_fn: Callable[[GameState], GameState],
) -> GameState:
    """Refresh economy rates onto a cached state while preserving `last_recorded_state_obj` identity."""
    was_recorded = state is ctx.last_recorded_state_obj
    merged = merge_economy_fn(state)
    with ctx.state_lock:
        if ctx.last_state is state:
            ctx.last_state = merged
            if was_recorded:
                ctx.last_recorded_state_obj = merged
    return merged


def build_serialized_enriched_state(
    ctx: BridgeContext,
    *,
    serialized: dict[str, object],
    custom_names: Mapping[str, str],
    sweep_in_progress: bool,
) -> dict[str, object]:
    """Attach bridge metadata fields onto serialized `GameState` payload inside `PreSanitizedJsonDict`."""
    serialized["custom_planet_names"] = dict(custom_names)
    serialized["buildings_fetched"] = bool(ctx.last_buildings_fetched)
    serialized["seconds_since_last_valid_home_observation"] = resolve_seconds_since_last_valid_home_observation(ctx)
    if sweep_in_progress:
        serialized["sweep_in_progress"] = True
    return PreSanitizedJsonDict(sanitize_json_dict(serialized))


__all__ = [
    "build_serialized_enriched_state",
    "carry_forward_prev_queues_and_metadata",
    "enrich_raid_target_rows",
    "merge_cached_offers_into_state",
    "refresh_cached_economy_for_ctx",
]
