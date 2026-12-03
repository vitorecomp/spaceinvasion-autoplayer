"""Shared value-based action tiering and Commander tick ranking helpers (stdlib only)."""

from __future__ import annotations

from collections.abc import Sequence
import re
from typing import Protocol

from backend.core.catch_up_value import is_blast_furnace_on_throttle, value_per_browser_second
from backend.core.coercion import coerce_int
from backend.core.colony_escape_reserve import is_p1_colony_escape_reserve_station
from backend.core.coords import extract_coords_from_text, normalize_coords
from backend.core.event_rules import RUBBLE_EVENT_PREFIX
from backend.core.full_events import is_full_events_priority_action
from backend.core.hub_drain import (
    is_hub_raid_s3_station,
    is_hub_surplus_recycler_station,
    is_hub_surplus_station_ready,
)
from backend.core.hub_slot_pricing import (
    extract_attack_rph,
    extract_yardstick_r_hi_floor,
    is_high_value_recycle,
    is_high_value_station,
    p2_value_sort_key,
    priced_action_rph,
    unified_high_value_fleet_rph,
)

_PARALLEL_BUILD_KINDS: frozenset[str] = frozenset({"BUILD", "DEMOLISH_BUILDING"})
_TIER4_ECON_KINDS: frozenset[str] = frozenset(
    {"BUILD", "DEMOLISH_BUILDING", "RESEARCH", "WAIT_RESOURCES", "THROTTLE_BUILDING", "SPACE_PASS_CLAIM"}
)
_BUILDER_UNBLOCK_P1_KINDS: frozenset[str] = frozenset(
    {
        "ESCAPE_FLIGHT",
        "RECALL_FLEET",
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
        "ACTIVATE_TRANSMITTER",
    }
)
_PRIO_RANK: dict[str, int] = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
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
    if is_blast_furnace_on_throttle(act):
        return 1
    if kind == "THROTTLE_BUILDING" and is_emergency_throttle_reason(act.reason):
        return 1
    if act.manual_queue_id is not None:
        return 1
    if pr == 1 and (
        kind in _BUILDER_UNBLOCK_P1_KINDS
        or is_p1_colony_escape_reserve_station(act)
        or is_hub_surplus_recycler_station(act)
        or is_hub_raid_s3_station(act)
    ):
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


def is_own_planet_high_value_recycle(
    act: ActionPriorityLike,
    *,
    state: object | None = None,
    rph_floor: float | None = None,
) -> bool:
    """Return True when ready `RECYCLE` targets an own-planet debris field at high value (or `P0`/`P1`)."""
    if str(act.kind or "").strip().upper() != "RECYCLE" or not bool(act.executable_now):
        return False
    if str(act.reason or "").startswith(RUBBLE_EVENT_PREFIX):
        return False
    eff_floor = (
        rph_floor
        if rph_floor is not None
        else (extract_yardstick_r_hi_floor(state, act.planet_id) if state is not None else None)
    )
    prio_u = str(act.priority or "").strip().upper()
    if not is_high_value_recycle(act, rph_floor=eff_floor) and prio_u not in ("P0", "P1"):
        return False
    target_coords = normalize_coords(
        extract_coords_from_text(str(act.target_name or "")) or extract_coords_from_text(str(act.reason or ""))
    )
    if not target_coords:
        return False
    planets = getattr(state, "planets", ()) or () if state is not None else ()
    own_coords = {normalize_coords(getattr(p, "coords", "")) for p in planets if getattr(p, "coords", "")}
    if not own_coords:
        origin = normalize_coords(getattr(act, "planet_coords", ""))
        own_coords = {origin} if origin else set()
    return target_coords in own_coords


def _tier4_subrank(
    act: ActionPriorityLike,
    kind: str,
    *,
    recycle_floor_rph: float | None = None,
    state: object | None = None,
) -> tuple[int, float]:
    """Return tier-4 subrank placing unified high-yield fleet ops ahead of P2 routine ops."""
    if kind == "MERCHANT_TRADE":
        return (-1, 0.0)
    if kind in _TIER4_ECON_KINDS:
        return (0, 0.0)
    if kind == "BUILD_SHIP":
        rsn_l = str(act.reason or "").lower()
        return (7 if rsn_l.startswith(("starbase program:", "starbase sink:")) else 0, 0.0)
    if (val_sub := p2_value_sort_key(act, state=state, recycle_floor_rph=recycle_floor_rph)) is not None:
        return (val_sub[0], float(val_sub[1]))
    if kind == "SPY":
        return (2, 0.0)
    if kind in ("COLONIZE", "ALIEN_PROBE"):
        return (3, 0.0)
    if kind == "TRANSPORT":
        return (4, 0.0)
    if kind == "STATION":
        return (5, 0.0)
    return (6, -priced_action_rph(act, state=state) if kind == "ATTACK" else 0.0)


