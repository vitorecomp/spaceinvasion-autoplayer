"""Guarded dry-run inspection and live door click execution for `open_advent_door`."""

from __future__ import annotations

from collections.abc import Callable

from selenium.common.exceptions import WebDriverException

from backend.core.advent import (
    ADVENT_ERROR_COOLDOWN_SECONDS,
    next_pending_advent_door,
    select_advent_target_planet_id,
)
from backend.core.model import GameState
from backend.core.page_purpose import command_context
from backend.core.redaction import redact_text
from backend.parsing.advent import (
    extract_advent_reward_text,
    is_advent_reward_error,
    is_confirmed_advent_home_html,
    parse_advent_calendar,
)
from backend.parsing.overview import parse_home_metadata
from backend.runtime.bridge._advent_ops import (
    ADVENT_NOTIF_CATEGORY,
    assert_valid_advent_home_html,
    check_advent_preconditions,
    fail_closed_advent,
    finalize_opened_advent_door,
    open_home_for_advent,
    opened_door_set,
)
from backend.runtime.bridge._advent_state import (
    get_advent_calendar_status,
    load_advent_meta,
    observe_advent_calendar_status,
    observe_advent_home_html,
    save_advent_meta,
)
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import safe_api_float, sanitize_json_dict
from backend.runtime.bridge._hostile_lifecycle import resolve_bridge_now_wall
from backend.runtime.bridge._hostile_watch import apply_home_html_refresh
from backend.runtime.bridge.state_cache import StateCacheService
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client import GameBrowserClient, RateLimitError
from backend.session.executor._advent import DailyLoginBonusBlockingError, click_advent_door_on_home_impl
from backend.session.executor._planet_state import record_observed_planet


def _deferred_advent_response(
    ctx: BridgeContext,
    *,
    reason: str,
    dry_run: bool,
    eff_now: float,
    meta: dict[str, object] | None = None,
    persist_bonus_present: bool = False,
) -> dict[str, object]:
    if persist_bonus_present and meta is not None:
        save_advent_meta(ctx, {**meta, "daily_login_bonus_present": True}, ts=eff_now)
    return sanitize_json_dict(
        {
            "ok": True,
            "command": "open_advent_door",
            "dry_run": bool(dry_run),
            "deferred": True,
            "opened": False,
            "reason": reason,
            "status": get_advent_calendar_status(ctx, now_ts=eff_now),
        }
    )


def _run_advent_dry_inspect(
    ctx: BridgeContext,
    state_cache: StateCacheService,
    client: GameBrowserClient | None,
    client_provider: Callable[[], GameBrowserClient] | None,
    eff_state: GameState | None,
    meta: dict[str, object],
    *,
    door: int | None,
    target_pid: int | None,
    target_coords: str,
    auto: bool,
    refresh: bool,
    eff_now: float,
) -> dict[str, object]:
    if (refresh or safe_api_float(meta.get("last_seen_ts"), 0.0) <= 0.0) and not auto:
        eff_client = client if client is not None else (client_provider() if client_provider is not None else None)
        if eff_client is not None:
            with command_context("open_advent_door", overwrite=False):
                home_html = open_home_for_advent(ctx, eff_client, eff_state, target_pid)
                if home_html:
                    observe_advent_home_html(ctx, home_html, now_ts=eff_now)
                    if eff_state is not None:
                        apply_home_html_refresh(ctx, state_cache.record_state, eff_state, home_html)
                meta = load_advent_meta(ctx, now_ts=eff_now)
    cand_door = next_pending_advent_door(meta, door=door)
    return sanitize_json_dict(
        {
            "ok": True,
            "command": "open_advent_door",
            "dry_run": True,
            "opened": False,
            "would_open": cand_door is not None,
            "door": cand_door,
            "already_opened": bool(door is not None and int(door) in opened_door_set(meta)),
            "target_planet_id": target_pid,
            "target_coords": target_coords,
            "status": get_advent_calendar_status(ctx, now_ts=eff_now),
        }
    )


