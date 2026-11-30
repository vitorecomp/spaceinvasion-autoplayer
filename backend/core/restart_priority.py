"""Pure scheduled browser-restart admission hold and P0/recall/docked-save exemption helpers."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
import contextlib
import contextvars
from typing import Protocol, runtime_checkable

from backend.core.coercion import coerce_int
from backend.core.hostile_fast import is_p0_escape_action, is_urgent_hostile_escape_command
from backend.core.model import GameState
from backend.core.standing_save import is_standing_save_action, is_standing_save_reason

BROWSER_RESTART_HOLD_MAX_SECONDS: float = 120.0
BROWSER_RESTART_HOLD_COOLDOWN_SECONDS: float = 180.0
RESTART_HOLD_ERROR_PREFIX: str = "Scheduled browser restart priority hold active"
_LOOP_SCHEDULED_READY_HOLD: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_LOOP_SCHEDULED_READY_HOLD", default=False
)


def is_scheduled_ready_loop_hold_active() -> bool:
    """Return True inside an active `run_commander_loop` tick where `scheduled_ready` was observed."""
    return bool(_LOOP_SCHEDULED_READY_HOLD.get())


@contextlib.contextmanager
def scheduled_ready_hold_scope(
    browser_restart: Mapping[str, object] | None,
    *,
    run_loop: bool,
    effective_live: bool,
) -> Iterator[None]:
    """Treat `scheduled_ready` as an in-batch hold inside `run_commander_loop` ticks."""
    active = bool(
        run_loop and effective_live and isinstance(browser_restart, Mapping) and browser_restart.get("scheduled_ready")
    )
    if not active:
        yield
        return
    token = _LOOP_SCHEDULED_READY_HOLD.set(True)
    try:
        yield
    finally:
        _LOOP_SCHEDULED_READY_HOLD.reset(token)


@runtime_checkable
class _ActionSurface(Protocol):
    @property
    def kind(self) -> str: ...

    @property
    def planet_id(self) -> int: ...

    @property
    def reason(self) -> str: ...

    @property
    def executable_now(self) -> bool: ...


@runtime_checkable
class _EscapeParamsSurface(Protocol):
    @property
    def planet_id(self) -> object: ...

    @property
    def reason(self) -> object: ...


def normalize_restart_eval_mode(reason: object, *, for_command: bool = False) -> str:
    """Normalize restart readiness caller mode into `'scheduled'`, `'manual'`, or `'status'`."""
    raw = str(reason or "").strip().lower()
    if raw == "scheduled":
        return "scheduled"
    if for_command or raw == "manual" or raw.startswith("manual:"):
        return "manual"
    return "status"


def is_scheduled_gap_eligible(
    *,
    scheduled_due: bool,
    paused: bool,
    captcha_blocked: bool,
    login_blocked: bool,
    universe_mismatch_blocked: bool,
    gate_probation_active: bool,
    boot_probation_active: bool,
    c2_combat_clear: bool,
    c4_cooldown_clear: bool,
    merchant_final: bool,
    mq_cnt: int,
    standing_save_deferring: bool,
    quiet_blocked_now: bool,
) -> bool:
    """Return True when scheduled restart is due and every non-browser-work safety gate is clear."""
    return bool(
        scheduled_due
        and (not paused)
        and (not captcha_blocked)
        and (not login_blocked)
        and (not universe_mismatch_blocked)
        and (not gate_probation_active)
        and (not boot_probation_active)
        and c2_combat_clear
        and c4_cooldown_clear
        and (not merchant_final)
        and mq_cnt == 0
        and (not standing_save_deferring)
        and (not quiet_blocked_now)
    )


def planet_has_docked_starbase_for_save(
    state: GameState | None,
    planet_id: int | None = None,
    *,
    min_docked: int = 1,
) -> bool:
    """Return True when the target (or active/any) planet holds at least `min_docked` docked `s16`."""
    if state is None or not state.planets:
        return False
    req = max(1, coerce_int(min_docked, 1))
    eff_pid = planet_id if (planet_id is not None and planet_id > 0) else state.active_planet_id
    if eff_pid is not None and eff_pid > 0:
        for planet in state.planets:
            if int(planet.planet_id) == int(eff_pid):
                return max(0, coerce_int((planet.ships or {}).get("s16", 0), 0)) >= req
        return False
    return any(max(0, coerce_int((p.ships or {}).get("s16", 0), 0)) >= req for p in state.planets)


def _extract_action_kind_pid_exec(action: object) -> tuple[str, int | None, bool]:
    if isinstance(action, Mapping):
        kind = str(action.get("kind") or "").strip().upper()
        raw_pid = action.get("planet_id")
        pid = coerce_int(raw_pid, 0) if raw_pid is not None else 0
        return kind, (pid if pid > 0 else None), bool(action.get("executable_now", False))
    if isinstance(action, _ActionSurface):
        kind = str(action.kind or "").strip().upper()
        pid = coerce_int(action.planet_id, 0)
        return kind, (pid if pid > 0 else None), bool(action.executable_now)
    return "", None, False


def is_restart_hold_exempt_action(
    action: object,
    state: GameState | None = None,
    *,
    starbase_save_min_docked: int = 1,
) -> bool:
    """Return True for P0 escape, recall (`RECALL_FLEET`), and docked standing starbase saves."""
    if action is None:
        return False
    if is_p0_escape_action(action):
        return True
    kind, pid, exec_now = _extract_action_kind_pid_exec(action)
    if kind == "RECALL_FLEET":
        return True
    if is_standing_save_action(action) and exec_now:
        if state is None:
            return True
        return planet_has_docked_starbase_for_save(state, pid, min_docked=starbase_save_min_docked)
    return False


def _extract_escape_pid_and_reason(parsed_params: object) -> tuple[int | None, str]:
    raw_pid: object = None
    raw_reason: object = None
    if isinstance(parsed_params, Mapping):
        raw_pid = parsed_params.get("planet_id")
        raw_reason = parsed_params.get("reason")
    elif isinstance(parsed_params, _EscapeParamsSurface):
        raw_pid = parsed_params.planet_id
        raw_reason = parsed_params.reason
    pid = coerce_int(raw_pid, 0) if raw_pid is not None else 0
    return (pid if pid > 0 else None), str(raw_reason or "").strip()


def is_restart_hold_exempt_command(
    cmd_name: str,
    parsed_params: object = None,
    state: GameState | None = None,
    *,
    starbase_save_min_docked: int = 1,
) -> bool:
    """Return True when an API command is exempt from a scheduled-restart admission hold."""
    cmd = str(cmd_name or "").strip().lower()
    if cmd == "recall_fleet":
        return True
    if cmd != "escape_flight":
        return False
    pid, reason = _extract_escape_pid_and_reason(parsed_params)
    if is_standing_save_reason(reason):
        return planet_has_docked_starbase_for_save(state, pid, min_docked=starbase_save_min_docked)
    if is_urgent_hostile_escape_command(state, pid, reason=reason):
        return True
    low = reason.lower()
    return "[p0]" in low and "tutorial" not in low


def is_restart_hold_error_message(message: object) -> bool:
    """Return True when an error/API string represents a scheduled-restart priority hold rejection."""
    txt = str(message or "").lower()
    return (
        RESTART_HOLD_ERROR_PREFIX.lower() in txt
        or "browser_restart_hold" in txt
        or "scheduled browser restart priority hold" in txt
    )


__all__ = [
    "BROWSER_RESTART_HOLD_COOLDOWN_SECONDS",
    "BROWSER_RESTART_HOLD_MAX_SECONDS",
    "RESTART_HOLD_ERROR_PREFIX",
    "is_restart_hold_error_message",
    "is_restart_hold_exempt_action",
    "is_restart_hold_exempt_command",
    "is_scheduled_gap_eligible",
    "is_scheduled_ready_loop_hold_active",
    "normalize_restart_eval_mode",
    "planet_has_docked_starbase_for_save",
    "scheduled_ready_hold_scope",
]
