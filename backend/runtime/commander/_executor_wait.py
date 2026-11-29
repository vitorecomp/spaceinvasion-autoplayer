"""Wait-refresh check helper extracted cleanly from `_executor_plan` for Section 4 LOC hygiene."""

from __future__ import annotations

from collections.abc import Sequence
from typing import cast

from backend.core.coercion import coerce_int
from backend.core.model import GameState as ModelGameState
from backend.core.model import PlannedAction, is_asteroid_planet
from backend.planner.heuristics import _count_planet_building_queues
from backend.runtime.commander._types import GameStateCmdLike


def should_refresh_buildings_for_wait(state: GameStateCmdLike, actions: Sequence[PlannedAction]) -> bool:
    """Return True when resources now cover a non-queued wait item on the active planet."""
    active_p = state.active_planet()
    if active_p is None:
        return False
    st_legacy = cast(ModelGameState, state)
    b_queued = _count_planet_building_queues(st_legacy, st_legacy.active_planet(), is_active_planet=True)
    is_astro = is_asteroid_planet(active_p.planet_type)
    has_cmd = coerce_int((state.specs or {}).get("construction_commander", 0), 0) > 0
    queue_cap = 1 if is_astro else (6 if has_cmd else 5)
    if b_queued >= queue_cap:
        return False
    for act in actions:
        if act.kind not in ("WAIT_RESOURCES", "BUILD") or act.target_id is None or act.cost.is_zero():
            continue
        reason_l = (act.reason or "").lower()
        if any(
            marker in reason_l
            for marker in ("build queue full", "waiting/queued", "not currently visible/unlocked", "future/queued")
        ):
            continue
        if act.planet_id != active_p.planet_id:
            continue
        res = active_p.resources
        if not (
            res.pig_iron >= act.cost.pig_iron
            and res.metal >= act.cost.metal
            and res.kryptonite >= act.cost.kryptonite
            and res.spice >= act.cost.spice
        ):
            continue
        offer = next((o for o in active_p.building_offers if o.building_id == act.target_id), None)
        if offer is not None and offer.can_build:
            continue
        return True
    return False


__all__ = ["should_refresh_buildings_for_wait"]
