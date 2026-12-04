"""Non-browser Advent Calendar `meta` persistence, passive `internalHome` observer, and status builder."""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping, Sequence
import logging
import time
from typing import Protocol, runtime_checkable
from weakref import WeakKeyDictionary

from backend.core.advent import (
    ADVENT_ERROR_COOLDOWN_SECONDS,
    ADVENT_META_KEY,
    next_pending_advent_door,
    normalize_advent_state,
)
from backend.core.model import GameState
from backend.parsing.advent import AdventCalendarStatus, is_confirmed_advent_home_html, parse_advent_calendar
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._db_gateway_common import server_day_key
from backend.runtime.bridge._db_token_scope import load_meta_json_cached
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_float, sanitize_json_dict
from backend.runtime.bridge._hostile_lifecycle import resolve_bridge_now_wall
from backend.runtime.bridge.universe_guard import is_universe_mismatch_blocked

_LOGGER = logging.getLogger(__name__)
_ADVENT_MEM: WeakKeyDictionary[BridgeContext, dict[str, object]] = WeakKeyDictionary()


@runtime_checkable
class _HasAdventSnapshotProto(Protocol):
    last_home_advent_status: object | None


def _opened_door_set(raw_state: Mapping[str, object]) -> set[int]:
    raw_opened = raw_state.get("opened_doors")
    if not isinstance(raw_opened, Sequence) or isinstance(raw_opened, (str, bytes)):
        return set()
    return {int(d) for d in raw_opened if isinstance(d, int) and not isinstance(d, bool) and 1 <= d <= 24}


def load_advent_meta(ctx: BridgeContext, *, now_ts: float | None = None) -> dict[str, object]:
    """Load `advent_calendar_state` from PostgreSQL `meta` or per-bridge memory fallback."""
    if ctx.db is not None:
        try:
            raw = load_meta_json_cached(ctx, ADVENT_META_KEY)
            if raw is not None:
                st = normalize_advent_state(raw, now_ts=now_ts)
                _ADVENT_MEM[ctx] = dict(st)
                return st
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.debug("Failed loading %s meta", ADVENT_META_KEY, exc_info=True)
    return normalize_advent_state(_ADVENT_MEM.get(ctx), now_ts=now_ts)


def _sync_bot_control_daily_bonus_flag(
    ctx: BridgeContext,
    present: bool,
    *,
    force_clear: bool = False,
) -> None:
    try:
        bot_ctrl: object = ctx.bot_control
    except AttributeError:
        bot_ctrl = None
    if not isinstance(bot_ctrl, MutableMapping):
        return
    if present:
        bot_ctrl["daily_login_bonus_present"] = True
    elif force_clear or "daily_login_bonus_present" in bot_ctrl:
        bot_ctrl["daily_login_bonus_present"] = False


def save_advent_meta(
    ctx: BridgeContext, payload: Mapping[str, object], *, ts: float | None = None
) -> dict[str, object]:
    """Persist sanitized `advent_calendar_state` to memory and PostgreSQL `meta`."""
    eff_ts = safe_api_float(ts, time.time()) if ts is not None else time.time()
    clean = normalize_advent_state(payload, now_ts=eff_ts)
    _ADVENT_MEM[ctx] = dict(clean)
    _sync_bot_control_daily_bonus_flag(ctx, bool(clean.get("daily_login_bonus_present", False)))
    if ctx.db is not None and not is_universe_mismatch_blocked(ctx):
        try:
            ctx.db.save_meta_json(ADVENT_META_KEY, clean, ts=eff_ts)
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.warning("Failed persisting %s meta", ADVENT_META_KEY, exc_info=True)
    return clean


def sync_daily_login_bonus_present(
    ctx: BridgeContext,
    present: bool,
    *,
    ts: float | None = None,
    force_bot_control: bool = False,
) -> dict[str, object]:
    """Immediately sync `daily_login_bonus_present` in `ctx.bot_control` and `advent` meta."""
    eff_flag = bool(present)
    prev = load_advent_meta(ctx, now_ts=ts)
    was_adv = bool(prev.get("daily_login_bonus_present"))
    _sync_bot_control_daily_bonus_flag(ctx, eff_flag, force_clear=(force_bot_control or was_adv))
    if was_adv != eff_flag:
        return save_advent_meta(ctx, {**prev, "daily_login_bonus_present": eff_flag}, ts=ts)
    return prev


def observe_advent_calendar_status(
    ctx: BridgeContext,
    cal: object,
    *,
    state: GameState | None = None,
    now_ts: float | None = None,
) -> dict[str, object] | None:
    """Persist a parsed `AdventCalendarStatus` with 0 extra page views, preserving `visible_doors`."""
    if not isinstance(cal, AdventCalendarStatus):
        return None
    eff_now = resolve_bridge_now_wall(ctx, state if state is not None else ctx.last_state, now_ts)
    prev = load_advent_meta(ctx, now_ts=eff_now)
    was_adv = bool(prev.get("daily_login_bonus_present"))
    day_s = server_day_key(eff_now)
    opened = _opened_door_set(prev)
    raw_prev_vis = prev.get("visible_doors")
    prev_vis = (
        list(raw_prev_vis) if isinstance(raw_prev_vis, Sequence) and not isinstance(raw_prev_vis, (str, bytes)) else []
    )
    cal_present = bool(cal.calendar_present)
    eff_visible = list(cal.visible_doors) if cal.visible_doors else (prev_vis if cal_present else [])
    updated = {
        **prev,
        "day_berlin": day_s,
        "calendar_present": cal_present,
        "visible_doors": eff_visible,
        "openable_doors": [d for d in cal.openable_doors if d not in opened],
        "header_event_shop_present": bool(cal.header_event_shop_present),
        "daily_login_bonus_present": bool(cal.daily_login_bonus_present),
        "last_seen_ts": round(float(eff_now), 3),
    }
    changed = (
        any(
            updated.get(k) != prev.get(k)
            for k in (
                "day_berlin",
                "calendar_present",
                "visible_doors",
                "openable_doors",
                "header_event_shop_present",
                "daily_login_bonus_present",
            )
        )
        or safe_api_float(prev.get("last_seen_ts"), 0.0) <= 0.0
    )
    if changed:
        _sync_bot_control_daily_bonus_flag(ctx, bool(cal.daily_login_bonus_present), force_clear=was_adv)
        return save_advent_meta(ctx, updated, ts=eff_now)
    clean_mem = normalize_advent_state(updated, now_ts=eff_now)
    _ADVENT_MEM[ctx] = clean_mem
    _sync_bot_control_daily_bonus_flag(
        ctx, bool(clean_mem.get("daily_login_bonus_present", False)), force_clear=was_adv
    )
    return clean_mem


