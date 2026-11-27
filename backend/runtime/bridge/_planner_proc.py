"""Subprocess request serialization and Config Optimizer / AI-Planner orchestration wrappers."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
import time

from backend.core.coercion import coerce_int
from backend.core.config import StrategyConfig
from backend.core.model import GameState, game_state_to_dict
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._planner_jobs_lifecycle import PlannerJobCancelledError
from backend.runtime.bridge._planner_jobs_persist import (
    persist_ai_planner_result,
    persist_config_optimizer_result,
)
from backend.runtime.bridge._planner_proc_ipc import (
    resolve_planner_db_dsn,
    run_planner_job_in_subprocess,
)


def build_co_child_request(
    ctx: BridgeContext,
    *,
    snap_state: GameState,
    uni_max: Mapping[str, int],
    base_params: Mapping[str, object],
    merged_floors: Mapping[str, Mapping[str, int]],
    custom_names: Mapping[str, str],
    previous_result: Mapping[str, object] | None,
    trigger_source: str,
) -> dict[str, object]:
    """Serialize Config Optimizer inputs into a pure JSON child payload."""
    return {
        "kind": "config_optimizer",
        "db_dsn": resolve_planner_db_dsn(ctx),
        "state": game_state_to_dict(snap_state),
        "uni_max": {str(k): int(v) for k, v in uni_max.items()},
        "params": dict(base_params),
        "reserved_floors": {str(k): dict(v) for k, v in merged_floors.items()},
        "custom_names": {str(k): str(v) for k, v in custom_names.items()},
        "previous_result": dict(previous_result) if isinstance(previous_result, Mapping) else None,
        "trigger_source": str(trigger_source or "manual"),
    }


def build_ai_child_request(
    ctx: BridgeContext,
    *,
    display_state: GameState,
    target_config: Mapping[str, object] | None,
    config_run_id: int | None,
    bootstrap_co_params: Mapping[str, object] | None,
    uni_max: Mapping[str, int],
    reserved_floors: Mapping[str, Mapping[str, int]],
    cfg: StrategyConfig,
    base_params: Mapping[str, object],
    persisted_params: Mapping[str, object],
    raid_rows: Sequence[Mapping[str, object]],
    message_rows: Sequence[Mapping[str, object]],
    realized_loot: Mapping[str, object] | None,
    trigger_source: str,
) -> dict[str, object]:
    """Serialize AI-Planner inputs into a pure JSON child payload."""
    return {
        "kind": "ai_planner",
        "db_dsn": resolve_planner_db_dsn(ctx),
        "state": game_state_to_dict(display_state),
        "target_config": dict(target_config) if isinstance(target_config, Mapping) else None,
        "config_run_id": int(config_run_id) if config_run_id is not None else None,
        "bootstrap_co_params": dict(bootstrap_co_params) if isinstance(bootstrap_co_params, Mapping) else None,
        "uni_max": {str(k): int(v) for k, v in uni_max.items()},
        "reserved_floors": {str(k): dict(v) for k, v in reserved_floors.items()},
        "cfg": asdict(cfg),
        "base_params": dict(base_params),
        "persisted_params": dict(persisted_params),
        "raid_rows": [dict(r) for r in raid_rows],
        "message_rows": [dict(m) for m in message_rows],
        "realized_loot": dict(realized_loot) if isinstance(realized_loot, Mapping) else None,
        "trigger_source": str(trigger_source or "manual"),
    }


def _finalize_pg_cache(ctx: BridgeContext) -> None:
    with ctx.state_lock:
        if ctx.planner_closed:
            raise PlannerJobCancelledError("Planner worker closed before cache invalidation.")
        ctx.invalidate_dashboard_cache()


def run_co_in_subprocess(
    ctx: BridgeContext,
    *,
    job_id: str,
    snap_state: GameState,
    uni_max: Mapping[str, int],
    base_params: Mapping[str, object],
    merged_floors: Mapping[str, Mapping[str, int]],
    custom_names: Mapping[str, str],
    previous_result: Mapping[str, object] | None,
    trigger_source: str,
    started_mono: float,
    progress_cb: Callable[[str, float], None] | None,
) -> tuple[int, Mapping[str, object] | None, float]:
    """Run Config Optimizer in a spawned subprocess and persist or refresh caches."""
    req = build_co_child_request(
        ctx,
        snap_state=snap_state,
        uni_max=uni_max,
        base_params=base_params,
        merged_floors=merged_floors,
        custom_names=custom_names,
        previous_result=previous_result,
        trigger_source=trigger_source,
    )
    done = run_planner_job_in_subprocess(
        ctx, kind="config_optimizer", job_id=job_id, request=req, progress_cb=progress_cb
    )
    raw_elapsed = done.get("elapsed_ms")
    elapsed_ms = (
        float(raw_elapsed)
        if isinstance(raw_elapsed, (int, float))
        else round((time.monotonic() - started_mono) * 1000.0, 2)
    )
    raw_res = done.get("result")
    if isinstance(raw_res, Mapping):
        run_id = persist_config_optimizer_result(
            ctx,
            raw_res,
            params=base_params,
            reserved_floors=merged_floors,
            trigger_source=str(trigger_source or "manual"),
            elapsed_ms=elapsed_ms,
            on_publish_snapshot=None,
        )
        return run_id, dict(raw_res), elapsed_ms
    _finalize_pg_cache(ctx)
    return coerce_int(done.get("run_id"), 0), None, elapsed_ms


def run_ai_in_subprocess(
    ctx: BridgeContext,
    *,
    job_id: str,
    display_state: GameState,
    target_config: Mapping[str, object] | None,
    config_run_id: int | None,
    bootstrap_co_params: Mapping[str, object] | None,
    uni_max: Mapping[str, int],
    reserved_floors: Mapping[str, Mapping[str, int]],
    cfg: StrategyConfig,
    base_params: Mapping[str, object],
    persisted_params: Mapping[str, object],
    raid_rows: Sequence[Mapping[str, object]],
    message_rows: Sequence[Mapping[str, object]],
    realized_loot: Mapping[str, object] | None,
    trigger_source: str,
    started_mono: float,
    progress_cb: Callable[[str, float], None] | None,
) -> tuple[int, Mapping[str, object] | None, float]:
    """Run AI-Planner (plus optional CO bootstrap) in a spawned subprocess."""
    req = build_ai_child_request(
        ctx,
        display_state=display_state,
        target_config=target_config,
        config_run_id=config_run_id,
        bootstrap_co_params=bootstrap_co_params,
        uni_max=uni_max,
        reserved_floors=reserved_floors,
        cfg=cfg,
        base_params=base_params,
        persisted_params=persisted_params,
        raid_rows=raid_rows,
        message_rows=message_rows,
        realized_loot=realized_loot,
        trigger_source=trigger_source,
    )
    done = run_planner_job_in_subprocess(ctx, kind="ai_planner", job_id=job_id, request=req, progress_cb=progress_cb)
    raw_elapsed = done.get("elapsed_ms")
    elapsed_ms = (
        float(raw_elapsed)
        if isinstance(raw_elapsed, (int, float))
        else round((time.monotonic() - started_mono) * 1000.0, 2)
    )
    raw_res = done.get("result")
    if isinstance(raw_res, Mapping):
        eff_co_run_id = config_run_id
        raw_boot = done.get("bootstrap_co_result")
        if isinstance(raw_boot, Mapping):
            raw_bp = done.get("bootstrap_co_params")
            eff_bp = raw_bp if isinstance(raw_bp, Mapping) else (bootstrap_co_params or {})
            raw_be = done.get("bootstrap_co_elapsed_ms")
            boot_elapsed = float(raw_be) if isinstance(raw_be, (int, float)) else 0.0
            eff_co_run_id = persist_config_optimizer_result(
                ctx,
                raw_boot,
                params=eff_bp,
                reserved_floors=reserved_floors,
                trigger_source="auto_for_ai_planner",
                elapsed_ms=boot_elapsed,
            )
        run_id = persist_ai_planner_result(
            ctx,
            raw_res,
            config_run_id=eff_co_run_id,
            params=persisted_params,
            trigger_source=str(trigger_source or "manual"),
            elapsed_ms=elapsed_ms,
            on_publish_snapshot=None,
        )
        return run_id, dict(raw_res), elapsed_ms
    _finalize_pg_cache(ctx)
    return coerce_int(done.get("run_id"), 0), None, elapsed_ms
