"""Commander single-tick action batch loop and mid-tick pause/gate controls."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import logging
import time

import requests

from backend.core.config import StrategyConfig
from backend.core.model import PlannedAction
from backend.core.redaction import format_clean_error
from backend.runtime.commander._batch_deduct import (
    action_dedup_key,
    deduct_and_prune_batch_state,
    should_recompute_after_execution,
)
from backend.runtime.commander._escape_retry import (
    handle_failed_execution,
    init_tick_batch_flags,
    prepare_ready_attempt,
    record_escape_attempt,
    record_executed_side_effects,
    unlock_escape_retry_keys,
    update_tick_counters,
)
from backend.runtime.commander._executor_hostile import (
    ApiHomeObservationState,
    prepare_urgent_tick_actions,
    seed_home_obs,
    select_batch_candidate_with_home_refresh,
)
from backend.runtime.commander._executor_plan import ActionDedupKey
from backend.runtime.commander._inbox_sweep import (
    InboxSweepTickState,
    has_higher_priority_work_for_inbox_sweep,
)
from backend.runtime.commander._inbox_sweep_batch import maybe_run_inbox_sweep_in_batch
from backend.runtime.commander._standing_save_wakeup import state_timestamp_or_zero
from backend.runtime.commander._types import CommanderApiLike, GameStateCmdLike
from backend.runtime.commander.errors import (
    enter_automation_scope,
    is_galaxy_scan_busy_error,
    is_restart_hold_error,
    safe_cmd_str,
)
from backend.runtime.commander.payloads import action_to_command_payload
from backend.runtime.commander.summary import should_stop_batch_for_control, stop_batch_if_controlled
from backend.runtime.commander_client import GameApiError

LOGGER = logging.getLogger("backend.runtime.commander")

_RecomputeFn = Callable[[GameStateCmdLike, Sequence[Mapping[str, object]] | None], list[PlannedAction]]
type BatchResult = tuple[
    GameStateCmdLike, list[PlannedAction], PlannedAction | None, dict[str, object] | None, list[dict[str, object]], bool
]


def _send_action_command(
    api: CommanderApiLike,
    ready: PlannedAction,
    *,
    live: bool,
    acted: int,
) -> tuple[dict[str, object] | None, dict[str, object] | None]:
    payload = action_to_command_payload(ready, dry_run=not live)
    try:
        res = api.send_command(payload)
    except (requests.RequestException, GameApiError) as cmd_exc:
        exc_txt = safe_cmd_str(cmd_exc)
        if is_restart_hold_error(exc_txt):
            return None, {
                "ok": True,
                "executed": False,
                "dry_run": not live,
                "restart_hold": True,
                "message": format_clean_error(exc_txt),
            }
        if is_galaxy_scan_busy_error(exc_txt) and acted > 0:
            msg = format_clean_error(exc_txt)
            return None, {"ok": True, "executed": False, "dry_run": not live, "sweep_blocked": True, "message": msg}
        raise
    if not isinstance(res, Mapping):
        raise GameApiError(f"Expected JSON object from send_command, got {type(res).__name__}")
    return {str(k): v for k, v in res.items()}, None


@dataclass
class _BatchRunState:
    state: GameStateCmdLike
    actions: list[PlannedAction]
    cur_mq: Sequence[Mapping[str, object]] | None
    outcomes: list[dict[str, object]]
    cfg: StrategyConfig
    active_fsc: dict[int, float]
    attempted_keys: set[ActionDedupKey]
    recompute: _RecomputeFn
    on_telemetry: Callable[[Mapping[str, object]], None] | None
    live: bool
    max_actions: int
    max_failures: int
    streak_max: int
    allow_parallel: bool
    parallel_cap: int
    is_ai_planner: bool
    home_obs: ApiHomeObservationState
    on_control_stop: Callable[[str], None] | None = None
    allow_pre_first_action_home_check: bool = False
    baseline_ts: float = 0.0
    baseline_mono: float = 0.0
    eta_checked: dict[tuple[int, int], tuple[float, bool]] = field(default_factory=dict)
    night_flush_attempted_pids: set[int] | None = None
    built_planets: set[int] = field(default_factory=set)
    ordered_shipyards: set[int] = field(default_factory=set)
    escape_attempts: dict[int, tuple[ActionDedupKey, int, int, int, bool]] = field(default_factory=dict)
    actual_action: PlannedAction | None = None
    actual_result: dict[str, object] | None = None
    after_live: bool = False
    acted: int = 0
    failed_attempts: int = 0
    build_streak: int = 0
    tier1_before_raid: int = 0
    raid_attempted_in_tick: bool = False
    dirty_since_recompute: bool = False
    stopped_early: bool = False
    higher_prio_ran_in_tick: bool = False
    inbox_sweep_tick_state: InboxSweepTickState | None = None


def _try_inbox_sweep_in_batch(api: CommanderApiLike, bs: _BatchRunState, ready: PlannedAction | None) -> bool:
    if bs.inbox_sweep_tick_state is None or not bs.inbox_sweep_tick_state.can_attempt():
        return False
    if ready is None and bs.higher_prio_ran_in_tick:
        bs.inbox_sweep_tick_state.attempted = True
        return False
    bs.state, bs.actions, urgent_found = maybe_run_inbox_sweep_in_batch(
        api,
        bs.state,
        bs.actions,
        bs.cur_mq,
        bs.cfg,
        bs.active_fsc,
        bs.attempted_keys,
        bs.home_obs,
        bs.recompute,
        action_dedup_key,
        prepare_urgent_tick_actions,
        live=bs.live,
        acted=bs.acted,
        max_actions=bs.max_actions,
        ready=ready,
        tick_state=bs.inbox_sweep_tick_state,
        logger=LOGGER,
    )
    if bs.inbox_sweep_tick_state.attempted and bs.live:
        bs.allow_pre_first_action_home_check = True
    return urgent_found


def _apply_batch_outcome(
    api: CommanderApiLike,
    bs: _BatchRunState,
    ready: PlannedAction,
    dkey_ready: ActionDedupKey,
    pre_s: int,
    pre_sp: int,
    res_dict: dict[str, object],
    *,
    only_parallel: bool,
) -> bool:
    record_escape_attempt(bs.escape_attempts, ready, dkey_ready, res_dict, pre_s, pre_sp)
    bs.cur_mq, bs.build_streak, stop_early = update_tick_counters(
        ready,
        res_dict,
        bs.cur_mq,
        only_parallel=only_parallel,
        build_streak=bs.build_streak,
        on_telemetry=bs.on_telemetry,
    )
    bs.home_obs.update_from_response(res_dict)
    bs.actual_result = res_dict
    bs.outcomes.append(res_dict)
    bs.acted += 1
    if bool(res_dict.get("executed")) and has_higher_priority_work_for_inbox_sweep(bs.state, ready):
        bs.higher_prio_ran_in_tick = True
    if not bs.live:
        return False
    stopped, bs.state, stopped_after = stop_batch_if_controlled(
        api,
        ready,
        res_dict,
        bs.state,
        bs.built_planets,
        bs.ordered_shipyards,
        live=bs.live,
        stop_early=stop_early,
        on_control_stop=bs.on_control_stop,
        logger=LOGGER,
    )
    if stopped:
        bs.after_live = bs.after_live or stopped_after
        bs.stopped_early = True
        return False
    is_probe_done = ready.kind == "ALIEN_PROBE" and bool(res_dict.get("validated"))
    from backend.runtime.commander._standing_save_wakeup import record_s16_flush_attempt_if_applicable

    flush_attempted = record_s16_flush_attempt_if_applicable(ready, bs.night_flush_attempted_pids)
    if not res_dict.get("executed") and not is_probe_done:
        bs.failed_attempts += 1
        bs.state, bs.actions = handle_failed_execution(
            ready, res_dict, bs.state, bs.actions, bs.cur_mq, bs.active_fsc, bs.recompute
        )
        if flush_attempted:
            bs.actions = bs.recompute(bs.state, bs.cur_mq)
        bs.dirty_since_recompute = False
        return True
    bs.after_live = True
    pre_state = bs.state
    if not is_probe_done:
        par_acts = bs.actions if (bs.allow_parallel and bs.acted < bs.parallel_cap) else ()
        bs.state = record_executed_side_effects(
            ready,
            res_dict,
            api,
            bs.state,
            par_acts,
            bs.built_planets,
            bs.ordered_shipyards,
            bs.attempted_keys,
            bs.acted < bs.max_actions,
        )
    if should_recompute_after_execution(ready, pre_state, bs.state, res_dict):
        bs.actions = bs.recompute(bs.state, bs.cur_mq)
        bs.dirty_since_recompute = False
    else:
        bs.state, bs.actions = deduct_and_prune_batch_state(pre_state, bs.state, bs.actions, ready, res_dict)
        bs.dirty_since_recompute = True
    return True


def _run_batch_step(api: CommanderApiLike, bs: _BatchRunState) -> bool:
    unlock_escape_retry_keys(bs.escape_attempts, bs.state, bs.attempted_keys)
    bs.actions, only_parallel = prepare_urgent_tick_actions(
        bs.state,
        bs.actions,
        bs.cfg,
        bs.active_fsc,
        bs.cur_mq,
        bs.attempted_keys,
        acted=bs.acted,
        max_actions=bs.max_actions,
    )
    if (
        only_parallel and (not bs.allow_parallel or bs.acted >= bs.parallel_cap)
    ) or bs.failed_attempts >= bs.max_failures:
        return False
    bs.state, bs.actions, ready = select_batch_candidate_with_home_refresh(
        api,
        bs.state,
        bs.actions,
        bs.cfg,
        bs.active_fsc,
        bs.cur_mq,
        bs.attempted_keys,
        bs.built_planets,
        bs.ordered_shipyards,
        live=bs.live,
        acted=bs.acted,
        max_actions=bs.max_actions,
        is_ai_planner=bs.is_ai_planner,
        only_parallel=only_parallel,
        allow_parallel=bs.allow_parallel,
        parallel_cap=bs.parallel_cap,
        build_streak=bs.build_streak,
        streak_max=bs.streak_max,
        raid_attempted_in_tick=bs.raid_attempted_in_tick,
        tier1_before_raid=bs.tier1_before_raid,
        home_obs=bs.home_obs,
        recompute=bs.recompute,
        allow_pre_first_action_home_check=bs.allow_pre_first_action_home_check,
        baseline_ts=bs.baseline_ts,
        baseline_mono=bs.baseline_mono,
        eta_checked=bs.eta_checked,
    )
    if ready is None or should_stop_batch_for_control(
        api, live=bs.live, stop_early=False, on_control_stop=bs.on_control_stop, logger=LOGGER, action=ready
    ):
        if ready is None and not should_stop_batch_for_control(
            api, live=bs.live, stop_early=False, on_control_stop=bs.on_control_stop, logger=LOGGER, action=None
        ):
            if _try_inbox_sweep_in_batch(api, bs, None):
                return True
        bs.stopped_early = ready is not None
        return False
    if _try_inbox_sweep_in_batch(api, bs, ready):
        return True
    dkey_ready, pre_s, pre_sp, bs.raid_attempted_in_tick, bs.tier1_before_raid = prepare_ready_attempt(
        ready,
        bs.state,
        bs.attempted_keys,
        raid_attempted_in_tick=bs.raid_attempted_in_tick,
        tier1_before_raid=bs.tier1_before_raid,
    )
    bs.actual_action = ready
    res_dict, sweep_blocked = _send_action_command(api, ready, live=bs.live, acted=bs.acted)
    if sweep_blocked is not None:
        bs.outcomes.append(sweep_blocked)
        if bs.actual_result is None:
            bs.actual_result = sweep_blocked
        if bool(sweep_blocked.get("restart_hold")) and bs.on_control_stop is not None:
            bs.on_control_stop("restart_hold")
        bs.stopped_early = True
        return False
    if res_dict is None:
        return False
    return _apply_batch_outcome(api, bs, ready, dkey_ready, pre_s, pre_sp, res_dict, only_parallel=only_parallel)


def execute_tick_batch(
    api: CommanderApiLike,
    state: GameStateCmdLike,
    actions: list[PlannedAction],
    cur_mq: Sequence[Mapping[str, object]] | None,
    *,
    live: bool,
    max_actions: int,
    cfg: StrategyConfig,
    is_ai_planner: bool,
    active_fsc: dict[int, float],
    recompute: _RecomputeFn,
    on_telemetry: Callable[[Mapping[str, object]], None] | None = None,
    attempted_keys_ref: set[ActionDedupKey] | None = None,
    enemy_spy_watch_active: bool = False,
    seconds_since_last_valid_home_observation: float | None = None,
    home_observation_known: bool = False,
    home_obs: ApiHomeObservationState | None = None,
    on_control_stop: Callable[[str], None] | None = None,
    allow_pre_first_action_home_check: bool = False,
    night_flush_attempted_pids: set[int] | None = None,
    inbox_sweep_tick_state: InboxSweepTickState | None = None,
) -> BatchResult:
    """Execute one tick's action batch up to limits, controls, and mid-tick home refresh bounds."""
    max_failures, streak_max, allow_parallel, parallel_cap = init_tick_batch_flags(cfg, live, max_actions, state)
    eff_home_obs = (
        home_obs
        if home_obs is not None
        else seed_home_obs(home_observation_known, seconds_since_last_valid_home_observation, enemy_spy_watch_active)
    )
    bs = _BatchRunState(
        state=state,
        actions=actions,
        cur_mq=cur_mq,
        outcomes=[],
        cfg=cfg,
        active_fsc=active_fsc,
        attempted_keys=attempted_keys_ref if attempted_keys_ref is not None else set(),
        recompute=recompute,
        on_telemetry=on_telemetry,
        live=live,
        max_actions=max_actions,
        max_failures=max_failures,
        streak_max=streak_max,
        allow_parallel=allow_parallel,
        parallel_cap=parallel_cap,
        is_ai_planner=is_ai_planner,
        home_obs=eff_home_obs,
        on_control_stop=on_control_stop,
        allow_pre_first_action_home_check=allow_pre_first_action_home_check,
        baseline_ts=state_timestamp_or_zero(state),
        baseline_mono=time.monotonic(),
        night_flush_attempted_pids=night_flush_attempted_pids,
        inbox_sweep_tick_state=inbox_sweep_tick_state,
    )
    with enter_automation_scope(api):
        while _run_batch_step(api, bs):
            pass
        if (
            not bs.stopped_early
            and bs.inbox_sweep_tick_state is not None
            and bs.inbox_sweep_tick_state.can_attempt()
            and not should_stop_batch_for_control(
                api, live=bs.live, stop_early=False, on_control_stop=bs.on_control_stop, logger=LOGGER, action=None
            )
        ):
            _try_inbox_sweep_in_batch(api, bs, None)
        if bs.dirty_since_recompute and bs.live and not bs.stopped_early:
            bs.actions = bs.recompute(bs.state, bs.cur_mq)
    return bs.state, bs.actions, bs.actual_action, bs.actual_result, bs.outcomes, bs.after_live


__all__ = ["BatchResult", "execute_tick_batch"]
