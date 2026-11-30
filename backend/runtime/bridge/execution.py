"""Action execution orchestrator: preflight guards, executor dispatch, side-effects, and summary."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, replace
import logging
import time

from backend.core.hostile_fast import is_p0_escape_action
from backend.core.merchant_status import is_merchant_window_closed
from backend.core.model import GameState, PlanetState, PlannedAction
from backend.core.page_purpose import RANK_ACTION, page_purpose
from backend.planner.heuristics import attach_action_etas
from backend.runtime.bridge import _runtime_persist_scope as _persist_scope
from backend.runtime.bridge._alien_status import record_alien_attack_outcome, record_alien_setup_result
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._exec_after_state import build_execution_summary, refresh_after_state_and_plan
from backend.runtime.bridge._exec_postprocess import (
    ExecutionHooks,
    apply_fleet_and_target_block_effects,
    apply_live_economy_and_galaxy_effects,
    apply_raid_transport_ship_colony_effects,
    apply_transmitter_and_throttle_effects,
    reconcile_post_action_notifications,
    record_action_and_manual_queue,
)
from backend.runtime.bridge._exec_preflight import (
    check_fleet_origin_slots_preflight,
    check_hostile_live_galaxy_preflight,
    check_recycle_live_galaxy_preflight,
    check_spy_reserved_slots_preflight,
)
from backend.runtime.bridge._fleet_launch_telemetry import build_fleet_launch_telemetry
from backend.runtime.bridge._helpers import sanitize_json_dict
from backend.runtime.bridge._helpers_sig import supports_kwarg
from backend.runtime.bridge._intel_messages import extract_client_current_url
from backend.runtime.bridge._ledgers_fleet import max_fleet_slots_for_planet
from backend.runtime.bridge._ledgers_synth import record_executor_synth_outcome
from backend.runtime.bridge._ledgers_transmitter import attach_transmitter_execution_state
from backend.runtime.bridge._lifecycle_gates import note_executed_action_for_gate_ledger
from backend.runtime.bridge._lock_timing import timed_cmd_phase
from backend.runtime.bridge._p0_deferred_persist import flush_p0_deferred_persist, p0_escape_exec_fast_scope
from backend.runtime.bridge._planet_switch_hold import (
    record_planet_switch_hold_outcome,
    sync_interrupted_execution_planet_state,
)
from backend.runtime.bridge._shutdown import clear_browser_command_marker, update_inflight_browser_action
from backend.runtime.bridge._snapshot_rebuilder import mark_snapshot_dirty_for
from backend.runtime.bridge._transport_exec_meta import prepare_execution_state
from backend.runtime.bridge.intel_sync import IntelSyncService
from backend.runtime.bridge.lifecycle import BridgeLifecycleService
from backend.runtime.bridge.merchant_status import get_merchant_status, record_merchant_trade_outcome
from backend.runtime.bridge.operator_alerts import notify_action_executed
from backend.runtime.bridge.space_pass_auto import record_space_pass_claim_outcome
from backend.runtime.bridge.specialization import note_specialization_tutorial_completed
from backend.runtime.bridge.specialization_alerts import record_specialization_outcome
from backend.runtime.bridge.state_cache import StateCacheService
from backend.runtime.bridge.teleporter_status import record_teleporter_execution_outcome
from backend.runtime.bridge.universe_guard import (
    is_universe_mismatch_blocked,
    raise_if_automation_blocked,
    verify_or_stamp_live_universe,
)
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client import GameBrowserClient, RateLimitError, p0_limiter_exempt_scope
from backend.session.executor import ActionExecutor, ExecutionResult, build_merchant_window_closed_result


class ActionExecutionService:
    """Owns preflight verification, live/dry execution, side-effect persistence, and summary building."""

    def __init__(
        self,
        ctx: BridgeContext,
        state_cache: StateCacheService,
        intel_sync: IntelSyncService,
        lifecycle: BridgeLifecycleService,
    ) -> None:
        self._ctx = ctx
        self._state_cache = state_cache
        self._intel_sync = intel_sync
        self._lifecycle = lifecycle
        self._hooks = ExecutionHooks()

    def bind_hooks(
        self,
        *,
        on_plan_with_context: Callable[[GameState], list[PlannedAction]] | None = None,
        on_serialize_action: Callable[[PlannedAction, GameState | None], dict[str, object]] | None = None,
        on_note_transmitter_activation: Callable[..., dict[str, object]] | None = None,
        on_record_building_upgrades_observed: Callable[..., dict[str, object]] | None = None,
        on_record_building_upgrade_attempt: Callable[..., dict[str, object]] | None = None,
        on_record_synth_state: Callable[..., dict[str, object]] | None = None,
        on_record_transport_dispatch: Callable[..., None] | None = None,
        on_record_infra_transport_spend: Callable[[PlannedAction, int], None] | None = None,
        on_record_spare_ship_spend: Callable[[PlannedAction, int], None] | None = None,
        on_record_observed_fleet_slots: Callable[[PlanetState | None, int | None], None] | None = None,
        on_apply_fleet_slot_cooldowns: Callable[..., list[PlannedAction]] | None = None,
        on_record_manual_queue_completion: Callable[..., None] | None = None,
        on_publish_snapshot: Callable[[], None] | None = None,
        on_refresh_bot_status: Callable[[], None] | None = None,
        on_attach_raid_stats: Callable[[GameState], GameState] | None = None,
    ) -> None:
        """Bind explicit collaborator callbacks for planning, serialization, ledgers, and snapshots."""
        h = self._hooks
        h.on_plan_with_context = on_plan_with_context or h.on_plan_with_context
        h.on_serialize_action = on_serialize_action or h.on_serialize_action
        h.on_note_transmitter_activation = on_note_transmitter_activation or h.on_note_transmitter_activation
        h.on_record_building_upgrades_observed = (
            on_record_building_upgrades_observed or h.on_record_building_upgrades_observed
        )
        h.on_record_building_upgrade_attempt = (
            on_record_building_upgrade_attempt or h.on_record_building_upgrade_attempt
        )
        h.on_record_synth_state = on_record_synth_state or h.on_record_synth_state
        h.on_record_transport_dispatch = on_record_transport_dispatch or h.on_record_transport_dispatch
        h.on_record_infra_transport_spend = on_record_infra_transport_spend or h.on_record_infra_transport_spend
        h.on_record_spare_ship_spend = on_record_spare_ship_spend or h.on_record_spare_ship_spend
        h.on_record_observed_fleet_slots = on_record_observed_fleet_slots or h.on_record_observed_fleet_slots
        h.on_apply_fleet_slot_cooldowns = on_apply_fleet_slot_cooldowns or h.on_apply_fleet_slot_cooldowns
        h.on_record_manual_queue_completion = on_record_manual_queue_completion or h.on_record_manual_queue_completion
        h.on_publish_snapshot = on_publish_snapshot or h.on_publish_snapshot
        h.on_refresh_bot_status = on_refresh_bot_status or h.on_refresh_bot_status
        h.on_attach_raid_stats = on_attach_raid_stats or h.on_attach_raid_stats

    def _serialize_action(self, action: PlannedAction, state: GameState | None = None) -> dict[str, object]:
        if self._hooks.on_serialize_action is not None:
            return self._hooks.on_serialize_action(action, state)
        return sanitize_json_dict(asdict(action))

    def _run_preflight_guards(
        self,
        cmd: str,
        client: GameBrowserClient | None,
        state: GameState,
        planned: PlannedAction,
    ) -> tuple[PlannedAction, dict[str, object] | None]:
        origin_abort = check_fleet_origin_slots_preflight(
            self._ctx, cmd, state, planned, serialize_action_fn=self._serialize_action
        )
        if origin_abort is not None:
            return planned, origin_abort
        spy_abort = check_spy_reserved_slots_preflight(
            self._ctx, cmd, state, planned, serialize_action_fn=self._serialize_action
        )
        if spy_abort is not None:
            return planned, spy_abort
        hostile_abort = check_hostile_live_galaxy_preflight(
            self._ctx, self._intel_sync, client, cmd, state, planned, serialize_action_fn=self._serialize_action
        )
        if hostile_abort is not None:
            return planned, hostile_abort
        return check_recycle_live_galaxy_preflight(
            self._ctx,
            self._state_cache,
            self._intel_sync,
            client,
            cmd,
            state,
            planned,
            serialize_action_fn=self._serialize_action,
        )

    def execute_and_summarize(
        self,
        cmd: str,
        client: GameBrowserClient | None,
        state: GameState,
        action: PlannedAction,
        *,
        dry_run: bool,
        return_home: bool = False,
        active_planet_confirmed: bool = True,
        manual_queue_id: int | None = None,
        source: str = "api",
    ) -> dict[str, object]:
        """Run preflight checks, execute `action`, persist side-effects, refresh state, and summarize.

        Every page loaded on the way, the checks before and the state read after included, is counted
        under the kind of the action: that is what the action costs in pages.
        """
        with (
            page_purpose(action.kind, rank=RANK_ACTION),
            _persist_scope.action_execution_persist_scope_for(
                self, dry_run=dry_run, skip_flush_errors=(AntiBotChallengeError, RateLimitError, SpaceInvasionAuthError)
            ),
        ):
            return self._execute_and_summarize(
                cmd,
                client,
                state,
                action,
                dry_run=dry_run,
                return_home=return_home,
                active_planet_confirmed=active_planet_confirmed,
                manual_queue_id=manual_queue_id,
                source=source,
            )

    def _assert_universe_allowed(self, state: GameState) -> None:
        if is_universe_mismatch_blocked(self._ctx):
            raise_if_automation_blocked(self._ctx)
        verify_or_stamp_live_universe(self._ctx, state)

    def _record_post_execution(
        self,
        cmd: str,
        executor: ActionExecutor,
        state: GameState,
        res: ExecutionResult,
        *,
        dry_run: bool,
        manual_queue_id: int | None,
        source: str,
    ) -> None:
        ctx = self._ctx
        record_executor_synth_outcome(
            self._hooks.on_record_synth_state,
            executor,
            kind=res.action.kind,
            executed=res.executed,
            validated=bool(res.validated),
            dry_run=dry_run,
            validation_error=res.validation_error,
        )
        record_alien_setup_result(ctx, res, dry_run=dry_run)
        record_alien_attack_outcome(ctx, res, dry_run=dry_run)
        record_merchant_trade_outcome(ctx, res, dry_run=dry_run)
        fleet_telemetry = (
            build_fleet_launch_telemetry(
                ctx, state, res, slot_limits={p.planet_id: max_fleet_slots_for_planet(ctx, p) for p in state.planets}
            )
            if (res.executed and not dry_run)
            else None
        )
        if not dry_run:
            apply_live_economy_and_galaxy_effects(ctx, self._intel_sync, executor, state, res)
            apply_transmitter_and_throttle_effects(ctx, self._lifecycle, self._hooks, executor, state, res)
            apply_fleet_and_target_block_effects(ctx, self._state_cache, self._hooks, state, res)
            apply_raid_transport_ship_colony_effects(
                ctx, self._state_cache, self._intel_sync, self._lifecycle, self._hooks, state, res, cmd
            )
            record_planet_switch_hold_outcome(ctx, state, res, dry_run=dry_run)
        record_action_and_manual_queue(
            ctx,
            self._lifecycle,
            self._hooks,
            cmd,
            res,
            dry_run=dry_run,
            manual_queue_id=manual_queue_id,
            source=source,
            extra_details=fleet_telemetry,
        )
        if not dry_run:
            slot_obs = res.observed_fleet_slots_available is not None or res.observed_fleet_slots_filled is not None
            slot_cd = not res.executed and int(res.action.planet_id or 0) in ctx.fleet_slot_cooldown_until
            ledger_hit = bool(res.executed and note_executed_action_for_gate_ledger(ctx, res.action.kind))
            if ledger_hit:
                ctx.invalidate_dashboard_cache()
            if slot_obs or slot_cd or ledger_hit:
                _persist_scope.persist_or_defer_runtime_state(ctx, self._lifecycle.persist_runtime_state)
        if res.executed and not dry_run:
            notify_action_executed(ctx, action_kind=res.action.kind)
        if not dry_run and isinstance(executor, ActionExecutor):
            for notice in executor.drain_fallback_notices():
                logging.getLogger(__name__).warning("[EXEC] %s", notice)
                if ctx.db is not None:
                    ctx.db.create_or_bump_notification(
                        title=notice[:180],
                        message=notice,
                        severity="warning",
                        category="execution_fallback",
                        action_kind=res.action.kind,
                        planet_coords=str(res.action.planet_coords or ""),
                        target_name=str(res.action.target_name or ""),
                        dedupe_key=f"exec_fallback:{res.action.kind}:{notice[:64]}",
                        ts=time.time(),
                    )

    def _finalize_and_summarize(
        self,
        cmd: str,
        client: GameBrowserClient | None,
        executor: ActionExecutor,
        state: GameState,
        res: ExecutionResult,
        *,
        dry_run: bool,
        return_home: bool,
        manual_queue_id: int | None,
        source: str,
    ) -> dict[str, object]:
        ctx = self._ctx
        self._record_post_execution(
            cmd, executor, state, res, dry_run=dry_run, manual_queue_id=manual_queue_id, source=source
        )
        clear_browser_command_marker(ctx, persist_clear=True, release_active=False)
        record_space_pass_claim_outcome(ctx, client, res, dry_run=dry_run)
        record_specialization_outcome(ctx, res, dry_run=dry_run, state=state)
        record_teleporter_execution_outcome(ctx, res)
        with timed_cmd_phase("after_state_s"):
            after_state, after_plan = refresh_after_state_and_plan(
                ctx, self._state_cache, self._hooks, client, state, res, dry_run=dry_run, return_home=return_home
            )
        if (
            res.executed
            and not dry_run
            and res.action.kind == "CLAIM_TUTORIAL"
            and (
                (after_state is not None and after_state.tutorial is None)
                or (state.tutorial is not None and 0 < state.tutorial.total_steps <= state.tutorial.step)
            )
        ):
            note_specialization_tutorial_completed(ctx)
        reconcile_post_action_notifications(self._lifecycle, cmd, res, after_state, dry_run=dry_run, source=source)
        mark_snapshot_dirty_for(ctx)
        ctx.snapshot_dirty = True
        if (not dry_run or res.action.kind == "ALIEN_PROBE") and self._hooks.on_refresh_bot_status is not None:
            self._hooks.on_refresh_bot_status()
        with timed_cmd_phase("in_handler_serialize_s"):
            return build_execution_summary(
                ctx,
                self._lifecycle,
                self._hooks,
                cmd,
                res,
                after_state,
                after_plan,
                serialize_action_fn=self._serialize_action,
            )

    def _execute_and_summarize(
        self,
        cmd: str,
        client: GameBrowserClient | None,
        state: GameState,
        action: PlannedAction,
        *,
        dry_run: bool,
        return_home: bool,
        active_planet_confirmed: bool,
        manual_queue_id: int | None,
        source: str,
    ) -> dict[str, object]:
        ctx = self._ctx
        flush_p0_deferred_persist(ctx)
        self._assert_universe_allowed(state)
        p0_fast_act = is_p0_escape_action(action)
        planned: PlannedAction = action if p0_fast_act else (attach_action_etas(state, [action]) or [action])[0]

        with p0_escape_exec_fast_scope(ctx, planned, dry_run=dry_run):
            with p0_limiter_exempt_scope(str(planned.priority or "").strip().upper() == "P0"):
                if not dry_run and planned.executable_now:
                    planned, abort_resp = self._run_preflight_guards(cmd, client, state, planned)
                    if abort_resp is not None:
                        return abort_resp

                exec_state = state if p0_fast_act else prepare_execution_state(ctx, state, planned, hooks=self._hooks)
                res: ExecutionResult | None = None
                if planned.kind == "MERCHANT_TRADE":
                    ms_now = get_merchant_status(ctx)
                    exec_state = replace(state, raid_stats={**state.raid_stats, "merchant_status": ms_now})
                    if is_merchant_window_closed(ms_now, now_ts=time.time()):
                        res = build_merchant_window_closed_result(planned, dry_run=dry_run)
                elif planned.kind == "ACTIVATE_TRANSMITTER":
                    exec_state = attach_transmitter_execution_state(ctx, exec_state)

                executor = ctx.pick_executor(dry_run)
                eff_confirmed = bool(active_planet_confirmed and ctx.active_planet_confirmed)
                if res is None:
                    update_inflight_browser_action(ctx, cmd, planned, dry_run=dry_run)
                    with _persist_scope.persist_on_unexpected_crash(ctx, enabled=not dry_run):
                        try:
                            if supports_kwarg(executor.execute_action, "active_planet_confirmed"):
                                res = executor.execute_action(
                                    client, exec_state, planned, active_planet_confirmed=eff_confirmed
                                )
                            else:
                                res = executor.execute_action(client, exec_state, planned)
                        finally:
                            if res is None and not dry_run:
                                sync_interrupted_execution_planet_state(ctx, self._state_cache, state, executor)

            if client is not None and (url_now := extract_client_current_url(client)):
                ctx.last_url = url_now

            return self._finalize_and_summarize(
                cmd,
                client,
                executor,
                state,
                res,
                dry_run=dry_run,
                return_home=return_home,
                manual_queue_id=manual_queue_id,
                source=source,
            )
