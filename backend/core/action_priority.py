"""Shared value-based action tiering and Commander tick ranking helpers (stdlib only)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import re
from typing import Protocol

from backend.core.coercion import coerce_int
from backend.core.coords import extract_coords_from_text
from backend.core.starbase_value import weighted_resource_value

_PARALLEL_BUILD_KINDS: frozenset[str] = frozenset({"BUILD", "DEMOLISH_BUILDING"})
_BUILDER_UNBLOCK_P1_KINDS: frozenset[str] = frozenset(
    {
        "BUILD",
        "DEMOLISH_BUILDING",
        "RESEARCH",
        "BUILD_SHIP",
        "MERCHANT_TRADE",
        "TRANSPORT",
        "COLONIZE",
        "CLAIM_TUTORIAL",
        "ABANDON_COLONY",
        "SPECIALIZATION_SPEND",
    }
)
_PRIO_RANK: dict[str, int] = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
_RPH_RE = re.compile(r"([0-9][0-9,\._]*)\s*(?:m-eq/h|res/h)\b", re.IGNORECASE | re.ASCII)
_STARBASE_SINK_QUEUE_RE = re.compile(
    r"queue\s+([0-9]+(?:\.[0-9]+)?)\s*h\s*->[^,\n]*?\bof\s+([0-9]+(?:\.[0-9]+)?)\s*h\s*horizon",
    re.IGNORECASE | re.ASCII,
)


class ActionPriorityLike(Protocol):
    """Minimal structural action surface required for tiering and tick ranking."""

    @property
    def priority(self) -> str: ...

    @property
    def kind(self) -> str: ...

    @property
    def planet_id(self) -> int: ...

    @property
    def reason(self) -> str: ...

    @property
    def target_name(self) -> str: ...

    @property
    def manual_queue_id(self) -> int | None: ...

    @property
    def executable_now(self) -> bool: ...


def is_emergency_throttle_reason(reason: object) -> bool:
    """Return True when a Blast furnace throttle is an emergency (negative energy / metal overflow)."""
    rsn_l = str(reason or "").lower()
    return "negative energy" in rsn_l or "metal storage full" in rsn_l or "metal overflow cleared" in rsn_l


def collect_waiting_raid_coords(actions: Sequence[ActionPriorityLike]) -> frozenset[str]:
    """Return normalized coordinates of planned `ATTACK` actions currently waiting (not executable now)."""
    coords: set[str] = set()
    for act in actions:
        if str(act.kind or "").strip().upper() != "ATTACK" or bool(act.executable_now):
            continue
        norm = extract_coords_from_text(str(act.target_name or ""))
        if norm:
            coords.add(norm)
    return frozenset(coords)


def is_pre_raid_safety_spy(
    act: ActionPriorityLike,
    *,
    waiting_raid_coords: frozenset[str] = frozenset(),
) -> bool:
    """Return True when `SPY` is a pre-raid safety spy that a planned raid waits on (not a re-spy/discovery spy)."""
    if str(act.kind or "").strip().upper() != "SPY":
        return False
    rsn_l = str(act.reason or "").lower()
    tname_l = str(act.target_name or "").lower()
    if "free slot" in tname_l or "uninhabited" in rsn_l or "colon" in rsn_l:
        return False
    if "pre-raid" in rsn_l or "safety spy" in rsn_l or "tutorial spy" in rsn_l:
        return True
    if waiting_raid_coords:
        norm = extract_coords_from_text(str(act.target_name or ""))
        if norm and norm in waiting_raid_coords:
            return True
    return False


def extract_action_rph(act: ActionPriorityLike) -> float:
    """Parse expected loot/rubble value per round-trip hour (`M-eq/h` or `res/h`) from an action reason."""
    match = _RPH_RE.search(str(act.reason or ""))
    if match is None:
        return 0.0
    digits = match.group(1).replace(",", "").replace("_", "")
    try:
        val = float(digits)
    except ValueError:
        return 0.0
    return val if val > 0.0 else 0.0


def extract_attack_rph(act: ActionPriorityLike) -> float:
    """Parse expected loot per round-trip hour (`M-eq/h` or `res/h`) from an `ATTACK` reason string."""
    return extract_action_rph(act)


def action_weighted_cargo_value(
    act: object,
    resource_weights: Mapping[str, float] | None = None,
) -> float:
    """Return weighted resource value of `act.cost` (`0.0` when cost is missing or zero)."""
    cost = getattr(act, "cost", None)
    if cost is None:
        return 0.0
    val = weighted_resource_value(cost, resource_weights)
    return val if val > 0.0 else 0.0


def is_low_horizon_starbase_sink(act: ActionPriorityLike) -> bool:
    """Return True for a Starbase sink `BUILD_SHIP` whose current shipyard queue is under half its horizon."""
    if str(act.kind or "").strip().upper() != "BUILD_SHIP":
        return False
    rsn = str(act.reason or "")
    rsn_l = rsn.lower()
    if "starbase sink" not in rsn_l and "starbase" not in str(act.target_name or "").lower():
        return False
    match = _STARBASE_SINK_QUEUE_RE.search(rsn)
    if match is None:
        return False
    try:
        cur_h = float(match.group(1))
        horizon_h = float(match.group(2))
    except ValueError:
        return False
    return horizon_h > 0.0 and cur_h < (0.5 * horizon_h)


def action_value_tier(
    act: ActionPriorityLike,
    *,
    idle_shipyard_pids: frozenset[int] = frozenset(),
    waiting_raid_coords: frozenset[str] = frozenset(),
) -> int:
    """Classify an action into value tiers 0..5 (0=P0, 1=builder P1/emerg, 2=raid/pre-raid spy/starbase, 3=P1 filler, 4+=P2/P3)."""
    pr = _PRIO_RANK.get(str(act.priority or "").strip().upper(), 9)
    kind = str(act.kind or "").strip().upper()
    if pr == 0:
        return 0
    if kind == "THROTTLE_BUILDING" and is_emergency_throttle_reason(act.reason):
        return 1
    if act.manual_queue_id is not None:
        return 1
    if pr == 1 and kind in _BUILDER_UNBLOCK_P1_KINDS:
        return 1
    if kind == "ATTACK":
        return 2
    if is_pre_raid_safety_spy(act, waiting_raid_coords=waiting_raid_coords):
        return 2
    if kind == "BUILD_SHIP" and (
        coerce_int(act.planet_id, 0) in idle_shipyard_pids or is_low_horizon_starbase_sink(act)
    ):
        return 2
    if pr == 1:
        return 3
    if pr == 2:
        return 4
    return 5


def is_high_value_action(
    act: ActionPriorityLike,
    *,
    idle_shipyard_pids: frozenset[int] = frozenset(),
    waiting_raid_coords: frozenset[str] = frozenset(),
) -> bool:
    """Return True for safety P0, builder-unblocking P1, ready raids, pre-raid safety spies, and idle-yard ships."""
    return (
        action_value_tier(
            act,
            idle_shipyard_pids=idle_shipyard_pids,
            waiting_raid_coords=waiting_raid_coords,
        )
        <= 2
    )


def ai_tick_rank_key(
    act: ActionPriorityLike,
    built_pids: set[int],
    idle_shipyard_pids: frozenset[int] = frozenset(),
    waiting_raid_coords: frozenset[str] = frozenset(),
    resource_weights: Mapping[str, float] | None = None,
) -> tuple[int, int, int, float, int]:
    """Deterministic value-first Commander sort key implementing `#532` and Starbase-weighted tie-breaking."""
    tier = action_value_tier(
        act,
        idle_shipyard_pids=idle_shipyard_pids,
        waiting_raid_coords=waiting_raid_coords,
    )
    kind = str(act.kind or "").strip().upper()
    is_manual = 0 if act.manual_queue_id is not None else 1
    if tier == 0:
        return (0, 0 if kind == "ALERT_HOSTILE" else (1 if kind == "ESCAPE_FLIGHT" else 2), 0, 0.0, 0)
    if tier == 1:
        if kind == "THROTTLE_BUILDING" and is_emergency_throttle_reason(act.reason):
            return (1, 0, 0, 0.0, 0)
        if kind == "ABANDON_COLONY":
            return (1, is_manual, 0, 0.0, 0)
        if kind == "SPECIALIZATION_SPEND":
            return (1, is_manual, 0, 0.0, 1)
        if kind in _PARALLEL_BUILD_KINDS:
            pid_v = coerce_int(act.planet_id, 0)
            return (1, is_manual, 1, 0.0, 1 if pid_v in built_pids else 0)
        if kind == "RESEARCH":
            return (1, is_manual, 1, 0.0, 1)
        if kind == "BUILD_SHIP":
            return (1, is_manual, 1, 0.0, 2)
        if kind == "MERCHANT_TRADE":
            return (1, is_manual, 2, 0.0, 0)
        if kind == "TRANSPORT":
            w_val = action_weighted_cargo_value(act, resource_weights) if resource_weights is not None else 0.0
            return (1, is_manual, 3, -w_val, 0)
        return (1, is_manual, 4, 0.0, 0)
    if tier == 2:
        if kind == "BUILD_SHIP" and (
            coerce_int(act.planet_id, 0) in idle_shipyard_pids or is_low_horizon_starbase_sink(act)
        ):
            return (2, 0, 0, 0.0, 0)
        if kind == "ATTACK":
            return (2, 1, 0, -extract_action_rph(act), 0)
        return (2, 1, 1, 0.0, 0)
    if tier == 3:
        return (3, is_manual, 0, 0.0, 0)
    if tier == 4:
        if kind == "MERCHANT_TRADE":
            return (4, is_manual, -1, 0.0, 0)
        if kind == "RECYCLE":
            return (4, is_manual, 0, -extract_action_rph(act), 0)
        if kind == "TRANSPORT" and resource_weights is not None:
            return (4, is_manual, 0, -action_weighted_cargo_value(act, resource_weights), 0)
        return (4, is_manual, 0, 0.0, 0)
    return (5, is_manual, 0, 0.0, 0)


__all__ = [
    "ActionPriorityLike",
    "action_value_tier",
    "action_weighted_cargo_value",
    "ai_tick_rank_key",
    "collect_waiting_raid_coords",
    "extract_action_rph",
    "extract_attack_rph",
    "is_emergency_throttle_reason",
    "is_high_value_action",
    "is_low_horizon_starbase_sink",
    "is_pre_raid_safety_spy",
]
