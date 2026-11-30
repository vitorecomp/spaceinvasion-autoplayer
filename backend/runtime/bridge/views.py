"""Lock-free health, bot-control, dashboard, and Phase 4.2/4.3 snapshot view collaborator."""

from __future__ import annotations

from collections.abc import Callable, Mapping

from backend.core.catalog.json_sanitize import PreSanitizedJsonDict
from backend.core.model import GameState, PlannedAction
from backend.runtime.bridge._boot_warmup import run_deferred_boot_warmup
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._gate_probation import build_bot_control_probation_fields
from backend.runtime.bridge._helpers import sanitize_json_dict
from backend.runtime.bridge._lock_hold_meter import browser_lock_context
from backend.runtime.bridge._lock_timing import is_http_raw_dashboard, timed_lock
from backend.runtime.bridge._p0_deferred_persist import flush_p0_deferred_if_eager
from backend.runtime.bridge._restart_priority import defer_dashboard_refresh_for_restart_hold
from backend.runtime.bridge._shutdown import is_shutting_down
from backend.runtime.bridge._snapshot_rebuilder import (
    current_dirty_seq,
    enable_auto_rebuild_on_dirty,
    finish_snapshot_publish,
    get_http_meta_hint,
    get_rebuild_coordinator,
    is_snapshot_dirty,
    record_http_meta_hint,
    schedule_background_snapshot_rebuild,
)
from backend.runtime.bridge._snapshot_staleness import (
    arm_ctx_hold_expiry_timer,
    resolve_busy_dashboard_fallback,
    serve_cached_dashboard_if_ready,
    serve_dashboard_delta_with_staleness,
)
from backend.runtime.bridge._views_assembly import build_dashboard_payload_from_state, extract_snapshot_sections
from backend.runtime.bridge._views_cache import get_cached_state_section_version
from backend.runtime.bridge._views_fetch import fetch_live_dashboard_snapshot_locked, read_connection_meta
from backend.runtime.bridge._views_health import (
    ViewHooks,
    build_bot_control_payload_locked,
    build_bot_status_poll_payload_locked,
    build_health_payload_lock_free,
    probe_health_with_client_locked,
)
from backend.runtime.bridge._views_status_fast import (
    current_bot_status_seq,
    note_bot_status_published,
    serve_bot_status_fast,
)
from backend.runtime.bridge.lifecycle import BridgeLifecycleService
from backend.runtime.bridge.planet_names import PlanetNameService
from backend.runtime.bridge.snapshot import PublishedBridgeSnapshot, SnapshotBackedDashboardDict
from backend.runtime.bridge.state_cache import StateCacheService


