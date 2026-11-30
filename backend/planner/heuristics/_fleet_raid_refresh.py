"""Incremental post-launch raid-pair refresh and lazy `RaidRecommendation` materialization helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING

from backend.combat.harvest_floor import ReadyHarvestDemand
from backend.planner.heuristics._fleet_context import _AttackEntry, _FleetContext
from backend.planner.heuristics._fleet_raid_eval import build_raid_recommendation_fast
from backend.planner.heuristics._fleet_raid_holds import _AttackCandidate, is_threshold_held
from backend.planner.heuristics._fleet_raid_prep import _DockedPoolMeta

if TYPE_CHECKING:
    from backend.planner.heuristics._fleet_raid_fast import _RaidPlanCache
    from backend.planner.heuristics._fleet_slots import _SlotReservations


def materialize_raid_candidate(
    cache: _RaidPlanCache,
    cand: _AttackCandidate,
    target_coords: str,
) -> _AttackCandidate:
    """Build the `RaidRecommendation` lazily once a single winning candidate is chosen for `target_coords`."""
    if cand.rec is not None or cand.base_score is None:
        return cand
    base = cand.base_score
    rec, _ = build_raid_recommendation_fast(
        cache.tbl,
        cache.origins[cand.planet.planet_id],
        cache.targets[target_coords],
        atk_power=base.atk_power,
        def_power=base.def_power,
        ratio=base.ratio,
        stealth_strike=base.stealth_strike,
        cap=base.cap,
        loot_t=base.loot_t,
        loot_sp_eq=base.loot_sp_eq,
        flight_s=base.flight_s,
        weighted_res=base.weighted_res,
        rph=base.rph,
    )
    return replace(cand, rec=rec, base_score=None)


def refresh_open_targets_for_origin(
    cache: _RaidPlanCache,
    ctx: _FleetContext,
    origin_id: int,
    rem_targets: Sequence[str],
    prev_open: Mapping[str, _AttackCandidate],
    old_pool: _DockedPoolMeta,
    new_pool: _DockedPoolMeta,
    *,
    slots: _SlotReservations | None,
    harvest_demand: ReadyHarvestDemand | None,
    raids_taken: int,
    low_taken: int,
    hub_can_hold: bool,
    post_score_fn: Callable[[_AttackEntry, _AttackCandidate], tuple[_AttackCandidate, float]] | None = None,
    net_txh: dict[tuple[int, str], float] | None = None,
) -> tuple[dict[str, _AttackCandidate], bool]:
    """Re-score only targets whose pool key or recycle-floor hold could change after one launch."""
    tut = ctx.tutorial_fight_pending
    min_unchanged = -1
    if not tut and new_pool.cargo:
        min_unchanged = min(
            (nc * cache.tbl.cargo[k] for k, oc in old_pool.cargo.items() if (nc := new_pool.cargo.get(k, 0)) < oc),
            default=10**30,
        )
    rec_f = cache.rules.recycle_floor_48h
    has_harv = bool(
        rec_f > 0.0 and harvest_demand is not None and harvest_demand.ready_slots_by_pid.get(origin_id, 0) > 0
    )
    new_open: dict[str, _AttackCandidate] = {}
    changed = False
    for t in rem_targets:
        prev_c, tm = prev_open[t], cache.targets.get(t)
        if (
            tm is not None
            and not tut
            and not tm.stage0_target
            and not tm.has_defense
            and 0 < tm.loot <= min_unchanged
            and (not has_harv or prev_c.rph >= rec_f - 1e-6 or tm.res_is_zero or prev_c.ships.get("s11", 0) <= 0)
        ):
            new_open[t] = prev_c
            continue
        cand = cache.score_pair(
            ctx,
            origin_id,
            t,
            new_pool,
            slots=slots,
            harvest_demand=harvest_demand,
            raids_taken=raids_taken,
            low_taken=low_taken,
            hub_can_hold=hub_can_hold,
        )
        if cand is not None and post_score_fn is not None:
            cand, net = post_score_fn(cache.targets[t].entry, cand)
            if net_txh is not None:
                net_txh[(origin_id, t)] = net
        safe_ok = True if cand is None or cand.rec is None else cand.rec.combat.safe_to_attack
        if cand is not None and safe_ok and not is_threshold_held(cand):
            new_open[t] = cand
            changed = changed or (cand != prev_c)
        else:
            changed = True
    return new_open, changed


__all__ = ["materialize_raid_candidate", "refresh_open_targets_for_origin"]
