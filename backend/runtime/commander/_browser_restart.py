"""Scheduled browser-restart triggering for the Commander loop."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import logging

import requests

from backend.core.standing_save import is_standing_save_action, is_standing_save_reason
from backend.runtime.commander._types import BotControlSnapshot, CommanderApiLike
from backend.runtime.commander_client import GameApiError


def _outcome_launched_standing_save(outcomes: Sequence[Mapping[str, object]]) -> bool:
    for out in outcomes or ():
        if not isinstance(out, Mapping) or not bool(out.get("executed")):
            continue
        act_raw = out.get("action")
        if not isinstance(act_raw, Mapping):
            continue
        kind_u = str(act_raw.get("kind") or "").strip().upper()
        prio_u = str(act_raw.get("priority") or "").strip().upper()
        if kind_u == "ESCAPE_FLIGHT" and prio_u != "P0" and is_standing_save_reason(act_raw.get("reason")):
            return True
    return False


def _can_auto_restart_from_snapshot(
    snapshot: BotControlSnapshot, *, run_loop: bool, effective_live: bool
) -> Mapping[str, object] | None:
    br = snapshot.browser_restart
    if not (run_loop and effective_live) or not isinstance(br, Mapping) or not bool(br.get("enabled")):
        return None
    if snapshot.paused or snapshot.captcha_blocked or snapshot.login_blocked or snapshot.browser_restart_in_progress:
        return None
    return br


def _try_trigger_scheduled_restart(
    api: CommanderApiLike, *, eff_min_interval_s: float, logger: logging.Logger
) -> float | None:
    try:
        resp = api.send_command(
            {
                "command": "restart_browser",
                "dry_run": False,
                "background": True,
                "reason": "scheduled",
            }
        )
    except (requests.RequestException, GameApiError) as exc:
        logger.debug("Scheduled browser restart check deferred: %s", exc)
        return None
    if isinstance(resp, Mapping) and bool(resp.get("started")):
        logger.info("[CMD] Triggered scheduled background browser container restart.")
        return max(2.0, min(4.0, eff_min_interval_s))
    return None


def maybe_handle_scheduled_restart_before_tick(
    api: CommanderApiLike,
    *,
    snapshot: BotControlSnapshot,
    eff_min_interval_s: float,
    run_loop: bool,
    effective_live: bool,
    logger: logging.Logger,
) -> float | None:
    """Trigger scheduled restart before non-exempt `/state` work when priority hold and readiness both hold."""
    br = _can_auto_restart_from_snapshot(snapshot, run_loop=run_loop, effective_live=effective_live)
    if br is None or snapshot.p0_escape_flight_ready:
        return None
    if bool(br.get("priority_hold_active")) and bool(br.get("scheduled_ready")):
        return _try_trigger_scheduled_restart(api, eff_min_interval_s=eff_min_interval_s, logger=logger)
    return None


def maybe_trigger_scheduled_browser_restart(
    api: CommanderApiLike,
    *,
    snapshot: BotControlSnapshot,
    actual_action: object,
    actual_result: Mapping[str, object] | None,
    outcomes: Sequence[Mapping[str, object]],
    sleep_s: float | None,
    eff_min_interval_s: float,
    run_loop: bool,
    effective_live: bool,
    logger: logging.Logger,
) -> float | None:
    """Trigger scheduled background browser restart when idle or right after a standing starbase save launch."""
    br = _can_auto_restart_from_snapshot(snapshot, run_loop=run_loop, effective_live=effective_live)
    if br is None:
        return sleep_s
    save_launched_now = _outcome_launched_standing_save(outcomes) or bool(
        actual_result is not None
        and actual_result.get("executed")
        and actual_action is not None
        and is_standing_save_action(actual_action)
    )
    saw_hold_outcome = any(isinstance(out, Mapping) and bool(out.get("restart_hold")) for out in (outcomes or ()))
    should_trigger = (
        bool(br.get("scheduled_ready")) or (bool(br.get("scheduled_due")) and save_launched_now) or saw_hold_outcome
    )
    if should_trigger:
        triggered_sleep = _try_trigger_scheduled_restart(api, eff_min_interval_s=eff_min_interval_s, logger=logger)
        if triggered_sleep is not None:
            return triggered_sleep
    if (
        (bool(br.get("priority_hold_active")) or bool(br.get("scheduled_gap_eligible")) or saw_hold_outcome)
        and sleep_s is not None
        and sleep_s > 2.0
    ):
        return 2.0
    if bool(br.get("scheduled_due")) and sleep_s is not None and sleep_s > 60.0:
        return 60.0
    return sleep_s


def finalize_tick_restart_or_sleep(
    api: CommanderApiLike,
    *,
    snapshot: BotControlSnapshot,
    actual_action: object,
    actual_result: Mapping[str, object] | None,
    outcomes: Sequence[Mapping[str, object]],
    control_stops: Sequence[str],
    sleep_s: float | None,
    eff_min_interval_s: float,
    run_loop: bool,
    effective_live: bool,
    logger: logging.Logger,
) -> float | None:
    """Respect non-restart control stops, else evaluate scheduled browser restart and fast hold wake."""
    if any(stop != "restart_hold" for stop in control_stops):
        return max(3.0, min(8.0, eff_min_interval_s)) if run_loop else None
    eff_sleep = maybe_trigger_scheduled_browser_restart(
        api,
        snapshot=snapshot,
        actual_action=actual_action,
        actual_result=actual_result,
        outcomes=outcomes,
        sleep_s=sleep_s,
        eff_min_interval_s=eff_min_interval_s,
        run_loop=run_loop,
        effective_live=effective_live,
        logger=logger,
    )
    if "restart_hold" in control_stops and run_loop and (eff_sleep is None or eff_sleep > 2.0):
        return max(1.0, min(2.0, eff_min_interval_s))
    return eff_sleep


def recover_from_restart_hold_error(
    api: CommanderApiLike,
    tick_s: str,
    eff_min_interval_s: float,
    run_loop: bool,
    effective_live: bool,
    logger: logging.Logger,
    report_telemetry_fn: Callable[..., None] | None = None,
) -> tuple[int | None, float | None]:
    """Handle `409 BrowserRestartHoldError` by triggering due restart or backing off briefly until idle."""
    if run_loop and effective_live:
        started_sleep = _try_trigger_scheduled_restart(api, eff_min_interval_s=eff_min_interval_s, logger=logger)
        if started_sleep is not None:
            return None, started_sleep
    wait_hold = max(1.0, min(2.0, eff_min_interval_s))
    logger.info(
        "[CMD tick %s] Scheduled browser restart priority hold active; deferring non-exempt work until gap.",
        tick_s,
    )
    if report_telemetry_fn is not None:
        report_telemetry_fn(
            api, wake_seconds=wait_hold, wake_reason="deferred behind scheduled browser restart priority hold"
        )
    return (None, wait_hold) if run_loop else (0, None)


__all__ = [
    "finalize_tick_restart_or_sleep",
    "maybe_handle_scheduled_restart_before_tick",
    "maybe_trigger_scheduled_browser_restart",
    "recover_from_restart_hold_error",
]
