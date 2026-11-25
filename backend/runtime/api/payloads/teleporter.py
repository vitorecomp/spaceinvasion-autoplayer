"""Typed API payload dataclasses for `dashboard.teleporter`, `teleporter_inspect`, and `teleporter_jump`."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import ClassVar

from backend.runtime.api.payloads._meta import OPT, JsonDict


@dataclass(frozen=True)
class TeleporterPlanetStatusData:
    """Normalized per-planet Teleporter (`b18`) charge, rate, ETA, and portal state."""

    _ts_open_record: ClassVar[bool] = True

    planet_id: int = field(default=0, metadata=OPT)
    coords: str = field(default="", metadata=OPT)
    name: str = field(default="", metadata=OPT)
    level: int = field(default=0, metadata=OPT)
    particles_current: int | None = field(default=None, metadata=OPT)
    particles_max: int | None = field(default=None, metadata=OPT)
    particles_prev: int | None = field(default=None, metadata=OPT)
    particles_prev_ts: float | None = field(default=None, metadata=OPT)
    particles_per_hour: float | None = field(default=None, metadata=OPT)
    hours_to_50k: float | None = field(default=None, metadata=OPT)
    portal_active: bool | None = field(default=None, metadata=OPT)
    portal_countdown_seconds: int | None = field(default=None, metadata=OPT)
    portal_countdown_text: str | None = field(default=None, metadata=OPT)
    charge_rate_text: str | None = field(default=None, metadata=OPT)
    surplus_energy: int | None = field(default=None, metadata=OPT)
    urplasma_detected: bool = field(default=False, metadata=OPT)
    read_ts: float = field(default=0.0, metadata=OPT)
    read_day: str = field(default="", metadata=OPT)
    last_jump_ts: float | None = field(default=None, metadata=OPT)
    last_jump_particles_before: int | None = field(default=None, metadata=OPT)
    last_jump_particles_after: int | None = field(default=None, metadata=OPT)


@dataclass(frozen=True)
class TeleporterStatusData:
    """Empire-wide `dashboard.teleporter` status summary and per-planet map."""

    _ts_open_record: ClassVar[bool] = True

    today_day_key: str = field(default="", metadata=OPT)
    activation_particles: int = field(default=50_000, metadata=OPT)
    due_planet_ids: list[int] = field(default_factory=list, metadata=OPT)
    planets: dict[str, TeleporterPlanetStatusData] = field(default_factory=dict, metadata=OPT)
    total_built: int = field(default=0, metadata=OPT)
    ready_count: int = field(default=0, metadata=OPT)
    active_count: int = field(default=0, metadata=OPT)


@dataclass(frozen=True)
class TeleporterCandidateData:
    """Interactive candidate control inspected on `internalDetail&type=building&id=18`."""

    kind: str = field(default="link", metadata=OPT)
    index: int = field(default=0, metadata=OPT)
    text: str = field(default="", metadata=OPT)
    href: str | None = field(default=None, metadata=OPT)
    onclick: str | None = field(default=None, metadata=OPT)
    form_id: str | None = field(default=None, metadata=OPT)
    action: str | None = field(default=None, metadata=OPT)
    input_names: list[str] = field(default_factory=list, metadata=OPT)
    urplasma_risk: bool = field(default=False, metadata=OPT)
    activation_like: bool = field(default=False, metadata=OPT)


@dataclass(frozen=True)
class TeleporterInspectResponse:
    """API response returned by guarded `teleporter_inspect`."""

    _ts_open_record: ClassVar[bool] = True

    ok: bool
    command: str
    executed: bool
    dry_run: bool
    message: str
    validated: bool = field(default=True, metadata=OPT)
    validation_error: str | None = field(default=None, metadata=OPT)
    teleporter: TeleporterStatusData = field(default_factory=TeleporterStatusData, metadata=OPT)
    inspection: JsonDict | None = field(default=None, metadata=OPT)
    html: str = field(default="", metadata=OPT)
    page_text: str = field(default="", metadata=OPT)


@dataclass(frozen=True)
class TeleporterJumpResponse:
    """API response returned by guarded `teleporter_jump`."""

    _ts_open_record: ClassVar[bool] = True

    ok: bool
    command: str
    executed: bool
    dry_run: bool
    message: str
    validated: bool = field(default=True, metadata=OPT)
    validation_error: str | None = field(default=None, metadata=OPT)
    teleporter: TeleporterStatusData = field(default_factory=TeleporterStatusData, metadata=OPT)
    inspection: JsonDict | None = field(default=None, metadata=OPT)
    from_particles_before: int | None = field(default=None, metadata=OPT)
    from_particles_after: int | None = field(default=None, metadata=OPT)
    to_particles_before: int | None = field(default=None, metadata=OPT)
    to_particles_after: int | None = field(default=None, metadata=OPT)
    cargo_moved: JsonDict | None = field(default=None, metadata=OPT)
