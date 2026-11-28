"""Single-tick commander orchestration and HTTP command batch execution."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import logging

from backend.core.config import StrategyConfig, normalize_planner_mode
from backend.core.model import PlannedAction
from backend.runtime.commander._batch_helpers import (
    RecomputeFn,
    advance_post_action_step,
    prepare_initial_tick_plan,
    select_batch_iteration_candidate,
    send_action_command,
)
from backend.runtime.commander._escape_retry import (
    apply_live_result_without_rpc,
    build_waiting_result,
    init_tick_batch_flags,
    pick_tick_next_action,
    prepare_ready_attempt,
    record_escape_attempt,
    should_stop_batch_for_control,
    update_tick_counters,
)
from backend.runtime.commander._executor_plan import (
    ActionDedupKey,
    TickPlanContext,
    action_dedup_key,
    pick_next_ready_action,
)
from backend.runtime.commander._types import CommanderApiLike, GameStateCmdLike
from backend.runtime.commander.errors import enter_automation_scope

LOGGER = logging.getLogger("backend.runtime.commander")

_RecomputeFn = RecomputeFn
type _BatchResult = tuple[
    GameStateCmdLike, list[PlannedAction], PlannedAction | None, dict[str, object] | None, list[dict[str, object]], bool
]
type _TickResult = tuple[
    GameStateCmdLike, PlannedAction | None, dict[str, object] | None, PlannedAction | None, list[dict[str, object]]
]


@dataclass
class _BatchRunState:
    state: GameStateCmdLike
    actions: list[PlannedAction]
    cur_mq: Sequence[Mapping[str, object]] | None
    attempted_keys: set[ActionDedupKey]
    active_fsc: dict[int, float]
    built_planets: set[int] = field(default_factory=set)
    ordered_shipyards: set[int] = field(default_factory=set)
    escape_attempts: dict[int, tuple[ActionDedupKey, int, int, int, bool]] = field(default_factory=dict)
    outcomes: list[dict[str, object]] = field(default_factory=list)
    actual_action: PlannedAction | None = None
    actual_result: dict[str, object] | None = None
    after_live: bool = False
    acted: int = 0
    failed_attempts: int = 0
    build_streak: int = 0
    tier1_before_raid: int = 0
    raid_attempted_in_tick: bool = False


def _run_tick_batch_step(
    bs: _BatchRunState,
    api: CommanderApiLike,
    *,
    live: bool,
    max_actions: int,
    cfg: StrategyConfig,
    is_ai_planner: bool,
    batch_flags: tuple[int, int, bool, int],
    recompute: _RecomputeFn,
    on_telemetry: Callable[[Mapping[str, object]], None] | None,
    on_control_stop: Callable[[str], None] | None,
) -> bool:
    max_failures, streak_max, allow_parallel, parallel_cap = batch_flags
    bs.actions, only_parallel, ready = select_batch_iteration_candidate(
        bs.state,
        bs.actions,
        bs.cur_mq,
        cfg=cfg,
        is_ai_planner=is_ai_planner,
        active_fsc=bs.active_fsc,
        attempted_keys=bs.attempted_keys,
        built_planets=bs.built_planets,
        ordered_shipyards=bs.ordered_shipyards,
        escape_attempts=bs.escape_attempts,
        acted=bs.acted,
        max_actions=max_actions,
        failed_attempts=bs.failed_attempts,
        max_failures=max_failures,
        allow_parallel=allow_parallel,
        parallel_cap=parallel_cap,
        raid_attempted_in_tick=bs.raid_attempted_in_tick,
        tier1_before_raid=bs.tier1_before_raid,
        build_streak=bs.build_streak,
        streak_max=streak_max,
    )
    if ready is None or should_stop_batch_for_control(
        api, live=live, stop_early=False, on_control_stop=on_control_stop, logger=LOGGER
    ):
        return False
    res_dict, sweep_blocked, dkey_ready, pre_s, pre_sp, bs.raid_attempted_in_tick, bs.tier1_before_raid = (
        _dispatch_ready_step(
            api,
            ready,
            bs.state,
            bs.attempted_keys,
            live=live,
            acted=bs.acted,
            raid_attempted_in_tick=bs.raid_attempted_in_tick,
            tier1_before_raid=bs.tier1_before_raid,
        )
    )
    bs.actual_action = ready
    if sweep_blocked is not None:
        bs.outcomes.append(sweep_blocked)
        return False
    if res_dict is None:
        return False
    record_escape_attempt(bs.escape_attempts, ready, dkey_ready, res_dict, pre_s, pre_sp)
    bs.cur_mq, bs.build_streak, stop_early = update_tick_counters(
        ready, res_dict, bs.cur_mq, only_parallel=only_parallel, build_streak=bs.build_streak, on_telemetry=on_telemetry
    )
    bs.actual_result = res_dict
    bs.outcomes.append(res_dict)
    bs.acted += 1
    done_batch, bs.state, bs.actions, failed_delta, after_delta = _finalize_dispatched_step(
        api,
        ready,
        res_dict,
        bs.state,
        bs.actions,
        bs.cur_mq,
        bs.built_planets,
        bs.ordered_shipyards,
        bs.attempted_keys,
        bs.active_fsc,
        recompute,
        live=live,
        stop_early=stop_early,
        can_refresh=bs.acted < max_actions,
        allow_parallel=allow_parallel and bs.acted < parallel_cap,
        on_control_stop=on_control_stop,
    )
    bs.failed_attempts += failed_delta
    if after_delta:
        bs.after_live = True
    return not done_batch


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
    on_control_stop: Callable[[str], None] | None = None,
) -> _BatchResult:
    """Execute ready actions sequentially within one tick, stopping at once on Pause or gate triggers."""
    batch_flags = init_tick_batch_flags(cfg, live, max_actions, state)
    bs = _BatchRunState(
        state=state,
        actions=actions,
        cur_mq=cur_mq,
        attempted_keys=attempted_keys_ref if attempted_keys_ref is not None else set(),
        active_fsc=active_fsc,
    )
    while _run_tick_batch_step(
        bs,
        api,
        live=live,
        max_actions=max_actions,
        cfg=cfg,
        is_ai_planner=is_ai_planner,
        batch_flags=batch_flags,
        recompute=recompute,
        on_telemetry=on_telemetry,
        on_control_stop=on_control_stop,
    ):
        pass
    return bs.state, bs.actions, bs.actual_action, bs.actual_result, bs.outcomes, bs.after_live


def _finalize_dispatched_step(
    api: CommanderApiLike,
    ready: PlannedAction,
    res_dict: dict[str, object],
    state: GameStateCmdLike,
    actions: list[PlannedAction],
    cur_mq: Sequence[Mapping[str, object]] | None,
    built_planets: set[int],
    ordered_shipyards: set[int],
    attempted_keys: set[ActionDedupKey],
    active_fsc: dict[int, float],
    recompute: _RecomputeFn,
    *,
    live: bool,
    stop_early: bool,
    can_refresh: bool,
    allow_parallel: bool,
    on_control_stop: Callable[[str], None] | None,
) -> tuple[bool, GameStateCmdLike, list[PlannedAction], int, bool]:
    if not live:
        return True, state, actions, 0, False
    if should_stop_batch_for_control(
        api, live=live, stop_early=stop_early, res_dict=res_dict, on_control_stop=on_control_stop, logger=LOGGER
    ):
        nxt_st, after_live = apply_live_result_without_rpc(ready, res_dict, state, built_planets, ordered_shipyards)
        return True, nxt_st, actions, 0, after_live
    nxt_st, nxt_actions, failed_delta, after_delta = advance_post_action_step(
        ready,
        res_dict,
        api,
        state,
        actions,
        cur_mq,
        built_planets,
        ordered_shipyards,
        attempted_keys,
        active_fsc,
        recompute,
        can_refresh=can_refresh,
        allow_parallel=allow_parallel,
    )
    return False, nxt_st, nxt_actions, failed_delta, after_delta


def _dispatch_ready_step(
    api: CommanderApiLike,
    ready: PlannedAction,
    state: GameStateCmdLike,
    attempted_keys: set[ActionDedupKey],
    *,
    live: bool,
    acted: int,
    raid_attempted_in_tick: bool,
    tier1_before_raid: int,
) -> tuple[dict[str, object] | None, dict[str, object] | None, ActionDedupKey, int, int, bool, int]:
    dkey_ready, pre_s, pre_sp, next_raid, next_tier1 = prepare_ready_attempt(
        ready, state, attempted_keys, raid_attempted_in_tick=raid_attempted_in_tick, tier1_before_raid=tier1_before_raid
    )
    res_dict, sweep_blocked = send_action_command(api, ready, live=live, acted=acted)
    return res_dict, sweep_blocked, dkey_ready, pre_s, pre_sp, next_raid, next_tier1


_execute_tick_batch = execute_tick_batch
_TickPlanContext = TickPlanContext


def run_commander_tick(
    api: CommanderApiLike,
    *,
    live: bool,
    max_actions: int,
    config: StrategyConfig | None = None,
    include_buildings: bool = True,
    scanned_systems: Mapping[str, float] | None = None,
    throttle_cooldowns: Mapping[int, float] | None = None,
    economy_sync_timestamps: Mapping[int, float] | None = None,
    fleet_slot_cooldowns: Mapping[int, float] | None = None,
    manual_queue: Sequence[Mapping[str, object]] | None = None,
    transmitter_status: Mapping[str, object] | None = None,
    building_upgrades: Mapping[str, object] | None = None,
    synth_status: Mapping[str, object] | None = None,
    alien_status: Mapping[str, object] | None = None,
    merchant_status: Mapping[str, object] | None = None,
    space_pass_status: Mapping[str, object] | None = None,
    specialization_status: Mapping[str, object] | None = None,
    logger: logging.Logger = LOGGER,
    on_control_stop: Callable[[str], None] | None = None,
) -> _TickResult:
    """Fetch state via HTTP, compute planned actions, and dispatch ready commands."""
    cfg = config or StrategyConfig()
    is_ai_planner = normalize_planner_mode(cfg.planner_mode) == "ai_planner"
    local_stops: list[str] = []

    def _note_stop(reason: str) -> None:
        local_stops.append(reason)
        if on_control_stop is not None:
            on_control_stop(reason)

    with enter_automation_scope(api):
        state, actions, active_fsc, plan_ctx = prepare_initial_tick_plan(
            api,
            live=live,
            include_buildings=include_buildings,
            cfg=cfg,
            is_ai_planner=is_ai_planner,
            economy_sync_timestamps=economy_sync_timestamps,
            fleet_slot_cooldowns=fleet_slot_cooldowns,
            manual_queue=manual_queue,
            status_maps=(
                scanned_systems,
                throttle_cooldowns,
                transmitter_status,
                building_upgrades,
                synth_status,
                alien_status,
                merchant_status,
                space_pass_status,
                specialization_status,
            ),
            logger=logger,
            note_stop=_note_stop,
        )

        if local_stops:
            actual_action: PlannedAction | None = None
            actual_result: dict[str, object] | None = None
            outcomes: list[dict[str, object]] = []
            after_live = False
        else:
            state, actions, actual_action, actual_result, outcomes, after_live = _execute_tick_batch(
                api,
                state,
                actions,
                manual_queue,
                live=live,
                max_actions=max_actions,
                cfg=cfg,
                is_ai_planner=is_ai_planner,
                active_fsc=active_fsc,
                recompute=plan_ctx.recompute,
                on_telemetry=plan_ctx.on_telemetry,
                attempted_keys_ref=plan_ctx.attempted_keys,
                on_control_stop=_note_stop,
            )

    if actual_action is None and (actions or local_stops):
        actual_action = actions[0] if actions else None
        actual_result = build_waiting_result(actual_action, live=live, paused_stop=bool(local_stops))
        outcomes.append(actual_result)

    next_action = pick_tick_next_action(
        state, actions, actual_action, after_live=after_live, is_ai_planner=is_ai_planner
    )
    return state, actual_action, actual_result, next_action, outcomes


__all__ = [
    "ActionDedupKey",
    "action_dedup_key",
    "execute_tick_batch",
    "pick_next_ready_action",
    "run_commander_tick",
]
