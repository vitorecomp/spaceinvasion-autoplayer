"""AI-Planner background/sync job runner and optional live refresh / Config Optimizer bootstrap helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import logging
import time

from backend.core.config import StrategyConfig
from backend.core.model import GameState
from backend.core.page_purpose import command_context
from backend.planner import ai as ai_mod
from backend.planner import config_optimizer as co_mod
from backend.planner.ai._runner_params import sync_ai_policy_params
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge import _value_plan
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import (
    BRIDGE_RUNTIME_ERRORS,
    redact_api_payload,
    safe_api_int,
)
from backend.runtime.bridge._hostile_watch import read_client_snapshot_flags
from backend.runtime.bridge._lock_hold_meter import browser_lock_context
from backend.runtime.bridge._planner_jobs_ai_exec import (
    bootstrap_config_optimizer_for_ai as _bootstrap_co_exec,
)
from backend.runtime.bridge._planner_jobs_ai_exec import (
    run_ai_inline,
    run_ai_subprocess,
)
from backend.runtime.bridge._planner_jobs_ai_exec import (
    sync_solar_params as _sync_solar_params,
)
from backend.runtime.bridge._planner_jobs_co_runner import WORKER_ERRORS
from backend.runtime.bridge._planner_jobs_handoff import (
    handoff_trigger_base,
    record_auto_handoff_failure,
    reset_auto_handoff_failures,
)
from backend.runtime.bridge._planner_jobs_lifecycle import (
    PlannerJobCancelledError,
    claim_planner_job,
    dispatch_planner_job,
    ensure_planner_not_closed,
    finish_job_record,
    finish_planner_worker_cancelled,
    finish_planner_worker_error,
    update_job_progress,
)
from backend.runtime.bridge._planner_jobs_persist import (
    persist_config_optimizer_result as persist_config_optimizer_result,
)
from backend.runtime.bridge._planner_jobs_state import (
    get_active_ai_planner,
    get_active_config_optimizer,
    get_planner_state,
    get_reserved_floors,
)
from backend.runtime.bridge._planner_jobs_telemetry import (
    snapshot_attack_history,
    snapshot_universe_research_max_map,
)
from backend.runtime.bridge._restart_priority import should_defer_browser_admission
from backend.runtime.bridge.ledgers import LedgerTelemetryService
from backend.runtime.bridge.planet_names import PlanetNameService
from backend.runtime.bridge.state_cache import StateCacheService
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client import RateLimitError

_LOGGER = logging.getLogger(__name__)
_REFRESH_ERRORS: tuple[type[Exception], ...] = (SpaceInvasionAuthError, *BRIDGE_RUNTIME_ERRORS)
_REAL_RUN_AI_PLANNER = ai_mod.run_ai_planner
_REAL_COMPUTE_ATTACK_TELEMETRY = ai_mod.compute_attack_telemetry
_REAL_RUN_CONFIG_OPTIMIZER = co_mod.run_config_optimizer


def _maybe_refresh_live_state_for_ai(
    ctx: BridgeContext,
    state_cache: StateCacheService,
    *,
    on_antibot_pause: Callable[[BaseException], None] | None,
) -> None:
    if should_defer_browser_admission(ctx, cmd_name="ai_planner_refresh")[0]:
        return
    with browser_lock_context("ai_planner"), ctx.lock:
        if (
            not ctx.is_browser_port_open()
            or ctx.page_limiter.rate_limit_remaining() > 0.0
            or ctx.bot_control.get("captcha_blocked")
            or should_defer_browser_admission(ctx, cmd_name="ai_planner_refresh", latch_if_blocked=False)[0]
        ):
            return
        with command_context("ai_planner", overwrite=False):
            try:
                with ctx.client_factory(ctx.debug_port) as client:
                    fresh_snap = state_cache.read_snapshot(
                        client,
                        include_buildings=True,
                        include_research=True,
                        include_shipyard=True,
                        return_home=False,
                        priority="normal",
                    )
                    obs_active, obs_home = read_client_snapshot_flags(client)
                    state_cache.record_state(
                        fresh_snap,
                        fetched_buildings=True,
                        fetched_research=True,
                        fetched_shipyard=True,
                        fetched_home=obs_home,
                        observed_active_planet=obs_active,
                    )
                    cur_url = str(client.driver.current_url or "")
                    if cur_url:
                        ctx.last_url = cur_url
            except RateLimitError as exc:
                ctx.record_server_rate_limit(exc)
            except AntiBotChallengeError as exc:
                if on_antibot_pause is not None:
                    on_antibot_pause(exc)
            except _REFRESH_ERRORS:
                _LOGGER.warning(
                    "Optional live state refresh before AI-Planner run failed; using cached state", exc_info=True
                )


def bootstrap_config_optimizer_for_ai(
    ctx: BridgeContext,
    display_state: GameState,
    *,
    uni_max: Mapping[str, int],
    reserved_floors: Mapping[str, Mapping[str, int]],
    custom_names: Mapping[str, str],
    cfg: StrategyConfig,
    base_params: Mapping[str, object],
    progress_cb: Callable[[str, float], None] | None = None,
) -> tuple[int, dict[str, object]]:
    """Delegate CO bootstrap while keeping `_planner_jobs_ai_runner` patch points intact."""
    return _bootstrap_co_exec(
        ctx,
        display_state,
        uni_max=uni_max,
        reserved_floors=reserved_floors,
        custom_names=custom_names,
        cfg=cfg,
        base_params=base_params,
        progress_cb=progress_cb,
        persist_co_fn=persist_config_optimizer_result,
    )


def _run_ai_planner_worker(
    ctx: BridgeContext,
    *,
    job_id: str,
    started_ts: float,
    display_state: GameState,
    target_config: Mapping[str, object] | None,
    config_run_id: int | None,
    uni_max: Mapping[str, int],
    reserved_floors: Mapping[str, Mapping[str, int]],
    custom_names: Mapping[str, str],
    cfg: StrategyConfig,
    base_params: Mapping[str, object],
    persisted_params: Mapping[str, object],
    raid_rows: Sequence[Mapping[str, object]],
    message_rows: Sequence[Mapping[str, object]],
    realized_loot: Mapping[str, object] | None,
    trigger_source: str,
    sync: bool = True,
    on_publish_snapshot: Callable[[], None] | None,
    outcome: dict[str, object],
) -> None:
    def _progress(phase: str, pct: float) -> None:
        update_job_progress(ctx, kind="ai_planner", job_id=job_id, started_ts=started_ts, phase=phase, pct=pct)

    handoff_base = (
        handoff_trigger_base(trigger_source) if str(trigger_source or "").startswith("auto_replan:") else None
    )
    use_subprocess = (
        not sync
        and ai_mod.run_ai_planner is _REAL_RUN_AI_PLANNER
        and ai_mod.compute_attack_telemetry is _REAL_COMPUTE_ATTACK_TELEMETRY
        and (target_config is not None or co_mod.run_config_optimizer is _REAL_RUN_CONFIG_OPTIMIZER)
    )
    t0 = time.monotonic()
    try:
        ensure_planner_not_closed(ctx)
        run_params = _value_plan.attach_value_plan_context(ctx, display_state, base_params)
        exec_fn = run_ai_subprocess if use_subprocess else run_ai_inline
        run_id, res, elapsed_ms = exec_fn(
            ctx,
            job_id=job_id,
            display_state=display_state,
            target_config=target_config,
            config_run_id=config_run_id,
            uni_max=uni_max,
            reserved_floors=reserved_floors,
            custom_names=custom_names,
            cfg=cfg,
            base_params=run_params,
            persisted_params=persisted_params,
            raid_rows=raid_rows,
            message_rows=message_rows,
            realized_loot=realized_loot,
            trigger_source=trigger_source,
            started_mono=t0,
            progress_cb=_progress,
            bootstrap_fn=bootstrap_config_optimizer_for_ai,
        )
        _value_plan.note_value_plan_result(ctx, res, run_id=run_id)
        final_job, closed_now = finish_job_record(
            ctx, kind="ai_planner", job_id=job_id, elapsed_ms=elapsed_ms, run_id=run_id
        )
        if handoff_base is not None and not closed_now:
            reset_auto_handoff_failures(ctx)
        if res is not None:
            outcome["result"] = res
        outcome["run_id"], outcome["job"] = run_id, final_job
        if on_publish_snapshot is not None and not closed_now:
            on_publish_snapshot()
    except PlannerJobCancelledError as exc:
        finish_planner_worker_cancelled(
            ctx, kind="ai_planner", job_id=job_id, started_mono=t0, outcome=outcome, exc=exc
        )
    except WORKER_ERRORS as exc:
        finish_planner_worker_error(
            ctx,
            kind="ai_planner",
            job_id=job_id,
            started_mono=t0,
            exc=exc,
            handoff_base=handoff_base,
            record_failure_fn=record_auto_handoff_failure,
            redact_fn=redact_api_payload,
            on_publish_snapshot=on_publish_snapshot,
            outcome=outcome,
        )


def resolve_ai_job_params(
    active_co: Mapping[str, object] | None,
    active_ai: Mapping[str, object] | None,
    *,
    params: Mapping[str, object] | None,
    auto_run_config_if_missing: bool,
    override_config_run_id: int | None,
    override_config_result: Mapping[str, object] | None,
    cfg: StrategyConfig | None = None,
) -> tuple[Mapping[str, object] | None, int | None, dict[str, object], dict[str, object]]:
    raw_co_res = active_co.get("result") if isinstance(active_co, Mapping) else None
    target_config: Mapping[str, object] | None = override_config_result
    config_run_id: int | None = override_config_run_id
    if target_config is None and isinstance(raw_co_res, Mapping):
        target_config = raw_co_res
        config_run_id = safe_api_int(active_co.get("run_id") if isinstance(active_co, Mapping) else None, 0) or None
    if target_config is None and not auto_run_config_if_missing:
        raise ApiRequestError("No active Config Optimizer target found. Run Config Optimization first.")
    base_params: dict[str, object] = dict(ai_mod.DEFAULT_AI_PLANNER_PARAMS)
    raw_ai_p = active_ai.get("params") if isinstance(active_ai, Mapping) else None
    if isinstance(raw_ai_p, Mapping):
        base_params.update({k: v for k, v in raw_ai_p.items() if k != "warm_start_genes"})
    _sync_solar_params(base_params, cfg)
    sync_ai_policy_params(base_params, cfg, active_ai)
    if isinstance(params, Mapping):
        base_params.update(dict(params))
    persisted_params = _value_plan.strip_transient_ai_params(base_params)
    return target_config, config_run_id, base_params, persisted_params


def start_ai_planner_job(
    ctx: BridgeContext,
    names: PlanetNameService,
    state_cache: StateCacheService,
    ledgers: LedgerTelemetryService,
    *,
    params: Mapping[str, object] | None = None,
    sync: bool = False,
    refresh: bool = False,
    trigger_source: str = "manual",
    auto_run_config_if_missing: bool = True,
    override_config_run_id: int | None = None,
    override_config_result: Mapping[str, object] | None = None,
    on_publish_snapshot: Callable[[], None] | None = None,
    on_antibot_pause: Callable[[BaseException], None] | None = None,
) -> dict[str, object]:
    """Start (synchronously or in a daemon thread) an AI-Planner trajectory optimization run."""
    if refresh:
        _maybe_refresh_live_state_for_ai(ctx, state_cache, on_antibot_pause=on_antibot_pause)

    with ctx.state_lock:
        snap_state = get_planner_state(ctx)
        if snap_state is None:
            raise ApiRequestError("No game state snapshot available yet; open /state or /dashboard first.")
        snap_state = state_cache.merge_economy_rates(snap_state)
        custom_names = names.get_custom_planet_names_locked()
        display_state = names.apply_custom_planet_names_to_state(snap_state, custom_names) or snap_state
        active_co = get_active_config_optimizer(ctx)
        if override_config_run_id is not None and override_config_result is None and ctx.db is not None:
            active_run_id = safe_api_int(active_co.get("run_id") if isinstance(active_co, Mapping) else None, 0)
            if active_run_id != int(override_config_run_id):
                by_id = ctx.db.get_config_optimizer_run(int(override_config_run_id))
                if by_id is not None:
                    active_co = by_id
        active_ai = get_active_ai_planner(ctx)
        raid_rows, message_rows = snapshot_attack_history(ctx, ledgers)
        uni_max = snapshot_universe_research_max_map(state_cache, snap_state)
        reserved_floors = get_reserved_floors(ctx)
        cfg = ctx.strategy_config
        realized_loot = ledgers.get_realized_loot_hourly_locked() if cfg.ai_adaptive_execution else None

    target_config, config_run_id, base_params, persisted_params = resolve_ai_job_params(
        active_co,
        active_ai,
        params=params,
        auto_run_config_if_missing=auto_run_config_if_missing,
        override_config_run_id=override_config_run_id,
        override_config_result=override_config_result,
        cfg=cfg,
    )
    job_id, seq, started_ts, initial_or_busy = claim_planner_job(
        ctx, kind="ai_planner", command="ai_planner_run", sync=sync, trigger_source=trigger_source, auto_replan_ai=False
    )
    if job_id is None:
        return initial_or_busy

    outcome: dict[str, object] = {}

    def _worker() -> None:
        _run_ai_planner_worker(
            ctx,
            job_id=job_id,
            started_ts=started_ts,
            display_state=display_state,
            target_config=target_config,
            config_run_id=config_run_id,
            uni_max=uni_max,
            reserved_floors=reserved_floors,
            custom_names=custom_names,
            cfg=cfg,
            base_params=base_params,
            persisted_params=persisted_params,
            raid_rows=raid_rows,
            message_rows=message_rows,
            realized_loot=realized_loot,
            trigger_source=trigger_source,
            sync=sync,
            on_publish_snapshot=on_publish_snapshot,
            outcome=outcome,
        )

    return dispatch_planner_job(
        ctx,
        kind="ai_planner",
        command="ai_planner_run",
        sync=sync,
        job_id=job_id,
        started_ts=started_ts,
        thread_name=f"si-ai-planner-{seq}",
        initial_or_busy=initial_or_busy,
        worker_fn=_worker,
        outcome=outcome,
        redact_fn=redact_api_payload,
        on_publish_snapshot=on_publish_snapshot,
    )
