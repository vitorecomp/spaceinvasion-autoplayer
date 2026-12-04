"""Bridge constants, default state factories, and database/config bootstrap helpers."""

from __future__ import annotations

from pathlib import Path

from backend.core.config import StrategyConfig, load_strategy_config
from backend.db import config_store as _config_store
from backend.db.dsn import (
    ResolvedDatabaseConfig,
    build_default_postgres_url,
    is_postgres_dsn,
    normalize_backend_name,
    redact_db_url,
    resolve_database_config,
)
from backend.db.session import DEFAULT_MAX_OVERFLOW, DEFAULT_POOL_SIZE
from backend.runtime.bridge._context_locks import (
    DEFAULT_EXECUTOR_ACTION_DELAY_RANGE as DEFAULT_EXECUTOR_ACTION_DELAY_RANGE,
)
from backend.runtime.bridge._context_locks import (
    resolve_executor_action_delay_range as resolve_executor_action_delay_range,
)
from backend.runtime.bridge._context_locks import (
    sync_executor_action_delay_range as sync_executor_action_delay_range,
)
from backend.runtime.bridge._db_gateway import RuntimeDatabaseGateway
from backend.runtime.bridge._helpers import REPO_ROOT_DIR, safe_hourly_budget, safe_limiter_wait
from backend.runtime.postgres_ctl import (
    ensure_postgres_container_ready,
    get_podman_postgres_status,
    get_process_env,
    is_container_runtime,
    ping_postgres,
)
from backend.session.client import PageViewLimiter
from backend.session.executor import ActionExecutor


class BridgeConstants:
    """Immutable timing, budget, and detection constants shared across bridge collaborators."""

    SNAPSHOT_CACHE_TTL_S: float = 6.0
    RESEARCH_SYNC_TTL_S: float = 60.0
    SHIPYARD_SYNC_TTL_S: float = 120.0
    SPIO_SYNC_TTL_S: float = 30.0
    FLEET_SLOT_COOLDOWN_S: float = 180.0
    ADAPTIVE_IDLE_BUCKET_SECONDS: float = 600.0
    ADAPTIVE_IDLE_MAX_BUCKETS: int = 144
    AI_DRIFT_REPLAN_COOLDOWN_SECONDS: float = 1800.0
    AI_DRIFT_REPLAN_MAX_AGE_SECONDS: float = 14400.0
    AI_DRIFT_CHECK_MIN_INTERVAL_SECONDS: float = 60.0
    AI_DRIFT_LOOT_SHIFT_RATIO: float = 0.25
    TRANSPORT_UTIL_MIN: float = 0.2
    TRANSPORT_UTIL_MAX: float = 0.9
    TRANSPORT_UTIL_DEFAULT: float = 0.5
    TRANSPORT_UTIL_EWMA_ALPHA: float = 0.15
    DELIVERED_TRANSPORT_WINDOW_SECONDS: float = 86400.0
    DELIVERED_TRANSPORT_MAX_EVENTS: int = 500
    DELIVERED_TRANSPORT_MIN_SAMPLES: int = 3
    DELIVERED_TRANSPORT_MIN_SPAN_HOURS: float = 1.0
    INFRA_TRANSPORT_SPEND_WINDOW_SECONDS: float = 3600.0
    INFRA_TRANSPORT_MAX_CARRYOVER_HOURS: float = 2.0
    SPARE_SHIP_BUDGET_WINDOW_HOURS: float = 4.0
    REALIZED_LOOT_WINDOW_HOURS: int = 24
    REALIZED_INCOME_BASIS: str = "realized_24h"
    ADAPTIVE_IDLE_STATE_KEYS: tuple[str, ...] = (
        "building",
        "ready_not_started",
        "field_conflict",
        "storage_blocked",
        "transport_inbound",
        "waiting_metal",
        "waiting_pig_iron",
        "waiting_kryptonite",
        "waiting_spice",
        "idle_complete",
    )
    FLEET_SLOT_BUSY_MARKERS: tuple[str, ...] = (
        "no ship input fields found on internalfleet",
        "no free fleet slot",
        "too many fleets",
        "fleeterr.toomanyfleets",
        "fleeterr.nofreeslot",
    )


def new_idle_planner_job(kind: str) -> dict[str, object]:
    """Create a clean idle planner job record."""
    return {
        "job_id": None,
        "kind": kind,
        "status": "idle",
        "phase": "idle",
        "progress": 0.0,
        "progress_pct": 0.0,
        "started_ts": None,
        "finished_ts": None,
        "elapsed_ms": 0.0,
        "trigger_source": "",
        "run_id": None,
        "error": None,
        "auto_replan_ai": False,
    }


def default_bot_control_state() -> dict[str, object]:
    """Return initial bot-control flags."""
    return {
        "paused": False,
        "mode_override": None,
        "captcha_blocked": False,
        "captcha_message": None,
    }


