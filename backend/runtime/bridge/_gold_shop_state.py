"""Non-browser Gold Shop inspection state and zero-extra-view header `#pump` balance persistence."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import logging
import threading
import time
from typing import Protocol, runtime_checkable
from weakref import WeakKeyDictionary

from backend.core.coercion import coerce_int
from backend.core.model import GameState
from backend.core.redaction import redact_text
from backend.parsing.gold_shop import parse_gold_event_shop, parse_header_gold_balance
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._db_token_scope import load_meta_json_cached
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_float, sanitize_json_dict
from backend.runtime.bridge._hostile_lifecycle import resolve_bridge_now_wall
from backend.runtime.bridge.universe_guard import is_universe_mismatch_blocked

_LOGGER = logging.getLogger(__name__)
GOLD_SHOP_META_KEY: str = "gold_shop_state"
_MAX_OFFERS: int = 40
_MAX_EXCERPT_CHARS: int = 1500

_GOLD_LOCK = threading.Lock()
_GOLD_MEM: WeakKeyDictionary[object, dict[str, object]] = WeakKeyDictionary()


@runtime_checkable
class _HasDbProto(Protocol):
    db: object


@runtime_checkable
class _HasSaveMetaProto(Protocol):
    def save_meta_json(self, key: str, value: object, *, ts: float | None = None) -> object: ...


@runtime_checkable
class _HasLastStateProto(Protocol):
    last_state: GameState | None


def _ctx_db(ctx: object) -> object:
    return ctx.db if isinstance(ctx, _HasDbProto) else None


def _ctx_last_state(ctx: object, state: GameState | None) -> GameState | None:
    if state is not None:
        return state
    return ctx.last_state if isinstance(ctx, _HasLastStateProto) else None


def _mem_get(ctx: object) -> dict[str, object] | None:
    try:
        with _GOLD_LOCK:
            return _GOLD_MEM.get(ctx)
    except TypeError:
        return None


def _mem_set(ctx: object, payload: dict[str, object]) -> None:
    try:
        with _GOLD_LOCK:
            _GOLD_MEM[ctx] = dict(payload)
    except TypeError:
        return None


def _normalize_offer(raw: object) -> dict[str, object] | None:
    if not isinstance(raw, Mapping):
        return None
    name = redact_text(" ".join(str(raw.get("name") or "").split()))[:160]
    if not name:
        return None
    return {
        "name": name,
        "cost": max(0, coerce_int(raw.get("cost"), 0)),
        "idx": max(0, coerce_int(raw.get("idx"), 0)),
        "input_id": redact_text(str(raw.get("input_id") or "").strip())[:64],
        "tier": max(0, coerce_int(raw.get("tier"), 0)),
        "forbidden": bool(raw.get("forbidden", False)),
    }


def normalize_gold_shop_state(raw: object) -> dict[str, object]:
    """Normalize `gold_shop_state` JSON into canonical sanitized fields."""
    src = raw if isinstance(raw, Mapping) else {}
    raw_bal = src.get("gold_balance")
    gold_balance: int | None = (
        max(0, int(raw_bal)) if isinstance(raw_bal, int) and not isinstance(raw_bal, bool) else None
    )
    if gold_balance is None and isinstance(raw_bal, (float, str)) and str(raw_bal).strip().isdigit():
        gold_balance = max(0, coerce_int(raw_bal, 0))
    raw_th = src.get("treasure_hunt")
    th_map = raw_th if isinstance(raw_th, Mapping) else {}
    raw_offers = src.get("offers")
    offers: list[dict[str, object]] = []
    if isinstance(raw_offers, Sequence) and not isinstance(raw_offers, (str, bytes, bytearray)):
        for item in raw_offers[:_MAX_OFFERS]:
            norm = _normalize_offer(item)
            if norm is not None:
                offers.append(norm)
    return {
        "gold_balance": gold_balance,
        "gold_seen_ts": round(max(0.0, safe_api_float(src.get("gold_seen_ts"), 0.0)), 3),
        "shop_last_seen_ts": round(max(0.0, safe_api_float(src.get("shop_last_seen_ts"), 0.0)), 3),
        "treasure_hunt": {
            "count": max(0, coerce_int(th_map.get("count"), 0)),
            "max": max(0, coerce_int(th_map.get("max"), 0)),
        },
        "offers": offers,
        "text_excerpt": redact_text(str(src.get("text_excerpt") or ""))[:_MAX_EXCERPT_CHARS],
    }


def load_gold_shop_meta(ctx: BridgeContext) -> dict[str, object]:
    """Load `gold_shop_state` from PostgreSQL `meta` or per-bridge memory fallback."""
    if _ctx_db(ctx) is not None:
        try:
            raw = load_meta_json_cached(ctx, GOLD_SHOP_META_KEY)
            if raw is not None:
                st = normalize_gold_shop_state(raw)
                _mem_set(ctx, st)
                return st
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.debug("Failed loading %s meta", GOLD_SHOP_META_KEY, exc_info=True)
    return normalize_gold_shop_state(_mem_get(ctx))


def save_gold_shop_meta(
    ctx: BridgeContext,
    payload: Mapping[str, object],
    *,
    ts: float | None = None,
) -> dict[str, object]:
    """Persist sanitized `gold_shop_state` into memory and PostgreSQL `meta`."""
    eff_ts = safe_api_float(ts, time.time()) if ts is not None else time.time()
    clean = normalize_gold_shop_state(payload)
    _mem_set(ctx, clean)
    db = _ctx_db(ctx)
    if isinstance(db, _HasSaveMetaProto) and not is_universe_mismatch_blocked(ctx):
        try:
            db.save_meta_json(GOLD_SHOP_META_KEY, clean, ts=eff_ts)
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.warning("Failed persisting %s meta", GOLD_SHOP_META_KEY, exc_info=True)
    return clean


def observe_gold_header_html(
    ctx: BridgeContext,
    html: object,
    *,
    state: GameState | None = None,
    now_ts: float | None = None,
) -> dict[str, object] | None:
    """Extract and update header Gold balance (`#pump` / `autoevent=1`) with 0 extra page views."""
    balance = parse_header_gold_balance(html)
    if balance is None:
        return None
    eff_now = resolve_bridge_now_wall(ctx, _ctx_last_state(ctx, state), now_ts)
    prev = load_gold_shop_meta(ctx)
    updated = {**prev, "gold_balance": max(0, int(balance)), "gold_seen_ts": round(float(eff_now), 3)}
    changed = (
        prev.get("gold_balance") != updated["gold_balance"] or safe_api_float(prev.get("gold_seen_ts"), 0.0) <= 0.0
    )
    if changed:
        return save_gold_shop_meta(ctx, updated, ts=eff_now)
    clean_mem = normalize_gold_shop_state(updated)
    _mem_set(ctx, clean_mem)
    return clean_mem


def observe_gold_shop_html(
    ctx: BridgeContext,
    html: object,
    *,
    state: GameState | None = None,
    now_ts: float | None = None,
) -> dict[str, object] | None:
    """Persist read-only `internalEventShop&autoevent=1` inspection data onto `gold_shop_state`."""
    parsed = parse_gold_event_shop(html)
    if not parsed.page_present:
        observe_gold_header_html(ctx, html, state=state, now_ts=now_ts)
        return None
    eff_now = resolve_bridge_now_wall(ctx, _ctx_last_state(ctx, state), now_ts)
    prev = load_gold_shop_meta(ctx)
    bal = parsed.gold_balance if parsed.gold_balance is not None else prev.get("gold_balance")
    bal_ts = round(float(eff_now), 3) if parsed.gold_balance is not None else prev.get("gold_seen_ts", 0.0)
    updated: dict[str, object] = {
        "gold_balance": bal,
        "gold_seen_ts": bal_ts,
        "shop_last_seen_ts": round(float(eff_now), 3),
        "treasure_hunt": {
            "count": int(parsed.treasure_hunt_count),
            "max": int(parsed.treasure_hunt_max),
        },
        "offers": [
            {
                "name": o.name,
                "cost": o.cost,
                "idx": o.idx,
                "input_id": o.input_id,
                "tier": o.tier,
                "forbidden": o.forbidden,
            }
            for o in parsed.offers[:_MAX_OFFERS]
        ],
        "text_excerpt": parsed.text_excerpt,
    }
    return save_gold_shop_meta(ctx, updated, ts=eff_now)


def observe_nav_gold_html(
    ctx: BridgeContext,
    action: str,
    html: object,
    *,
    state: GameState | None = None,
    now_ts: float | None = None,
) -> bool:
    """Observe header Gold balance on any `navigate` page and full shop data on `internalGoldShop`."""
    if action == "internalGoldShop":
        return observe_gold_shop_html(ctx, html, state=state, now_ts=now_ts) is not None
    if parse_header_gold_balance(html) is None:
        return False
    prev_bal = load_gold_shop_meta(ctx).get("gold_balance")
    hdr = observe_gold_header_html(ctx, html, state=state, now_ts=now_ts)
    return hdr is not None and hdr.get("gold_balance") != prev_bal


def get_gold_shop_status(ctx: BridgeContext) -> dict[str, object]:
    """Return JSON-safe `gold_shop` status dictionary for `/bot_status`."""
    return sanitize_json_dict(load_gold_shop_meta(ctx))


__all__ = [
    "GOLD_SHOP_META_KEY",
    "get_gold_shop_status",
    "load_gold_shop_meta",
    "normalize_gold_shop_state",
    "observe_gold_header_html",
    "observe_gold_shop_html",
    "observe_nav_gold_html",
    "save_gold_shop_meta",
]
