"""Typed payload contracts for multi-instance runtime metadata and header Universe Switch."""

from __future__ import annotations

from dataclasses import dataclass, field

from backend.runtime.api.payloads._meta import OPT


@dataclass(frozen=True)
class InstanceEntryData:
    """Public routing and universe summary for one registered bot instance."""

    name: str
    universe: str = field(default="", metadata=OPT)
    universe_id: int | None = field(default=None, metadata=OPT)
    api_port: int = field(default=8787, metadata=OPT)
    frontend_port: int = field(default=5173, metadata=OPT)
    novnc_port: int = field(default=7900, metadata=OPT)
    pg_port: int = field(default=5433, metadata=OPT)
    console_url: str = field(default="", metadata=OPT)
    frontend_url: str = field(default="", metadata=OPT)
    novnc_url: str = field(default="", metadata=OPT)


@dataclass(frozen=True)
class InstanceMetaData:
    """Active instance metadata and registered sibling instances attached to `/dashboard`."""

    instance: str = field(default="default", metadata=OPT)
    universe: str = field(default="", metadata=OPT)
    universe_id: int | None = field(default=None, metadata=OPT)
    api_port: int = field(default=8787, metadata=OPT)
    novnc_port: int = field(default=7900, metadata=OPT)
    instances: list[InstanceEntryData] = field(default_factory=list, metadata=OPT)
