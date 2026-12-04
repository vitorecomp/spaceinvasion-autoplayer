"""Typed API payload dataclasses for Christmas Event & Gift-O-Mat status."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import ClassVar

from backend.runtime.api.payloads._meta import OPT


@dataclass(frozen=True)
class ChristmasGiftCountsData:
    """Four-color Christmas gift balances parsed from the top header bar."""

    _ts_open_record: ClassVar[bool] = True

    green: int = field(default=0, metadata=OPT)
    blue: int = field(default=0, metadata=OPT)
    yellow: int = field(default=0, metadata=OPT)
    red: int = field(default=0, metadata=OPT)


@dataclass(frozen=True)
class GiftOMatStatusData:
    """Persisted Gift-O-Mat state machine status (`idle`, `running`, `ready`, `unknown`)."""

    _ts_open_record: ClassVar[bool] = True

    state: str = field(default="unknown", metadata=OPT)
    ready_ts: float = field(default=0.0, metadata=OPT)
    remaining_seconds: float = field(default=0.0, metadata=OPT)
    selected_hours: int | None = field(default=None, metadata=OPT)
    last_started_ts: float = field(default=0.0, metadata=OPT)
    last_collected_ts: float = field(default=0.0, metadata=OPT)
    last_reward_text: str = field(default="", metadata=OPT)
    runs_completed: int = field(default=0, metadata=OPT)


@dataclass(frozen=True)
class TreasureHuntProgressData:
    """Weekly Treasure Hunt gift collection progress (`count / max`)."""

    _ts_open_record: ClassVar[bool] = True

    weekly_count: int = field(default=0, metadata=OPT)
    weekly_max: int = field(default=0, metadata=OPT)


@dataclass(frozen=True)
class GlobalCollectCatalogData:
    """Read-only Event Shop global collection progress & gift contribution dropdown counts."""

    _ts_open_record: ClassVar[bool] = True

    target_name: str = field(default="", metadata=OPT)
    max_amount: int = field(default=0, metadata=OPT)
    already_collected: int = field(default=0, metadata=OPT)
    selectable: dict[str, list[int]] = field(default_factory=dict, metadata=OPT)


@dataclass(frozen=True)
class EventShopOfferData:
    """Single read-only Event Shop `buy_pack` offer row."""

    _ts_open_record: ClassVar[bool] = True

    tier: int = field(default=0, metadata=OPT)
    tier_color: str = field(default="", metadata=OPT)
    name: str = field(default="", metadata=OPT)
    cost: int = field(default=0, metadata=OPT)
    idx: int = field(default=0, metadata=OPT)
    input_id: str = field(default="", metadata=OPT)
    bought_count: int = field(default=0, metadata=OPT)
    bought_orders: int = field(default=0, metadata=OPT)
    bought_cost: int = field(default=0, metadata=OPT)


@dataclass(frozen=True)
class ChristmasEventStatusPayload:
    """Aggregate read-only Christmas Event state exposed on `/bot_status` and `/dashboard`."""

    _ts_open_record: ClassVar[bool] = True

    enabled: bool = field(default=True, metadata=OPT)
    configured_hours: int = field(default=2, metadata=OPT)
    due: bool = field(default=False, metadata=OPT)
    gifts: ChristmasGiftCountsData = field(default_factory=ChristmasGiftCountsData, metadata=OPT)
    gifts_summary: str = field(default="", metadata=OPT)
    gifts_seen_ts: float = field(default=0.0, metadata=OPT)
    gift_o_mat: GiftOMatStatusData = field(default_factory=GiftOMatStatusData, metadata=OPT)
    treasure_hunt: TreasureHuntProgressData = field(default_factory=TreasureHuntProgressData, metadata=OPT)
    global_collect: GlobalCollectCatalogData = field(default_factory=GlobalCollectCatalogData, metadata=OPT)
    offers: list[EventShopOfferData] = field(default_factory=list, metadata=OPT)
    offers_count: int = field(default=0, metadata=OPT)
    shop_last_seen_ts: float = field(default=0.0, metadata=OPT)
    last_error: str = field(default="", metadata=OPT)
    last_error_ts: float = field(default=0.0, metadata=OPT)
    faster_flights_until_ts: float = field(default=0.0, metadata=OPT)
    inactive_farmer_until_ts: float = field(default=0.0, metadata=OPT)
    auto_spend_last_ts: float = field(default=0.0, metadata=OPT)


__all__ = [
    "ChristmasEventStatusPayload",
    "ChristmasGiftCountsData",
    "EventShopOfferData",
    "GiftOMatStatusData",
    "GlobalCollectCatalogData",
    "TreasureHuntProgressData",
]
