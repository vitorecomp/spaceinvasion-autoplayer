"""72h surge value-gate slot helpers and soft harvest trackers for fleet mission heuristics."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from backend.combat.slot_yardstick import (
    SlotYardstickSnapshot,
    estimate_planned_action_value_inputs,
    evaluate_slot_value_gate,
    format_slot_value_gate_hold_tag,
    format_slot_yardstick_hold_tag,
    is_low_value_flight,
    parse_reason_rph,
    parse_reason_rt_seconds,
)
from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlanetState
from backend.planner._starbase_value_state import compute_state_starbase_value
from backend.planner.heuristics._fleet_context import _FleetContext
from backend.planner.heuristics._fleet_helper_builds import _ColonizeSortKey
from backend.planner.heuristics._fleet_raid_pairs import _AttackWorkPayload
from backend.planner.heuristics._types import PlannedAction


@dataclass(frozen=True)
class NonHarvestTierPlan:
    """Intermediate tier allocations ahead of multi-origin harvest planning."""

    transport_actions: list[PlannedAction]
    tr_res_by_planet: dict[int, int]
    colonize_actions: list[tuple[_ColonizeSortKey, PlannedAction]]
    col_res_by_planet: dict[int, int]
    raid_payloads: Sequence[_AttackWorkPayload]
    low_dispatched: dict[int, int]
    station_actions: list[PlannedAction]
    st_res_by_planet: dict[int, int]


@dataclass
class HarvestSoftTrackers:
    """Mutable per-planet soft capacity trackers shared while assigning RECYCLE/ATTACK items."""

    free_slots: dict[int, int]
    low_slots: dict[int, int]
    s11_docked: dict[int, int]
    high_dispatched: dict[int, int]
    low_ev_dispatched: dict[int, int]


def count_exec_by_pid(actions: Sequence[PlannedAction]) -> dict[int, int]:
    """Count currently executable actions grouped by origin `planet_id`."""
    counts: dict[int, int] = {}
    for act in actions:
        if act.executable_now:
            counts[act.planet_id] = counts.get(act.planet_id, 0) + 1
    return counts


def is_low_value_for_planet(
    yardstick: SlotYardstickSnapshot | None,
    rubble_bypass_low_cap: bool,
    p_obj: PlanetState,
    *,
    kind: str,
    priority: str,
    rph: float,
    is_priority: bool = False,
    reason: str = "",
) -> bool:
    """Return True when legacy `low_cap` treats this candidate as low-value."""
    if yardstick is None or not yardstick.enabled:
        return False
    if rubble_bypass_low_cap and reason.startswith("Rubblefields event:"):
        return False
    col = yardstick.colony_for(p_obj.planet_id)
    if col is None or not col.cap_active:
        return False
    return is_low_value_flight(kind=kind, priority=priority, rph=rph, r_hi=col.R_hi, is_priority=is_priority)


def check_low_value_slot_decision(
    ctx: _FleetContext,
    yardstick: SlotYardstickSnapshot | None,
    rubble_bypass_low_cap: bool,
    p_obj: PlanetState,
    *,
    kind: str,
    priority: str,
    rph: float,
    r_low_meq: float | None = None,
    flight_rt_s: float = 0.0,
    is_priority: bool = False,
    reason: str = "",
    dispatched_high: int = 0,
    dispatched_low: int = 0,
    dispatched_low_or_event: int = 0,
) -> tuple[bool, str | None]:
    """Evaluate 72h surge value gate first when active, else legacy `sigma` `low_cap`."""
    if yardstick is None or not yardstick.enabled:
        return True, None
    is_event = bool(rubble_bypass_low_cap and reason.startswith("Rubblefields event:"))
    if is_event or is_priority or str(priority or "").upper() in ("P0", "P1") or str(kind or "").upper() != "RECYCLE":
        return True, None
    if yardstick.value_gate_table is not None:
        eff_rt_s = flight_rt_s if flight_rt_s > 0.0 else (parse_reason_rt_seconds(reason) or 0.0)
        eff_meq = rph if r_low_meq is None else r_low_meq
        dec = evaluate_slot_value_gate(
            yardstick,
            planet_id=p_obj.planet_id,
            r_low_meq=eff_meq,
            flight_rt_s=eff_rt_s,
            dispatched_high=dispatched_high,
            dispatched_low_or_event=dispatched_low_or_event,
            check_low_value=True,
        )
        if dec.active:
            if dec.permitted:
                return True, None
            tag = format_slot_value_gate_hold_tag(dec.r_low_meq, float(dec.p_need or 0.0), float(dec.r_hi_meq or 0.0))
            return False, tag
    if is_low_value_for_planet(
        yardstick,
        rubble_bypass_low_cap,
        p_obj,
        kind=kind,
        priority=priority,
        rph=rph,
        is_priority=is_priority,
        reason=reason,
    ):
        col_m = yardstick.colony_for(p_obj.planet_id)
        if (
            col_m is not None
            and col_m.cap_active
            and (col_m.low_cap - col_m.in_flight_low - max(0, dispatched_low)) <= 0
        ):
            return False, format_slot_yardstick_hold_tag(col_m.low_cap, ctx.max_slots_for(p_obj))
    return True, None


def check_action_low_value_slot(
    ctx: _FleetContext,
    yardstick: SlotYardstickSnapshot | None,
    rubble_bypass_low_cap: bool,
    p_obj: PlanetState,
    act: PlannedAction,
    *,
    rph: float | None = None,
    is_priority: bool = False,
    dispatched_high: int = 0,
    dispatched_low: int = 0,
    dispatched_low_or_event: int = 0,
) -> tuple[bool, str | None]:
    """Evaluate low-value/value-gate admission for a PlannedAction on `p_obj`."""
    eff_rph = rph if rph is not None else (parse_reason_rph(act.reason) or 0.0)
    eff_meq: float | None = None
    eff_rt_s = parse_reason_rt_seconds(act.reason) or 0.0
    if yardstick is not None and yardstick.value_gate_table is not None:
        eff_meq, act_rt = estimate_planned_action_value_inputs(
            ctx.state, act, yardstick.value_gate_table.resource_weights
        )
        eff_rt_s = act_rt if act_rt > 0.0 else eff_rt_s
    return check_low_value_slot_decision(
        ctx,
        yardstick,
        rubble_bypass_low_cap,
        p_obj,
        kind=act.kind,
        priority=act.priority,
        rph=eff_rph,
        r_low_meq=eff_meq,
        flight_rt_s=eff_rt_s,
        is_priority=is_priority,
        reason=act.reason,
        dispatched_high=dispatched_high,
        dispatched_low=dispatched_low,
        dispatched_low_or_event=dispatched_low_or_event,
    )


def has_soft_low_headroom(
    ctx: _FleetContext,
    yardstick: SlotYardstickSnapshot | None,
    rubble_bypass_low_cap: bool,
    trackers: HarvestSoftTrackers,
    planet: PlanetState,
    *,
    kind: str,
    priority: str,
    rph: float,
    weighted_rph: float | None = None,
    flight_s: float = 0.0,
    is_priority: bool = False,
    reason: str = "",
) -> bool:
    """Return True when soft trackers allow another low-value or event dispatch from `planet`."""
    pid = planet.planet_id
    col = yardstick.colony_for(pid) if yardstick is not None else None
    sigma_disp = (
        max(0, (col.low_cap - col.in_flight_low) - trackers.low_slots[pid])
        if (col is not None and pid in trackers.low_slots)
        else 0
    )
    ok, _ = check_low_value_slot_decision(
        ctx,
        yardstick,
        rubble_bypass_low_cap,
        planet,
        kind=kind,
        priority=priority,
        rph=rph,
        r_low_meq=weighted_rph,
        flight_rt_s=flight_s,
        is_priority=is_priority,
        reason=reason,
        dispatched_high=trackers.high_dispatched.get(pid, 0),
        dispatched_low=sigma_disp,
        dispatched_low_or_event=trackers.low_ev_dispatched.get(pid, 0),
    )
    return ok


def consume_soft_harvest_slot(
    ctx: _FleetContext,
    yardstick: SlotYardstickSnapshot | None,
    rubble_bypass_low_cap: bool,
    free_harvest_slots_n: int,
    trackers: HarvestSoftTrackers,
    planet: PlanetState,
    *,
    kind: str,
    rph: float,
    weighted_rph: float | None = None,
    flight_s: float = 0.0,
    is_priority: bool = False,
    reason: str = "",
) -> bool:
    """Consume one soft harvest slot and update low/event/high trackers on success."""
    if free_harvest_slots_n <= 0 or not has_soft_low_headroom(
        ctx,
        yardstick,
        rubble_bypass_low_cap,
        trackers,
        planet,
        kind=kind,
        priority="P2",
        rph=rph,
        weighted_rph=weighted_rph,
        flight_s=flight_s,
        is_priority=is_priority,
        reason=reason,
    ):
        return False
    pid = planet.planet_id
    if trackers.free_slots.get(pid, 0) > 0:
        trackers.free_slots[pid] -= 1
    if str(kind or "").upper() == "RECYCLE":
        trackers.low_ev_dispatched[pid] = trackers.low_ev_dispatched.get(pid, 0) + 1
    else:
        trackers.high_dispatched[pid] = trackers.high_dispatched.get(pid, 0) + 1
    if (
        pid in trackers.low_slots
        and is_low_value_for_planet(
            yardstick,
            rubble_bypass_low_cap,
            planet,
            kind=kind,
            priority="P2",
            rph=rph,
            is_priority=is_priority,
            reason=reason,
        )
        and trackers.low_slots[pid] > 0
    ):
        trackers.low_slots[pid] -= 1
    return True


def cand_slot_tiers(
    ctx: _FleetContext,
    yardstick: SlotYardstickSnapshot | None,
    rubble_bypass_low_cap: bool,
    free_harvest_slots_n: int,
    trackers: HarvestSoftTrackers,
    planet: PlanetState,
    *,
    can_exec: bool,
    kind: str,
    rph: float,
    weighted_rph: float | None = None,
    flight_s: float = 0.0,
    is_priority: bool = False,
    reason: str = "",
) -> tuple[int, int]:
    """Return `(hard_tier, soft_tier)` preference key `(0=ready, 1=blocked)` for candidate origin ranking."""
    low_ok = has_soft_low_headroom(
        ctx,
        yardstick,
        rubble_bypass_low_cap,
        trackers,
        planet,
        kind=kind,
        priority="P2",
        rph=rph,
        weighted_rph=weighted_rph,
        flight_s=flight_s,
        is_priority=is_priority,
        reason=reason,
    )
    t0 = 0 if (can_exec and free_harvest_slots_n > 0 and low_ok) else 1
    t1 = 0 if (trackers.free_slots.get(planet.planet_id, 0) > 0 and low_ok) else 1
    return t0, t1


def resolve_slot_resource_weights(
    state: GameState | None,
    cfg: StrategyConfig | None = None,
    *,
    existing_plan: Sequence[PlannedAction] = (),
    explicit_weights: Mapping[str, float] | None = None,
    now_ts: float | None = None,
) -> dict[str, float] | None:
    """Resolve explicit weights or active live Starbase weights without mutating `_starbase_value_state`."""
    if explicit_weights is not None:
        return dict(explicit_weights)
    if state is None:
        return None
    sb_val = compute_state_starbase_value(state, cfg, existing_plan=existing_plan, now_ts=now_ts)
    return sb_val.weights.as_mapping() if sb_val.active else None


__all__ = [
    "HarvestSoftTrackers",
    "NonHarvestTierPlan",
    "cand_slot_tiers",
    "check_low_value_slot_decision",
    "consume_soft_harvest_slot",
    "count_exec_by_pid",
    "has_soft_low_headroom",
    "is_low_value_for_planet",
    "resolve_slot_resource_weights",
]
