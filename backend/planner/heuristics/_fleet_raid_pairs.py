"""Raid pairing: which origin raids which target, and with which of its docked hulls."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING

from backend.combat.harvest_floor import ReadyHarvestDemand
from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlanetState
from backend.core.open_price import open_price_night_pricing_scope
from backend.planner.heuristics._fleet_context import _AttackEntry, _FleetContext
from backend.planner.heuristics._fleet_open_price_fast import build_open_price_fast_context
from backend.planner.heuristics._fleet_raid_eval import _RankKey, select_best_open_raid
from backend.planner.heuristics._fleet_raid_fast import _RaidPlanCache, cached_raid_payloads
from backend.planner.heuristics._fleet_raid_holds import (
    _AttackCandidate as _AttackCandidate,
)
from backend.planner.heuristics._fleet_raid_holds import (
    _AttackWorkPayload as _AttackWorkPayload,
)
from backend.planner.heuristics._fleet_raid_holds import is_threshold_held
from backend.planner.heuristics._fleet_raid_prep import (
    _DockedPoolMeta,
    build_docked_origin_pools,
    build_docked_pool,
    build_eligible_targets,
    build_origin_meta,
    build_raid_ship_table,
    hub_can_hold_for_origin,
)
from backend.planner.heuristics._fleet_raid_refresh import (
    materialize_raid_candidate,
    refresh_open_targets_for_origin,
)
from backend.planner.heuristics._fleet_raid_rules import _raid_rules

if TYPE_CHECKING:
    from backend.planner.heuristics._fleet_slots import _SlotReservations


def _rank(cand: _AttackCandidate, target: str, *, tutorial_fight: bool = False) -> _RankKey:
    if tutorial_fight:
        return (0.0 if cand.undefended else 1.0, cand.flight_s, -cand.rph, cand.planet.planet_id, target)
    return (-cand.priced_rph, -cand.weighted_res, cand.flight_s, cand.planet.planet_id, target)


def _has_docked(pool: Mapping[str, int], ships: Mapping[str, int]) -> bool:
    return all(pool.get(key, 0) >= max(0, count) for key, count in ships.items() if count > 0)


def _origin_has_raid_slot(
    origin: PlanetState,
    cand: _AttackCandidate | None,
    ctx: _FleetContext,
    slots: _SlotReservations | None,
    raids_taken: Mapping[int, int],
    low_taken: Mapping[int, int],
) -> bool:
    if slots is None:
        return True
    pid = origin.planet_id
    used_now = ctx.used_slots_for(origin) + raids_taken.get(pid, 0)
    max_p = ctx.max_slots_for(origin)
    save_res = ctx.save_res_for(origin)
    col_res = slots.col_res_by_planet.get(pid, 0)
    if used_now >= max_p - save_res - col_res:
        return False
    if cand is None or cand.large:
        return True
    reserved = save_res + slots.spy_res_for(ctx, origin) + slots.tr_res_by_planet.get(pid, 0) + col_res
    if used_now >= max_p - reserved:
        return False
    rem_low = slots.free_low_slots(ctx, origin, dispatched_low=low_taken.get(pid, 0))
    if rem_low is not None and rem_low <= 0:
        if slots.is_low_value_for(origin, kind="ATTACK", priority="P2", rph=cand.rph, is_priority=False):
            return False
    return True


def _pick_unlaunched_raid_pair(
    options: Sequence[_AttackCandidate],
    target: str,
    *,
    has_fleet: bool,
    tut_fight_active: bool,
    docked: Mapping[int, Mapping[str, int]],
    ctx: _FleetContext,
    slots: _SlotReservations | None,
    raids_taken: Mapping[int, int],
    low_taken: Mapping[int, int],
) -> _AttackCandidate:
    # A fleet that is large enough once its hulls are back is shown before one that is too small.
    best = min(options, key=lambda o: (is_threshold_held(o), _rank(o, target, tutorial_fight=tut_fight_active)))
    if not (has_fleet and not is_threshold_held(best)):
        return best
    if _has_docked(docked[best.planet.planet_id], best.ships):
        slot_ok = _origin_has_raid_slot(best.planet, best, ctx, slots, raids_taken, low_taken)
        return replace(best, can_exec=False, hold_slots=not slot_ok, large=False) if not slot_ok else best
    return replace(best, can_exec=False, hold_ships=True, large=False)


def _launchable_candidates(scored: Mapping[str, _AttackCandidate]) -> dict[str, _AttackCandidate]:
    return {target: cand for target, cand in scored.items() if not is_threshold_held(cand)}


def _get_or_build_raid_cache(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    attack_entries: Sequence[_AttackEntry],
    entry_of: Mapping[str, _AttackEntry],
    origins: Sequence[tuple[PlanetState, Mapping[str, int]]],
    resource_weights: Mapping[str, float] | None,
) -> _RaidPlanCache:
    cached_obj = ctx.raid_plan_cache.get("shared")
    if isinstance(cached_obj, _RaidPlanCache):
        if (
            cached_obj.entries_ref is attack_entries
            and cached_obj.cfg == cfg
            and cached_obj.rules.resource_weights == resource_weights
        ):
            return cached_obj
    rules = _raid_rules(cfg, state, ctx, resource_weights=resource_weights)
    tbl = build_raid_ship_table(state, cfg, rules)
    origins_meta = {planet.planet_id: build_origin_meta(state, ctx, planet) for planet, _ships in origins}
    targets_meta = build_eligible_targets(cfg, ctx, rules, tbl, list(entry_of.values()))
    op_ctx = build_open_price_fast_context(
        state, ctx, night_pricing=bool(getattr(cfg, "open_price_night_pricing", False))
    )
    cache = _RaidPlanCache(
        entries_ref=attack_entries,
        cfg=cfg,
        rules=rules,
        tbl=tbl,
        origins=origins_meta,
        targets=targets_meta,
        open_price_ctx=op_ctx,
    )
    ctx.raid_plan_cache["shared"] = cache
    return cache


def _score_origin_targets(
    cache: _RaidPlanCache,
    ctx: _FleetContext,
    origin_id: int,
    targets: Iterable[str],
    pool: _DockedPoolMeta,
    *,
    has_fleet: bool,
    slots: _SlotReservations | None,
    harvest_demand: ReadyHarvestDemand | None,
    raids_taken: int,
    low_taken: int,
    hub_can_hold: bool,
) -> dict[str, _AttackCandidate]:
    scored: dict[str, _AttackCandidate] = {}
    for target in targets:
        cand = cache.score_pair(
            ctx,
            origin_id,
            target,
            pool,
            slots=slots,
            harvest_demand=harvest_demand,
            raids_taken=raids_taken,
            low_taken=low_taken,
            hub_can_hold=hub_can_hold,
        )
        if cand is not None:
            scored[target] = (
                cand
                if has_fleet
                else replace(
                    cand,
                    hold_page_cost=0.0,
                    hold_fuel_cost=0.0,
                    hold_recycle_floor=0.0,
                    hold_hub_slot_cost=None,
                    hold_open_price="",
                )
            )
    return scored


def _run_greedy_raid_pairing(
    cache: _RaidPlanCache,
    ctx: _FleetContext,
    planet_of: Mapping[int, PlanetState],
    docked: dict[int, dict[str, int]],
    pools_by_pid: dict[int, _DockedPoolMeta],
    open_pairs: dict[int, dict[str, _AttackCandidate]],
    *,
    slots: _SlotReservations | None,
    harvest_demand: ReadyHarvestDemand | None,
    hub_hold_by_pid: Mapping[int, bool],
    normal_res_by_pid: Mapping[int, int],
    raids_taken: dict[int, int],
    low_taken: dict[int, int],
) -> dict[str, _AttackCandidate]:
    tut = ctx.tutorial_fight_pending
    ranked = {
        pid: sorted(
            ((_rank(c, t, tutorial_fight=tut), t, c) for t, c in sc.items()),
            key=lambda x: x[0],
        )
        for pid, sc in open_pairs.items()
    }
    cursors = dict.fromkeys(ranked, 0)
    chosen: dict[str, _AttackCandidate] = {}
    chosen_keys: set[str] = set()
    while True:
        picked = select_best_open_raid(
            ranked, cursors, chosen_keys, cache.origins, ctx, slots, normal_res_by_pid, raids_taken, low_taken
        )
        if picked is None:
            break
        oid, target, cand = picked
        chosen[target] = cand
        chosen_keys.add(target)
        docked[oid] = {k: left for k, n in docked[oid].items() if (left := n - cand.ships.get(k, 0)) > 0}
        raids_taken[oid] = raids_taken.get(oid, 0) + 1
        if slots is not None and slots.is_low_value_for(
            cand.planet, kind="ATTACK", priority="P2", rph=cand.rph, is_priority=cand.large
        ):
            low_taken[oid] = low_taken.get(oid, 0) + 1
        rem = [t for t in open_pairs[oid] if t not in chosen_keys]
        if docked[oid] and rem and _origin_has_raid_slot(planet_of[oid], None, ctx, slots, raids_taken, low_taken):
            old_pool = pools_by_pid[oid]
            new_pool = build_docked_pool(docked[oid], cache.tbl)
            pools_by_pid[oid] = new_pool
            new_open, changed = refresh_open_targets_for_origin(
                cache,
                ctx,
                oid,
                rem,
                open_pairs[oid],
                old_pool,
                new_pool,
                slots=slots,
                harvest_demand=harvest_demand,
                raids_taken=raids_taken[oid],
                low_taken=low_taken.get(oid, 0),
                hub_can_hold=hub_hold_by_pid[oid],
            )
            open_pairs[oid] = new_open
            if changed:
                ranked[oid] = sorted(
                    ((_rank(c, t, tutorial_fight=tut), t, c) for t, c in new_open.items()), key=lambda x: x[0]
                )
                cursors[oid] = 0
        else:
            open_pairs[oid], ranked[oid] = {}, []
            cursors[oid] = 0
    return chosen


def _finalize_raid_payloads(
    cache: _RaidPlanCache,
    entry_of: Mapping[str, _AttackEntry],
    chosen: Mapping[str, _AttackCandidate],
    with_all_hulls: Mapping[int, Mapping[str, _AttackCandidate]],
    *,
    has_fleet: bool,
    tut_fight_active: bool,
    docked: Mapping[int, Mapping[str, int]],
    ctx: _FleetContext,
    slots: _SlotReservations | None,
    raids_taken: Mapping[int, int],
    low_taken: Mapping[int, int],
) -> list[_AttackWorkPayload]:
    payloads: list[_AttackWorkPayload] = []
    for target, entry in entry_of.items():
        picked = chosen.get(target)
        if picked is None:
            options = [scored[target] for scored in with_all_hulls.values() if target in scored]
            if not options:
                continue
            picked = _pick_unlaunched_raid_pair(
                options,
                target,
                has_fleet=has_fleet,
                tut_fight_active=tut_fight_active,
                docked=docked,
                ctx=ctx,
                slots=slots,
                raids_taken=raids_taken,
                low_taken=low_taken,
            )
        payloads.append(
            _AttackWorkPayload(
                target, entry.tag, entry.target_label, [materialize_raid_candidate(cache, picked, target)]
            )
        )
    return payloads


def plan_raid_pairs(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    attack_entries: Sequence[_AttackEntry],
    *,
    slots: _SlotReservations | None = None,
    resource_weights: Mapping[str, float] | None = None,
    harvest_demand: ReadyHarvestDemand | None = None,
    extra_used_slots: Mapping[int, int] | None = None,
    extra_low_taken: Mapping[int, int] | None = None,
    docked_s3_used_by_pid: Mapping[int, int] | None = None,
) -> list[_AttackWorkPayload]:
    """Choose the origin and hulls of every raid by yield, counting docked hulls and slots once."""
    if not attack_entries:
        return []
    use_cache = extra_used_slots is None and extra_low_taken is None and docked_s3_used_by_pid is None
    if (
        use_cache
        and (hit := cached_raid_payloads(ctx, attack_entries, cfg, resource_weights, slots, harvest_demand)) is not None
    ):
        return hit
    has_fleet = ctx.pools.has_attack_fleet
    planet_of, docked = build_docked_origin_pools(ctx, has_fleet, docked_s3_used_by_pid)
    entry_of = {entry.norm_coords: entry for entry in attack_entries}
    origins_seq = [(planet_of[pid], ships) for pid, ships in docked.items()]
    cache = _get_or_build_raid_cache(state, cfg, ctx, attack_entries, entry_of, origins_seq, resource_weights)
    pools_by_pid = {pid: build_docked_pool(ships, cache.tbl) for pid, ships in docked.items()}
    hub_hold_by_pid = {pid: hub_can_hold_for_origin(ctx, om, slots) for pid, om in cache.origins.items()}
    normal_res_by_pid = (
        {
            pid: om.save_res
            + slots.spy_res_for(ctx, om.planet)
            + slots.tr_res_by_planet.get(pid, 0)
            + slots.col_res_by_planet.get(pid, 0)
            for pid, om in cache.origins.items()
        }
        if slots is not None
        else dict.fromkeys(cache.origins, 0)
    )
    raids_taken: dict[int, int] = {pid: max(0, int(cnt)) for pid, cnt in (extra_used_slots or {}).items()}
    low_taken: dict[int, int] = {pid: max(0, int(cnt)) for pid, cnt in (extra_low_taken or {}).items()}
    eligible_keys = list(cache.targets)
    with open_price_night_pricing_scope(bool(getattr(cfg, "open_price_night_pricing", False))):
        with_all_hulls = {
            pid: _score_origin_targets(
                cache,
                ctx,
                pid,
                eligible_keys,
                pools_by_pid[pid],
                has_fleet=has_fleet,
                slots=slots,
                harvest_demand=harvest_demand,
                raids_taken=raids_taken.get(pid, 0),
                low_taken=low_taken.get(pid, 0),
                hub_can_hold=hub_hold_by_pid[pid],
            )
            for pid in docked
        }
        open_pairs = {
            pid: _launchable_candidates(scored)
            for pid, scored in with_all_hulls.items()
            if _origin_has_raid_slot(planet_of[pid], None, ctx, slots, raids_taken, low_taken)
        }
        chosen = (
            _run_greedy_raid_pairing(
                cache,
                ctx,
                planet_of,
                docked,
                pools_by_pid,
                open_pairs,
                slots=slots,
                harvest_demand=harvest_demand,
                hub_hold_by_pid=hub_hold_by_pid,
                normal_res_by_pid=normal_res_by_pid,
                raids_taken=raids_taken,
                low_taken=low_taken,
            )
            if has_fleet
            else {}
        )
    payloads = _finalize_raid_payloads(
        cache,
        entry_of,
        chosen,
        with_all_hulls,
        has_fleet=has_fleet,
        tut_fight_active=ctx.tutorial_fight_pending,
        docked=docked,
        ctx=ctx,
        slots=slots,
        raids_taken=raids_taken,
        low_taken=low_taken,
    )
    if use_cache:
        ctx.raid_plan_cache["last_result"] = (attack_entries, cfg, resource_weights, slots, harvest_demand, payloads)
    return payloads
