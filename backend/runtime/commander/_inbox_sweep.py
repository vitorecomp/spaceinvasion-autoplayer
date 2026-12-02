"""Scheduled resumable daily `inbox_sweep` slice pacing, priority ordering, and Commander hooks."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import logging
import time

import requests

from backend.core.coercion import coerce_finite_float
from backend.core.gate_probation import (
    compute_gate_probation_status,
    resolve_snapshot_boot_ts,
    resolve_snapshot_cleared_ts,
)
from backend.core.hostile_fast import has_active_hostile_attack
from backend.core.model import GameState, PlannedAction
from backend.core.research_queue_state import has_matured_research_queue
from backend.core.standing_save import is_standing_save_action
from backend.runtime.commander._browser_restart import finalize_tick_restart_or_sleep
from backend.runtime.commander._executor_hostile import has_hostile_attack_in_state
from backend.runtime.commander._types import BotControlSnapshot, CommanderApiLike, GameStateCmdLike, LoopRuntimeState
from backend.runtime.commander_client import GameApiError

_LOGGER = logging.getLogger("backend.runtime.commander")

_SWEEP_CADENCE_MIN_TICKS: int = 3
_SWEEP_CADENCE_TARGET_GAP_S: float = 165.0
_SWEEP_PENDING_WAIT_CAP_S: float = 45.0
_SWEEP_MIN_SLEEP_CAP_S: float = 3.0
_SWEEP_FULL_BOOST_CAP_S: float = 5.0


@dataclass
class InboxSweepTickState:
    """Mutable per-tick `inbox_sweep` coordination state shared between batch execution and loop sleep."""

    enabled_due: bool = False
    hostile_alert_active: bool = False
    full_boost: bool = False
    tick: int = 0
    last_sweep_tick: int = -999
    last_sweep_at: float = 0.0
    attempted: bool = False
    ran_slice: bool = False
    last_response: Mapping[str, object] | None = None
    record_fn: Callable[[float], None] | None = None
    monotonic_fn: Callable[[], float] = time.monotonic

    def can_attempt(self) -> bool:
        """Return True when sweep is due, unattempted this tick, and cadence spacing is satisfied."""
        if not self.enabled_due or self.attempted:
            return False
        min_ticks = 1 if self.full_boost else _SWEEP_CADENCE_MIN_TICKS
        return self.last_sweep_tick < 0 or (self.tick - self.last_sweep_tick) >= min_ticks


def _is_sweep_enabled_and_due(
    snapshot: BotControlSnapshot, *, run_loop: bool, effective_live: bool, probation_active: bool
) -> bool:
    sw = snapshot.inbox_sweep
    if not (run_loop and effective_live) or not isinstance(sw, Mapping):
        return False
    if not bool(sw.get("enabled")) or not bool(sw.get("due")):
        return False
    return not (
        probation_active
        or snapshot.paused
        or snapshot.captcha_blocked
        or snapshot.login_blocked
        or snapshot.browser_restart_in_progress
        or _has_scheduled_restart_hold(snapshot)
        or snapshot.galaxy_scan_blocking
        or snapshot.p0_escape_flight_ready
    )


def build_inbox_sweep_tick_state(
    snapshot: BotControlSnapshot,
    rt_state: LoopRuntimeState,
    *,
    gate_probation_minutes: int | float,
    full_boost: bool = False,
    eff_cleared_ts: float | None = None,
    eff_boot_ts: float | None = None,
    run_loop: bool,
    effective_live: bool,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> InboxSweepTickState:
    """Build per-tick sweep state from `/bot_status` and persistent `LoopRuntimeState` counters."""
    gp = snapshot.gate_probation
    cleared_ts = (
        eff_cleared_ts
        if eff_cleared_ts is not None
        else resolve_snapshot_cleared_ts(snapshot.last_gate_cleared_ts, snapshot.seconds_since_gate_cleared, gp)
    )
    boot_ts = (
        eff_boot_ts
        if eff_boot_ts is not None
        else resolve_snapshot_boot_ts(snapshot.api_boot_ts, snapshot.seconds_since_api_boot, gp)
    )
    prob_pre = (
        False
        if full_boost
        else (
            bool(gp.get("active"))
            if isinstance(gp, Mapping)
            else compute_gate_probation_status(
                cleared_ts,
                int(gate_probation_minutes),
                state=None,
                captcha_blocked=snapshot.captcha_blocked,
                login_blocked=snapshot.login_blocked,
                api_boot_ts=boot_ts,
                full_boost=full_boost,
            ).active
        )
    )

    def _record(start_mono: float) -> None:
        rt_state.last_inbox_sweep_tick = int(rt_state.tick)
        rt_state.last_inbox_sweep_at = float(start_mono)

    return InboxSweepTickState(
        enabled_due=_is_sweep_enabled_and_due(
            snapshot, run_loop=run_loop, effective_live=effective_live, probation_active=prob_pre
        ),
        hostile_alert_active=bool(snapshot.hostile_alert_active),
        full_boost=bool(full_boost),
        tick=int(rt_state.tick),
        last_sweep_tick=int(rt_state.last_inbox_sweep_tick),
        last_sweep_at=float(rt_state.last_inbox_sweep_at),
        record_fn=_record,
        monotonic_fn=monotonic_fn,
    )


def has_higher_priority_work_for_inbox_sweep(
    state: GameStateCmdLike,
    ready: PlannedAction | None,
    *,
    hostile_alert_active: bool = False,
    now_ts: float | None = None,
) -> bool:
    """Return True when P0, escape, standing save, due research, P1, or an open alert outranks `inbox_sweep`."""
    if hostile_alert_active or has_hostile_attack_in_state(state):
        return True
    if isinstance(state, GameState):
        eff_now = float(now_ts) if now_ts is not None else (float(state.timestamp or 0.0) or time.time())
        if has_active_hostile_attack(state, now_ts=eff_now) or has_matured_research_queue(state, now_ts=eff_now):
            return True
    if ready is not None and bool(ready.executable_now):
        prio = str(ready.priority or "").strip().upper()
        if (
            prio in ("P0", "P1")
            or ready.kind in ("ESCAPE_FLIGHT", "RECALL_FLEET", "ALERT_HOSTILE", "RESEARCH", "START_RESEARCH")
            or is_standing_save_action(ready)
        ):
            return True
    return False


def dispatch_inbox_sweep_slice(
    api: CommanderApiLike,
    *,
    tick_state: InboxSweepTickState | None,
    logger: logging.Logger,
) -> Mapping[str, object] | None:
    """Send 1 live `inbox_sweep` slice, record cadence counters when non-deferred, and log completion."""
    if tick_state is not None:
        tick_state.attempted = True
    start_mono = float(tick_state.monotonic_fn()) if tick_state is not None else time.monotonic()
    try:
        resp = api.send_command({"command": "inbox_sweep", "dry_run": False})
    except (requests.RequestException, GameApiError) as exc:
        logger.warning("[CMD] Scheduled inbox_sweep slice failed (ignored safely): %s", exc)
        return None
    if not isinstance(resp, Mapping):
        return None
    if tick_state is not None:
        tick_state.last_response = resp
    if not bool(resp.get("deferred")):
        if tick_state is not None:
            tick_state.ran_slice = True
            tick_state.last_sweep_tick = int(tick_state.tick)
            tick_state.last_sweep_at = start_mono
            if tick_state.record_fn is not None:
                tick_state.record_fn(start_mono)
        if bool(resp.get("completed")):
            logger.info(
                "[CMD] Daily inbox_sweep finished: %s pages, +%s stored, %s deleted, %s left",
                resp.get("pages", 0),
                resp.get("stored", 0),
                resp.get("deleted", 0),
                resp.get("left", 0),
            )
    return resp


def apply_inbox_sweep_wakeup_cap(
    tick_state: InboxSweepTickState | None,
    *,
    sleep_s: float | None,
) -> float | None:
    """Cap Commander sleep so due `inbox_sweep` hits `<= 1 slice / 3 ticks` and `>= 1 slice / 3 min`."""
    if sleep_s is None or tick_state is None or not tick_state.enabled_due:
        return sleep_s
    resp = tick_state.last_response
    if isinstance(resp, Mapping):
        if bool(resp.get("completed")):
            return sleep_s
        if bool(resp.get("deferred")):
            reason = str(resp.get("reason") or "")
            if reason == "watch_home_stale":
                obs_age = coerce_finite_float(resp.get("seconds_since_last_valid_home_observation"), -1.0)
                wait_cap = max(_SWEEP_MIN_SLEEP_CAP_S, 61.0 - obs_age) if obs_age >= 0.0 else 15.0
                return min(float(sleep_s), wait_cap)
            if reason in ("wave_window", "pre_wave_12m", "error_cooldown"):
                return min(float(sleep_s), 60.0)
    if tick_state.full_boost:
        return min(float(sleep_s), _SWEEP_FULL_BOOST_CAP_S)
    if tick_state.last_sweep_tick >= 0 and (tick_state.tick - tick_state.last_sweep_tick) < _SWEEP_CADENCE_MIN_TICKS:
        rem_ticks = max(1, _SWEEP_CADENCE_MIN_TICKS - (tick_state.tick - tick_state.last_sweep_tick))
        elapsed = (
            max(0.0, float(tick_state.monotonic_fn()) - float(tick_state.last_sweep_at))
            if tick_state.last_sweep_at > 0.0
            else 0.0
        )
        rem_budget = max(_SWEEP_MIN_SLEEP_CAP_S * rem_ticks, _SWEEP_CADENCE_TARGET_GAP_S - elapsed)
        per_tick_cap = max(_SWEEP_MIN_SLEEP_CAP_S, rem_budget / float(rem_ticks))
        return min(float(sleep_s), per_tick_cap)
    return min(float(sleep_s), _SWEEP_PENDING_WAIT_CAP_S)


def _has_scheduled_restart_hold(snapshot: BotControlSnapshot) -> bool:
    br = snapshot.browser_restart
    return isinstance(br, Mapping) and (
        bool(br.get("priority_hold_active"))
        or bool(br.get("scheduled_gap_eligible"))
        or bool(br.get("scheduled_ready"))
    )


def run_post_tick_maintenance(
    api: CommanderApiLike,
    *,
    snapshot: BotControlSnapshot,
    state: GameState | object,
    actual_action: object,
    actual_result: Mapping[str, object] | None,
    next_action: PlannedAction | None,
    outcomes: list[dict[str, object]],
    control_stops: Sequence[str] = (),
    sleep_s: float | None,
    eff_min_interval_s: float,
    run_loop: bool,
    effective_live: bool,
    probation_active: bool,
    logger: logging.Logger,
    inbox_sweep_tick_state: InboxSweepTickState | None = None,
    strategy_cfg: object | None = None,
) -> float | None:
    """Run scheduled browser-restart and fallback `inbox_sweep` maintenance hooks after tick actions finish."""
    eff_sleep = finalize_tick_restart_or_sleep(
        api,
        snapshot=snapshot,
        actual_action=actual_action,
        actual_result=actual_result,
        outcomes=outcomes,
        control_stops=control_stops,
        sleep_s=sleep_s,
        eff_min_interval_s=eff_min_interval_s,
        run_loop=run_loop,
        effective_live=effective_live,
        logger=logger,
    )
    if control_stops or _has_scheduled_restart_hold(snapshot):
        return eff_sleep
    from backend.runtime.commander._advent import maybe_trigger_advent_door
    from backend.runtime.commander._christmas import run_christmas_maintenance_hooks

    maybe_trigger_advent_door(
        api,
        snapshot=snapshot,
        state=state,
        next_action=next_action,
        control_stops=control_stops,
        effective_live=effective_live,
        probation_active=probation_active,
        logger=logger,
    )
    run_christmas_maintenance_hooks(
        api,
        snapshot=snapshot,
        state=state,
        next_action=next_action,
        strategy_cfg=strategy_cfg,
        control_stops=control_stops,
        effective_live=effective_live,
        probation_active=probation_active,
        logger=logger,
    )
    if inbox_sweep_tick_state is not None:
        if probation_active:
            inbox_sweep_tick_state.enabled_due = False
            return eff_sleep
        if not inbox_sweep_tick_state.attempted and inbox_sweep_tick_state.can_attempt():
            if not has_higher_priority_work_for_inbox_sweep(
                state,  # type: ignore[arg-type]
                next_action,
                hostile_alert_active=inbox_sweep_tick_state.hostile_alert_active,
                now_ts=time.time(),
            ):
                maybe_trigger_scheduled_inbox_sweep(
                    api,
                    snapshot=snapshot,
                    state=state,
                    next_action=next_action,
                    sleep_s=eff_sleep,
                    run_loop=run_loop,
                    effective_live=effective_live,
                    probation_active=probation_active,
                    logger=logger,
                    tick_state=inbox_sweep_tick_state,
                )
        return apply_inbox_sweep_wakeup_cap(inbox_sweep_tick_state, sleep_s=eff_sleep)
    return maybe_trigger_scheduled_inbox_sweep(
        api,
        snapshot=snapshot,
        state=state,
        next_action=next_action,
        sleep_s=eff_sleep,
        run_loop=run_loop,
        effective_live=effective_live,
        probation_active=probation_active,
        logger=logger,
    )


def maybe_trigger_scheduled_inbox_sweep(
    api: CommanderApiLike,
    *,
    snapshot: BotControlSnapshot,
    state: GameState | object,
    next_action: PlannedAction | None,
    sleep_s: float | None,
    run_loop: bool,
    effective_live: bool,
    probation_active: bool,
    logger: logging.Logger,
    tick_state: InboxSweepTickState | None = None,
) -> float | None:
    """Fallback scheduled `inbox_sweep` slice hook when batch-stage coordination was bypassed."""
    if not _is_sweep_enabled_and_due(
        snapshot, run_loop=run_loop, effective_live=effective_live, probation_active=probation_active
    ):
        return sleep_s
    if tick_state is not None and not tick_state.can_attempt():
        return apply_inbox_sweep_wakeup_cap(tick_state, sleep_s=sleep_s)
    if has_higher_priority_work_for_inbox_sweep(
        state,  # type: ignore[arg-type]
        next_action,
        hostile_alert_active=snapshot.hostile_alert_active,
        now_ts=time.time(),
    ):
        return apply_inbox_sweep_wakeup_cap(tick_state, sleep_s=sleep_s) if tick_state is not None else sleep_s
    resp = dispatch_inbox_sweep_slice(api, tick_state=tick_state, logger=logger)
    if resp is None:
        return sleep_s
    if tick_state is not None:
        return apply_inbox_sweep_wakeup_cap(tick_state, sleep_s=sleep_s)
    if bool(resp.get("resumable")) and sleep_s is not None:
        return min(float(sleep_s), _SWEEP_PENDING_WAIT_CAP_S)
    if bool(resp.get("deferred")) and resp.get("reason") == "watch_home_stale" and sleep_s is not None:
        obs_age = coerce_finite_float(resp.get("seconds_since_last_valid_home_observation"), -1.0)
        wait_cap = max(_SWEEP_MIN_SLEEP_CAP_S, 61.0 - obs_age) if obs_age >= 0.0 else 15.0
        return min(float(sleep_s), wait_cap)
    return sleep_s


__all__ = [
    "InboxSweepTickState",
    "apply_inbox_sweep_wakeup_cap",
    "build_inbox_sweep_tick_state",
    "dispatch_inbox_sweep_slice",
    "has_higher_priority_work_for_inbox_sweep",
    "maybe_trigger_scheduled_inbox_sweep",
    "run_post_tick_maintenance",
]
