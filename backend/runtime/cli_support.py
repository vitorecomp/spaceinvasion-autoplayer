"""CLI virtualenv bootstrap, child-process termination, and redacted text formatting helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import os
from pathlib import Path
import subprocess
import sys
import time

from backend.core.coercion import fmt_compact_int, safe_key
from backend.core.env import get_env
from backend.core.redaction import redact_sensitive

_SAFE_TEXT_EXCS = (
    OSError,
    ValueError,
    TypeError,
    AttributeError,
    LookupError,
    RuntimeError,
    OverflowError,
    UnicodeError,
    ArithmeticError,
)


def maybe_reexec_venv(repo_root: Path, *, skip: bool | None = None) -> None:
    """Re-exec the current CLI script with `<repo_root>/.venv/bin/python3` when needed."""
    resolved_skip = (get_env("SPACEINVASION_NO_REEXEC") == "1") if skip is None else skip
    if resolved_skip or sys.prefix != sys.base_prefix:
        return
    venv_python = repo_root / ".venv" / "bin" / "python3"
    if venv_python.exists() and os.path.abspath(sys.executable) != os.path.abspath(venv_python):
        os.execv(str(venv_python), [str(venv_python), *sys.argv])


TERMINATE_GRACE_SECONDS: float = 5.0
API_RELOAD_GRACE_SECONDS: float = 105.0


def resolve_api_reload_grace_seconds(default: float = API_RELOAD_GRACE_SECONDS) -> float:
    """Resolve bounded reloader shutdown grace for `game_api` (allowing one <=80s browser action to finish)."""
    raw = get_env("SPACEINVASION_RELOAD_GRACE_SECONDS", "").strip()
    if not raw:
        return max(1.0, min(300.0, float(default)))
    try:
        parsed = float(raw)
    except ValueError:
        return max(1.0, min(300.0, float(default)))
    return max(1.0, min(300.0, parsed))


def terminate_child_with_status(
    proc: subprocess.Popen[bytes] | subprocess.Popen[str],
    *,
    grace_seconds: float | None = None,
) -> tuple[bool, float]:
    """Terminate a child process gracefully, escalating to SIGKILL on timeout.

    Returns `(killed_by_sigkill, elapsed_seconds)`.
    """
    t0 = time.monotonic()
    if proc.poll() is not None:
        return False, 0.0
    raw_grace = TERMINATE_GRACE_SECONDS if grace_seconds is None else grace_seconds
    grace = max(0.05, float(raw_grace))
    killed = False
    try:
        proc.terminate()
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        killed = True
        proc.kill()
        try:
            proc.wait(timeout=min(5.0, max(0.5, grace)))
        except (subprocess.TimeoutExpired, OSError):
            pass
    except OSError:
        if proc.poll() is None:
            try:
                proc.wait(timeout=0.5)
            except (subprocess.TimeoutExpired, OSError):
                pass
    return killed, max(0.0, time.monotonic() - t0)


def terminate_child(
    proc: subprocess.Popen[bytes] | subprocess.Popen[str],
    *,
    grace_seconds: float | None = None,
) -> None:
    """Terminate a child process gracefully, escalating to SIGKILL on timeout."""
    terminate_child_with_status(proc, grace_seconds=grace_seconds)


def _format_exc_text(
    exc: BaseException,
    default: str,
    *,
    depth: int,
    seen: set[int],
    budget: list[int],
    redact_fn: Callable[[object], object],
) -> str:
    str_fn = getattr(type(exc), "__str__", BaseException.__str__)
    if str_fn not in (BaseException.__str__, KeyError.__str__):
        try:
            return str(exc)
        except _SAFE_TEXT_EXCS:
            pass
    args = getattr(exc, "args", ())
    if not isinstance(args, (tuple, list)) or not args:
        return "" if str_fn is BaseException.__str__ else type(exc).__name__
    vid = id(exc)
    if vid in seen or depth >= 16 or budget[0] <= 0:
        return f"<{type(exc).__name__}>"
    budget[0] -= 1
    seen.add(vid)
    try:
        if len(args) == 1:
            a0 = args[0]
            if isinstance(a0, str):
                return repr(a0) if isinstance(exc, KeyError) else a0
            return safe_cli_str(
                a0,
                f"<{type(a0).__name__}>",
                max_len=None,
                redact_fn=redact_fn,
                _depth=depth + 1,
                _seen=seen,
                _budget=budget,
            )
        parts: list[str] = []
        for a in args[:8]:
            if budget[0] <= 0:
                parts.append("...")
                break
            if isinstance(a, str):
                parts.append(repr(a))
            else:
                parts.append(
                    safe_cli_str(
                        a,
                        f"<{type(a).__name__}>",
                        max_len=None,
                        redact_fn=redact_fn,
                        _depth=depth + 1,
                        _seen=seen,
                        _budget=budget,
                    )
                )
        if len(args) > 8:
            parts.append(f"...+{len(args) - 8}")
        return "(" + ", ".join(parts) + ")"
    finally:
        seen.discard(vid)


def safe_cli_str(
    val: object,
    default: str = "",
    *,
    max_len: int | None = None,
    root_cap: int | None = None,
    redact_fn: Callable[[object], object] | None = None,
    _depth: int = 0,
    _seen: set[int] | None = None,
    _budget: list[int] | None = None,
) -> str:
    """Format an arbitrary value or nested exception safely with redaction and cycle guards."""
    if val is None:
        return default
    if isinstance(val, os.PathLike):
        try:
            val = os.fspath(val)
        except _SAFE_TEXT_EXCS:
            return default
        if val is None or isinstance(val, os.PathLike):
            return default
    redacter = redact_fn if redact_fn is not None else redact_sensitive
    if isinstance(val, str):
        txt = val
    elif isinstance(val, (bytes, bytearray)):
        txt = bytes(val).decode("utf-8", errors="replace")
    elif isinstance(val, int) and not isinstance(val, bool):
        txt = fmt_compact_int(val) if abs(val).bit_length() >= 12_000 else str(val)
    elif isinstance(val, BaseException):
        txt = _format_exc_text(
            val,
            default,
            depth=_depth,
            seen=_seen if _seen is not None else set(),
            budget=_budget if _budget is not None else [256],
            redact_fn=redacter,
        )
    elif isinstance(val, Mapping):
        try:
            masked_val = redacter(val)
            txt = safe_key(masked_val)
        except _SAFE_TEXT_EXCS:
            return default
    else:
        try:
            txt = safe_key(val)
        except _SAFE_TEXT_EXCS:
            return default
    txt = str(redacter(txt))
    if max_len is not None and max_len >= 0 and len(txt) > max_len:
        return txt[:max_len]
    if root_cap is not None and _depth == 0 and len(txt) > root_cap:
        return txt[:root_cap]
    return txt
