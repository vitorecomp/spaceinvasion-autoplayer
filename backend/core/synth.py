"""Typed domain models for the SpaceInvasion Classic Synth network (`action=internalSynth`)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field


@dataclass(frozen=True)
class SynthNode:
    """Single node in the SpaceInvasion Synth network graph."""

    id: int
    name: str
    parent: tuple[int, ...] = ()
    children: tuple[int, ...] = ()
    grade: int = 0


@dataclass(frozen=True)
class SynthItem:
    """Effect metadata for a Synth node kind from `SI_TPL.synth.items`."""

    name: str
    descr: str = ""
    category: str = ""
    upgrade: Mapping[str, float] = field(default_factory=dict)
    rule: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class SynthSkill:
    """One server-ordered skill entry `[node_id, is_on, grade]` from `SI_TPL.synth.skills`."""

    node_id: int
    is_on: bool
    grade: int = 0


@dataclass(frozen=True)
class SynthPoints:
    """Synth point totals and reset lock state from `SI_TPL.synth.points`."""

    points: int
    used: int
    free: int
    deleted: bool = False
    delete_left: int = 0
    premium: int = 0
    vacation: int = 0
    virulent: int = 0
    array: int = 0
    synth: int = 0

    @property
    def over_budget(self) -> int:
        """Saved nodes beyond the points held (`-free` when negative), switched off by the game."""
        return max(0, -int(self.free))


@dataclass(frozen=True)
class SynthState:
    """Parsed Synth network state from `action=internalSynth`."""

    nodes: tuple[SynthNode, ...]
    items: Mapping[str, SynthItem]
    skills: tuple[SynthSkill, ...]
    points: SynthPoints
    energy: int
    root_id: int = 0

    @property
    def active_ids(self) -> tuple[int, ...]:
        """Server-ordered active non-root node ids."""
        return tuple(s.node_id for s in self.skills if s.is_on and s.node_id != self.root_id)

    @property
    def inactive_ids(self) -> tuple[int, ...]:
        """Saved non-root nodes the game has switched off (newest first lost when points drop)."""
        return tuple(s.node_id for s in self.skills if not s.is_on and s.node_id != self.root_id)


@dataclass(frozen=True)
class SynthProductionPerDay:
    """Empire daily resource production used to score Synth resource bonuses."""

    pig_iron: float = 0.0
    metal: float = 0.0
    kryptonite: float = 0.0
    spice: float = 0.0


@dataclass(frozen=True)
class ChosenSynthNode:
    """Selected Synth node in placement order with formatted description and value."""

    id: int
    name: str
    description: str
    value: float
    percent: float = 0.0


__all__ = [
    "ChosenSynthNode",
    "SynthItem",
    "SynthNode",
    "SynthPoints",
    "SynthProductionPerDay",
    "SynthSkill",
    "SynthState",
]
