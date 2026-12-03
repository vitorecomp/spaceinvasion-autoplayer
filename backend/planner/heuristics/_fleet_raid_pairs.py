"""Raid pairing: which origin raids which target, and with which of its docked hulls."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING

from backend.combat.harvest_floor import ReadyHarvestDemand
from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlanetState
from backend.core.open_price import open_price_night_pricing_scope
from backend.planner.heuristics._fleet_context import _AttackEntry, _FleetContext
from backend.planner.heuristics._fleet_open_price_fast import build_open_price_fast_context
from backend.planner.heuristics._fleet_raid_cadence import (
    RaidCadenceContext,
    apply_cand_cadence_and_net,
    build_raid_cadence_context,
    finalize_raid_payloads,
    origin_has_raid_slot,
)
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
from backend.planner.heuristics._fleet_raid_refresh import refresh_open_targets_for_origin
from backend.planner.heuristics._fleet_raid_rules import _raid_rules

if TYPE_CHECKING:
    from backend.planner.heuristics._fleet_slots import _SlotReservations


def _rank(
    cand: _AttackCandidate,
    target: str,
    *,
    tutorial_fight: bool = False,
    net_per_tx_h: float | None = None,
    full_events_mode: bool = False,
) -> _RankKey:
    ev_pri = 0 if (full_events_mode and cand.is_spacia) else 1
    if tutorial_fight:
        return (ev_pri, 0.0 if cand.undefended else 1.0, cand.flight_s, -cand.rph, 0.0, cand.planet.planet_id, target)
    primary = cand.priced_rph if net_per_tx_h is None else net_per_tx_h
    return (ev_pri, -primary, -cand.priced_rph, -cand.weighted_res, cand.flight_s, cand.planet.planet_id, target)


def _launchable_candidates(scored: Mapping[str, _AttackCandidate]) -> dict[str, _AttackCandidate]:
    return {
        target: cand
        for target, cand in scored.items()
        if (True if cand.rec is None else cand.rec.combat.safe_to_attack) and not is_threshold_held(cand)
    }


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
        state,
        ctx,
        night_pricing=bool(getattr(cfg, "open_price_night_pricing", False)),
        full_boost=bool(getattr(cfg, "full_boost_enabled", False)),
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
    cadence: RaidCadenceContext,
    net_txh: dict[tuple[int, str], float],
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
            eff_cand, net = apply_cand_cadence_and_net(ctx, cadence, cache.targets[target].entry, cand, cache=cache)
            net_txh[(origin_id, target)] = net
            scored[target] = eff_cand
    return scored


def _run_greedy_raid_pairing(
    cache: _RaidPlanCache,
    ctx: _FleetContext,
    planet_of: Mapping[int, PlanetState],
    docked: dict[int, dict[str, int]],
    pools_by_pid: dict[int, _DockedPoolMeta],
    open_pairs: dict[int, dict[str, _AttackCandidate]],
    *,
    cadence: RaidCadenceContext,
    net_txh: dict[tuple[int, str], float],
    slots: _SlotReservations | None,
    harvest_demand: ReadyHarvestDemand | None,
    hub_hold_by_pid: Mapping[int, bool],
    normal_res_by_pid: Mapping[int, int],
    raids_taken: dict[int, int],
    low_taken: dict[int, int],
) -> dict[str, _AttackCandidate]:
    tut = ctx.tutorial_fight_pending
    full_ev = bool(cache.rules.full_events_mode)
    ranked = {
        pid: sorted(
            (
                (
                    _rank(c, t, tutorial_fight=tut, net_per_tx_h=net_txh.get((pid, t)), full_events_mode=full_ev),
                    t,
                    c,
                )
                for t, c in sc.items()
            ),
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
            cand.planet,
            kind="ATTACK",
            priority="P2",
            rph=cand.rph,
            is_priority=cand.large or (full_ev and cand.is_spacia),
        ):
            low_taken[oid] = low_taken.get(oid, 0) + 1
        rem = [t for t in open_pairs[oid] if t not in chosen_keys]
        if docked[oid] and rem and origin_has_raid_slot(planet_of[oid], None, ctx, slots, raids_taken, low_taken):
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
                post_score_fn=lambda ent, c: apply_cand_cadence_and_net(ctx, cadence, ent, c, cache=cache),
                net_txh=net_txh,
            )
            open_pairs[oid] = new_open
            if changed:
                ranked[oid] = sorted(
                    (
                        (
                            _rank(
                                c,
                                t,
                                tutorial_fight=tut,
                                net_per_tx_h=net_txh.get((oid, t)),
                                full_events_mode=full_ev,
                            ),
                            t,
                            c,
                        )
                        for t, c in new_open.items()
                    ),
                    key=lambda x: x[0],
                )
                cursors[oid] = 0
        else:
            open_pairs[oid], ranked[oid] = {}, []
            cursors[oid] = 0
    return chosen


def _normal_res_by_pid(
    ctx: _FleetContext,
    origins: Mapping[int, object],
    slots: _SlotReservations | None,
) -> dict[int, int]:
    if slots is None:
        return dict.fromkeys(origins, 0)
    return {
        pid: om.save_res  # type: ignore[attr-defined]
        + slots.spy_res_for(ctx, om.planet)  # type: ignore[attr-defined]
        + slots.tr_res_by_planet.get(pid, 0)
        + slots.col_res_by_planet.get(pid, 0)
        for pid, om in origins.items()
    }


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
    """Choose the origin and hulls of every raid by net loot per Transmitter-hour and Spacia cadence."""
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
    cadence = build_raid_cadence_context(state, ctx, cache.rules, has_fleet=has_fleet)
    net_txh: dict[tuple[int, str], float] = {}
    pools_by_pid = {pid: build_docked_pool(ships, cache.tbl) for pid, ships in docked.items()}
    hub_hold_by_pid = {pid: hub_can_hold_for_origin(ctx, om, slots) for pid, om in cache.origins.items()}
    normal_res_by_pid = _normal_res_by_pid(ctx, cache.origins, slots)
    raids_taken: dict[int, int] = {pid: max(0, int(cnt)) for pid, cnt in (extra_used_slots or {}).items()}
    low_taken: dict[int, int] = {pid: max(0, int(cnt)) for pid, cnt in (extra_low_taken or {}).items()}
    eligible_keys = list(cache.targets)
    with open_price_night_pricing_scope(
        bool(getattr(cfg, "open_price_night_pricing", False)),
        full_boost=bool(getattr(cfg, "full_boost_enabled", False)),
    ):
        with_all_hulls = {
            pid: _score_origin_targets(
                cache,
                ctx,
                pid,
                eligible_keys,
                pools_by_pid[pid],
                cadence=cadence,
                net_txh=net_txh,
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
            if origin_has_raid_slot(planet_of[pid], None, ctx, slots, raids_taken, low_taken)
        }
        chosen = (
            _run_greedy_raid_pairing(
                cache,
                ctx,
                planet_of,
                docked,
                pools_by_pid,
                open_pairs,
                cadence=cadence,
                net_txh=net_txh,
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
    payloads = finalize_raid_payloads(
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
        net_txh=net_txh,
        cache=cache,
    )
    if use_cache:
        ctx.raid_plan_cache["last_result"] = (attack_entries, cfg, resource_weights, slots, harvest_demand, payloads)
    return payloads