def _execute_live_advent_click(
    ctx: BridgeContext,
    state_cache: StateCacheService,
    client: GameBrowserClient,
    eff_state: GameState | None,
    meta: dict[str, object],
    *,
    door: int | None,
    opened_set: set[int],
    target_pid: int | None,
    target_coords: str,
    eff_now: float,
) -> dict[str, object]:
    with command_context("open_advent_door", overwrite=False):
        home_html = open_home_for_advent(ctx, client, eff_state, target_pid)
        assert_valid_advent_home_html(home_html, "while opening internalHome for Advent Calendar")
        if not is_confirmed_advent_home_html(home_html):
            return fail_closed_advent(ctx, meta, "Unexpected non-home HTML returned.", eff_now=eff_now)
        pre_cal = parse_advent_calendar(home_html)
        observe_advent_calendar_status(ctx, pre_cal, state=eff_state, now_ts=eff_now)
        meta = load_advent_meta(ctx, now_ts=eff_now)
        if bool(pre_cal.daily_login_bonus_present):
            return _deferred_advent_response(ctx, reason="daily_login_bonus_pending", dry_run=False, eff_now=eff_now)
        if not bool(meta.get("calendar_present")):
            return fail_closed_advent(ctx, meta, "Advent Calendar not present on internalHome.", eff_now=eff_now)
        target_door = next_pending_advent_door(meta, door=door)
        if target_door is None:
            return sanitize_json_dict(
                {
                    "ok": True,
                    "command": "open_advent_door",
                    "dry_run": False,
                    "opened": False,
                    "reason": "no_openable_door",
                    "status": get_advent_calendar_status(ctx, now_ts=eff_now),
                }
            )
        obs_pid = parse_home_metadata(home_html)[0]
        if obs_pid is not None and (target_pid is None or int(obs_pid) == int(target_pid)):
            record_observed_planet(ctx.live_executor._ctx, int(obs_pid), confirmed=True)
        try:
            eff_before, after_html, alert_txt = click_advent_door_on_home_impl(
                ctx.live_executor._ctx,
                client,
                target_door,
                before_html=home_html,
            )
        except (RateLimitError, AntiBotChallengeError, SpaceInvasionAuthError):
            raise
        except DailyLoginBonusBlockingError:
            return _deferred_advent_response(
                ctx,
                reason="daily_login_bonus_pending",
                dry_run=False,
                eff_now=eff_now,
                meta=meta,
                persist_bonus_present=True,
            )
        except (LookupError, AttributeError, WebDriverException) as click_exc:
            return fail_closed_advent(
                ctx, meta, f"Failed clicking Advent door {target_door}: {click_exc}", eff_now=eff_now, door=target_door
            )

    assert_valid_advent_home_html(after_html, "after clicking Advent door")
    if not is_confirmed_advent_home_html(after_html):
        return fail_closed_advent(
            ctx,
            meta,
            f"Unexpected non-home HTML after clicking Advent door {target_door}.",
            eff_now=eff_now,
            door=target_door,
        )

    after_cal = parse_advent_calendar(after_html)
    reward_text = redact_text(alert_txt or extract_advent_reward_text(eff_before, after_html, door=target_door))[:280]
    err_flag, already_flag = is_advent_reward_error(reward_text)
    if (
        target_door in after_cal.openable_doors
        or ((not after_cal.calendar_present) and not already_flag)
        or (err_flag and not already_flag)
    ):
        err_msg = reward_text or f"Advent door {target_door} remained openable after click."
        return fail_closed_advent(ctx, meta, err_msg, eff_now=eff_now, door=target_door)
    return finalize_opened_advent_door(
        ctx,
        state_cache,
        eff_state,
        meta,
        after_cal,
        after_html,
        target_door=target_door,
        opened_set=opened_set,
        reward_text=reward_text,
        target_pid=target_pid,
        target_coords=target_coords,
        eff_now=eff_now,
    )


def run_open_advent_door_locked(
    ctx: BridgeContext,
    state_cache: StateCacheService,
    client: GameBrowserClient | None,
    state: GameState | None,
    *,
    client_provider: Callable[[], GameBrowserClient] | None = None,
    door: int | None = None,
    planet_id: int | None = None,
    dry_run: bool = True,
    auto: bool = False,
    refresh: bool = False,
    now_ts: float | None = None,
) -> dict[str, object]:
    """Inspect (`dry_run=True`) or click one free Advent Calendar door (`dry_run=False`) safely."""
    eff_state = state if state is not None else ctx.last_state
    eff_now = resolve_bridge_now_wall(ctx, eff_state, now_ts)
    if (
        defer_reason := check_advent_preconditions(ctx, eff_state, dry_run=dry_run, auto=auto, eff_now=eff_now)
    ) is not None:
        return _deferred_advent_response(ctx, reason=defer_reason, dry_run=dry_run, eff_now=eff_now)

    target_pid = planet_id if (planet_id is not None and planet_id > 0) else select_advent_target_planet_id(eff_state)
    target_coords = (
        next((p.coords for p in eff_state.planets if int(p.planet_id) == int(target_pid)), "")
        if (eff_state is not None and target_pid is not None)
        else ""
    )
    meta = load_advent_meta(ctx, now_ts=eff_now)
    err_ts = safe_api_float(meta.get("last_error_ts"), 0.0)
    if auto and err_ts > 0.0 and (eff_now - err_ts) < ADVENT_ERROR_COOLDOWN_SECONDS:
        return _deferred_advent_response(ctx, reason="error_cooldown", dry_run=False, eff_now=eff_now)

    if dry_run:
        return _run_advent_dry_inspect(
            ctx,
            state_cache,
            client,
            client_provider,
            eff_state,
            meta,
            door=door,
            target_pid=target_pid,
            target_coords=target_coords,
            auto=auto,
            refresh=refresh,
            eff_now=eff_now,
        )

    if bool(meta.get("daily_login_bonus_present")) and bool(ctx.bot_control.get("daily_login_bonus_present", True)):
        return _deferred_advent_response(ctx, reason="daily_login_bonus_pending", dry_run=False, eff_now=eff_now)

    opened_set = opened_door_set(meta)
    if door is not None and int(door) in opened_set:
        return sanitize_json_dict(
            {
                "ok": True,
                "command": "open_advent_door",
                "dry_run": False,
                "opened": False,
                "already_opened": True,
                "door": int(door),
                "reason": "already_opened",
                "status": get_advent_calendar_status(ctx, now_ts=eff_now),
            }
        )
    eff_client = client if client is not None else (client_provider() if client_provider is not None else None)
    if eff_client is None:
        return sanitize_json_dict(
            {"ok": False, "command": "open_advent_door", "opened": False, "error": "No browser client."}
        )
    return _execute_live_advent_click(
        ctx,
        state_cache,
        eff_client,
        eff_state,
        meta,
        door=door,
        opened_set=opened_set,
        target_pid=target_pid,
        target_coords=target_coords,
        eff_now=eff_now,
    )


__all__ = [
    "ADVENT_NOTIF_CATEGORY",
    "observe_advent_home_html",
    "run_open_advent_door_locked",
]
