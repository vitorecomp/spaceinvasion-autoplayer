"""Shared non-escape hub slot reservation helper for standing starbase save relaunches."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace
import math
import time

from backend.core._hostile_slots import DEFAULT_COLONY_ESCAPE_RESERVED_SLOTS, effective_non_escape_slots
from backend.core._standing_save_inspect import inspect_in_flight_starbase_saves
from backend.core.action_priority import is_own_planet_high_value_recycle
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.colony_escape_reserve import is_p1_colony_escape_reserve_station
from backend.core.config import StrategyConfig
from backend.core.coords import normalize_coords
from backend.core.full_events import is_full_events_priority_action
from backend.core.hostile_alerts import starbase_count
from backend.core.hub_drain import is_hub_surplus_recycler_station, resolve_fleet_tier_hold
from backend.core.model import GameState, PlanetState, PlannedAction
from backend.core.raid_slots import is_large_raid
from backend.core.standing_save import STARBASE_SAVE_DEFAULT_MIN_DOCKED, is_standing_save_action

STANDING_SAVE_MAX_SLOTS_PER_PLANET: int = 2
STANDING_SAVE_RELAUNCH_HOLD_WINDOW_SECONDS: float = 900.0
STANDING_SAVE_RELAUNCH_HOLD_MARKER: str = "slot held for the standing-save relaunch"
STANDING_SAVE_BRIDGE_CLOCK_LAG_SECONDS: float = 600.0


def resolve_standing_save_bridge_now_ts(state: GameState | None, *, now_ts: float | None = None) -> float:
    """Resolve current timestamp using wall clock for fresh live bridge snapshots and `state.timestamp` for replays."""
    if now_ts is not None and math.isfinite(float(now_ts)) and float(now_ts) > 0.0:
        return float(now_ts)
    wall_now = time.time()
    st_ts = coerce_finite_float(getattr(state, "timestamp", 0.0), 0.0) if state is not None else 0.0
    if st_ts <= 0.0:
        return wall_now
    if 0.0 <= (wall_now - st_ts) <= STANDING_SAVE_BRIDGE_CLOCK_LAG_SECONDS:
        return wall_now
    return st_ts


def format_standing_save_relaunch_hold_tag(used_slots: int, max_slots: int, reserved: int = 1) -> str:
    """Return canonical `[Hold: ...]` tag holding a non-escape slot for the standing-save relaunch."""
    return (
        f"[Hold: Slot held for the standing-save relaunch "
        f"({max(0, int(used_slots))}/{max(0, int(max_slots))} in flight, {max(1, int(reserved))} reserved)]"
    )


def format_standing_save_relaunch_abort_msg(coords: object, used_slots: int, phys_slots: int) -> str:
    """Return canonical execution preflight abort message for a relaunch-held fleet slot."""
    norm_c = normalize_coords(str(coords or "")) or str(coords or "").strip()
    return (
        f"Aborted: slot held for the standing-save relaunch on [{norm_c}] "
        f"({max(0, int(used_slots))}/{max(0, int(phys_slots))} in flight)."
    )


def append_standing_save_relaunch_hold(reason: str, used_slots: int, max_slots: int, save_res: int = 1) -> str:
    """Append canonical standing-save relaunch hold suffix to `reason` when not already present."""
    cur = str(reason or "")
    if STANDING_SAVE_RELAUNCH_HOLD_MARKER in cur.lower():
        return cur
    tag = format_standing_save_relaunch_hold_tag(used_slots, max_slots, save_res)
    return f"{cur} {tag}".strip() if cur else tag


def standing_save_relaunch_reserved_slots(
    state: GameState | None,
    planet: PlanetState | None,
    cfg: StrategyConfig | None,
    *,
    now_ts: float | None = None,
    physical_slots: int | None = None,
    colony_reserved: int = DEFAULT_COLONY_ESCAPE_RESERVED_SLOTS,
) -> int:
    """Hold 1 extra non-escape slot from 15m before a standing-save return or while `s16` wait docked to save."""
    if state is None or planet is None or cfg is None:
        return 0
    if not bool(getattr(cfg, "allow_fleetsave", False)) or not bool(
        getattr(cfg, "starbase_standing_save_enabled", True)
    ):
        return 0
    tut = getattr(state, "tutorial", None)
    if tut is not None and bool(getattr(tut, "can_complete", False)):
        return 0
    pid = int(getattr(planet, "planet_id", 0) or 0)
    has_other_planet = any(
        int(getattr(p, "planet_id", 0) or 0) != pid and bool(normalize_coords(str(getattr(p, "coords", "") or "")))
        for p in (state.planets or ())
    )
    if not has_other_planet:
        return 0
    if physical_slots is not None:
        usable = effective_non_escape_slots(int(physical_slots), planet, state=state, colony_reserved=colony_reserved)
        if usable <= 0:
            return 0
    if now_ts is not None and math.isfinite(float(now_ts)) and float(now_ts) > 0.0:
        eff_now = float(now_ts)
    else:
        st_ts = coerce_finite_float(getattr(state, "timestamp", 0.0), 0.0)
        eff_now = st_ts if st_ts > 0.0 else time.time()
    in_flight = inspect_in_flight_starbase_saves(state, planet, ref_now=eff_now)
    returning_within_15m = bool(
        in_flight.count > 0
        and in_flight.soonest_ret_s is not None
        and 0.0 <= float(in_flight.soonest_ret_s) <= STANDING_SAVE_RELAUNCH_HOLD_WINDOW_SECONDS
    )
    if returning_within_15m:
        return 1
    min_docked = max(1, coerce_int(getattr(cfg, "starbase_save_min_docked", STARBASE_SAVE_DEFAULT_MIN_DOCKED), 1))
    if starbase_count(planet) >= min_docked and in_flight.count < STANDING_SAVE_MAX_SLOTS_PER_PLANET:
        return 1
    return 0


def compute_standing_save_relaunch_reserves(
    state: GameState | None,
    cfg: StrategyConfig | None,
    *,
    now_ts: float | None = None,
    slot_limits: Mapping[int, int] | None = None,
    phys_slots_fn: Callable[[PlanetState], int] | None = None,
    colony_reserved: int = DEFAULT_COLONY_ESCAPE_RESERVED_SLOTS,
) -> dict[int, int]:
    """Compute per-planet standing-save relaunch non-escape slot reservations across `state.planets`."""
    if state is None:
        return {}
    out: dict[int, int] = {}
    for planet in state.planets or ():
        pid = int(planet.planet_id)
        phys: int | None = None
        if slot_limits is not None and pid in slot_limits:
            phys = int(slot_limits[pid])
        elif phys_slots_fn is not None:
            phys = int(phys_slots_fn(planet))
        res = standing_save_relaunch_reserved_slots(
            state,
            planet,
            cfg,
            now_ts=now_ts,
            physical_slots=phys,
            colony_reserved=colony_reserved,
        )
        if res > 0:
            out[pid] = res
    return out


def hold_single_action(act: PlannedAction, *, marker: str, suffix: str) -> tuple[PlannedAction, bool]:
    """Attach `[Hold: ...]` `suffix` (unless `marker` is already present) and mark `executable_now=False`."""
    cur_r = str(act.reason or "")
    cur_l = cur_r.lower()
    in_use = "in flight" in cur_l or "in transit" in cur_l or "fleet slots" in cur_l
    new_r = cur_r if (in_use if marker == "full" else marker in cur_l) else f"{cur_r} {suffix}"
    if act.executable_now or new_r != cur_r:
        return replace(act, executable_now=False, reason=new_r), True
    return act, False


def spy_flight_allowed(act: PlannedAction, cfg: StrategyConfig) -> bool:
    """Whether the config lets this probe flight fly; a slot is reserved only for one that may."""
    if act.executable_now or cfg.allow_galaxy_scan:
        return True
    is_colony_probe = "free slot" in f"{act.target_name or ''} {act.reason or ''}".lower()
    return bool(is_colony_probe and cfg.allow_colonize)


def apply_spy_slot_hold(
    act: PlannedAction,
    *,
    used_slots: int,
    max_slots: int,
    phys_max_slots: int,
    hold_target_label: str = "starbase escape",
    save_res: int = 0,
    spy_only_res: bool,
    res_spy_cfg: int,
    spy_used_here: int,
    full_events_mode: bool = False,
    state: object | None = None,
    config: object | None = None,
    now_ts: float | None = None,
) -> tuple[PlannedAction, bool, bool]:
    """Enforce escape, standing-save relaunch, and strict spy slot holds for a `SPY` action."""
    if used_slots >= max_slots:
        if max_slots < phys_max_slots and used_slots < phys_max_slots:
            upd, did = hold_single_action(
                act,
                marker=f"reserved for {hold_target_label.lower()}",
                suffix=f"[Hold: Fleet slot reserved for {hold_target_label} ({used_slots}/{phys_max_slots} in flight)]",
            )
            return upd, did, False
        cur_r = str(act.reason or "")
        new_r = (
            cur_r
            if ("in flight" in cur_r.lower() or "fleet slots" in cur_r.lower())
            else f"{cur_r} [Hold: Fleet slots full ({used_slots}/{phys_max_slots} in flight)]"
        )
        if act.executable_now or new_r != cur_r:
            return replace(act, executable_now=False, reason=new_r), True, False
        return act, False, False
    if save_res > 0 and used_slots >= max_slots - save_res:
        upd, did = hold_single_action(
            act,
            marker=STANDING_SAVE_RELAUNCH_HOLD_MARKER,
            suffix=format_standing_save_relaunch_hold_tag(used_slots, max_slots, save_res),
        )
        return upd, did, False
    if spy_only_res:
        if full_events_mode and is_full_events_priority_action(act, state=state, config=config, now_ts=now_ts):
            return act, False, bool(act.executable_now)
        spy_cap = min(max(0, max_slots - save_res), res_spy_cfg)
        if spy_used_here >= spy_cap:
            upd, did = hold_single_action(
                act,
                marker="restricted to reserved",
                suffix=f"[Hold: Spy restricted to reserved slot(s) ({spy_used_here}/{spy_cap} spy slots used)]",
            )
            return upd, did, False
        return act, False, bool(act.executable_now)
    return act, False, False


def resolve_non_save_hold_reason(
    act: PlannedAction,
    *,
    used_slots: int,
    max_slots: int,
    phys_max_slots: int | None = None,
    hold_target_label: str = "starbase escape",
    eff_res: int,
    save_res: int = 0,
    hub_sur_res: int = 0,
    tr_res: int,
    col_res: int,
    st_res: int,
    state: GameState | None = None,
    full_events_mode: bool = False,
    config: object | None = None,
    now_ts: float | None = None,
) -> tuple[str, str] | None:
    """Return `(marker, suffix)` when escape, standing-save relaunch, or tier reserves hold `act`."""
    phys = max_slots if phys_max_slots is None else phys_max_slots
    if used_slots >= max_slots:
        if max_slots < phys and used_slots < phys:
            return (
                f"reserved for {hold_target_label.lower()}",
                f"[Hold: Fleet slot reserved for {hold_target_label} ({used_slots}/{phys} in flight)]",
            )
        return "full", f"[Hold: Fleet slots full ({used_slots}/{phys} in flight)]"
    if is_standing_save_action(act):
        return None
    if save_res > 0 and used_slots >= max_slots - save_res:
        return (
            STANDING_SAVE_RELAUNCH_HOLD_MARKER,
            format_standing_save_relaunch_hold_tag(used_slots, max_slots, save_res),
        )
    if full_events_mode and is_full_events_priority_action(act, state=state, config=config, now_ts=now_ts):
        eff_res = hub_sur_res = tr_res = col_res = st_res = 0
    elif act.kind == "ALIEN_ATTACK" or is_large_raid(act):
        eff_res = hub_sur_res = tr_res = st_res = 0
    elif is_own_planet_high_value_recycle(act, state=state):
        hub_sur_res = tr_res = st_res = 0
    return resolve_fleet_tier_hold(
        act.kind,
        is_esc_st=is_p1_colony_escape_reserve_station(act),
        is_hub_st=is_hub_surplus_recycler_station(act),
        used_slots=used_slots,
        max_slots=max_slots,
        save_res=save_res,
        eff_res=eff_res,
        hub_sur_res=hub_sur_res,
        tr_res=tr_res,
        col_res=col_res,
        st_res=st_res,
    )


__all__ = [
    "STANDING_SAVE_BRIDGE_CLOCK_LAG_SECONDS",
    "STANDING_SAVE_MAX_SLOTS_PER_PLANET",
    "STANDING_SAVE_RELAUNCH_HOLD_MARKER",
    "STANDING_SAVE_RELAUNCH_HOLD_WINDOW_SECONDS",
    "append_standing_save_relaunch_hold",
    "apply_spy_slot_hold",
    "compute_standing_save_relaunch_reserves",
    "format_standing_save_relaunch_abort_msg",
    "format_standing_save_relaunch_hold_tag",
    "hold_single_action",
    "resolve_non_save_hold_reason",
    "resolve_standing_save_bridge_now_ts",
    "spy_flight_allowed",
    "standing_save_relaunch_reserved_slots",
]
