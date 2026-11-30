"""Final ordered fleet mission assembly and harvest cap helper."""

from __future__ import annotations

from collections.abc import Sequence
import math

from backend.core.config import StrategyConfig
from backend.core.model import GameState
from backend.planner.heuristics._fleet_context import _FleetContext
from backend.planner.heuristics._fleet_harvest import _HarvestSortKey
from backend.planner.heuristics._fleet_helper_builds import _ColonizeSortKey, _ColonySpySortKey
from backend.planner.heuristics._fleet_scan_plan import _next_spiral_scan_action
from backend.planner.heuristics._fleet_targets import _SpySortKey
from backend.planner.heuristics._types import PlannedAction

_KEPT_RAIDS_BEYOND_CAP: int = 3
_KEPT_LOW_YIELD_RAIDS_BEYOND_CAP: int = 2


def _balance_recycle_origins(
    head_items: Sequence[tuple[_HarvestSortKey, PlannedAction]],
    base_idxs: list[int],
) -> list[int]:
    """Swap excess RECYCLEs (> per_origin_cap) only for under-represented origin RECYCLEs of matching readiness."""
    origins_with_work = {act.planet_id for _, act in head_items if act.kind == "RECYCLE"}
    rec_in_base = [i for i in base_idxs if head_items[i][1].kind == "RECYCLE"]
    if len(origins_with_work) <= 1 or len(rec_in_base) <= 3:
        return base_idxs
    per_origin_cap = max(3, math.ceil(len(rec_in_base) / len(origins_with_work)))
    counts: dict[int, int] = {}
    for i in rec_in_base:
        pid = head_items[i][1].planet_id
        counts[pid] = counts.get(pid, 0) + 1
    donors = [i for i in reversed(rec_in_base) if counts.get(head_items[i][1].planet_id, 0) > per_origin_cap]
    if not donors:
        return base_idxs
    base_set = set(base_idxs)
    out_set = set(base_idxs)
    for rep_idx, (_sk, rep_act) in enumerate(head_items):
        if rep_idx in base_set or rep_act.kind != "RECYCLE":
            continue
        rep_pid = rep_act.planet_id
        if counts.get(rep_pid, 0) >= per_origin_cap:
            continue
        donor_idx = next(
            (
                d
                for d in donors
                if d in out_set
                and counts.get(head_items[d][1].planet_id, 0) > per_origin_cap
                and head_items[d][1].executable_now == rep_act.executable_now
            ),
            None,
        )
        if donor_idx is None:
            continue
        d_pid = head_items[donor_idx][1].planet_id
        out_set.remove(donor_idx)
        out_set.add(rep_idx)
        counts[d_pid] -= 1
        counts[rep_pid] = counts.get(rep_pid, 0) + 1
    return sorted(out_set)


def _keep_harvest_actions(
    harvest_actions: Sequence[tuple[_HarvestSortKey, PlannedAction]], harvest_cap: int
) -> list[PlannedAction]:
    """Keep up to `harvest_cap` primary harvest/Spacia actions, plus Stage-0 idle raids on remaining slots."""
    head_items = [item for item in harvest_actions if item[0][0] < 10]
    stage0_items = sorted((item for item in harvest_actions if item[0][0] >= 10), key=lambda item: item[0])
    kept_idxs = _balance_recycle_origins(head_items, list(range(min(harvest_cap, len(head_items)))))
    kept_set = set(kept_idxs)
    kept = [head_items[idx][1] for idx in kept_idxs]
    cut_raids = sorted(
        (
            head_items[idx]
            for idx in range(len(head_items))
            if idx not in kept_set and head_items[idx][1].kind == "ATTACK"
        ),
        key=lambda item: item[0][1:],
    )
    kept.extend(act for _, act in cut_raids[:_KEPT_RAIDS_BEYOND_CAP])
    kept_ids = {id(act) for act in kept}
    low_yield_cut = [
        act
        for _, act in cut_raids
        if id(act) not in kept_ids
        and ("page cost" in str(act.reason or "") or "recycle median" in str(act.reason or ""))
    ]
    kept.extend(low_yield_cut[:_KEPT_LOW_YIELD_RAIDS_BEYOND_CAP])
    if not stage0_items:
        return kept
    stage0_exec = [act for _, act in stage0_items if act.executable_now]
    stage0_holds = [act for _, act in stage0_items if not act.executable_now]
    primary_exec = [act for act in kept if act.executable_now]
    primary_holds = [act for act in kept if not act.executable_now]
    return [*primary_exec, *stage0_exec, *primary_holds, *stage0_holds]


