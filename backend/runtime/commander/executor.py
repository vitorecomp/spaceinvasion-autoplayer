"""Single-tick commander orchestration and HTTP command batch execution."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import logging

import requests

from backend.core.config import StrategyConfig, normalize_planner_mode
from backend.core.model import PlannedAction
from backend.core.redaction import format_clean_error, redact_sensitive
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
from backend.runtime.commander._executor_plan import (
    ActionDedupKey,
    TickPlanContext,
    action_dedup_key,
    pick_next_ready_action,
    should_refresh_buildings_for_wait,
    sync_active_planet_economy,
)
from backend.runtime.commander._types import (
    CommanderApiLike,
    GameStateCmdLike,
)
from backend.runtime.commander.errors import (
    is_galaxy_scan_busy_error,
    safe_cmd_str,
)
from backend.runtime.commander.payloads import action_to_command_payload
from backend.runtime.commander.summary import build_waiting_result, finalize_tick_next_action
from backend.runtime.commander_client import GameApiError

LOGGER = logging.getLogger("backend.runtime.commander")

_RecomputeFn = Callable[[GameStateCmdLike, Sequence[Mapping[str, object]] | None], list[PlannedAction]]
type _BatchResult = tuple[
    GameStateCmdLike, list[PlannedAction], PlannedAction | None, dict[str, object] | None, list[dict[str, object]], bool
]
type _TickResult = tuple[
    GameStateCmdLike, PlannedAction | None, dict[str, object] | None, PlannedAction | None, list[dict[str, object]]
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
        if is_galaxy_scan_busy_error(safe_cmd_str(cmd_exc)) and acted > 0:
            blocked: dict[str, object] = {
                "ok": True,
                "executed": False,
                "dry_run": not live,
                "sweep_blocked": True,
                "message": format_clean_error(safe_cmd_str(cmd_exc)),
            }
            return None, blocked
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
    if not bs.live or stop_early:
        return False
    is_probe_done = ready.kind == "ALIEN_PROBE" and bool(res_dict.get("validated"))
    if not res_dict.get("executed") and not is_probe_done:
        bs.failed_attempts += 1
        bs.state, bs.actions = handle_failed_execution(
            ready, res_dict, bs.state, bs.actions, bs.cur_mq, bs.active_fsc, bs.recompute
        )
        return True
    bs.after_live = True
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
    bs.actions = bs.recompute(bs.state, bs.cur_mq)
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
    )
    if ready is None:
        return False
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
) -> _BatchResult:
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
    )
    while _run_batch_step(api, bs):
        pass
    return bs.state, bs.actions, bs.actual_action, bs.actual_result, bs.outcomes, bs.after_live


_execute_tick_batch = execute_tick_batch
_TickPlanContext = TickPlanContext


def _refresh_wait_actions(
    api: CommanderApiLike,
    state: GameStateCmdLike,
    actions: list[PlannedAction],
    plan_ctx: _TickPlanContext,
    manual_queue: Sequence[Mapping[str, object]] | None,
    *,
    include_buildings: bool,
) -> tuple[GameStateCmdLike, list[PlannedAction]]:
    if (
        not include_buildings
        and not any(a.executable_now for a in actions)
        and should_refresh_buildings_for_wait(state, actions)
    ):
        refetched = api.get_state(include_buildings=True)
        if isinstance(refetched, GameStateCmdLike):
            return refetched, plan_ctx.recompute(refetched, manual_queue)
    return state, actions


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
    skip_economy_sync: bool = False,
    enemy_spy_watch_active: bool = False,
    seconds_since_last_valid_home_observation: float | None = None,
    home_observation_known: bool = False,
    last_gate_cleared_ts: float | None = None,
    logger: logging.Logger = LOGGER,
) -> _TickResult:
    """Fetch state via HTTP, compute planned actions, and dispatch ready commands."""
    cfg = config or StrategyConfig()
    is_ai = normalize_planner_mode(cfg.planner_mode) == "ai_planner"
    home_obs = seed_home_obs(home_observation_known, seconds_since_last_valid_home_observation, enemy_spy_watch_active)
    state: GameStateCmdLike = sync_active_planet_economy(
        api,
        api.get_state(include_buildings=include_buildings),
        live=live,
        include_buildings=include_buildings,
        cfg=cfg,
        economy_sync_timestamps=economy_sync_timestamps,
        skip_sync=skip_economy_sync,
    )
    active_fsc: dict[int, float] = dict(fleet_slot_cooldowns) if fleet_slot_cooldowns else {}
    plan_ctx = _TickPlanContext(
        api,
        cfg=cfg,
        is_ai_planner=is_ai,
        active_fsc=active_fsc,
        scanned_systems=scanned_systems,
        throttle_cooldowns=throttle_cooldowns,
        transmitter_status=transmitter_status,
        building_upgrades=building_upgrades,
        synth_status=synth_status,
        alien_status=alien_status,
        merchant_status=merchant_status,
        space_pass_status=space_pass_status,
        specialization_status=specialization_status,
        on_plan_response=home_obs.update_from_response,
        last_gate_cleared_ts=last_gate_cleared_ts,
    )
    state, actions = _refresh_wait_actions(
        api, state, plan_ctx.recompute(state, manual_queue), plan_ctx, manual_queue, include_buildings=include_buildings
    )
    for alert in actions:
        if alert.priority == "P0":
            logger.warning("[CMD][P0 ALERT] %s", redact_sensitive(safe_cmd_str(alert.reason)))
    state, actions, actual_action, actual_result, outcomes, after_live = _execute_tick_batch(
        api,
        state,
        actions,
        manual_queue,
        live=live,
        max_actions=max_actions,
        cfg=cfg,
        is_ai_planner=is_ai,
        active_fsc=active_fsc,
        recompute=plan_ctx.recompute,
        on_telemetry=plan_ctx.on_telemetry,
        attempted_keys_ref=plan_ctx.attempted_keys,
        home_obs=home_obs,
    )
    if actual_action is None and actions:
        actual_action = actions[0]
        actual_result = build_waiting_result(actual_action, live=live)
        outcomes.append(actual_result)
    next_action = finalize_tick_next_action(state, actions, actual_action, after_live=after_live, is_ai_planner=is_ai)
    return state, actual_action, actual_result, next_action, outcomes


__all__ = [
    "ActionDedupKey",
    "action_dedup_key",
    "execute_tick_batch",
    "pick_next_ready_action",
    "run_commander_tick",
]
