"""Cached read-only aggregation of historical Gold Market & Christmas Shop purchases for `/dashboard`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import logging
import threading
import time
from weakref import WeakKeyDictionary

from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._gold_shop_state import get_gold_shop_status
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_int

_LOGGER = logging.getLogger(__name__)
GOLD_MARKET_BOUGHT_KIND: str = "gold_market_bought"
CHRISTMAS_SHOP_BOUGHT_KIND: str = "christmas_shop_bought"
_SHOP_EVENT_KINDS: tuple[str, str] = (GOLD_MARKET_BOUGHT_KIND, CHRISTMAS_SHOP_BOUGHT_KIND)
_SHOP_EVENTS_LIMIT: int = 20_000
_CACHE_TTL_S: float = 60.0


@dataclass(frozen=True)
class _ShopPurchaseSnapshot:
    db_token: object
    loaded_mono: float
    gold_rows: tuple[tuple[int, str, int, int], ...]  # (idx, norm_name, amount, total_cost)
    xmas_by_key: dict[tuple[int, int], tuple[int, int, int]]  # (tier, idx) -> (count, orders, cost)


_EMPTY_SNAPSHOT = _ShopPurchaseSnapshot(db_token=None, loaded_mono=0.0, gold_rows=(), xmas_by_key={})
_CACHE_LOCK = threading.Lock()
_CACHE_BY_CTX: WeakKeyDictionary[BridgeContext, _ShopPurchaseSnapshot] = WeakKeyDictionary()


def _normalize_offer_name(raw: object) -> str:
    return " ".join(str(raw or "").strip().lower().split())


def invalidate_shop_purchase_counts(ctx: BridgeContext) -> None:
    """Clear per-context cached shop purchase counts immediately after a live purchase."""
    with _CACHE_LOCK:
        try:
            _CACHE_BY_CTX.pop(ctx, None)
        except TypeError:
            pass


def _aggregate_shop_events(
    raw_events: Sequence[object],
) -> tuple[tuple[tuple[int, str, int, int], ...], dict[tuple[int, int], tuple[int, int, int]]]:
    gold_rows: list[tuple[int, str, int, int]] = []
    xmas_acc: dict[tuple[int, int], list[int]] = {}
    for row in raw_events:
        if not isinstance(row, Mapping):
            continue
        kind = str(row.get("kind") or "").strip().lower()
        raw_det = row.get("details")
        if not isinstance(raw_det, Mapping):
            continue
        raw_amt = raw_det.get("amount")
        amt = 1 if raw_amt is None else max(0, safe_api_int(raw_amt, 0))
        if amt <= 0:
            continue
        cost = max(0, safe_api_int(raw_det.get("total_cost"), 0))
        if kind == GOLD_MARKET_BOUGHT_KIND:
            idx = safe_api_int(raw_det.get("idx"), -1)
            norm_name = _normalize_offer_name(raw_det.get("offer_name") or raw_det.get("name"))
            if idx >= 0 or norm_name:
                gold_rows.append((idx, norm_name, amt, cost))
        elif kind == CHRISTMAS_SHOP_BOUGHT_KIND:
            tier, idx = safe_api_int(raw_det.get("tier"), 0), safe_api_int(raw_det.get("idx"), -1)
            if tier <= 0 or idx < 0:
                continue
            bucket = xmas_acc.setdefault((tier, idx), [0, 0, 0])
            bucket[0] += amt
            bucket[1] += 1
            bucket[2] += cost
    return tuple(gold_rows), {k: (v[0], v[1], v[2]) for k, v in xmas_acc.items()}


def _load_shop_purchase_snapshot(ctx: BridgeContext) -> _ShopPurchaseSnapshot:
    if ctx.db is None:
        return _EMPTY_SNAPSHOT
    try:
        tok: object = ctx.db_total_changes_token()
    except BRIDGE_RUNTIME_ERRORS:
        tok = None
    now_mono = time.monotonic()
    with _CACHE_LOCK:
        try:
            cached = _CACHE_BY_CTX.get(ctx)
        except TypeError:
            cached = None
        if cached is not None and cached.db_token == tok and (now_mono - cached.loaded_mono) < _CACHE_TTL_S:
            return cached
    try:
        raw_events = ctx.db.get_runtime_events(kinds=_SHOP_EVENT_KINDS, limit=_SHOP_EVENTS_LIMIT)
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.debug("Failed loading shop purchase events from runtime_events", exc_info=True)
        return _EMPTY_SNAPSHOT
    if not isinstance(raw_events, Sequence) or isinstance(raw_events, (str, bytes)):
        return _EMPTY_SNAPSHOT
    gold_rows, xmas_by_key = _aggregate_shop_events(raw_events)
    snap = _ShopPurchaseSnapshot(tok, time.monotonic(), gold_rows, xmas_by_key)
    with _CACHE_LOCK:
        try:
            _CACHE_BY_CTX[ctx] = snap
        except TypeError:
            pass
    return snap


def _match_gold_offer_pos(
    ev_idx: int,
    ev_norm: str,
    by_exact: Mapping[tuple[int, str], int],
    by_idx: Mapping[int, int],
    by_idx_empty: Mapping[int, int],
    by_name: Mapping[str, int],
) -> int | None:
    if ev_idx >= 0 and ev_norm and (pos := by_exact.get((ev_idx, ev_norm))) is not None:
        return pos
    if ev_idx >= 0:
        if not ev_norm and ev_idx in by_idx:
            return by_idx[ev_idx]
        if ev_idx in by_idx_empty:
            return by_idx_empty[ev_idx]
    return by_name.get(ev_norm) if ev_norm else None


def enrich_gold_shop_offers_with_purchases(ctx: BridgeContext, gold_shop: Mapping[str, object]) -> dict[str, object]:
    """Attach `bought_count`, `bought_orders`, and `bought_gold` to non-forbidden Gold Market offers."""
    out = dict(gold_shop)
    raw_offers = gold_shop.get("offers")
    if not isinstance(raw_offers, Sequence) or isinstance(raw_offers, (str, bytes)) or len(raw_offers) == 0:
        return out
    snap = _load_shop_purchase_snapshot(ctx)
    by_exact: dict[tuple[int, str], int] = {}
    by_idx: dict[int, int] = {}
    by_idx_empty: dict[int, int] = {}
    by_name: dict[str, int] = {}
    totals: list[list[int]] = [[0, 0, 0] for _ in raw_offers]
    for pos, raw_offer in enumerate(raw_offers):
        if not isinstance(raw_offer, Mapping) or bool(raw_offer.get("forbidden")):
            continue
        offer_idx = safe_api_int(raw_offer.get("idx"), -1)
        offer_norm = _normalize_offer_name(raw_offer.get("name"))
        if offer_idx >= 0:
            by_idx.setdefault(offer_idx, pos)
            if offer_norm:
                by_exact.setdefault((offer_idx, offer_norm), pos)
            else:
                by_idx_empty.setdefault(offer_idx, pos)
        if offer_norm:
            by_name.setdefault(offer_norm, pos)
    for ev_idx, ev_norm, amt, cost in snap.gold_rows:
        if (m_pos := _match_gold_offer_pos(ev_idx, ev_norm, by_exact, by_idx, by_idx_empty, by_name)) is not None:
            totals[m_pos][0] += amt
            totals[m_pos][1] += 1
            totals[m_pos][2] += cost
    offers_out: list[object] = []
    for pos, raw_offer in enumerate(raw_offers):
        if not isinstance(raw_offer, Mapping):
            offers_out.append(raw_offer)
            continue
        cnt, ord_cnt, gold_spent = (0, 0, 0) if bool(raw_offer.get("forbidden")) else tuple(totals[pos])
        offers_out.append({**raw_offer, "bought_count": cnt, "bought_orders": ord_cnt, "bought_gold": gold_spent})
    out["offers"] = offers_out
    return out


def enrich_christmas_offers_with_purchases(
    ctx: BridgeContext, christmas_event: Mapping[str, object]
) -> dict[str, object]:
    """Attach `bought_count`, `bought_orders`, and `bought_cost` matched by `(tier, idx)` to Event Shop offers."""
    out = dict(christmas_event)
    raw_offers = christmas_event.get("offers")
    if not isinstance(raw_offers, Sequence) or isinstance(raw_offers, (str, bytes)) or len(raw_offers) == 0:
        return out
    snap = _load_shop_purchase_snapshot(ctx)
    offers_out: list[object] = []
    for raw_offer in raw_offers:
        if not isinstance(raw_offer, Mapping):
            offers_out.append(raw_offer)
            continue
        tier, idx = safe_api_int(raw_offer.get("tier"), 0), safe_api_int(raw_offer.get("idx"), -1)
        tot = snap.xmas_by_key.get((tier, idx)) if (tier > 0 and idx >= 0) else None
        offers_out.append(
            {
                **raw_offer,
                "bought_count": tot[0] if tot is not None else 0,
                "bought_orders": tot[1] if tot is not None else 0,
                "bought_cost": tot[2] if tot is not None else 0,
            }
        )
    out["offers"] = offers_out
    return out


def get_enriched_gold_shop_status(ctx: BridgeContext) -> dict[str, object]:
    """Return `gold_shop` status enriched with historical purchase counts for `/dashboard`."""
    return enrich_gold_shop_offers_with_purchases(ctx, get_gold_shop_status(ctx))


__all__ = [
    "CHRISTMAS_SHOP_BOUGHT_KIND",
    "GOLD_MARKET_BOUGHT_KIND",
    "enrich_christmas_offers_with_purchases",
    "enrich_gold_shop_offers_with_purchases",
    "get_enriched_gold_shop_status",
    "invalidate_shop_purchase_counts",
]
