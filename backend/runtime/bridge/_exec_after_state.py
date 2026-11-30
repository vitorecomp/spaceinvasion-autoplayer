"""Post-execution state refresh, optional return-home sync, and response summary assembly."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace
import time

from backend.core.hostile_fast import is_p0_escape_action
from backend.core.model import GameState, PlannedAction
from backend.runtime.bridge._after_state_delta import attach_after_state_payload
from backend.runtime.bridge._alien_status import get_alien_status
from backend.runtime.bridge._boot_probation import note_snapshot_wall_ts
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._exec_postprocess import ExecutionHooks
from backend.runtime.bridge._exec_preflight_slots import note_live_spy_dispatch
from backend.runtime.bridge._helpers import redact_api_payload, sanitize_finite_json, sanitize_json_dict
from backend.runtime.bridge._helpers_sig import call_with_optional_priority, is_commander_automation_request
from backend.runtime.bridge._hostile_watch import apply_home_html_refresh
from backend.runtime.bridge._lock_timing import is_bot_command_summary
from backend.runtime.bridge._space_pass import get_space_pass_status
from backend.runtime.bridge._state_freshness import note_planet_page_seen
from backend.runtime.bridge.lifecycle import BridgeLifecycleService
from backend.runtime.bridge.merchant_status import get_merchant_public_status
from backend.runtime.bridge.snapshot import PreSanitizedJsonDict
from backend.runtime.bridge.specialization import get_specialization_dashboard_status
from backend.runtime.bridge.state_cache import StateCacheService
from backend.runtime.bridge.teleporter_status import get_teleporter_status
from backend.session.client import GameBrowserClient
from backend.session.executor import ExecutionResult

_PROMOTED_DETAIL_KEYS: tuple[str, ...] = tuple(
    (
        "row_text has_cancel_anchor cancel_text cancel_href other_anchor_hrefs abort_handler_where abort_handler_source "
        "abort_handler_callees abort_layer_visible abort_layer_html parsed planned_counts total_power total_cargo_room "
        "unused_power html origin_planet_id origin_coords galaxy system hole_level hole_keys hole my issue planned_ships "
        "planned_power planned_capacity expected_rewards invisible_attack last_alien_flight_error att si_galaxy si_sun "
        "result_type has_result has_position has_start_time result_galaxy result_sun result_keys hole_type si_hole_json "
        "result_hole_json hole_container_displayed polls probe verdict page_text from_particles_before "
        "from_particles_after to_particles_before to_particles_after cargo_moved form_controls flight_id "
        "confirmed_returning already_returning remaining_outbound_s operator_note play_count charges_before "
        "charges_after charges_dropped urplasma_before urplasma_after urplasma_changed multi_spin_locked prizes "
        "raw_banner_text guard_verdict frames_before frames_after"
    ).split()
)

_NO_REREAD_KINDS: frozenset[str] = frozenset(
    {"SCAN_GALAXY", "ALIEN_WAVE_SETUP", "SYNTH_PLACE_NODES", "ALIEN_ATTACK", "SPECIALIZATION_SPEND", "RECALL_FLEET"}
)
_TRACK_OBS_KINDS: frozenset[str] = frozenset(
    {
        "CANCEL_RESEARCH",
        "ESCAPE_FLIGHT",
        "COLONIZE_INSPECT",
        "SPACE_PASS_CLAIM",
        "MERCHANT_TRADE",
        "TELEPORTER_INSPECT",
        "TELEPORTER_JUMP",
    }
)


def _plan_after(hooks: ExecutionHooks, state: GameState) -> list[PlannedAction]:
    if is_bot_command_summary() or hooks.on_plan_with_context is None:
        return []
    actions = hooks.on_plan_with_context(state)
    if hooks.on_apply_fleet_slot_cooldowns is not None:
        return hooks.on_apply_fleet_slot_cooldowns(actions)
    return actions


def _extract_valid_observed_planet(res: ExecutionResult) -> tuple[int | None, bool | None]:
    raw_pid = res.observed_active_planet_id
    valid_pid = raw_pid if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) else None
    raw_conf = res.observed_active_planet_confirmed
    conf_bool = raw_conf if isinstance(raw_conf, bool) else None
    return valid_pid, conf_bool


def _record_with_updated_state(
    ctx: BridgeContext,
    state_cache: StateCacheService,
    state: GameState,
    res: ExecutionResult,
    res_updated: GameState,
    *,
    valid_obs_pid: int | None,
    obs_conf_bool: bool | None,
) -> GameState:
    if res.action.kind == "BUILD" and res.action.target_id == 9:
        ctx.last_shipyard_sync_at = 0.0
        ctx.last_shipyard_sync_sig = None
    elif res.action.kind == "BUILD" and res.action.target_id == 8:
        ctx.last_research_sync_at = 0.0
        ctx.last_research_sync_sig = None
        res_updated = replace(res_updated, research_offers=())
    state_to_record = res_updated
    if (
        obs_conf_bool is True
        and valid_obs_pid is not None
        and any(p.planet_id == valid_obs_pid for p in res_updated.planets)
        and res_updated.active_planet_id != valid_obs_pid
    ):
        state_to_record = replace(res_updated, active_planet_id=valid_obs_pid)
    if res.action.kind not in ("RESEARCH", "CANCEL_RESEARCH") and (
        state_to_record.active_planet_id != state.active_planet_id
        or {p.planet_id: p.building_level(8) for p in state_to_record.planets}
        != {p.planet_id: p.building_level(8) for p in state.planets}
    ):
        state_to_record = replace(state_to_record, research_offers=())
    if res.executed and res.action.kind == "CANCEL_RESEARCH" and ctx.last_state is not None:
        if any(q.category == "research" for q in ctx.last_state.active_queues):
            ctx.last_state = replace(
                ctx.last_state, active_queues=tuple(q for q in ctx.last_state.active_queues if q.category != "research")
            )
    after_state = state_cache.record_state(
        state_to_record,
        fetched_buildings=(res.action.kind in ("BUILD", "DEMOLISH_BUILDING")),
        fetched_research=(res.action.kind in ("RESEARCH", "CANCEL_RESEARCH")),
        fetched_shipyard=(res.action.kind == "BUILD_SHIP"),
        fetched_home=(res.action.kind == "CLAIM_TUTORIAL"),
        observed_active_planet=(obs_conf_bool is True),
    )
    if obs_conf_bool is False and len(after_state.planets) > 1:
        ctx.active_planet_confirmed = False
    return after_state


def _record_after_spy(
    ctx: BridgeContext,
    state_cache: StateCacheService,
    state: GameState,
    *,
    action: PlannedAction | None = None,
    valid_obs_pid: int | None,
    obs_conf_bool: bool | None,
) -> GameState:
    note_live_spy_dispatch(ctx, action, now_mono=time.monotonic(), now_ts=time.time())
    state_to_record = state
    obs_flag = obs_conf_bool is True
    if obs_flag:
        if (
            valid_obs_pid is not None
            and any(p.planet_id == valid_obs_pid for p in state.planets)
            and state.active_planet_id != valid_obs_pid
        ):
            state_to_record = replace(state, active_planet_id=valid_obs_pid, research_offers=())
            ctx.last_research_sync_sig = None
    after_state = state_cache.record_state(
        state_to_record,
        fetched_buildings=(ctx.last_buildings_fetched and state_to_record.active_planet_id == state.active_planet_id),
        fetched_home=False,
        observed_active_planet=obs_flag,
        update_snapshot_ts=False,
    )
    if obs_conf_bool is False and len(after_state.planets) > 1:
        ctx.active_planet_confirmed = False
    return after_state


def _reread_snapshot_after_exec(
    ctx: BridgeContext,
    state_cache: StateCacheService,
    client: GameBrowserClient,
    state: GameState,
    res: ExecutionResult,
    *,
    valid_obs_pid: int | None,
    obs_conf_bool: bool | None,
) -> GameState:
    ctx.last_snapshot_at = 0.0
    note_snapshot_wall_ts(ctx, now_wall=0.0)
    if res.action.kind == "BUILD" and res.action.target_id == 9:
        ctx.last_shipyard_sync_at = 0.0
        ctx.last_shipyard_sync_sig = None
    elif res.action.kind == "BUILD" and res.action.target_id == 8:
        ctx.last_research_sync_at = 0.0
        ctx.last_research_sync_sig = None
    inc_b = res.action.kind in ("BUILD", "DEMOLISH_BUILDING", "CLAIM_TUTORIAL")
    inc_r = res.action.kind in ("RESEARCH", "CANCEL_RESEARCH")
    inc_h = res.action.kind == "CLAIM_TUTORIAL"
    snap = state_cache.read_snapshot(
        client,
        include_buildings=inc_b,
        include_research=inc_r,
        include_shipyard=False,
        include_home=inc_h,
        return_home=False,
        priority="interactive",
    )
    try:
        obs_active = bool(client.last_snapshot_observed_active_planet)
    except AttributeError:
        obs_active = False
    if obs_conf_bool is True:
        obs_active = True
        if (
            valid_obs_pid is not None
            and any(p.planet_id == valid_obs_pid for p in snap.planets)
            and snap.active_planet_id != valid_obs_pid
        ):
            snap = replace(snap, active_planet_id=valid_obs_pid)
    if (res.action.kind == "BUILD" and res.action.target_id == 8) or (
        not inc_r
        and (
            snap.active_planet_id != state.active_planet_id
            or {p.planet_id: p.building_level(8) for p in snap.planets}
            != {p.planet_id: p.building_level(8) for p in state.planets}
        )
    ):
        snap = replace(snap, research_offers=())
        ctx.last_research_sync_sig = None
    if res.executed and res.action.kind == "CANCEL_RESEARCH" and ctx.last_state is not None:
        if any(q.category == "research" for q in ctx.last_state.active_queues):
            ctx.last_state = replace(
                ctx.last_state, active_queues=tuple(q for q in ctx.last_state.active_queues if q.category != "research")
            )
    try:
        obs_home = bool(client.last_snapshot_observed_home)
    except AttributeError:
        obs_home = True
    after_state = state_cache.record_state(
        snap,
        fetched_buildings=inc_b,
        fetched_research=inc_r,
        fetched_home=bool(inc_h and obs_home),
        observed_active_planet=obs_active,
    )
    if obs_conf_bool is False and len(after_state.planets) > 1:
        ctx.active_planet_confirmed = False
    return after_state


def _handle_return_home(
    ctx: BridgeContext,
    state_cache: StateCacheService,
    client: GameBrowserClient,
    after_state: GameState,
) -> GameState:
    ret_html = call_with_optional_priority(client.navigate_menu, "internalHome", priority="interactive")
    try:
        tut_cap: object = client.last_tutorial_escape_capture
    except AttributeError:
        tut_cap = None
    return apply_home_html_refresh(
        ctx,
        state_cache.record_state,
        after_state,
        ret_html,
        tutorial_capture=tut_cap,
    )


def refresh_after_state_and_plan(
    ctx: BridgeContext,
    state_cache: StateCacheService,
    hooks: ExecutionHooks,
    client: GameBrowserClient | None,
    state: GameState,
    res: ExecutionResult,
    *,
    dry_run: bool,
    return_home: bool,
) -> tuple[GameState | None, list[PlannedAction]]:
    """Record post-execution state snapshot (handling all action branches) and compute next plan."""
    after_state: GameState | None = None
    res_updated = res.updated_state
    valid_obs_pid, obs_conf_bool = _extract_valid_observed_planet(res)
    if res.executed and not dry_run:
        note_planet_page_seen(ctx, res.action.planet_id)
        if state.tutorial is not None and not state.tutorial.can_complete and res.action.kind != "CLAIM_TUTORIAL":
            ctx.last_home_at = None
        if res.action.kind == "SPY":
            note_live_spy_dispatch(ctx, res.action, now_mono=time.monotonic(), now_ts=time.time())

    cmd_paused = is_commander_automation_request() and bool(ctx.bot_control.get("paused"))
    if res.executed and (
        res.action.kind in _NO_REREAD_KINDS
        or (cmd_paused and not isinstance(res_updated, GameState) and res.action.kind != "SPY")
    ):
        next_st = res_updated if (is_p0_escape_action(res.action) and isinstance(res_updated, GameState)) else state
        after_state = state_cache.record_state(
            next_st,
            fetched_buildings=ctx.last_buildings_fetched,
            fetched_home=False,
            observed_active_planet=False,
            update_snapshot_ts=False,
        )
        after_plan = _plan_after(hooks, after_state)
    elif res.executed and isinstance(res_updated, GameState):
        after_state = _record_with_updated_state(
            ctx, state_cache, state, res, res_updated, valid_obs_pid=valid_obs_pid, obs_conf_bool=obs_conf_bool
        )
        after_plan = _plan_after(hooks, after_state)
    elif res.executed and res.action.kind == "SPY":
        after_state = _record_after_spy(
            ctx, state_cache, state, action=res.action, valid_obs_pid=valid_obs_pid, obs_conf_bool=obs_conf_bool
        )
        after_plan = _plan_after(hooks, after_state)
    elif res.executed and client is not None:
        after_state = _reread_snapshot_after_exec(
            ctx, state_cache, client, state, res, valid_obs_pid=valid_obs_pid, obs_conf_bool=obs_conf_bool
        )
        after_plan = _plan_after(hooks, after_state)
    else:
        state_to_record = res_updated if (not dry_run and isinstance(res_updated, GameState)) else state
        obs_flag = False
        track_obs = (not dry_run) or res.action.kind in _TRACK_OBS_KINDS
        if track_obs and obs_conf_bool is True:
            obs_flag = True
            if (
                valid_obs_pid is not None
                and any(p.planet_id == valid_obs_pid for p in state_to_record.planets)
                and state_to_record.active_planet_id != valid_obs_pid
            ):
                state_to_record = replace(state_to_record, active_planet_id=valid_obs_pid, research_offers=())
                ctx.last_research_sync_sig = None
        merged_state = state_cache.record_state(
            state_to_record,
            fetched_buildings=(
                ctx.last_buildings_fetched and state_to_record.active_planet_id == state.active_planet_id
            ),
            fetched_home=False,
            observed_active_planet=obs_flag,
            update_snapshot_ts=isinstance(res_updated, GameState) and not dry_run,
        )
        if not dry_run and obs_conf_bool is False and len(merged_state.planets) > 1:
            ctx.active_planet_confirmed = False
        after_plan = _plan_after(hooks, merged_state)

    if (
        return_home
        and not cmd_paused
        and res.executed
        and client is not None
        and after_state is not None
        and not (res.action.kind == "CLAIM_TUTORIAL" and isinstance(res_updated, GameState))
    ):
        after_state = _handle_return_home(ctx, state_cache, client, after_state)
        after_plan = _plan_after(hooks, after_state)

    return after_state, after_plan


def build_execution_summary(
    ctx: BridgeContext,
    lifecycle: BridgeLifecycleService,
    hooks: ExecutionHooks,
    cmd: str,
    res: ExecutionResult,
    after_state: GameState | None,
    after_plan: list[PlannedAction],
    *,
    serialize_action_fn: Callable[[PlannedAction, GameState | None], dict[str, object]],
) -> dict[str, object]:
    """Assemble the exact legacy action-execution API response dictionary."""
    bot_summary = is_bot_command_summary()
    next_action = None if bot_summary else (serialize_action_fn(after_plan[0], after_state) if after_plan else None)
    summary: dict[str, object] = {
        "ok": True,
        "command": cmd,
        "executed": res.executed,
        "validated": bool(res.validated),
        "validation_error": redact_api_payload(res.validation_error),
        "dry_run": res.dry_run,
        "message": redact_api_payload(res.message),
        "action": serialize_action_fn(res.action, None),
        "next_action": next_action,
    }
    if res.details is not None:
        redacted_details = redact_api_payload(res.details)
        summary["inspection"] = redacted_details
        if isinstance(redacted_details, Mapping):
            for key in _PROMOTED_DETAIL_KEYS:
                if key in redacted_details:
                    summary[key] = redacted_details[key]
    if res.action.kind in ("SPACE_PASS_CLAIM", "MERCHANT_TRADE", "ALIEN_ATTACK", "ALIEN_PROBE", "ALIEN_WAVE_SETUP"):
        if res.action.kind == "MERCHANT_TRADE" or (
            res.action.kind == "SPACE_PASS_CLAIM" and not res.dry_run and res.executed
        ):
            summary["merchant_status"] = get_merchant_public_status(ctx)
        if res.action.kind == "SPACE_PASS_CLAIM" and not res.dry_run:
            summary["space_pass_status"] = get_space_pass_status(ctx)
        if res.action.kind.startswith("ALIEN_"):
            summary["alien_status"] = get_alien_status(ctx)
    if res.action.kind == "SPECIALIZATION_SPEND":
        summary["specialization"] = get_specialization_dashboard_status(ctx)
    if res.action.kind in ("TELEPORTER_INSPECT", "TELEPORTER_JUMP"):
        summary["teleporter"] = get_teleporter_status(ctx)
    if after_state is not None:
        raid_fn = None if is_p0_escape_action(res.action) else hooks.on_attach_raid_stats
        attach_after_state_payload(summary, ctx, after_state, res.action, attach_raid_stats_fn=raid_fn)
    if ctx.db is not None:
        summary["manual_queue"] = sanitize_finite_json(ctx.db.get_manual_queue(status="pending", limit=200))
        if not bot_summary:
            summary["notifications"] = sanitize_finite_json(lifecycle.get_notifications_summary_locked())
    if is_commander_automation_request() and bool(ctx.bot_control.get("paused")):
        summary["paused"] = True
    return PreSanitizedJsonDict(sanitize_json_dict(summary))
