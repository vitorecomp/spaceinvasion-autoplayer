"""Commander tick hostile-lock isolation and economy-sync guard helpers."""

from __future__ import annotations

from collections.abc import Sequence

from backend.core.coercion import coerce_int
from backend.core.coords import extract_coords_from_text, normalize_coords
from backend.core.hostile_alerts import is_hostile_attack_alert, resolve_hostile_locked_planet_ids
from backend.core.model import FleetAlert, GameState, PlannedAction
from backend.core.standing_save import is_standing_save_action
from backend.runtime.commander._types import GameStateCmdLike

LOCKED_FLEET_KINDS: frozenset[str] = frozenset(
    {"ATTACK", "ALIEN_ATTACK", "RECYCLE", "SPY", "TRANSPORT", "STATION", "COLONIZE", "EXPEDITION", "TRANSFER"}
)


def resolve_locked_pids_and_coords(state: GameStateCmdLike) -> tuple[frozenset[int], frozenset[str]]:
    """Return planet IDs and normalized coords locked from non-escape fleets."""
    if not isinstance(state, GameState):
        return frozenset(), frozenset()
    locked_pids = resolve_hostile_locked_planet_ids(state)
    locked_coords = frozenset(
        nc for p in state.planets if p.planet_id in locked_pids and (nc := normalize_coords(str(p.coords or "")))
    )
    return locked_pids, locked_coords


def has_hostile_attack_in_state(state: GameStateCmdLike) -> bool:
    """Return True when ``state.fleet_alerts`` currently holds an active hostile attack."""
    return any(
        is_hostile_attack_alert(fa) if isinstance(fa, FleetAlert) else bool(fa.hostile) for fa in state.fleet_alerts
    )


def filter_hostile_locked_candidates(
    candidates: Sequence[PlannedAction],
    cur_actions: Sequence[PlannedAction],
    *,
    locked_pids: frozenset[int],
    locked_coords: frozenset[str],
) -> list[PlannedAction]:
    """Filter out non-escape fleet dispatches touching threatened or 5m-post-impact locked planets.

    Pending unattempted ``ESCAPE_FLIGHT`` actions in ``candidates`` lock their origin planet
    for other fleet missions in the same tick, while already-attempted escape entries in synthetic
    static-recompute plans without a ``FleetAlert`` or ``ALERT_HOSTILE`` do not re-lock the planet.
    """
    eff_pids = set(locked_pids)
    eff_coords = set(locked_coords)
    for act in cur_actions:
        if act.kind == "ALERT_HOSTILE":
            if (pid := coerce_int(act.planet_id, 0)) > 0:
                eff_pids.add(pid)
            if nc := normalize_coords(str(act.planet_coords or "")):
                eff_coords.add(nc)
    for act in candidates:
        if act.kind == "ESCAPE_FLIGHT" and not is_standing_save_action(act):
            if (pid := coerce_int(act.planet_id, 0)) > 0:
                eff_pids.add(pid)
            if nc := normalize_coords(str(act.planet_coords or "")):
                eff_coords.add(nc)
    if not eff_pids and not eff_coords:
        return list(candidates)
    out: list[PlannedAction] = []
    for act in candidates:
        if act.kind in LOCKED_FLEET_KINDS:
            if coerce_int(act.planet_id, 0) in eff_pids or normalize_coords(str(act.planet_coords or "")) in eff_coords:
                continue
            if act.kind in ("TRANSPORT", "STATION") and act.target_id in eff_pids:
                continue
            dest_c = extract_coords_from_text(str(act.target_name or ""))
            if dest_c and dest_c in eff_coords:
                continue
        out.append(act)
    return out


def select_tick_candidate(
    state: GameStateCmdLike,
    actions: Sequence[PlannedAction],
    attempted_keys: set[tuple[str, int, int | None, int | None, str]],
    built_planets: set[int],
    ordered_shipyards: set[int],
    *,
    is_ai_planner: bool,
    only_parallel: bool,
    build_streak: int,
    streak_max: int,
    reserve_raid: bool,
) -> PlannedAction | None:
    """Pick the next ready action honoring hostile locks and AI idle-shipyard reservations."""
    from backend.runtime.commander._executor_plan import idle_shipyard_planet_ids, pick_next_ready_action

    locked_pids, locked_coords = resolve_locked_pids_and_coords(state)
    idle_pids = idle_shipyard_planet_ids(state) - ordered_shipyards if is_ai_planner else frozenset()
    return pick_next_ready_action(
        actions,
        attempted_keys,
        built_planets,
        is_ai_planner=is_ai_planner,
        only_parallel_builds=only_parallel,
        build_streak=build_streak,
        build_streak_max=streak_max,
        idle_shipyard_pids=idle_pids,
        reserve_raid_slot=reserve_raid,
        hostile_locked_pids=locked_pids,
        hostile_locked_coords=locked_coords,
    )
