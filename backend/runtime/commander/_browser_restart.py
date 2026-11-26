"""Scheduled browser-restart triggering for the Commander loop."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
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
    br = snapshot.browser_restart
    if not (run_loop and effective_live) or not isinstance(br, Mapping) or not bool(br.get("enabled")):
        return sleep_s
    if snapshot.paused or snapshot.captcha_blocked or snapshot.login_blocked or snapshot.browser_restart_in_progress:
        return sleep_s
    save_launched_now = _outcome_launched_standing_save(outcomes) or bool(
        actual_result is not None
        and actual_result.get("executed")
        and actual_action is not None
        and is_standing_save_action(actual_action)
    )
    should_trigger = bool(br.get("scheduled_ready")) or (bool(br.get("scheduled_due")) and save_launched_now)
    if should_trigger:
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
            return sleep_s
        if isinstance(resp, Mapping) and bool(resp.get("started")):
            logger.info("[CMD] Triggered scheduled background browser container restart.")
            return max(2.0, min(4.0, eff_min_interval_s))
    if bool(br.get("scheduled_due")) and sleep_s is not None and sleep_s > 60.0:
        return 60.0
    return sleep_s


__all__ = ["maybe_trigger_scheduled_browser_restart"]
