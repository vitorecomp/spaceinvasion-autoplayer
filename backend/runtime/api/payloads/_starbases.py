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
class StarbaseValueWeightsData:
    """Metal-normalized resource weights for Starbase marginal-output valuation."""

    pig_iron: float = field(default=1.0, metadata=OPT)
    metal: float = field(default=1.0, metadata=OPT)
    kryptonite: float = field(default=1.0, metadata=OPT)
    spice: float = field(default=1.0, metadata=OPT)


@dataclass(frozen=True)
class StarbaseValueStatusData:
    """Live Starbase marginal-output resource valuation summary on `/dashboard`."""

    active: bool = field(default=False, metadata=OPT)
    weights: StarbaseValueWeightsData = field(default_factory=StarbaseValueWeightsData, metadata=OPT)
    smeltable_share: float = field(default=1.0, metadata=OPT)
    window_hours: float = field(default=168.0, metadata=OPT)
    binding_resource: str | None = field(default=None, metadata=OPT)
    reason: str | None = field(default=None, metadata=OPT)


@dataclass(frozen=True)
class StarbaseStatusData:
    """Imperial starbase construction program snapshot for `/dashboard` and `/bot_status`."""

    docked: int = field(default=0, metadata=OPT)
    in_flight: int = field(default=0, metadata=OPT)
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
