"""Post-execution side-effects: economy, transmitter, throttle, fleet slots, raids, and DB logs."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import re
import time

from backend.core import catalog as game_data
from backend.core.coords import normalize_coords
from backend.core.model import GameState, PlanetState, PlannedAction, count_in_flight_fleets_for_planet
from backend.core.standing_save import is_standing_save_action
from backend.core.target_blocks import cant_be_attacked_block_seconds
from backend.planner.heuristics import AI_ALIEN_FLEET_TAG, AI_INFRA_CARGO_TAG, AI_RAID_CARGO_TAG
from backend.runtime.bridge._commander_flow import merge_raid_wait_extra_details
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._context_init import BridgeConstants
from backend.runtime.bridge._escape_recall import record_escape_recall_outcome, record_p0_escape_launched
from backend.runtime.bridge._exec_preflight import compute_fleet_slot_busy_cooldown_s
from backend.runtime.bridge._exec_preflight_cache import cache_single_system_slots
from backend.runtime.bridge._exec_raid_record import record_executed_attack_raid
from backend.runtime.bridge._helpers import bounded_api_str, redact_api_payload, safe_api_float, safe_api_int
from backend.runtime.bridge._helpers_queue import extract_coords_from_text
from backend.runtime.bridge._hostile_slot_events import record_escape_blocked_no_slot
from backend.runtime.bridge._ledgers_fleet import max_fleet_slots_for_planet
from backend.runtime.bridge._ledgers_plan_eval import maybe_record_discovery_refusal_pause_event, safe_action_details
from backend.runtime.bridge._merchant_sync import record_transmitter_merchant_activation
from backend.runtime.bridge._save_cargo_events import record_escape_left_behind
from backend.runtime.bridge._shipyard_ledger import merge_build_ship_extra_details, record_shipyard_order_if_executed
from backend.runtime.bridge._starbase_cooldown import record_starbase_gather_cooldown_if_executed
from backend.runtime.bridge.intel_sync import IntelSyncService
from backend.runtime.bridge.ledgers import record_throttle_execution
from backend.runtime.bridge.lifecycle import BridgeLifecycleService
from backend.runtime.bridge.state_cache import StateCacheService
from backend.session.executor import ActionExecutor, ExecutionResult

_GAL_SYS_RE = re.compile(r"(\d{1,2}):(\d{1,3})", re.ASCII)
_COORDS_3_RE = re.compile(r"(\d{1,2}:\d{1,3}:\d{1,2})", re.ASCII)
_COORDS_2_OR_3_RE = re.compile(r"(\d{1,2}:\d{1,3}(?::\d{1,2})?)", re.ASCII)
_FLEET_KINDS: frozenset[str] = frozenset(
    {"ATTACK", "ALIEN_ATTACK", "SPY", "TRANSPORT", "STATION", "RECYCLE", "ESCAPE_FLIGHT", "COLONIZE"}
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
        raw_rates = executor.last_economy_rates
    except AttributeError:
        raw_rates = {}
    for pid, rates in (raw_rates or {}).items():
        if rates:
            ctx.economy_rates[int(pid)] = dict(rates)
            ctx.economy_sync_timestamps[int(pid)] = time.time()
            if ctx.db is not None:
                coords = next((p.coords for p in state.planets if p.planet_id == int(pid)), "")
                ctx.db.save_economy_rates(int(pid), coords, dict(rates))
    try:
        raw_slots = executor.last_galaxy_slots
    except AttributeError:
        raw_slots = []
    gal_slots = list(raw_slots or ())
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


def apply_transmitter_and_throttle_effects(
    ctx: BridgeContext,
    lifecycle: BridgeLifecycleService,
    hooks: ExecutionHooks,
    executor: ActionExecutor,
    state: GameState,
    res: ExecutionResult,
) -> None:
    """Record transmitter activations and blast-furnace throttle/overflow pause timestamps."""
    if res.action.kind == "ACTIVATE_TRANSMITTER":
        try:
            tm_info: object = executor.last_transmitter_info
        except AttributeError:
            tm_info = None
        tm_map: Mapping[str, object] | None = tm_info if isinstance(tm_info, Mapping) else None
        free_rem_val = (
            safe_api_int(tm_map.get("free_spins"), 0)
            if (tm_map is not None and tm_map.get("free_spins") is not None)
            else None
        )
        rew_val = str(tm_map.get("latest_reward") or "") if tm_map is not None else ""
        db_checked = bool(tm_map.get("daily_bonus_checked", True)) if tm_map is not None else True
        db_collected = bool(tm_map.get("daily_bonus_collected", False)) if tm_map is not None else False
        if res.executed:
            record_transmitter_merchant_activation(ctx, rew_val)
            if hooks.on_note_transmitter_activation is not None:
                hooks.on_note_transmitter_activation(
                    activated=True,
                    free_spins_remaining=free_rem_val,
                    reward=rew_val,
                    daily_bonus_checked=db_checked,
                    daily_bonus_collected=db_collected,
                    daily_bonus_available=False,
                )
        elif (
            hooks.on_note_transmitter_activation is not None
            and tm_map is not None
            and safe_api_int(tm_map.get("free_spins"), 1) <= 0
            and bool(res.validated)
        ):
            hooks.on_note_transmitter_activation(
                activated=False,
                free_spins_remaining=0,
                daily_bonus_checked=db_checked,
                daily_bonus_collected=db_collected,
                daily_bonus_available=False,
            )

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
        bu_map: Mapping[str, object] | None = bu_info if isinstance(bu_info, Mapping) else None
        if bu_map is not None and bool(bu_map.get("attempted", False)):
            raw_bid = bu_map.get("building_id") if bu_map.get("building_id") is not None else res.action.target_id
            bid_val = safe_api_int(raw_bid, 0) or None
            raw_upgrades = bu_map.get("upgrades")
            upgrades_arg = raw_upgrades if isinstance(raw_upgrades, Mapping) else None
            reason_val = str(bu_map.get("reason") or res.validation_error or res.message or "")
            hooks.on_record_building_upgrade_attempt(
                succeeded=bool(res.executed and bu_map.get("activated", False)),
                building_id=bid_val,
                reason="" if res.executed else reason_val,
                upgrades=upgrades_arg,
            )

    if res.executed and res.action.kind == "THROTTLE_BUILDING":
        record_throttle_execution(
            ctx,
            lifecycle.persist_runtime_state,
            state,
            planet_id=res.action.planet_id,
            target_id=res.action.target_id,
            target_level=res.action.target_level,
            reason=res.action.reason,
        )


def _record_observed_fleet_slots_fallback(
    ctx: BridgeContext, planet: PlanetState | None, available: int | None
) -> None:
    if planet is None or available is None or isinstance(available, bool):
        return
    avail_i = safe_api_int(available, -1)
    if avail_i < 0:
        return
    pid_i = int(planet.planet_id)
    b10_lvl = max(0, planet.building_level(10))
    changed = False
    if pid_i > 0 and ctx.observed_fleet_slots_by_pid.get(pid_i) != (b10_lvl, avail_i):
        ctx.observed_fleet_slots_by_pid[pid_i] = (b10_lvl, avail_i)
        changed = True
    if b10_lvl >= 1 and avail_i in (b10_lvl, b10_lvl + 1):
        new_off = avail_i - b10_lvl
        if ctx.observed_fleet_slot_base_offset != new_off:
            ctx.observed_fleet_slot_base_offset = new_off
            changed = True
    if changed:
        ctx.invalidate_dashboard_cache()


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
    origin_p = next((p for p in (state.planets or ()) if p.planet_id == pid_f), None)
    if res.observed_fleet_slots_available is not None:
        if hooks.on_record_observed_fleet_slots is not None:
            hooks.on_record_observed_fleet_slots(origin_p, res.observed_fleet_slots_available)
        else:
            _record_observed_fleet_slots_fallback(ctx, origin_p, res.observed_fleet_slots_available)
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
                    used_s = count_in_flight_fleets_for_planet(state, origin_p) if origin_p is not None else phys_s
                    record_escape_blocked_no_slot(
                        ctx, state, planet=origin_p, slots_used=max(used_s, phys_s), slots_max=phys_s, stage="execute"
                    )

    tname_f = game_data.safe_key(res.action.target_name) if res.action.target_name is not None else ""
    m_fcoords = _COORDS_3_RE.search(tname_f)
    f_coords = normalize_coords(m_fcoords.group(1)) if m_fcoords else ""
    if f_coords and res.target_cooldown_seconds is not None:
        cd_s = safe_api_float(res.target_cooldown_seconds, 0.0)
        b_reason = bounded_api_str(
            res.target_block_reason or res.message, default="Mission blocked by server protection"
        )
        if cd_s > 0.0:
            if not res.target_is_bash_block:
                cd_s = max(cd_s, cant_be_attacked_block_seconds(b_reason, default_seconds=cd_s))
            now_wall = time.time()
            until_ts = round(now_wall + cd_s, 3)
            ctx.target_blocks[f_coords] = (until_ts, b_reason)
            if ctx.db is not None:
                ctx.db.record_target_block(
                    f_coords,
                    blocked_until_ts=until_ts,
                    reason=b_reason,
                    is_bash=bool(res.target_is_bash_block),
                    ts=now_wall,
                )
                state_cache.refresh_raid_targets_locked(limit=100, state_override=state)
            else:
                ctx.raid_targets = state_cache.enrich_raid_targets(ctx.raid_targets)

    if f_coords and res.clear_target_debris:
        ctx.galaxy_debris_amounts.pop(f_coords, None)
        if ctx.db is not None:
            ctx.db.set_target_debris(f_coords, False)
            state_cache.refresh_raid_targets_locked(limit=100, state_override=state)
        else:
            updated_rt: list[dict[str, object]] = []
            for r_item in ctx.raid_targets:
                c_item = dict(r_item)
                if normalize_coords(str(c_item.get("coords") or c_item.get("target_coords") or "")) == f_coords:
                    c_item["has_debris"] = False
                updated_rt.append(c_item)
            ctx.raid_targets = tuple(updated_rt)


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
        if AI_RAID_CARGO_TAG in ship_reason or AI_ALIEN_FLEET_TAG in ship_reason:
            pass
        elif AI_INFRA_CARGO_TAG in ship_reason or (adaptive_exec and ship_sid in (1, 2)):
            if hooks.on_record_infra_transport_spend is not None:
                hooks.on_record_infra_transport_spend(res.action, ship_qty)
            lifecycle.persist_runtime_state()
        elif adaptive_exec and ship_sid != 9:
            if hooks.on_record_spare_ship_spend is not None:
                hooks.on_record_spare_ship_spend(res.action, ship_qty)
            lifecycle.persist_runtime_state()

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
        ctx,
        action=res.action,
        executed=res.executed,
        message=res.message,
        dry_run=dry_run,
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
        lifecycle.record_action_validation_notification_locked(cmd, res)
        lifecycle.persist_runtime_state()
