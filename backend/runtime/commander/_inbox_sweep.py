"""Scheduled resumable daily `inbox_sweep` slice triggering for the Commander loop."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import logging
import time

import requests

from backend.core.coercion import coerce_finite_float
from backend.core.hostile_fast import has_active_hostile_attack
from backend.core.model import GameState, PlannedAction
from backend.core.research_queue_state import has_matured_research_queue
from backend.core.standing_save import is_standing_save_action
from backend.runtime.commander._browser_restart import finalize_tick_restart_or_sleep
from backend.runtime.commander._types import BotControlSnapshot, CommanderApiLike
from backend.runtime.commander_client import GameApiError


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
) -> float | None:
    """Run scheduled browser-restart and `inbox_sweep` maintenance hooks after tick actions finish."""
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
) -> float | None:
    """Trigger one `inbox_sweep` slice at idle tick end when safe and priority queues are clear."""
    sw = snapshot.inbox_sweep
    if not (run_loop and effective_live) or not isinstance(sw, Mapping):
        return sleep_s
    if not bool(sw.get("enabled")) or not bool(sw.get("due")):
        return sleep_s
    if (
        probation_active
        or snapshot.paused
        or snapshot.captcha_blocked
        or snapshot.login_blocked
        or snapshot.browser_restart_in_progress
        or _has_scheduled_restart_hold(snapshot)
        or snapshot.galaxy_scan_blocking
        or snapshot.p0_escape_flight_ready
    ):
        return sleep_s
    if isinstance(state, GameState):
        if has_active_hostile_attack(state) or has_matured_research_queue(state, now_ts=time.time()):
            return sleep_s
    if next_action is not None and bool(next_action.executable_now):
        if next_action.priority == "P0" or is_standing_save_action(next_action) or next_action.kind == "START_RESEARCH":
            return sleep_s
    try:
        resp = api.send_command({"command": "inbox_sweep", "dry_run": False})
        if isinstance(resp, Mapping):
            if bool(resp.get("resumable")) and sleep_s is not None:
                return min(float(sleep_s), 15.0)
            if bool(resp.get("deferred")) and resp.get("reason") == "watch_home_stale" and sleep_s is not None:
                obs_age = coerce_finite_float(resp.get("seconds_since_last_valid_home_observation"), -1.0)
                wait_cap = max(3.0, 61.0 - obs_age) if obs_age >= 0.0 else 15.0
                return min(float(sleep_s), wait_cap)
            if bool(resp.get("completed")):
                logger.info(
                    "[CMD] Daily inbox_sweep finished: %s pages, +%s stored, %s deleted, %s left",
                    resp.get("pages", 0),
                    resp.get("stored", 0),
                    resp.get("deleted", 0),
                    resp.get("left", 0),
                )
    except (requests.RequestException, GameApiError) as exc:
        logger.warning("[CMD] Scheduled inbox_sweep slice failed (ignored safely): %s", exc)
    return sleep_s


__all__ = ["maybe_trigger_scheduled_inbox_sweep"]