def _full_events_ai_rank_override(
    act: ActionPriorityLike,
    kind: str,
    *,
    state: object | None,
) -> tuple[int, int, int, float, int] | None:
    if not bool(act.executable_now):
        return None
    if is_p1_colony_escape_reserve_station(act):
        return (1, 0, 0, 0.0, 1)
    if kind in ("ESCAPE_FLIGHT", "RECALL_FLEET") or is_blast_furnace_on_throttle(act):
        return None
    if kind == "THROTTLE_BUILDING" and is_emergency_throttle_reason(act.reason):
        return None
    if not is_full_events_priority_action(act, state=state):
        return None
    if kind in ("EVENT_FLIGHT", "SANTA_FLIGHT", "TREASURE_HUNT"):
        return (1, 0, 1, 0.0, 0)
    if "special event rubble:" in str(act.reason or "").lower():
        return (1, 0, 2, -priced_action_rph(act, state=state), 0)
    ev_tie = (
        0
        if kind == "ALIEN_ATTACK"
        else (1 if kind == "ATTACK" else (2 if kind == "RECYCLE" else (3 if kind == "SPY" else 4)))
    )
    return (1, 0, 3, -priced_action_rph(act, state=state), ev_tie)


def ai_tick_rank_key(
    act: ActionPriorityLike,
    built_pids: set[int],
    idle_shipyard_pids: frozenset[int] = frozenset(),
    waiting_raid_coords: frozenset[str] = frozenset(),
    *,
    recycle_floor_rph: float | None = None,
    state: object | None = None,
    full_events_mode: bool = False,
) -> tuple[int, int, int, float, int]:
    """Deterministic value-first Commander sort key unifying `ATTACK`, `RECYCLE`, and `STATION`."""
    tier = action_value_tier(
        act,
        idle_shipyard_pids=idle_shipyard_pids,
        waiting_raid_coords=waiting_raid_coords,
    )
    kind = str(act.kind or "").strip().upper()
    is_manual = 0 if act.manual_queue_id is not None else 1
    if tier == 0:
        return (0, 0 if kind == "ALERT_HOSTILE" else (1 if kind == "ESCAPE_FLIGHT" else 2), 0, 0.0, 0)
    if full_events_mode and (ev_rank := _full_events_ai_rank_override(act, kind, state=state)) is not None:
        return ev_rank
    eff_floor = (
        recycle_floor_rph
        if recycle_floor_rph is not None
        else (
            extract_yardstick_r_hi_floor(state, act.planet_id)
            if (state is not None and kind in ("RECYCLE", "STATION", "ATTACK", "TRANSPORT"))
            else None
        )
    )
    if is_own_planet_high_value_recycle(act, state=state, rph_floor=eff_floor):
        return (1, is_manual, 3, -extract_attack_rph(act), 0)
    if tier == 1:
        if kind == "ESCAPE_FLIGHT":
            return (1, 0, -2, 0.0, 0)
        if kind == "RECALL_FLEET":
            return (1, 0, -2, 0.0, 1)
        if is_blast_furnace_on_throttle(act):
            return (1, 0, -1, 0.0, 0)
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
        if is_hub_surplus_station_ready(act, state):
            if is_hub_raid_s3_station(act):
                return (1, is_manual, 5, 0.0, 1)
            return (1, is_manual, 4, 0.0, 0)
        if kind == "TRANSPORT" or is_p1_colony_escape_reserve_station(act):
            return (1, is_manual, 5, 0.0, 0)
        return (1, is_manual, 6, 0.0, 0)
    if (
        tier == 2
        and kind == "BUILD_SHIP"
        and (coerce_int(act.planet_id, 0) in idle_shipyard_pids or is_low_horizon_starbase_sink(act))
    ):
        return (2, 0, 0, 0.0, 0)
    if (
        (tier == 2 and kind == "ATTACK")
        or (tier == 3 and kind == "SPY" and bool(act.executable_now))
        or (tier == 4 and kind in ("RECYCLE", "STATION", "TRANSPORT") and bool(act.executable_now))
    ):
        val_rph = unified_high_value_fleet_rph(
            act,
            state=state,
            rph_floor=eff_floor,
            require_floor_for_recycle_and_station=False,
        )
        if val_rph is not None:
            val_bs = value_per_browser_second(val_rph, kind, state=state)
            kind_tie = (
                0
                if kind == "STATION"
                else (1 if kind == "RECYCLE" else (2 if kind == "TRANSPORT" else (3 if kind == "ATTACK" else 4)))
            )
            return (2, 1, 0, -val_bs, kind_tie)
        if kind == "ATTACK":
            return (4, is_manual, 6, -priced_action_rph(act, state=state), 0)
    if tier == 2:
        return (2, 1, 1, 0.0, 0)
    if tier == 3:
        return (3, is_manual, 0, 0.0, 0)
    if tier == 4:
        sub, neg_rph = _tier4_subrank(act, kind, recycle_floor_rph=eff_floor, state=state)
        return (4, is_manual, sub, neg_rph, 0)
    return (5, is_manual, 0, 0.0, 0)


__all__ = [
    "ActionPriorityLike",
    "action_value_tier",
    "ai_tick_rank_key",
    "collect_waiting_raid_coords",
    "extract_attack_rph",
    "extract_yardstick_r_hi_floor",
    "is_emergency_throttle_reason",
    "is_high_value_action",
    "is_high_value_recycle",
    "is_high_value_station",
    "is_low_horizon_starbase_sink",
    "is_own_planet_high_value_recycle",
    "is_pre_raid_safety_spy",
]
