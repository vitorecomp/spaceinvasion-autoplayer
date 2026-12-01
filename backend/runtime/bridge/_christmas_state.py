"""Non-browser Christmas Event Gift-O-Mat, 4-color gift balances, and Event Shop catalog state."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import logging
import time
from typing import Protocol, runtime_checkable
from weakref import WeakKeyDictionary

from backend.core.christmas_event import (
    CHRISTMAS_BUFF_TIMER_KEYS,
    CHRISTMAS_EVENT_META_KEY,
    GIFT_COLORS,
    GIFT_O_MAT_DURATION_SECONDS,
    format_gift_balances_summary,
    format_gift_delta_text,
    is_gift_o_mat_due,
    normalize_christmas_event_state,
)
from backend.core.coercion import coerce_int
from backend.core.model import GameState
from backend.parsing.christmas_event import (
    ChristmasEventShopStatus,
    is_confirmed_event_shop_html,
    parse_christmas_event_shop,
    parse_header_gift_counters,
)
from backend.runtime.bridge._advent_state import get_advent_calendar_mem_status
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._db_token_scope import load_meta_json_cached
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_float, sanitize_json_dict
from backend.runtime.bridge._hostile_lifecycle import resolve_bridge_now_wall
from backend.runtime.bridge.universe_guard import is_universe_mismatch_blocked

_LOGGER = logging.getLogger(__name__)
_CHRISTMAS_MEM: WeakKeyDictionary[BridgeContext, dict[str, object]] = WeakKeyDictionary()


@runtime_checkable
class _HasHeaderGiftsProto(Protocol):
    last_header_gifts: object | None


def load_christmas_event_meta(ctx: BridgeContext, *, now_ts: float | None = None) -> dict[str, object]:
    """Load `christmas_event_state` from PostgreSQL `meta` or per-bridge memory fallback."""
    if ctx.db is not None:
        try:
            raw = load_meta_json_cached(ctx, CHRISTMAS_EVENT_META_KEY)
            if raw is not None:
                st = normalize_christmas_event_state(raw, now_ts=now_ts)
                raw_gom = raw.get("gift_o_mat") if isinstance(raw, Mapping) else None
                prev_ready = safe_api_float(raw_gom.get("ready_ts"), 0.0) if isinstance(raw_gom, Mapping) else 0.0
                norm_gom = st.get("gift_o_mat")
                norm_ready = safe_api_float(norm_gom.get("ready_ts"), 0.0) if isinstance(norm_gom, Mapping) else 0.0
                if prev_ready > 0.0 and abs(norm_ready - prev_ready) > 0.5:
                    return save_christmas_event_meta(ctx, st, ts=now_ts)
                _CHRISTMAS_MEM[ctx] = dict(st)
                return st
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.debug("Failed loading %s meta", CHRISTMAS_EVENT_META_KEY, exc_info=True)
    return normalize_christmas_event_state(_CHRISTMAS_MEM.get(ctx), now_ts=now_ts)


def save_christmas_event_meta(
    ctx: BridgeContext, payload: Mapping[str, object], *, ts: float | None = None
) -> dict[str, object]:
    """Persist sanitized `christmas_event_state` to memory and PostgreSQL `meta`."""
    eff_ts = safe_api_float(ts, time.time()) if ts is not None else time.time()
    clean = normalize_christmas_event_state(payload, now_ts=eff_ts)
    _CHRISTMAS_MEM[ctx] = dict(clean)
    if ctx.db is not None and not is_universe_mismatch_blocked(ctx):
        try:
            ctx.db.save_meta_json(CHRISTMAS_EVENT_META_KEY, clean, ts=eff_ts)
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.warning("Failed persisting %s meta", CHRISTMAS_EVENT_META_KEY, exc_info=True)
    return clean


def observe_christmas_gifts_dict(
    ctx: BridgeContext,
    gifts: object,
    *,
    state: GameState | None = None,
    now_ts: float | None = None,
) -> dict[str, object] | None:
    """Update persisted 4-color header gift balances with 0 extra page views."""
    if not isinstance(gifts, Mapping):
        return None
    eff_now = resolve_bridge_now_wall(ctx, state if state is not None else ctx.last_state, now_ts)
    prev = load_christmas_event_meta(ctx, now_ts=eff_now)
    next_gifts = {
        color: max(0, int(gifts[color]))
        if isinstance(gifts.get(color), int) and not isinstance(gifts.get(color), bool)
        else int(prev["gifts"][color])  # type: ignore[index]
        for color in GIFT_COLORS
    }
    updated = {**prev, "gifts": next_gifts, "gifts_seen_ts": round(float(eff_now), 3)}
    changed = next_gifts != prev.get("gifts") or safe_api_float(prev.get("gifts_seen_ts"), 0.0) <= 0.0
    if changed:
        return save_christmas_event_meta(ctx, updated, ts=eff_now)
    clean_mem = normalize_christmas_event_state(updated, now_ts=eff_now)
    _CHRISTMAS_MEM[ctx] = clean_mem
    return clean_mem


def observe_christmas_header_html(
    ctx: BridgeContext,
    html: object,
    *,
    state: GameState | None = None,
    now_ts: float | None = None,
) -> dict[str, object] | None:
    """Parse 4-color gift balances from any loaded game page HTML with 0 extra views."""
    gifts = parse_header_gift_counters(html)
    if gifts is None:
        return None
    return observe_christmas_gifts_dict(ctx, gifts, state=state, now_ts=now_ts)


def observe_christmas_client_snapshot(
    ctx: BridgeContext,
    client: object,
    *,
    state: GameState | None = None,
) -> dict[str, object] | None:
    """Record header gift balances parsed during `read_full_snapshot` (0 extra page views)."""
    if not isinstance(client, _HasHeaderGiftsProto):
        return None
    return observe_christmas_gifts_dict(ctx, client.last_header_gifts, state=state)


def _compute_ready_ts(
    parsed: ChristmasEventShopStatus,
    prev_gom: Mapping[str, object],
    *,
    eff_now: float,
    selected_hours: int | None,
    started_now: bool,
) -> tuple[float, float]:
    gom = parsed.gift_o_mat
    if gom.state == "running":
        if gom.remaining_seconds > 0.0:
            ready_ts = eff_now + gom.remaining_seconds
            return ready_ts, gom.remaining_seconds
        if started_now and selected_hours in GIFT_O_MAT_DURATION_SECONDS:
            dur = GIFT_O_MAT_DURATION_SECONDS[int(selected_hours)]
            return eff_now + dur, dur
        prev_ready = safe_api_float(prev_gom.get("ready_ts"), 0.0)
        if prev_ready > eff_now:
            return prev_ready, max(0.0, prev_ready - eff_now)
        return eff_now + 600.0, 600.0
    if gom.state == "unavailable":
        return eff_now + 3600.0, 0.0
    return 0.0, 0.0


def _resolve_auto_credit_update(
    prev: Mapping[str, object],
    prev_gom: Mapping[str, object],
    parsed: ChristmasEventShopStatus,
    *,
    eff_now: float,
    started_now: bool,
    collected_now: bool,
) -> tuple[bool, str | None]:
    if collected_now or started_now:
        return False, None
    if str(prev_gom.get("state") or "").strip().lower() != "running":
        return False, None
    if parsed.gift_o_mat.state != "idle":
        return False, None
    prev_ready = safe_api_float(prev_gom.get("ready_ts"), 0.0)
    raw_prev_gifts = prev.get("gifts")
    prev_gifts: Mapping[str, object] = raw_prev_gifts if isinstance(raw_prev_gifts, Mapping) else {}
    raw_cycle_gifts = prev.get("cycle_start_gifts")
    cycle_gifts: Mapping[str, object] = raw_cycle_gifts if isinstance(raw_cycle_gifts, Mapping) else {}
    after_gifts = parsed.gifts or {}
    base_gifts: Mapping[str, object] = prev_gifts
    if after_gifts and not any(
        coerce_int(after_gifts.get(c), 0) > coerce_int(prev_gifts.get(c), 0) for c in GIFT_COLORS
    ):
        if cycle_gifts and any(
            coerce_int(after_gifts.get(c), 0) > coerce_int(cycle_gifts.get(c), 0) for c in GIFT_COLORS
        ):
            base_gifts = cycle_gifts
    gifts_increased = bool(
        after_gifts and any(coerce_int(after_gifts.get(c), 0) > coerce_int(base_gifts.get(c), 0) for c in GIFT_COLORS)
    )
    if not (gifts_increased or (prev_ready > 0.0 and eff_now >= prev_ready - 60.0)):
        return False, None
    delta_txt = format_gift_delta_text(base_gifts, after_gifts) if after_gifts else ""
    return True, (delta_txt or "Gift-O-Mat auto-credited")[:240]


def observe_event_shop_with_auto_credit(
    ctx: BridgeContext,
    html: object,
    *,
    state: GameState | None = None,
    now_ts: float | None = None,
    selected_hours: int | None = None,
    started_now: bool = False,
    collected_now: bool = False,
    reward_text: str | None = None,
) -> tuple[dict[str, object] | None, str | None]:
    """Observe `internalEventShop` HTML and detect running->idle Gift-O-Mat auto-credit transitions."""
    if not isinstance(html, str) or not is_confirmed_event_shop_html(html):
        return None, None
    eff_now = resolve_bridge_now_wall(ctx, state if state is not None else ctx.last_state, now_ts)
    prev = load_christmas_event_meta(ctx, now_ts=eff_now)
    raw_gom = prev.get("gift_o_mat")
    prev_gom: Mapping[str, object] = raw_gom if isinstance(raw_gom, Mapping) else {}
    parsed = parse_christmas_event_shop(html)
    ready_ts, rem_s = _compute_ready_ts(
        parsed, prev_gom, eff_now=eff_now, selected_hours=selected_hours, started_now=started_now
    )
    auto_credited, auto_reward = _resolve_auto_credit_update(
        prev,
        prev_gom,
        parsed,
        eff_now=eff_now,
        started_now=started_now,
        collected_now=collected_now,
    )
    prev_runs = max(0, coerce_int(prev_gom.get("runs_completed"), 0))
    eff_collected = collected_now or auto_credited
    eff_reward_txt = reward_text if reward_text is not None else (auto_reward if auto_credited else None)
    gom_block: dict[str, object] = {
        "state": parsed.gift_o_mat.state,
        "ready_ts": round(ready_ts, 3),
        "remaining_seconds": round(rem_s, 3),
        "selected_hours": selected_hours if selected_hours is not None else prev_gom.get("selected_hours"),
        "last_started_ts": round(eff_now, 3) if started_now else safe_api_float(prev_gom.get("last_started_ts"), 0.0),
        "last_collected_ts": (
            round(eff_now, 3) if eff_collected else safe_api_float(prev_gom.get("last_collected_ts"), 0.0)
        ),
        "last_reward_text": eff_reward_txt
        if eff_reward_txt is not None
        else str(prev_gom.get("last_reward_text") or ""),
        "runs_completed": prev_runs + 1 if eff_collected else prev_runs,
    }
    gc_payload = (
        {
            "target_name": parsed.global_collect.target_name,
            "max_amount": parsed.global_collect.max_amount,
            "already_collected": parsed.global_collect.already_collected,
            "selectable": {k: list(v) for k, v in parsed.global_collect.selectable_counts.items()},
        }
        if parsed.global_collect is not None
        else prev.get("global_collect")
    )
    offers_payload = [
        {
            "tier": o.tier,
            "tier_color": o.tier_color,
            "name": o.name,
            "cost": o.cost,
            "idx": o.idx,
            "input_id": o.input_id,
        }
        for o in parsed.offers
    ]
    next_gifts = parsed.gifts if parsed.gifts is not None else prev.get("gifts")
    updated: dict[str, object] = {
        "gifts": next_gifts,
        "gifts_seen_ts": round(eff_now, 3)
        if parsed.gifts is not None
        else safe_api_float(prev.get("gifts_seen_ts"), 0.0),
        "gift_o_mat": gom_block,
        "treasure_hunt": (
            {"weekly_count": parsed.treasure_hunt_count, "weekly_max": parsed.treasure_hunt_max}
            if parsed.treasure_hunt_max > 0
            else prev.get("treasure_hunt", {"weekly_count": 0, "weekly_max": 0})
        ),
        "global_collect": gc_payload,
        "offers": offers_payload if offers_payload else prev.get("offers", []),
        "shop_last_seen_ts": round(eff_now, 3),
        "last_error": "",
        "last_error_ts": 0.0,
    }
    raw_cycle = prev.get("cycle_start_gifts")
    if started_now and isinstance(next_gifts, Mapping):
        updated["cycle_start_gifts"] = dict(next_gifts)
    elif not eff_collected and isinstance(raw_cycle, Mapping):
        updated["cycle_start_gifts"] = dict(raw_cycle)
    for timer_key in CHRISTMAS_BUFF_TIMER_KEYS:
        if (t_val := safe_api_float(prev.get(timer_key), 0.0)) > 0.0:
            updated[timer_key] = t_val
    saved = save_christmas_event_meta(ctx, updated, ts=eff_now)
    return saved, (auto_reward if auto_credited else None)


def observe_event_shop_html(
    ctx: BridgeContext,
    html: object,
    *,
    state: GameState | None = None,
    now_ts: float | None = None,
    selected_hours: int | None = None,
    started_now: bool = False,
    collected_now: bool = False,
    reward_text: str | None = None,
) -> dict[str, object] | None:
    """Parse & persist Gift-O-Mat timer/state, 4-color gifts, treasure hunt, globalCollect, and shop catalog."""
    saved, _ = observe_event_shop_with_auto_credit(
        ctx,
        html,
        state=state,
        now_ts=now_ts,
        selected_hours=selected_hours,
        started_now=started_now,
        collected_now=collected_now,
        reward_text=reward_text,
    )
    return saved


def _build_christmas_status(
    ctx: BridgeContext,
    st: Mapping[str, object],
    *,
    now_ts: float,
    sanitize: bool = True,
) -> dict[str, object]:
    enabled = bool(ctx.strategy_config.christmas_gift_o_mat_auto)
    adv_mem = get_advent_calendar_mem_status(ctx, now_ts=now_ts, sanitize=False)
    event_hint = bool(adv_mem.get("header_event_shop_present") or adv_mem.get("calendar_present"))
    daily_bonus = bool(adv_mem.get("daily_login_bonus_present"))
    due = is_gift_o_mat_due(st, enabled=enabled, event_active_hint=event_hint, now_ts=now_ts) and not daily_bonus
    raw_gifts, raw_gom, raw_th, raw_gc = (
        st.get("gifts"),
        st.get("gift_o_mat"),
        st.get("treasure_hunt"),
        st.get("global_collect"),
    )
    gifts: Mapping[str, object] = raw_gifts if isinstance(raw_gifts, Mapping) else {}
    gom_map: Mapping[str, object] = raw_gom if isinstance(raw_gom, Mapping) else {}
    th_map: Mapping[str, object] = raw_th if isinstance(raw_th, Mapping) else {}
    gc_map: Mapping[str, object] = raw_gc if isinstance(raw_gc, Mapping) else {}
    raw_offers = st.get("offers")
    offers_list = (
        list(raw_offers) if isinstance(raw_offers, Sequence) and not isinstance(raw_offers, (str, bytes)) else []
    )
    payload: dict[str, object] = {
        "enabled": enabled,
        "configured_hours": int(ctx.strategy_config.christmas_gift_o_mat_hours),
        "due": due,
        "gifts": dict(gifts),
        "gifts_summary": format_gift_balances_summary(gifts),
        "gifts_seen_ts": st.get("gifts_seen_ts", 0.0),
        "gift_o_mat": dict(gom_map),
        "treasure_hunt": dict(th_map),
        "global_collect": dict(gc_map),
        "offers": offers_list,
        "offers_count": len(offers_list),
        "shop_last_seen_ts": st.get("shop_last_seen_ts", 0.0),
        "last_error": st.get("last_error", ""),
        "last_error_ts": st.get("last_error_ts", 0.0),
    }
    for timer_key in CHRISTMAS_BUFF_TIMER_KEYS:
        if (t_val := safe_api_float(st.get(timer_key), 0.0)) > 0.0:
            payload[timer_key] = t_val
    return sanitize_json_dict(payload) if sanitize else payload


def has_christmas_mem_status(ctx: BridgeContext) -> bool:
    """Return True when `ctx` holds an in-memory Christmas Event observation."""
    return ctx in _CHRISTMAS_MEM


def get_christmas_event_mem_status(
    ctx: BridgeContext, *, now_ts: float | None = None, sanitize: bool = True
) -> dict[str, object]:
    """Return zero-DB in-memory Christmas Event status for lock-free `/bot_status`."""
    eff_now = resolve_bridge_now_wall(ctx, ctx.last_state, now_ts)
    st = normalize_christmas_event_state(_CHRISTMAS_MEM.get(ctx), now_ts=eff_now)
    return _build_christmas_status(ctx, st, now_ts=eff_now, sanitize=sanitize)


def get_christmas_event_status(ctx: BridgeContext, *, now_ts: float | None = None) -> dict[str, object]:
    """Return Christmas Event & Gift-O-Mat status loaded from PostgreSQL `meta`/memory."""
    eff_now = resolve_bridge_now_wall(ctx, ctx.last_state, now_ts)
    st = load_christmas_event_meta(ctx, now_ts=eff_now)
    return _build_christmas_status(ctx, st, now_ts=eff_now, sanitize=True)


__all__ = [
    "get_christmas_event_mem_status",
    "get_christmas_event_status",
    "has_christmas_mem_status",
    "load_christmas_event_meta",
    "observe_christmas_client_snapshot",
    "observe_christmas_gifts_dict",
    "observe_christmas_header_html",
    "observe_event_shop_html",
    "observe_event_shop_with_auto_credit",
    "save_christmas_event_meta",
]
