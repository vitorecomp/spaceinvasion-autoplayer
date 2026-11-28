"""Fleet Planner P2 research target and ship-prerequisite unlock planning."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.core import catalog
from backend.core.account_end import resolve_remaining_end_hours
from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlanetState, ResearchOffer
from backend.core.research_queue_state import is_research_slot_busy
from backend.planner import research_program
from backend.planner.heuristics._common import (
    _norm_planet_type,
    _research_offer_map,
    _resolve_fleet_research_targets,
    _resources_from_dict,
    _safe_strategy_int,
    _safe_strategy_str,
)
from backend.planner.heuristics._end_date import (
    filter_desired_research_for_end_date,
    fleet_research_fits_end_date,
    resolve_end_date_shipyard_targets,
)
from backend.planner.heuristics._opening_guards import pre_colony_research_gate
from backend.planner.heuristics._queues import _active_research_increments
from backend.planner.heuristics._types import RESEARCH_LAB, WEAPONS_FACTORY, PlannedAction


def _eff_res_level(state: GameState, active_res_inc: Mapping[str, int], rk: str) -> int:
    live = max(0, _safe_strategy_int((state.researches or {}).get(rk, 0), 0))
    return live + active_res_inc.get(rk, 0)


def _analyze_existing_research_plan(existing_plan: Sequence[PlannedAction]) -> tuple[set[int], bool]:
    existing_research_ids: set[int] = set()
    ai_p1_research_ready = False
    first_waiting_ai: PlannedAction | None = None
    for act in existing_plan or ():
        if act.kind == "RESEARCH":
            tid = catalog.safe_optional_int(act.target_id, None)
            if tid is not None:
                existing_research_ids.add(tid)
            if act.priority in ("P0", "P1") and act.executable_now:
                ai_p1_research_ready = True
        if (
            first_waiting_ai is None
            and act.priority == "P1"
            and not act.executable_now
            and act.kind in ("BUILD", "RESEARCH", "WAIT_RESOURCES")
        ):
            first_waiting_ai = act
    ai_p1_research_blocking = ai_p1_research_ready or bool(
        first_waiting_ai is not None and first_waiting_ai.kind == "RESEARCH"
    )
    return existing_research_ids, ai_p1_research_blocking


def _collect_shipyard_research_desires(
    state: GameState,
    config: StrategyConfig,
    non_raid_planets: Sequence[PlanetState],
    active_res_inc: Mapping[str, int],
    *,
    rem_end_h: float | None = None,
    lab_b8: int = 1,
) -> tuple[dict[str, int], dict[str, list[str]], dict[str, bool]]:
    desired: dict[str, int] = {}
    unlock_ships: dict[str, list[str]] = {}
    unlock_b9_ready: dict[str, bool] = {}

    for rk, lvl in _resolve_fleet_research_targets(getattr(config, "fleet_research_targets", None)).items():
        if not fleet_research_fits_end_date(state, rk, lvl, active_res_inc, lab_b8=lab_b8, rem_end_h=rem_end_h):
            continue
        if lvl > desired.get(rk, 0):
            desired[rk] = lvl

    if not config.allow_shipyard:
        return desired, unlock_ships, unlock_b9_ready

    has_asteroid = any(_norm_planet_type(p) == "asteroid" for p in non_raid_planets)
    max_b9 = max((p.building_level(WEAPONS_FACTORY) for p in non_raid_planets), default=0)
    for ship_slug, target_cnt in resolve_end_date_shipyard_targets(state, config).items():
        if target_cnt <= 0:
            continue
        if ship_slug == "solar-cells" and bool(getattr(config, "forbid_planetary_solar", False)) and not has_asteroid:
            continue
        ship_info = catalog.SHIPS.get(ship_slug) or catalog.resolve_unit("ships", ship_slug)
        if not isinstance(ship_info, Mapping):
            continue
        ship_name = str(ship_info.get("name") or ship_slug)
        req_b9 = 0
        ship_res_reqs: list[tuple[str, int]] = []
        for req in ship_info.get("requirements") or ():
            if not isinstance(req, Mapping):
                continue
            rcat = str(req.get("category") or "").strip().lower()
            rlvl = max(0, _safe_strategy_int(req.get("level"), 0))
            rslug = str(req.get("slug") or req.get("name") or "").strip()
            if rcat == "buildings" and rslug in ("weapons-factory", "b9", "Weapons factory"):
                req_b9 = max(req_b9, rlvl)
            elif rcat == "research" and rlvl > 0:
                r_info = catalog.resolve_unit("research", rslug)
                r_id = str(r_info.get("id") or "") if isinstance(r_info, Mapping) else ""
                if r_id in catalog.RESEARCH_BY_ID:
                    ship_res_reqs.append((r_id, rlvl))
        if not ship_res_reqs:
            continue
        ship_b9_ok = max_b9 >= req_b9
        for req_rk, req_lvl in ship_res_reqs:
            if req_lvl > desired.get(req_rk, 0):
                desired[req_rk] = req_lvl
            if _eff_res_level(state, active_res_inc, req_rk) < req_lvl:
                ships_list = unlock_ships.setdefault(req_rk, [])
                if ship_name not in ships_list:
                    ships_list.append(ship_name)
                if ship_b9_ok:
                    unlock_b9_ready[req_rk] = True
    return desired, unlock_ships, unlock_b9_ready


def _expand_transitive_research_prereqs(
    state: GameState,
    active_res_inc: Mapping[str, int],
    desired: dict[str, int],
    unlock_ships: dict[str, list[str]],
    unlock_b9_ready: dict[str, bool],
    exempt_rkeys: set[str] | None = None,
) -> None:
    for _ in range(16):
        changed = False
        for rk, goal_lvl in list(desired.items()):
            if _eff_res_level(state, active_res_inc, rk) >= goal_lvl:
                continue
            r_info = catalog.RESEARCH_BY_ID.get(rk)
            if not isinstance(r_info, Mapping):
                continue
            parent_exempt = exempt_rkeys is not None and rk in exempt_rkeys
            parent_ships = unlock_ships.get(rk, ())
            parent_b9_ready = bool(unlock_b9_ready.get(rk, False))
            for req in r_info.get("requirements") or ():
                if not isinstance(req, Mapping):
                    continue
                if str(req.get("category") or "").strip().lower() != "research":
                    continue
                dep_lvl = max(0, _safe_strategy_int(req.get("level"), 0))
                if dep_lvl <= 0:
                    continue
                dep_slug = str(req.get("slug") or req.get("name") or "").strip()
                dep_info = catalog.resolve_unit("research", dep_slug)
                dep_rk = str(dep_info.get("id") or "") if isinstance(dep_info, Mapping) else ""
                if dep_rk not in catalog.RESEARCH_BY_ID:
                    continue
                if dep_lvl > desired.get(dep_rk, 0):
                    desired[dep_rk] = dep_lvl
                    changed = True
                if parent_exempt and exempt_rkeys is not None and dep_rk not in exempt_rkeys:
                    exempt_rkeys.add(dep_rk)
                    changed = True
                if parent_ships and _eff_res_level(state, active_res_inc, dep_rk) < dep_lvl:
                    dep_ships = unlock_ships.setdefault(dep_rk, [])
                    for sname in parent_ships:
                        if sname not in dep_ships:
                            dep_ships.append(sname)
                            changed = True
                if (
                    parent_b9_ready
                    and _eff_res_level(state, active_res_inc, dep_rk) < dep_lvl
                    and not unlock_b9_ready.get(dep_rk, False)
                ):
                    unlock_b9_ready[dep_rk] = True
                    changed = True
        if not changed:
            break


def _build_fleet_research_candidate(
    *,
    state: GameState,
    active: PlanetState,
    lab_planet: PlanetState,
    lab_coords_s: str,
    config: StrategyConfig,
    rk: str,
    goal_lvl: int,
    active_res_inc: Mapping[str, int],
    existing_research_ids: set[int],
    research_offers: Mapping[str, ResearchOffer],
    research_queue_busy: bool,
    ai_p1_research_blocking: bool,
    unlock_ships: Mapping[str, list[str]],
    unlock_b9_ready: Mapping[str, bool],
    pre_colony_lock: bool = False,
) -> tuple[bool, int, int, float, int, PlannedAction] | None:
    if rk not in catalog.RESEARCH_BY_ID:
        return None
    live_lvl = max(0, _safe_strategy_int((state.researches or {}).get(rk, 0), 0))
    if live_lvl + active_res_inc.get(rk, 0) >= goal_lvl:
        return None
    rid_num = int(rk[1:])
    if rid_num in existing_research_ids:
        return None

    unmet = catalog.missing_prerequisites("research", rk, buildings=lab_planet.buildings, researches=state.researches)
    if any(m.get("category") == "research" for m in unmet):
        return None

    next_lvl = live_lvl + 1
    r_info = catalog.RESEARCH_BY_ID[rk]
    r_name = str(r_info.get("name") or rk)
    offer = research_offers.get(rk)

    use_offer = offer is not None and not bool(offer.active) and not offer.cost.is_zero()
    if use_offer and offer is not None and catalog.safe_optional_int(offer.target_level, None) == next_lvl:
        cost = offer.cost
        can_offer = bool(offer.can_research)
        raw_href = _safe_strategy_str(offer.research_href) or None
        tid = catalog.safe_optional_int(offer.research_id, rid_num)
    else:
        levels_raw = r_info.get("levels")
        lvl_row = levels_raw.get(next_lvl) if isinstance(levels_raw, Mapping) else None
        cost = _resources_from_dict(lvl_row.get("cost") if isinstance(lvl_row, Mapping) else {})
        can_offer = bool(config.allow_multi_planet and lab_planet.planet_id != active.planet_id and not cost.is_zero())
        raw_href = None
        tid = rid_num

    missing = lab_planet.resources.missing(cost)
    can_exec = (
        (not unmet)
        and (not research_queue_busy)
        and (not ai_p1_research_blocking)
        and can_offer
        and lab_planet.resources.can_afford(cost)
    )
    ships_unlocked = unlock_ships.get(rk, [])
    if ships_unlocked:
        ship_preview = ", ".join(ships_unlocked[:3])
        if len(ships_unlocked) > 3:
            ship_preview += f" (+{len(ships_unlocked) - 3})"
        base_reason = f"Fleet research (spare budget): {r_name} L{next_lvl}/{goal_lvl} — unlocks {ship_preview}"
    else:
        base_reason = f"Fleet research target (spare budget): {r_name} L{next_lvl}/{goal_lvl}"

    if unmet:
        first_req = unmet[0]
        cur_s = catalog.fmt_compact_int(_safe_strategy_int(first_req.get("current", 0), 0))
        req_s = catalog.fmt_compact_int(_safe_strategy_int(first_req.get("required", 0), 0))
        note = f" (requires {first_req['name']} {cur_s}/{req_s})"
    elif research_queue_busy:
        note = " (research slot busy)"
    elif ai_p1_research_blocking:
        note = " (holding Research Lab for AI-Planner research)"
    else:
        note = ""

    act = PlannedAction(
        priority="P2",
        kind="RESEARCH",
        planet_id=lab_planet.planet_id,
        planet_coords=lab_coords_s,
        target_id=tid,
        target_name=r_name,
        target_level=next_lvl,
        cost=cost,
        missing=missing,
        reason=f"{base_reason}{note}",
        executable_now=can_exec,
        action_href=raw_href if can_exec else None,
    )
    is_colony_path = pre_colony_lock and (
        rk == "r4" or (rk == "r3" and next_lvl <= 2) or (rk == "r2" and next_lvl <= 1)
    )
    tier = -1 if is_colony_path else (0 if unlock_b9_ready.get(rk, False) else (1 if ships_unlocked else 2))
    return can_exec, (1 if unmet else 0), tier, catalog.spice_equivalent(cost), rid_num, act


def _existing_research_managed_by_queue(existing_plan: Sequence[PlannedAction] | None) -> bool:
    return any(
        a.kind == "RESEARCH"
        and (
            str(a.reason or "").startswith(("Urplasma-extraction:", "Horizon optimizer:", "#"))
            or (a.priority == "P2" and not a.executable_now)
        )
        for a in (existing_plan or ())
    )


def _plan_fleet_research_actions(
    state: GameState,
    config: StrategyConfig,
    *,
    existing_plan: Sequence[PlannedAction] = (),
) -> list[PlannedAction]:
    """Plan P2 fleet/ship prerequisite and target `RESEARCH` actions funded by the Fleet Planner spare budget."""
    if research_program.program_blocks_other_research(state, config):
        return []
    if not config.allow_research or not bool(getattr(config, "allow_fleet_research", True)):
        return []
    active = state.active_planet()
    if active is None:
        return []

    candidate_planets = list(state.planets) if config.allow_multi_planet else [active]
    non_raid_planets = [p for p in candidate_planets if _norm_planet_type(p) != "raid"]
    if not non_raid_planets:
        return []

    lab_planet = max(
        non_raid_planets,
        key=lambda p: (p.building_level(RESEARCH_LAB), 1 if p.planet_id == active.planet_id else 0),
    )
    if lab_planet.building_level(RESEARCH_LAB) < 1:
        return []

    research_offers = _research_offer_map(state) if lab_planet.planet_id == active.planet_id else {}
    research_queue_busy = is_research_slot_busy(state)
    active_res_inc = _active_research_increments(state)
    existing_research_ids, ai_p1_research_blocking = _analyze_existing_research_plan(existing_plan)

    rem_end_h = resolve_remaining_end_hours(state, config)
    lab_b8 = max(1, lab_planet.building_level(RESEARCH_LAB))
    desired, unlock_ships, unlock_b9_ready = _collect_shipyard_research_desires(
        state, config, non_raid_planets, active_res_inc, rem_end_h=rem_end_h, lab_b8=lab_b8
    )
    lock_active, allowed_goals = pre_colony_research_gate(state, config, active_res_inc)
    if not lock_active and _existing_research_managed_by_queue(existing_plan):
        return []
    if lock_active:
        desired = {rk: max(desired.get(rk, 0), lvl) for rk, lvl in allowed_goals.items() if lvl > 0}
        for rk in ("r4", "r3"):
            if rk in allowed_goals and "Colony ship" not in unlock_ships.get(rk, ()):
                unlock_ships.setdefault(rk, []).append("Colony ship")
    if not desired:
        return []
    exempt_rkeys = set(research_program.TELEPORTER_EXPERIMENT_EXEMPT_RESEARCH_KEYS)
    _expand_transitive_research_prereqs(
        state, active_res_inc, desired, unlock_ships, unlock_b9_ready, exempt_rkeys=exempt_rkeys
    )
    desired = filter_desired_research_for_end_date(
        state, desired, active_res_inc, exempt_rkeys=exempt_rkeys, rem_end_h=rem_end_h, lab_b8=lab_b8
    )
    if not desired:
        return []
    if lock_active:
        desired = {
            rk: min(lvl, allowed_goals.get(rk, 0)) for rk, lvl in desired.items() if allowed_goals.get(rk, 0) > 0
        }

    ready_candidates: list[tuple[tuple[int, float, int], PlannedAction]] = []
    waiting_candidates: list[tuple[tuple[int, int, float, int], PlannedAction]] = []
    lab_coords_s = _safe_strategy_str(lab_planet.coords)
    for rk, goal_lvl in desired.items():
        built = _build_fleet_research_candidate(
            state=state,
            active=active,
            lab_planet=lab_planet,
            lab_coords_s=lab_coords_s,
            config=config,
            rk=rk,
            goal_lvl=goal_lvl,
            active_res_inc=active_res_inc,
            existing_research_ids=existing_research_ids,
            research_offers=research_offers,
            research_queue_busy=research_queue_busy,
            ai_p1_research_blocking=ai_p1_research_blocking,
            unlock_ships=unlock_ships,
            unlock_b9_ready=unlock_b9_ready,
            pre_colony_lock=lock_active,
        )
        if built is None:
            continue
        can_exec, blocked_rank, tier, cost_sp, rid_num, act = built
        if can_exec:
            ready_candidates.append(((tier, cost_sp, rid_num), act))
        else:
            waiting_candidates.append(((blocked_rank, tier, cost_sp, rid_num), act))

    ready_candidates.sort(key=lambda pair: pair[0])
    waiting_candidates.sort(key=lambda pair: pair[0])
    return [act for _, act in ready_candidates] + [act for _, act in waiting_candidates[:3]]
