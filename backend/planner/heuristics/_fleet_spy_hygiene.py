"""Soft 24h SPY budget, quiet-hours holding, and occupied target hygiene checks."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace

from backend.core.spy_hygiene import (
    check_hostile_target_precheck,
    check_spy_probe_hygiene,
    extract_recent_spy_launch_map,
    soft_spy_budget_24h,
)
from backend.planner.heuristics._common import _safe_strategy_int
from backend.planner.heuristics._fleet_context import _FleetContext, _TargetSlot
from backend.planner.heuristics._types import PlannedAction

_RawSpyEntry = tuple[int, int, int, float, float, str, PlannedAction]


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
