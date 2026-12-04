"""Typed API payload dataclasses for `internalUniverse` event calendar and non-rotation special events."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import ClassVar

from backend.runtime.api.payloads._meta import OPT


@dataclass(frozen=True)
class EventCalendarEntryData:
    """Single monthly rotation event week parsed from `internalUniverse`."""

    slug: str = field(default="", metadata=OPT)
    name: str = field(default="", metadata=OPT)
    start_date: str | None = field(default=None, metadata=OPT)
    end_date: str | None = field(default=None, metadata=OPT)
    active: bool = field(default=False, metadata=OPT)
    boost: bool = field(default=False, metadata=OPT)


@dataclass(frozen=True)
class SpecialEventItem:
    """Single non-rotation event parsed from `internalUniverse` (e.g. Outpost Invasion, Christmas)."""

    key: str = field(default="", metadata=OPT)
    name: str = field(default="", metadata=OPT)
    start_date: str | None = field(default=None, metadata=OPT)
    end_date: str | None = field(default=None, metadata=OPT)
    dates_text: str = field(default="", metadata=OPT)
    active: bool = field(default=False, metadata=OPT)
    boost: bool = field(default=False, metadata=OPT)


@dataclass(frozen=True)
class EventCalendarData:
    """Event calendar snapshot parsed from `internalUniverse`."""

    active_event: str | None = field(default=None, metadata=OPT)
    active_name: str | None = field(default=None, metadata=OPT)
    active_start: str | None = field(default=None, metadata=OPT)
    active_end: str | None = field(default=None, metadata=OPT)
    has_boost: bool = field(default=False, metadata=OPT)
    entries: list[EventCalendarEntryData] = field(default_factory=list, metadata=OPT)
    unknown_rows: list[str] = field(default_factory=list, metadata=OPT)
    special_events: list[SpecialEventItem] = field(default_factory=list, metadata=OPT)


@dataclass(frozen=True)
class UniverseStatusData:
    """Persisted daily planet-limit and event-calendar status parsed from `internalUniverse`."""

    day: str = field(default="", metadata=OPT)
    planet_limit: int | None = field(default=None, metadata=OPT)
    shop_extra: int | None = field(default=None, metadata=OPT)
    read_ts: float = field(default=0.0, metadata=OPT)
    event_calendar: EventCalendarData | None = field(default=None, metadata=OPT)


@dataclass(frozen=True)
class AdventCalendarStatusPayload:
    """Persisted Advent Calendar state exposed on `/dashboard` and `/bot_status`."""

    _ts_open_record: ClassVar[bool] = True

    enabled: bool = field(default=True, metadata=OPT)
    calendar_present: bool = field(default=False, metadata=OPT)
    openable_doors: list[int] = field(default_factory=list, metadata=OPT)
    opened_doors: list[int] = field(default_factory=list, metadata=OPT)
    pending_door: int | None = field(default=None, metadata=OPT)
    due: bool = field(default=False, metadata=OPT)
    header_event_shop_present: bool = field(default=False, metadata=OPT)
    daily_login_bonus_present: bool = field(default=False, metadata=OPT)
    last_opened_door: int | None = field(default=None, metadata=OPT)
    last_opened_day: str = field(default="", metadata=OPT)
    last_opened_ts: float = field(default=0.0, metadata=OPT)
    last_reward_text: str = field(default="", metadata=OPT)
    last_target_planet_id: int | None = field(default=None, metadata=OPT)
    last_target_coords: str = field(default="", metadata=OPT)
    last_seen_ts: float = field(default=0.0, metadata=OPT)
    last_error: str = field(default="", metadata=OPT)
    last_error_ts: float = field(default=0.0, metadata=OPT)


__all__ = [
    "AdventCalendarStatusPayload",
    "EventCalendarData",
    "EventCalendarEntryData",
    "SpecialEventItem",
    "UniverseStatusData",
]
