"""Single-tick commander orchestration and HTTP command batch execution."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
import logging

import requests

from backend.core.config import StrategyConfig, normalize_planner_mode
from backend.core.model import PlannedAction
from backend.core.redaction import format_clean_error, redact_sensitive
from backend.runtime.commander._escape_retry import (
    init_tick_batch_flags,
    prepare_ready_attempt,
    record_escape_attempt,
    should_reserve_raid,
    unlock_escape_retry_keys,
    update_tick_counters,
)
from backend.runtime.commander._executor_hostile import prepare_urgent_tick_actions, select_tick_candidate
from backend.runtime.commander._executor_plan import (
    ActionDedupKey,
    TickPlanContext,
    action_dedup_key,
    decode_matching_state,
    idle_shipyard_planet_ids,
    pick_next_ready_action,
    should_refresh_buildings_for_wait,
    sync_active_planet_economy,
)
from backend.runtime.commander._types import (
    FLEET_ACTION_KINDS,
    PARALLEL_BUILD_KINDS,
    CommanderApiLike,
    GameStateCmdLike,
)
from backend.runtime.commander.errors import (
    is_galaxy_scan_busy_error,
    safe_cmd_int,
    safe_cmd_str,
)
from backend.runtime.commander.payloads import action_to_command_payload
from backend.runtime.commander_client import GameApiError
from backend.runtime.logs import pick_next_action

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


_STATUS_RECOMPUTE_KEYS: tuple[str, ...] = (
    "building_upgrades",
    "transmitter_status",
    "alien_status",
    "merchant_status",
    "space_pass_status",
    "specialization",
)


def _handle_failed_execution(
    ready: PlannedAction,
    res_dict: Mapping[str, object],
    state: GameStateCmdLike,
    actions: list[PlannedAction],
    cur_mq: Sequence[Mapping[str, object]] | None,
    active_fsc: dict[int, float],
    recompute: _RecomputeFn,
) -> tuple[GameStateCmdLike, list[PlannedAction]]:
    fail_msg_l = safe_cmd_str(res_dict.get("message", "")).lower()
    raw_st = res_dict.get("state")
    if ready.kind in FLEET_ACTION_KINDS and (
        "no ship input fields found on internalfleet" in fail_msg_l or "nofleet" in fail_msg_l
    ):
        if (pid_busy := safe_cmd_int(ready.planet_id, 0)) > 0:
            active_fsc[pid_busy] = max(active_fsc.get(pid_busy, 0.0), 90.0)
        if isinstance(raw_st, Mapping):
            state = decode_matching_state(raw_st, state)
        return state, recompute(state, cur_mq)
    if isinstance(raw_st, Mapping):
        state = decode_matching_state(raw_st, state)
        return state, recompute(state, cur_mq)
    if any(isinstance(res_dict.get(k), Mapping) for k in _STATUS_RECOMPUTE_KEYS):
        return state, recompute(state, cur_mq)
    return state, actions


def _has_parallel_build_candidate(
    actions: Sequence[PlannedAction], built_pids: set[int], attempted: set[ActionDedupKey]
) -> bool:
    return any(
        a.executable_now
        and a.kind in PARALLEL_BUILD_KINDS
        and safe_cmd_int(a.planet_id, 0) > 0
        and safe_cmd_int(a.planet_id, 0) not in built_pids
        and action_dedup_key(a) not in attempted
        for a in actions
    )


def _record_executed_side_effects(
    ready: PlannedAction,
    res_dict: Mapping[str, object],
    api: CommanderApiLike,
    state: GameStateCmdLike,
    actions: Sequence[PlannedAction],
    built_planets: set[int],
    ordered_shipyards: set[int],
    attempted_keys: set[ActionDedupKey],
    can_refresh_parallel: bool,
) -> GameStateCmdLike:
    if ready.kind in PARALLEL_BUILD_KINDS and (pid_built := safe_cmd_int(ready.planet_id, 0)) > 0:
        built_planets.add(pid_built)
    elif ready.kind == "BUILD_SHIP" and (pid_ship := safe_cmd_int(ready.planet_id, 0)) > 0:
        ordered_shipyards.add(pid_ship)
    raw_st = res_dict.get("state")
    if isinstance(raw_st, Mapping):
        return decode_matching_state(raw_st, state)
    need_refresh = can_refresh_parallel or _has_parallel_build_candidate(actions, built_planets, attempted_keys)
    return api.get_state(include_buildings=False) if need_refresh else state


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
) -> _BatchResult:
    outcomes: list[dict[str, object]] = []
    actual_action: PlannedAction | None = None
    actual_result: dict[str, object] | None = None
    after_live = False
    acted = failed_attempts = build_streak = tier1_before_raid = 0
    raid_attempted_in_tick = False
    max_failures, streak_max, allow_parallel, parallel_cap = init_tick_batch_flags(cfg, live, max_actions, state)
    attempted_keys: set[ActionDedupKey] = attempted_keys_ref if attempted_keys_ref is not None else set()
    built_planets: set[int] = set()
    ordered_shipyards: set[int] = set()
    escape_attempts: dict[int, tuple[ActionDedupKey, int, int, int, bool]] = {}

    while True:
        unlock_escape_retry_keys(escape_attempts, state, attempted_keys)
        actions, only_parallel = prepare_urgent_tick_actions(
            state, actions, cfg, active_fsc, cur_mq, attempted_keys, acted=acted, max_actions=max_actions
        )
        if (only_parallel and (not allow_parallel or acted >= parallel_cap)) or failed_attempts >= max_failures:
            break
        reserve_raid = should_reserve_raid(
            only_parallel=only_parallel,
            raid_attempted_in_tick=raid_attempted_in_tick,
            tier1_before_raid=tier1_before_raid,
            max_actions=max_actions,
            acted=acted,
        )
        ready = select_tick_candidate(
            state,
            actions,
            attempted_keys,
            built_planets,
            ordered_shipyards,
            is_ai_planner=is_ai_planner,
            only_parallel=only_parallel,
            build_streak=build_streak,
            streak_max=streak_max,
            reserve_raid=reserve_raid,
        )
        if ready is None:
            break
        dkey_ready, pre_s, pre_sp, raid_attempted_in_tick, tier1_before_raid = prepare_ready_attempt(
            ready,
            state,
            attempted_keys,
            raid_attempted_in_tick=raid_attempted_in_tick,
            tier1_before_raid=tier1_before_raid,
        )
        actual_action = ready
        res_dict, sweep_blocked = _send_action_command(api, ready, live=live, acted=acted)
        if sweep_blocked is not None:
            outcomes.append(sweep_blocked)
            break
        if res_dict is None:
            break
        record_escape_attempt(escape_attempts, ready, dkey_ready, res_dict, pre_s, pre_sp)
        cur_mq, build_streak, stop_early = update_tick_counters(
            ready, res_dict, cur_mq, only_parallel=only_parallel, build_streak=build_streak, on_telemetry=on_telemetry
        )
        actual_result = res_dict
        outcomes.append(res_dict)
        acted += 1
        if not live or stop_early:
            break
        is_probe_done = ready.kind == "ALIEN_PROBE" and bool(res_dict.get("validated"))
        if not res_dict.get("executed") and not is_probe_done:
            failed_attempts += 1
            state, actions = _handle_failed_execution(ready, res_dict, state, actions, cur_mq, active_fsc, recompute)
            continue
        after_live = True
        if not is_probe_done:
            par_acts = actions if (allow_parallel and acted < parallel_cap) else ()
            state = _record_executed_side_effects(
                ready,
                res_dict,
                api,
                state,
                par_acts,
                built_planets,
                ordered_shipyards,
                attempted_keys,
                acted < max_actions,
            )
        actions = recompute(state, cur_mq)

    return state, actions, actual_action, actual_result, outcomes, after_live


_execute_tick_batch = execute_tick_batch
_TickPlanContext = TickPlanContext


def _build_waiting_result(action: PlannedAction, *, live: bool) -> dict[str, object]:
    return {
        "ok": True,
        "executed": False,
        "dry_run": not live,
        "message": redact_sensitive(f"Waiting: {safe_cmd_str(action.target_name)} ({safe_cmd_str(action.reason)})"),
        "action": redact_sensitive(asdict(action)),
    }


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
    last_gate_cleared_ts: float | None = None,
    logger: logging.Logger = LOGGER,
) -> _TickResult:
    """Fetch state via HTTP, compute planned actions, and dispatch ready commands."""
    cfg = config or StrategyConfig()
    fetched = api.get_state(include_buildings=include_buildings)
    state: GameStateCmdLike = sync_active_planet_economy(
        api,
        fetched,
        live=live,
        include_buildings=include_buildings,
        cfg=cfg,
        economy_sync_timestamps=economy_sync_timestamps,
    )
    active_fsc: dict[int, float] = dict(fleet_slot_cooldowns) if fleet_slot_cooldowns else {}
    plan_ctx = _TickPlanContext(
        api,
        cfg=cfg,
        is_ai_planner=normalize_planner_mode(cfg.planner_mode) == "ai_planner",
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
        last_gate_cleared_ts=last_gate_cleared_ts,
    )
    actions = plan_ctx.recompute(state, manual_queue)
    if (
        not include_buildings
        and not any(a.executable_now for a in actions)
        and should_refresh_buildings_for_wait(state, actions)
    ):
        refetched = api.get_state(include_buildings=True)
        if isinstance(refetched, GameStateCmdLike):
            state = refetched
            actions = plan_ctx.recompute(state, manual_queue)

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
        is_ai_planner=normalize_planner_mode(cfg.planner_mode) == "ai_planner",
        active_fsc=active_fsc,
        recompute=plan_ctx.recompute,
        on_telemetry=plan_ctx.on_telemetry,
        attempted_keys_ref=plan_ctx.attempted_keys,
    )

    if actual_action is None and actions:
        actual_action = actions[0]
        actual_result = _build_waiting_result(actual_action, live=live)
        outcomes.append(actual_result)

    next_action = pick_next_action(actions, actual_action, after_live_execution=after_live)
    skip_keys: set[ActionDedupKey] = (
        {action_dedup_key(actual_action)} if (not after_live and actual_action is not None) else set()
    )
    idle_pids = idle_shipyard_planet_ids(state) if plan_ctx.is_ai_planner else frozenset()
    best_ready = pick_next_ready_action(
        actions, skip_keys, set(), is_ai_planner=plan_ctx.is_ai_planner, idle_shipyard_pids=idle_pids
    )
    if best_ready is not None:
        next_action = best_ready
    return state, actual_action, actual_result, next_action, outcomes


__all__ = [
    "ActionDedupKey",
    "action_dedup_key",
    "execute_tick_batch",
    "pick_next_ready_action",
    "run_commander_tick",
]
