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
    page_views_last_60s: int = field(default=0, metadata=OPT)
    pages_last_hour: int | None = field(default=None, metadata=OPT)
    pages_since_previous_gate: int | None = field(default=None, metadata=OPT)
    galaxy_views_since_gate: int | None = field(default=None, metadata=OPT)
    last_executed_action_kinds: list[str] = field(default_factory=list, metadata=OPT)


__all__ = ["GateLedgerEventData"]
