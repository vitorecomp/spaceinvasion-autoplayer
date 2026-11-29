"""Typed API payload contract for persisted anti-bot / login gate cause diagnostics."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import ClassVar

from backend.runtime.api.payloads._meta import OPT


@dataclass(frozen=True)
class GateLedgerEventData:
    """Latest `gate_detected` telemetry entry exposed in `/dashboard` for cause analysis."""

    _ts_open_record: ClassVar[bool] = True

    ts: float = field(default=0.0, metadata=OPT)
    kind: str = field(default="gate_detected", metadata=OPT)
    source: str = field(default="", metadata=OPT)
    message: str = field(default="", metadata=OPT)
    command_kind: str | None = field(default=None, metadata=OPT)
    requested_page: str | None = field(default=None, metadata=OPT)
    seconds_since_previous_gate_cleared: float | None = field(default=None, metadata=OPT)
    seconds_since_api_boot: float | None = field(default=None, metadata=OPT)
    spy_opens_last_60m: int | None = field(default=None, metadata=OPT)
    page_views_last_60s: int = field(default=0, metadata=OPT)
    pages_last_hour: int | None = field(default=None, metadata=OPT)
    pages_since_previous_gate: int | None = field(default=None, metadata=OPT)
    galaxy_views_since_gate: int | None = field(default=None, metadata=OPT)
    last_executed_action_kinds: list[str] = field(default_factory=list, metadata=OPT)


@dataclass(frozen=True)
class GateProbationData:
    """Active post-gate & post-boot probation status surfaced in `/bot_status` and `/dashboard`."""

    _ts_open_record: ClassVar[bool] = True

    active: bool = field(default=False, metadata=OPT)
    enabled: bool = field(default=True, metadata=OPT)
    minutes: int = field(default=45, metadata=OPT)
    cleared_ts: float | None = field(default=None, metadata=OPT)
    until_ts: float | None = field(default=None, metadata=OPT)
    until_hhmm_utc: str = field(default="", metadata=OPT)
    remaining_seconds: float = field(default=0.0, metadata=OPT)
    elapsed_seconds: float | None = field(default=None, metadata=OPT)
    label: str = field(default="", metadata=OPT)
    reason: str = field(default="", metadata=OPT)
    hostile_override_planet_ids: list[int] = field(default_factory=list, metadata=OPT)
    gate_active: bool = field(default=False, metadata=OPT)
    boot_active: bool = field(default=False, metadata=OPT)
    boot_minutes: int = field(default=10, metadata=OPT)
    boot_ts: float | None = field(default=None, metadata=OPT)
    boot_until_ts: float | None = field(default=None, metadata=OPT)
    seconds_since_api_boot: float | None = field(default=None, metadata=OPT)


__all__ = ["GateLedgerEventData", "GateProbationData"]