class DashboardViewService:
    """Serves lock-free `/health`, `/bot_status`, `/dashboard`, and versioned delta snapshots."""

    def __init__(
        self,
        ctx: BridgeContext,
        state_cache: StateCacheService,
        names: PlanetNameService,
        lifecycle: BridgeLifecycleService,
    ) -> None:
        self._ctx = ctx
        self._state_cache = state_cache
        self._names = names
        self._lifecycle = lifecycle
        self._hooks = ViewHooks()

    def bind_hooks(
        self,
        *,
        on_plan_with_summary: Callable[..., tuple[list[PlannedAction], dict[str, object] | None]] | None = None,
        on_serialize_action: Callable[..., dict[str, object]] | None = None,
        on_get_co_building_goals: Callable[[], dict[str, object] | None] | None = None,
        on_get_active_ai_planner: Callable[[], dict[str, object] | None] | None = None,
        on_evaluate_ai_gate: Callable[..., dict[str, object]] | None = None,
        on_get_planner_jobs_status: Callable[..., dict[str, object]] | None = None,
        on_get_transmitter_status: Callable[[], dict[str, object]] | None = None,
        on_get_building_upgrade_status: Callable[[], dict[str, object]] | None = None,
        on_get_game_statistics: Callable[[], dict[str, object] | None] | None = None,
        on_get_synth_status: Callable[[], dict[str, object]] | None = None,
        on_get_galaxy_sweep_state: Callable[[], dict[str, object]] | None = None,
        on_is_galaxy_scan_blocking: Callable[[], bool] | None = None,
        on_has_urgent_p0_escape: Callable[[], tuple[bool, str]] | None = None,
        on_get_scanned_systems: Callable[[], dict[str, float]] | None = None,
        on_get_throttle_cooldowns: Callable[[], dict[int, float]] | None = None,
        on_get_furnace_toggles_24h: Callable[[], dict[int, int]] | None = None,
        on_get_fleet_slot_cooldowns: Callable[[], dict[str, float]] | None = None,
        on_get_hourly_production_history: Callable[..., list[dict[str, object]]] | None = None,
        on_get_loot_recycle_hourly: Callable[..., dict[str, object]] | None = None,
        on_build_building_resource_requests: Callable[
            [GameState | None, list[PlannedAction], Mapping[int, dict[str, object]]], list[dict[str, object]]
        ]
        | None = None,
        on_attach_raid_stats: Callable[[GameState], GameState] | None = None,
        on_get_raid_stats_cached: Callable[..., dict[str, object]] | None = None,
        on_record_hourly_production: Callable[[GameState], dict[str, object]] | None = None,
        on_maybe_trigger_ai_drift_replan: Callable[[], str | None] | None = None,
    ) -> None:
        """Bind explicit collaborator callbacks for planning, ledgers, sweeps, and telemetry."""
        if on_plan_with_summary is not None:
            self._hooks.on_plan_with_summary = on_plan_with_summary
        if on_serialize_action is not None:
            self._hooks.on_serialize_action = on_serialize_action
        if on_get_co_building_goals is not None:
            self._hooks.on_get_co_building_goals = on_get_co_building_goals
        if on_get_active_ai_planner is not None:
            self._hooks.on_get_active_ai_planner = on_get_active_ai_planner
        if on_evaluate_ai_gate is not None:
            self._hooks.on_evaluate_ai_gate = on_evaluate_ai_gate
        if on_get_planner_jobs_status is not None:
            self._hooks.on_get_planner_jobs_status = on_get_planner_jobs_status
        if on_get_transmitter_status is not None:
            self._hooks.on_get_transmitter_status = on_get_transmitter_status
        if on_get_building_upgrade_status is not None:
            self._hooks.on_get_building_upgrade_status = on_get_building_upgrade_status
        if on_get_game_statistics is not None:
            self._hooks.on_get_game_statistics = on_get_game_statistics
        if on_get_synth_status is not None:
            self._hooks.on_get_synth_status = on_get_synth_status
        if on_get_galaxy_sweep_state is not None:
            self._hooks.on_get_galaxy_sweep_state = on_get_galaxy_sweep_state
        if on_is_galaxy_scan_blocking is not None:
            self._hooks.on_is_galaxy_scan_blocking = on_is_galaxy_scan_blocking
        if on_has_urgent_p0_escape is not None:
            self._hooks.on_has_urgent_p0_escape = on_has_urgent_p0_escape
        if on_get_scanned_systems is not None:
            self._hooks.on_get_scanned_systems = on_get_scanned_systems
        if on_get_throttle_cooldowns is not None:
            self._hooks.on_get_throttle_cooldowns = on_get_throttle_cooldowns
        if on_get_furnace_toggles_24h is not None:
            self._hooks.on_get_furnace_toggles_24h = on_get_furnace_toggles_24h
        if on_get_fleet_slot_cooldowns is not None:
            self._hooks.on_get_fleet_slot_cooldowns = on_get_fleet_slot_cooldowns
        if on_get_hourly_production_history is not None:
            self._hooks.on_get_hourly_production_history = on_get_hourly_production_history
        if on_get_loot_recycle_hourly is not None:
            self._hooks.on_get_loot_recycle_hourly = on_get_loot_recycle_hourly
        if on_build_building_resource_requests is not None:
            self._hooks.on_build_building_resource_requests = on_build_building_resource_requests
        if on_attach_raid_stats is not None:
            self._hooks.on_attach_raid_stats = on_attach_raid_stats
        if on_get_raid_stats_cached is not None:
            self._hooks.on_get_raid_stats_cached = on_get_raid_stats_cached
        if on_record_hourly_production is not None:
            self._hooks.on_record_hourly_production = on_record_hourly_production
        if on_maybe_trigger_ai_drift_replan is not None:
            self._hooks.on_maybe_trigger_ai_drift_replan = on_maybe_trigger_ai_drift_replan

    def _is_sweep_blocking(self) -> bool:
        if self._hooks.on_is_galaxy_scan_blocking is not None:
            return bool(self._hooks.on_is_galaxy_scan_blocking())
        return bool(self._ctx.sweep_in_progress and self._ctx.strategy_config.galaxy_scan_block_other_actions)

    def _read_connection_meta(self) -> tuple[bool, bool, object]:
        return read_connection_meta(self._ctx)

    def _is_snapshot_dirty(self) -> bool:
        return is_snapshot_dirty(self._ctx, legacy_flag=bool(self._ctx.snapshot_dirty))

    def _schedule_background_rebuild(self) -> bool:
        if is_shutting_down(self._ctx):
            return False
        return schedule_background_snapshot_rebuild(
            self._ctx,
            is_dirty_fn=self._is_snapshot_dirty,
            rebuild_fn=lambda: self.publish_snapshot(record_cooldown=True),
        )

    def schedule_background_rebuild(self, *, enable_auto: bool = False) -> bool:
        """Trigger coalesced background snapshot rebuild (and optionally arm dirty auto-rebuilds)."""
        if enable_auto:
            enable_auto_rebuild_on_dirty(self._ctx, self._schedule_background_rebuild)
        return self._schedule_background_rebuild()

    def record_http_meta_hint(self, ui_assets: Mapping[str, str], instance_meta: Mapping[str, object] | None) -> None:
        """Remember HTTP wrapper metadata so background rebuilds pre-warm exact JSON bytes."""
        record_http_meta_hint(self._ctx, ui_assets, instance_meta)

    def publish_snapshot(
        self,
        *,
        dashboard_payload: Mapping[str, object] | None = None,
        record_cooldown: bool = False,
        refresh_live: tuple[bool, bool, object] | None = None,
    ) -> PublishedBridgeSnapshot:
        """Build and publish an immutable snapshot under `coord.build_lock` (never `ctx.state_lock`)."""
        ctx = self._ctx
        flush_p0_deferred_if_eager(ctx)
        run_deferred_boot_warmup(ctx)
        with get_rebuild_coordinator(ctx).build_lock:
            target_seq = current_dirty_seq(ctx)
            pre_snap = ctx.snapshot_publisher.current()
            base_gen = pre_snap.generation if pre_snap is not None else 0
            with timed_lock(ctx.state_lock, name="state_lock", caller="publish_snapshot.meta"):
                port_open, in_game, current_url = (
                    refresh_live if refresh_live is not None else self._read_connection_meta()
                )

            dash_dict: Mapping[str, object] = (
                dashboard_payload
                if isinstance(dashboard_payload, Mapping)
                else build_dashboard_payload_from_state(
                    ctx,
                    self._state_cache,
                    self._names,
                    self._lifecycle,
                    self._hooks,
                    refresh=refresh_live is not None,
                    port_open=port_open,
                    in_game=in_game,
                    current_url=current_url,
                )
            )
            with timed_lock(ctx.state_lock, name="state_lock", caller="publish_snapshot.bot_status"):
                health_dict = build_health_payload_lock_free(ctx, include_busy_if_locked=False)
                bot_ctrl_dict = build_bot_control_payload_locked(ctx, self._hooks)
                bot_seq = current_bot_status_seq(ctx)
            raw_state = dash_dict.get("state")
            state_ver = get_cached_state_section_version(ctx, raw_state)
            sections, prod_rows, loot_rows = extract_snapshot_sections(dash_dict)
            snap = ctx.snapshot_publisher.publish(
                health=health_dict,
                bot_control=bot_ctrl_dict,
                state=raw_state if isinstance(raw_state, Mapping) else {},
                sections=sections,
                section_versions={"state": state_ver} if state_ver is not None else None,
                hourly_production_history=prod_rows,
                loot_recycle_hourly=loot_rows,
                full_payload=dash_dict,
                pre_warm_http=get_http_meta_hint(ctx),
                bot_control_seq=bot_seq,
                base_generation=base_gen,
            )
            note_bot_status_published(ctx, snap.effective_bot_control_published_at)
            ctx.snapshot_dirty = not finish_snapshot_publish(
                ctx, target_seq=target_seq, record_cooldown=record_cooldown
            )
            arm_ctx_hold_expiry_timer(ctx, on_expiry=self._schedule_background_rebuild)
            return snap

    def publish_bot_control_snapshot(self) -> PublishedBridgeSnapshot:
        """Fast-publish `bot_control` + `health` without rebuilding planner state."""
        ctx = self._ctx
        if ctx.snapshot_publisher.current() is None:
            return self.publish_snapshot(record_cooldown=False)
        with timed_lock(ctx.state_lock, name="state_lock", caller="publish_bot_control_snapshot"):
            bot_ctrl_summary = PreSanitizedJsonDict(
                sanitize_json_dict({**dict(ctx.bot_control), **build_bot_control_probation_fields(ctx, mem_only=True)})
            )
            bot_status = build_bot_control_payload_locked(ctx, self._hooks)
            bot_seq = current_bot_status_seq(ctx)
            health_status = build_health_payload_lock_free(ctx, include_busy_if_locked=False)
        snap = ctx.snapshot_publisher.publish_sections(
            {"bot_control": bot_status},
            health_status=health_status,
            full_overrides={"bot_control": bot_ctrl_summary},
            pre_warm_http=get_http_meta_hint(ctx),
            bot_control_seq=bot_seq,
        )
        note_bot_status_published(ctx, snap.effective_bot_control_published_at)
        return snap

    def refresh_bot_control_status_snapshot(self) -> PublishedBridgeSnapshot | None:
        """Refresh in-memory `/bot_status` cache after live mutations without replacing dashboard snapshot."""
        ctx = self._ctx
        with timed_lock(ctx.state_lock, name="state_lock", caller="refresh_bot_control_status_snapshot"):
            build_bot_control_payload_locked(ctx, self._hooks)
        return ctx.snapshot_publisher.current()

    def publish_section_snapshot(self, updates: Mapping[str, object]) -> PublishedBridgeSnapshot:
        """Fast-publish named snapshot sections without rebuilding planner state."""
        if self._ctx.snapshot_publisher.current() is None:
            return self.publish_snapshot(record_cooldown=False)
        return self._ctx.snapshot_publisher.publish_sections(updates)

    def build_db_backend_status(self, *, include_ping: bool = False) -> dict[str, object]:
        """Build the `db_backend` diagnostic mapping for health and DB endpoints."""
        return self._ctx.build_db_backend_status(include_ping=include_ping)

    def health(self) -> dict[str, object]:
        """Serve `/health` lock-free when busy or shutting down, probing Chrome `ensure_in_game()` when idle."""
        ctx = self._ctx
        if is_shutting_down(ctx) or ctx.browser_restart.in_progress or ctx.inflight_browser_waiters > 0:
            return build_health_payload_lock_free(ctx, include_busy_if_locked=True)
        with browser_lock_context("health"):
            if not ctx.lock.acquire(blocking=False):
                return build_health_payload_lock_free(ctx, include_busy_if_locked=True)
            antibot_hit = False
            try:
                payload, antibot_hit = probe_health_with_client_locked(ctx, self._lifecycle)
            finally:
                ctx.lock.release()
        if antibot_hit:
            self.publish_snapshot(record_cooldown=False)
        return payload

    def get_bot_control(self) -> dict[str, object]:
        """Serve `/bot_status` lock-free from published snapshot + live in-memory overlay (0 DB reads)."""
        return serve_bot_status_fast(self._ctx, lambda: build_bot_status_poll_payload_locked(self._ctx, self._hooks))

    def _fetch_live_dashboard_snapshot_locked(self) -> tuple[bool, bool, object, bool]:
        return fetch_live_dashboard_snapshot_locked(
            self._ctx, self._state_cache, self._lifecycle, sweep_blocking=self._is_sweep_blocking()
        )

    def _dashboard_busy_fallback(self) -> dict[str, object]:
        ctx = self._ctx

        def _cold() -> dict[str, object]:
            port_open, in_game, current_url = self._read_connection_meta()
            with get_rebuild_coordinator(ctx).build_lock:
                return build_dashboard_payload_from_state(
                    ctx,
                    self._state_cache,
                    self._names,
                    self._lifecycle,
                    self._hooks,
                    refresh=False,
                    port_open=port_open,
                    in_game=in_game,
                    current_url=current_url,
                )

        return resolve_busy_dashboard_fallback(ctx, _cold)

    def _wrap_dash(self, snap: PublishedBridgeSnapshot, extra: Mapping[str, object] | None = None) -> dict[str, object]:
        if is_http_raw_dashboard():
            return SnapshotBackedDashboardDict(
                snap.full_payload, snap, on_http_meta=self.record_http_meta_hint, extra_fields=extra
            )
        base = snap.clone_full_payload()
        return {**base, **extra} if extra else base

    def dashboard(self, *, refresh: bool = False) -> dict[str, object]:
        """Serve cached snapshot on `refresh=False` (rebuilding off-path if dirty); fetch live on `refresh=True`."""
        ctx = self._ctx
        if not refresh:
            cached = serve_cached_dashboard_if_ready(
                ctx,
                ctx.snapshot_publisher.current(),
                is_dirty_fn=self._is_snapshot_dirty,
                schedule_rebuild_fn=self._schedule_background_rebuild,
                busy_fallback_fn=self._dashboard_busy_fallback,
                wrap_clean_fn=self._wrap_dash,
            )
            if cached is not None:
                return cached
            if (ctx.last_state is None or ctx.last_snapshot_at < 0.0) and not is_shutting_down(ctx):
                with browser_lock_context("dashboard"):
                    if ctx.lock.acquire(blocking=False):
                        try:
                            if ctx.last_state is None or ctx.last_snapshot_at < 0.0:
                                self._fetch_live_dashboard_snapshot_locked()
                        finally:
                            ctx.lock.release()
            snap = self.publish_snapshot()
            if self._hooks.on_maybe_trigger_ai_drift_replan is not None:
                self._hooks.on_maybe_trigger_ai_drift_replan()
            return self._wrap_dash(snap)

        if (held_res := defer_dashboard_refresh_for_restart_hold(ctx, self._dashboard_busy_fallback)) is not None:
            return held_res
        with browser_lock_context("dashboard_refresh"), ctx.tracked_browser_lock:
            port_open, in_game, current_url, sweep_blocking = self._fetch_live_dashboard_snapshot_locked()
            snap = self.publish_snapshot(refresh_live=(port_open, in_game, current_url))
        if self._hooks.on_maybe_trigger_ai_drift_replan is not None:
            self._hooks.on_maybe_trigger_ai_drift_replan()
        if sweep_blocking:
            sweep_msg = "Galaxy scan in progress — wait for scan to finish, or Pause / disable Galaxy Scan first."
            return {**snap.full_payload, "sweep_deferred_refresh": True, "sweep_message": sweep_msg}
        return self._wrap_dash(snap)

    get_dashboard = dashboard

    def dashboard_delta(
        self,
        *,
        client_section_versions: Mapping[str, str] | None = None,
        since_minute_bucket: int | None = None,
        since_loot_hour: int | None = None,
    ) -> dict[str, object]:
        """Serve Phase 4.3 versioned dashboard delta lock-free from `ctx.snapshot_publisher`."""
        return serve_dashboard_delta_with_staleness(
            self._ctx,
            is_dirty_fn=self._is_snapshot_dirty,
            schedule_rebuild_fn=self._schedule_background_rebuild,
            publish_fn=self.publish_snapshot,
            client_section_versions=client_section_versions,
            since_minute_bucket=since_minute_bucket,
            since_loot_hour=since_loot_hour,
        )
