"""Commander batch dispatch, side-effect refresh, and wait-refetch helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import logging

import requests

from backend.core.config import StrategyConfig
from backend.core.model import PlannedAction
from backend.core.redaction import format_clean_error, redact_sensitive
from backend.runtime.commander._escape_retry import (
    should_reserve_raid,
    unlock_escape_retry_keys,
)
from backend.runtime.commander._executor_hostile import prepare_urgent_tick_actions, select_tick_candidate
from backend.runtime.commander._executor_plan import (
    ActionDedupKey,
    TickPlanContext,
    action_dedup_key,
    decode_matching_state,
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
    is_automation_paused_or_gated,
    is_galaxy_scan_busy_error,
    safe_cmd_int,
    safe_cmd_str,
)
from backend.runtime.commander.payloads import action_to_command_payload
from backend.runtime.commander_client import GameApiError

RecomputeFn = Callable[[GameStateCmdLike, Sequence[Mapping[str, object]] | None], list[PlannedAction]]

_STATUS_RECOMPUTE_KEYS: tuple[str, ...] = (
    "building_upgrades",
    "transmitter_status",
    "alien_status",
    "merchant_status",
    "space_pass_status",
    "specialization",
)


def send_action_command(
    api: CommanderApiLike,
    ready: PlannedAction,
    *,
    live: bool,
    acted: int,
) -> tuple[dict[str, object] | None, dict[str, object] | None]:
    """Dispatch one `PlannedAction` via `api.send_command`, catching mid-batch sweep blocks."""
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


def _handle_failed_execution(
    ready: PlannedAction,
    res_dict: Mapping[str, object],
    state: GameStateCmdLike,
    actions: list[PlannedAction],
    cur_mq: Sequence[Mapping[str, object]] | None,
    active_fsc: dict[int, float],
    recompute: RecomputeFn,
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


def advance_post_action_step(
    ready: PlannedAction,
    res_dict: Mapping[str, object],
    api: CommanderApiLike,
    state: GameStateCmdLike,
    actions: list[PlannedAction],
    cur_mq: Sequence[Mapping[str, object]] | None,
    built_planets: set[int],
    ordered_shipyards: set[int],
    attempted_keys: set[ActionDedupKey],
    active_fsc: dict[int, float],
    recompute: RecomputeFn,
    *,
    can_refresh: bool,
    allow_parallel: bool,
) -> tuple[GameStateCmdLike, list[PlannedAction], int, bool]:
    """Update state and replan after a non-paused live batch attempt."""
    is_probe_done = ready.kind == "ALIEN_PROBE" and bool(res_dict.get("validated"))
    if not res_dict.get("executed") and not is_probe_done:
        nxt_state, nxt_actions = _handle_failed_execution(
            ready, res_dict, state, actions, cur_mq, active_fsc, recompute
        )
        return nxt_state, nxt_actions, 1, False
    if not is_probe_done:
        par_acts = actions if allow_parallel else ()
        state = _record_executed_side_effects(
            ready, res_dict, api, state, par_acts, built_planets, ordered_shipyards, attempted_keys, can_refresh
        )
    return state, recompute(state, cur_mq), 0, True


def refresh_wait_buildings_if_needed(
    api: CommanderApiLike,
    plan_ctx: TickPlanContext,
    state: GameStateCmdLike,
    actions: list[PlannedAction],
    manual_queue: Sequence[Mapping[str, object]] | None,
    *,
    live: bool,
    include_buildings: bool,
    logger: logging.Logger,
    note_stop: Callable[[str], None],
) -> tuple[GameStateCmdLike, list[PlannedAction]]:
    """Run wait-triggered building refresh unless automation was paused or gated."""
    if (
        include_buildings
        or any(a.executable_now for a in actions)
        or not should_refresh_buildings_for_wait(state, actions)
    ):
        return state, actions
    if live and is_automation_paused_or_gated(api, logger=logger):
        note_stop("paused")
        return state, actions
    refetched = api.get_state(include_buildings=True)
    if isinstance(refetched, GameStateCmdLike):
        return refetched, plan_ctx.recompute(refetched, manual_queue)
    return state, actions


def build_tick_plan_context(
    api: CommanderApiLike,
    *,
    cfg: StrategyConfig,
    is_ai_planner: bool,
    active_fsc: dict[int, float],
    status_maps: tuple[
        Mapping[str, float] | None,
        Mapping[int, float] | None,
        Mapping[str, object] | None,
        Mapping[str, object] | None,
        Mapping[str, object] | None,
        Mapping[str, object] | None,
        Mapping[str, object] | None,
        Mapping[str, object] | None,
        Mapping[str, object] | None,
    ],
) -> TickPlanContext:
    """Construct `TickPlanContext` from bundled snapshot status mappings."""
    (
        scanned_sys,
        throttle_cds,
        tm_st,
        bu_st,
        sy_st,
        al_st,
        me_st,
        sp_st,
        spec_st,
    ) = status_maps
    return TickPlanContext(
        api,
        cfg=cfg,
        is_ai_planner=is_ai_planner,
        active_fsc=active_fsc,
        scanned_systems=scanned_sys,
        throttle_cooldowns=throttle_cds,
        transmitter_status=tm_st,
        building_upgrades=bu_st,
        synth_status=sy_st,
        alien_status=al_st,
        merchant_status=me_st,
        space_pass_status=sp_st,
        specialization_status=spec_st,
    )


def select_batch_iteration_candidate(
    state: GameStateCmdLike,
    actions: list[PlannedAction],
    cur_mq: Sequence[Mapping[str, object]] | None,
    *,
    cfg: StrategyConfig,
    is_ai_planner: bool,
    active_fsc: dict[int, float],
    attempted_keys: set[ActionDedupKey],
    built_planets: set[int],
    ordered_shipyards: set[int],
    escape_attempts: dict[int, tuple[ActionDedupKey, int, int, int, bool]],
    acted: int,
    max_actions: int,
    failed_attempts: int,
    max_failures: int,
    allow_parallel: bool,
    parallel_cap: int,
    raid_attempted_in_tick: bool,
    tier1_before_raid: int,
    build_streak: int,
    streak_max: int,
) -> tuple[list[PlannedAction], bool, PlannedAction | None]:
    """Advance escape retries, enforce batch limits, and select the next executable action."""
    unlock_escape_retry_keys(escape_attempts, state, attempted_keys)
    next_actions, only_parallel = prepare_urgent_tick_actions(
        state, actions, cfg, active_fsc, cur_mq, attempted_keys, acted=acted, max_actions=max_actions
    )
    if (only_parallel and (not allow_parallel or acted >= parallel_cap)) or failed_attempts >= max_failures:
        return next_actions, only_parallel, None
    reserve_raid = should_reserve_raid(
        only_parallel=only_parallel,
        raid_attempted_in_tick=raid_attempted_in_tick,
        tier1_before_raid=tier1_before_raid,
        max_actions=max_actions,
        acted=acted,
    )
    ready = select_tick_candidate(
        state,
        next_actions,
        attempted_keys,
        built_planets,
        ordered_shipyards,
        is_ai_planner=is_ai_planner,
        only_parallel=only_parallel,
        build_streak=build_streak,
        streak_max=streak_max,
        reserve_raid=reserve_raid,
    )
    return next_actions, only_parallel, ready


def prepare_initial_tick_plan(
    api: CommanderApiLike,
    *,
    live: bool,
    include_buildings: bool,
    cfg: StrategyConfig,
    is_ai_planner: bool,
    economy_sync_timestamps: Mapping[int, float] | None,
    fleet_slot_cooldowns: Mapping[int, float] | None,
    manual_queue: Sequence[Mapping[str, object]] | None,
    status_maps: tuple[
        Mapping[str, float] | None,
        Mapping[int, float] | None,
        Mapping[str, object] | None,
        Mapping[str, object] | None,
        Mapping[str, object] | None,
        Mapping[str, object] | None,
        Mapping[str, object] | None,
        Mapping[str, object] | None,
        Mapping[str, object] | None,
    ],
    logger: logging.Logger,
    note_stop: Callable[[str], None],
) -> tuple[GameStateCmdLike, list[PlannedAction], dict[int, float], TickPlanContext]:
    """Fetch initial state, sync active economy, compute initial plan, and guard wait-refetch."""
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
    plan_ctx = build_tick_plan_context(
        api,
        cfg=cfg,
        is_ai_planner=is_ai_planner,
        active_fsc=active_fsc,
        status_maps=status_maps,
    )
    actions = plan_ctx.recompute(state, manual_queue)
    state, actions = refresh_wait_buildings_if_needed(
        api,
        plan_ctx,
        state,
        actions,
        manual_queue,
        live=live,
        include_buildings=include_buildings,
        logger=logger,
        note_stop=note_stop,
    )
    for alert in actions:
        if alert.priority == "P0":
            logger.warning("[CMD][P0 ALERT] %s", redact_sensitive(safe_cmd_str(alert.reason)))
    return state, actions, active_fsc, plan_ctx


__all__ = [
    "RecomputeFn",
    "advance_post_action_step",
    "build_tick_plan_context",
    "prepare_initial_tick_plan",
    "refresh_wait_buildings_if_needed",
    "select_batch_iteration_candidate",
    "send_action_command",
]
