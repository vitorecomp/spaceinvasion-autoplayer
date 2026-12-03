"""Commander standing-save arrival wakeup, mid-batch 1-page Hub check, and `[flush, standing save]` picking."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import replace
import logging
import time

import requests

from backend.core.coercion import coerce_finite_float
from backend.core.model import PlannedAction
from backend.core.night_save_flush import is_night_flush_starbase_action_runnable, strip_night_flush_hold_tag
from backend.core.redaction import format_clean_error
from backend.core.standing_save_priority import (
    STANDING_SAVE_ARRIVAL_WAKEUP_BUFFER_SECONDS,
    STANDING_SAVE_HUB_RECHECK_COOLDOWN_SECONDS,
    extract_standing_save_queue_eta,
    has_matured_standing_save_return,
    is_flush_blocked_only_standing_save,
    is_standing_save_waiting_for_flush,
    matured_standing_save_keys,
)
from backend.runtime.commander._batch_deduct import ActionDedupKey, action_dedup_key
from backend.runtime.commander._types import CommanderApiLike, GameStateCmdLike, TimestampedStateCmdLike
from backend.runtime.commander.errors import safe_cmd_int, safe_cmd_opt_int, safe_cmd_str
from backend.runtime.commander_client import GameApiError

_WALL_SYNC_TOLERANCE_SECONDS: float = 300.0
_STARBASE_SHIP_ID: int = 16


def state_timestamp_or_zero(state: GameStateCmdLike | None) -> float:
    """Return finite `state.timestamp` when `state` exposes one, else `0.0`."""
    return coerce_finite_float(state.timestamp, 0.0) if isinstance(state, TimestampedStateCmdLike) else 0.0


def resolve_commander_now_ts(
    state: GameStateCmdLike | None,
    *,
    baseline_ts: float = 0.0,
    baseline_mono: float = 0.0,
    now_mono: float | None = None,
) -> float:
    """Resolve current timestamp across live wall time, `FakeClock` E2E tests, and synthetic epochs."""
    cur_mono = time.monotonic() if now_mono is None else float(now_mono)
    st_ts = state_timestamp_or_zero(state)
    wall = time.time()
    if st_ts > 0.0 and abs(st_ts - wall) > _WALL_SYNC_TOLERANCE_SECONDS:
        base_t = max(st_ts, float(baseline_ts)) if baseline_ts > 0.0 else st_ts
        elapsed = max(0.0, cur_mono - float(baseline_mono)) if baseline_mono > 0.0 else 0.0
        return base_t + elapsed
    if baseline_ts > 0.0 and abs(baseline_ts - wall) > _WALL_SYNC_TOLERANCE_SECONDS:
        elapsed = max(0.0, cur_mono - float(baseline_mono)) if baseline_mono > 0.0 else 0.0
        return float(baseline_ts) + elapsed
    return max(wall, st_ts)


def append_standing_save_queue_waits(
    state: GameStateCmdLike | None,
    *,
    cand_waits: list[tuple[float, str]],
    fast_waits: list[tuple[float, str]],
    now_ts: float | None = None,
) -> bool:
    """Promote known standing-save `s16` return ETAs (+4s arrival buffer) into `fast_waits`."""
    if state is None:
        return False
    ref_now = float(now_ts) if (now_ts is not None and now_ts > 0.0) else resolve_commander_now_ts(state)
    st_ts = state_timestamp_or_zero(state)
    added = False
    for job in state.active_queues or ():
        is_sv, s16_qty, eta_ts, _is_ret, arr_no_fin = extract_standing_save_queue_eta(job, state_ts=st_ts)
        if not is_sv:
            continue
        if arr_no_fin:
            wait_s = STANDING_SAVE_ARRIVAL_WAKEUP_BUFFER_SECONDS
        elif eta_ts is not None and eta_ts > 0.0:
            rem_s = max(0.0, eta_ts - ref_now)
            wait_s = rem_s + STANDING_SAVE_ARRIVAL_WAKEUP_BUFFER_SECONDS
        else:
            continue
        label = f"standing save return arrival (ETA +4s, {s16_qty}x s16)"
        fast_waits.append((wait_s, label))
        cand_waits.append((wait_s, label))
        added = True
    return added


def pick_standing_save_pair_action(
    cur_actions: Sequence[PlannedAction],
    attempted: set[ActionDedupKey],
    *,
    only_parallel_builds: bool = False,
    build_streak: int = 0,
    build_streak_max: int = 0,
    hostile_locked_pids: AbstractSet[int] = frozenset(),
) -> PlannedAction | None:
    """Return runnable `[flush s16]` then due `[standing save]` ahead of every other non-`P0`, yielding to `P0`."""
    for act in cur_actions:
        if (
            str(act.priority or "").strip().upper() == "P0"
            and bool(act.executable_now)
            and action_dedup_key(act) not in attempted
        ):
            return None

    due_saves: list[PlannedAction] = []
    for act in cur_actions:
        if int(act.planet_id) in hostile_locked_pids:
            continue
        if action_dedup_key(act) in attempted:
            continue
        if is_flush_blocked_only_standing_save(act):
            due_saves.append(act)
    if not due_saves:
        return None

    flush_held_pids = frozenset(int(act.planet_id) for act in due_saves if is_standing_save_waiting_for_flush(act))
    builds_blocked = bool(only_parallel_builds or (build_streak_max > 0 and build_streak >= build_streak_max))
    if not builds_blocked and flush_held_pids:
        for act in cur_actions:
            if (
                int(act.planet_id) in flush_held_pids
                and act.kind == "BUILD_SHIP"
                and safe_cmd_opt_int(act.target_id) == _STARBASE_SHIP_ID
                and is_night_flush_starbase_action_runnable(act)
                and action_dedup_key(act) not in attempted
            ):
                return act

    save_act = due_saves[0]
    if bool(save_act.executable_now):
        return save_act
    cleaned, _ = strip_night_flush_hold_tag(save_act.reason)
    return replace(save_act, executable_now=True, reason=cleaned)


def should_defer_home_check_for_standing_save(state: GameStateCmdLike | None, cfg: object | None = None) -> bool:
    """Return True when a matured standing-save return should use 1-page Hub check before full home check."""
    if state is None:
        return False
    now_ts = resolve_commander_now_ts(state)
    if has_matured_standing_save_return(state, cfg, now_wall=now_ts):
        return True
    return False


def maybe_refresh_hub_on_standing_save_arrival(
    api: CommanderApiLike,
    state: GameStateCmdLike,
    cfg: object | None,
    *,
    eta_checked: dict[tuple[int, int], tuple[float, bool]],
    baseline_ts: float = 0.0,
    baseline_mono: float = 0.0,
    is_paused_or_gated_fn: Callable[[CommanderApiLike], bool],
    logger: logging.Logger,
) -> tuple[bool, GameStateCmdLike | None]:
    """Perform 1-page Hub overview refresh before non-`P0` actions once standing-save return ETA (+4s) matures."""
    now_mono = time.monotonic()
    now_wall = resolve_commander_now_ts(state, baseline_ts=baseline_ts, baseline_mono=baseline_mono, now_mono=now_mono)
    matured = matured_standing_save_keys(state, cfg, now_wall=now_wall)
    if not matured:
        return False, None
    if not has_matured_standing_save_return(
        state,
        cfg,
        now_wall=now_wall,
        checked_etas=eta_checked,
        retry_cooldown_s=STANDING_SAVE_HUB_RECHECK_COOLDOWN_SECONDS,
        now_mono=now_mono,
    ):
        return False, None
    if is_paused_or_gated_fn(api):
        return False, None
    for pid, eta_key, _eta_ts in matured:
        eta_checked[(pid, eta_key)] = (now_mono, True)
    try:
        refreshed = api.get_state(include_buildings=False)
    except (requests.RequestException, GameApiError) as exc:
        logger.warning("[CMD] Standing-save arrival Hub check failed: %s", format_clean_error(exc))
        return True, None
    return True, refreshed


def is_s16_flush_action(act: PlannedAction) -> bool:
    """Return True when `act` is an Imperial starbase (`s16`) shipyard build action."""
    return act.kind == "BUILD_SHIP" and safe_cmd_opt_int(act.target_id) == _STARBASE_SHIP_ID


def record_s16_flush_attempt_if_applicable(
    ready: PlannedAction,
    night_flush_attempted_pids: set[int] | None,
) -> bool:
    """Record `ready.planet_id` as flush-attempted and return True if immediate recompute is required."""
    if not is_s16_flush_action(ready):
        return False
    if night_flush_attempted_pids is not None and (pid := safe_cmd_int(ready.planet_id, 0)) > 0:
        night_flush_attempted_pids.add(pid)
    return True


def is_standing_save_wake_reason(wake_reason: object) -> bool:
    """Return True when `wake_reason` schedules arrival wakeup for returning starbases."""
    return "standing save" in safe_cmd_str(wake_reason).lower()


def reselect_after_mid_batch_refresh(
    refreshed: GameStateCmdLike,
    cfg: object | None,
    active_fsc: Mapping[int, float],
    cur_mq: Sequence[Mapping[str, object]] | None,
    attempted_keys: set[ActionDedupKey],
    built_planets: set[int],
    ordered_shipyards: set[int],
    *,
    is_ai_planner: bool,
    allow_parallel: bool,
    parallel_cap: int,
    build_streak: int,
    streak_max: int,
    raid_attempted_in_tick: bool,
    tier1_before_raid: int,
    acted: int,
    max_actions: int,
    recompute: Callable[[GameStateCmdLike, Sequence[Mapping[str, object]] | None], list[PlannedAction]],
    prepare_urgent_fn: Callable[..., tuple[list[PlannedAction], bool]],
    should_reserve_raid_fn: Callable[..., bool],
    select_cand_fn: Callable[..., PlannedAction | None],
    full_events_mode: bool = False,
) -> tuple[GameStateCmdLike, list[PlannedAction], PlannedAction | None]:
    """Recompute actions after any mid-batch state refresh and select next candidate."""
    next_actions = recompute(refreshed, cur_mq)
    next_actions, next_only_parallel = prepare_urgent_fn(
        refreshed,
        next_actions,
        cfg,
        active_fsc,
        cur_mq,
        attempted_keys,
        acted=acted,
        max_actions=max_actions,
    )
    if next_only_parallel and (not allow_parallel or acted >= parallel_cap):
        return refreshed, next_actions, None
    next_reserve = should_reserve_raid_fn(
        only_parallel=next_only_parallel,
        raid_attempted_in_tick=raid_attempted_in_tick,
        tier1_before_raid=tier1_before_raid,
        max_actions=max_actions,
        acted=acted,
    )
    next_ready = select_cand_fn(
        refreshed,
        next_actions,
        attempted_keys,
        built_planets,
        ordered_shipyards,
        is_ai_planner=is_ai_planner,
        only_parallel=next_only_parallel,
        build_streak=build_streak,
        streak_max=streak_max,
        reserve_raid=next_reserve,
        full_events_mode=full_events_mode,
    )
    return refreshed, next_actions, next_ready


def handle_standing_save_hub_arrival_mid_batch(
    api: CommanderApiLike,
    state: GameStateCmdLike,
    actions: list[PlannedAction],
    cfg: object | None,
    cur_mq: Sequence[Mapping[str, object]] | None,
    *,
    attempted_keys: set[ActionDedupKey],
    built_planets: set[int],
    ordered_shipyards: set[int],
    acted: int,
    max_actions: int,
    is_ai_planner: bool,
    allow_parallel: bool,
    parallel_cap: int,
    build_streak: int,
    streak_max: int,
    raid_attempted_in_tick: bool,
    tier1_before_raid: int,
    active_fsc: Mapping[int, float],
    eta_checked: dict[tuple[int, int], tuple[float, bool]],
    baseline_ts: float,
    baseline_mono: float,
    recompute: Callable[[GameStateCmdLike, Sequence[Mapping[str, object]] | None], list[PlannedAction]],
    is_paused_or_gated_fn: Callable[[CommanderApiLike], bool],
    prepare_urgent_fn: Callable[..., tuple[list[PlannedAction], bool]],
    should_reserve_raid_fn: Callable[..., bool],
    select_cand_fn: Callable[..., PlannedAction | None],
    logger: logging.Logger,
    full_events_mode: bool = False,
) -> tuple[bool, GameStateCmdLike, list[PlannedAction], PlannedAction | None]:
    """Check 1-page Hub arrival refresh before non-P0 action and recompute next batch candidate."""
    did_hub, refreshed_hub = maybe_refresh_hub_on_standing_save_arrival(
        api,
        state,
        cfg,
        eta_checked=eta_checked,
        baseline_ts=baseline_ts,
        baseline_mono=baseline_mono,
        is_paused_or_gated_fn=is_paused_or_gated_fn,
        logger=logger,
    )
    if not did_hub:
        return False, state, actions, None
    if refreshed_hub is None:
        return True, state, actions, None
    st_out, acts_out, ready_out = reselect_after_mid_batch_refresh(
        refreshed_hub,
        cfg,
        active_fsc,
        cur_mq,
        attempted_keys,
        built_planets,
        ordered_shipyards,
        is_ai_planner=is_ai_planner,
        allow_parallel=allow_parallel,
        parallel_cap=parallel_cap,
        build_streak=build_streak,
        streak_max=streak_max,
        raid_attempted_in_tick=raid_attempted_in_tick,
        tier1_before_raid=tier1_before_raid,
        acted=acted,
        max_actions=max_actions,
        recompute=recompute,
        prepare_urgent_fn=prepare_urgent_fn,
        should_reserve_raid_fn=should_reserve_raid_fn,
        select_cand_fn=select_cand_fn,
        full_events_mode=full_events_mode,
    )
    return True, st_out, acts_out, ready_out


def build_refresh_reselect_kw(
    *,
    is_ai_planner: bool,
    allow_parallel: bool,
    parallel_cap: int,
    build_streak: int,
    streak_max: int,
    raid_attempted_in_tick: bool,
    tier1_before_raid: int,
    acted: int,
    max_actions: int,
    recompute: Callable[[GameStateCmdLike, Sequence[Mapping[str, object]] | None], list[PlannedAction]],
    prepare_urgent_fn: Callable[..., tuple[list[PlannedAction], bool]],
    should_reserve_raid_fn: Callable[..., bool],
    select_cand_fn: Callable[..., PlannedAction | None],
    full_events_mode: bool = False,
) -> dict[str, object]:
    """Bundle shared post-refresh reselection arguments cleanly."""
    return {
        "is_ai_planner": is_ai_planner,
        "allow_parallel": allow_parallel,
        "parallel_cap": parallel_cap,
        "build_streak": build_streak,
        "streak_max": streak_max,
        "raid_attempted_in_tick": raid_attempted_in_tick,
        "tier1_before_raid": tier1_before_raid,
        "acted": acted,
        "max_actions": max_actions,
        "recompute": recompute,
        "prepare_urgent_fn": prepare_urgent_fn,
        "should_reserve_raid_fn": should_reserve_raid_fn,
        "select_cand_fn": select_cand_fn,
        "full_events_mode": full_events_mode,
    }


__all__ = [
    "append_standing_save_queue_waits",
    "build_refresh_reselect_kw",
    "handle_standing_save_hub_arrival_mid_batch",
    "is_s16_flush_action",
    "is_standing_save_wake_reason",
    "maybe_refresh_hub_on_standing_save_arrival",
    "pick_standing_save_pair_action",
    "record_s16_flush_attempt_if_applicable",
    "reselect_after_mid_batch_refresh",
    "resolve_commander_now_ts",
    "should_defer_home_check_for_standing_save",
    "state_timestamp_or_zero",
]
