"""Final ordered fleet mission assembly and harvest cap helper."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Sequence
import threading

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
_CANDIDATE_CACHE_MAX: int = 32
_CANDIDATE_LOCK = threading.RLock()
_HARVEST_CANDIDATES: OrderedDict[tuple[object, ...], dict[str, int]] = OrderedDict()


def _candidate_state_key(state: GameState) -> tuple[object, ...]:
    ts = float(getattr(state, "collected_at", 0.0) or getattr(state, "timestamp", 0.0) or 0.0)
    p_sig = tuple((int(p.planet_id), str(p.coords or "")) for p in (state.planets or ()))
    return (
        int(state.universe_id),
        round(ts, 3),
        p_sig,
        len(state.raid_targets or ()),
        len(state.active_queues or ()),
    )


def _record_harvest_candidates(
    state: GameState,
    harvest_actions: Sequence[tuple[_HarvestSortKey, PlannedAction]],
    harvest_cap: int,
) -> None:
    counts = {
        "recycle_total": sum(1 for _, act in harvest_actions if act.kind == "RECYCLE"),
        "recycle_ready": sum(1 for _, act in harvest_actions if act.kind == "RECYCLE" and act.executable_now),
        "attack_total": sum(1 for _, act in harvest_actions if act.kind == "ATTACK"),
        "attack_ready": sum(1 for _, act in harvest_actions if act.kind == "ATTACK" and act.executable_now),
        "harvest_cap": max(0, int(harvest_cap)),
    }
    key = _candidate_state_key(state)
    with _CANDIDATE_LOCK:
        _HARVEST_CANDIDATES[key] = counts
        _HARVEST_CANDIDATES.move_to_end(key)
        while len(_HARVEST_CANDIDATES) > _CANDIDATE_CACHE_MAX:
            _HARVEST_CANDIDATES.popitem(last=False)


def get_harvest_candidate_counts(state: GameState) -> dict[str, int] | None:
    """Return pre-cap `(RECYCLE, ATTACK)` candidate counts from the last fleet assembly on `state`."""
    key = _candidate_state_key(state)
    with _CANDIDATE_LOCK:
        found = _HARVEST_CANDIDATES.get(key)
        return dict(found) if found is not None else None


def _keep_harvest_actions(
    harvest_actions: Sequence[tuple[_HarvestSortKey, PlannedAction]], harvest_cap: int
) -> list[PlannedAction]:
    """Keep the first `harvest_cap` harvest actions, plus the best raids the cap would cut."""
    kept = [act for _, act in harvest_actions[:harvest_cap]]
    cut_raids = sorted(
        (item for item in harvest_actions[harvest_cap:] if item[1].kind == "ATTACK"),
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
    return kept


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
        harvest_cap = min(12, max(5, 3 * max(len(ctx.pools.attack_planets), len(ctx.pools.recycler_planets), 1)))
        if harvest_actions:
            harvest_actions.sort(key=lambda item: item[0])
            _record_harvest_candidates(state, harvest_actions, harvest_cap)
            # Bounds emitted harvest rows to match Commander's per-tick `--max-actions 10` loop & page budget.
            out_actions.extend(_keep_harvest_actions(harvest_actions, harvest_cap))
        else:
            _record_harvest_candidates(state, (), harvest_cap)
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
