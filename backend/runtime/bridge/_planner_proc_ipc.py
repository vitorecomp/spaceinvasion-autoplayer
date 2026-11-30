"""Multiplexed pipe supervisor and bounded subprocess launcher for planner jobs."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import json
import os
import selectors
import subprocess
import sys
import tempfile
import threading
import time
from typing import BinaryIO

from backend.core.coercion import coerce_int
from backend.core.env import PLANNER_PROC_DB_DSN_ENV, get_env, get_process_env, scrub_configured_webhook
from backend.db.dsn import redact_db_url
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._db_gateway import RuntimeDatabaseGateway
from backend.runtime.bridge._helpers import REPO_ROOT_DIR, redact_api_payload, sanitize_finite_json
from backend.runtime.bridge._planner_jobs_lifecycle import (
    PlannerJobCancelledError,
    ensure_planner_not_closed,
    register_planner_proc_cancel,
    unregister_planner_proc_cancel,
)
from backend.runtime.cli_support import terminate_child

DEFAULT_PLANNER_CHILD_MEM_MB = 1536
_CANCEL_COOPERATIVE_GRACE_S = 0.6
_CANCEL_TERMINATE_GRACE_S = 0.5
_MAX_STDERR_TAIL_BYTES = 2048
_SINGLE_THREAD_BLAS_ENV: tuple[tuple[str, str], ...] = (
    ("OMP_NUM_THREADS", "1"),
    ("OPENBLAS_NUM_THREADS", "1"),
    ("MKL_NUM_THREADS", "1"),
    ("VECLIB_MAXIMUM_THREADS", "1"),
    ("NUMEXPR_NUM_THREADS", "1"),
    ("MALLOC_ARENA_MAX", "2"),
    ("PYTHONUNBUFFERED", "1"),
)


def resolve_planner_child_mem_mb() -> int:
    """Resolve child RLIMIT_AS memory cap in MiB from env or default."""
    raw = get_env("SPACEINVASION_PLANNER_MAX_MEM_MB", "").strip()
    if not raw:
        return DEFAULT_PLANNER_CHILD_MEM_MB
    parsed = coerce_int(raw, DEFAULT_PLANNER_CHILD_MEM_MB)
    return max(0, parsed)


def build_planner_child_env(db_dsn: str = "") -> dict[str, str]:
    """Build single-thread BLAS / bounded-arena subprocess environment."""
    env = get_process_env()
    for key, value in _SINGLE_THREAD_BLAS_ENV:
        env[key] = value
    repo_root = str(REPO_ROOT_DIR)
    existing_pp = env.get("PYTHONPATH", "").strip()
    if not existing_pp:
        env["PYTHONPATH"] = repo_root
    elif repo_root not in existing_pp.split(os.pathsep):
        env["PYTHONPATH"] = f"{repo_root}{os.pathsep}{existing_pp}"
    eff_dsn = str(db_dsn or "").strip()
    if eff_dsn:
        env[PLANNER_PROC_DB_DSN_ENV] = eff_dsn
    else:
        env.pop(PLANNER_PROC_DB_DSN_ENV, None)
    return env


def resolve_planner_db_dsn(ctx: BridgeContext) -> str:
    """Return PostgreSQL DSN for direct child persistence, or '' if non-PG / memory mode."""
    if isinstance(ctx.db, RuntimeDatabaseGateway):
        dsn = str(ctx.db.postgres_url or "").strip()
        if dsn:
            return dsn
    return ""


def _close_fd(fd: int | None) -> None:
    if fd is None:
        return
    try:
        os.close(fd)
    except OSError:
        pass


def _write_request_temp_file(request: Mapping[str, object]) -> BinaryIO:
    req_file = tempfile.TemporaryFile(mode="w+b")
    try:
        raw = json.dumps(sanitize_finite_json(request), ensure_ascii=True, allow_nan=False).encode("utf-8")
        req_file.write(raw)
        req_file.flush()
        req_file.seek(0)
        return req_file
    except (OSError, ValueError, TypeError):
        req_file.close()
        raise


def _sanitize_error_text(raw: str) -> str:
    cleaned = redact_db_url(scrub_configured_webhook(str(redact_api_payload(raw))))
    return cleaned.strip()[:500]


def _format_crash_message(kind: str, returncode: int, stderr_tail: bytearray) -> str:
    tail_text = _sanitize_error_text(stderr_tail.decode("utf-8", errors="replace"))
    last_line = next((ln.strip() for ln in reversed(tail_text.splitlines()) if ln.strip()), "")
    if returncode < 0:
        base = f"Planner subprocess ({kind}) killed by signal {-returncode}"
    elif returncode == 0:
        base = f"Planner subprocess ({kind}) exited without returning a result"
    else:
        base = f"Planner subprocess ({kind}) crashed (exit code {returncode})"
    return f"{base}: {last_line}" if last_line else base


def _handle_result_line(
    line_bytes: bytes,
    *,
    progress_cb: Callable[[str, float], None] | None,
    state: dict[str, object],
) -> None:
    text = line_bytes.decode("utf-8", errors="replace").strip()
    if not text:
        return
    event = json.loads(text)
    if not isinstance(event, Mapping):
        return
    ev_type = str(event.get("type") or "")
    if ev_type == "progress":
        if progress_cb is not None:
            pct = float(event.get("pct") or 0.0) if isinstance(event.get("pct"), (int, float)) else 0.0
            progress_cb(str(event.get("phase") or "running"), pct)
    elif ev_type == "done":
        state["done"] = dict(event)
    elif ev_type == "cancelled":
        state["cancelled"] = str(event.get("error") or "Planner job cancelled.")
    elif ev_type == "error":
        state["error"] = str(event.get("error") or "Planner worker failed.")


def _drain_fd_chunks(fd: int) -> list[bytes]:
    chunks: list[bytes] = []
    while True:
        try:
            data = os.read(fd, 65536)
        except BlockingIOError:
            break
        chunks.append(data)
        if not data or len(data) < 65536:
            break
    return chunks


def _consume_pipe_events(
    ctx: BridgeContext,
    *,
    res_r: int,
    stderr_fd: int | None,
    wake_r: int,
    cancel_proc_fn: Callable[[], None],
    cancel_state: dict[str, object],
    progress_cb: Callable[[str, float], None] | None,
    state: dict[str, object],
    stderr_tail: bytearray,
) -> None:
    sel = selectors.DefaultSelector()
    open_io_tags: set[str] = {"res"}
    res_buf = bytearray()
    try:
        os.set_blocking(res_r, False)
        sel.register(res_r, selectors.EVENT_READ, data="res")
        if stderr_fd is not None:
            os.set_blocking(stderr_fd, False)
            sel.register(stderr_fd, selectors.EVENT_READ, data="err")
            open_io_tags.add("err")
        os.set_blocking(wake_r, False)
        sel.register(wake_r, selectors.EVENT_READ, data="wake")

        while open_io_tags:
            timeout = 0.5
            if ctx.planner_closed:
                cancel_proc_fn()
                deadline = (
                    float(cancel_state["deadline"]) if isinstance(cancel_state["deadline"], (int, float)) else 0.0
                )
                rem = deadline - time.monotonic()
                if rem <= 0.0:
                    break
                timeout = min(timeout, rem)
            for key, _ in sel.select(timeout=timeout):
                tag = str(key.data)
                fd = int(key.fd)
                for chunk in _drain_fd_chunks(fd):
                    if tag == "res":
                        if not chunk:
                            if res_buf:
                                _handle_result_line(bytes(res_buf), progress_cb=progress_cb, state=state)
                                res_buf.clear()
                            sel.unregister(key.fileobj)
                            open_io_tags.discard("res")
                            break
                        res_buf.extend(chunk)
                        while b"\n" in res_buf:
                            nl = res_buf.index(b"\n")
                            line = bytes(res_buf[:nl])
                            del res_buf[: nl + 1]
                            _handle_result_line(line, progress_cb=progress_cb, state=state)
                    elif tag == "err":
                        if not chunk:
                            sel.unregister(key.fileobj)
                            open_io_tags.discard("err")
                            break
                        stderr_tail.extend(chunk)
                        if len(stderr_tail) > _MAX_STDERR_TAIL_BYTES:
                            del stderr_tail[: len(stderr_tail) - _MAX_STDERR_TAIL_BYTES]
                    elif tag == "wake" and not chunk:
                        sel.unregister(key.fileobj)
                        break
    finally:
        sel.close()


def _finalize_proc_outcome(
    ctx: BridgeContext,
    *,
    kind: str,
    rc: int,
    state: Mapping[str, object],
    stderr_tail: bytearray,
) -> dict[str, object]:
    if "cancelled" in state or ctx.planner_closed:
        msg = state.get("cancelled")
        raise PlannerJobCancelledError(str(msg) if isinstance(msg, str) and msg else "Planner child cancelled.")
    if "error" in state:
        raise RuntimeError(_sanitize_error_text(str(state["error"])))
    done = state.get("done")
    if rc != 0 or not isinstance(done, Mapping):
        raise RuntimeError(_format_crash_message(kind, rc, stderr_tail))
    return dict(done)


def _cleanup_proc_resources(
    ctx: BridgeContext,
    *,
    job_id: str,
    cancel_proc_fn: Callable[[], None],
    fd_box: dict[str, int | None],
    req_file: BinaryIO,
    proc: subprocess.Popen[bytes] | None,
) -> int:
    unregister_planner_proc_cancel(ctx, job_id)
    cancel_proc_fn()
    for key in ("res_r", "res_w", "cancel_r", "wake_r"):
        _close_fd(fd_box.pop(key, None))
    try:
        req_file.close()
    except OSError:
        pass
    if proc is None:
        return -1
    if proc.stderr is not None:
        try:
            proc.stderr.close()
        except OSError:
            pass
    if proc.poll() is None:
        if ctx.planner_closed:
            terminate_child(proc, grace_seconds=_CANCEL_TERMINATE_GRACE_S)
        else:
            terminate_child(proc)
    return proc.wait()


def run_planner_job_in_subprocess(
    ctx: BridgeContext,
    *,
    kind: str,
    job_id: str,
    request: Mapping[str, object],
    progress_cb: Callable[[str, float], None] | None = None,
) -> dict[str, object]:
    """Execute one Config Optimizer or AI-Planner request in a bounded child process."""
    ensure_planner_not_closed(ctx)
    req_file = _write_request_temp_file(request)
    res_r, res_w = os.pipe()
    cancel_r, cancel_w = os.pipe()
    wake_r, wake_w = os.pipe()
    fd_box: dict[str, int | None] = {
        "res_r": res_r,
        "res_w": res_w,
        "cancel_r": cancel_r,
        "cancel_w": cancel_w,
        "wake_r": wake_r,
        "wake_w": wake_w,
    }
    cancel_lock = threading.Lock()
    cancel_state: dict[str, object] = {"closed": False, "deadline": 0.0}

    def _cancel_proc() -> None:
        with cancel_lock:
            if not bool(cancel_state["closed"]):
                cancel_state["closed"] = True
                cancel_state["deadline"] = time.monotonic() + _CANCEL_COOPERATIVE_GRACE_S
            for key in ("cancel_w", "wake_w"):
                fd = fd_box.pop(key, None)
                if fd is not None:
                    _close_fd(fd)

    proc: subprocess.Popen[bytes] | None = None
    stderr_tail = bytearray()
    state: dict[str, object] = {}
    rc = -1
    try:
        cmd = [
            sys.executable,
            "-m",
            "backend.runtime.planner_proc_worker",
            "--result-fd",
            str(res_w),
            "--cancel-fd",
            str(cancel_r),
            "--max-mem-mb",
            str(resolve_planner_child_mem_mb()),
        ]
        proc = subprocess.Popen(
            cmd,
            stdin=req_file,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            cwd=str(REPO_ROOT_DIR),
            env=build_planner_child_env(db_dsn=resolve_planner_db_dsn(ctx)),
            pass_fds=(res_w, cancel_r),
        )
        req_file.close()
        _close_fd(fd_box.pop("res_w", None))
        _close_fd(fd_box.pop("cancel_r", None))
        if not register_planner_proc_cancel(ctx, job_id, _cancel_proc):
            raise PlannerJobCancelledError("Planner worker closed before subprocess startup completed.")

        stderr_fd = proc.stderr.fileno() if proc.stderr is not None else None
        _consume_pipe_events(
            ctx,
            res_r=res_r,
            stderr_fd=stderr_fd,
            wake_r=wake_r,
            cancel_proc_fn=_cancel_proc,
            cancel_state=cancel_state,
            progress_cb=progress_cb,
            state=state,
            stderr_tail=stderr_tail,
        )
    finally:
        rc = _cleanup_proc_resources(
            ctx, job_id=job_id, cancel_proc_fn=_cancel_proc, fd_box=fd_box, req_file=req_file, proc=proc
        )

    return _finalize_proc_outcome(ctx, kind=kind, rc=rc, state=state, stderr_tail=stderr_tail)
