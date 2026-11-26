"""Single-tick commander orchestration and HTTP command batch execution."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
import logging

import requests

from backend.core.action_priority import action_value_tier
from backend.core.config import StrategyConfig, normalize_planner_mode
from backend.core.model import PlannedAction
from backend.core.redaction import format_clean_error, redact_sensitive
from backend.core.universe_profile import resolve_universe_profile
from backend.runtime.commander._executor_hostile import select_tick_candidate
from backend.runtime.commander._executor_plan import (
    ActionDedupKey,
    TickPlanContext,
    action_dedup_key,
    decode_matching_state,
    idle_shipyard_planet_ids,
    next_build_streak,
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
    *,
    built_planet_counts: dict[int, int] | None = None,
) -> GameStateCmdLike:
    if ready.kind in PARALLEL_BUILD_KINDS and (pid_built := safe_cmd_int(ready.planet_id, 0)) > 0:
        if built_planet_counts is not None:
            new_cnt = built_planet_counts.get(pid_built, 0) + 1
            built_planet_counts[pid_built] = new_cnt
            depth = max(1, resolve_universe_profile(state=state).build_batch_depth)
            if new_cnt >= depth:
                built_planets.add(pid_built)
        else:
            built_planets.add(pid_built)
    elif ready.kind == "BUILD_SHIP" and (pid_ship := safe_cmd_int(ready.planet_id, 0)) > 0:
        ordered_shipyards.add(pid_ship)
    raw_st = res_dict.get("state")
    if isinstance(raw_st, Mapping):
        return decode_matching_state(raw_st, state)
    need_refresh = can_refresh_parallel or _has_parallel_build_candidate(actions, built_planets, attempted_keys)
    return api.get_state(include_buildings=False) if need_refresh else state


def _tick_batch_limits(cfg: StrategyConfig, state: GameStateCmdLike) -> tuple[int, int]:
    streak_max = max(0, min(10, safe_cmd_int(cfg.tick_build_streak_max, 2)))
    batch_depth = max(1, resolve_universe_profile(state=state).build_batch_depth)
    eff_streak = max(streak_max, batch_depth) if (batch_depth > 1 and streak_max > 0) else streak_max
    return eff_streak, batch_depth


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
) -> _BatchResult:
    outcomes: list[dict[str, object]] = []
    actual_action: PlannedAction | None = None
    actual_result: dict[str, object] | None = None
    after_live = False
    acted = failed_attempts = build_streak = tier1_before_raid = 0
    raid_attempted_in_tick = False
    max_failures = max(6, max_actions * 2)
    streak_max, batch_depth = _tick_batch_limits(cfg, state)
    attempted_keys: set[ActionDedupKey] = set()
    built_planets: set[int] = set()
    built_planet_counts: dict[int, int] = {}
    ordered_shipyards: set[int] = set()
    allow_parallel = bool(live and max_actions > 1 and cfg.allow_multi_planet)
    parallel_cap = max_actions + max(0, len(state.planets)) * batch_depth

    while True:
        only_parallel = acted >= max_actions
        if (only_parallel and (not allow_parallel or acted >= parallel_cap)) or failed_attempts >= max_failures:
            break
        reserve_raid = (
            not only_parallel
            and not raid_attempted_in_tick
            and (tier1_before_raid >= 2 or (max_actions > 1 and acted == max_actions - 1))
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
        attempted_keys.add(action_dedup_key(ready))
        if ready.kind == "ATTACK":
            raid_attempted_in_tick = True
        elif not raid_attempted_in_tick and action_value_tier(ready) == 1:
            tier1_before_raid += 1
        actual_action = ready
        res_dict, sweep_blocked = _send_action_command(api, ready, live=live, acted=acted)
        if sweep_blocked is not None:
            outcomes.append(sweep_blocked)
            break
        if res_dict is None:
            break
        raw_mq = res_dict.get("manual_queue")
        if isinstance(raw_mq, list):
            cur_mq = [x for x in raw_mq if isinstance(x, Mapping)]
        if on_telemetry is not None:
            on_telemetry(res_dict)
        actual_result = res_dict
        outcomes.append(res_dict)
        acted += 1
        if not only_parallel:
            build_streak = next_build_streak(ready, build_streak)
        if not live or res_dict.get("captcha_gate") or res_dict.get("paused") or res_dict.get("rate_limited"):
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
                built_planet_counts=built_planet_counts,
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
    )

    if actual_action is None and actions:
        actual_action = actions[0]
        actual_result = _build_waiting_result(actual_action, live=live)
        outcomes.append(actual_result)

    next_action = pick_next_action(actions, actual_action, after_live_execution=after_live)
    skip_keys: set[ActionDedupKey] = (
        {action_dedup_key(actual_action)} if (not after_live and actual_action is not None) else set()
    )
    best_ready = pick_next_ready_action(
        actions,
        skip_keys,
        set(),
        is_ai_planner=normalize_planner_mode(cfg.planner_mode) == "ai_planner",
        idle_shipyard_pids=idle_shipyard_planet_ids(state)
        if normalize_planner_mode(cfg.planner_mode) == "ai_planner"
        else frozenset(),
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
