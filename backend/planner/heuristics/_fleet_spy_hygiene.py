"""Soft 24h SPY budget, quiet-hours holding, and occupied target hygiene checks."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import TypeVar

from backend.combat.target_discovery import (
    apply_discovery_cap_and_quiet,
    order_discovery_targets_by_system,
    order_spy_system_clusters_with_budget,
)
from backend.core.full_events import is_full_events_priority_action
from backend.core.hostile_alerts import escape_hold_target_label
from backend.core.spy_hygiene import (
    check_hostile_target_precheck,
    check_spy_probe_hygiene,
    extract_recent_spy_launch_map,
    soft_spy_budget_24h,
)
from backend.core.standing_save_slots import append_standing_save_relaunch_hold
from backend.planner.heuristics._common import _safe_strategy_int
from backend.planner.heuristics._fleet_context import _FleetContext, _TargetSlot
from backend.planner.heuristics._fleet_helper_builds import _ColonySpySortKey
from backend.planner.heuristics._types import PlannedAction

_RawSpyEntry = tuple[int, int, int, float, float, str, PlannedAction]
_SpyTriple = tuple[float, str, PlannedAction]
_SpySortKey = tuple[int, int, float, str]
_KT = TypeVar("_KT", _SpySortKey, _ColonySpySortKey)


def _gate_strict_spy_list(
    entries: list[tuple[_KT, PlannedAction]],
    ctx: _FleetContext,
    res_spy_cfg: int,
    spy_dispatch_by_pid: dict[int, int],
    *,
    full_events_mode: bool = False,
    cfg: object | None = None,
) -> list[tuple[_KT, PlannedAction]]:
    gated_out: list[tuple[_KT, PlannedAction]] = []
    for sk_s, act_s in entries:
        p_sp = ctx.planet_by_id.get(act_s.planet_id, ctx.pools.origin)
        max_c, save_r = ctx.max_slots_for(p_sp), ctx.save_res_for(p_sp)
        phys_max = ctx.physical_max_slots_for(p_sp)
        spy_cap = min(max(0, max_c - save_r), res_spy_cfg)
        used_all = ctx.used_slots_for(p_sp) + spy_dispatch_by_pid.get(p_sp.planet_id, 0)
        spy_used = ctx.used_spy_slots_for(p_sp) + spy_dispatch_by_pid.get(p_sp.planet_id, 0)
        if act_s.executable_now:
            if used_all >= max_c:
                rsn_s = act_s.reason
                if max_c < phys_max and used_all < phys_max:
                    lbl = escape_hold_target_label(p_sp, state=ctx.state, physical_slots=phys_max)
                    if f"reserved for {lbl.lower()}" not in rsn_s.lower():
                        rsn_s += f" [Hold: Fleet slot reserved for {lbl} ({used_all}/{phys_max} in flight, 1 reserved)]"
                elif "in flight" not in rsn_s.lower() and "in transit" not in rsn_s.lower():
                    rsn_s += f" [Hold: Fleet slots full ({used_all}/{phys_max} in flight)]"
                gated_out.append(((1, sk_s[1], sk_s[2], sk_s[3]), replace(act_s, executable_now=False, reason=rsn_s)))
                continue
            if save_r > 0 and used_all >= max_c - save_r:
                rsn_s = append_standing_save_relaunch_hold(act_s.reason, used_all, max_c, save_r)
                gated_out.append(((1, sk_s[1], sk_s[2], sk_s[3]), replace(act_s, executable_now=False, reason=rsn_s)))
                continue
            is_ev_spy = full_events_mode and is_full_events_priority_action(
                act_s, state=ctx.state, config=cfg, now_ts=ctx.ref_now
            )
            if not is_ev_spy and spy_used >= spy_cap:
                rsn_s = act_s.reason
                if "restricted to reserved" not in rsn_s.lower():
                    rsn_s += f" [Hold: Spy restricted to reserved slot(s) ({spy_used}/{spy_cap} spy slots used)]"
                gated_out.append(((1, sk_s[1], sk_s[2], sk_s[3]), replace(act_s, executable_now=False, reason=rsn_s)))
                continue
            spy_dispatch_by_pid[p_sp.planet_id] = spy_dispatch_by_pid.get(p_sp.planet_id, 0) + 1
        gated_out.append((sk_s, act_s))
    return gated_out


def apply_strict_spy_slot_gating(
    ctx: _FleetContext,
    res_spy_cfg: int,
    spy_only_res: bool,
    colony_spy_actions: list[tuple[_ColonySpySortKey, PlannedAction]],
    spy_actions: list[tuple[_SpySortKey, PlannedAction]],
    *,
    full_events_mode: bool = False,
    cfg: object | None = None,
) -> tuple[list[tuple[_ColonySpySortKey, PlannedAction]], list[tuple[_SpySortKey, PlannedAction]]]:
    """Enforce `spy_reserved_slots_only` (bypassed for event spies under Full Events while keeping escape/save)."""
    if not spy_only_res:
        return colony_spy_actions, spy_actions
    colony_spy_actions.sort(key=lambda item: item[0])
    spy_actions.sort(key=lambda item: item[0])
    spy_dispatch_by_pid: dict[int, int] = {}
    if full_events_mode:
        gated_spies = _gate_strict_spy_list(
            spy_actions, ctx, res_spy_cfg, spy_dispatch_by_pid, full_events_mode=True, cfg=cfg
        )
        gated_col = _gate_strict_spy_list(
            colony_spy_actions, ctx, res_spy_cfg, spy_dispatch_by_pid, full_events_mode=True, cfg=cfg
        )
        return gated_col, gated_spies
    return (
        _gate_strict_spy_list(colony_spy_actions, ctx, res_spy_cfg, spy_dispatch_by_pid),
        _gate_strict_spy_list(spy_actions, ctx, res_spy_cfg, spy_dispatch_by_pid),
    )


def prioritize_event_spy_entries(
    entries: list[_RawSpyEntry],
    *,
    full_events_mode: bool,
    state: object | None = None,
    config: object | None = None,
    now_ts: float | None = None,
) -> list[_RawSpyEntry]:
    """Stable-sort Spacia/event spy entries strictly ahead of non-event spies when Full Events is on."""
    if not full_events_mode or len(entries) <= 1:
        return entries
    return sorted(
        entries,
        key=lambda x: 0 if is_full_events_priority_action(x[6], state=state, config=config, now_ts=now_ts) else 1,
    )


def prioritize_event_spy_triples(
    triples: list[_SpyTriple],
    *,
    full_events_mode: bool,
    state: object | None = None,
    config: object | None = None,
    now_ts: float | None = None,
) -> list[_SpyTriple]:
    """Stable-sort Spacia/event spy triples ahead of non-event spies when Full Events is on."""
    if not full_events_mode or len(triples) <= 1:
        return triples
    return sorted(
        triples,
        key=lambda x: 0 if is_full_events_priority_action(x[2], state=state, config=config, now_ts=now_ts) else 1,
    )


def merge_spy_entries_with_budget(
    unspied_spies: list[_RawSpyEntry],
    respy_spies: list[_RawSpyEntry],
    *,
    ctx: _FleetContext,
    cfg: object,
    full_events_mode: bool,
    recent_u: int,
    recent_r: int,
    spies_used_1h: int,
    spies_cap: int,
    quiet_active: bool,
    quiet_window: str,
    paused_ref: bool,
    paused_until_ts: float,
    ref_streak: int,
    raids_24h: int,
) -> list[tuple[_SpySortKey, PlannedAction]]:
    """Order, budget-gate, cluster, and event-prioritize discovery and re-spy actions."""
    by_system_unspied = prioritize_event_spy_entries(
        order_discovery_targets_by_system(unspied_spies),
        full_events_mode=full_events_mode,
        state=ctx.state,
        config=cfg,
        now_ts=ctx.ref_now,
    )
    unspied_exec, unspied_hold = apply_discovery_cap_and_quiet(
        by_system_unspied,
        spies_used_1h=spies_used_1h,
        spies_cap=spies_cap,
        quiet_active=quiet_active,
        tutorial_spy_pending=ctx.tutorial_spy_pending,
        paused_refusals=paused_ref,
        paused_until_ts=paused_until_ts,
        consecutive_refusals=ref_streak,
    )
    respy_exec_raw = prioritize_event_spy_entries(
        sorted((x for x in respy_spies if x[0] == 0), key=lambda x: (-x[4], x[3], x[5])),
        full_events_mode=full_events_mode,
        state=ctx.state,
        config=cfg,
        now_ts=ctx.ref_now,
    )
    respy_hold_raw = prioritize_event_spy_entries(
        sorted((x for x in respy_spies if x[0] != 0), key=lambda x: (-x[4], x[3], x[5])),
        full_events_mode=full_events_mode,
        state=ctx.state,
        config=cfg,
        now_ts=ctx.ref_now,
    )
    respy_exec, respy_hold = apply_respy_budget_and_quiet(
        respy_exec_raw,
        respy_hold_raw,
        quiet_active=quiet_active,
        quiet_window=quiet_window,
        tutorial_spy_pending=ctx.tutorial_spy_pending,
        recent_u=recent_u,
        recent_r=recent_r,
        planned_unspied_exec=len(unspied_exec),
        raids_24h=raids_24h,
    )
    exec_triples = prioritize_event_spy_triples(
        order_spy_system_clusters_with_budget(
            [(*x[:6], (x[3], x[5], x[6])) for x in unspied_exec],
            [(x[3], x[5], x[6]) for x in respy_exec],
            recent_unspied_24h=recent_u,
            recent_respy_24h=recent_r,
        ),
        full_events_mode=full_events_mode,
        state=ctx.state,
        config=cfg,
        now_ts=ctx.ref_now,
    )
    hold_triples = prioritize_event_spy_triples(
        order_spy_system_clusters_with_budget(
            [(*x[:6], (x[3], x[5], x[6])) for x in unspied_hold],
            [(x[3], x[5], x[6]) for x in respy_hold],
            recent_unspied_24h=recent_u,
            recent_respy_24h=recent_r,
        ),
        full_events_mode=full_events_mode,
        state=ctx.state,
        config=cfg,
        now_ts=ctx.ref_now,
    )
    return [
        ((0 if act.executable_now else 1, idx, s10_s, nc), act)
        for idx, (s10_s, nc, act) in enumerate(exec_triples + hold_triples)
    ]


def apply_respy_budget_and_quiet(
    respy_exec: list[_RawSpyEntry],
    respy_hold: list[_RawSpyEntry],
    *,
    quiet_active: bool,
    quiet_window: str,
    tutorial_spy_pending: bool,
    recent_u: int,
    recent_r: int,
    planned_unspied_exec: int,
    raids_24h: int,
) -> tuple[list[_RawSpyEntry], list[_RawSpyEntry]]:
    """Apply operator quiet hours and soft 24h `SPY` cap to `respy_spies`."""
    if not respy_exec:
        return respy_exec, respy_hold
    held_extra: list[_RawSpyEntry] = []
    if quiet_active and not tutorial_spy_pending:
        suffix = f" [Hold: Quiet hours UTC ({quiet_window or 'active'})]"
        for hold, tag, prio, s10_s, score, nc, act in respy_exec:
            held_act = replace(act, executable_now=False, reason=f"{act.reason}{suffix}")
            held_extra.append((1 if hold == 0 else hold, tag, prio, s10_s, score, nc, held_act))
        return [], sorted([*respy_hold, *held_extra], key=lambda x: (-x[4], x[3], x[5]))
    soft_cap = soft_spy_budget_24h(raids_24h)
    used_before = max(0, recent_u) + max(0, recent_r) + max(0, planned_unspied_exec)
    rem_slots = max(0, soft_cap - used_before)
    if len(respy_exec) <= rem_slots:
        return respy_exec, respy_hold
    kept = respy_exec[:rem_slots]
    used_total = used_before + len(kept)
    suffix = f" [Hold: Soft 24h SPY budget ({used_total}/{soft_cap} for {raids_24h} raids)]"
    for hold, tag, prio, s10_s, score, nc, act in respy_exec[rem_slots:]:
        held_act = replace(act, executable_now=False, reason=f"{act.reason}{suffix}")
        held_extra.append((1 if hold == 0 else hold, tag, prio, s10_s, score, nc, held_act))
    return kept, sorted([*respy_hold, *held_extra], key=lambda x: (-x[4], x[3], x[5]))


def is_occupied_spy_blocked_by_hygiene(
    raw: Mapping[str, object],
    norm_coords: str,
    slot: _TargetSlot,
    *,
    spied_ts: float,
    is_spacia: bool,
    status_color: str,
    ctx: _FleetContext,
    recent_launches: Mapping[str, float] | None = None,
) -> bool:
    """Return True if an occupied target should not emit a `SPY` action due to hygiene or eligibility rules."""
    eff_recent = recent_launches if recent_launches is not None else extract_recent_spy_launch_map(ctx.stats_sources)
    if (
        check_spy_probe_hygiene(
            coords=norm_coords,
            in_flight=(norm_coords in ctx.in_flight_spy_coords),
            last_spied_ts=spied_ts,
            last_spy_launch_ts=eff_recent.get(norm_coords, 0.0),
            now_ts=ctx.ref_now,
        )
        is not None
    ):
        return True
    if ctx.tutorial_spy_pending:
        return False
    tgt_inactive = bool(raw.get("is_inactive", False) or status_color == "yellow")
    raw_pts = raw.get("points")
    tgt_pts = _safe_strategy_int(raw_pts, -1) if raw_pts is not None else None
    if tgt_pts is not None and tgt_pts < 0:
        tgt_pts = None
    if (
        check_hostile_target_precheck(
            kind="SPY",
            target_coords=norm_coords,
            own_newbie_protection=bool(ctx.state.newbie_protection),
            own_points=ctx.state.account_points,
            target_status_color=status_color,
            target_is_inactive=tgt_inactive,
            target_is_spacia=is_spacia,
            target_points=tgt_pts,
            target_owner=slot.owner,
            target_planet_name=slot.name,
        )
        is not None
    ):
        return True
    return not ctx.bash_tracker.can_attack(
        norm_coords, is_inactive=tgt_inactive, is_spacia=is_spacia, timestamp=ctx.ref_now
    )
