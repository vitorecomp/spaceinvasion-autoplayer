"""Typed API payload dataclasses for `/dashboard` Imperial starbase program telemetry."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from backend.runtime.api.payloads._meta import OPT


@dataclass(frozen=True)
class StarbaseShipyardQueueData:
    """Per-shipyard Imperial starbase queue horizon telemetry for `/dashboard`."""

    planet_id: int = field(default=0, metadata=OPT)
    coords: str = field(default="", metadata=OPT)
    is_hub: bool = field(default=False, metadata=OPT)
    b9: int = field(default=0, metadata=OPT)
    b17: int = field(default=0, metadata=OPT)
    queued_s16: int = field(default=0, metadata=OPT)
    queued_hours: float = field(default=0.0, metadata=OPT)
    horizon_hours: float = field(default=12.0, metadata=OPT)


@dataclass(frozen=True)
class StarbaseStatusData:
    """Imperial starbase construction program snapshot for `/dashboard` and `/bot_status`."""

    docked: int = field(default=0, metadata=OPT)
    in_flight: int = field(default=0, metadata=OPT)
    owned: int = field(default=0, metadata=OPT)
    queued: int = field(default=0, metadata=OPT)
    hub_planet_id: int | None = field(default=None, metadata=OPT)
    hub_b9: int = field(default=0, metadata=OPT)
    phase: Literal["factory", "squadron", "sink", "waiting_research"] | str = field(
        default="waiting_research", metadata=OPT
    )
    horizon_hours: float = field(default=12.0, metadata=OPT)
    queued_hours: float = field(default=0.0, metadata=OPT)
    shipyards: list[StarbaseShipyardQueueData] = field(default_factory=list, metadata=OPT)
    account_end_utc: str = field(default="", metadata=OPT)
    end_hours_left: float | None = field(default=None, metadata=OPT)
    expected_starbases_at_end: int | None = field(default=None, metadata=OPT)


@dataclass(frozen=True)
class PadReserveResourcesData:
    """Resource bundle stored for one component of a hub pad reserve."""

    pig_iron: int = field(default=0, metadata=OPT)
    metal: int = field(default=0, metadata=OPT)
    kryptonite: int = field(default=0, metadata=OPT)
    spice: int = field(default=0, metadata=OPT)


@dataclass(frozen=True)
class PadReserveData:
    """Hub standing-save pad reserve breakdown (`working`, `manual_queue`, `research`, `total`)."""

    planet_id: int | None = field(default=None, metadata=OPT)
    planet_coords: str = field(default="", metadata=OPT)
    flight_seconds: float = field(default=0.0, metadata=OPT)
    has_standing_save: bool = field(default=False, metadata=OPT)
    working: PadReserveResourcesData = field(default_factory=PadReserveResourcesData, metadata=OPT)
    manual_queue: PadReserveResourcesData = field(default_factory=PadReserveResourcesData, metadata=OPT)
    research: PadReserveResourcesData = field(default_factory=PadReserveResourcesData, metadata=OPT)
    other: PadReserveResourcesData = field(default_factory=PadReserveResourcesData, metadata=OPT)
    total: PadReserveResourcesData = field(default_factory=PadReserveResourcesData, metadata=OPT)
