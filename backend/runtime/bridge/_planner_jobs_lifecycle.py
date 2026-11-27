"""Shared lifecycle, cancellation, and thread-shutdown helpers for background planner jobs."""

from __future__ import annotations

from collections.abc import Callable
import threading
import time

from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge._context import BridgeContext


class PlannerJobCancelledError(Exception):
    """Internal signal raised when a planner worker aborts after `bridge.close()`."""


def ensure_planner_not_closed(ctx: BridgeContext) -> None:
    """Raise `PlannerJobCancelledError` when bridge planner workers have been closed."""
    with ctx.planner_jobs_lock:
        if ctx.planner_closed:
            raise PlannerJobCancelledError("Planner bridge closed.")


def claim_planner_job(
    ctx: BridgeContext,
    *,
    kind: str,
    command: str,
    sync: bool,
    trigger_source: str,
    auto_replan_ai: bool,
) -> tuple[str | None, int, float, dict[str, object]]:
    """Claim a running planner job slot or return an `already_running`/`closed` envelope."""
    with ctx.planner_jobs_lock:
        current = ctx.config_opt_job if kind == "config_optimizer" else ctx.ai_planner_job
        if ctx.planner_closed:
            return None, 0, 0.0, {"ok": False, "command": command, "closed": True, "job": dict(current)}
        if not sync and current.get("status") == "running":
            return None, 0, 0.0, {"ok": True, "command": command, "already_running": True, "job": dict(current)}
        ctx.planner_job_seq += 1
        seq = ctx.planner_job_seq
        started_ts = time.time()
        job_id = f"{kind}-{seq}-{int(started_ts)}"
        new_job: dict[str, object] = {
            "job_id": job_id,
            "kind": kind,
            "status": "running",
            "phase": "starting",
            "progress": 0.0,
            "progress_pct": 0.0,
            "started_ts": started_ts,
            "finished_ts": None,
            "elapsed_ms": 0.0,
            "trigger_source": str(trigger_source or "manual"),
            "run_id": None,
            "error": None,
            "auto_replan_ai": bool(auto_replan_ai),
        }
        if kind == "config_optimizer":
            ctx.config_opt_job = new_job
        else:
            ctx.ai_planner_job = new_job
        return job_id, seq, started_ts, dict(new_job)


def update_job_progress(
    ctx: BridgeContext,
    *,
    kind: str,
    job_id: str,
    started_ts: float,
    phase: str,
    pct: float,
) -> None:
    """Update live phase and progress percentage, aborting cleanly if bridge was closed."""
    from backend.runtime.bridge._planner_jobs_state import normalize_progress_pct

    norm_p = normalize_progress_pct(pct)
    with ctx.planner_jobs_lock:
        if ctx.planner_closed:
            raise PlannerJobCancelledError("Planner bridge closed.")
        target = ctx.config_opt_job if kind == "config_optimizer" else ctx.ai_planner_job
        if target.get("job_id") == job_id:
            target["phase"] = str(phase or "running")
            target["progress"] = norm_p
            target["progress_pct"] = norm_p
            target["elapsed_ms"] = round(max(0.0, (time.time() - started_ts) * 1000.0), 1)


def finish_job_record(
    ctx: BridgeContext,
    *,
    kind: str,
    job_id: str,
    elapsed_ms: float,
    run_id: int | None = None,
    error: str | None = None,
) -> tuple[dict[str, object], bool]:
    """Mark a planner job completed or errored and return `(job_copy, planner_closed)`."""
    with ctx.planner_jobs_lock:
        target = ctx.config_opt_job if kind == "config_optimizer" else ctx.ai_planner_job
        if target.get("job_id") == job_id:
            if error is None:
                target.update(
                    {
                        "status": "completed",
                        "phase": "completed",
                        "progress": 100.0,
                        "progress_pct": 100.0,
                        "finished_ts": time.time(),
                        "elapsed_ms": elapsed_ms,
                        "run_id": run_id,
                        "error": None,
                    }
                )
            else:
                target.update(
                    {
                        "status": "error",
                        "phase": "error",
                        "finished_ts": time.time(),
                        "elapsed_ms": elapsed_ms,
                        "error": error,
                    }
                )
        return dict(target), ctx.planner_closed


def launch_tracked_planner_thread(
    ctx: BridgeContext,
    *,
    kind: str,
    job_id: str,
    started_ts: float,
    thread_name: str,
    worker_fn: Callable[[], None],
) -> tuple[bool, dict[str, object]]:
    """Atomically register and start a daemon planner thread unless already closed."""

    def _run_tracked() -> None:
        try:
            worker_fn()
        finally:
            with ctx.planner_jobs_lock:
                ctx.planner_threads.pop(job_id, None)

    with ctx.planner_jobs_lock:
        if ctx.planner_closed:
            target = ctx.config_opt_job if kind == "config_optimizer" else ctx.ai_planner_job
            if target.get("job_id") == job_id:
                target.update(
                    {
                        "status": "error",
                        "phase": "error",
                        "finished_ts": time.time(),
                        "elapsed_ms": round(max(0.0, (time.time() - started_ts) * 1000.0), 1),
                        "error": "Cancelled on bridge shutdown.",
                    }
                )
            return False, dict(target)
        thread = threading.Thread(target=_run_tracked, name=thread_name, daemon=True)
        ctx.planner_threads[job_id] = thread
        thread.start()
        return True, dict(ctx.config_opt_job if kind == "config_optimizer" else ctx.ai_planner_job)


