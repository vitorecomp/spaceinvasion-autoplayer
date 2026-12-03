"""Tick planning, economy sync, wait-refresh checks, and ready-action selection helpers."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
import time
from typing import cast

import requests

from backend.core.action_priority import ai_tick_rank_key, collect_waiting_raid_coords, extract_attack_rph
from backend.core.config import StrategyConfig
from backend.core.full_events import full_events_heuristic_pick_group, is_full_events_priority_action
from backend.core.model import GameState as ModelGameState
from backend.core.model import PlannedAction, Resources, normalize_planet_type
from backend.core.model import game_state_from_dict as model_game_state_from_dict
from backend.core.shipyard_ledger import empire_shipyard_queue_models
from backend.planner.heuristics import merge_manual_queue_actions, plan_actions
from backend.runtime.commander._batch_deduct import ActionDedupKey as ActionDedupKey
from backend.runtime.commander._batch_deduct import action_dedup_key as action_dedup_key
from backend.runtime.commander._executor_hostile import (
    build_urgent_p0_escape_actions,
    filter_hostile_locked_candidates,
    has_hostile_attack_in_state,
)
from backend.runtime.commander._executor_wait import (
    finalize_tick_actions as _finalize_tick_actions,
)
from backend.runtime.commander._executor_wait import (
    should_refresh_buildings_for_wait as should_refresh_buildings_for_wait,
)
from backend.runtime.commander._standing_save_wakeup import pick_standing_save_pair_action
from backend.runtime.commander._types import (
    PARALLEL_BUILD_KINDS,
    CommanderApiLike,
    CommanderConfigLike,
    GameStateCmdLike,
    PlannedActionCmdLike,
)
from backend.runtime.commander.errors import (
    compute_rate_limit_backoff,
    is_automation_paused_or_gated,
    is_captcha_error,
    safe_cmd_int,
    safe_cmd_str,
    safe_finite_float,
)
from backend.runtime.commander.payloads import hold_busy_fleet_slots, planned_action_from_dict
from backend.runtime.commander_client import GameApiError

_PRIO_RANK: dict[str, int] = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}


def decode_matching_state(raw_state: Mapping[str, object], reference: object) -> GameStateCmdLike:
    """Decode ``raw_state`` into ``core.model.GameState``, preserving `raid_stats` when omitted."""
    prev_rs = reference.raid_stats if isinstance(reference, ModelGameState) else None
    if not raw_state.get("raid_stats") and isinstance(prev_rs, Mapping) and prev_rs:
        raw_state = {**raw_state, "raid_stats": prev_rs}
    return model_game_state_from_dict(raw_state)


def to_canonical_action(act: PlannedActionCmdLike) -> PlannedAction:
    """Convert any ``PlannedActionCmdLike`` into a canonical ``core.model.PlannedAction``."""
    if isinstance(act, PlannedAction):
        return act
    return PlannedAction(
        priority=act.priority,
        kind=act.kind,
        planet_id=act.planet_id,
        planet_coords=act.planet_coords,
        target_name=act.target_name,
        reason=act.reason,
        target_id=act.target_id,
        target_level=act.target_level,
        cost=Resources(act.cost.pig_iron, act.cost.metal, act.cost.kryptonite, act.cost.spice),
        missing=Resources(act.missing.pig_iron, act.missing.metal, act.missing.kryptonite, act.missing.spice),
        executable_now=act.executable_now,
        wait_seconds=act.wait_seconds,
        manual_queue_id=act.manual_queue_id,
    )


def idle_shipyard_planet_ids(state: GameStateCmdLike) -> frozenset[int]:
    """Return planet IDs whose Weapons Factory is idle by the 72h shipyard order ledger."""
    models, _ = empire_shipyard_queue_models(state)
    return frozenset(pid for pid, model in models.items() if pid > 0 and not model.is_busy)


def next_build_streak(act: PlannedActionCmdLike, current_streak: int) -> int:
    """Update consecutive ``PARALLEL_BUILD_KINDS`` streak after an executed/attempted pick; P0 never counts."""
    if _PRIO_RANK.get(str(act.priority or "").upper(), 9) == 0:
        return current_streak
    return current_streak + 1 if act.kind in PARALLEL_BUILD_KINDS else 0


def pick_next_ready_action(
    cur_actions: Sequence[PlannedAction],
    attempted: set[ActionDedupKey],
    built_pids: set[int],
    *,
    is_ai_planner: bool,
    only_parallel_builds: bool = False,
    build_streak: int = 0,
    build_streak_max: int = 0,
    idle_shipyard_pids: frozenset[int] = frozenset(),
    reserve_raid_slot: bool = False,
    hostile_locked_pids: frozenset[int] = frozenset(),
    hostile_locked_coords: frozenset[str] = frozenset(),
    state: GameStateCmdLike | None = None,
    recycle_floor_rph: float | None = None,
    full_events_mode: bool = False,
) -> PlannedAction | None:
    """Select the next executable, unattempted action for the current tick."""
    candidates = [a for a in cur_actions if a.executable_now and action_dedup_key(a) not in attempted]
    candidates = filter_hostile_locked_candidates(
        candidates, cur_actions, locked_pids=hostile_locked_pids, locked_coords=hostile_locked_coords
    )
    p0_escape = [
        a for a in candidates if _PRIO_RANK.get(str(a.priority or "").upper(), 9) == 0 and a.kind == "ESCAPE_FLIGHT"
    ]
    if p0_escape:
        return p0_escape[0]
    pair_act = pick_standing_save_pair_action(
        cur_actions,
        attempted,
        only_parallel_builds=only_parallel_builds,
        build_streak=build_streak,
        build_streak_max=build_streak_max,
        hostile_locked_pids=hostile_locked_pids,
    )
    if pair_act is not None:
        return pair_act
    if only_parallel_builds:
        for a in candidates:
            if a.kind in PARALLEL_BUILD_KINDS and (p := safe_cmd_int(a.planet_id, 0)) > 0 and p not in built_pids:
                return a
        return None
    if not candidates:
        return None
    waiting_raids = collect_waiting_raid_coords(cur_actions)
    p0_candidates = [a for a in candidates if _PRIO_RANK.get(str(a.priority or "").upper(), 9) == 0]
    if p0_candidates:
        if not is_ai_planner:
            return p0_candidates[0]
        return min(
            p0_candidates,
            key=lambda a: ai_tick_rank_key(
                a, built_pids, idle_shipyard_pids=idle_shipyard_pids, waiting_raid_coords=waiting_raids
            ),
        )
    if reserve_raid_slot:
        raid_pool = (
            [a for a in candidates if is_full_events_priority_action(a, state=state)] if full_events_mode else []
        ) or [a for a in candidates if a.kind == "ATTACK"]
        if raid_pool:
            return min(raid_pool, key=lambda act: (-extract_attack_rph(act),))
    pool = candidates
    if build_streak_max > 0 and build_streak >= build_streak_max:
        pool = [a for a in candidates if a.kind not in PARALLEL_BUILD_KINDS] or candidates
    if not is_ai_planner:
        return (
            min(pool, key=lambda a: full_events_heuristic_pick_group(a, state=state)) if full_events_mode else pool[0]
        )
    return min(
        pool,
        key=lambda a: ai_tick_rank_key(
            a,
            built_pids,
            idle_shipyard_pids=idle_shipyard_pids,
            waiting_raid_coords=waiting_raids,
            recycle_floor_rph=recycle_floor_rph,
            state=state,
            full_events_mode=full_events_mode,
        ),
    )


def sync_active_planet_economy(
    api: CommanderApiLike,
    state: GameStateCmdLike,
    *,
    live: bool,
    include_buildings: bool,
    cfg: CommanderConfigLike,
    economy_sync_timestamps: Mapping[int, float] | None,
    skip_sync: bool = False,
    now_fn: Callable[[], float] = time.time,
) -> GameStateCmdLike:
    """Refresh Blast Furnace economy rate via ``sync_economy`` when stale or missing."""
    active = state.active_planet()
    has_hostile_alert = has_hostile_attack_in_state(state)
    if (
        skip_sync
        or not live
        or has_hostile_alert
        or economy_sync_timestamps is None
        or active is None
        or normalize_planet_type(active.planet_type) in ("asteroid", "raid")
        or active.building_level(2) < 1
    ):
        return state
    has_r2 = isinstance(active.economy_rates, Mapping) and "resource2" in active.economy_rates
    raw_ts: object = economy_sync_timestamps.get(active.planet_id, 0.0)
    last_econ_ts = safe_finite_float(raw_ts) or 0.0
    econ_refresh_ttl = max(3600.0, float(safe_cmd_int(cfg.action_batch_interval_seconds, 120)) * 10.0)
    if has_r2 and last_econ_ts > 0.0 and not (include_buildings and (now_fn() - last_econ_ts) >= econ_refresh_ttl):
        return state
    if is_automation_paused_or_gated(api):
        return state
    try:
        sync_res = api.send_command({"command": "sync_economy", "planet_id": active.planet_id})
        if isinstance(sync_res, Mapping):
            raw_st = sync_res.get("state")
            if isinstance(raw_st, Mapping):
                return decode_matching_state(raw_st, state)
    except (requests.RequestException, GameApiError) as sync_exc:
        if compute_rate_limit_backoff(safe_cmd_str(sync_exc)) is not None:
            raise
    return state


def _opt_dict[V](val: Mapping[str, V] | None) -> dict[str, V] | None:
    return dict(val) if val is not None else None


def _keep_mapping(res: Mapping[str, object], key: str, cur: Mapping[str, object] | None) -> Mapping[str, object] | None:
    val = res.get(key)
    return {str(k): v for k, v in val.items()} if isinstance(val, Mapping) else cur


def compute_tick_actions(
    api: CommanderApiLike,
    cur_st: GameStateCmdLike,
    mq_items: Sequence[Mapping[str, object]] | None,
    *,
    cfg: StrategyConfig,
    is_ai_planner: bool,
    active_fsc: Mapping[int, float],
    scanned_systems: Mapping[str, float] | None,
    throttle_cooldowns: Mapping[int, float] | None,
    transmitter_status: Mapping[str, object] | None,
    building_upgrades: Mapping[str, object] | None = None,
    synth_status: Mapping[str, object] | None = None,
    alien_status: Mapping[str, object] | None = None,
    merchant_status: Mapping[str, object] | None = None,
    space_pass_status: Mapping[str, object] | None = None,
    specialization_status: Mapping[str, object] | None = None,
    attempted_keys: Collection[ActionDedupKey] | None = None,
    on_plan_response: Callable[[Mapping[str, object]], None] | None = None,
    last_gate_cleared_ts: float | None = None,
    api_boot_ts: float | None = None,
    night_flush_wait_rounds_by_pid: dict[int, int] | None = None,
    night_flush_attempted_pids: set[int] | None = None,
    stale_resume_observe_only: bool = False,
    stale_resume_awaiting_fresh_plan: bool = False,
    home_obs_stale: bool = False,
) -> list[PlannedAction]:
    """Compute tick actions via urgent P0 escape short-circuit, remote AI plan, or local heuristics."""
    urgent_p0 = build_urgent_p0_escape_actions(
        cur_st, cfg, active_fsc=active_fsc, manual_queue=mq_items, attempted_keys=attempted_keys
    )
    if urgent_p0:
        return urgent_p0
    eff_now = time.time()
    chosen: list[PlannedAction] | None = None
    eff_obs_only, eff_await_plan = stale_resume_observe_only, stale_resume_awaiting_fresh_plan
    if is_ai_planner:
        try:
            plan_resp = api.send_command({"command": "plan", "refresh": False})
            if isinstance(plan_resp, Mapping):
                if on_plan_response is not None:
                    on_plan_response(plan_resp)
                eff_obs_only = bool(plan_resp.get("stale_resume_observe_only", eff_obs_only))
                eff_await_plan = bool(plan_resp.get("stale_resume_awaiting_fresh_plan", eff_await_plan))
            raw_actions = plan_resp.get("actions") if isinstance(plan_resp, Mapping) else None
            if (
                isinstance(plan_resp, Mapping)
                and plan_resp.get("effective_planner_mode") == "ai_planner"
                and isinstance(raw_actions, list)
            ):
                parsed_ai = [act for item in raw_actions if (act := planned_action_from_dict(item)) is not None]
                if parsed_ai:
                    chosen = hold_busy_fleet_slots(parsed_ai, active_fsc, re_sort_priority=False)
        except (requests.RequestException, GameApiError) as plan_exc:
            exc_txt = safe_cmd_str(plan_exc)
            if compute_rate_limit_backoff(exc_txt) is not None or is_captcha_error(exc_txt):
                raise
    if chosen is None:
        st_for_plan = cast(ModelGameState, cur_st)
        raw_base = plan_actions(
            st_for_plan,
            config=cfg,
            scanned_systems=_opt_dict(scanned_systems),
            throttle_cooldowns=dict(throttle_cooldowns) if throttle_cooldowns is not None else None,
            now_ts=eff_now,
            transmitter_status=_opt_dict(transmitter_status),
            building_upgrades=_opt_dict(building_upgrades),
            synth_status=_opt_dict(synth_status),
            alien_status=_opt_dict(alien_status),
            merchant_status=_opt_dict(merchant_status),
            space_pass_status=_opt_dict(space_pass_status),
            specialization_status=_opt_dict(specialization_status),
        )
        chosen = hold_busy_fleet_slots(
            [to_canonical_action(a) for a in raw_base],
            active_fsc,
            re_sort_priority=True,
            state=st_for_plan,
            full_events_mode=bool(cfg.full_events_mode),
        )
        if mq_items:
            merged_raw, _ = merge_manual_queue_actions(st_for_plan, raw_base, list(mq_items), config=cfg)
            chosen = hold_busy_fleet_slots(
                [to_canonical_action(a) for a in merged_raw], active_fsc, re_sort_priority=False
            )
    return _finalize_tick_actions(
        cur_st,
        chosen,
        cfg=cfg,
        last_gate_cleared_ts=last_gate_cleared_ts,
        api_boot_ts=api_boot_ts,
        eff_now=eff_now,
        eff_obs_only=eff_obs_only,
        eff_await_plan=eff_await_plan,
        home_obs_stale=home_obs_stale,
        night_flush_wait_rounds_by_pid=night_flush_wait_rounds_by_pid,
        night_flush_attempted_pids=night_flush_attempted_pids,
        attempted_keys=attempted_keys,
    )


@dataclass
class TickPlanContext:
    """Mutable per-tick planner status and recomputation wrapper."""

    api: CommanderApiLike
    cfg: StrategyConfig
    is_ai_planner: bool
    active_fsc: dict[int, float]
    scanned_systems: Mapping[str, float] | None
    throttle_cooldowns: Mapping[int, float] | None
    transmitter_status: Mapping[str, object] | None
    building_upgrades: Mapping[str, object] | None
    synth_status: Mapping[str, object] | None = None
    alien_status: Mapping[str, object] | None = None
    merchant_status: Mapping[str, object] | None = None
    space_pass_status: Mapping[str, object] | None = None
    specialization_status: Mapping[str, object] | None = None
    last_gate_cleared_ts: float | None = None
    api_boot_ts: float | None = None
    stale_resume_observe_only: bool = False
    stale_resume_awaiting_fresh_plan: bool = False
    home_obs_stale: bool = False
    attempted_keys: set[ActionDedupKey] = field(default_factory=set)
    night_flush_wait_rounds_by_pid: dict[int, int] = field(default_factory=dict)
    night_flush_attempted_pids: set[int] = field(default_factory=set)
    on_plan_response: Callable[[Mapping[str, object]], None] | None = None

    def recompute(self, st: GameStateCmdLike, mq: Sequence[Mapping[str, object]] | None) -> list[PlannedAction]:
        return compute_tick_actions(
            self.api,
            st,
            mq,
            cfg=self.cfg,
            is_ai_planner=self.is_ai_planner,
            active_fsc=self.active_fsc,
            scanned_systems=self.scanned_systems,
            throttle_cooldowns=self.throttle_cooldowns,
            transmitter_status=self.transmitter_status,
            building_upgrades=self.building_upgrades,
            synth_status=self.synth_status,
            alien_status=self.alien_status,
            merchant_status=self.merchant_status,
            space_pass_status=self.space_pass_status,
            specialization_status=self.specialization_status,
            attempted_keys=self.attempted_keys,
            on_plan_response=self.on_plan_response,
            last_gate_cleared_ts=self.last_gate_cleared_ts,
            api_boot_ts=self.api_boot_ts,
            night_flush_wait_rounds_by_pid=self.night_flush_wait_rounds_by_pid,
            night_flush_attempted_pids=self.night_flush_attempted_pids,
            stale_resume_observe_only=self.stale_resume_observe_only,
            stale_resume_awaiting_fresh_plan=self.stale_resume_awaiting_fresh_plan,
            home_obs_stale=self.home_obs_stale,
        )

    def on_telemetry(self, res_dict: Mapping[str, object]) -> None:
        self.transmitter_status = _keep_mapping(res_dict, "transmitter_status", self.transmitter_status)
        self.building_upgrades = _keep_mapping(res_dict, "building_upgrades", self.building_upgrades)
        self.synth_status = _keep_mapping(res_dict, "synth_status", self.synth_status)
        self.alien_status = _keep_mapping(res_dict, "alien_status", self.alien_status)
        if not isinstance(res_dict.get("alien_status"), Mapping) and isinstance(
            raw_st := res_dict.get("state"), Mapping
        ):
            if isinstance(st_rs := raw_st.get("raid_stats"), Mapping):
                self.alien_status = _keep_mapping(st_rs, "alien_status", self.alien_status)
        self.merchant_status = _keep_mapping(res_dict, "merchant_status", self.merchant_status)
        self.space_pass_status = _keep_mapping(res_dict, "space_pass_status", self.space_pass_status)
        self.specialization_status = _keep_mapping(res_dict, "specialization", self.specialization_status)
