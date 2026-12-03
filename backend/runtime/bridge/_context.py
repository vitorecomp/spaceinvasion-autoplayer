"""Explicit typed runtime state container injected into every bridge collaborator."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from pathlib import Path
import threading
import time
import weakref

from backend.core import catalog as game_data
from backend.core.browser_restart import BrowserRestartRuntimeState
from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlanetState, PlannedAction
from backend.parsing.models import GalaxySlot
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge._context_init import (
    BridgeConstants,
    build_action_executors,
    build_db_backend_status_dict,
    default_bot_control_state,
    default_building_upgrade_state,
    default_galaxy_sweep_state,
    default_synth_state,
    default_transmitter_state,
    new_idle_planner_job,
    open_bridge_database,
    resolve_executor_hourly_budget,
    resolve_executor_max_limiter_wait,
    resolve_initial_strategy_config,
    resolve_novnc_url,
)
from backend.runtime.bridge._context_locks import (
    ClientFactory as ClientFactory,
)
from backend.runtime.bridge._context_locks import (
    TrackedBrowserLock,
    build_default_browser_factories_with_pool,
    configure_page_limiter_from_config,
)
from backend.runtime.bridge._driver_pool import ReusableAttachedClientPool
from backend.runtime.bridge._helpers import (
    BRIDGE_RUNTIME_ERRORS,
    safe_debug_port,
    safe_limiter_wait,
)
from backend.runtime.bridge._lock_hold_meter import MeteredBrowserLock
from backend.runtime.bridge._plan_eval_state import PlanEvalRuntime
from backend.runtime.bridge._snapshot_rebuilder import mark_snapshot_dirty_for
from backend.runtime.bridge.snapshot import SnapshotPublisher
from backend.session import browser as browser_mod
from backend.session.auth import DEFAULT_SESSIONS_DIR
from backend.session.browser import DEFAULT_DEBUG_HOST, DEFAULT_DEBUG_PORT
from backend.session.client import PageViewLimiter, RateLimitError
from backend.session.executor import ActionExecutor


class BridgeContext:
    """Explicit shared state container injected into every bridge collaborator."""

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
    ) -> None:
        self.debug_port = safe_debug_port(debug_port, DEFAULT_DEBUG_PORT)
        self.debug_host = str(debug_host or DEFAULT_DEBUG_HOST).strip() or "127.0.0.1"
        self.novnc_url: str | None = resolve_novnc_url(novnc_url, self.debug_host)
        self.env_file = env_file
        self.account = account
        self.sessions_dir: Path = sessions_dir if sessions_dir is not None else DEFAULT_SESSIONS_DIR
        self.config_file_explicit = config_path is not None
        self.config_path = config_path
        self.max_actions_per_hour_override = max_actions_per_hour
        self.log_dir = log_dir
        self.strategy_config: StrategyConfig = resolve_initial_strategy_config(
            config_path=config_path,
            log_dir=log_dir,
            db_backend=db_backend,
            db_url=db_url,
        )
        self.lock = MeteredBrowserLock(self)
        self.state_lock = threading.RLock()
        self.intel_read_lock = threading.RLock()
        self.sweep_run_lock = threading.Lock()
        self.planner_jobs_lock = threading.Lock()
        self.snapshot_publisher = SnapshotPublisher()
        self.custom_page_limiter_injected = page_limiter is not None
        self.page_limiter = page_limiter or PageViewLimiter()
        if not self.custom_page_limiter_injected:
            self.sync_page_limiter_from_config(self.strategy_config)
        self.max_limiter_wait = safe_limiter_wait(max_limiter_wait, 8.0)
        self.executor_max_limiter_wait: float | None = resolve_executor_max_limiter_wait(
            executor_max_limiter_wait, self.max_limiter_wait
        )

        self.db_closed = False
        self.db, self.db_selection_source, self.resolved_postgres_url = open_bridge_database(
            db_path=db_path, db_backend=db_backend, db_url=db_url, log_dir=log_dir
        )
        self._init_runtime_caches()
        self._init_control_and_planner_state()
        self.client_pool: ReusableAttachedClientPool | None
        self.client_factory, self.ensure_session_fn, self.client_pool = build_default_browser_factories_with_pool(
            debug_host=self.debug_host,
            debug_port=self.debug_port,
            env_file=self.env_file,
            account=self.account,
            page_limiter=self.page_limiter,
            max_limiter_wait=self.max_limiter_wait,
            client_factory=client_factory,
            ensure_session_fn=ensure_session_fn,
            sessions_dir=self.sessions_dir,
            fresh_login_fn=lambda: bool(self.strategy_config.browser_fresh_login_on_restart),
        )
        self.live_executor: ActionExecutor
        self.dry_executor: ActionExecutor
        self.init_executors()

    def _init_runtime_caches(self) -> None:
        self.last_state: GameState | None = None
        self.last_url: str | None = None
        self.last_snapshot_at: float = 0.0
        self.last_buildings_fetched: bool = False
        self.last_home_fetched: bool = False
        self.last_home_at: float | None = None
        self.last_home_check_ts: float | None = None
        self.hostile_watch_first_rem: dict[str, float] = {}
        self.last_tutorial_escape_capture: dict[str, object] | None = None
        self.last_tutorial_escape_capture_sig: str = ""
        self.last_recorded_state_obj: GameState | None = None
        self.active_planet_confirmed: bool = False
        self.transmitter_boot_page_synced: bool = False
        self.last_research_sync_at: float = 0.0
        self.last_research_sync_sig: tuple[int, tuple[tuple[str, int], ...], bool] | None = None
        self.research_offers_stale: bool = False
        self.last_shipyard_sync_at: float = 0.0
        self.last_shipyard_sync_sig: tuple[int, int, tuple[tuple[str, int], ...]] | None = None
        self.last_spio_sync_at: float = 0.0
        self.pending_spy_sync: bool = False
        self.last_spy_dispatched_at: float = 0.0
        self.last_synced_unread_total: int = 0
        self.economy_rates: dict[int, dict[str, int]] = {}
        self.economy_sync_timestamps: dict[int, float] = {}
        self.scanned_systems: dict[str, float] = {}
        self.preflight_galaxy_system_cache: dict[tuple[int, int], tuple[float, tuple[GalaxySlot, ...]]] = {}
        self.throttle_timestamps: dict[int, float] = {}
        self.throttle_events: dict[int, dict[str, object]] = {}
        self.furnace_toggles_history: dict[int, list[float]] = {}
        self.metal_overflow_paused_planets: dict[int, float] = {}
        self.fleet_slot_cooldown_until: dict[int, float] = {}
        self.observed_fleet_slots_by_pid: dict[int, tuple[int, int]] = {}
        self.observed_fleet_slots_filled_by_pid: dict[int, tuple[int, int, float]] = {}
        self.observed_fleet_slot_base_offset: int | None = None
        self.target_blocks: dict[str, tuple[float, str]] = {}
        self.colony_attempt_seen: set[tuple[int, str]] = set()
        self.colony_attempt_pending_pids: set[int] = set()
        self.colony_attempt_failed_recent: dict[str, tuple[str, float]] = {}
        self.dash_cache_state_ref: GameState | None = None
        self.dash_static_state_key: object = None
        self.dash_static_state_val: dict[str, object] | None = None
        self.dash_static_state_ver: str | None = None
        self.dash_static_cache_key: object = None
        self.dash_static_cache_json: str | None = None
        self.dash_plan_cache_key: object = None
        self.dash_plan_cache_val: (
            tuple[list[PlannedAction], dict[str, object] | None, dict[int, dict[str, object]]] | None
        ) = None
        self.dash_ag_cache_key: object = None
        self.dash_ag_cache_json: str | None = None
        self.db_summary_cache_key: object = None
        self.db_summary_cache: dict[str, object] | None = None
        self.raid_stats_cache_key: object = None
        self.raid_stats_cache: dict[str, object] | None = None
        self.raid_stats_cache_ts: float = 0.0
        self.raid_targets_cache_key: object = None
        self.co_goals_cache_key: object = None
        self.co_goals_cache: dict[str, object] | None = None
        self.active_ai_cache_key: object = None
        self.active_ai_cache: dict[str, object] | None = None
        self.last_bot_control_payload: dict[str, object] | None = None
        self.last_dashboard_payload: dict[str, object] | None = None
        self.dash_full_cache_key: object = None
        self.dash_full_cache_json: str | None = None
        self.snapshot_dirty: bool = True
        self.rank_history_path: Path | None = None
        self.rank_samples: list[dict[str, object]] = []
        self.raid_targets: tuple[dict[str, object], ...] = ()
        self._recorded_rate_limit_errors: weakref.WeakSet[RateLimitError] = weakref.WeakSet()

    def _init_control_and_planner_state(self) -> None:
        self.bot_control: dict[str, object] = default_bot_control_state()
        self.planet_switch_hold: dict[str, object] = {}
        self.transmitter_state_mem: dict[str, object] = default_transmitter_state()
        self.transmitter_multi_lock_mem: dict[str, object] = {}
        self.pending_transmitter_request: dict[str, object] | None = None
        self.building_upgrade_state_mem: dict[str, object] = default_building_upgrade_state()
        self.synth_state_mem: dict[str, object] = default_synth_state()
        self.universe_status: dict[str, object] = {}
        self.colony_refusal_state: dict[str, object] = {}
        self.game_statistics_mem: dict[str, object] | None = None
        self.galaxy_sweep_mem: dict[str, object] = default_galaxy_sweep_state()
        self.sweep_xhr_timestamps: deque[float] = deque()
        self.last_galaxy_browser_coords: tuple[int, int] | None = None
        self.sweep_in_progress: bool = False
        self.sweep_is_manual: bool = False
        self.sweep_stop_event = threading.Event()
        self.sweep_wake_event = threading.Event()
        self.sweep_preempt_event = threading.Event()
        self.sweep_preempt_reason: str | None = None
        self.sweep_done_event = threading.Event()
        self.sweep_done_event.set()
        self.last_live_command_mono: float = 0.0
        self.sweep_thread: threading.Thread | None = None
        self.smart_sweep_summary: dict[str, object] = {}
        self.smart_sweep_summary_ts: float = 0.0
        self.planner_closed: bool = False
        self.planner_threads: dict[str, threading.Thread] = {}
        self.planner_proc_cancels: dict[str, Callable[[], None]] = {}
        self.planner_job_seq: int = 0
        self.config_opt_job: dict[str, object] = new_idle_planner_job("config_optimizer")
        self.ai_planner_job: dict[str, object] = new_idle_planner_job("ai_planner")
        self.active_config_opt_mem: dict[str, object] | None = None
        self.active_ai_plan_mem: dict[str, object] | None = None
        self.config_opt_runs_mem: list[dict[str, object]] = []
        self.ai_planner_runs_mem: list[dict[str, object]] = []
        self.reserved_floors_mem: dict[str, dict[str, int]] = {}
        self.planet_specializations_mem: dict[str, str] = {}
        self.custom_planet_names: dict[str, str] = {}
        self.co_yearly_proj_cache: dict[tuple[object, ...], dict[str, object]] = {}
        self.recent_transport_dispatches: list[dict[str, object]] = []
        self.galaxy_debris_amounts: dict[str, dict[str, int]] = {}
        self.event_planets: dict[str, dict[str, object]] = {}
        self.last_early_transport_needs: dict[int, dict[str, object]] = {}
        self.last_early_transport_needs_sig: object = None
        self.universe_max_galaxies: int | None = None
        self.last_recorded_prod_minute: int | None = None
        self.hourly_prod_cache_key: object = None
        self.hourly_prod_cache: list[dict[str, object]] = []
        self.loot_recycle_cache_key: object = None
        self.loot_recycle_cache: dict[str, object] | None = None
        self.field_conflicts_mem: dict[str, dict[str, object]] = {}
        self.notified_field_conflict_keys: set[str] = set()
        self.adaptive_idle_buckets: dict[int, dict[str, object]] = {}
        self.plan_eval = PlanEvalRuntime()
        self.transport_realized_utilization: float = BridgeConstants.TRANSPORT_UTIL_DEFAULT
        self.delivered_transport_events: list[dict[str, object]] = []
        self.infra_transport_spend_ledger: list[dict[str, object]] = []
        self.infra_transport_last_spend_ts: float = time.time()
        self.spare_ship_spend_ledger: list[dict[str, object]] = []
        self.last_auto_ai_replan_ts: float = 0.0
        self.last_auto_ai_replan_reason: str = ""
        self.last_drift_check_mono: float = 0.0
        self.ai_planner_latched: bool | None = None
        self.auto_handoff_last_ts: float = 0.0
        self.stacking_boot_reading_seen: bool = False
        self.auto_handoff_consecutive_failures: int = 0
        self.inflight_browser_waiters: int = 0
        self.tracked_browser_lock = TrackedBrowserLock(self)
        self.browser_restart = BrowserRestartRuntimeState(boot_ts=(now_boot := time.time()), timer_anchor_ts=now_boot)

    def init_executors(self) -> None:
        """Build or refresh live and dry-run `ActionExecutor` instances from current strategy config."""
        self.live_executor, self.dry_executor = build_action_executors(
            self.strategy_config,
            max_actions_per_hour_override=self.max_actions_per_hour_override,
            page_limiter=self.page_limiter,
            executor_max_limiter_wait=self.executor_max_limiter_wait,
        )

    def sync_executors_from_config(self) -> None:
        """Propagate strategy config permission flags and hourly budget to both executors."""
        cfg = self.strategy_config
        for executor in (self.live_executor, self.dry_executor):
            executor.allow_fleetsave = cfg.allow_fleetsave
            executor.allow_raids = cfg.allow_raids
            executor.allow_colonize = cfg.allow_colonize
            executor.allow_transport = cfg.allow_transport
            executor.allow_transmitter = cfg.allow_transmitter
            executor.allow_free_building_upgrades = cfg.allow_free_building_upgrades
            executor.allow_synth_nodes = cfg.allow_synth_nodes
            executor.starbases_fly_missions = cfg.starbases_fly_missions
            executor.spy_via_galaxy_bar = cfg.spy_via_galaxy_bar
            executor.fleet_direct_planet_open = cfg.fleet_direct_planet_open
            executor.colony_escape_reserve_max_per_planet = cfg.colony_escape_reserve_max_per_planet
            if self.max_actions_per_hour_override is None:
                executor.max_actions_per_hour = resolve_executor_hourly_budget(cfg)

    def is_browser_port_open(self) -> bool:
        """Return True when the configured Chrome DevTools debug port is open."""
        args = (self.debug_port,) if self.debug_host == "127.0.0.1" else (self.debug_port, self.debug_host)
        return bool(browser_mod.is_debug_port_open(*args))

    def record_rate_limit(self, retry_after: float | None = None) -> float:
        res = float(self.page_limiter.record_rate_limit(retry_after))
        self.snapshot_dirty = True
        mark_snapshot_dirty_for(self)
        return res

    def rate_limit_remaining(self) -> float:
        return float(self.page_limiter.rate_limit_remaining())

    def record_server_rate_limit(self, exc: RateLimitError) -> None:
        """Record a server-sent `RateLimitError` once per limiter instance."""
        if not exc.server_throttle or exc in self._recorded_rate_limit_errors:
            return
        rem = safe_limiter_wait(self.page_limiter.rate_limit_remaining(), 0.0, min_val=0.0)
        req = safe_limiter_wait(exc.retry_after, 45.0, min_val=1.0)
        self._recorded_rate_limit_errors.add(exc)
        if rem > 0.0 and req <= rem + 1.0:
            return
        self.page_limiter.record_rate_limit(req)
        self.snapshot_dirty = True
        mark_snapshot_dirty_for(self)

    def raise_if_rate_limited(self) -> None:
        if (rem := self.page_limiter.rate_limit_remaining()) <= 0.0:
            return
        err = RateLimitError(
            f"SpaceInvasion rate-limit cooldown active ({rem:.1f}s remaining; retry after {rem:.1f}s).",
            retry_after=rem,
            server_throttle=True,
        )
        self._recorded_rate_limit_errors.add(err)
        raise err

    def build_db_backend_status(self, *, include_ping: bool = False) -> dict[str, object]:
        """Build the `db_backend` diagnostic mapping for health and DB endpoints."""
        return build_db_backend_status_dict(
            self.db,
            selection_source=self.db_selection_source,
            resolved_postgres_url=self.resolved_postgres_url,
            include_ping=include_ping,
        )

    def sync_page_limiter_from_config(self, cfg: StrategyConfig) -> None:
        """Update non-injected `PageViewLimiter` rate limits from `StrategyConfig`."""
        if not self.custom_page_limiter_injected:
            configure_page_limiter_from_config(self.page_limiter, cfg)

    def invalidate_dashboard_cache(self, *, keep_static_state: bool = False) -> None:
        """Clear derived dashboard, plan, action-graph, and planner caches."""
        self.dash_cache_state_ref = None
        if not keep_static_state:
            self.dash_static_state_key = self.dash_static_state_val = self.dash_static_state_ver = None
        self.dash_static_cache_key = self.dash_static_cache_json = None
        self.dash_plan_cache_key = self.dash_plan_cache_val = self.dash_ag_cache_key = self.dash_ag_cache_json = None
        self.co_goals_cache_key = self.co_goals_cache = self.active_ai_cache_key = self.active_ai_cache = None
        self.dash_full_cache_key = self.dash_full_cache_json = None
        self.snapshot_dirty = True
        mark_snapshot_dirty_for(self)

    def _read_db_change_token(self, *, telemetry_only: bool) -> tuple[int, int, int] | None:
        if self.db is None:
            return None
        try:
            tok = self.db.telemetry_change_token() if telemetry_only else self.db.change_token()
        except BRIDGE_RUNTIME_ERRORS:
            return None
        return (int(tok[0]), int(tok[1]), int(tok[2])) if (isinstance(tok, tuple) and len(tok) == 3) else None

    def db_total_changes_token(self) -> tuple[int, int, int] | None:
        """Return the database change token used to memoize read-only DB projections."""
        return self._read_db_change_token(telemetry_only=False)

    def db_telemetry_changes_token(self) -> tuple[int, int, int] | None:
        """Return the telemetry DB change token (unaffected by config/meta-only writes)."""
        return self._read_db_change_token(telemetry_only=True)

    def pick_executor(self, dry_run: bool) -> ActionExecutor:
        return self.dry_executor if dry_run else self.live_executor

    @staticmethod
    def resolve_planet(state: GameState, planet_id: int | None) -> PlanetState:
        """Resolve a target `PlanetState` by ID or active planet, raising `ApiRequestError` if absent."""
        if planet_id is None:
            planet = state.active_planet()
        else:
            planet = next((p for p in state.planets if p.planet_id == planet_id), None)
        if planet is not None:
            return planet
        label = "None" if planet_id is None else game_data.fmt_compact_int(planet_id)
        raise ApiRequestError(f"Planet {label} not found in state.")
