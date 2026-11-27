"""Fleet-slot cooldowns, observed fleet-slot tracking, and hierarchical slot-hold helpers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
import math
import time

from backend.core.config import StrategyConfig
from backend.core.coords import normalize_coords
from backend.core.hostile_alerts import effective_non_escape_slots
from backend.core.model import GameState, PlanetState, PlannedAction, is_in_flight_fleet_job
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._context_init import BridgeConstants
from backend.runtime.bridge._helpers import safe_api_int
from backend.runtime.bridge._helpers_sig import fleet_subrank
from backend.runtime.bridge._ledgers_fleet_holds import (
    _compute_tier_reservations as _compute_tier_reservations_impl,
)
from backend.runtime.bridge._ledgers_fleet_holds import apply_fleet_slot_holds_impl

_FLEET_COOLDOWN_KINDS: frozenset[str] = frozenset(
    {"ATTACK", "ALIEN_ATTACK", "SPY", "TRANSPORT", "STATION", "RECYCLE", "ESCAPE_FLIGHT", "COLONIZE"}
)
_PRIO_RANK: dict[str, int] = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}


def _sort_actions_by_priority(actions: list[PlannedAction]) -> None:
    actions.sort(
        key=lambda act: (
            _PRIO_RANK.get(act.priority, 9),
            -1 if act.kind == "ALERT_HOSTILE" else (0 if act.executable_now else 1),
            fleet_subrank(act),
        )
    )


def get_fleet_slot_cooldowns(ctx: BridgeContext) -> dict[str, float]:
    """Return active per-planet fleet-slot cooldowns in remaining seconds, pruning expired entries."""
    now_m = time.monotonic()
    active: dict[str, float] = {}
    expired: list[int] = []
    for pid, until_m in list(ctx.fleet_slot_cooldown_until.items()):
        if not isinstance(until_m, (int, float)) or isinstance(until_m, bool) or not math.isfinite(until_m):
            expired.append(pid)
            continue
        rem = float(until_m) - now_m
        if rem > 0.0:
            active[str(int(pid))] = round(rem, 2)
        else:
            expired.append(pid)
    for pid in expired:
        ctx.fleet_slot_cooldown_until.pop(pid, None)
    return active


def apply_fleet_slot_cooldowns(
    ctx: BridgeContext,
    actions: list[PlannedAction],
    *,
    re_sort_priority: bool = False,
) -> list[PlannedAction]:
    """Mark fleet actions on slot-cooldown planets non-executable with a hold suffix."""
    active_cd = get_fleet_slot_cooldowns(ctx)
    if not active_cd or not actions:
        return actions
    busy_pids = {int(k) for k in active_cd}
    hold_suffix = " [Hold: fleet slots busy / returning]"
    changed = False
    out: list[PlannedAction] = []
    for act in actions:
        if act.kind in _FLEET_COOLDOWN_KINDS and act.planet_id in busy_pids:
            cur_reason = str(act.reason or "")
            new_reason = (
                cur_reason if "[Hold: fleet slots busy / returning]" in cur_reason else f"{cur_reason}{hold_suffix}"
            )
            if act.executable_now or new_reason != cur_reason:
                changed = True
                out.append(replace(act, executable_now=False, reason=new_reason))
                continue
        out.append(act)
    if changed and re_sort_priority:
        _sort_actions_by_priority(out)
    return out


def max_fleet_slots_for_planet(ctx: BridgeContext, planet: PlanetState | None) -> int:
    """Return physical max concurrent fleet slots for `planet` using live observations when available."""
    if planet is None:
        return 1
    b10_lvl = max(0, planet.building_level(10))
    obs_pair = ctx.observed_fleet_slots_by_pid.get(int(planet.planet_id))
    if obs_pair is not None and obs_pair[0] == b10_lvl:
        return max(0, int(obs_pair[1]))
    if ctx.observed_fleet_slot_base_offset is not None:
        return max(0, b10_lvl + int(ctx.observed_fleet_slot_base_offset))
    return 1 + b10_lvl


def planner_max_fleet_slots_for_planet(
    ctx: BridgeContext, planet: PlanetState | None, *, state: GameState | None = None
) -> int:
    """Return usable non-escape fleet slots for `planet` (reserving P0/starbase escape slot(s))."""
    if state is not None:
        eff_state: GameState | None = state
    else:
        try:
            eff_state = ctx.last_state
        except AttributeError:
            eff_state = None
    try:
        col_res = max(0, safe_api_int(ctx.strategy_config.colony_escape_reserved_slots, 1))
    except AttributeError:
        col_res = 1
    return effective_non_escape_slots(
        max_fleet_slots_for_planet(ctx, planet), planet, state=eff_state, colony_reserved=col_res
    )


def observed_fleet_slot_limits(ctx: BridgeContext, state: GameState) -> dict[str, int]:
    """Return the fleet slots per planet id as the game reported them, for the planner.

    Empty until a fleet page has been read, so that the planner keeps the same fallback as
    `max_fleet_slots_for_planet`. Keys are strings because the state travels as JSON.
    """
    if ctx.observed_fleet_slot_base_offset is None and not ctx.observed_fleet_slots_by_pid:
        return {}
    return {str(int(p.planet_id)): max_fleet_slots_for_planet(ctx, p) for p in state.planets}


def record_observed_fleet_slots(
    ctx: BridgeContext,
    planet: PlanetState | None,
    available: int | None,
) -> None:
    """Record live observed free/total fleet slots on `planet` and infer base-offset when possible."""
    if planet is None or available is None or isinstance(available, bool):
        return
    avail_i = safe_api_int(available, -1)
    if avail_i < 0:
        return
    pid_i = int(planet.planet_id)
    b10_lvl = max(0, planet.building_level(10))
    changed = False
    if pid_i > 0 and ctx.observed_fleet_slots_by_pid.get(pid_i) != (b10_lvl, avail_i):
        ctx.observed_fleet_slots_by_pid[pid_i] = (b10_lvl, avail_i)
        changed = True
    if b10_lvl >= 1 and avail_i in (b10_lvl, b10_lvl + 1):
        new_off = avail_i - b10_lvl
        if ctx.observed_fleet_slot_base_offset != new_off:
            ctx.observed_fleet_slot_base_offset = new_off
            changed = True
    if changed:
        ctx.invalidate_dashboard_cache()


def compute_fleet_slot_busy_cooldown_s(state: GameState, planet: PlanetState | None) -> float:
    """Estimate cooldown duration until the earliest in-flight fleet on `planet` frees a slot."""
    if planet is None:
        return BridgeConstants.FLEET_SLOT_COOLDOWN_S
    norm_p = normalize_coords(planet.coords)
    earliest_rem: float | None = None
    for q in state.active_queues:
        if not is_in_flight_fleet_job(q):
            continue
        q_orig = normalize_coords(q.origin_coords)
        if q_orig and norm_p and q_orig != norm_p:
            continue
        rem_s = q.remaining_seconds
        if isinstance(rem_s, (int, float)) and not isinstance(rem_s, bool) and math.isfinite(rem_s) and rem_s > 0.0:
            if earliest_rem is None or float(rem_s) < earliest_rem:
                earliest_rem = float(rem_s)
    if earliest_rem is not None:
        return max(30.0, min(earliest_rem + 2.0, 1800.0))
    return BridgeConstants.FLEET_SLOT_COOLDOWN_S


def _compute_tier_reservations(
    ctx: BridgeContext,
    actions: list[PlannedAction],
    planets_by_id: Mapping[int, PlanetState],
    default_p: PlanetState,
    eff_cfg: StrategyConfig,
    spy_res_by_pid: Mapping[int, int],
) -> tuple[dict[int, int], dict[int, int], dict[int, int]]:
    return _compute_tier_reservations_impl(
        ctx,
        actions,
        planets_by_id,
        default_p,
        eff_cfg,
        spy_res_by_pid,
        usable_slots_fn=planner_max_fleet_slots_for_planet,
    )


def apply_fleet_slot_holds(
    ctx: BridgeContext,
    state: GameState,
    actions: list[PlannedAction],
    *,
    cfg: StrategyConfig | None = None,
    re_sort_priority: bool = False,
) -> list[PlannedAction]:
    """Enforce per-planet fleet slot reservations (Colonize and large raid, Spy, Transport, Station, Raid)."""
    return apply_fleet_slot_holds_impl(
        ctx,
        state,
        actions,
        cfg=cfg,
        re_sort_priority=re_sort_priority,
        phys_slots_fn=max_fleet_slots_for_planet,
        usable_slots_fn=lambda c, p: planner_max_fleet_slots_for_planet(c, p, state=state),
        sort_actions_fn=_sort_actions_by_priority,
    )
