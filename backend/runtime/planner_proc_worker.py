"""Out-of-process worker entrypoint for long-running Config Optimizer and AI-Planner jobs."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
import json
import os
import resource
import signal
import sys
import threading
from typing import TextIO

from backend.core.coercion import sanitize_json_tree
from backend.core.env import PLANNER_PROC_DB_DSN_ENV, pop_env, scrub_configured_webhook
from backend.core.redaction import redact_sensitive
from backend.planner.parallel import (
    PlannerPoolAbortedError,
    abort_active_planner_pools,
    ensure_single_thread_blas_env,
    install_pdeathsig,
    reset_planner_pool_abort,
    signal_planner_pool_abort,
)

# Keep module-level imports free of `sqlalchemy` / `backend.db` / `backend.runtime`:
# `multiprocessing.forkserver` re-imports `__main__` as `__mp_main__` in every Tier-B
# worker process, so top-level DB/ORM imports would run N times per planner job.
_BASE_CHILD_RUNTIME_ERRORS: tuple[type[BaseException], ...] = (
    OSError,
    RuntimeError,
    ValueError,
    TypeError,
    KeyError,
    IndexError,
    LookupError,
    AttributeError,
    ArithmeticError,
    UnicodeError,
    AssertionError,
    RecursionError,
    MemoryError,
    ImportError,
    json.JSONDecodeError,
)


def apply_child_memory_limit(max_mem_mb: int) -> None:
    """Clamp RLIMIT_AS in the worker subprocess to bound peak address-space footprint."""
    if max_mem_mb <= 0:
        return
    limit_bytes = int(max_mem_mb) * 1024 * 1024
    soft, hard = resource.getrlimit(resource.RLIMIT_AS)
    cap = limit_bytes if hard == resource.RLIM_INFINITY else min(limit_bytes, hard)
    new_soft = cap if soft == resource.RLIM_INFINITY else min(soft, cap)
    new_hard = cap if hard == resource.RLIM_INFINITY else min(hard, cap)
    resource.setrlimit(resource.RLIMIT_AS, (new_soft, new_hard))


def _redact_error(exc: BaseException) -> str:
    from backend.db.dsn import redact_db_url

    raw = str(redact_sensitive(str(exc))) or type(exc).__name__
    return redact_db_url(scrub_configured_webhook(raw))[:500]


def _watch_cancel_fd(cancel_fd: int, cancel_event: threading.Event) -> None:
    try:
        os.read(cancel_fd, 64)
        cancel_event.set()
        abort_active_planner_pools()
    except OSError:
        cancel_event.set()
        abort_active_planner_pools()
    finally:
        try:
            os.close(cancel_fd)
        except OSError:
            pass


def _make_emitter(res_stream: TextIO, write_lock: threading.Lock) -> Callable[[Mapping[str, object]], None]:
    def _emit(payload: Mapping[str, object]) -> None:
        clean = sanitize_json_tree(payload)
        line = json.dumps(clean, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
        with write_lock:
            res_stream.write(line + "\n")
            res_stream.flush()

    return _emit


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="SpaceInvasion planner subprocess worker.")
    parser.add_argument("--result-fd", type=int, required=True)
    parser.add_argument("--cancel-fd", type=int, required=True)
    parser.add_argument("--max-mem-mb", type=int, default=0)
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Sequence[str] | None = None) -> int:
    """Execute one Config Optimizer or AI-Planner child request and write NDJSON events."""
    args = _parse_args(argv)
    ensure_single_thread_blas_env()
    install_pdeathsig(signal.SIGKILL)
    reset_planner_pool_abort()
    db_dsn = pop_env(PLANNER_PROC_DB_DSN_ENV, "").strip()
    cancel_event = threading.Event()
    write_lock = threading.Lock()

    def _on_sigterm(_signum: int, _frame: object) -> None:
        cancel_event.set()
        signal_planner_pool_abort()

    signal.signal(signal.SIGTERM, _on_sigterm)
    res_stream = os.fdopen(args.result_fd, "w", encoding="utf-8", buffering=1)
    emit = _make_emitter(res_stream, write_lock)
    cancel_thread = threading.Thread(
        target=_watch_cancel_fd,
        args=(args.cancel_fd, cancel_event),
        name="si-planner-proc-cancel",
        daemon=True,
    )
    cancel_thread.start()
    try:
        from sqlalchemy.exc import SQLAlchemyError

        from backend.runtime._planner_proc_jobs import ChildCancelledError, run_ai_job, run_co_job

        child_errors: tuple[type[BaseException], ...] = (*_BASE_CHILD_RUNTIME_ERRORS, SQLAlchemyError)
        try:
            apply_child_memory_limit(int(args.max_mem_mb))
            raw = sys.stdin.buffer.read().decode("utf-8")
            req_obj = json.loads(raw)
            if not isinstance(req_obj, Mapping):
                raise ValueError("Planner worker request must be a JSON object.")
            kind = str(req_obj.get("kind") or "")
            if kind == "config_optimizer":
                done = run_co_job(req_obj, cancel_event, emit, db_dsn=db_dsn)
            elif kind == "ai_planner":
                done = run_ai_job(req_obj, cancel_event, emit, db_dsn=db_dsn)
            else:
                raise ValueError(f"Unsupported planner worker job kind: {kind!r}")
            emit(done)
            return 0
        except (ChildCancelledError, PlannerPoolAbortedError) as exc:
            try:
                emit({"type": "cancelled", "error": _redact_error(exc)})
            except OSError:
                pass
            return 0
        except child_errors as exc:
            try:
                emit({"type": "error", "error": _redact_error(exc)})
            except OSError:
                pass
            return 1
    finally:
        abort_active_planner_pools()
        try:
            res_stream.close()
        except OSError:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
