"""A large raid is first in line for a fleet slot of its colony.

Until 2026-11-22 a raid was last in line. One slot of a colony was kept for Spy probes and one for
every transport, colony ship and stationing flight waiting there, and a raid left only when more
slots were free than that. A colony ship still comes first: a new colony is worth more than a raid. In the 24 hours to 2026-11-22 08:06 UTC a quarter of the raid cargo room
was docked on average, 73% of it on a colony with no free slot. Four Transmitters that came home at
04:28 with a raid of one million planned at 354,000 an hour left three hours later: the slots that
recycling runs freed went to transports. A recycling run brought about 7,000 an hour per slot.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace

from backend.core.colony_escape_reserve import is_colony_escape_reserve_station
from backend.core.model import PlannedAction

# Note in the reason of a raid that is first in line for a fleet slot of its colony.
LARGE_RAID_NOTE: str = "[Large raid]"
# Marker of the hold on the other fleet actions of that colony.
LARGE_RAID_HOLD_MARKER: str = "a large raid of this colony leaves first"

_WAITING_KINDS: frozenset[str] = frozenset({"SPY", "TRANSPORT", "STATION", "ATTACK", "RECYCLE"})


def is_large_raid(action: PlannedAction) -> bool:
    """Tell whether `action` is a raid marked as large by the planner."""
    return action.kind == "ATTACK" and LARGE_RAID_NOTE in (action.reason or "")


def is_priority_raid_slot_action(action: PlannedAction) -> bool:
    """Return True when `action` reserves a colony fleet slot above probes/transports/raids."""
    return action.kind == "ALIEN_ATTACK" or is_large_raid(action)


def keep_slots_for_large_raids(
    actions: Sequence[PlannedAction],
    used_by_pid: Mapping[int, int],
    max_by_pid: Mapping[int, int],
) -> list[PlannedAction]:
    """Hold the other fleet actions of a colony while its large raids or Alien attacks need its free slots.

    A stationing flight always waits, because it could take the hulls of the raid. Probes, P2 transports,
    recycling runs and other raids wait when the colony has no more free slots than priority raids/Alien attacks
    ready to leave. A colony ship never waits; a P0/P1 supply transport yields to Alien attacks but never waits
    behind a P2 large raid. Nothing changes for a colony without one ready.
    """
    ready_alien: dict[int, int] = {}
    ready_large: dict[int, int] = {}
    for act in actions:
        if not act.executable_now:
            continue
        if act.kind == "ALIEN_ATTACK":
            ready_alien[act.planet_id] = ready_alien.get(act.planet_id, 0) + 1
        elif is_large_raid(act):
            ready_large[act.planet_id] = ready_large.get(act.planet_id, 0) + 1
    if not ready_alien and not ready_large:
        return list(actions)
    out: list[PlannedAction] = []
    for act in actions:
        is_p01_transport = act.kind == "TRANSPORT" and str(act.priority or "").upper() in ("P0", "P1")
        is_resv_station = is_colony_escape_reserve_station(act)
        waiting = (
            ready_alien.get(act.planet_id, 0)
            if (is_p01_transport or is_resv_station)
            else (ready_alien.get(act.planet_id, 0) + ready_large.get(act.planet_id, 0))
        )
        if (
            waiting <= 0
            or not act.executable_now
            or act.kind not in _WAITING_KINDS
            or is_priority_raid_slot_action(act)
        ):
            out.append(act)
            continue
        used = max(0, used_by_pid.get(act.planet_id, 0))
        free = max(0, max_by_pid.get(act.planet_id, 0) - used)
        if (act.kind != "STATION" or is_resv_station) and free > waiting:
            out.append(act)
            continue
        hold = f"[Hold: {LARGE_RAID_HOLD_MARKER} ({used}/{used + free} fleets in flight)]"
        out.append(replace(act, executable_now=False, reason=f"{act.reason} {hold}".strip()))
    return out


__all__ = [
    "LARGE_RAID_HOLD_MARKER",
    "LARGE_RAID_NOTE",
    "is_large_raid",
    "is_priority_raid_slot_action",
    "keep_slots_for_large_raids",
]
