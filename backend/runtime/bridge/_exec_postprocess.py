"""Post-execution side-effects: economy, transmitter, throttle, fleet slots, raids, and DB logs."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import re
import time

from backend.core import catalog as game_data
from backend.core.coords import normalize_coords
from backend.core.model import GameState, PlanetState, PlannedAction
from backend.core.standing_save import is_standing_save_action
from backend.planner.heuristics import (
    AI_ALIEN_FLEET_TAG,
    AI_INFRA_CARGO_TAG,
    AI_RAID_CARGO_TAG,
    COLONY_ESCAPE_RESERVE_TAG,
)
from backend.runtime.bridge._browser_restart_state import note_standing_save_launched
from backend.runtime.bridge._commander_flow import merge_raid_wait_extra_details
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._context_init import BridgeConstants
from backend.runtime.bridge._escape_recall import record_escape_recall_outcome, record_p0_escape_launched
from backend.runtime.bridge._event_planets import record_event_flight_outcome
from backend.runtime.bridge._exec_preflight import compute_fleet_slot_busy_cooldown_s
from backend.runtime.bridge._exec_preflight_cache import cache_single_system_slots
from backend.runtime.bridge._exec_raid_record import record_executed_attack_raid, sync_target_block_and_debris
from backend.runtime.bridge._helpers import bounded_api_str, redact_api_payload, safe_api_int
from backend.runtime.bridge._helpers_queue import extract_coords_from_text
from backend.runtime.bridge._hostile_slot_events import record_escape_blocked_no_slot
from backend.runtime.bridge._ledgers_fleet import (
    effective_used_fleet_slots,
    max_fleet_slots_for_planet,
    record_observed_fleet_slots,
)
from backend.runtime.bridge._ledgers_plan_eval import maybe_record_discovery_refusal_pause_event, safe_action_details
from backend.runtime.bridge._ledgers_transmitter import record_transmitter_failure
from backend.runtime.bridge._merchant_sync import record_transmitter_merchant_activation
from backend.runtime.bridge._runtime_persist_scope import persist_or_defer_runtime_state
from backend.runtime.bridge._save_cargo_events import record_escape_left_behind
from backend.runtime.bridge._shipyard_ledger import (
    merge_build_ship_extra_details,
    record_colony_escape_reserve_order_if_executed,
    record_shipyard_order_if_executed,
)
from backend.runtime.bridge._starbase_cooldown import record_starbase_gather_cooldown_if_executed
from backend.runtime.bridge._transmitter_multi import handle_transmitter_multi_postprocess_alerts
from backend.runtime.bridge._transmitter_reconcile import extract_transmitter_postprocess_kwargs
from backend.runtime.bridge.intel_sync import IntelSyncService
from backend.runtime.bridge.ledgers import record_throttle_execution
from backend.runtime.bridge.lifecycle import BridgeLifecycleService
from backend.runtime.bridge.state_cache import StateCacheService
from backend.runtime.bridge.urplasma_status import apply_urplasma_postprocess_effects
from backend.session.executor import ActionExecutor, ExecutionResult

_GAL_SYS_RE = re.compile(r"(\d{1,2}):(\d{1,3})", re.ASCII)
_COORDS_3_RE = re.compile(r"(\d{1,2}:\d{1,3}:\d{1,2})", re.ASCII)
_COORDS_2_OR_3_RE = re.compile(r"(\d{1,2}:\d{1,3}(?::\d{1,2})?)", re.ASCII)
_FLEET_KINDS: frozenset[str] = frozenset(
    {"ATTACK", "ALIEN_ATTACK", "SPY", "EVENT_FLIGHT", "TRANSPORT", "STATION", "RECYCLE", "ESCAPE_FLIGHT", "COLONIZE"}
)


@dataclass
class ExecutionHooks:
    """Explicit post-construction callbacks injected into `ActionExecutionService`."""

    on_plan_with_context: Callable[[GameState], list[PlannedAction]] | None = None
    on_serialize_action: Callable[[PlannedAction, GameState | None], dict[str, object]] | None = None
    on_note_transmitter_activation: Callable[..., dict[str, object]] | None = None
    on_record_building_upgrades_observed: Callable[..., dict[str, object]] | None = None
    on_record_building_upgrade_attempt: Callable[..., dict[str, object]] | None = None
    on_record_synth_state: Callable[..., dict[str, object]] | None = None
    on_record_transport_dispatch: Callable[..., None] | None = None
    on_record_infra_transport_spend: Callable[[PlannedAction, int], None] | None = None
    on_record_spare_ship_spend: Callable[[PlannedAction, int], None] | None = None
    on_record_observed_fleet_slots: Callable[[PlanetState | None, int | None], None] | None = None
    on_apply_fleet_slot_cooldowns: Callable[..., list[PlannedAction]] | None = None
    on_record_manual_queue_completion: Callable[..., None] | None = None
    on_publish_snapshot: Callable[[], None] | None = None
    on_refresh_bot_status: Callable[[], None] | None = None
    on_attach_raid_stats: Callable[[GameState], GameState] | None = None


def apply_live_economy_and_galaxy_effects(
    ctx: BridgeContext,
    intel_sync: IntelSyncService,
    executor: ActionExecutor,
    state: GameState,
    res: ExecutionResult,
) -> None:
    """Persist observed economy rates and galaxy slots/scans after a live execution."""
    try:
        raw_rates: object = executor.last_economy_rates
    except AttributeError:
        raw_rates = {}
    for pid, rates in (raw_rates if isinstance(raw_rates, Mapping) else {}).items():
        if rates:
            ctx.economy_rates[int(pid)] = dict(rates)
            ctx.economy_sync_timestamps[int(pid)] = time.time()
            if ctx.db is not None:
                coords = next((p.coords for p in state.planets if p.planet_id == int(pid)), "")
                ctx.db.save_economy_rates(int(pid), coords, dict(rates))
    try:
        raw_slots: object = executor.last_galaxy_slots
    except AttributeError:
        raw_slots = []
    gal_slots = list(raw_slots or ()) if isinstance(raw_slots, list | tuple) else []
    if gal_slots:
        intel_sync.persist_galaxy_slots(gal_slots)
        executor.last_galaxy_slots = []
        if res.action.kind != "SCAN_GALAXY":
            cache_single_system_slots(ctx, gal_slots)
    if res.executed and res.action.kind == "SCAN_GALAXY":
        msg_txt = f"{bounded_api_str(res.message, default='')} {bounded_api_str(res.action.target_name, default='')}"
        m_sys = _GAL_SYS_RE.search(msg_txt)
        if m_sys:
            intel_sync.persist_galaxy_scan(int(m_sys.group(1)), int(m_sys.group(2)), gal_slots)


def _record_transmitter_activation_postprocess(
    ctx: BridgeContext,
    hooks: ExecutionHooks,
    executor: ActionExecutor,
    res: ExecutionResult,
) -> None:
    try:
        tm_info: object = executor.last_transmitter_info
    except AttributeError:
        tm_info = None
    tm_map: Mapping[str, object] | None = tm_info if isinstance(tm_info, Mapping) else None
    handle_transmitter_multi_postprocess_alerts(ctx, tm_map)
    free_rem, rew_val, common_kw = extract_transmitter_postprocess_kwargs(tm_map)
    if res.executed:
        record_transmitter_merchant_activation(ctx, rew_val)
        if hooks.on_note_transmitter_activation is not None:
            hooks.on_note_transmitter_activation(
                activated=True, free_spins_remaining=free_rem, reward=rew_val, **common_kw
            )
    elif (
        hooks.on_note_transmitter_activation is not None
        and tm_map is not None
        and (safe_api_int(tm_map.get("free_spins"), 1) <= 0 or safe_api_int(tm_map.get("spendable_spins"), 1) <= 0)
        and bool(res.validated)
    ):
        hooks.on_note_transmitter_activation(
            activated=False,
            free_spins_remaining=free_rem if free_rem is not None else 0,
            reward=rew_val,
            **common_kw,
        )
    elif not bool(res.dry_run) and not bool(res.validated):
        raw_rows = common_kw["history_rows"]
        record_transmitter_failure(
            ctx,
            reason=str(res.validation_error or res.message or ""),
            history_rows=raw_rows if isinstance(raw_rows, (list, tuple)) else None,
        )


def apply_transmitter_and_throttle_effects(
    ctx: BridgeContext,
    lifecycle: BridgeLifecycleService,
    hooks: ExecutionHooks,
    executor: ActionExecutor,
    state: GameState,
    res: ExecutionResult,
) -> None:
    """Record transmitter activations and blast-furnace throttle/overflow pause timestamps."""
    apply_urplasma_postprocess_effects(ctx, executor, state, res)
    if res.action.kind == "ACTIVATE_TRANSMITTER":
        _record_transmitter_activation_postprocess(ctx, hooks, executor, res)

    try:
        raw_bu_map: object = executor.last_building_upgrades
    except AttributeError:
        raw_bu_map = None
    if isinstance(raw_bu_map, Mapping) and raw_bu_map and hooks.on_record_building_upgrades_observed is not None:
        hooks.on_record_building_upgrades_observed(raw_bu_map)

    if res.action.kind == "ACTIVATE_BUILDING_UPGRADE" and hooks.on_record_building_upgrade_attempt is not None:
        try:
            bu_info: object = executor.last_building_upgrade_info
        except AttributeError:
            bu_info = None
        if isinstance(bu_info, Mapping) and bool(bu_info.get("attempted", False)):
            raw_bid = bu_info.get("building_id") if bu_info.get("building_id") is not None else res.action.target_id
            raw_up = bu_info.get("upgrades")
            hooks.on_record_building_upgrade_attempt(
                succeeded=bool(res.executed and bu_info.get("activated", False)),
                building_id=safe_api_int(raw_bid, 0) or None,
                reason="" if res.executed else str(bu_info.get("reason") or res.validation_error or res.message or ""),
                upgrades=raw_up if isinstance(raw_up, Mapping) else None,
            )

    if res.executed and res.action.kind == "THROTTLE_BUILDING":
        act = res.action
        record_throttle_execution(
            ctx,
            lambda: persist_or_defer_runtime_state(ctx, lifecycle.persist_runtime_state),
            state,
            planet_id=act.planet_id,
            target_id=act.target_id,
            target_level=act.target_level,
            reason=act.reason,
        )


def apply_fleet_and_target_block_effects(
    ctx: BridgeContext,
    state_cache: StateCacheService,
    hooks: ExecutionHooks,
    state: GameState,
    res: ExecutionResult,
) -> None:
    """Update observed fleet slots, fleet-slot cooldowns, server protection blocks, and debris clears."""
    if res.action.kind not in _FLEET_KINDS:
        return
    pid_f = game_data.cap_json_int(safe_api_int(res.action.planet_id, 0))
    eff_state = res.updated_state if res.updated_state is not None else state
    origin_p = next((p for p in (state.planets or ()) if p.planet_id == pid_f), None)
    if res.observed_fleet_slots_available is not None or res.observed_fleet_slots_filled is not None:
        if hooks.on_record_observed_fleet_slots is not None and res.observed_fleet_slots_available is not None:
            hooks.on_record_observed_fleet_slots(origin_p, res.observed_fleet_slots_available)
        else:
            record_observed_fleet_slots(ctx, origin_p, res.observed_fleet_slots_available)
        if res.observed_fleet_slots_filled is not None:
            record_observed_fleet_slots(ctx, origin_p, None, filled=res.observed_fleet_slots_filled, state=eff_state)
    if pid_f > 0:
        if res.executed:
            ctx.fleet_slot_cooldown_until.pop(pid_f, None)
        else:
            msg_l = bounded_api_str(res.message, default="").lower()
            if any(marker in msg_l for marker in BridgeConstants.FLEET_SLOT_BUSY_MARKERS):
                cd_dur_s = compute_fleet_slot_busy_cooldown_s(ctx, state, origin_p)
                ctx.fleet_slot_cooldown_until[pid_f] = time.monotonic() + cd_dur_s
                if res.action.kind == "ESCAPE_FLIGHT" and not is_standing_save_action(res.action):
                    phys_s = max_fleet_slots_for_planet(ctx, origin_p)
                    used_s = effective_used_fleet_slots(ctx, state, origin_p) if origin_p is not None else phys_s
                    obs_f = (
                        safe_api_int(res.observed_fleet_slots_filled, -1)
                        if res.observed_fleet_slots_filled is not None
                        else -1
                    )
                    record_escape_blocked_no_slot(
                        ctx,
                        state,
                        planet=origin_p,
                        slots_used=max(used_s, obs_f, phys_s),
                        slots_max=phys_s,
                        stage="execute",
                    )

    record_event_flight_outcome(ctx, state, res)
    sync_target_block_and_debris(ctx, state_cache, state, res)


def apply_raid_transport_ship_colony_effects(
    ctx: BridgeContext,
    state_cache: StateCacheService,
    intel_sync: IntelSyncService,
    lifecycle: BridgeLifecycleService,
    hooks: ExecutionHooks,
    state: GameState,
    res: ExecutionResult,
    cmd: str,
) -> None:
    """Record raids, transport dispatches, AI ship budget spends, and colony outcomes."""
    record_executed_attack_raid(ctx, state_cache, state, res)
    record_p0_escape_launched(ctx, state, res)
    record_escape_recall_outcome(ctx, state, res, dry_run=False)
    if res.executed and not res.dry_run and is_standing_save_action(res.action):
        note_standing_save_launched(ctx)

    if res.executed and res.action.kind == "TRANSPORT" and hooks.on_record_transport_dispatch is not None:
        orig_tr = normalize_coords(str(res.action.planet_coords or ""))
        if not orig_tr:
            orig_p = next((p for p in state.planets if p.planet_id == res.action.planet_id), None)
            orig_tr = normalize_coords(orig_p.coords or "") if orig_p is not None else ""
        dest_tr = extract_coords_from_text(res.action.target_name or "") or extract_coords_from_text(res.message or "")
        if orig_tr and dest_tr and res.action.cost and not res.action.cost.is_zero():
            hooks.on_record_transport_dispatch(
                origin_coords=orig_tr,
                dest_coords=dest_tr,
                cargo=res.action.cost,
                ships=bounded_api_str(res.message, default="")[:140],
                source="dispatch",
            )

    if res.executed and res.action.kind == "BUILD_SHIP":
        ship_sid = game_data.safe_optional_int(res.action.target_id, None)
        ship_qty = max(1, safe_api_int(res.action.target_level, 1))
        adaptive_exec = bool(ctx.strategy_config.ai_adaptive_execution)
        ship_reason = str(res.action.reason or "")
        if (
            AI_RAID_CARGO_TAG in ship_reason
            or AI_ALIEN_FLEET_TAG in ship_reason
            or COLONY_ESCAPE_RESERVE_TAG in ship_reason
        ):
            pass
        elif AI_INFRA_CARGO_TAG in ship_reason or (adaptive_exec and ship_sid in (1, 2)):
            if hooks.on_record_infra_transport_spend is not None:
                hooks.on_record_infra_transport_spend(res.action, ship_qty)
            persist_or_defer_runtime_state(ctx, lifecycle.persist_runtime_state)
        elif adaptive_exec and ship_sid != 9:
            if hooks.on_record_spare_ship_spend is not None:
                hooks.on_record_spare_ship_spend(res.action, ship_qty)
            persist_or_defer_runtime_state(ctx, lifecycle.persist_runtime_state)

    if res.action.kind in ("COLONIZE", "ABANDON_COLONY"):
        intel_sync.record_colony_dispatch_outcome_locked(state, res, cmd)
    record_escape_left_behind(ctx, state, res)


def record_action_and_manual_queue(
    ctx: BridgeContext,
    lifecycle: BridgeLifecycleService,
    hooks: ExecutionHooks,
    cmd: str,
    res: ExecutionResult,
    *,
    dry_run: bool,
    manual_queue_id: int | None,
    source: str,
    extra_details: Mapping[str, object] | None = None,
) -> None:
    """Append action telemetry to DB, complete matching manual queue entries, and raise alerts."""
    record_starbase_gather_cooldown_if_executed(ctx, res, dry_run=dry_run)
    record_shipyard_order_if_executed(ctx, res, dry_run=dry_run)
    record_colony_escape_reserve_order_if_executed(ctx, res, dry_run=dry_run)
    if (
        not dry_run
        and res.action.kind == "BUILD_SHIP"
        and safe_api_int(res.action.target_id, 0) == 16
        and (flush_pid := safe_api_int(res.action.planet_id, 0)) > 0
    ):
        ctx.plan_eval.night_flush_attempted_pids.add(flush_pid)
    if ctx.db is None:
        return
    merged_extra = merge_raid_wait_extra_details(
        ctx,
        res.action,
        executed=res.executed,
        dry_run=dry_run,
        extra_details=merge_build_ship_extra_details(res, extra_details, dry_run=dry_run),
    )
    details = safe_action_details(
        ctx,
        res.action,
        extra_details=merged_extra,
        redacted_inspection=redact_api_payload(res.details) if res.details is not None else None,
    )
    ctx.db.record_action(
        source=source,
        command=cmd,
        action=res.action,
        executed=res.executed,
        dry_run=res.dry_run,
        message=res.message,
        details=details,
    )
    maybe_record_discovery_refusal_pause_event(
        ctx, action=res.action, executed=res.executed, message=res.message, dry_run=dry_run
    )
    if res.executed and not dry_run:
        if manual_queue_id is not None and hooks.on_record_manual_queue_completion is not None:
            hooks.on_record_manual_queue_completion(manual_queue_id, res.message)
        act_tname = game_data.safe_key(res.action.target_name) if res.action.target_name is not None else ""
        m_tc = _COORDS_2_OR_3_RE.search(act_tname)
        exec_lvl = game_data.safe_optional_int(res.action.target_level, None)
        ctx.db.complete_matching_manual_command(
            kind=res.action.kind,
            planet_id=game_data.safe_int(res.action.planet_id, 0),
            target_id=game_data.safe_optional_int(res.action.target_id, None),
            target_coords=m_tc.group(1) if m_tc else act_tname,
            executed_level=exec_lvl if res.action.kind in ("BUILD", "DEMOLISH_BUILDING", "RESEARCH") else None,
            executed_qty=exec_lvl if res.action.kind == "BUILD_SHIP" else None,
            message=res.message,
        )
        ctx.dash_ag_cache_json = None
    if not dry_run:
        if not (res.executed and res.validated):
            lifecycle.record_action_validation_notification_locked(cmd, res)
        persist_or_defer_runtime_state(ctx, lifecycle.persist_runtime_state)


def reconcile_post_action_notifications(
    lifecycle: BridgeLifecycleService,
    cmd: str,
    res: ExecutionResult,
    after_state: GameState | None,
    *,
    dry_run: bool,
    source: str,
) -> None:
    """Reconcile resolved notifications using the refreshed post-action snapshot."""
    if not dry_run and res.executed and res.validated:
        eff_st = after_state if after_state is not None else res.updated_state
        lifecycle.reconcile_notifications_after_action_locked(cmd, res, state=eff_st, source=source)