def default_transmitter_state() -> dict[str, object]:
    """Return initial in-memory transmitter state."""
    return {
        "last_activated_day": "",
        "last_checked_day": "",
        "daily_bonus_checked_day": "",
        "daily_bonus_collected_day": "",
        "daily_bonus_available": False,
        "daily_bonus_available_day": "",
        "last_activated_ts": 0.0,
        "last_checked_ts": 0.0,
        "free_spins_remaining": None,
        "transmitter_hold_reserve_spins": 0,
        "transmitter_hold_expiry_ts": None,
        "held_spins": 0,
        "spendable_spins": None,
        "hold_active": False,
        "hold_release_reason": "",
        "daily_spin_cap": 10,
        "login_streak_day": None,
        "login_streak_day_date": "",
        "yield_multiplier": 1,
        "yield_multiplier_day": "",
        "streak_multiplier_history": [],
        "last_reward": "",
        "untracked_gift_pool_spins": 0,
        "untracked_gift_pool_src_id": None,
        "gift_pool_note": "",
        "total_activations": 0,
        "activations_today": 0,
        "activations_today_day": "",
    }


def default_building_upgrade_state() -> dict[str, object]:
    """Return initial in-memory free building upgrade state."""
    return {
        "last_attempt_day": "",
        "last_attempt_ts": 0.0,
        "last_attempt_ok": None,
        "last_attempt_building_id": None,
        "last_success_day": "",
        "last_success_ts": 0.0,
        "last_failure_day": "",
        "last_failure_ts": 0.0,
        "last_failure_reason": "",
        "total_activations": 0,
        "activations_today": 0,
        "activations_today_day": "",
        "buildings": {},
    }


def default_synth_state() -> dict[str, object]:
    """Return initial in-memory Synth network summary state."""
    return {
        "points": None,
        "used": None,
        "free": None,
        "active_ids": [],
        "energy": None,
        "deleted": False,
        "last_checked_day": "",
        "last_checked_ts": 0.0,
        "last_placed_day": "",
        "last_placed_ts": 0.0,
        "last_placed_ids": [],
        "last_failed_day": "",
        "last_error": "",
        "total_placements": 0,
    }


def default_galaxy_sweep_state() -> dict[str, object]:
    """Return initial in-memory galaxy sweep telemetry."""
    return {
        "cursor_galaxy": 1,
        "cursor_system": 1,
        "last_sweep_started_ts": 0.0,
        "last_sweep_completed_ts": 0.0,
        "next_sweep_due_ts": 0.0,
        "last_pages_scanned": 0,
        "last_players_found": 0,
        "last_colonies_found": 0,
        "last_debris_found": 0,
        "total_sweeps": 0,
        "total_pages_scanned": 0,
        "click_delay_seconds": 1.5,
        "click_jitter_seconds": 0.6,
    }


def open_runtime_gateway(
    target: Path | str,
    *,
    db_backend: str | None = None,
    pool_size: int = DEFAULT_POOL_SIZE,
    max_overflow: int = DEFAULT_MAX_OVERFLOW,
) -> RuntimeDatabaseGateway:
    """Open a `RuntimeDatabaseGateway` from an explicit PostgreSQL DSN or fallback env config."""
    if db_backend is not None and str(db_backend).strip().lower() not in ("", "auto"):
        normalize_backend_name(db_backend)
    raw = str(target).strip()
    if is_postgres_dsn(raw):
        dsn = raw
    else:
        resolved = resolve_database_config(
            explicit_backend=db_backend,
            root_dir=REPO_ROOT_DIR,
            env=get_process_env(),
        )
        dsn = resolved.postgres_url
    return RuntimeDatabaseGateway.from_dsn(dsn, pool_size=pool_size, max_overflow=max_overflow)


def open_bridge_database(
    *,
    db_path: Path | str | None,
    db_backend: str | None,
    db_url: str | None,
    log_dir: Path | None,
) -> tuple[RuntimeDatabaseGateway | None, str, str]:
    """Open the configured PostgreSQL `RuntimeDatabaseGateway` (or None when disabled)."""
    selection_source = "explicit"
    proc_env = get_process_env()
    resolved_url = build_default_postgres_url(proc_env)
    if db_backend is not None and str(db_backend).strip().lower() not in ("", "auto"):
        normalize_backend_name(db_backend)

    is_live_repo_default_db = False
    if db_path is None and (db_backend is not None or db_url is not None or is_container_runtime(proc_env)):
        is_live_repo_default_db = True
    elif db_path is None and log_dir is not None:
        try:
            is_live_repo_default_db = Path(log_dir).resolve() == (REPO_ROOT_DIR / "logs").resolve()
        except OSError:
            is_live_repo_default_db = False

    if db_path is not None and is_postgres_dsn(str(db_path)):
        selection_source = "explicit_dsn"
        resolved_url = str(db_path).strip()
        return open_runtime_gateway(resolved_url, db_backend="postgres"), selection_source, resolved_url
    if is_live_repo_default_db:
        resolved_cfg: ResolvedDatabaseConfig = resolve_database_config(
            explicit_backend=db_backend,
            explicit_db_url=db_url,
            root_dir=REPO_ROOT_DIR,
            env=proc_env,
        )
        ensure_postgres_container_ready(
            resolved_cfg.postgres_url,
            root_dir=REPO_ROOT_DIR,
            auto_start=resolved_cfg.auto_start_podman,
        )
        db = open_runtime_gateway(resolved_cfg.postgres_url, db_backend="postgres")
        return db, resolved_cfg.selection_source, resolved_cfg.postgres_url
    if db_path is not None or log_dir is not None:
        eff_path: Path | str = db_path if db_path is not None else (Path(log_dir).parent / "data" / "postgres")  # type: ignore[arg-type]
        db = open_runtime_gateway(eff_path, db_backend=db_backend)
        pg_dsn = str(db.postgres_url or "")
        if is_postgres_dsn(pg_dsn):
            resolved_url = pg_dsn
        return db, selection_source, resolved_url
    return None, selection_source, resolved_url


