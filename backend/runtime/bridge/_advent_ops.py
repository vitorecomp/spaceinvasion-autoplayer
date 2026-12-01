"""Helper ops, precondition guards, notification emission, and failure recording for Advent doors."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import logging

from backend.core.advent import ADVENT_EVENT_KIND
from backend.core.model import GameState
from backend.core.redaction import redact_text
from backend.parsing.advent import AdventCalendarStatus
from backend.runtime.bridge._advent_state import (
    get_advent_calendar_status,
    save_advent_meta,
)
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._db_gateway_common import server_day_key
from backend.runtime.bridge._gate_probation import get_ctx_gate_probation_status
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, sanitize_json_dict
from backend.runtime.bridge._helpers_sig import call_with_optional_priority
from backend.runtime.bridge._hostile_watch import apply_home_html_refresh
from backend.runtime.bridge._inbox_sweep_guards import has_open_hostile_alert_or_escape_target
from backend.runtime.bridge._ledgers_plan_eval import record_runtime_event
from backend.runtime.bridge.state_cache import StateCacheService
from backend.runtime.bridge.universe_guard import is_universe_mismatch_blocked
from backend.session.auth import SpaceInvasionAuthError
from backend.session.client import GameBrowserClient, RateLimitError, is_server_rate_limit_html

_LOGGER = logging.getLogger(__name__)
ADVENT_NOTIF_CATEGORY: str = "advent_calendar"


def opened_door_set(meta: Mapping[str, object]) -> set[int]:
    """Return bounded `1..24` set of already-opened doors from normalized Advent metadata."""
    raw_opened = meta.get("opened_doors")
    if not isinstance(raw_opened, Sequence) or isinstance(raw_opened, (str, bytes)):
        return set()
    return {int(d) for d in raw_opened if isinstance(d, int) and not isinstance(d, bool) and 1 <= d <= 24}


def check_advent_preconditions(
    ctx: BridgeContext,
    eff_state: GameState | None,
    *,
    dry_run: bool,
    auto: bool,
    eff_now: float,
    feature_enabled: bool | None = None,
) -> str | None:
    """Return deferral reason when Advent/Event check/click must yield to safety/probation/hostiles."""
    if is_universe_mismatch_blocked(ctx):
        return "universe_mismatch"
    if bool(ctx.bot_control.get("captcha_blocked")):
        return "antibot_gate"
    if bool(ctx.bot_control.get("login_blocked")):
        return "login_blocked"
    if ctx.browser_restart.in_progress:
        return "browser_restart"
    if auto and bool(ctx.bot_control.get("paused")):
        return "paused"
    if not dry_run and ctx.rate_limit_remaining() > 0.0:
        return "rate_limit"
    if (hostile := has_open_hostile_alert_or_escape_target(ctx, eff_state, now_ts=eff_now)) is not None:
        return hostile
    if auto:
        eff_enabled = (
            bool(ctx.strategy_config.advent_calendar_auto_open) if feature_enabled is None else bool(feature_enabled)
        )
        if not eff_enabled:
            return "disabled"
        prob = get_ctx_gate_probation_status(ctx, state=eff_state, now_ts=eff_now)
        if prob.active:
            return f"probation:{prob.reason or 'active'}"
    return None


def emit_advent_notification(
    ctx: BridgeContext,
    *,
    door: int,
    reward_text: str,
    target_coords: str,
    season_year: int,
) -> bool:
    """Emit one info-severity bell notification with `requires_action=False` for an opened door."""
    if ctx.db is None or is_universe_mismatch_blocked(ctx):
        return False
    coords_part = f" on [{target_coords}]" if target_coords else ""
    msg = f"Door {door}{coords_part}: {reward_text}"
    try:
        ctx.db.create_or_bump_notification(
            title=f"Advent Door {door} Opened",
            message=msg[:400],
            help_prompt=f"Advent Calendar door {door} reward collected ({reward_text}).",
            severity="info",
            category=ADVENT_NOTIF_CATEGORY,
            target_name=f"Advent Door {door}",
            dedupe_key=f"advent_door_{season_year}_{door}",
            requires_action=False,
            details={"door": int(door), "reward_text": reward_text, "target_coords": target_coords},
        )
        return True
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed emitting Advent notification for door %d", door, exc_info=True)
        return False


def open_home_for_advent(
    ctx: BridgeContext,
    client: GameBrowserClient,
    eff_state: GameState | None,
    target_pid: int | None,
) -> str:
    """Open `internalHome`, switching cleanly to `target_pid` first on multi-planet empires."""
    call_with_optional_priority(client.ensure_in_game, priority="interactive")
    if target_pid is not None and eff_state is not None and len(eff_state.planets) > 1:
        try:
            selector = ctx.live_executor._selector
            return str(
                selector.navigate_and_select_planet(
                    client,
                    eff_state,
                    "internalHome",
                    target_pid,
                    active_planet_confirmed=ctx.active_planet_confirmed,
                )
                or ""
            )
        except AttributeError:
            pass
    return str(call_with_optional_priority(client.navigate_menu, "internalHome", priority="interactive") or "")


def fail_closed_advent(
    ctx: BridgeContext,
    meta: Mapping[str, object],
    msg: str,
    *,
    eff_now: float,
    door: int | None = None,
) -> dict[str, object]:
    """Persist error timestamp for backoff and fail closed without marking `door` opened."""
    clean_err = redact_text(msg)[:240]
    save_advent_meta(ctx, {**meta, "last_error": clean_err, "last_error_ts": round(float(eff_now), 3)}, ts=eff_now)
    payload: dict[str, object] = {
        "ok": False,
        "command": "open_advent_door",
        "dry_run": False,
        "opened": False,
        "error": clean_err,
        "status": get_advent_calendar_status(ctx, now_ts=eff_now),
    }
    if door is not None:
        payload["door"] = int(door)
    return sanitize_json_dict(payload)


def assert_valid_advent_home_html(html: str, context: str) -> None:
    """Raise `RateLimitError` or `SpaceInvasionAuthError` on rate-limit or logged-out responses."""
    if is_server_rate_limit_html(html):
        raise RateLimitError(f"Rate limit page returned {context}.", retry_after=30.0)
    low = html.lower()
    if "bitmeup-login" in low or "sip-tab-universe" in low:
        raise SpaceInvasionAuthError(f"Session logged out {context}.")


def finalize_opened_advent_door(
    ctx: BridgeContext,
    state_cache: StateCacheService,
    eff_state: GameState | None,
    meta: Mapping[str, object],
    after_cal: AdventCalendarStatus,
    after_html: str,
    *,
    target_door: int,
    opened_set: set[int],
    reward_text: str,
    target_pid: int | None,
    target_coords: str,
    eff_now: float,
) -> dict[str, object]:
    """Persist `opened_doors`, refresh home state, emit bell notification, and record telemetry event."""
    opened_now = sorted(opened_set | {int(target_door)})
    day_s = server_day_key(eff_now)
    raw_vis = meta.get("visible_doors")
    vis_list = list(raw_vis) if isinstance(raw_vis, Sequence) and not isinstance(raw_vis, (str, bytes)) else []
    saved = save_advent_meta(
        ctx,
        {
            **meta,
            "day_berlin": day_s,
            "calendar_present": bool(after_cal.calendar_present),
            "visible_doors": list(after_cal.visible_doors) if after_cal.visible_doors else vis_list,
            "openable_doors": [d for d in after_cal.openable_doors if d not in opened_now],
            "opened_doors": opened_now,
            "header_event_shop_present": bool(after_cal.header_event_shop_present),
            "daily_login_bonus_present": bool(after_cal.daily_login_bonus_present),
            "last_seen_ts": round(float(eff_now), 3),
            "last_opened_door": int(target_door),
            "last_opened_day": day_s,
            "last_opened_ts": round(float(eff_now), 3),
            "last_reward_text": reward_text,
            "last_target_planet_id": target_pid,
            "last_target_coords": target_coords,
            "last_error": "",
            "last_error_ts": 0.0,
        },
        ts=eff_now,
    )
    if eff_state is not None:
        apply_home_html_refresh(ctx, state_cache.record_state, eff_state, after_html)
    raw_year = saved.get("season_year")
    year_val = int(raw_year) if isinstance(raw_year, int) and not isinstance(raw_year, bool) else 2026
    notif_ok = emit_advent_notification(
        ctx,
        door=target_door,
        reward_text=reward_text,
        target_coords=target_coords,
        season_year=year_val,
    )
    record_runtime_event(
        ctx,
        ADVENT_EVENT_KIND,
        message=f"Advent Door {target_door} ({target_coords}): {reward_text}"[:240],
        details={"door": int(target_door), "reward_text": reward_text, "target_planet_id": target_pid},
        ts=eff_now,
    )
    return sanitize_json_dict(
        {
            "ok": True,
            "command": "open_advent_door",
            "dry_run": False,
            "opened": True,
            "door": int(target_door),
            "reward_text": reward_text,
            "target_planet_id": target_pid,
            "target_coords": target_coords,
            "notification_emitted": notif_ok,
            "status": get_advent_calendar_status(ctx, now_ts=eff_now),
        }
    )


__all__ = [
    "ADVENT_NOTIF_CATEGORY",
    "assert_valid_advent_home_html",
    "check_advent_preconditions",
    "emit_advent_notification",
    "fail_closed_advent",
    "finalize_opened_advent_door",
    "open_home_for_advent",
    "opened_door_set",
]
