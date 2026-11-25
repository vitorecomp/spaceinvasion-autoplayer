"""Typed API payload dataclasses for the exported operator settings schema."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from backend.runtime.api.payloads._meta import OPT


@dataclass(frozen=True)
class SettingOptionPayload:
    """Exported select-option metadata for a single enum setting."""

    value: str
    label: str


@dataclass(frozen=True)
class SettingItemSchemaPayload:
    """Exported Console `ConfigItemSpec` metadata for a single setting."""

    key: str
    id: str
    title: str
    boundsLabel: str
    description: str
    control: Literal["select", "number", "text", "checkbox", "planet-select", "map"] | str
    defaultValue: str | float | bool | dict[str, int] | None
    options: list[SettingOptionPayload] = field(default_factory=list, metadata=OPT)
    min: float = field(default=0.0, metadata=OPT)
    max: float = field(default=0.0, metadata=OPT)
    step: float = field(default=1.0, metadata=OPT)
    unit: str = field(default="", metadata=OPT)


@dataclass(frozen=True)
class SettingGroupSchemaPayload:
    """Exported Console `ConfigGroupSpec` metadata."""

    id: str
    headingId: str
    title: str
    subtitle: str
    items: list[SettingItemSchemaPayload]


@dataclass(frozen=True)
class SettingsSchemaPayload:
    """Canonical Python-exported settings schema envelope."""

    schema_version: int
    planner_modes: list[str]
    removed_keys: list[str]
    groups: list[SettingGroupSchemaPayload]
    all_keys: list[str]
    bool_keys: list[str]
    number_defaults: dict[str, float]
    text_defaults: dict[str, str] = field(default_factory=dict, metadata=OPT)
    autonomy_profiles: list[str] = field(default_factory=list, metadata=OPT)
    appliable_profiles: list[str] = field(default_factory=list, metadata=OPT)