def resolve_initial_strategy_config(
    *,
    config_path: Path | None,
    log_dir: Path | None,
    db_backend: str | None,
    db_url: str | None,
) -> StrategyConfig:
    """Resolve the initial `StrategyConfig` matching legacy `GameApiBridge` startup precedence."""
    if config_path is not None:
        return load_strategy_config(config_path)
    if log_dir is not None or db_backend is not None or db_url is not None or is_container_runtime():
        return _config_store.load_strategy_config(None)
    return StrategyConfig()


def resolve_novnc_url(novnc_url: str | None, debug_host: str) -> str | None:
    """Resolve optional noVNC viewer URL for container or remote Chrome sessions."""
    cleaned = (novnc_url or "").strip()
    if cleaned:
        return cleaned
    if is_container_runtime() or debug_host not in ("127.0.0.1", "localhost", "::1"):
        return "http://127.0.0.1:7900/vnc.html?autoconnect=true&resize=scale"
    return None


def resolve_executor_max_limiter_wait(raw: float | None, max_wait: float) -> float | None:
    """Resolve executor limiter wait cap relative to bridge `max_wait`."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = safe_limiter_wait(raw, max_wait)
        return val if val != 8.0 else max_wait
    return max_wait


def resolve_executor_hourly_budget(cfg: StrategyConfig, *, max_actions_per_hour_override: int | None = None) -> int:
    """Resolve effective hourly action budget (uncapped to 100k during Full Boost unless overridden)."""
    if max_actions_per_hour_override is not None:
        return safe_hourly_budget(max_actions_per_hour_override, 60)
    if bool(cfg.full_boost_enabled):
        return 100_000
    return safe_hourly_budget(cfg.max_actions_per_hour, 60)


def build_action_executors(
    cfg: StrategyConfig,
    *,
    max_actions_per_hour_override: int | None,
    page_limiter: PageViewLimiter,
    executor_max_limiter_wait: float | None,
) -> tuple[ActionExecutor, ActionExecutor]:
    """Construct paired live and dry-run `ActionExecutor` instances."""
    enforce_hourly = max_actions_per_hour_override is not None
    budget = resolve_executor_hourly_budget(cfg, max_actions_per_hour_override=max_actions_per_hour_override)
    delay_range = resolve_executor_action_delay_range(cfg)

    def _make(dry: bool) -> ActionExecutor:
        return ActionExecutor(
            dry_run=dry,
            max_actions_per_hour=budget,
            enforce_hourly_cap=enforce_hourly,
            action_delay_range=delay_range,
            allow_fleetsave=cfg.allow_fleetsave,
            allow_raids=cfg.allow_raids,
            allow_colonize=cfg.allow_colonize,
            allow_transport=cfg.allow_transport,
            allow_transmitter=cfg.allow_transmitter,
            allow_free_building_upgrades=cfg.allow_free_building_upgrades,
            allow_synth_nodes=cfg.allow_synth_nodes,
            starbases_fly_missions=cfg.starbases_fly_missions,
            spy_via_galaxy_bar=cfg.spy_via_galaxy_bar,
            fleet_direct_planet_open=cfg.fleet_direct_planet_open,
            colony_escape_reserve_max_per_planet=cfg.colony_escape_reserve_max_per_planet,
            page_limiter=page_limiter,
            max_limiter_wait=executor_max_limiter_wait,
        )

    return _make(False), _make(True)


def build_db_backend_status_dict(
    db: RuntimeDatabaseGateway | None,
    *,
    selection_source: str,
    resolved_postgres_url: str,
    include_ping: bool = False,
) -> dict[str, object]:
    """Build the `db_backend` diagnostic mapping for health and DB endpoints."""
    out: dict[str, object] = {
        "backend": str(db.backend_name) if db is not None else "none",
        "target": str(db.display_target) if db is not None else "",
        "selection_source": selection_source,
        "container_mode": is_container_runtime(),
        "postgres_target": redact_db_url(resolved_postgres_url),
    }
    if include_ping:
        out["podman"] = get_podman_postgres_status(force=False)
        pg_ok, pg_ms, pg_msg = ping_postgres(resolved_postgres_url, timeout=1.5)
        out["postgres_reachable"] = pg_ok
        out["postgres_latency_ms"] = pg_ms
        out["postgres_server"] = pg_msg if pg_ok else ""
        out["postgres_error"] = "" if pg_ok else pg_msg
    return out
