"""Config Optimizer background/sync job runner and shared job-lifecycle state helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace
import logging
import subprocess
import time

from backend.core.catalog import normalize_solar_cells_mode, resolve_solar_params
from backend.core.config import StrategyConfig
from backend.core.model import GameState
from backend.planner import config_optimizer as co_mod
from backend.planner.ai._payback import extract_prev_starbase_prices
from backend.planner.config_optimizer._solar_co import SOLAR_OPT_PARAM_KEYS
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, redact_api_payload, safe_api_int
from backend.runtime.bridge._ledgers_telemetry import attach_raid_stats
from backend.runtime.bridge._ledgers_universe import effective_max_planets
from backend.runtime.bridge._planner_jobs_handoff import (
    handoff_trigger_base,
    record_auto_handoff_failure,
    reset_auto_handoff_failures,
)
from backend.runtime.bridge._planner_jobs_lifecycle import (
    PlannerJobCancelledError,
    dispatch_planner_job,
    ensure_planner_not_closed,
    finish_planner_worker_cancelled,
    finish_planner_worker_error,
)
from backend.runtime.bridge._planner_jobs_lifecycle import (
    claim_planner_job as claim_planner_job,
)
from backend.runtime.bridge._planner_jobs_lifecycle import (
    finish_job_record as finish_job_record,
)
from backend.runtime.bridge._planner_jobs_lifecycle import (
    update_job_progress as update_job_progress,
)
from backend.runtime.bridge._planner_jobs_persist import persist_config_optimizer_result
from backend.runtime.bridge._planner_jobs_state import (
    get_active_ai_planner,
    get_active_config_optimizer,
    get_planet_specializations,
    get_planner_state,
    get_reserved_floors,
    list_config_optimizer_runs,
)
from backend.runtime.bridge._planner_jobs_telemetry import snapshot_universe_research_max_map
from backend.runtime.bridge._planner_proc import run_co_in_subprocess
from backend.runtime.bridge.planet_names import PlanetNameService
from backend.runtime.bridge.state_cache import StateCacheService

_LOGGER = logging.getLogger(__name__)
WORKER_ERRORS: tuple[type[Exception], ...] = (
    ApiRequestError,
    *BRIDGE_RUNTIME_ERRORS,
    MemoryError,
    subprocess.SubprocessError,
)
_REAL_RUN_CONFIG_OPTIMIZER = co_mod.run_config_optimizer


def prepare_config_opt_params(
    active_co: Mapping[str, object] | None,
    persisted_specs: Mapping[str, str],
    custom_names: Mapping[str, str],
    reserved_floors: Mapping[str, Mapping[str, int]],
    cfg: StrategyConfig,
    params: Mapping[str, object] | None,
    *,
    max_planets_cap: int | None = None,
    active_co_trigger_source: str = "",
    trigger_source: str = "manual",
) -> tuple[dict[str, object], dict[str, dict[str, int]], dict[str, object] | None]:
    raw_prev = active_co.get("result") if isinstance(active_co, Mapping) else None
    previous_result: dict[str, object] | None = dict(raw_prev) if isinstance(raw_prev, Mapping) else None
    base_params: dict[str, object] = dict(co_mod.DEFAULT_CONFIG_OPTIMIZER_PARAMS)
    eff_co_trigger = str(active_co_trigger_source or "").strip()
    if not eff_co_trigger and isinstance(active_co, Mapping):
        eff_co_trigger = str(active_co.get("trigger_source") or "").strip()
    if isinstance(active_co, Mapping) and isinstance(active_co.get("params"), Mapping):
        raw_ap = active_co["params"]
        if isinstance(raw_ap, Mapping):
            inherited = dict(raw_ap)
            if eff_co_trigger == "auto_for_ai_planner":
                for boot_key in ("catalogue_grid_size", "ga_population_size", "ga_generations"):
                    inherited.pop(boot_key, None)
            base_params.update(inherited)
            if str(trigger_source or "").strip().lower().startswith("auto_") and "horizon_years" not in raw_ap:
                base_params["horizon_years"], base_params["teleporter_all_planets"] = None, False
    base_params["planet_specializations"] = dict(persisted_specs)
    base_params["planet_names"] = dict(custom_names)
    base_params["custom_planet_names"] = dict(custom_names)
    base_params["max_planets"] = (
        max(1, int(max_planets_cap)) if max_planets_cap is not None else max(1, safe_api_int(cfg.max_planets, 11))
    )
    live_solar = resolve_solar_params(cfg)
    if live_solar.mode == "off":
        for s_key in SOLAR_OPT_PARAM_KEYS:
            base_params.pop(s_key, None)
    else:
        base_params["solar_cells_mode"] = normalize_solar_cells_mode(live_solar.mode)
        base_params["solar_cells_trial_planet_id"] = live_solar.trial_planet_id
        base_params["solar_vs_fusion_cost_ratio"] = live_solar.vs_fusion_cost_ratio
        base_params["solar_cells_max_per_planet"] = live_solar.max_per_planet
    base_params["ai_slot_saturation_enabled"] = bool(cfg.ai_slot_saturation_enabled)
    base_params["ai_accelerator_payback_enabled"] = bool(cfg.ai_accelerator_payback_enabled)
    if isinstance(params, Mapping):
        base_params.update(dict(params))
        if "planet_specializations" in params:
            base_params["planet_specializations"] = co_mod.normalize_planet_specializations_map(
                params.get("planet_specializations")
            )
    merged_floors: dict[str, dict[str, int]] = {
        str(pk): {str(bk): max(0, safe_api_int(lv, 0)) for bk, lv in bm.items()}
        for pk, bm in reserved_floors.items()
        if isinstance(bm, Mapping)
    }
    raw_param_floors = base_params.get("reserved_floors_by_planet")
    if isinstance(raw_param_floors, Mapping):
        for pk, bm in raw_param_floors.items():
            if not isinstance(bm, Mapping):
                continue
            slot_f = merged_floors.setdefault(str(pk), {})
            for bk, lv in bm.items():
                slot_f[str(bk)] = max(slot_f.get(str(bk), 0), max(0, safe_api_int(lv, 0)))
    base_params["reserved_floors_by_planet"] = merged_floors
    return base_params, merged_floors, previous_result


_prepare_config_opt_params = prepare_config_opt_params


def _trigger_auto_replan_ai(
    ctx: BridgeContext,
    *,
    start_ai_fn: Callable[..., dict[str, object]],
    sync: bool,
    trigger_source: str,
    run_id: int,
    res: Mapping[str, object] | None,
    handoff_base: str | None,
    outcome: dict[str, object],
) -> None:
    try:
        ai_resp = start_ai_fn(
            params=None,
            sync=sync,
            trigger_source=f"auto_replan:{trigger_source}",
            auto_run_config_if_missing=False,
            override_config_run_id=run_id,
            override_config_result=res,
        )
        outcome["ai_planner_job"] = ai_resp.get("job")
        if sync and "result" in ai_resp:
            outcome["ai_planner_result"] = ai_resp["result"]
        if isinstance(ai_resp, Mapping) and not bool(ai_resp.get("ok", True)) and handoff_base is not None:
            if not ai_resp.get("closed"):
                record_auto_handoff_failure(
                    ctx, trigger_source=handoff_base, error=str(redact_api_payload(ai_resp.get("error") or ""))
                )
    except WORKER_ERRORS as ai_exc:
        _LOGGER.warning("Auto AI-Planner replan after Config Optimizer failed", exc_info=True)
        ai_err_msg = str(redact_api_payload(ai_exc))
        outcome["ai_planner_error"] = ai_err_msg
        if handoff_base is not None and not ctx.planner_closed:
            record_auto_handoff_failure(ctx, trigger_source=handoff_base, error=ai_err_msg)


def _run_config_opt_worker(
    ctx: BridgeContext,
    *,
    job_id: str,
    started_ts: float,
    snap_state: GameState,
    uni_max: Mapping[str, int],
    base_params: Mapping[str, object],
    merged_floors: Mapping[str, Mapping[str, int]],
    custom_names: Mapping[str, str],
    previous_result: Mapping[str, object] | None,
    trigger_source: str,
    auto_replan_ai: bool,
    sync: bool,
    start_ai_fn: Callable[..., dict[str, object]] | None,
    on_publish_snapshot: Callable[[], None] | None,
    outcome: dict[str, object],
) -> None:
    def _progress(phase: str, pct: float) -> None:
        update_job_progress(ctx, kind="config_optimizer", job_id=job_id, started_ts=started_ts, phase=phase, pct=pct)

    handoff_base = handoff_trigger_base(trigger_source)
    use_subprocess = not sync and co_mod.run_config_optimizer is _REAL_RUN_CONFIG_OPTIMIZER
    t0 = time.monotonic()
    try:
        ensure_planner_not_closed(ctx)
        res: Mapping[str, object] | None
        if use_subprocess:
            run_id, res, elapsed_ms = run_co_in_subprocess(
                ctx,
                job_id=job_id,
                snap_state=snap_state,
                uni_max=uni_max,
                base_params=base_params,
                merged_floors=merged_floors,
                custom_names=custom_names,
                previous_result=previous_result,
                trigger_source=str(trigger_source or "manual"),
                started_mono=t0,
                progress_cb=_progress,
            )
        else:
            res = co_mod.run_config_optimizer(
                snap_state,
                universe_research_max=uni_max,
                params=base_params,
                planet_names=custom_names,
                previous_result=previous_result,
                progress_cb=_progress,
            )
            ensure_planner_not_closed(ctx)
            elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
            run_id = persist_config_optimizer_result(
                ctx,
                res,
                params=base_params,
                reserved_floors=merged_floors,
                trigger_source=str(trigger_source or "manual"),
                elapsed_ms=elapsed_ms,
                on_publish_snapshot=None,
            )
        if not (auto_replan_ai and start_ai_fn is not None) and handoff_base is not None and not ctx.planner_closed:
            reset_auto_handoff_failures(ctx)
        final_job, closed_now = finish_job_record(
            ctx, kind="config_optimizer", job_id=job_id, elapsed_ms=elapsed_ms, run_id=run_id
        )
        if res is not None:
            outcome["result"] = res
        outcome["run_id"] = run_id
        outcome["job"] = final_job
        if on_publish_snapshot is not None and not closed_now:
            on_publish_snapshot()
        if auto_replan_ai and not closed_now and start_ai_fn is not None:
            _trigger_auto_replan_ai(
                ctx,
                start_ai_fn=start_ai_fn,
                sync=sync,
                trigger_source=trigger_source,
                run_id=run_id,
                res=res,
                handoff_base=handoff_base,
                outcome=outcome,
            )
    except PlannerJobCancelledError as exc:
        finish_planner_worker_cancelled(
            ctx, kind="config_optimizer", job_id=job_id, started_mono=t0, outcome=outcome, exc=exc
        )
    except WORKER_ERRORS as exc:
        finish_planner_worker_error(
            ctx,
            kind="config_optimizer",
            job_id=job_id,
            started_mono=t0,
            exc=exc,
            handoff_base=handoff_base,
            record_failure_fn=record_auto_handoff_failure,
            redact_fn=redact_api_payload,
            on_publish_snapshot=on_publish_snapshot,
            outcome=outcome,
        )


def enrich_co_payback_state(ctx: BridgeContext, snap_state: GameState, cfg: StrategyConfig) -> GameState:
    """Attach telemetry raid stats and Config Optimizer payback settings onto ``snap_state``."""
    with ctx.state_lock:
        active_ai = get_active_ai_planner(ctx)
    enriched = (
        snap_state
        if (isinstance(snap_state.raid_stats, Mapping) and "slot_saturation" in snap_state.raid_stats)
        else attach_raid_stats(ctx, snap_state)
    )
    snap_rs = dict(enriched.raid_stats) if isinstance(enriched.raid_stats, Mapping) else {}
    snap_rs["config_payback"] = {
        "planner_valuation": str(cfg.planner_valuation),
        "payback_window_days": float(cfg.payback_window_days),
        "colony_escape_reserved_slots": int(cfg.colony_escape_reserved_slots),
        "prev_starbase_prices": extract_prev_starbase_prices(active_ai),
    }
    return replace(enriched, raid_stats=snap_rs)


def start_config_optimizer_job(
    ctx: BridgeContext,
    names: PlanetNameService,
    state_cache: StateCacheService,
    *,
    params: Mapping[str, object] | None = None,
    auto_replan_ai: bool = True,
    sync: bool = False,
    trigger_source: str = "manual",
    start_ai_fn: Callable[..., dict[str, object]] | None = None,
    on_publish_snapshot: Callable[[], None] | None = None,
) -> dict[str, object]:
    """Start (synchronously or in a daemon thread) a Config Optimizer optimization run."""
    with ctx.state_lock:
        snap_state = get_planner_state(ctx)
        if snap_state is None:
            raise ApiRequestError("No game state snapshot available yet; open /state or /dashboard first.")
        uni_max = snapshot_universe_research_max_map(state_cache, snap_state)
        reserved_floors = get_reserved_floors(ctx)
        persisted_specs = get_planet_specializations(ctx)
        custom_names = names.get_custom_planet_names_locked()
        active_co = get_active_config_optimizer(ctx)
        active_co_trigger = ""
        if isinstance(active_co, Mapping):
            active_co_trigger = str(active_co.get("trigger_source") or "").strip()
            if not active_co_trigger:
                active_run_id = safe_api_int(active_co.get("run_id"), 0)
                for hist_row in list_config_optimizer_runs(ctx, limit=10):
                    row_run_id = safe_api_int(hist_row.get("run_id") or hist_row.get("id"), 0)
                    if active_run_id <= 0 or row_run_id == active_run_id:
                        active_co_trigger = str(hist_row.get("trigger_source") or "").strip()
                        break
        cfg = ctx.strategy_config
        eff_max_p = effective_max_planets(ctx, cfg=cfg)

    snap_state = enrich_co_payback_state(ctx, snap_state, cfg)

    base_params, merged_floors, previous_result = prepare_config_opt_params(
        active_co,
        persisted_specs,
        custom_names,
        reserved_floors,
        cfg,
        params,
        max_planets_cap=eff_max_p,
        active_co_trigger_source=active_co_trigger,
        trigger_source=trigger_source,
    )
    job_id, seq, started_ts, initial_or_busy = claim_planner_job(
        ctx,
        kind="config_optimizer",
        command="config_optimizer_run",
        sync=sync,
        trigger_source=trigger_source,
        auto_replan_ai=auto_replan_ai,
    )
    if job_id is None:
        return initial_or_busy

    outcome: dict[str, object] = {}

    def _worker() -> None:
        _run_config_opt_worker(
            ctx,
            job_id=job_id,
            started_ts=started_ts,
            snap_state=snap_state,
            uni_max=uni_max,
            base_params=base_params,
            merged_floors=merged_floors,
            custom_names=custom_names,
            previous_result=previous_result,
            trigger_source=trigger_source,
            auto_replan_ai=auto_replan_ai,
            sync=sync,
            start_ai_fn=start_ai_fn,
            on_publish_snapshot=on_publish_snapshot,
            outcome=outcome,
        )

    return dispatch_planner_job(
        ctx,
        kind="config_optimizer",
        command="config_optimizer_run",
        sync=sync,
        job_id=job_id,
        started_ts=started_ts,
        thread_name=f"si-config-opt-{seq}",
        initial_or_busy=initial_or_busy,
        worker_fn=_worker,
        outcome=outcome,
        redact_fn=redact_api_payload,
        on_publish_snapshot=on_publish_snapshot,
    )
