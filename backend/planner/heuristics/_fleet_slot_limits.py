"""Fleet slots per colony: how many fleets a colony may have in flight at once.

The game decides the number and universes differ: some give one slot per Fleet base level, some one
more. The bridge reads it from the fleet page ("Fleet bases (available: N, filled: M)") and hands it
to the planner inside `GameState.raid_stats`. Until a fleet page has been read the planner assumes
level + 1, which is also what the bridge assumes, so the two always count the same.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import cast

from backend.core.coercion import coerce_int
from backend.core.config import StrategyConfig
from backend.core.coords import extract_coords_from_text, extract_coords_parts
from backend.core.hostile_alerts import effective_non_escape_slots
from backend.core.model import (
    FLEET_SLOTS_FILLED_KEY,
    GameState,
    PlanetState,
    count_in_flight_fleets_for_planet,
    count_in_flight_spy_fleets_for_planet,
    is_in_flight_fleet_job,
    is_in_flight_spy_job,
)
from backend.core.standing_save_slots import compute_standing_save_relaunch_reserves
from backend.planner.heuristics._common import _norm_planet_type, _safe_strategy_int
from backend.planner.heuristics._types import _COMBAT_AND_RAID_SHIP_KEYS, FLEET_BASE

FLEET_SLOT_LIMITS_KEY: str = "fleet_slot_limits"


def default_fleet_slot_limit(planet: PlanetState) -> int:
    """Slots assumed for a colony whose fleet page has not been read yet: Fleet base level + 1."""
    return 1 + max(0, planet.building_level(FLEET_BASE))


def _limits_in(source: object) -> dict[int, int] | None:
    raw = source.get(FLEET_SLOT_LIMITS_KEY) if isinstance(source, Mapping) else None
    if not isinstance(raw, Mapping):
        return None
    out: dict[int, int] = {}
    for pid_raw, limit_raw in raw.items():
        pid = _safe_strategy_int(pid_raw, 0)
        limit = _safe_strategy_int(limit_raw, -1)
        if pid > 0 and limit >= 0:
            out[pid] = limit
    return out


def fleet_slot_limits(state: GameState, raid_stats: Mapping[str, object] | None = None) -> dict[int, int]:
    """Return the slots per planet id that the game reported (empty until a fleet page was read).

    `raid_stats` is looked at first, then the raid stats attached to `state`.
    """
    found = _limits_in(raid_stats)
    if found is None:
        found = _limits_in(getattr(state, "raid_stats", None))
    return found or {}


def fleet_slot_limit(state: GameState, planet: PlanetState) -> int:
    """Return the fleet slots of `planet`: what the game reported, else Fleet base level + 1."""
    return fleet_slot_limits(state).get(planet.planet_id, default_fleet_slot_limit(planet))


def count_used_slots_by_planet(state: GameState) -> tuple[dict[int, int], dict[int, int]]:
    """Count total and spy in-flight slots per planet id with a single pass over ``state.active_queues``."""
    fleet_by_coords: dict[str, int] = {}
    spy_by_coords: dict[str, int] = {}
    total_fleet = 0
    unattributed_fleet = 0
    total_spy = 0
    unattributed_spy = 0
    for q in state.active_queues:
        if not is_in_flight_fleet_job(q):
            continue
        total_fleet += 1
        q_orig = extract_coords_from_text(q.origin_coords)
        is_spy = is_in_flight_spy_job(q)
        if is_spy:
            total_spy += 1
        if q_orig:
            fleet_by_coords[q_orig] = fleet_by_coords.get(q_orig, 0) + 1
            if is_spy:
                spy_by_coords[q_orig] = spy_by_coords.get(q_orig, 0) + 1
        else:
            unattributed_fleet += 1
            if is_spy:
                unattributed_spy += 1

    raw_filled = state.raid_stats.get(FLEET_SLOTS_FILLED_KEY) if isinstance(state.raid_stats, Mapping) else None
    filled_map = raw_filled if isinstance(raw_filled, Mapping) else None

    used_by_pid: dict[int, int] = {}
    spy_by_pid: dict[int, int] = {}
    for planet in state.planets:
        norm_p = extract_coords_from_text(planet.coords)
        if norm_p:
            parsed_fleet = fleet_by_coords.get(norm_p, 0) + unattributed_fleet
            parsed_spy = spy_by_coords.get(norm_p, 0) + unattributed_spy
        else:
            parsed_fleet = total_fleet
            parsed_spy = total_spy
        if filled_map is not None:
            obs_val = coerce_int(filled_map.get(str(int(planet.planet_id))), -1)
            if obs_val >= 0:
                parsed_fleet = max(parsed_fleet, obs_val)
        used_by_pid[planet.planet_id] = parsed_fleet
        spy_by_pid[planet.planet_id] = parsed_spy
    return used_by_pid, spy_by_pid


def cached_slot_count(
    state: GameState,
    p_obj: PlanetState,
    used_map: dict[int, int],
    spy_map: dict[int, int],
    *,
    spy: bool,
) -> int:
    """Return cached in-flight fleet or spy slot count for ``p_obj``, parsing queues lazily once per context."""
    pid = p_obj.planet_id
    target = spy_map if spy else used_map
    val = target.get(pid)
    if val is not None:
        return val
    if not used_map and not spy_map and state.planets:
        all_used, all_spy = count_used_slots_by_planet(state)
        used_map.update(all_used)
        spy_map.update(all_spy)
        val = target.get(pid)
        if val is not None:
            return val
    val = (
        count_in_flight_spy_fleets_for_planet(state, p_obj) if spy else count_in_flight_fleets_for_planet(state, p_obj)
    )
    target[pid] = val
    return val


def pick_probe_planet_by_free_slots(
    candidates: Sequence[PlanetState],
    *,
    state: GameState,
    active_planet_id: int,
    slot_limits: Mapping[int, int],
    colony_reserved_slots: int,
    used_map: dict[int, int] | None = None,
    spy_map: dict[int, int] | None = None,
    cfg: StrategyConfig | None = None,
    save_res_by_pid: Mapping[int, int] | None = None,
    now_ts: float | None = None,
) -> PlanetState | None:
    """Prefer probe-carrying non-raid colonies with free non-escape slots ahead of a near-full Hub."""
    unique_probes: list[PlanetState] = []
    seen_pids: set[int] = set()
    for p in candidates:
        if p.planet_id in seen_pids or _safe_strategy_int((p.ships or {}).get("s10", 0), 0) <= 0:
            continue
        seen_pids.add(p.planet_id)
        unique_probes.append(p)
    if not unique_probes:
        return None
    eff_used = {} if used_map is None else used_map
    eff_spy = {} if spy_map is None else spy_map
    eff_save = (
        save_res_by_pid
        if save_res_by_pid is not None
        else (
            compute_standing_save_relaunch_reserves(
                state,
                cfg,
                now_ts=now_ts,
                slot_limits=slot_limits,
                colony_reserved=colony_reserved_slots,
            )
            if cfg is not None
            else {}
        )
    )

    def _free_slots(p_obj: PlanetState) -> int:
        phys = slot_limits.get(p_obj.planet_id, default_fleet_slot_limit(p_obj))
        cap = effective_non_escape_slots(phys, p_obj, state=state, colony_reserved=colony_reserved_slots)
        used = cached_slot_count(state, p_obj, eff_used, eff_spy, spy=False)
        return max(0, cap - eff_save.get(p_obj.planet_id, 0) - used)

    free_by_pid = {p.planet_id: _free_slots(p) for p in unique_probes}
    return max(
        unique_probes,
        key=lambda p: (
            1 if free_by_pid[p.planet_id] > 0 else 0,
            1 if _norm_planet_type(p) != "raid" else 0,
            free_by_pid[p.planet_id],
            1 if p.planet_id == active_planet_id else 0,
            _safe_strategy_int((p.ships or {}).get("s10", 0), 0),
            -p.planet_id,
        ),
    )


def pick_probe_origin_for_target(
    candidates: Sequence[PlanetState],
    target_coords: str,
    *,
    state: GameState,
    active_planet_id: int,
    slot_limits: Mapping[int, int],
    colony_reserved_slots: int,
    used_map: dict[int, int] | None = None,
    spy_map: dict[int, int] | None = None,
    cfg: StrategyConfig | None = None,
    save_res_by_pid: Mapping[int, int] | None = None,
    locked_pids: frozenset[int] = frozenset(),
) -> PlanetState | None:
    """Pick closest-galaxy probe origin with free non-escape slots and `s10 > 0` for `target_coords`."""
    t_parts = extract_coords_parts(target_coords)
    t_gal = t_parts[0] if t_parts is not None else 0
    unique_probes: list[PlanetState] = []
    seen_pids: set[int] = set()
    for p in candidates:
        pid = p.planet_id
        if pid in seen_pids or pid in locked_pids or _norm_planet_type(p) == "asteroid":
            continue
        if _safe_strategy_int((p.ships or {}).get("s10", 0), 0) <= 0:
            continue
        seen_pids.add(pid)
        unique_probes.append(p)
    if not unique_probes:
        return None
    eff_used = {} if used_map is None else used_map
    eff_spy = {} if spy_map is None else spy_map
    eff_save = save_res_by_pid if save_res_by_pid is not None else {}

    def _free_slots(p_obj: PlanetState) -> int:
        phys = slot_limits.get(p_obj.planet_id, default_fleet_slot_limit(p_obj))
        cap = effective_non_escape_slots(phys, p_obj, state=state, colony_reserved=colony_reserved_slots)
        used = cached_slot_count(state, p_obj, eff_used, eff_spy, spy=False)
        return max(0, cap - eff_save.get(p_obj.planet_id, 0) - used)

    def _gal_dist(p_obj: PlanetState) -> int:
        p_parts = extract_coords_parts(p_obj.coords)
        return abs(p_parts[0] - t_gal) if (t_gal > 0 and p_parts is not None) else 99

    return max(
        unique_probes,
        key=lambda p: (
            1 if (free_s := _free_slots(p)) > 0 else 0,
            -_gal_dist(p),
            1 if _norm_planet_type(p) != "raid" else 0,
            free_s,
            1 if p.planet_id == active_planet_id else 0,
            _safe_strategy_int((p.ships or {}).get("s10", 0), 0),
            -p.planet_id,
        ),
    )


def resolve_probe_origin_from_ctx(ctx: object, norm_coords: str, cfg: StrategyConfig) -> PlanetState | None:
    """Resolve best probe origin (`ctx.pools.probe_planet` fallback or closest galaxy `[RK]`/colony)."""
    pools = ctx.pools  # type: ignore[attr-defined]
    probe_planet = cast(PlanetState | None, pools.probe_planet)
    if probe_planet is None or pools.designated_spy_planet is not None:
        return probe_planet
    state = cast(GameState, ctx.state)  # type: ignore[attr-defined]
    active = state.active_planet() or probe_planet
    return (
        pick_probe_origin_for_target(
            (probe_planet, active, *(state.planets or ())),
            norm_coords,
            state=state,
            active_planet_id=active.planet_id,
            slot_limits=ctx.slot_limit_by_pid,  # type: ignore[attr-defined]
            colony_reserved_slots=ctx.colony_escape_reserved_slots,  # type: ignore[attr-defined]
            used_map=ctx.used_slots_by_pid,  # type: ignore[attr-defined]
            spy_map=ctx.used_spy_slots_by_pid,  # type: ignore[attr-defined]
            cfg=cfg,
            save_res_by_pid=ctx.save_res_by_pid,  # type: ignore[attr-defined]
            locked_pids=ctx.hostile_locked_pids,  # type: ignore[attr-defined]
        )
        or probe_planet
    )


def select_probe_planet(
    state: GameState,
    active: PlanetState,
    cfg: StrategyConfig,
    *,
    locked_pids: frozenset[int] = frozenset(),
    slot_limits: Mapping[int, int] | None = None,
    used_map: dict[int, int] | None = None,
    spy_map: dict[int, int] | None = None,
    save_res_by_pid: Mapping[int, int] | None = None,
    colony_reserved_slots: int | None = None,
) -> tuple[PlanetState | None, PlanetState | None, bool, bool]:
    """Resolve designated spy colony or pick best probe-carrying colony sorted by free non-escape slots."""
    req_spy_pid = max(0, _safe_strategy_int(getattr(cfg, "spy_dispatch_planet_id", 0), 0))
    designated = (
        next((p for p in state.planets if p.planet_id == req_spy_pid and _norm_planet_type(p) != "asteroid"), None)
        if req_spy_pid > 0
        else None
    )
    if designated is not None:
        if designated.planet_id in locked_pids:
            return designated, None, False, False
        has_probes = _safe_strategy_int(designated.ships.get("s10", 0), 0) > 0
        return designated, designated, has_probes, not has_probes
    cands = [
        p for p in (active, *state.planets) if _norm_planet_type(p) != "asteroid" and p.planet_id not in locked_pids
    ]
    eff_col_res = (
        colony_reserved_slots
        if colony_reserved_slots is not None
        else max(0, _safe_strategy_int(getattr(cfg, "colony_escape_reserved_slots", 1), 1))
    )
    probe_planet = pick_probe_planet_by_free_slots(
        cands,
        state=state,
        active_planet_id=active.planet_id,
        slot_limits=slot_limits or {},
        colony_reserved_slots=eff_col_res,
        used_map=used_map,
        spy_map=spy_map,
        cfg=cfg,
        save_res_by_pid=save_res_by_pid,
    )
    return None, probe_planet, probe_planet is not None, False


def _planet_attack_ships(planet: PlanetState, *, allow_starbases: bool = False, reserved_s3: int = 0) -> dict[str, int]:
    """Return attack/raid ship counts on `planet`, reserving `reserved_s3` `s3` cargo ships."""
    resv = max(0, reserved_s3)
    return {
        k: v
        for k in _COMBAT_AND_RAID_SHIP_KEYS
        if (allow_starbases or k != "s16")
        and (v := max(0, _safe_strategy_int(planet.ships.get(k, 0), 0)) - (resv if k == "s3" else 0)) > 0
    }


def _iter_eligible_planets(
    state: GameState, active: PlanetState, undersized_pids: set[int], locked_pids: frozenset[int] = frozenset()
) -> list[PlanetState]:
    """Return deduplicated planets eligible for fleet dispatch, excluding locked and undersized colonies."""
    seen: set[int] = set()
    eligible: list[PlanetState] = []
    for candidate in (active, *state.planets):
        pid = candidate.planet_id
        if pid in seen or pid in locked_pids or (pid in undersized_pids and pid != active.planet_id):
            continue
        seen.add(pid)
        eligible.append(candidate)
    return eligible


__all__ = [
    "FLEET_SLOT_LIMITS_KEY",
    "_iter_eligible_planets",
    "_planet_attack_ships",
    "cached_slot_count",
    "count_used_slots_by_planet",
    "default_fleet_slot_limit",
    "fleet_slot_limit",
    "fleet_slot_limits",
    "pick_probe_origin_for_target",
    "pick_probe_planet_by_free_slots",
    "resolve_probe_origin_from_ctx",
    "select_probe_planet",
]
