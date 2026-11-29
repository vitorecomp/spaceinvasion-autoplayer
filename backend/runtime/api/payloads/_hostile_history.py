"""Typed API payload dataclass for incoming hostile attack history entries."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import ClassVar

from backend.runtime.api.payloads._meta import OPT


@dataclass(frozen=True)
class HostileAttackHistoryItem:
    """Deduplicated incoming hostile attack record (currently active or resolved)."""

    _ts_open_record: ClassVar[bool] = True

    alert_key: str = field(default="", metadata=OPT)
    status: str = field(default="resolved", metadata=OPT)
    mission: str = field(default="ATTACK", metadata=OPT)
    attacker: str = field(default="", metadata=OPT)
    attacker_id: int | None = field(default=None, metadata=OPT)
    origin_coords: str = field(default="", metadata=OPT)
    target_coords: str = field(default="", metadata=OPT)
    target_pids: list[int] = field(default_factory=list, metadata=OPT)
    ships_detail: str = field(default="", metadata=OPT)
    first_seen_ts: float | None = field(default=None, metadata=OPT)
    last_seen_ts: float | None = field(default=None, metadata=OPT)
    arrival_ts: float | None = field(default=None, metadata=OPT)
    resolved_ts: float | None = field(default=None, metadata=OPT)
    outcome: str = field(default="", metadata=OPT)
