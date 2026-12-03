"""A large raid is first in line for a fleet slot of its colony.

Until 2026-11-22 a raid was last in line. One slot of a colony was kept for Spy probes and one for
every transport, colony ship and stationing flight waiting there, and a raid left only when more
slots were free than that. A colony ship still comes first: a new colony is worth more than a raid. In the 24 hours to 2026-11-22 08:06 UTC a quarter of the raid cargo room
was docked on average, 73% of it on a colony with no free slot. Four Transmitters that came home at
04:28 with a raid of one million planned at 354,000 an hour left three hours later: the slots that
recycling runs freed went to transports. A recycling run brought about 7,000 an hour per slot.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
import re

from backend.core.action_priority import (
    extract_yardstick_r_hi_floor,
    is_high_value_recycle,
    is_high_value_station,
    is_own_planet_high_value_recycle,
)
from backend.core.coercion import coerce_finite_float
from backend.core.colony_escape_reserve import is_p1_colony_escape_reserve_station
from backend.core.full_events import (
    FULL_EVENTS_HOLD_MARKER,
    format_full_events_hold_tag,
    is_full_events_priority_action,
    is_protected_from_full_events_hold,
)
from backend.core.hub_drain import is_hub_surplus_recycler_station
from backend.core.hub_slot_pricing import priced_action_rph
from backend.core.model import PlannedAction

# Note in the reason of a raid that is first in line for a fleet slot of its colony.
LARGE_RAID_NOTE: str = "[Large raid]"
# Marker of the hold on the other fleet actions of that colony.
LARGE_RAID_HOLD_MARKER: str = "a large raid of this colony leaves first"
EVENT_RUBBLE_HOLD_MARKER: str = "higher-yield recycle flight leaves first"

_WAITING_KINDS: frozenset[str] = frozenset({"SPY", "TRANSPORT", "STATION", "ATTACK", "RECYCLE"})
_FULL_EVENTS_HOLD_KINDS: frozenset[str] = frozenset({"SPY", "TRANSPORT", "COLONIZE", "STATION", "ATTACK", "RECYCLE"})
_REASON_RPH_RE = re.compile(r"([\d,]+(?:\.\d+)?)\s*res/h\b", re.IGNORECASE | re.ASCII)


def extract_slot_rph(action: object) -> float:
    """Parse ``res/h`` yield from a fleet action reason string, returning ``0.0`` when absent."""
    m = _REASON_RPH_RE.search(str(getattr(action, "reason", "") or ""))
    if m is None:
        return 0.0
    return max(0.0, coerce_finite_float(m.group(1).replace(",", ""), 0.0))


def _extract_slot_rph(action: PlannedAction) -> float:
    return extract_slot_rph(action)


def is_large_raid(action: PlannedAction) -> bool:
    """Tell whether `action` is a raid marked as large by the planner."""
    return action.kind == "ATTACK" and LARGE_RAID_NOTE in (action.reason or "")


def is_priority_raid_slot_action(action: PlannedAction) -> bool:
    """Return True when `action` reserves a colony fleet slot above probes/transports/raids."""
    return action.kind == "ALIEN_ATTACK" or is_large_raid(action)


def _collect_slot_priority_counts(
    actions: Sequence[PlannedAction],
    floor_fn: Callable[[int], float | None],
    *,
    state: object | None,
) -> tuple[dict[int, int], dict[int, list[float]], dict[int, list[tuple[int, float]]], dict[int, int]]:
    ready_alien: dict[int, int] = {}
    ready_large_rphs: dict[int, list[float]] = {}
    ready_hi_rphs: dict[int, list[tuple[int, float]]] = {}
    ready_own_hi: dict[int, int] = {}
    for act in actions:
        if not act.executable_now:
            continue
        if act.kind == "ALIEN_ATTACK":
            ready_alien[act.planet_id] = ready_alien.get(act.planet_id, 0) + 1
        elif is_large_raid(act):
            ready_large_rphs.setdefault(act.planet_id, []).append(priced_action_rph(act, state=state))
        else:
            floor_val = floor_fn(act.planet_id)
            if is_high_value_recycle(act, rph_floor=floor_val) or is_high_value_station(
                act, state=state, rph_floor=floor_val
            ):
                ready_hi_rphs.setdefault(act.planet_id, []).append((id(act), priced_action_rph(act, state=state)))
            if is_own_planet_high_value_recycle(act, state=state, rph_floor=floor_val):
                ready_own_hi[act.planet_id] = ready_own_hi.get(act.planet_id, 0) + 1
    return ready_alien, ready_large_rphs, ready_hi_rphs, ready_own_hi


def _count_ready_event_slots(
    actions: Sequence[PlannedAction],
    *,
    full_events_mode: bool,
    state: object | None,
    config: object | None,
    now_ts: float | None,
) -> dict[int, int]:
    if not full_events_mode:
        return {}
    counts: dict[int, int] = {}
    for act in actions:
        if act.executable_now and is_full_events_priority_action(act, state=state, config=config, now_ts=now_ts):
            counts[act.planet_id] = counts.get(act.planet_id, 0) + 1
    return counts


def _apply_full_events_slot_rule(
    act: PlannedAction,
    *,
    used: int,
    free: int,
    ev_waiting: int,
    state: object | None,
    config: object | None,
    now_ts: float | None,
) -> PlannedAction | None:
    """Return resolved action under Full Events slot reservation, or `None` to fall through."""
    if not act.executable_now:
        return None
    if is_protected_from_full_events_hold(act) or is_full_events_priority_action(
        act, state=state, config=config, now_ts=now_ts
    ):
        return act
    if ev_waiting > 0 and act.kind in _FULL_EVENTS_HOLD_KINDS and free <= ev_waiting:
        cur_r = str(act.reason or "")
        hold = format_full_events_hold_tag(used, used + free)
        new_r = cur_r if FULL_EVENTS_HOLD_MARKER in cur_r.lower() else f"{cur_r} {hold}".strip()
        return replace(act, executable_now=False, reason=new_r)
    return None


def _resolve_waiting_slot_action(
    act: PlannedAction,
    *,
    pid: int,
    used: int,
    free: int,
    state: object | None,
    floor_fn: Callable[[int], float | None],
    ready_alien: Mapping[int, int],
    ready_large_rphs: Mapping[int, list[float]],
    ready_hi_rphs: Mapping[int, list[tuple[int, float]]],
    ready_own_hi: Mapping[int, int],
) -> PlannedAction:
    if is_p1_colony_escape_reserve_station(act) or is_hub_surplus_recycler_station(act):
        alien_w, own_w = ready_alien.get(pid, 0), ready_own_hi.get(pid, 0)
        if (alien_w + own_w) <= 0 or free > (alien_w + own_w):
            return act
        marker = EVENT_RUBBLE_HOLD_MARKER if (own_w > 0 and free > alien_w) else LARGE_RAID_HOLD_MARKER
        return replace(
            act,
            executable_now=False,
            reason=f"{act.reason} [Hold: {marker} ({used}/{used + free} fleets in flight)]".strip(),
        )
    is_hi_op = is_high_value_recycle(act, rph_floor=floor_fn(pid)) or is_high_value_station(
        act, state=state, rph_floor=floor_fn(pid)
    )
    is_p01_tr = act.kind == "TRANSPORT" and str(act.priority or "").upper() in ("P0", "P1")
    unbeaten_large = 0
    if is_hi_op:
        rec_rph = priced_action_rph(act, state=state)
        unbeaten_large = sum(1 for rr in ready_large_rphs.get(pid, ()) if rr >= rec_rph - 1e-6)
        higher_peer = sum(1 for aid, er in ready_hi_rphs.get(pid, ()) if aid != id(act) and er > rec_rph + 1e-6)
        waiting = ready_alien.get(pid, 0) + unbeaten_large + higher_peer
    else:
        waiting = (
            ready_alien.get(pid, 0) if is_p01_tr else (ready_alien.get(pid, 0) + len(ready_large_rphs.get(pid, ())))
        )
    if waiting <= 0 or (act.kind != "STATION" and free > waiting):
        return act
    marker_w = (
        EVENT_RUBBLE_HOLD_MARKER
        if (is_hi_op and unbeaten_large == 0 and ready_alien.get(pid, 0) == 0)
        else LARGE_RAID_HOLD_MARKER
    )
    return replace(
        act,
        executable_now=False,
        reason=f"{act.reason} [Hold: {marker_w} ({used}/{used + free} fleets in flight)]".strip(),
    )


def keep_slots_for_large_raids(
    actions: Sequence[PlannedAction],
    used_by_pid: Mapping[int, int],
    max_by_pid: Mapping[int, int],
    *,
    state: object | None = None,
    recycle_floor_rph: float | None = None,
    full_events_mode: bool = False,
    config: object | None = None,
    now_ts: float | None = None,
) -> list[PlannedAction]:
    """Hold lower-priority fleet actions while event fleets, Alien attacks, large raids, or high-yield recycles need slots."""
    floor_by_pid: dict[int, float | None] = {}

    def _floor(pid: int) -> float | None:
        if recycle_floor_rph is not None:
            return recycle_floor_rph
        if state is None:
            return None
        if pid not in floor_by_pid:
            floor_by_pid[pid] = extract_yardstick_r_hi_floor(state, pid)
        return floor_by_pid[pid]

    ready_event_by_pid = _count_ready_event_slots(
        actions, full_events_mode=full_events_mode, state=state, config=config, now_ts=now_ts
    )
    ready_alien, ready_large_rphs, ready_hi_rphs, ready_own_hi = _collect_slot_priority_counts(
        actions, _floor, state=state
    )
    if not ready_alien and not ready_large_rphs and not ready_own_hi and not ready_event_by_pid:
        return list(actions)
    out: list[PlannedAction] = []
    for act in actions:
        pid = act.planet_id
        used = max(0, used_by_pid.get(pid, 0))
        free = max(0, max_by_pid.get(pid, 0) - used)
        if (
            full_events_mode
            and (
                fe_res := _apply_full_events_slot_rule(
                    act,
                    used=used,
                    free=free,
                    ev_waiting=ready_event_by_pid.get(pid, 0),
                    state=state,
                    config=config,
                    now_ts=now_ts,
                )
            )
            is not None
        ):
            out.append(fe_res)
            continue
        if act.executable_now and is_large_raid(act):
            raid_rph = priced_action_rph(act, state=state)
            higher_rec = sum(1 for _aid, er in ready_hi_rphs.get(pid, ()) if er > raid_rph + 1e-6)
            if higher_rec > 0 and free <= ready_alien.get(pid, 0) + higher_rec:
                hold = f"[Hold: {EVENT_RUBBLE_HOLD_MARKER} ({used}/{used + free} fleets in flight)]"
                out.append(replace(act, executable_now=False, reason=f"{act.reason} {hold}".strip()))
                continue
        if not act.executable_now or act.kind not in _WAITING_KINDS or is_priority_raid_slot_action(act):
            out.append(act)
            continue
        out.append(
            _resolve_waiting_slot_action(
                act,
                pid=pid,
                used=used,
                free=free,
                state=state,
                floor_fn=_floor,
                ready_alien=ready_alien,
                ready_large_rphs=ready_large_rphs,
                ready_hi_rphs=ready_hi_rphs,
                ready_own_hi=ready_own_hi,
            )
        )
    return out


__all__ = [
    "EVENT_RUBBLE_HOLD_MARKER",
    "LARGE_RAID_HOLD_MARKER",
    "LARGE_RAID_NOTE",
    "extract_slot_rph",
    "is_large_raid",
    "is_priority_raid_slot_action",
    "keep_slots_for_large_raids",
]
