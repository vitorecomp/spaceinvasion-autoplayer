"""Fleet inventory, tutorial state, and colony-cap context assembly for fleet mission planning."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import time

from backend.combat.flight import BashTracker, normalize_coords
from backend.combat.simulator import CombatReport
from backend.core import model as _m
from backend.core.colony_escape_reserve import compute_colony_escape_reserves
from backend.core.config import StrategyConfig
from backend.core.hostile_alerts import (
    DEFAULT_COLONY_ESCAPE_RESERVED_SLOTS,
    effective_non_escape_slots,
    resolve_hostile_locked_planet_ids,
)
from backend.core.model import GameState, PlanetState, Resources, TutorialTask
from backend.core.shipyard_ledger import empire_shipyard_queue_models
from backend.core.standing_save_slots import compute_standing_save_relaunch_reserves
from backend.planner.heuristics import _fleet_bash as _bash
from backend.planner.heuristics import _tutorial_tasks as _tt
from backend.planner.heuristics._common import _norm_planet_type, _safe_strategy_float, _safe_strategy_int
from backend.planner.heuristics._fleet_slot_limits import (
    cached_slot_count,
    default_fleet_slot_limit,
    fleet_slot_limits,
    select_probe_planet,
)
from backend.planner.heuristics._fleet_target_stock import _OwnRaid, own_raids_by_target
from backend.planner.heuristics._types import _COMBAT_AND_RAID_SHIP_KEYS


@dataclass(frozen=True)
class _TargetSlot:
    coords: str
    position: int
    name: str = ""
    owner: str = ""
    status_color: str = "free"
    is_spacia: bool = False


@dataclass(frozen=True)
class _DebrisEntry:
    norm_coords: str
    owner: str
    pname: str
    known_debris: int
    debris_resources: tuple[int, int, int, int] | None = None


@dataclass(frozen=True)
class _AttackEntry:
    norm_coords: str
    slot: _TargetSlot
    report: CombatReport
    tag: str
    target_label: str
    res: Resources
    defence_hidden: bool = False
    has_known_mines: bool = False


@dataclass
class _S8PoolEntry:
    planet: PlanetState
    count: int


@dataclass(frozen=True)
class _ShipPools:
    attack_planets: list[tuple[PlanetState, dict[str, int]]]
    origin: PlanetState
    attack_ships: dict[str, int]
    has_attack_fleet: bool
    designated_spy_planet: PlanetState | None
    probe_planet: PlanetState | None
    has_probes: bool
    designated_missing_probes: bool
    can_plan_spy: bool
    recycler_planets: list[PlanetState]
    recycler_planet: PlanetState | None
    has_recyclers: bool
    colony_planet: PlanetState | None
    has_colony_ship: bool
    s8_pool: list[tuple[PlanetState, int]]
    total_stationed_s8: int
    queued_s8: int
    queued_s10: int
    in_flight_s10: bool
    designated_queued_s10: bool = False


@dataclass(frozen=True)
class _FleetContext:
    state: GameState
    ref_now: float
    tut_fight: TutorialTask | None
    tut_spy: TutorialTask | None
    tut_escape: TutorialTask | None
    tut_recycle: TutorialTask | None
    tut_colonize: TutorialTask | None
    min_colony_fields: int
    undersized_pids: set[int]
    in_flight_col_coords: set[str]
    in_flight_recycle_coords: set[str]
    in_flight_spy_coords: set[str]
    needed_colonies: int
    open_colony_slots: int
    qualified_candidates_count: int
    want_colony_probes: bool
    want_colonize: bool
    res_spy_cfg_pre: int
    pools: _ShipPools
    raid_targets: Sequence[object]
    scanned_map: dict[str, float]
    bash_tracker: BashTracker
    latest_battle_by_sys: dict[str, float]
    stats_sources: list[Mapping[str, object]]
    own_coords: set[str]
    planet_by_id: dict[int, PlanetState]
    used_slots_by_pid: dict[int, int]
    used_spy_slots_by_pid: dict[int, int]
    own_fleet_in_flight: bool
    slot_limit_by_pid: dict[int, int]
    own_raids: dict[str, list[_OwnRaid]]
    colony_escape_reserved_slots: int = DEFAULT_COLONY_ESCAPE_RESERVED_SLOTS
    in_flight_recycle_s11: Mapping[str, int] = field(default_factory=dict)
    save_res_by_pid: Mapping[int, int] = field(default_factory=dict)
    max_slots_by_pid: dict[int, int] = field(default_factory=dict)
    raid_plan_cache: dict[object, object] = field(default_factory=dict)
    hostile_locked_pids: frozenset[int] = frozenset()

    @property
    def tutorial_fight_pending(self) -> bool:
        return self.tut_fight is not None

    @property
    def tutorial_spy_pending(self) -> bool:
        return self.tut_spy is not None

    @property
    def tutorial_escape_pending(self) -> bool:
        return self.tut_escape is not None

    @property
    def tutorial_recycle_pending(self) -> bool:
        return self.tut_recycle is not None

    @property
    def tutorial_colonize_pending(self) -> bool:
        return self.tut_colonize is not None

    def physical_max_slots_for(self, p_obj: PlanetState) -> int:
        """Physical fleet slots of the colony: what the game reported, else Fleet base level + 1."""
        return self.slot_limit_by_pid.get(p_obj.planet_id, default_fleet_slot_limit(p_obj))

    def max_slots_for(self, p_obj: PlanetState) -> int:
        """Non-escape fleet slots for planning, reserving P0/starbase escape slot(s)."""
        pid = p_obj.planet_id
        cached = self.max_slots_by_pid.get(pid)
        if cached is not None:
            return cached
        val = effective_non_escape_slots(
            self.physical_max_slots_for(p_obj),
            p_obj,
            state=self.state,
            colony_reserved=self.colony_escape_reserved_slots,
        )
        self.max_slots_by_pid[pid] = val
        return val

    def used_slots_for(self, p_obj: PlanetState) -> int:
        return cached_slot_count(self.state, p_obj, self.used_slots_by_pid, self.used_spy_slots_by_pid, spy=False)

    def used_spy_slots_for(self, p_obj: PlanetState) -> int:
        return cached_slot_count(self.state, p_obj, self.used_slots_by_pid, self.used_spy_slots_by_pid, spy=True)

    def save_res_for(self, p_obj: PlanetState) -> int:
        return max(0, int(self.save_res_by_pid.get(p_obj.planet_id, 0)))


def _planet_attack_ships(planet: PlanetState, *, allow_starbases: bool = False, reserved_s3: int = 0) -> dict[str, int]:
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
    seen: set[int] = set()
    eligible: list[PlanetState] = []
    for candidate in (active, *state.planets):
        pid = candidate.planet_id
        if pid in seen or pid in locked_pids or (pid in undersized_pids and pid != active.planet_id):
            continue
        seen.add(pid)
        eligible.append(candidate)
    return eligible


def _collect_ship_pools(
    state: GameState,
    active: PlanetState,
    cfg: StrategyConfig,
    undersized_pids: set[int],
    *,
    now_ts: float | None = None,
    slot_limits: Mapping[int, int] | None = None,
    save_res_by_pid: Mapping[int, int] | None = None,
    colony_reserved_slots: int | None = None,
) -> tuple[_ShipPools, dict[int, int], dict[int, int]]:
    locked_pids = resolve_hostile_locked_planet_ids(state, now_ts=now_ts)
    attack_eligible = _iter_eligible_planets(state, active, undersized_pids, locked_pids)
    non_raid_eligible = [c for c in attack_eligible if _norm_planet_type(c) != "raid"]
    allow_starbases = bool(getattr(cfg, "starbases_fly_missions", False))
    resv_fn = compute_colony_escape_reserves(state, cfg, now_ts=now_ts).reserved_docked_on
    attack_planets = [
        (c, s)
        for c in attack_eligible
        if (s := _planet_attack_ships(c, allow_starbases=allow_starbases, reserved_s3=resv_fn(c.planet_id)))
    ]
    non_raid_atk = next(((c, s) for c, s in attack_planets if _norm_planet_type(c) != "raid"), None)
    fallback = (
        (non_raid_eligible[0], {}) if non_raid_eligible else (attack_planets[0] if attack_planets else (active, {}))
    )
    origin, attack_ships = non_raid_atk if non_raid_atk is not None else fallback
    used_slots_by_pid: dict[int, int] = {}
    used_spy_slots_by_pid: dict[int, int] = {}
    designated_spy_planet, probe_planet, has_probes, designated_missing_probes = select_probe_planet(
        state,
        active,
        cfg,
        locked_pids=locked_pids,
        slot_limits=slot_limits,
        used_map=used_slots_by_pid,
        spy_map=used_spy_slots_by_pid,
        save_res_by_pid=save_res_by_pid,
        colony_reserved_slots=colony_reserved_slots,
    )
    recycler_planets = [c for c in non_raid_eligible if _safe_strategy_int(c.ships.get("s11", 0), 0) > 0]
    s8_cands = [
        p
        for p in (active, *state.planets)
        if p.planet_id not in locked_pids
        and _norm_planet_type(p) != "raid"
        and _safe_strategy_int(p.ships.get("s8", 0), 0) > 0
    ]
    colony_planet = s8_cands[0] if s8_cands else None
    s8_pool: list[tuple[PlanetState, int]] = []
    seen_s8: set[int] = set()
    skip_s8 = undersized_pids | locked_pids
    for p_s8 in s8_cands:
        if p_s8.planet_id in skip_s8 or p_s8.planet_id in seen_s8:
            continue
        seen_s8.add(p_s8.planet_id)
        s8_pool.append((p_s8, max(0, _safe_strategy_int(p_s8.ships.get("s8", 0), 0))))
    q_models, emp_unfinished = empire_shipyard_queue_models(state, now_ts=now_ts)
    des_model = q_models.get(designated_spy_planet.planet_id) if designated_spy_planet is not None else None
    des_queued_s10 = bool(des_model is not None and des_model.unfinished_by_ship.get(10, 0) > 0)
    in_flight_s10 = any(_m.is_in_flight_spy_job(q) for q in (state.active_queues or ()))
    pools_obj = _ShipPools(
        attack_planets=attack_planets,
        origin=origin,
        attack_ships=attack_ships,
        has_attack_fleet=bool(attack_planets),
        designated_spy_planet=designated_spy_planet,
        probe_planet=probe_planet,
        has_probes=has_probes,
        designated_missing_probes=designated_missing_probes,
        can_plan_spy=probe_planet is not None,
        recycler_planets=recycler_planets,
        recycler_planet=recycler_planets[0] if recycler_planets else None,
        has_recyclers=bool(recycler_planets),
        colony_planet=colony_planet,
        has_colony_ship=colony_planet is not None,
        s8_pool=s8_pool,
        total_stationed_s8=sum(cnt for _, cnt in s8_pool),
        queued_s8=int(emp_unfinished.get(8, 0)),
        queued_s10=int(emp_unfinished.get(10, 0)),
        in_flight_s10=in_flight_s10,
        designated_queued_s10=des_queued_s10,
    )
    return pools_obj, used_slots_by_pid, used_spy_slots_by_pid


def _resolve_ctx_slot_pools(
    state: GameState,
    active: PlanetState,
    cfg: StrategyConfig,
    undersized_pids: set[int],
    *,
    ref_now: float,
    raid_stats: Mapping[str, object] | None,
) -> tuple[dict[int, int], int, dict[int, int], _ShipPools, dict[int, int], dict[int, int]]:
    slot_limits = fleet_slot_limits(state, raid_stats)
    col_res = max(0, _safe_strategy_int(getattr(cfg, "colony_escape_reserved_slots", 1), 1))
    save_res_map = compute_standing_save_relaunch_reserves(
        state, cfg, now_ts=ref_now, slot_limits=slot_limits, colony_reserved=col_res
    )
    pools, used_by_pid, spy_by_pid = _collect_ship_pools(
        state,
        active,
        cfg,
        undersized_pids,
        now_ts=ref_now,
        slot_limits=slot_limits,
        save_res_by_pid=save_res_map,
        colony_reserved_slots=col_res,
    )
    return slot_limits, col_res, save_res_map, pools, used_by_pid, spy_by_pid


def _build_fleet_context(
    state: GameState,
    active: PlanetState,
    cfg: StrategyConfig,
    *,
    scanned_systems: Mapping[str, float] | None,
    now_ts: float | None,
    raid_stats: Mapping[str, object] | None,
) -> _FleetContext | None:
    """Assemble fleet inventory, colony counts, and Bash state; return `None` if nothing can run."""
    ref_now = _safe_strategy_float(now_ts, time.time()) if now_ts is not None else time.time()
    tut_fight, tut_spy, tut_recycle, tut_colonize = (
        _tt._tutorial_fight_task(state),
        _tt._tutorial_spy_task(state),
        _tt._tutorial_recycle_task(state),
        _tt._tutorial_colonize_task(state),
    )

    max_planets_cap = _bash._resolve_ctx_max_planets(cfg, state.raid_stats)
    min_colony_fields = max(50, _safe_strategy_int(getattr(cfg, "min_colony_fields", 300), 300))
    undersized_colonies = [p for p in state.planets if _m.is_undersized_fresh_colony(p, state, min_colony_fields)]
    undersized_pids = {p.planet_id for p in undersized_colonies}
    raw_allocated_normal = sum(1 for p in state.planets if _norm_planet_type(p) == "normal")
    allocated_normal = max(1, raw_allocated_normal - len(undersized_colonies)) if raw_allocated_normal > 0 else 0
    in_flight_col_coords = _m.extract_in_flight_colonize_coords(state)
    needed_colonies = max(0, max_planets_cap - allocated_normal)
    open_colony_slots = max(0, needed_colonies - len(in_flight_col_coords))

    slot_limits, col_res, save_res_map, pools, used_slots_by_pid, used_spy_slots_by_pid = _resolve_ctx_slot_pools(
        state, active, cfg, undersized_pids, ref_now=ref_now, raid_stats=raid_stats
    )
    raid_targets = getattr(state, "raid_targets", ()) or ()
    own_coords = {normalize_coords(p.coords) for p in state.planets}
    qualified_count = _bash._count_qualified_colony_coords(raid_targets, own_coords, min_colony_fields)
    want_colony_probes = bool(
        (cfg.allow_galaxy_scan or cfg.allow_colonize or tut_colonize is not None)
        and allocated_normal < max_planets_cap
        and qualified_count < needed_colonies
    )
    want_colonize = bool((cfg.allow_colonize or tut_colonize is not None) and open_colony_slots > 0)
    if not (
        raid_targets
        or any(x is not None for x in (tut_fight, tut_spy, tut_recycle))
        or want_colonize
        or want_colony_probes
        or cfg.allow_galaxy_scan
        or cfg.allow_raids
        or getattr(cfg, "allow_transport", False)
        or pools.has_attack_fleet
        or pools.can_plan_spy
        or pools.has_recyclers
    ):
        return None

    bash_tracker, latest_battle_by_sys, stats_sources = _bash._hydrate_bash_tracker(state, raid_stats, ref_now)
    return _FleetContext(
        state=state,
        ref_now=ref_now,
        tut_fight=tut_fight,
        tut_spy=tut_spy,
        tut_escape=_tt._tutorial_escape_task(state),
        tut_recycle=tut_recycle,
        tut_colonize=tut_colonize,
        min_colony_fields=min_colony_fields,
        undersized_pids=undersized_pids,
        in_flight_col_coords=in_flight_col_coords,
        in_flight_recycle_coords=_m.extract_in_flight_recycle_coords(state),
        in_flight_recycle_s11=_m.extract_in_flight_recycle_s11_by_coords(state, outbound_only=True),
        in_flight_spy_coords=_m.extract_in_flight_spy_coords(state),
        needed_colonies=needed_colonies,
        open_colony_slots=open_colony_slots,
        qualified_candidates_count=qualified_count,
        want_colony_probes=want_colony_probes,
        want_colonize=want_colonize,
        res_spy_cfg_pre=max(0, _safe_strategy_int(getattr(cfg, "reserved_spy_slots", 1), 1)),
        pools=pools,
        raid_targets=raid_targets,
        scanned_map=_bash._parse_scanned_systems(scanned_systems),
        bash_tracker=bash_tracker,
        latest_battle_by_sys=latest_battle_by_sys,
        stats_sources=stats_sources,
        own_coords=own_coords,
        planet_by_id={p.planet_id: p for p in state.planets},
        used_slots_by_pid=used_slots_by_pid,
        used_spy_slots_by_pid=used_spy_slots_by_pid,
        own_fleet_in_flight=any(_m.is_in_flight_fleet_job(q) for q in (state.active_queues or ())),
        slot_limit_by_pid=slot_limits,
        own_raids=own_raids_by_target(stats_sources),
        colony_escape_reserved_slots=col_res,
        save_res_by_pid=save_res_map,
        hostile_locked_pids=resolve_hostile_locked_planet_ids(state, now_ts=ref_now),
    )
