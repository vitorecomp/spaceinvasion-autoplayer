"""Commander tick hostile-lock isolation and economy-sync guard helpers."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence

from backend.core.coercion import coerce_int
from backend.core.config import StrategyConfig
from backend.core.coords import extract_coords_from_text, normalize_coords
from backend.core.hostile_alerts import effective_now_ts, is_hostile_attack_alert, resolve_hostile_locked_planet_ids
from backend.core.hostile_fast import has_active_hostile_attack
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


def has_ready_p0_escape_in_actions(
    actions: Sequence[PlannedAction],
    attempted_keys: Collection[tuple[str, int, int | None, int | None, str]] | None = None,
) -> bool:
    """Return True when ``actions`` already holds an unattempted executable P0 ``ESCAPE_FLIGHT``."""
    from backend.runtime.commander._executor_plan import action_dedup_key

    return any(
        act.priority == "P0"
        and act.kind == "ESCAPE_FLIGHT"
        and act.executable_now
        and (attempted_keys is None or action_dedup_key(act) not in attempted_keys)
        for act in actions
    )


def build_urgent_p0_escape_actions(
    state: GameStateCmdLike,
    cfg: StrategyConfig,
    *,
    active_fsc: Mapping[int, float] | None = None,
    manual_queue: Sequence[Mapping[str, object]] | None = None,
    attempted_keys: Collection[tuple[str, int, int | None, int | None, str]] | None = None,
    now_ts: float | None = None,
) -> list[PlannedAction]:
    """Plan urgent P0 hostile escapes locally from cached ship counts before any remote ``plan`` RPC."""
    if not isinstance(state, GameState):
        return []
    eff_now = effective_now_ts(state, now_ts=now_ts)
    if not has_active_hostile_attack(state, now_ts=eff_now):
        return []
    active_p = state.active_planet() or (state.planets[0] if state.planets else None)
    if active_p is None:
        return []
    from backend.planner.heuristics import merge_manual_queue_actions
    from backend.planner.heuristics._assembly_guards import append_hostile_escape_actions
    from backend.runtime.commander.payloads import hold_busy_fleet_slots

    p0_actions: list[PlannedAction] = []
    append_hostile_escape_actions(state, active_p, cfg, p0_actions, now_ts=eff_now)
    if manual_queue:
        p0_mq = [
            item
            for item in manual_queue
            if isinstance(item, Mapping)
            and str(item.get("kind") or "").strip().upper() == "ESCAPE_FLIGHT"
            and str(item.get("priority") or "").strip().upper() == "P0"
        ]
        if p0_mq:
            p0_actions, _ = merge_manual_queue_actions(state, p0_actions, p0_mq, config=cfg)
    held = hold_busy_fleet_slots(p0_actions, dict(active_fsc or {}), re_sort_priority=False)
    return list(held) if has_ready_p0_escape_in_actions(held, attempted_keys) else []


def prepare_urgent_tick_actions(
    state: GameStateCmdLike,
    actions: list[PlannedAction],
    cfg: StrategyConfig,
    active_fsc: Mapping[int, float],
    cur_mq: Sequence[Mapping[str, object]] | None,
    attempted_keys: set[tuple[str, int, int | None, int | None, str]],
    *,
    acted: int,
    max_actions: int,
) -> tuple[list[PlannedAction], bool]:
    """Ensure any newly detected ready P0 escape overrides pending actions and ``only_parallel``."""
    if not has_ready_p0_escape_in_actions(actions, attempted_keys):
        urgent_mid = build_urgent_p0_escape_actions(
            state, cfg, active_fsc=active_fsc, manual_queue=cur_mq, attempted_keys=attempted_keys
        )
        if urgent_mid:
            actions = urgent_mid
    has_urgent = has_ready_p0_escape_in_actions(actions, attempted_keys)
    only_parallel = acted >= max_actions and not (has_urgent and max_actions > 1)
    return actions, only_parallel
