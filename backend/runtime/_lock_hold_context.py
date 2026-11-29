"""Shared ContextVar scope and priority classifier for `ctx.lock` hold telemetry."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar

from backend.core.hostile_fast import is_urgent_hostile_escape_command
from backend.core.model import GameState
from backend.core.page_purpose import current_command_kind
from backend.core.standing_save import is_standing_save_reason
from backend.runtime._lock_timing import current_browser_cmd_timing

_LOCK_HOLD_CONTEXT: ContextVar[tuple[str, str] | None] = ContextVar("si_browser_lock_hold_ctx", default=None)


def normalize_lock_command(command: str | None) -> str:
    """Normalize a command name for `lock_hold_stats` keys."""
    clean = str(command or "").strip()[:120]
    return clean or "unknown"


def normalize_lock_priority(priority: str | None) -> str:
    """Normalize command priority labels (`P0`..`P3` or `normal`)."""
    clean = str(priority or "normal").strip()[:32]
    if not clean:
        return "normal"
    if clean.upper() in ("P0", "P1", "P2", "P3"):
        return clean.upper()
    return clean.lower()


def resolve_current_lock_meta(*, fallback_command: str | None = None) -> tuple[str, str]:
    """Resolve `(command, priority)` for a pending or active `ctx.lock` acquisition."""
    bound = _LOCK_HOLD_CONTEXT.get()
    cmd = bound[0] if bound is not None else ""
    prio = bound[1] if bound is not None else ""
    if not cmd:
        if (rec := current_browser_cmd_timing()) is not None and rec.cmd:
            cmd = rec.cmd
    if not cmd:
        cmd = current_command_kind()
    if not cmd and fallback_command:
        cmd = fallback_command
    return normalize_lock_command(cmd), normalize_lock_priority(prio or "normal")


@contextmanager
def browser_lock_context(command: str, *, priority: str = "normal") -> Iterator[None]:
    """Bind `(command, priority)` in thread-local context before acquiring `ctx.lock`."""
    tok = _LOCK_HOLD_CONTEXT.set((normalize_lock_command(command), normalize_lock_priority(priority)))
    try:
        yield
    finally:
        _LOCK_HOLD_CONTEXT.reset(tok)


def resolve_command_lock_priority(state: object, cmd: str, payload: object) -> str:
    """Classify HTTP `/command` priority before acquiring `ctx.lock` (e.g. urgent `escape_flight` -> `P0`)."""
    cmd_norm = str(cmd or "").strip().lower()
    if cmd_norm != "escape_flight" or not isinstance(payload, Mapping):
        return "normal"
    if bool(payload.get("dry_run", False)):
        return "normal"
    if payload.get("pack_cargo") is False:
        return "P1"
    raw_rsn = payload.get("reason")
    rsn = str(raw_rsn or "").strip() if isinstance(raw_rsn, str) else ""
    if is_standing_save_reason(rsn) or "tutorial" in rsn.lower():
        return "P1"
    raw_pid = payload.get("planet_id")
    pid = int(raw_pid) if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) else None
    gs = state if isinstance(state, GameState) else None
    if is_urgent_hostile_escape_command(gs, pid, reason=rsn):
        return "P0"
    rsn_l = rsn.lower()
    if "[p0" in rsn_l or rsn_l.startswith("p0 ") or "hostile" in rsn_l or "under attack" in rsn_l:
        return "P0"
    return "P1"


__all__ = [
    "browser_lock_context",
    "normalize_lock_command",
    "normalize_lock_priority",
    "resolve_command_lock_priority",
    "resolve_current_lock_meta",
]
