"""Stage-0 inactive raid slot accounting and leftover idle-slot planning helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace

from backend.combat.flight import parse_station_ships_spec
from backend.combat.scanner import resolve_home_galaxy
from backend.core.config import StrategyConfig
from backend.core.model import GameState
from backend.core.raid_ships import parse_raid_fleet_note
from backend.planner.heuristics._fleet_context import _AttackEntry, _FleetContext
from backend.planner.heuristics._fleet_harvest import _assign_attack_item, _HarvestSortKey
from backend.planner.heuristics._fleet_raid_pairs import plan_raid_pairs
from backend.planner.heuristics._fleet_raid_rules import is_stage0_entry
from backend.planner.heuristics._fleet_slots import _SlotReservations
from backend.planner.heuristics._types import PlannedAction


def collect_committed_s3_and_harvest_slots(
    *,
    harvest_actions: Sequence[tuple[_HarvestSortKey, PlannedAction]],
    transport_actions: Sequence[PlannedAction],
    station_actions: Sequence[PlannedAction],
) -> tuple[dict[int, int], dict[int, int]]:
    """Return `(harvest_slots_by_pid, used_s3_by_pid)` consumed by higher-rank planned tiers."""
    harvest_slots: dict[int, int] = {}
    used_s3: dict[int, int] = {}
    for _, act in harvest_actions:
        if not act.executable_now:
            continue
        harvest_slots[act.planet_id] = harvest_slots.get(act.planet_id, 0) + 1
        s3_cnt = parse_raid_fleet_note(act.reason).get("s3", 0)
        if s3_cnt > 0:
            used_s3[act.planet_id] = used_s3.get(act.planet_id, 0) + s3_cnt
    for act in (*transport_actions, *station_actions):
        if not act.executable_now:
            continue
        s3_cnt = max(
            parse_station_ships_spec(act.reason).get("s3", 0),
            parse_raid_fleet_note(act.reason).get("s3", 0),
        )
        if s3_cnt > 0:
            used_s3[act.planet_id] = used_s3.get(act.planet_id, 0) + s3_cnt
    return harvest_slots, used_s3


def partition_stage0_entries(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    attack_entries: Sequence[_AttackEntry],
) -> tuple[list[_AttackEntry], list[_AttackEntry]]:
    """Split attack candidates into `(primary_entries, stage0_entries)` without displacing primary ranks."""
    home_gal = resolve_home_galaxy(state)
    primary = [
        e
        for e in attack_entries
        if not is_stage0_entry(e, cfg, home_galaxy=home_gal, tutorial_fight_pending=ctx.tutorial_fight_pending)
    ]
    stage0 = [
        e
        for e in attack_entries
        if is_stage0_entry(e, cfg, home_galaxy=home_gal, tutorial_fight_pending=ctx.tutorial_fight_pending)
    ]
    return primary, stage0


def plan_stage0_inactive_actions(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    slots: _SlotReservations,
    stage0_entries: Sequence[_AttackEntry],
    *,
    harvest_actions: Sequence[tuple[_HarvestSortKey, PlannedAction]],
    transport_actions: Sequence[PlannedAction],
    station_actions: Sequence[PlannedAction],
    low_dispatched: dict[int, int],
    resource_weights: Mapping[str, float] | None = None,
) -> list[tuple[_HarvestSortKey, PlannedAction]]:
    """Plan Stage-0 home-galaxy undefended yellow raids strictly on remaining idle slots & docked s3."""
    if not stage0_entries:
        return []
    exec_harvest_slots, used_s3 = collect_committed_s3_and_harvest_slots(
        harvest_actions=harvest_actions,
        transport_actions=transport_actions,
        station_actions=station_actions,
    )
    payloads = plan_raid_pairs(
        state,
        cfg,
        ctx,
        stage0_entries,
        slots=slots,
        resource_weights=resource_weights,
        extra_used_slots=exec_harvest_slots,
        extra_low_taken=low_dispatched,
        docked_s3_used_by_pid=used_s3,
    )
    rem_free = {
        p.planet_id: max(0, slots.free_harvest_slots(ctx, p) - exec_harvest_slots.get(p.planet_id, 0))
        for p in state.planets
    }
    rem_low = {
        p.planet_id: r
        for p in state.planets
        if (r := slots.free_low_slots(ctx, p, dispatched_low=low_dispatched.get(p.planet_id, 0))) is not None
    }
    stage0_actions: list[tuple[_HarvestSortKey, PlannedAction]] = []
    for payload in sorted(
        payloads, key=lambda p: (-p.candidates[0].priced_rph, -p.candidates[0].total_res, p.norm_coords)
    ):
        cand_best = payload.candidates[0]
        pid_c = cand_best.planet.planet_id
        cand_adj = cand_best
        if cand_best.can_exec and (rem_free.get(pid_c, 0) <= 0 or (pid_c in rem_low and rem_low[pid_c] <= 0)):
            cand_adj = replace(cand_best, can_exec=False, hold_slots=True, large=False)
        sk, act = _assign_attack_item(cfg, ctx, slots, rem_free, rem_low, replace(payload, candidates=[cand_adj]))
        if act.executable_now:
            pid = act.planet_id
            if slots.is_low_value_for(
                ctx.planet_by_id.get(pid, ctx.pools.origin),
                kind=act.kind,
                priority=act.priority,
                rph=cand_best.rph,
                is_priority=False,
                reason=act.reason,
            ):
                low_dispatched[pid] = low_dispatched.get(pid, 0) + 1
        # Stage-0 sort tiers (>=10) stay distinct from primary harvest tiers (<10) until final assembly.
        stage0_actions.append(((10 if act.executable_now else 11, sk[1], sk[2], sk[3]), act))
    return stage0_actions


def append_stage0_idle_raids(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    slots: _SlotReservations,
    stage0_entries: Sequence[_AttackEntry],
    *,
    harvest_actions: list[tuple[_HarvestSortKey, PlannedAction]],
    transport_actions: Sequence[PlannedAction],
    station_actions: Sequence[PlannedAction],
    low_dispatched: dict[int, int],
    resource_weights: Mapping[str, float] | None,
) -> None:
    """Append leftover idle-slot Stage-0 inactive raids after primary harvests and Spacia."""
    if not stage0_entries:
        return
    harvest_actions.extend(
        plan_stage0_inactive_actions(
            state,
            cfg,
            ctx,
            slots,
            stage0_entries,
            harvest_actions=harvest_actions,
            transport_actions=transport_actions,
            station_actions=station_actions,
            low_dispatched=low_dispatched,
            resource_weights=resource_weights,
        )
    )


__all__ = [
    "append_stage0_idle_raids",
    "collect_committed_s3_and_harvest_slots",
    "partition_stage0_entries",
    "plan_stage0_inactive_actions",
]
