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


SYNTH_UPGRADE_MAX_TIER: int = 30
SYNTH_UPGRADE_BASE_COST: int = 10_000


def _build_synth_upgrade_tier_costs() -> tuple[int, ...]:
    costs: list[int] = [SYNTH_UPGRADE_BASE_COST]
    for _ in range(2, SYNTH_UPGRADE_MAX_TIER + 1):
        costs.append((costs[-1] * 3) // 2)
    return tuple(costs)


_SYNTH_UPGRADE_COSTS: tuple[int, ...] = _build_synth_upgrade_tier_costs()


def synth_upgrade_tier_cost(tier: int) -> int:
    """Return canonical Synth energy price for Node Upgrade `tier` (1..30)."""
    if isinstance(tier, bool) or not isinstance(tier, int) or tier < 1 or tier > SYNTH_UPGRADE_MAX_TIER:
        raise ValueError(f"Synth upgrade tier must be 1..{SYNTH_UPGRADE_MAX_TIER}, got {tier!r}")
    return _SYNTH_UPGRADE_COSTS[tier - 1]


def synth_upgrade_tier_table() -> dict[int, int]:
    """Return `{tier: synth_energy_cost}` for all 30 Synth Node Upgrade tiers."""
    return {idx: cost for idx, cost in enumerate(_SYNTH_UPGRADE_COSTS, start=1)}


def next_synth_upgrade_tier(current_tier: int, energy: int) -> tuple[int | None, int | None, bool]:
    """Return `(next_tier, next_cost, affordable)` from `current_tier` (0..30) and Synth `energy`."""
    cur = max(0, min(SYNTH_UPGRADE_MAX_TIER, int(current_tier)))
    if cur >= SYNTH_UPGRADE_MAX_TIER:
        return None, None, False
    nxt = cur + 1
    cost = _SYNTH_UPGRADE_COSTS[nxt - 1]
    return nxt, cost, int(energy) >= cost


def plan_affordable_synth_upgrade_tiers(
    current_tier: int,
    energy: int,
    *,
    max_tiers: int = SYNTH_UPGRADE_MAX_TIER,
) -> list[tuple[int, int]]:
    """Return sequential `(tier, cost)` steps affordable from `current_tier` up to `max_tiers`."""
    rem_energy = max(0, int(energy))
    cur = max(0, min(SYNTH_UPGRADE_MAX_TIER, int(current_tier)))
    limit = max(0, min(SYNTH_UPGRADE_MAX_TIER, int(max_tiers)))
    steps: list[tuple[int, int]] = []
    while len(steps) < limit and cur < SYNTH_UPGRADE_MAX_TIER:
        nxt = cur + 1
        cost = _SYNTH_UPGRADE_COSTS[nxt - 1]
        if rem_energy < cost:
            break
        steps.append((nxt, cost))
        rem_energy -= cost
        cur = nxt
    return steps


__all__ = [
    "SYNTH_UPGRADE_BASE_COST",
    "SYNTH_UPGRADE_MAX_TIER",
    "ChosenSynthNode",
    "SynthItem",
    "SynthNode",
    "SynthPoints",
    "SynthProductionPerDay",
    "SynthSkill",
    "SynthState",
    "next_synth_upgrade_tier",
    "plan_affordable_synth_upgrade_tiers",
    "synth_upgrade_tier_cost",
    "synth_upgrade_tier_table",
]
