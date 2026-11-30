"""Phase 4 modular GameApiBridge composing explicit collaborators and CommandRegistry."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from backend.core.config import StrategyConfig
from backend.runtime.api.registry import CommandRegistry
from backend.runtime.bridge._boot_warmup import run_bridge_boot_hydration
from backend.runtime.bridge._bridge_wiring import wire_bridge_collaborators
from backend.runtime.bridge._command_facade import BridgeCommandFacade
from backend.runtime.bridge._context import BridgeContext, ClientFactory
from backend.runtime.bridge._context_init import BridgeConstants
from backend.runtime.bridge._db_gateway import RuntimeDatabaseGateway
from backend.runtime.bridge._helpers import sanitize_json_dict
from backend.runtime.bridge._helpers_sig import is_commander_automation_request
from backend.runtime.bridge._hostile_lifecycle import apply_home_observation_fields
from backend.runtime.bridge._ledgers_plan_eval import record_boot_event
from backend.runtime.bridge._lock_hold_meter import MeteredBrowserLock
from backend.runtime.bridge._lock_timing import (
    arrival_timing_scope,
    browser_cmd_timing_scope,
    current_browser_cmd_timing,
    is_bot_command_summary,
    log_slow_browser_cmd,
    note_browser_cmd_views,
    timed_cmd_phase,
    timing_perf_counter,
)
from backend.runtime.bridge._resume_safe import (
    activate_stale_resume_on_event,
    maybe_trigger_stale_ai_replan_at_resume,
)
from backend.runtime.bridge._shutdown import (
    begin_bridge_shutdown,
    check_and_emit_unclean_shutdown_event,
    is_shutting_down,
)
from backend.runtime.bridge._snapshot_rebuilder import (
    configure_snapshot_rebuild_interval,
    get_snapshot_rebuild_stats,
    wait_for_snapshot_rebuild,
)
from backend.runtime.bridge.execution import ActionExecutionService
from backend.runtime.bridge.galaxy_sweep import GalaxySweepService
from backend.runtime.bridge.intel_sync import IntelSyncService
from backend.runtime.bridge.ledgers import LedgerTelemetryService
from backend.runtime.bridge.lifecycle import BridgeLifecycleService
from backend.runtime.bridge.operator_alerts import wait_for_operator_alerts
from backend.runtime.bridge.plan_assembly import PlanAssemblyService
from backend.runtime.bridge.planet_names import PlanetNameService
from backend.runtime.bridge.planner_jobs import PlannerJobService
from backend.runtime.bridge.snapshot import PreSanitizedJsonDict, PublishedBridgeSnapshot
from backend.runtime.bridge.state_cache import StateCacheService
from backend.runtime.bridge.universe_guard import is_universe_mismatch_blocked, raise_if_automation_blocked
from backend.runtime.bridge.views import DashboardViewService
from backend.session.browser import DEFAULT_DEBUG_HOST, DEFAULT_DEBUG_PORT
from backend.session.client import PageViewLimiter
from backend.session.executor import ActionExecutor

if TYPE_CHECKING:
    from backend.runtime.api.handlers import BrowserBridgeFacade


class ModularGameApiBridge:
    """Explicitly composed bridge delegating reads, planning, execution, sweeps, and commands."""

    REALIZED_INCOME_BASIS: str = BridgeConstants.REALIZED_INCOME_BASIS
    SPARE_SHIP_BUDGET_WINDOW_HOURS: float = BridgeConstants.SPARE_SHIP_BUDGET_WINDOW_HOURS

    def __init__(
        self,
        *,
        debug_port: int = DEFAULT_DEBUG_PORT,
        debug_host: str = DEFAULT_DEBUG_HOST,
        novnc_url: str | None = None,
        env_file: Path = Path(".env"),
        account: str = "default",
        config_path: Path | None = None,
        max_actions_per_hour: int | None = None,
        log_dir: Path | None = Path("logs"),
        db_path: Path | str | None = None,
        db_backend: str | None = None,
        db_url: str | None = None,
        client_factory: ClientFactory | None = None,
        ensure_session_fn: Callable[[], None] | None = None,
        page_limiter: PageViewLimiter | None = None,
        max_limiter_wait: float = 8.0,
        executor_max_limiter_wait: float | None = 8.0,
        sessions_dir: Path | None = None,
        registry: CommandRegistry[BrowserBridgeFacade] | None = None,
        defer_initial_snapshot: bool = False,
    ) -> None:
        self.ctx = BridgeContext(
            debug_port=debug_port,
            debug_host=debug_host,
            novnc_url=novnc_url,
            env_file=env_file,
            account=account,
            config_path=config_path,
            max_actions_per_hour=max_actions_per_hour,
            log_dir=log_dir,
            db_path=db_path,
            db_backend=db_backend,
            db_url=db_url,
            client_factory=client_factory,
            ensure_session_fn=ensure_session_fn,
            page_limiter=page_limiter,
            max_limiter_wait=max_limiter_wait,
            executor_max_limiter_wait=executor_max_limiter_wait,
            sessions_dir=sessions_dir,
        )
        self.names = PlanetNameService(self.ctx)
        self.lifecycle = BridgeLifecycleService(self.ctx)
        self.state_cache = StateCacheService(self.ctx, self.names, self.lifecycle)
        self.ledgers = LedgerTelemetryService(self.ctx)
        self.planner_jobs = PlannerJobService(self.ctx, self.names, self.state_cache, self.ledgers)
        self.plan_assembly = PlanAssemblyService(self.ctx, self.names, self.ledgers, planner_jobs=self.planner_jobs)
        self.intel_sync = IntelSyncService(self.ctx, self.state_cache)
        self.galaxy_sweep = GalaxySweepService(self.ctx, self.state_cache, self.intel_sync, self.lifecycle)
        self.execution = ActionExecutionService(self.ctx, self.state_cache, self.intel_sync, self.lifecycle)
        self.views = DashboardViewService(self.ctx, self.state_cache, self.names, self.lifecycle)
        self._facade = BridgeCommandFacade(
            ctx=self.ctx,
            names=self.names,
            lifecycle=self.lifecycle,
            state_cache=self.state_cache,
            ledgers=self.ledgers,
            plan_assembly=self.plan_assembly,
            planner_jobs=self.planner_jobs,
            intel_sync=self.intel_sync,
            galaxy_sweep=self.galaxy_sweep,
            execution=self.execution,
            views=self.views,
        )
        if registry is not None:
            self.registry: CommandRegistry[BrowserBridgeFacade] = registry
        else:
            from backend.runtime.api.handlers import build_command_registry

            self.registry = build_command_registry()

        wire_bridge_collaborators(
            ctx=self.ctx,
            lifecycle=self.lifecycle,
            state_cache=self.state_cache,
            ledgers=self.ledgers,
            plan_assembly=self.plan_assembly,
            planner_jobs=self.planner_jobs,
            intel_sync=self.intel_sync,
            galaxy_sweep=self.galaxy_sweep,
            execution=self.execution,
            views=self.views,
        )
        self._hydrate_and_emit_boot_events(defer_initial_snapshot=defer_initial_snapshot)

    def _hydrate_and_emit_boot_events(self, *, defer_initial_snapshot: bool) -> None:
        self.lifecycle.hydrate_persisted_bridge_state(defer_noncritical=defer_initial_snapshot)
        run_bridge_boot_hydration(
            self.ctx,
            defer_initial_snapshot=defer_initial_snapshot,
            refresh_raid_targets_fn=self.state_cache.refresh_raid_targets_locked,
            hydrate_colony_seen_fn=self.intel_sync.hydrate_colony_attempt_seen,
            record_boot_event_fn=lambda: record_boot_event(self.ctx),
            check_unclean_fn=lambda: check_and_emit_unclean_shutdown_event(self.ctx),
        )
        if self.ctx.db is not None and activate_stale_resume_on_event(self.ctx, trigger="api_boot"):
            self.lifecycle.persist_runtime_state()
            maybe_trigger_stale_ai_replan_at_resume(
                self.ctx,
                evaluate_gate_fn=self.planner_jobs.evaluate_ai_planner_gate_locked,
                start_ai_fn=self.planner_jobs.start_ai_planner_job,
            )
        if defer_initial_snapshot:
            self.ctx.snapshot_dirty = True
        else:
            self.views.publish_snapshot()

    @property
    def debug_port(self) -> int:
        return self.ctx.debug_port

    @property
    def log_dir(self) -> Path | None:
        return self.ctx.log_dir

    @log_dir.setter
    def log_dir(self, value: Path | None) -> None:
        self.ctx.log_dir = value

    @property
    def config_path(self) -> Path | None:
        return self.ctx.config_path

    @config_path.setter
    def config_path(self, value: Path | None) -> None:
        self.ctx.config_path = value

    @property
    def strategy_config(self) -> StrategyConfig:
        return self.ctx.strategy_config

    @strategy_config.setter
    def strategy_config(self, value: StrategyConfig) -> None:
        self.ctx.strategy_config = value

    @property
    def _lock(self) -> MeteredBrowserLock:
        return self.ctx.lock

    @property
    def _page_limiter(self) -> PageViewLimiter:
        return self.ctx.page_limiter

    @property
    def _live_executor(self) -> ActionExecutor:
        return self.ctx.live_executor

    @_live_executor.setter
    def _live_executor(self, value: ActionExecutor) -> None:
        self.ctx.live_executor = value

    @property
    def _dry_executor(self) -> ActionExecutor:
        return self.ctx.dry_executor

    @_dry_executor.setter
    def _dry_executor(self, value: ActionExecutor) -> None:
        self.ctx.dry_executor = value

    @property
    def _db(self) -> RuntimeDatabaseGateway | None:
        return self.ctx.db

    @_db.setter
    def _db(self, value: RuntimeDatabaseGateway | None) -> None:
        self.ctx.db = value

    def begin_shutdown(self) -> bool:
        """Enter shutdown drain: reject new browser commands & planner jobs and cancel background workers."""
        return begin_bridge_shutdown(self.ctx)

    def schedule_initial_snapshot_rebuild(self) -> bool:
        """Warm deferred boot caches + initial dashboard snapshot and enable background dirty rebuilds."""
        return self.views.schedule_background_rebuild(enable_auto=True)

    def close(
        self, *, browser_drain_timeout_s: float | None = None, persist_lock_timeout_s: float | None = None
    ) -> None:
        self.lifecycle.close(
            browser_drain_timeout_s=browser_drain_timeout_s, persist_lock_timeout_s=persist_lock_timeout_s
        )
        wait_for_operator_alerts(self.ctx)

    def __enter__(self) -> ModularGameApiBridge:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def handle_command(self, payload: object) -> dict[str, object]:
        """Dispatch a `POST /command` JSON payload via `CommandRegistry` with lock-aware locking."""
        had_outer_timing = current_browser_cmd_timing() is not None
        t0 = timing_perf_counter()
        with browser_cmd_timing_scope() as cmd_rec, arrival_timing_scope():
            note_browser_cmd_views(self.ctx.page_limiter, is_start=True)
            try:
                raw_cmd = payload.get("command") if isinstance(payload, Mapping) else None
                cmd_norm = raw_cmd.strip().lower() if isinstance(raw_cmd, str) else ""
                spec = self.registry.get(cmd_norm) if cmd_norm else None
                if cmd_norm and is_universe_mismatch_blocked(self.ctx) and cmd_norm != "bot_control":
                    if spec is not None and (spec.needs_browser or spec.mutates):
                        raise_if_automation_blocked(self.ctx)
                if (
                    cmd_norm == "escape_flight"
                    and isinstance(payload, Mapping)
                    and not bool(payload.get("dry_run", False))
                    and not (is_commander_automation_request() and bool(self.ctx.bot_control.get("paused")))
                    and self.ctx.sweep_in_progress
                    and self.ctx.strategy_config.allow_fleetsave
                ):
                    self.galaxy_sweep.preempt_galaxy_sweep_if_running("Preempted by P0 emergency Escape Flight.")
                resp = self.registry.dispatch(self._facade, payload, browser_lock=self.ctx.tracked_browser_lock)
                if cmd_norm in ("plan", "tick_once") and not is_shutting_down(self.ctx):
                    self.planner_jobs.maybe_trigger_ai_drift_replan()
                if spec is not None and spec.needs_browser and isinstance(resp, Mapping):
                    if isinstance(resp, PreSanitizedJsonDict):
                        apply_home_observation_fields(resp, self.ctx)
                        return resp
                    with timed_cmd_phase("post_serialize_s"):
                        return sanitize_json_dict(apply_home_observation_fields(dict(resp), self.ctx))
                if isinstance(resp, PreSanitizedJsonDict):
                    return resp
                with timed_cmd_phase("post_serialize_s"):
                    return sanitize_json_dict(resp)
            finally:
                note_browser_cmd_views(self.ctx.page_limiter, is_start=False)
                if not had_outer_timing:
                    log_slow_browser_cmd(
                        cmd_rec,
                        status=200,
                        elapsed_s=timing_perf_counter() - t0,
                        bot_summary=is_bot_command_summary(),
                    )

    def publish_snapshot(self) -> PublishedBridgeSnapshot:
        return self.views.publish_snapshot()

    def configure_snapshot_rebuild_interval(self, min_interval_s: float) -> None:
        """Configure minimum cooldown between background snapshot rebuilds."""
        configure_snapshot_rebuild_interval(self.ctx, min_interval_s)

    def get_snapshot_rebuild_stats(self) -> dict[str, object]:
        """Return read-only snapshot rebuild/coalescing counters."""
        return get_snapshot_rebuild_stats(self.ctx)

    def wait_for_snapshot_rebuild(self, *, timeout_s: float = 10.0) -> bool:
        """Wait for any in-flight background snapshot rebuild worker to settle."""
        return wait_for_snapshot_rebuild(self.ctx, timeout_s=timeout_s)

    def health(self) -> dict[str, object]:
        return self.views.health()

    def get_bot_control(self) -> dict[str, object]:
        return self.views.get_bot_control()

    def get_state(self, *, include_buildings: bool = True) -> dict[str, object]:
        return self.state_cache.get_state(include_buildings=include_buildings)

    def dashboard(self, *, refresh: bool = False) -> dict[str, object]:
        return self.views.dashboard(refresh=refresh)

    get_dashboard = dashboard

    def dashboard_delta(
        self,
        *,
        client_section_versions: Mapping[str, str] | None = None,
        since_minute_bucket: int | None = None,
        since_loot_hour: int | None = None,
    ) -> dict[str, object]:
        return self.views.dashboard_delta(
            client_section_versions=client_section_versions,
            since_minute_bucket=since_minute_bucket,
            since_loot_hour=since_loot_hour,
        )

    def rate_limit_remaining(self) -> float:
        return self.ctx.rate_limit_remaining()

    def record_rate_limit(self, retry_after: float | None = None) -> float:
        return self.ctx.record_rate_limit(retry_after)

    def record_antibot_pause(self, exc: BaseException) -> None:
        self.lifecycle.record_antibot_pause(exc)
        self.views.publish_snapshot()

    def record_login_pause(self, exc: BaseException | str, *, account: str | None = None) -> None:
        self.lifecycle.record_login_pause(exc, account=account)
        self.views.publish_snapshot()

    def start_galaxy_sweep_worker(self) -> None:
        self.galaxy_sweep.start_galaxy_sweep_worker()

    def stop_galaxy_sweep_worker(self) -> None:
        self.galaxy_sweep.stop_galaxy_sweep_worker()

    def run_galaxy_sweep(
        self,
        *,
        mode: str | None = None,
        reset_cursor: bool = False,
        pages: int | None = None,
        galaxy: int | None = None,
        start_system: int | None = None,
        delay_range: tuple[float, float] | None = None,
        dry_run: bool = False,
        priority: str = "normal",
        automatic: bool = False,
        manual: bool | None = None,
    ) -> dict[str, object]:
        return self.galaxy_sweep.run_galaxy_sweep(
            mode=mode,
            reset_cursor=reset_cursor,
            pages=pages,
            galaxy=galaxy,
            start_system=start_system,
            delay_range=delay_range,
            dry_run=dry_run,
            priority=priority,
            automatic=automatic,
            manual=manual,
        )


GameApiBridge = ModularGameApiBridge
