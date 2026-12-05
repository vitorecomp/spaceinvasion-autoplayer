"""Typed API payload dataclasses for `internalGoldShop` status, chests, and Gold Market purchases."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import ClassVar

from backend.runtime.api.payloads._meta import OPT


@dataclass(frozen=True)
class GoldShopOfferData:
    """Single read-only Gold Market offer entry."""

    _ts_open_record: ClassVar[bool] = True

    name: str = field(default="", metadata=OPT)
    cost: int = field(default=0, metadata=OPT)
    idx: int = field(default=0, metadata=OPT)
    input_id: str = field(default="", metadata=OPT)
    tier: int = field(default=0, metadata=OPT)
    forbidden: bool = field(default=False, metadata=OPT)
    bought_count: int = field(default=0, metadata=OPT)
    bought_orders: int = field(default=0, metadata=OPT)
    bought_gold: int = field(default=0, metadata=OPT)


@dataclass(frozen=True)
class GoldShopTreasureHuntData:
    """Weekly Treasure Chests counter (`count / max`)."""

    _ts_open_record: ClassVar[bool] = True

    count: int = field(default=0, metadata=OPT)
    max: int = field(default=0, metadata=OPT)


@dataclass(frozen=True)
class GoldShopStatusPayload:
    """Persisted `internalGoldShop` chests, balance, and Market offers status exposed on `/bot_status`."""

    _ts_open_record: ClassVar[bool] = True

    gold_balance: int | None = field(default=None, metadata=OPT)
    gold_seen_ts: float = field(default=0.0, metadata=OPT)
    shop_last_seen_ts: float = field(default=0.0, metadata=OPT)
    unopened_chests: int = field(default=0, metadata=OPT)
    loot_batches: list[int] = field(default_factory=list, metadata=OPT)
    treasure_hunt: GoldShopTreasureHuntData = field(default_factory=GoldShopTreasureHuntData, metadata=OPT)
    offers: list[GoldShopOfferData] = field(default_factory=list, metadata=OPT)
    text_excerpt: str = field(default="", metadata=OPT)
    auto_open_last_ts: float = field(default=0.0, metadata=OPT)
    auto_spend_last_ts: float = field(default=0.0, metadata=OPT)
    last_error: str = field(default="", metadata=OPT)
    last_error_ts: float = field(default=0.0, metadata=OPT)


@dataclass(frozen=True)
class OpenGoldChestsResponse:
    """Response payload for `open_gold_chests`."""

    _ts_open_record: ClassVar[bool] = True

    ok: bool = True
    command: str = field(default="open_gold_chests", metadata=OPT)
    dry_run: bool = field(default=True, metadata=OPT)
    executed: bool = field(default=False, metadata=OPT)
    deferred: bool = field(default=False, metadata=OPT)
    would_open: bool = field(default=False, metadata=OPT)
    batch_size: int = field(default=1, metadata=OPT)
    chests_before: int = field(default=0, metadata=OPT)
    chests_after: int = field(default=0, metadata=OPT)
    gold_before: int = field(default=0, metadata=OPT)
    gold_after: int = field(default=0, metadata=OPT)
    blocked_reason: str = field(default="", metadata=OPT)
    reason: str = field(default="", metadata=OPT)
    error: str = field(default="", metadata=OPT)
    status: GoldShopStatusPayload = field(default_factory=GoldShopStatusPayload, metadata=OPT)


@dataclass(frozen=True)
class BuyGoldMarketOfferResponse:
    """Response payload for `buy_gold_market_offer`."""

    _ts_open_record: ClassVar[bool] = True

    ok: bool = True
    command: str = field(default="buy_gold_market_offer", metadata=OPT)
    dry_run: bool = field(default=True, metadata=OPT)
    executed: bool = field(default=False, metadata=OPT)
    deferred: bool = field(default=False, metadata=OPT)
    would_buy: bool = field(default=False, metadata=OPT)
    idx: int = field(default=0, metadata=OPT)
    amount: int = field(default=1, metadata=OPT)
    offer_name: str = field(default="", metadata=OPT)
    unit_cost: int = field(default=0, metadata=OPT)
    total_cost: int = field(default=0, metadata=OPT)
    gold_before: int = field(default=0, metadata=OPT)
    gold_after: int = field(default=0, metadata=OPT)
    modal_item: str = field(default="", metadata=OPT)
    modal_price: str = field(default="", metadata=OPT)
    blocked_reason: str = field(default="", metadata=OPT)
    reason: str = field(default="", metadata=OPT)
    error: str = field(default="", metadata=OPT)
    status: GoldShopStatusPayload = field(default_factory=GoldShopStatusPayload, metadata=OPT)


__all__ = [
    "BuyGoldMarketOfferResponse",
    "GoldShopOfferData",
    "GoldShopStatusPayload",
    "GoldShopTreasureHuntData",
    "OpenGoldChestsResponse",
]
