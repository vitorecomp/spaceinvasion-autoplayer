"""Pure opening-week research lock, homeworld Blast furnace catch-up, and energy guards."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
import math
from typing import TYPE_CHECKING

from backend.combat.cargo import fleet_cargo_capacity
from backend.combat.flight import format_flight_duration
from backend.core import catalog
from backend.core.config import StrategyConfig
from backend.core.model import (
    GameState,
    PlanetState,
    extract_in_flight_colonize_coords,
    homeworld_planet_id,
)
from backend.core.planet_limit import resolve_effective_max_planets
from backend.core.raid_ships import format_raid_fleet_note
from backend.core.raid_slots import LARGE_RAID_NOTE
from backend.planner.heuristics._common import (
    _norm_planet_type,
    _resolve_shipyard_targets,
    _safe_strategy_int,
    _safe_strategy_str,
)
from backend.planner.heuristics._tutorial_tasks import _milestone_helper_ship_id
from backend.planner.heuristics._types import (
    SHIP_SLUG_BY_KEY,
    WEAPONS_FACTORY,
    PlannedAction,
)

if TYPE_CHECKING:
    from backend.planner.heuristics._fleet_context import _FleetContext
    from backend.planner.heuristics._fleet_raid_pairs import _AttackCandidate

PRE_COLONY_RESEARCH_HOLD_METAL: int = 5_000


def _collect_research_chain_into(
    category: str,
    slug_or_id: str | int,
    allowed: dict[str, int],
    *,
    visited: set[tuple[str, str]] | None = None,
) -> None:
    seen = visited if visited is not None else set()
    key = (category, str(slug_or_id))
    if key in seen:
        return
    seen.add(key)
    info = catalog.resolve_unit(category, slug_or_id)
    if not isinstance(info, Mapping):
        return
    for req in info.get("requirements") or ():
        if not isinstance(req, Mapping):
            continue
        rcat = str(req.get("category") or "").strip().lower()
        rslug = str(req.get("slug") or req.get("name") or "").strip()
        rlvl = max(0, _safe_strategy_int(req.get("level"), 0))
        if rcat == "research" and rlvl > 0:
            r_info = catalog.resolve_unit("research", rslug)
            rid = str((r_info or {}).get("id") or "")
            if rid in catalog.RESEARCH_BY_ID:
                if rlvl > allowed.get(rid, 0):
                    allowed[rid] = rlvl
                _collect_research_chain_into("research", rid, allowed, visited=seen)


def _tutorial_allowed_research_goals(state: GameState, allowed: dict[str, int]) -> None:
    tut = state.tutorial
    if tut is None or tut.can_complete:
        return
    for task in tut.tasks:
        if task.completed:
            continue
        if task.category == "research" and task.research_id:
            rk = _safe_strategy_str(task.research_id).strip()
            tgt = max(1, _safe_strategy_int(task.target, 1))
            if rk in catalog.RESEARCH_BY_ID:
                if tgt > allowed.get(rk, 0):
                    allowed[rk] = tgt
                _collect_research_chain_into("research", rk, allowed)
        elif task.category == "ship" and task.building_id is not None:
            sid = catalog.safe_optional_int(task.building_id, None)
            slug = SHIP_SLUG_BY_KEY.get(f"s{sid}") if sid else None
            if slug:
                _collect_research_chain_into("ships", slug, allowed)
        elif task.category == "building" and task.building_id is not None:
            bid = catalog.safe_optional_int(task.building_id, None)
            if bid:
                _collect_research_chain_into("buildings", bid, allowed)
        elif task.category == "milestone":
            desc_l = _safe_strategy_str(task.description).lower()
            helper_sid = _milestone_helper_ship_id(desc_l)
            if helper_sid is not None:
                slug = SHIP_SLUG_BY_KEY.get(f"s{helper_sid}")
                if slug:
                    _collect_research_chain_into("ships", slug, allowed)
            elif any(w in desc_l for w in ("escape flight", "escape", "flucht", "fleetsave")):
                _collect_research_chain_into("ships", "small-transport", allowed)
            elif any(w in desc_l for w in ("fight", "attack", "combat", "battle")):
                _collect_research_chain_into("ships", "small-fighter", allowed)


def pre_colony_research_gate(
    state: GameState,
    config: StrategyConfig,
    active_res_inc: Mapping[str, int] | None = None,
) -> tuple[bool, dict[str, int]]:
    """Return `(lock_active, allowed_research_levels)` until a first Colony ship (`b9>=4`, `r4>=8`) is unlocked."""
    rs_map = state.raid_stats if isinstance(state.raid_stats, Mapping) else {}
    raw_uni = rs_map.get("universe_status")
    raw_cap = rs_map.get("refusal_cap")
    max_p = resolve_effective_max_planets(
        config,
        universe_status=raw_uni if isinstance(raw_uni, Mapping) else None,
        refusal_cap=raw_cap
        if (isinstance(raw_cap, Mapping) or (isinstance(raw_cap, int) and not isinstance(raw_cap, bool)))
        else None,
    )
    if max_p <= 1:
        return False, {}
    planets = tuple(state.planets or ())
    non_raid = [p for p in planets if _norm_planet_type(p) != "raid"]
    normal_cnt = sum(1 for p in non_raid if _norm_planet_type(p) == "normal")
    targets = _resolve_shipyard_targets(getattr(config, "shipyard_targets", None))
    tut = state.tutorial
    tut_open = bool(tut is not None and not tut.can_complete)
    tut_wants_colony = tut_open and any(
        not t.completed and "coloniz" in _safe_strategy_str(t.description).lower() for t in (tut.tasks if tut else ())
    )
    if not (bool(config.allow_colonize) or targets.get("colony-ship", 0) > 0 or tut_wants_colony):
        return False, {}

    eff_r4 = max(0, _safe_strategy_int((state.researches or {}).get("r4", 0), 0)) + max(
        0, _safe_strategy_int((active_res_inc or {}).get("r4", 0), 0)
    )
    max_b9 = max((p.building_level(WEAPONS_FACTORY) for p in non_raid), default=0)
    has_s8 = any(_safe_strategy_int(p.ships.get("s8", 0), 0) > 0 for p in planets) or bool(
        extract_in_flight_colonize_coords(state)
    )
    if (max_b9 >= 4 and eff_r4 >= 8) or normal_cnt >= 2 or has_s8:
        return False, {}

    allowed: dict[str, int] = {"r4": 8, "r3": 2}
    if max_b9 < 1:
        allowed["r2"] = 1
    _tutorial_allowed_research_goals(state, allowed)
    return True, allowed


def hold_if_negative_projected_energy(act: PlannedAction, *, projected_net: int) -> PlannedAction:
    """Prevent planning an executable BUILD that drops projected net energy below zero."""
    if act.kind != "BUILD" or not act.executable_now:
        return act
    bid = catalog.safe_optional_int(act.target_id, None)
    nxt_lvl = _safe_strategy_int(act.target_level, 0)
    if bid is None or nxt_lvl <= 0:
        return act
    delta = catalog.building_energy_delta(bid, nxt_lvl)
    if delta >= 0 or (projected_net + delta) >= 0:
        return act
    after_s = catalog.fmt_compact_int(projected_net + delta, signed=True)
    return replace(
        act,
        kind="WAIT_RESOURCES",
        executable_now=False,
        action_href=None,
        reason=f"{act.reason} (hold: projected net energy {after_s} < 0)",
    )


def homeworld_blast_catchup_needed(
    state: GameState,
    planet: PlanetState,
    config: StrategyConfig,
    *,
    pig_lvl: int,
    blast_lvl: int,
    res_met: int,
    res_kry: int,
) -> bool:
    """True on homeworld when Metal < 5,000 while Kryptonite exceeds Metal and Blast furnace lags Pig iron mine."""
    return bool(
        not config.merchant_mode
        and _norm_planet_type(planet) == "normal"
        and planet.planet_id == homeworld_planet_id(state)
        and pig_lvl > blast_lvl
        and res_met < PRE_COLONY_RESEARCH_HOLD_METAL
        and res_kry > res_met
    )


def has_docked_or_queued_attack_ship(state: GameState, planets: tuple[PlanetState, ...] | list[PlanetState]) -> bool:
    """True when any non-raid planet has an attack/transport hull docked or building."""
    atk_keys = ("s1", "s2", "s3", "s4", "s5", "s6", "s7", "s12", "s13", "s14", "s15")
    for p in planets:
        if any(_safe_strategy_int((p.ships or {}).get(k, 0), 0) > 0 for k in atk_keys):
            return True
    for q in getattr(state, "active_queues", ()) or ():
        if str(getattr(q, "category", "") or "").lower() not in ("ship", "shipyard"):
            continue
        qn = _safe_strategy_str(getattr(q, "name", "")).lower()
        if any(w in qn for w in ("fighter", "transport", "hunter", "cruiser", "battleship", "destroyer", "bomber")):
            return True
    return False


def build_harvest_attack_entry(
    *,
    planet: PlanetState,
    target_label: str,
    tag: str,
    ships: Mapping[str, int],
    total_res: int,
    rph: float,
    flight_s: float,
    can_exec: bool,
    undefended: bool,
    large: bool,
    loot_spice_eq: float,
    power_ratio: float,
    safe_to_attack: bool,
    tutorial_fight_pending: bool,
    has_attack_fleet: bool,
    gate_suffix: str,
    sort_rph: float | None = None,
) -> tuple[tuple[int, float, int, float], PlannedAction]:
    """Build deterministic `(sort_key, PlannedAction)` for unified multi-planet ATTACK assignment."""
    atk_dur_txt = format_flight_duration(flight_s)
    if total_res > 0:
        atk_rph_txt = catalog.fmt_compact_int(round(rph), grouped=True)
        atk_res_txt = catalog.fmt_compact_int(total_res, grouped=True)
        loot_note = f"~{atk_res_txt} res ({atk_dur_txt} RT · {atk_rph_txt} res/h)"
    elif loot_spice_eq > 0:
        loot_disp = (
            catalog.fmt_compact_int(round(loot_spice_eq), grouped=True) if math.isfinite(loot_spice_eq) else "INF"
        )
        loot_note = f"~{loot_disp} SpEq plunder ({atk_dur_txt} RT)"
    else:
        loot_note = f"scouted inactive target ({atk_dur_txt} RT)"
    fleet_note = f" {format_raid_fleet_note(ships)}" if has_attack_fleet else ""
    if large and can_exec:
        fleet_note += f" {LARGE_RAID_NOTE}"
    tut_prefix = "Tutorial fight: " if tutorial_fight_pending else ""
    atk_prio = "P1" if (tutorial_fight_pending and safe_to_attack) else "P2"
    ratio_disp: float | str = power_ratio if power_ratio != float("inf") else "INF"
    eff_sort_rph = rph if sort_rph is None else float(sort_rph)
    sort_key: tuple[int, float, int, float] = (
        (0 if can_exec else 1, 0.0 if undefended else 1.0, int(round(flight_s)), -rph)
        if tutorial_fight_pending
        else (0 if can_exec else 1, -eff_sort_rph, -total_res, flight_s)
    )
    return (
        sort_key,
        PlannedAction(
            priority=atk_prio,
            kind="ATTACK",
            planet_id=planet.planet_id,
            planet_coords=_safe_strategy_str(planet.coords),
            target_name=target_label,
            reason=f"{tut_prefix}{tag} raid {loot_note} (ratio {ratio_disp}x){gate_suffix}{fleet_note}",
            executable_now=can_exec,
        ),
    )


def build_attack_gate_note(
    cfg: StrategyConfig,
    ctx: _FleetContext,
    best_ac: _AttackCandidate,
    hold_for_escape_tutorial: bool,
) -> str:
    """Format `[Hold: ...]` or `[Safe >=1.4x]` suffix for a raid candidate."""
    rec = best_ac.rec
    gates = [
        msg
        for cond, msg in (
            (best_ac.hold_tut, "tutorial raid fleet already in transit"),
            (hold_for_escape_tutorial, "tutorial escape flight pending"),
            (not ctx.pools.has_attack_fleet, "need stationed attack/transport ships"),
            (not cfg.allow_raids, "allow_raids=false in Config"),
            (rec is not None and not rec.combat.safe_to_attack, rec.combat.reason if rec is not None else ""),
            (best_ac.hold_ships, "its hulls fly a better raid this cycle"),
            (
                getattr(best_ac, "hold_slots", False)
                and ctx.used_slots_for(best_ac.planet) < ctx.max_slots_for(best_ac.planet),
                "all free fleet slots on this colony fly better raids this cycle",
            ),
        )
        if cond
    ]
    fmt = catalog.fmt_compact_int
    if (floor := _safe_strategy_int(best_ac.hold_cargo_floor, 0)) > 0:
        gates.append(
            f"fleet too small for a target attacked in the last day "
            f"({fmt(fleet_cargo_capacity(best_ac.ships), grouped=True)} of {fmt(floor, grouped=True)} cargo room)"
        )
    if (pc_thresh := float(getattr(best_ac, "hold_page_cost", 0.0) or 0.0)) > 0.0:
        fuel_c = float(getattr(best_ac, "hold_fuel_cost", 0.0) or 0.0)
        if fuel_c > 0.0 and pc_thresh <= fuel_c + 1e-6:
            gates.append(
                f"expected loot {fmt(best_ac.total_res, grouped=True)} below {fmt(round(pc_thresh), grouped=True)} fuel cost"
            )
        elif fuel_c > 0.0:
            gates.append(
                f"expected loot {fmt(best_ac.total_res, grouped=True)} below "
                f"{fmt(round(max(0.0, pc_thresh - fuel_c)), grouped=True)} page cost (+{fmt(round(fuel_c), grouped=True)} fuel)"
            )
        else:
            gates.append(
                f"expected loot {fmt(best_ac.total_res, grouped=True)} below {fmt(round(pc_thresh), grouped=True)} page cost"
            )
    if (rec_floor := float(getattr(best_ac, "hold_recycle_floor", 0.0) or 0.0)) > 0.0:
        gates.append(
            f"yield {fmt(round(best_ac.rph), grouped=True)} below {fmt(round(rec_floor), grouped=True)} res/h recycle median (48h)"
        )
    if (hub_sc := getattr(best_ac, "hold_hub_slot_cost", None)) is not None:
        gates.append(
            f"Hub slot-hour priced {fmt(round(hub_sc[0]), grouped=True)} below {fmt(round(hub_sc[1]), grouped=True)} res/h slot cost"
        )
    open_note = str(getattr(best_ac, "hold_open_price", "") or "").strip()
    if open_note and not gates:
        return f" {open_note}"
    suffix = f" [Hold: {'; '.join(gates)}]" if gates else " [Safe >=1.4x]"
    if open_note:
        suffix += f" {open_note}"
    return suffix