def _has_usable_tutorial_fight_attack(harvest_actions: Sequence[tuple[_HarvestSortKey, PlannedAction]]) -> bool:
    for _, act in harvest_actions:
        if act.kind != "ATTACK":
            continue
        if act.executable_now:
            return True
        rsn_l = str(act.reason or "").lower()
        if "[safe" in rsn_l or "in transit" in rsn_l or "allow_raids=false" in rsn_l or "need stationed" in rsn_l:
            return True
    return False


def _maybe_tutorial_bootstrap_scan(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    spy_actions: Sequence[tuple[_SpySortKey, PlannedAction]],
    harvest_actions: Sequence[tuple[_HarvestSortKey, PlannedAction]],
) -> PlannedAction | None:
    if ctx.tutorial_fight_pending and not _has_usable_tutorial_fight_attack(harvest_actions):
        return _next_spiral_scan_action(state, cfg, ctx)
    if ctx.tutorial_spy_pending and not spy_actions and not harvest_actions:
        return _next_spiral_scan_action(state, cfg, ctx)
    return None


def _assemble_fleet_output(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    *,
    colony_spy_actions: list[tuple[_ColonySpySortKey, PlannedAction]],
    spy_actions: list[tuple[_SpySortKey, PlannedAction]],
    transport_actions: list[PlannedAction],
    colonize_actions: list[tuple[_ColonizeSortKey, PlannedAction]],
    station_actions: list[PlannedAction],
    colony_ship_build_act: PlannedAction | None,
    designated_probe_build_act: PlannedAction | None,
    harvest_actions: list[tuple[_HarvestSortKey, PlannedAction]],
) -> list[PlannedAction]:
    """Assemble final ordered fleet mission actions according to tutorial, tier, and scan fallbacks."""
    if ctx.tutorial_spy_pending and spy_actions:
        spy_actions.sort(key=lambda item: item[0])
        out_tut_spy = [act for _, act in spy_actions[:3]]
        if designated_probe_build_act is not None:
            out_tut_spy.insert(0, designated_probe_build_act)
        if colony_ship_build_act is not None:
            out_tut_spy.insert(0, colony_ship_build_act)
        return out_tut_spy

    tut_boot_scan = _maybe_tutorial_bootstrap_scan(state, cfg, ctx, spy_actions, harvest_actions)

    if (
        transport_actions
        or station_actions
        or colonize_actions
        or colony_spy_actions
        or colony_ship_build_act is not None
        or harvest_actions
    ):
        out_actions: list[PlannedAction] = []
        if colony_spy_actions:
            colony_spy_actions.sort(key=lambda item: item[0])
            out_actions.extend(act for _, act in colony_spy_actions[:2])
        if spy_actions:
            spy_actions.sort(key=lambda item: item[0])
            out_actions.extend(act for _, act in spy_actions[:2])
        if transport_actions:
            out_actions.extend(transport_actions)
        if colonize_actions:
            colonize_actions.sort(key=lambda item: item[0])
            out_actions.extend(act for _, act in colonize_actions)
        if station_actions:
            out_actions.extend(station_actions)
        if colony_ship_build_act is not None:
            out_actions.append(colony_ship_build_act)
        if designated_probe_build_act is not None:
            out_actions.append(designated_probe_build_act)
        if harvest_actions:
            harvest_actions.sort(key=lambda item: item[0])
            harvest_cap = min(12, max(5, 3 * max(len(ctx.pools.attack_planets), len(ctx.pools.recycler_planets), 1)))
            out_actions.extend(_keep_harvest_actions(harvest_actions, harvest_cap))
        if tut_boot_scan is not None:
            out_actions.append(tut_boot_scan)
        return out_actions

    if spy_actions or colony_spy_actions or designated_probe_build_act is not None:
        out_spy_only: list[PlannedAction] = []
        if colony_ship_build_act is not None:
            out_spy_only.append(colony_ship_build_act)
        if designated_probe_build_act is not None:
            out_spy_only.append(designated_probe_build_act)
        if colony_spy_actions:
            colony_spy_actions.sort(key=lambda item: item[0])
            out_spy_only.extend(act for _, act in colony_spy_actions[:3])
        if spy_actions:
            spy_actions.sort(key=lambda item: item[0])
            out_spy_only.extend(act for _, act in spy_actions[:3])
        if tut_boot_scan is not None:
            out_spy_only.append(tut_boot_scan)
        return out_spy_only

    out_tail: list[PlannedAction] = []
    if colony_ship_build_act is not None:
        out_tail.append(colony_ship_build_act)
    if tut_boot_scan is not None:
        out_tail.append(tut_boot_scan)
    return out_tail
