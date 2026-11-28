"""Fleet part of the plan evaluation sample: where the fleet is, which slots it fills, what holds a flight.

A fleet slot is one fleet in flight from a colony. The slots are what the fleet strategy spends, so the
sample records, per colony, how many are in use and on which mission, and for the plan's fleet actions
how many could start and what holds the rest. Pure functions over the game state and the planned
actions.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import re

from backend.core.coercion import coerce_int
from backend.core.coords import extract_coords_from_text
from backend.core.model import (
    GameState,
    PlanetState,
    PlannedAction,
    QueueJob,
    Resources,
    classify_queue_mission,
    is_in_flight_fleet_job,
)

FLEET_ACTION_KINDS: frozenset[str] = frozenset({"ATTACK", "RECYCLE", "SPY", "TRANSPORT", "STATION", "COLONIZE"})
FLEET_BASE_ID: int = 10
MAX_FLEET_ACTION_ROWS: int = 24

_MAX_HOLD_LEN: int = 60
_MAX_TARGET_LEN: int = 60
_MISSION_RE: re.Pattern[str] = re.compile(r"^\s*([A-Za-z][A-Za-z -]*?)\s*(?:→|↩|->|<-|\[|$)")
_HULL_RE: re.Pattern[str] = re.compile(r"(\d+)\s*x?\s+([A-Za-z][A-Za-z ]*[A-Za-z])")
_HOLD_RE: re.Pattern[str] = re.compile(r"\[Hold:\s*([^\]]*)\]")
_BRACKETED_RE: re.Pattern[str] = re.compile(r"\([^)]*\)")
_NUMBER_RE: re.Pattern[str] = re.compile(r"\d[\d,.:/]*")
_RES_PER_HOUR_RE: re.Pattern[str] = re.compile(r"(\d[\d,]*)\s*res/h")


def _cargo_total(res: Resources | None) -> int:
    if res is None:
        return 0
    return sum(max(0, coerce_int(v, 0)) for v in (res.pig_iron, res.metal, res.kryptonite, res.spice))


def mission_of(job: QueueJob) -> tuple[str, bool]:
    """Return `(mission, returning)` of a fleet job via the canonical `classify_queue_mission` helper."""
    name = str(job.name or "")
    canonical = classify_queue_mission(job)
    if canonical != "OTHER":
        mission = canonical.lower()
    else:
        match = _MISSION_RE.match(name)
        mission = (match.group(1) if match else name).strip().lower().replace(" ", "_") or "unknown"
    detail = str(job.detail or "")
    return mission[:32], ("↩" in name or detail.strip().lower().startswith("returning"))


def summarize_fleet(state: GameState, planets: Sequence[PlanetState]) -> dict[str, object]:
    """Count docked hulls and the fleets in flight by mission, with their hulls and cargo."""
    docked: dict[str, int] = {}
    for planet in planets:
        for key, qty in planet.ships.items():
            if coerce_int(qty, 0) > 0:
                docked[str(key)] = docked.get(str(key), 0) + int(qty)
    missions: dict[str, dict[str, object]] = {}
    in_flight = 0
    for job in state.active_queues:
        if not is_in_flight_fleet_job(job):
            continue
        in_flight += 1
        mission, returning = mission_of(job)
        entry = missions.setdefault(mission, {"fleets": 0, "returning": 0, "hulls": {}, "cargo": 0})
        entry["fleets"] = coerce_int(entry["fleets"], 0) + 1
        entry["returning"] = coerce_int(entry["returning"], 0) + (1 if returning else 0)
        entry["cargo"] = coerce_int(entry["cargo"], 0) + _cargo_total(job.cargo)
        hulls = entry["hulls"]
        if isinstance(hulls, dict):
            for qty_txt, hull_name in _HULL_RE.findall(str(job.detail or "").split("·")[-1]):
                hulls[hull_name] = coerce_int(hulls.get(hull_name), 0) + int(qty_txt)
    return {"docked": dict(sorted(docked.items())), "in_flight": in_flight, "missions": missions}


def fleets_by_origin(state: GameState) -> dict[str, dict[str, int]]:
    """Count the fleets in flight per origin colony and mission: `{"02:380:12": {"attack": 3}}`."""
    out: dict[str, dict[str, int]] = {}
    for job in state.active_queues:
        if not is_in_flight_fleet_job(job):
            continue
        origin = extract_coords_from_text(str(job.origin_coords or ""))
        mission, _returning = mission_of(job)
        cell = out.setdefault(origin, {})
        cell[mission] = cell.get(mission, 0) + 1
    return out


def colony_slot_use(
    planet: PlanetState,
    by_origin: Mapping[str, Mapping[str, int]],
    slot_limit: int | None = None,
) -> dict[str, object]:
    """Describe one colony's fleet slots: Fleet base level, the limit in force, and the fleets by mission.

    `slot_limit` is the number of slots the bridge enforces (what the game's fleet page reports); it is
    left out when the caller does not know it.
    """
    missions = dict(sorted(by_origin.get(extract_coords_from_text(str(planet.coords or "")), {}).items()))
    block: dict[str, object] = {
        "level": planet.building_level(FLEET_BASE_ID),
        "used": sum(missions.values()),
        "missions": missions,
    }
    if slot_limit is not None:
        block["limit"] = max(0, int(slot_limit))
    return block


def hold_labels(reason: str) -> list[str]:
    """Return what holds an action, without numbers, so that equal holds count together.

    `"... [Hold: Fleet slots full (5/5 in flight)]"` gives `["fleet slots full"]`.
    """
    labels: list[str] = []
    for raw in _HOLD_RE.findall(reason or ""):
        for part in raw.split(";"):
            text = _NUMBER_RE.sub("", _BRACKETED_RE.sub("", part))
            label = " ".join(text.split()).strip(" .:-").lower()[:_MAX_HOLD_LEN]
            if label and label not in labels:
                labels.append(label)
    return labels


def _res_per_hour(reason: str) -> int | None:
    match = _RES_PER_HOUR_RE.search(reason or "")
    return int(match.group(1).replace(",", "")) if match else None


def summarize_fleet_actions(
    actions: Sequence[PlannedAction],
    *,
    candidates: Mapping[str, int] | None = None,
) -> dict[str, object]:
    """Count the plan's fleet actions by kind, how many can start now, and what holds the others.

    `list` keeps the first `MAX_FLEET_ACTION_ROWS` of them in plan order with origin, target, the yield
    the planner expects (`res_per_hour`, when the reason states one) and the holds.
    """
    counts: dict[str, dict[str, int]] = {}
    holds_by_kind: dict[str, dict[str, int]] = {}
    rows: list[dict[str, object]] = []
    for act in actions:
        kind = str(act.kind)
        if kind not in FLEET_ACTION_KINDS:
            continue
        reason = str(act.reason or "")
        holds = hold_labels(reason)
        cell = counts.setdefault(kind, {"n": 0, "ready": 0})
        cell["n"] += 1
        cell["ready"] += 1 if act.executable_now else 0
        kind_holds = holds_by_kind.setdefault(kind, {})
        for label in holds:
            kind_holds[label] = kind_holds.get(label, 0) + 1
        if len(rows) < MAX_FLEET_ACTION_ROWS:
            row: dict[str, object] = {
                "kind": kind,
                "from": str(act.planet_coords or ""),
                "to": str(act.target_name or "")[:_MAX_TARGET_LEN],
                "ready": bool(act.executable_now),
                "holds": holds,
            }
            yield_per_hour = _res_per_hour(reason)
            if yield_per_hour is not None:
                row["res_per_hour"] = yield_per_hour
            rows.append(row)
    by_kind: dict[str, object] = {
        kind: {**cell, "holds": dict(sorted(holds_by_kind.get(kind, {}).items()))} for kind, cell in counts.items()
    }
    out: dict[str, object] = {"by_kind": by_kind, "list": rows}
    if candidates:
        out["candidates"] = {str(k): max(0, int(v)) for k, v in candidates.items()}
    return out


__all__ = [
    "FLEET_ACTION_KINDS",
    "FLEET_BASE_ID",
    "MAX_FLEET_ACTION_ROWS",
    "colony_slot_use",
    "fleets_by_origin",
    "hold_labels",
    "mission_of",
    "summarize_fleet",
    "summarize_fleet_actions",
]
