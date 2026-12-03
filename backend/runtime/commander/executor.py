"""Single-tick commander orchestration and HTTP command batch execution."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import logging

from backend.core.config import StrategyConfig, normalize_planner_mode
from backend.core.model import PlannedAction
from backend.core.redaction import redact_sensitive
from backend.runtime.commander._executor_batch import BatchResult, execute_tick_batch
from backend.runtime.commander._executor_hostile import (
    ApiHomeObservationState,
    build_urgent_p0_escape_actions,
    home_observation_cooldown_seconds,
    is_mid_batch_home_check_due,
    seed_home_obs,
)
from backend.runtime.commander._executor_plan import (
    ActionDedupKey,
    TickPlanContext,
    action_dedup_key,
    pick_next_ready_action,
    sync_active_planet_economy,
)
from backend.runtime.commander._executor_wait import run_home_check_refresh
from backend.runtime.commander._inbox_sweep import InboxSweepTickState
from backend.runtime.commander._types import CommanderApiLike, GameStateCmdLike
from backend.runtime.commander.errors import enter_automation_scope, safe_cmd_str
from backend.runtime.commander.summary import (
    finalize_tick_outcome,
    make_stop_tracker,
    refresh_wait_buildings_if_needed,
)

LOGGER = logging.getLogger("backend.runtime.commander")

type _TickResult = tuple[
    GameStateCmdLike, PlannedAction | None, dict[str, object] | None, PlannedAction | None, list[dict[str, object]]
]

_execute_tick_batch = execute_tick_batch
_TickPlanContext = TickPlanContext


def _run_wait_and_batch_stage(
    api: CommanderApiLike,
    state: GameStateCmdLike,
    plan_ctx: _TickPlanContext,
    manual_queue: Sequence[Mapping[str, object]] | None,
    *,
    live: bool,
    max_actions: int,
    cfg: StrategyConfig,
    is_ai: bool,
    active_fsc: dict[int, float],
    include_buildings: bool,
    home_obs: ApiHomeObservationState,
    local_stops: list[str],
    note_stop: Callable[[str], None],
    inbox_sweep_tick_state: InboxSweepTickState | None,
    logger: logging.Logger,
) -> _TickResult:
    urgent_p0 = build_urgent_p0_escape_actions(
        state, cfg, active_fsc=active_fsc, manual_queue=manual_queue, attempted_keys=plan_ctx.attempted_keys
    )
    if urgent_p0:
        actions = urgent_p0
    else:
        state, actions = refresh_wait_buildings_if_needed(
            api,
            state,
            plan_ctx.recompute(state, manual_queue),
            plan_ctx.recompute,
            manual_queue,
            live=live,
            include_buildings=include_buildings,
            logger=logger,
            note_stop=note_stop,
        )
    for alert in actions:
        if alert.priority == "P0":
            logger.warning("[CMD][P0 ALERT] %s", redact_sensitive(safe_cmd_str(alert.reason)))
    batch_res: BatchResult = (
        execute_tick_batch(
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
            night_flush_attempted_pids=plan_ctx.night_flush_attempted_pids,
            on_control_stop=note_stop,
            allow_pre_first_action_home_check=bool(plan_ctx.stale_resume_observe_only or plan_ctx.home_obs_stale),
            inbox_sweep_tick_state=inbox_sweep_tick_state,
        )
        if not local_stops
        else (state, actions, None, None, [], False)
    )
    state, actions, actual_action, actual_result, outcomes, after_live = batch_res
    actual_action, actual_result, next_action = finalize_tick_outcome(
        state,
        actions,
        actual_action,
        actual_result,
        outcomes,
        live=live,
        after_live=after_live,
        is_ai_planner=is_ai,
        paused_stop=bool(local_stops),
        full_events_mode=bool(cfg.full_events_mode),
    )
    return state, actual_action, actual_result, next_action, outcomes


def _fetch_and_sync_tick_state(
    api: CommanderApiLike,
    home_obs: ApiHomeObservationState,
    *,
    live: bool,
    include_buildings: bool,
    cfg: StrategyConfig,
    economy_sync_timestamps: Mapping[int, float] | None,
    skip_economy_sync: bool,
    stale_resume_observe_only: bool,
) -> tuple[GameStateCmdLike, bool]:
    fetched_state = api.get_state(include_buildings=include_buildings)
    try:
        obs_known = api.last_get_state_home_obs_known  # type: ignore[attr-defined]
    except AttributeError:
        obs_known = None
    if obs_known is True:
        try:
            raw_obs_age = api.last_get_state_home_obs_age  # type: ignore[attr-defined]
        except AttributeError:
            raw_obs_age = None
        home_obs.known = True
        home_obs.age_s = raw_obs_age if isinstance(raw_obs_age, (int, float)) else None
    if live and is_mid_batch_home_check_due(fetched_state, home_obs):
        from backend.runtime.commander._standing_save_wakeup import should_defer_home_check_for_standing_save

        if not should_defer_home_check_for_standing_save(fetched_state, cfg):
            fetched_state = run_home_check_refresh(api, fetched_state, home_obs)
    home_cd = home_observation_cooldown_seconds(fetched_state, enemy_spy_watch_active=home_obs.enemy_spy_watch_active)
    home_obs_stale = bool(home_obs.known and (home_obs.age_s is None or home_obs.age_s >= home_cd))
    state: GameStateCmdLike = sync_active_planet_economy(
        api,
        fetched_state,
        live=live,
        include_buildings=include_buildings,
        cfg=cfg,
        economy_sync_timestamps=economy_sync_timestamps,
        skip_sync=bool(skip_economy_sync or stale_resume_observe_only),
    )
    return state, home_obs_stale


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
    stale_resume_observe_only: bool = False,
    stale_resume_awaiting_fresh_plan: bool = False,
    enemy_spy_watch_active: bool = False,
    seconds_since_last_valid_home_observation: float | None = None,
    home_observation_known: bool = False,
    last_gate_cleared_ts: float | None = None,
    api_boot_ts: float | None = None,
    on_control_stop: Callable[[str], None] | None = None,
    inbox_sweep_tick_state: InboxSweepTickState | None = None,
    logger: logging.Logger = LOGGER,
) -> _TickResult:
    """Fetch state via HTTP, compute planned actions, and dispatch ready commands."""
    cfg = config or StrategyConfig()
    is_ai = normalize_planner_mode(cfg.planner_mode) == "ai_planner"
    home_obs = seed_home_obs(home_observation_known, seconds_since_last_valid_home_observation, enemy_spy_watch_active)
    local_stops, note_stop = make_stop_tracker(on_control_stop)
    active_fsc: dict[int, float] = dict(fleet_slot_cooldowns) if fleet_slot_cooldowns else {}
    with enter_automation_scope(api):
        state, home_obs_stale = _fetch_and_sync_tick_state(
            api,
            home_obs,
            live=live,
            include_buildings=include_buildings,
            cfg=cfg,
            economy_sync_timestamps=economy_sync_timestamps,
            skip_economy_sync=skip_economy_sync,
            stale_resume_observe_only=stale_resume_observe_only,
        )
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
            api_boot_ts=api_boot_ts,
            stale_resume_observe_only=stale_resume_observe_only,
            stale_resume_awaiting_fresh_plan=stale_resume_awaiting_fresh_plan,
            home_obs_stale=home_obs_stale,
        )
        return _run_wait_and_batch_stage(
            api,
            state,
            plan_ctx,
            manual_queue,
            live=live,
            max_actions=max_actions,
            cfg=cfg,
            is_ai=is_ai,
            active_fsc=active_fsc,
            include_buildings=include_buildings,
            home_obs=home_obs,
            local_stops=local_stops,
            note_stop=note_stop,
            inbox_sweep_tick_state=inbox_sweep_tick_state,
            logger=logger,
        )


__all__ = [
    "ActionDedupKey",
    "action_dedup_key",
    "execute_tick_batch",
    "pick_next_ready_action",
    "run_commander_tick",
]
