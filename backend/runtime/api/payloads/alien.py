"""Typed API payload dataclasses for operator Alien Wave commands (`alien_wave_setup`, `alien_explore`, `alien_scan`, `alien_attack`)."""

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
class AlienAssembledShipData:
    """One ship row from assembled `internalAlien` (`remaining / start`)."""

    ship_id: int
    name: str
    remaining: int
    start: int


@dataclass(frozen=True)
class AlienWavePageData:
    """Parsed Alien Wave status and ship roster from `internalAlien`."""

    fleet_assembled: bool
    wave_window: str = ""
    time_left: str = ""
    time_left_seconds: int | None = None
    mypower: float = 0.0
    start_fleet_strength: int | None = None
    current_fleet_strength: int = 0
    current_fleet_strength_text: str | None = None
    available_fleet_strength_text: str | None = None
    ships: list[AlienShipOptionData] = field(default_factory=list)
    page_text: str = ""
    attacks_used: int | None = None
    attacks_max: int | None = None
    emblems_looted: int | None = None
    emblems_max: int | None = None
    spice_looted: int | None = None
    spice_limit: int | None = None
    assembled_ships: list[AlienAssembledShipData] = field(default_factory=list)
    unassembled_explicit: bool = False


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


@dataclass(frozen=True)
class AlienScannerHoleData:
    """One Black Hole entry parsed from `internalAlienScan`."""

    hole_id: int
    galaxy: int
    system: int
    level_class: int | None
    required_power: int
    required_ships: dict[str, int]
    required_ship_ids: dict[str, int]
    reward_spice: int
    reward_emblems: int
    other_rewards: dict[str, int]


@dataclass(frozen=True)
class AlienScanResponse:
    """API response envelope returned by `alien_scan`."""

    _ts_open_record: ClassVar[bool] = True

    ok: bool
    command: str
    alien: AlienWavePageData | None = field(default=None, metadata=OPT)
    holes: list[AlienScannerHoleData] = field(default_factory=list, metadata=OPT)
    hole_count: int = field(default=0, metadata=OPT)


@dataclass(frozen=True)
class AlienExpectedRewardsData:
    """Expected rewards from a scanned Black Hole on the Galaxy map."""

    spice: int
    emblems: int
    other: dict[str, int]


@dataclass(frozen=True)
class AlienAttackResponse:
    """API response envelope returned by `alien_attack`."""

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
    origin_planet_id: int = field(default=0, metadata=OPT)
    origin_coords: str = field(default="", metadata=OPT)
    galaxy: int = field(default=0, metadata=OPT)
    system: int = field(default=0, metadata=OPT)
    hole_level: int | None = field(default=None, metadata=OPT)
    hole_keys: list[str] = field(default_factory=list, metadata=OPT)
    hole: dict[str, object] | None = field(default=None, metadata=OPT)
    my: dict[str, object] | None = field(default=None, metadata=OPT)
    issue: bool | str | None = field(default=None, metadata=OPT)
    planned_ships: dict[str, int] = field(default_factory=dict, metadata=OPT)
    planned_power: float = field(default=0.0, metadata=OPT)
    planned_capacity: int = field(default=0, metadata=OPT)
    expected_rewards: AlienExpectedRewardsData | None = field(default=None, metadata=OPT)
    invisible_attack: bool = field(default=False, metadata=OPT)
    last_alien_flight_error: str | None = field(default=None, metadata=OPT)
    att: bool | int | str | None = field(default=None, metadata=OPT)
    slot_free: bool | None = field(default=None, metadata=OPT)
    si_galaxy: int | None = field(default=None, metadata=OPT)
    si_sun: int | None = field(default=None, metadata=OPT)
    result_type: str | None = field(default=None, metadata=OPT)
    has_result: bool | None = field(default=None, metadata=OPT)
    has_position: bool | None = field(default=None, metadata=OPT)
    has_start_time: bool | None = field(default=None, metadata=OPT)
    result_galaxy: int | None = field(default=None, metadata=OPT)
    result_sun: int | None = field(default=None, metadata=OPT)
    result_keys: list[str] = field(default_factory=list, metadata=OPT)
    hole_type: str | None = field(default=None, metadata=OPT)
    si_hole_json: str | None = field(default=None, metadata=OPT)
    result_hole_json: str | None = field(default=None, metadata=OPT)
    hole_container_displayed: bool | None = field(default=None, metadata=OPT)
    polls: int | None = field(default=None, metadata=OPT)
    probe: bool = field(default=False, metadata=OPT)
    verdict: str | None = field(default=None, metadata=OPT)


@dataclass(frozen=True)
class AlienClassVerdictData:
    """One per-class eligibility verdict stored in `alien_status.class_verdicts`."""

    verdict: str = "blocked_other"
    issue: bool | str | None = None
    hole_level: int | None = None
    ts: float = 0.0


@dataclass(frozen=True)
class AlienStatusHoleData:
    """One persisted Black Hole entry in `alien_status.holes`."""

    hole_id: int
    galaxy: int
    system: int
    level_class: int | None
    required_power: int
    required_ships: dict[str, int]
    required_ship_ids: dict[str, int]
    reward_spice: int
    reward_emblems: int
    other_rewards: dict[str, int]
    attacked: bool = False


@dataclass(frozen=True)
class AlienStatusData:
    """Persisted Alien Wave status summary exposed on `/dashboard` and `/bot_status`."""

    _ts_open_record: ClassVar[bool] = True

    window: str = field(default="", metadata=OPT)
    time_left: str = field(default="", metadata=OPT)
    time_left_seconds: int | None = field(default=None, metadata=OPT)
    wave_active: bool = field(default=False, metadata=OPT)
    fleet_assembled: bool = field(default=False, metadata=OPT)
    strength_start: int | None = field(default=None, metadata=OPT)
    strength_current: int | None = field(default=None, metadata=OPT)
    attacks_used: int | None = field(default=None, metadata=OPT)
    attacks_max: int | None = field(default=None, metadata=OPT)
    emblems_looted: int | None = field(default=None, metadata=OPT)
    emblems_max: int | None = field(default=None, metadata=OPT)
    spice_looted: int | None = field(default=None, metadata=OPT)
    spice_limit: int | None = field(default=None, metadata=OPT)
    remaining_ships: dict[str, int] = field(default_factory=dict, metadata=OPT)
    assembled_ships: list[AlienAssembledShipData] = field(default_factory=list, metadata=OPT)
    holes: list[AlienStatusHoleData] = field(default_factory=list, metadata=OPT)
    hole_blocks: dict[str, float] = field(default_factory=dict, metadata=OPT)
    blocked_classes: dict[str, float] = field(default_factory=dict, metadata=OPT)
    class_verdicts: dict[str, AlienClassVerdictData] = field(default_factory=dict, metadata=OPT)
    probe_timestamps: list[float] = field(default_factory=list, metadata=OPT)
    no_attackable_notified_window: str = field(default="", metadata=OPT)
    last_scan_ts: float = field(default=0.0, metadata=OPT)
    last_navi_check_ts: float = field(default=0.0, metadata=OPT)
    navi_has_alien: bool | None = field(default=None, metadata=OPT)
