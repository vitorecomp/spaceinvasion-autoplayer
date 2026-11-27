"""Handler for `config_optimizer_activate_run`: safe dry-run-by-default rollback to a stored CO run."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import time

from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import (
    bounded_api_str,
    parse_command_int,
    safe_api_int,
    sanitize_json_dict,
)
from backend.runtime.bridge._planner_jobs_state import (
    get_active_config_optimizer,
    get_planner_state,
)
from backend.runtime.bridge.planet_names import PlanetNameService


def _pinned_planet_keys(params: object) -> list[str]:
    if not isinstance(params, Mapping):
        return []
    raw_pins = params.get("manual_planet_configs")
    if not isinstance(raw_pins, Mapping):
        return []
    return sorted(str(k) for k in raw_pins if str(k).strip())


def _specializations_map(params: object) -> dict[str, str]:
    if not isinstance(params, Mapping):
        return {}
    raw_specs = params.get("planet_specializations")
    if not isinstance(raw_specs, Mapping):
        return {}
    return {str(k): str(v) for k, v in raw_specs.items() if str(k).strip() and str(v).strip() and str(v) != "auto"}


def _normalize_floors_map(raw_floors: object) -> dict[str, dict[str, int]]:
    if not isinstance(raw_floors, Mapping):
        return {}
    return {
        str(pk): {str(bk): max(0, safe_api_int(lv, 0)) for bk, lv in bm.items()}
        for pk, bm in raw_floors.items()
        if isinstance(bm, Mapping)
    }


def _lookup_stored_co_run(ctx: BridgeContext, run_id: int) -> dict[str, object] | None:
    if ctx.db is not None:
        rec = ctx.db.get_config_optimizer_run(run_id)
        return dict(rec) if isinstance(rec, Mapping) else None
    for row in ctx.config_opt_runs_mem:
        if safe_api_int(row.get("run_id", row.get("id")), 0) == run_id:
            return dict(row)
    return None


def _extract_summary(result: object) -> dict[str, object]:
    if not isinstance(result, Mapping):
        return {}
    raw_sum = result.get("summary")
    return dict(raw_sum) if isinstance(raw_sum, Mapping) else {}


def _parse_activate_args(payload: Mapping[str, object]) -> tuple[int, bool, bool, bool, str]:
    run_id_opt = parse_command_int("run_id", payload.get("run_id"), min_val=1, max_val=2**63 - 1)
    if run_id_opt is None:
        raise ApiRequestError("'config_optimizer_activate_run' requires positive integer 'run_id'.")
    dry_run_raw = payload.get("dry_run", True)
    if not isinstance(dry_run_raw, bool):
        raise ApiRequestError("'config_optimizer_activate_run' field 'dry_run' must be a boolean.")
    auto_replan_raw = payload.get("auto_replan_ai", True)
    if not isinstance(auto_replan_raw, bool):
        raise ApiRequestError("'config_optimizer_activate_run' field 'auto_replan_ai' must be a boolean.")
    sync_raw = payload.get("sync", False)
    if not isinstance(sync_raw, bool):
        raise ApiRequestError("'config_optimizer_activate_run' field 'sync' must be a boolean.")
    trig = bounded_api_str(payload.get("trigger_source") or "manual_rollback", default="manual_rollback")[:64]
    return int(run_id_opt), dry_run_raw, auto_replan_raw, sync_raw, trig


def _apply_activation_locked(
    ctx: BridgeContext,
    names: PlanetNameService,
    *,
    run_id: int,
    prev_run_out: int | None,
    target_run: Mapping[str, object],
    pins_before: list[str],
    pins_after: list[str],
    specs_after: dict[str, str],
    floors_after: dict[str, dict[str, int]],
    auto_replan: bool,
    trig: str,
) -> tuple[bool, dict[str, object] | None]:
    now_ts = round(time.time(), 3)
    if ctx.db is not None:
        if ctx.db.activate_config_optimizer_run(run_id, ts=now_ts) is None:
            raise ApiRequestError(f"Config Optimizer run #{run_id} not found.")
    else:
        raw_params, raw_res = target_run.get("params"), target_run.get("result")
        raw_el = target_run.get("elapsed_ms")
        ctx.active_config_opt_mem = {
            "run_id": run_id,
            "updated_ts": now_ts,
            "trigger_source": str(target_run.get("trigger_source") or "manual"),
            "elapsed_ms": float(raw_el) if isinstance(raw_el, (int, float)) else 0.0,
            "params": dict(raw_params) if isinstance(raw_params, Mapping) else {},
            "reserved_floors": floors_after,
            "result": dict(raw_res) if isinstance(raw_res, Mapping) else {},
        }
        ctx.reserved_floors_mem = {pk: dict(bm) for pk, bm in floors_after.items()}
    ctx.planet_specializations_mem = dict(specs_after)
    ctx.co_yearly_proj_cache.clear()
    ctx.invalidate_dashboard_cache()

    event_recorded = False
    if ctx.db is not None:
        prev_label = f"#{prev_run_out}" if prev_run_out is not None else "none"
        event_recorded = bool(
            ctx.db.record_runtime_event(
                "config_optimizer_activate_run",
                source=trig,
                message=f"Activated Config Optimizer run #{run_id} (previous {prev_label}).",
                details={
                    "run_id": run_id,
                    "previous_run_id": prev_run_out,
                    "pinned_planets_before": pins_before,
                    "pinned_planets_after": pins_after,
                    "auto_replan_ai": auto_replan,
                    "trigger_source": trig,
                },
                ts=now_ts,
            )
        )
    snap_state = get_planner_state(ctx)
    custom_names_after = names.get_custom_planet_names_locked()
    overlaid_active = names.overlay_custom_names_on_config_optimizer(
        get_active_config_optimizer(ctx), snap_state, custom_names_after
    )
    return event_recorded, overlaid_active


def handle_config_optimizer_activate_run(
    ctx: BridgeContext,
    names: PlanetNameService,
    payload: Mapping[str, object],
    *,
    start_ai_fn: Callable[..., dict[str, object]] | None = None,
    on_publish_snapshot: Callable[[], None] | None = None,
) -> dict[str, object]:
    """Preview (`dry_run=True` default) or activate an existing stored Config Optimizer run."""
    run_id, dry_run, auto_replan, sync, trig = _parse_activate_args(payload)
    with ctx.state_lock:
        target_run = _lookup_stored_co_run(ctx, run_id)
        if target_run is None:
            raise ApiRequestError(f"Config Optimizer run #{run_id} not found.")
        prev_active = get_active_config_optimizer(ctx)
        prev_run_id = safe_api_int(prev_active.get("run_id"), 0) if isinstance(prev_active, Mapping) else 0
        prev_run_out: int | None = prev_run_id if prev_run_id > 0 else None
        pins_before = _pinned_planet_keys(prev_active.get("params") if isinstance(prev_active, Mapping) else None)
        target_params = target_run.get("params")
        pins_after = _pinned_planet_keys(target_params)
        specs_after = _specializations_map(target_params)
        floors_after = _normalize_floors_map(target_run.get("reserved_floors"))
        target_summary = _extract_summary(target_run.get("result"))
        if dry_run:
            return sanitize_json_dict(
                {
                    "ok": True,
                    "command": "config_optimizer_activate_run",
                    "dry_run": True,
                    "activated": False,
                    "run_id": run_id,
                    "previous_run_id": prev_run_out,
                    "pinned_planets_before": pins_before,
                    "pinned_planets_after": pins_after,
                    "specializations_after": specs_after,
                    "reserved_floors_after": floors_after,
                    "target_summary": target_summary,
                    "would_replan_ai": auto_replan,
                }
            )
        event_recorded, overlaid_active = _apply_activation_locked(
            ctx,
            names,
            run_id=run_id,
            prev_run_out=prev_run_out,
            target_run=target_run,
            pins_before=pins_before,
            pins_after=pins_after,
            specs_after=specs_after,
            floors_after=floors_after,
            auto_replan=auto_replan,
            trig=trig,
        )

    if on_publish_snapshot is not None:
        on_publish_snapshot()
    ai_job_out: dict[str, object] | None = None
    if auto_replan and start_ai_fn is not None:
        ai_resp = start_ai_fn(
            params=None,
            sync=sync,
            refresh=False,
            auto_run_config_if_missing=False,
            trigger_source=f"co_activate_run:{run_id}",
        )
        if isinstance(ai_resp, Mapping):
            ai_job_out = dict(ai_resp)

    return sanitize_json_dict(
        {
            "ok": True,
            "command": "config_optimizer_activate_run",
            "dry_run": False,
            "activated": True,
            "run_id": run_id,
            "previous_run_id": prev_run_out,
            "active": overlaid_active,
            "pinned_planets_before": pins_before,
            "pinned_planets_after": pins_after,
            "specializations_after": specs_after,
            "reserved_floors_after": floors_after,
            "target_summary": target_summary,
            "runtime_event_recorded": event_recorded,
            "ai_planner_job": ai_job_out,
        }
    )


__all__ = ["handle_config_optimizer_activate_run"]
