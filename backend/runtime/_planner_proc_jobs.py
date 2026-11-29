"""Child-side Config Optimizer and AI-Planner execution and PostgreSQL persistence helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import importlib
import inspect
import os
import threading
import time

from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.config import strategy_config_from_dict
from backend.core.model import GameState, game_state_from_dict
from backend.db.store import DatabaseStore


class ChildCancelledError(RuntimeError):
    """Raised in the worker subprocess when the parent closes the cancel pipe."""


def check_cancel(cancel_event: threading.Event) -> None:
    """Abort worker execution when the parent signals shutdown/cancellation."""
    if cancel_event.is_set():
        raise ChildCancelledError("Planner child job cancelled.")


def _as_dict(raw: object) -> dict[str, object] | None:
    if not isinstance(raw, Mapping):
        return None
    return {str(k): v for k, v in raw.items()}


def _norm_int_map(raw: object) -> dict[str, int]:
    if not isinstance(raw, Mapping):
        return {}
    return {str(k): coerce_int(v, 0) for k, v in raw.items()}


def _norm_str_map(raw: object) -> dict[str, str]:
    if not isinstance(raw, Mapping):
        return {}
    return {str(k): str(v) for k, v in raw.items()}


def _norm_floors(raw: object) -> dict[str, dict[str, int]]:
    if not isinstance(raw, Mapping):
        return {}
    return {
        str(k): {str(bk): coerce_int(bv, 0) for bk, bv in v.items() if isinstance(bv, int) and not isinstance(bv, bool)}
        for k, v in raw.items()
        if isinstance(v, Mapping)
    }


def _supports_kwarg(fn: object, name: str) -> bool:
    if not callable(fn):
        return False
    try:
        params = inspect.signature(fn).parameters
    except (ValueError, TypeError):
        return False
    return name in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def _import_co_runner() -> Callable[..., dict[str, object]]:
    # Pre-importing heuristics avoids the cold circular import between ai -> _solar_ai -> heuristics.
    importlib.import_module("backend.planner.heuristics")
    from backend.planner import config_optimizer as co_mod

    return co_mod.run_config_optimizer


def _import_ai_runners() -> tuple[
    Callable[..., dict[str, object]],
    Callable[..., dict[str, object]],
    Callable[..., dict[str, object]],
]:
    co_run = _import_co_runner()
    from backend.planner import ai as ai_mod

    return co_run, ai_mod.compute_attack_telemetry, ai_mod.run_ai_planner


def _persist_co_to_pg(
    db_dsn: str,
    result: Mapping[str, object],
    *,
    params: Mapping[str, object],
    reserved_floors: Mapping[str, Mapping[str, int]],
    trigger_source: str,
    elapsed_ms: float,
) -> int:
    store = DatabaseStore.from_dsn(db_dsn, pool_size=1, max_overflow=1, pool_pre_ping=False)
    try:
        with store.repositories() as repos:
            return int(
                repos.planner_runs.record_config_optimizer_run(
                    result,
                    params=params,
                    reserved_floors=reserved_floors,
                    trigger_source=trigger_source,
                    elapsed_ms=elapsed_ms,
                    set_active=True,
                )
            )
    finally:
        store.close()


def _persist_ai_to_pg(
    db_dsn: str,
    result: Mapping[str, object],
    *,
    config_run_id: int | None,
    params: Mapping[str, object],
    trigger_source: str,
    elapsed_ms: float,
    bootstrap_res: Mapping[str, object] | None = None,
    bootstrap_params: Mapping[str, object] | None = None,
    reserved_floors: Mapping[str, Mapping[str, int]] | None = None,
    bootstrap_elapsed_ms: float = 0.0,
) -> tuple[int, int | None]:
    store = DatabaseStore.from_dsn(db_dsn, pool_size=1, max_overflow=1, pool_pre_ping=False)
    try:
        with store.repositories() as repos:
            eff_co_run_id = config_run_id
            if bootstrap_res is not None:
                eff_co_run_id = int(
                    repos.planner_runs.record_config_optimizer_run(
                        bootstrap_res,
                        params=bootstrap_params,
                        reserved_floors=reserved_floors,
                        trigger_source="auto_for_ai_planner",
                        elapsed_ms=bootstrap_elapsed_ms,
                        set_active=True,
                    )
                )
            run_id = int(
                repos.planner_runs.record_ai_planner_run(
                    result,
                    config_run_id=eff_co_run_id,
                    params=params,
                    trigger_source=trigger_source,
                    elapsed_ms=elapsed_ms,
                    set_active=True,
                )
            )
            return run_id, eff_co_run_id
    finally:
        store.close()


def run_co_job(
    req: Mapping[str, object],
    cancel_event: threading.Event,
    emit: Callable[[Mapping[str, object]], None],
    *,
    db_dsn: str = "",
) -> dict[str, object]:
    """Run one Config Optimizer request in the child process and persist/emit result."""
    run_fn = _import_co_runner()
    state = game_state_from_dict(_as_dict(req.get("state")) or {})
    uni_max = _norm_int_map(req.get("uni_max"))
    base_params = _as_dict(req.get("params")) or {}
    floors = _norm_floors(req.get("reserved_floors"))
    custom_names = _norm_str_map(req.get("custom_names"))
    prev = _as_dict(req.get("previous_result"))
    trigger_source = str(req.get("trigger_source") or "manual")
    db_dsn = str(db_dsn or "").strip()

    def _progress(phase: str, pct: float) -> None:
        check_cancel(cancel_event)
        emit({"type": "progress", "phase": str(phase), "pct": float(pct)})

    t0 = time.monotonic()
    check_cancel(cancel_event)
    res = run_fn(
        state,
        universe_research_max=uni_max,
        params=base_params,
        planet_names=custom_names,
        previous_result=prev,
        progress_cb=_progress,
    )
    check_cancel(cancel_event)
    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
    if db_dsn:
        run_id = _persist_co_to_pg(
            db_dsn,
            res,
            params=base_params,
            reserved_floors=floors,
            trigger_source=trigger_source,
            elapsed_ms=elapsed_ms,
        )
        return {"type": "done", "run_id": run_id, "elapsed_ms": elapsed_ms, "child_pid": os.getpid()}
    return {"type": "done", "run_id": 0, "elapsed_ms": elapsed_ms, "result": res, "child_pid": os.getpid()}


def _compute_child_telemetry(
    compute_fn: Callable[..., dict[str, object]],
    display_state: GameState,
    req: Mapping[str, object],
) -> Mapping[str, object]:
    raw_raids = req.get("raid_rows")
    raid_rows = [dict(r) for r in raw_raids if isinstance(r, Mapping)] if isinstance(raw_raids, Sequence) else []
    raw_msgs = req.get("message_rows")
    message_rows = [dict(m) for m in raw_msgs if isinstance(m, Mapping)] if isinstance(raw_msgs, Sequence) else []
    realized_loot = _as_dict(req.get("realized_loot"))
    if realized_loot is not None:
        raw_hl = _as_dict(realized_loot.get("hourly_loot"))
        hl_map = {str(k): coerce_finite_float(v, 0.0) for k, v in raw_hl.items()} if raw_hl is not None else None
        raw_rh = _as_dict(realized_loot.get("raid_hourly_loot"))
        rh_map = {str(k): coerce_finite_float(v, 0.0) for k, v in raw_rh.items()} if raw_rh is not None else None
        raw_ch = _as_dict(realized_loot.get("recycle_hourly_loot"))
        ch_map = {str(k): coerce_finite_float(v, 0.0) for k, v in raw_ch.items()} if raw_ch is not None else None
        raw_hb = realized_loot.get("history_buckets")
        hb_list = [dict(b) for b in raw_hb if isinstance(b, Mapping)] if isinstance(raw_hb, Sequence) else None
        extra_kw: dict[str, object] = {}
        if _supports_kwarg(compute_fn, "realized_raid_hourly_loot"):
            extra_kw["realized_raid_hourly_loot"] = rh_map
            extra_kw["realized_recycle_hourly_loot"] = ch_map
            extra_kw["realized_history_buckets"] = hb_list
            extra_kw["realized_window_hours"] = coerce_finite_float(realized_loot.get("window_hours"), 24.0)
        return dict(
            compute_fn(
                raid_rows,
                message_rows,
                state=display_state,
                realized_hourly_loot=hl_map,
                realized_missions_per_hour=coerce_finite_float(realized_loot.get("missions_per_hour"), 0.0),
                **extra_kw,
            )
        )
    return dict(compute_fn(raid_rows, message_rows, state=display_state))


def run_ai_job(
    req: Mapping[str, object],
    cancel_event: threading.Event,
    emit: Callable[[Mapping[str, object]], None],
    *,
    db_dsn: str = "",
) -> dict[str, object]:
    """Run one AI-Planner request (with optional CO bootstrap) in the child process."""
    co_run_fn, telemetry_fn, ai_run_fn = _import_ai_runners()
    display_state = game_state_from_dict(_as_dict(req.get("state")) or {})
    uni_max = _norm_int_map(req.get("uni_max"))
    floors = _norm_floors(req.get("reserved_floors"))
    cfg = strategy_config_from_dict(req.get("cfg"))
    base_params = _as_dict(req.get("base_params")) or {}
    persisted_params = _as_dict(req.get("persisted_params")) or {}
    trigger_source = str(req.get("trigger_source") or "manual")
    db_dsn = str(db_dsn or "").strip()

    eff_target = _as_dict(req.get("target_config"))
    raw_co_id = req.get("config_run_id")
    eff_co_run_id = coerce_int(raw_co_id, 0) or None if raw_co_id is not None else None
    bootstrap_params = _as_dict(req.get("bootstrap_co_params")) or {}
    bootstrap_res: dict[str, object] | None = None
    bootstrap_elapsed_ms = 0.0

    def _progress(phase: str, pct: float) -> None:
        check_cancel(cancel_event)
        emit({"type": "progress", "phase": str(phase), "pct": float(pct)})

    t0 = time.monotonic()
    check_cancel(cancel_event)
    if eff_target is None:
        emit({"type": "progress", "phase": "config_optimizer_bootstrap", "pct": 5.0})
        t_co = time.monotonic()
        bootstrap_res = dict(
            co_run_fn(
                display_state,
                universe_research_max=uni_max,
                params=bootstrap_params,
                progress_cb=lambda _p, _pct: check_cancel(cancel_event),
            )
        )
        bootstrap_elapsed_ms = round((time.monotonic() - t_co) * 1000.0, 2)
        eff_target = bootstrap_res
        check_cancel(cancel_event)

    emit({"type": "progress", "phase": "attack_telemetry", "pct": 10.0})
    telemetry = _compute_child_telemetry(telemetry_fn, display_state, req)
    check_cancel(cancel_event)

    ai_kw: dict[str, object] = {"attack_telemetry": telemetry, "params": base_params, "progress_cb": _progress}
    if _supports_kwarg(ai_run_fn, "starbase_config"):
        ai_kw["starbase_config"] = cfg
    res = ai_run_fn(display_state, eff_target, **ai_kw)
    check_cancel(cancel_event)
    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
    if db_dsn:
        run_id, eff_co_run_id = _persist_ai_to_pg(
            db_dsn,
            res,
            config_run_id=eff_co_run_id,
            params=persisted_params,
            trigger_source=trigger_source,
            elapsed_ms=elapsed_ms,
            bootstrap_res=bootstrap_res,
            bootstrap_params=bootstrap_params if bootstrap_res is not None else None,
            reserved_floors=floors if bootstrap_res is not None else None,
            bootstrap_elapsed_ms=bootstrap_elapsed_ms,
        )
        return {
            "type": "done",
            "run_id": run_id,
            "config_run_id": eff_co_run_id,
            "elapsed_ms": elapsed_ms,
            "child_pid": os.getpid(),
        }
    return {
        "type": "done",
        "run_id": 0,
        "config_run_id": eff_co_run_id,
        "elapsed_ms": elapsed_ms,
        "result": res,
        "bootstrap_co_result": bootstrap_res,
        "bootstrap_co_params": bootstrap_params if bootstrap_res is not None else None,
        "bootstrap_co_elapsed_ms": bootstrap_elapsed_ms,
        "child_pid": os.getpid(),
    }