def observe_advent_home_html(
    ctx: BridgeContext,
    html: object,
    *,
    now_ts: float | None = None,
) -> dict[str, object] | None:
    """Parse Advent Calendar availability from `internalHome` HTML with 0 extra page views."""
    if not isinstance(html, str) or not is_confirmed_advent_home_html(html):
        return None
    return observe_advent_calendar_status(ctx, parse_advent_calendar(html), now_ts=now_ts)


def observe_advent_client_snapshot(
    ctx: BridgeContext,
    client: object,
    *,
    state: GameState | None = None,
) -> dict[str, object] | None:
    """Record Advent Calendar status parsed during `read_full_snapshot` (0 extra page views)."""
    if not isinstance(client, _HasAdventSnapshotProto):
        return None
    return observe_advent_calendar_status(ctx, client.last_home_advent_status, state=state)


def _build_advent_status_from_meta(
    ctx: BridgeContext,
    st: Mapping[str, object],
    *,
    now_ts: float,
    sanitize: bool = True,
) -> dict[str, object]:
    enabled = bool(ctx.strategy_config.advent_calendar_auto_open)
    pending_door = next_pending_advent_door(st)
    err_ts = safe_api_float(st.get("last_error_ts"), 0.0)
    in_cooldown = err_ts > 0.0 and (now_ts - err_ts) < ADVENT_ERROR_COOLDOWN_SECONDS
    daily_bonus = bool(st.get("daily_login_bonus_present"))
    raw_openable = st.get("openable_doors")
    raw_opened = st.get("opened_doors")
    openable_list = (
        list(raw_openable) if isinstance(raw_openable, Sequence) and not isinstance(raw_openable, (str, bytes)) else []
    )
    opened_list = (
        list(raw_opened) if isinstance(raw_opened, Sequence) and not isinstance(raw_opened, (str, bytes)) else []
    )
    payload: dict[str, object] = {
        "enabled": enabled,
        "calendar_present": bool(st.get("calendar_present")),
        "openable_doors": openable_list,
        "opened_doors": opened_list,
        "pending_door": pending_door,
        "due": bool(enabled and pending_door is not None and not in_cooldown and not daily_bonus),
        "header_event_shop_present": bool(st.get("header_event_shop_present")),
        "daily_login_bonus_present": daily_bonus,
        "last_opened_door": st.get("last_opened_door"),
        "last_opened_day": st.get("last_opened_day", ""),
        "last_opened_ts": st.get("last_opened_ts", 0.0),
        "last_reward_text": st.get("last_reward_text", ""),
        "last_target_planet_id": st.get("last_target_planet_id"),
        "last_target_coords": st.get("last_target_coords", ""),
        "last_seen_ts": st.get("last_seen_ts", 0.0),
        "last_error": st.get("last_error", ""),
        "last_error_ts": st.get("last_error_ts", 0.0),
    }
    return sanitize_json_dict(payload) if sanitize else payload


def has_advent_mem_status(ctx: BridgeContext) -> bool:
    """Return True when `ctx` already holds an in-memory Advent Calendar observation."""
    return ctx in _ADVENT_MEM


def get_advent_calendar_mem_status(
    ctx: BridgeContext, *, now_ts: float | None = None, sanitize: bool = True
) -> dict[str, object]:
    """Return zero-DB in-memory `/bot_status` summary of Advent Calendar availability."""
    eff_now = resolve_bridge_now_wall(ctx, ctx.last_state, now_ts)
    st = normalize_advent_state(_ADVENT_MEM.get(ctx), now_ts=eff_now)
    return _build_advent_status_from_meta(ctx, st, now_ts=eff_now, sanitize=sanitize)


def get_advent_calendar_status(ctx: BridgeContext, *, now_ts: float | None = None) -> dict[str, object]:
    """Return `/bot_status` summary of Advent Calendar availability and opened doors."""
    eff_now = resolve_bridge_now_wall(ctx, ctx.last_state, now_ts)
    st = load_advent_meta(ctx, now_ts=eff_now)
    return _build_advent_status_from_meta(ctx, st, now_ts=eff_now)


__all__ = [
    "get_advent_calendar_mem_status",
    "get_advent_calendar_status",
    "has_advent_mem_status",
    "load_advent_meta",
    "observe_advent_calendar_status",
    "observe_advent_client_snapshot",
    "observe_advent_home_html",
    "save_advent_meta",
    "sync_daily_login_bonus_present",
]