def finish_planner_worker_cancelled(
    ctx: BridgeContext,
    *,
    kind: str,
    job_id: str,
    started_mono: float,
    outcome: dict[str, object],
    exc: PlannerJobCancelledError,
) -> None:
    """Record clean bridge-shutdown cancellation without persisting or publishing."""
    elapsed_ms = round((time.monotonic() - started_mono) * 1000.0, 2)
    final_job, _ = finish_job_record(
        ctx, kind=kind, job_id=job_id, elapsed_ms=elapsed_ms, error="Cancelled on bridge shutdown."
    )
    outcome["job"] = final_job
    outcome["exc"] = exc


def finish_planner_worker_error(
    ctx: BridgeContext,
    *,
    kind: str,
    job_id: str,
    started_mono: float,
    exc: BaseException,
    handoff_base: str | None,
    record_failure_fn: Callable[..., int],
    redact_fn: Callable[[object], object],
    on_publish_snapshot: Callable[[], None] | None,
    outcome: dict[str, object],
) -> None:
    """Record a planner worker failure unless the bridge has already closed."""
    elapsed_ms = round((time.monotonic() - started_mono) * 1000.0, 2)
    err_msg = str(redact_fn(exc))
    with ctx.planner_jobs_lock:
        closing = ctx.planner_closed
    if not closing and handoff_base is not None:
        record_failure_fn(ctx, trigger_source=handoff_base, error=err_msg)
    final_job, closed_now = finish_job_record(ctx, kind=kind, job_id=job_id, elapsed_ms=elapsed_ms, error=err_msg)
    outcome["job"] = final_job
    outcome["exc"] = exc
    if on_publish_snapshot is not None and not closed_now:
        on_publish_snapshot()


def dispatch_planner_job(
    ctx: BridgeContext,
    *,
    kind: str,
    command: str,
    sync: bool,
    job_id: str,
    started_ts: float,
    thread_name: str,
    initial_or_busy: dict[str, object],
    worker_fn: Callable[[], None],
    outcome: dict[str, object],
    redact_fn: Callable[[object], object],
    on_publish_snapshot: Callable[[], None] | None = None,
) -> dict[str, object]:
    """Run a claimed planner job inline (`sync=True`) or on a tracked background daemon thread."""
    if on_publish_snapshot is not None:
        on_publish_snapshot()
    if sync:
        worker_fn()
        exc_obj = outcome.get("exc")
        if isinstance(exc_obj, ApiRequestError):
            raise exc_obj
        if isinstance(exc_obj, Exception):
            label = "Config Optimizer" if kind == "config_optimizer" else "AI-Planner"
            raise ApiRequestError(f"{label} failed: {redact_fn(exc_obj)}") from exc_obj
        resp: dict[str, object] = {
            "ok": True,
            "command": command,
            "job": outcome["job"],
            "run_id": outcome.get("run_id"),
            "result": outcome.get("result"),
        }
        if "ai_planner_job" in outcome:
            resp["ai_planner_job"] = outcome["ai_planner_job"]
        return resp
    started, live_job = launch_tracked_planner_thread(
        ctx,
        kind=kind,
        job_id=job_id,
        started_ts=started_ts,
        thread_name=thread_name,
        worker_fn=worker_fn,
    )
    if not started:
        return {"ok": False, "command": command, "closed": True, "job": live_job}
    return {"ok": True, "command": command, "job": initial_or_busy}


def register_planner_proc_cancel(ctx: BridgeContext, job_id: str, cancel_fn: Callable[[], None]) -> bool:
    """Register a child-process cancel hook under `planner_jobs_lock`, returning False if closed."""
    with ctx.planner_jobs_lock:
        if ctx.planner_closed:
            return False
        ctx.planner_proc_cancels[job_id] = cancel_fn
        return True


def unregister_planner_proc_cancel(ctx: BridgeContext, job_id: str) -> None:
    """Remove a child-process cancel hook once the subprocess exits."""
    with ctx.planner_jobs_lock:
        ctx.planner_proc_cancels.pop(job_id, None)


def close_planner_workers(ctx: BridgeContext, *, join_timeout_s: float = 10.0) -> None:
    """Signal planner workers and spawned child processes to abort and join before DB close."""
    cur = threading.current_thread()
    deadline = time.monotonic() + max(0.0, float(join_timeout_s))
    while True:
        with ctx.planner_jobs_lock:
            ctx.planner_closed = True
            cancels = list(ctx.planner_proc_cancels.values())
            active = [t for t in ctx.planner_threads.values() if t is not cur and t.is_alive()]
        for cancel_fn in cancels:
            try:
                cancel_fn()
            except OSError:
                pass
        if not active:
            return
        rem = deadline - time.monotonic()
        if rem <= 0.0:
            return
        active[0].join(timeout=rem)


__all__ = [
    "PlannerJobCancelledError",
    "claim_planner_job",
    "close_planner_workers",
    "dispatch_planner_job",
    "ensure_planner_not_closed",
    "finish_job_record",
    "finish_planner_worker_cancelled",
    "finish_planner_worker_error",
    "launch_tracked_planner_thread",
    "register_planner_proc_cancel",
    "unregister_planner_proc_cancel",
    "update_job_progress",
]
