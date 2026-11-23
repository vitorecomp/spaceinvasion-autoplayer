"""Typed API payload dataclasses for operator Alien Wave commands (`alien_wave_setup`, `alien_explore`)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import ClassVar

from backend.runtime.api.payloads._meta import OPT
from backend.runtime.api.payloads.state import PlannedActionData


@dataclass(frozen=True)
class AlienShipOptionData:
    """One selectable ship row parsed from `internalAlien`."""

    ship_id: int
    name: str
    available: int
    power_per_ship: int
    selected: int = 0
    min_count: int = 0


@dataclass(frozen=True)
class AlienWavePageData:
    """Parsed Alien Wave status and ship roster from `internalAlien`."""

    fleet_assembled: bool
    wave_window: str = ""
    time_left: str = ""
    time_left_seconds: int | None = None
    mypower: float = 0.0
    current_fleet_strength: int = 0
    current_fleet_strength_text: str | None = None
    available_fleet_strength_text: str | None = None
    ships: list[AlienShipOptionData] = field(default_factory=list)
    page_text: str = ""


@dataclass(frozen=True)
class AlienWaveSetupResponse:
    """API response envelope returned by `alien_wave_setup`."""

    _ts_open_record: ClassVar[bool] = True

    ok: bool
    command: str
    executed: bool
    validated: bool
    validation_error: str | None = field(default=None, metadata=OPT)
    dry_run: bool = field(default=True, metadata=OPT)
    message: str = field(default="", metadata=OPT)
    action: PlannedActionData | None = field(default=None, metadata=OPT)
    next_action: PlannedActionData | None = field(default=None, metadata=OPT)
    parsed: AlienWavePageData | None = field(default=None, metadata=OPT)
    planned_counts: dict[str, int] = field(default_factory=dict, metadata=OPT)
    total_power: int = field(default=0, metadata=OPT)
    total_cargo_room: int = field(default=0, metadata=OPT)
    unused_power: float = field(default=0.0, metadata=OPT)
    html: str | None = field(default=None, metadata=OPT)


@dataclass(frozen=True)
class AlienExploreLinkCandidate:
    """Candidate link on an explored Alien Wave page."""

    index: int
    text: str
    href: str
    onclick: str
    title: str
    matched: bool
    refused: bool
    refuse_reason: str | None = field(default=None, metadata=OPT)


@dataclass(frozen=True)
class AlienExploreFormCandidate:
    """Candidate form on an explored Alien Wave page."""

    index: int
    id: str
    action: str
    method: str
    inputs: dict[str, str]
    matched: bool
    refused: bool
    refuse_reason: str | None = field(default=None, metadata=OPT)


@dataclass(frozen=True)
class AlienExploreButtonCandidate:
    """Visible button candidate on an explored Alien Wave page."""

    index: int
    id: str
    name: str
    text: str
    onclick: str
    title: str
    form_id: str
    refused: bool
    refuse_reason: str | None = field(default=None, metadata=OPT)


@dataclass(frozen=True)
class AlienExploreResponse:
    """API response envelope returned by `alien_explore`."""

    _ts_open_record: ClassVar[bool] = True

    ok: bool
    command: str
    executed: bool
    dry_run: bool
    page: str
    url: str = field(default="", metadata=OPT)
    message: str = field(default="", metadata=OPT)
    matched_count: int = field(default=0, metadata=OPT)
    links: list[AlienExploreLinkCandidate] = field(default_factory=list, metadata=OPT)
    forms: list[AlienExploreFormCandidate] = field(default_factory=list, metadata=OPT)
    buttons: list[AlienExploreButtonCandidate] = field(default_factory=list, metadata=OPT)
    html: str | None = field(default=None, metadata=OPT)
    page_text: str | None = field(default=None, metadata=OPT)
    is_fleet_dispatch: bool = field(default=False, metadata=OPT)
    confirm_accepted: bool = field(default=False, metadata=OPT)
    confirm_dismissed: bool = field(default=False, metadata=OPT)
    confirm_text: str | None = field(default=None, metadata=OPT)
