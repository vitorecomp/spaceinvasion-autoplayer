"""Bounded night-window standing-save flush-hold gating and runtime precondition reconciliation."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import replace
import re
import time

from backend.core._standing_save_night import effective_night_save_windows
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.config import StrategyConfig
from backend.core.gate_probation import (
    DEFAULT_BOOT_PROBATION_MINUTES,
    DEFAULT_GATE_PROBATION_MINUTES,
    GateProbationStatus,
    compute_gate_probation_status,
    has_probation_hold_marker,
    is_action_allowed_during_gate_probation,
)
from backend.core.model import GameState, PlannedAction
from backend.core.quiet_hours import is_in_night_save_window
from backend.core.standing_save import is_standing_save_action, planet_has_active_hostile_attack

NIGHT_FLUSH_HOLD_PREFIX: str = "[Hold: Flush "
NIGHT_FLUSH_MAX_WAIT_ROUNDS_AFTER_SEEN: int = 1
_NIGHT_FLUSH_TAG_RE = re.compile(r"\s*\[Hold:\s*Flush\s+\d+x\s+s16\s+before\s+night\s+save\]")


def format_night_flush_hold_tag(qty: int) -> str:
    """Format the standing-save hold marker for an executable pre-window `s16` order."""
    return f"[Hold: Flush {max(1, int(qty))}x s16 before night save]"


def strip_night_flush_hold_tag(reason: object) -> tuple[str, bool]:
    """Strip any night flush hold marker from `reason` and report whether one was removed."""
    txt = str(reason or "")
    cleaned, count = _NIGHT_FLUSH_TAG_RE.subn("", txt)
    return cleaned.strip(), count > 0


def is_night_flush_starbase_action_runnable(act: PlannedAction) -> bool:
    """Return True iff `act` is an unblocked, payable `BUILD_SHIP` `s16` order that can execute now."""
    if str(getattr(act, "kind", "") or "").strip().upper() != "BUILD_SHIP":
        return False
    if coerce_int(getattr(act, "target_id", 0), 0) != 16:
        return False
    if not bool(getattr(act, "executable_now", False)):
        return False
    missing = getattr(act, "missing", None)
    if missing is not None and not missing.is_zero():
        return False
    reason = str(getattr(act, "reason", "") or "")
    if "[hold:" in reason.lower() or has_probation_hold_marker(reason):
        return False
    return True


def _resolve_flush_now_ts(state: GameState, now_ts: float | None) -> float:
    if now_ts is not None:
        return float(now_ts)
    st_ts = getattr(state, "timestamp", None)
    return float(st_ts) if st_ts is not None else time.time()


def _release_standing_save_flush_hold(act: PlannedAction) -> PlannedAction:
    cleaned_reason, had_flush = strip_night_flush_hold_tag(act.reason)
    if not had_flush:
        return act
    still_held = "[hold:" in cleaned_reason.lower() or has_probation_hold_marker(cleaned_reason)
    return replace(act, executable_now=(not still_held), reason=cleaned_reason)


def reconcile_night_standing_save_flush_holds(
    state: GameState,
    actions: Sequence[PlannedAction],
    cfg: StrategyConfig,
    *,
    extra_plan: Sequence[PlannedAction] = (),
    now_ts: float | None = None,
    paused: bool = False,
    page_budget_blocked: bool = False,
    home_observation_stale: bool = False,
    probation_status: GateProbationStatus | None = None,
    wait_rounds_by_pid: dict[int, int] | None = None,
    attempted_pids: set[int] | None = None,
    advance_wait_round: bool = False,
    max_extra_rounds: int = NIGHT_FLUSH_MAX_WAIT_ROUNDS_AFTER_SEEN,
) -> list[PlannedAction]:
    """Hold night standing save only behind a currently runnable `s16` flush within 1 round after first seen."""
    eff_now = _resolve_flush_now_ts(state, now_ts)
    windows = effective_night_save_windows(str(getattr(cfg, "operator_quiet_hours_utc", "") or ""))
    in_night = (not home_observation_stale) and is_in_night_save_window(windows, now_ts=eff_now)
    runnable_qty_by_pid: dict[int, int] = {}
    if in_night:
        for act in (*extra_plan, *actions):
            if not is_night_flush_starbase_action_runnable(act):
                continue
            if probation_status is not None and not is_action_allowed_during_gate_probation(act, probation_status):
                continue
            if (pid := coerce_int(act.planet_id, 0)) > 0:
                runnable_qty_by_pid[pid] = runnable_qty_by_pid.get(pid, 0) + max(1, coerce_int(act.target_level, 1))

    if wait_rounds_by_pid is not None:
        for pid in list(wait_rounds_by_pid):
            if not in_night or paused or page_budget_blocked or pid not in runnable_qty_by_pid:
                wait_rounds_by_pid.pop(pid, None)
    if attempted_pids is not None:
        for pid in list(attempted_pids):
            if not in_night or paused or page_budget_blocked or pid not in runnable_qty_by_pid:
                attempted_pids.discard(pid)

    allowed_hold_qty_by_pid: dict[int, int] = {}
    if in_night and not paused and not page_budget_blocked:
        for pid, qty in runnable_qty_by_pid.items():
            if attempted_pids is not None and pid in attempted_pids:
                continue
            seen = wait_rounds_by_pid.get(pid, 0) if wait_rounds_by_pid is not None else 0
            if seen > max_extra_rounds:
                continue
            allowed_hold_qty_by_pid[pid] = qty
            if advance_wait_round and wait_rounds_by_pid is not None:
                wait_rounds_by_pid[pid] = seen + 1

    planets_by_pid = {coerce_int(p.planet_id, 0): p for p in (state.planets or ())}
    out = list(actions)
    for idx, act in enumerate(out):
        if act.kind != "ESCAPE_FLIGHT" or str(act.priority or "").upper() == "P0" or not is_standing_save_action(act):
            continue
        pid = coerce_int(act.planet_id, 0)
        qty = allowed_hold_qty_by_pid.get(pid, 0)
        planet = planets_by_pid.get(pid)
        if qty <= 0 or planet is None or planet_has_active_hostile_attack(state, planet, now_ts=eff_now):
            out[idx] = _release_standing_save_flush_hold(act)
            continue
        cleaned, had_flush = strip_night_flush_hold_tag(act.reason)
        if not act.executable_now and not had_flush:
            continue
        hold_tag = format_night_flush_hold_tag(qty)
        out[idx] = replace(act, executable_now=False, reason=f"{cleaned} {hold_tag}".strip())
    return out


def reconcile_tick_night_flush_holds(
    state: GameState,
    prob_actions: Sequence[PlannedAction],
    cfg: StrategyConfig,
    *,
    last_gate_cleared_ts: object,
    api_boot_ts: object,
    now_ts: float,
    paused: bool = False,
    page_budget_blocked: bool = False,
    home_observation_stale: bool = False,
    wait_rounds_by_pid: dict[int, int] | None = None,
    attempted_keys: Collection[tuple[object, ...]] | None = None,
    attempted_pids: Collection[int] | None = None,
    advance_wait_round: bool = True,
) -> list[PlannedAction]:
    """Reconcile standing-save flush holds after Commander tick probation filtering."""
    cleared = coerce_finite_float(last_gate_cleared_ts, 0.0)
    boot_ts = coerce_finite_float(api_boot_ts, 0.0)
    mins = coerce_int(
        getattr(cfg, "gate_probation_minutes", DEFAULT_GATE_PROBATION_MINUTES), DEFAULT_GATE_PROBATION_MINUTES
    )
    prob_status: GateProbationStatus | None = None
    if (cleared > 0.0 and mins > 0) or boot_ts > 0.0:
        prob_status = compute_gate_probation_status(
            cleared,
            mins,
            now_ts=now_ts,
            state=state,
            actions=prob_actions,
            api_boot_ts=boot_ts,
            boot_probation_minutes=DEFAULT_BOOT_PROBATION_MINUTES,
            full_boost=bool(getattr(cfg, "full_boost_enabled", False)),
        )
    eff_attempted_pids = {int(pid) for pid in (attempted_pids or ()) if int(pid) > 0}
    for k in attempted_keys or ():
        if len(k) >= 3 and str(k[0]) == "BUILD_SHIP" and coerce_int(k[2], 0) == 16 and (pid := coerce_int(k[1], 0)) > 0:
            eff_attempted_pids.add(pid)
    return reconcile_night_standing_save_flush_holds(
        state,
        prob_actions,
        cfg,
        now_ts=now_ts,
        paused=paused,
        page_budget_blocked=page_budget_blocked,
        home_observation_stale=home_observation_stale,
        probation_status=prob_status,
        wait_rounds_by_pid=wait_rounds_by_pid,
        attempted_pids=eff_attempted_pids,
        advance_wait_round=advance_wait_round,
    )


__all__ = [
    "NIGHT_FLUSH_HOLD_PREFIX",
    "NIGHT_FLUSH_MAX_WAIT_ROUNDS_AFTER_SEEN",
    "format_night_flush_hold_tag",
    "is_night_flush_starbase_action_runnable",
    "reconcile_night_standing_save_flush_holds",
    "reconcile_tick_night_flush_holds",
    "strip_night_flush_hold_tag",
]
