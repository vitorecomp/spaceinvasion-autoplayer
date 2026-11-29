"""Opening-table P1 milestone prioritization for pre-planet-limit heuristic mode."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.core import catalog
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.config import StrategyConfig
from backend.core.model import (
    BuildingOffer,
    GameState,
    PlanetState,
    ResearchOffer,
    homeworld_planet_id,
)
from backend.core.planet_limit import count_normal_planets_owned, effective_max_planets_from_state
from backend.planner import research_program
from backend.planner.heuristics._actions import _make_build_action, _make_research_action, _pick_best_power_building
from backend.planner.heuristics._common import (
    _apply_queue_cap_if_full,
    _is_building_allowed_on_planet,
    _norm_planet_type,
    _offer_map,
    _planet_has_free_building_fields,
    _safe_strategy_int,
)
from backend.planner.heuristics._opening_guards import (
    hold_if_negative_projected_energy,
    homeworld_blast_catchup_needed,
)
from backend.planner.heuristics._queues import _eff_level, _effective_building_levels_and_energy
from backend.planner.heuristics._tutorial_prereqs import _build_effective_researches
from backend.planner.heuristics._types import (
    BLAST_FURNACE,
    FUSION_PLANT,
    KRYPTONITE_MINE,
    PIG_IRON_MINE,
    RESEARCH_LAB,
    SOLAR_CELLS_ID,
    THERMOSOLAR_PLANT,
    PlannedAction,
)
from backend.planner.opening.search import load_opening_table

_POWER_BUILDING_IDS: frozenset[int] = frozenset({FUSION_PLANT, THERMOSOLAR_PLANT, SOLAR_CELLS_ID})


def _building_id_from_key(raw_key: object) -> int | None:
    key = str(raw_key or "").strip().lower()
    if len(key) < 2 or not key.startswith("b") or not key[1:].isdigit():
        return None
    bid = int(key[1:])
    return bid if bid > 0 else None


def _should_skip_opening(
    state: GameState,
    cfg: StrategyConfig,
    plan: Sequence[PlannedAction],
    *,
    now_ts: float | None,
) -> bool:
    if not bool(getattr(cfg, "opening_table_enabled", False)):
        return True
    if coerce_finite_float(getattr(state, "speedup_factor", 1.0), 1.0) < 20.0 - 1e-9:
        return True
    if state.tutorial is not None:
        if state.tutorial.can_complete:
            return True
        if any(
            act.priority == "P1"
            and act.kind in ("CLAIM_TUTORIAL", "BUILD_SHIP", "ATTACK", "ESCAPE_FLIGHT", "COLONIZE", "SCAN_GALAXY")
            for act in plan
        ):
            return True
    if research_program.program_phase_active(state, cfg):
        return True
    if isinstance(state.raid_stats, Mapping) and bool(state.raid_stats.get("ai_planner_latched")):
        return True
    eff_max = effective_max_planets_from_state(state, cfg, now_ts=now_ts)
    return count_normal_planets_owned(state) >= eff_max


def _plan_has_p1_power_guard(plan: Sequence[PlannedAction], planet_id: int) -> bool:
    return any(
        act.priority == "P1"
        and int(act.planet_id) == int(planet_id)
        and act.kind == "BUILD"
        and act.target_id in _POWER_BUILDING_IDS
        for act in plan
    )


def _select_research_planet(
    state: GameState,
    active: PlanetState,
    hw: PlanetState | None,
    planets_to_check: Sequence[PlanetState],
) -> PlanetState | None:
    candidates: list[PlanetState] = [active]
    if hw is not None and hw.planet_id != active.planet_id:
        candidates.append(hw)
    for pl in planets_to_check:
        if pl.planet_id not in {c.planet_id for c in candidates}:
            candidates.append(pl)
    for pl in candidates:
        ptype = _norm_planet_type(pl)
        if ptype == "raid":
            continue
        eff_b, _ = _effective_building_levels_and_energy(state, pl, is_active_planet=(pl.planet_id == active.planet_id))
        if _eff_level(pl, eff_b, RESEARCH_LAB) >= 1:
            return pl
    return None


def _emit_opening_research(
    state: GameState,
    active: PlanetState,
    hw: PlanetState | None,
    planets_to_check: Sequence[PlanetState],
    *,
    pre_steps: Sequence[Mapping[str, object]],
    eff_researches: Mapping[str, int],
    research_offers: Mapping[str, ResearchOffer],
    research_queue_busy: bool,
    cfg: StrategyConfig,
    plan: list[PlannedAction],
) -> None:
    if not cfg.allow_research:
        return
    if any(act.priority == "P1" and act.kind == "RESEARCH" for act in plan):
        return
    res_planet = _select_research_planet(state, active, hw, planets_to_check)
    if res_planet is None:
        return
    is_active_res = res_planet.planet_id == active.planet_id
    eff_b, _ = _effective_building_levels_and_energy(state, res_planet, is_active_planet=is_active_res)
    for step in pre_steps:
        if str(step.get("kind") or "") != "RESEARCH":
            continue
        rkey = str(step.get("key") or "").strip().lower()
        target = coerce_int(step.get("target"), 0)
        if not rkey or eff_researches.get(rkey, 0) >= target:
            continue
        if catalog.missing_prerequisites("research", rkey, buildings=eff_b, researches=eff_researches):
            return
        if is_active_res and rkey not in research_offers:
            return
        reason = f"Opening table: {step.get('reason') or rkey} ({eff_researches.get(rkey, 0)}/{target})"
        plan.append(
            _make_research_action(
                "P1",
                res_planet,
                state,
                rkey,
                reason,
                research_offers,
                research_queue_busy,
                allow_live=is_active_res,
            )
        )
        return


def _build_step_candidates(
    steps: Sequence[Mapping[str, object]],
    *,
    allowed_scopes: frozenset[str],
) -> list[tuple[int, int, str]]:
    out: list[tuple[int, int, str]] = []
    for step in steps:
        if str(step.get("kind") or "") != "BUILD":
            continue
        if str(step.get("scope") or "") not in allowed_scopes:
            continue
        bid = _building_id_from_key(step.get("key"))
        target = coerce_int(step.get("target"), 0)
        if bid is not None and target > 0:
            out.append((bid, target, str(step.get("reason") or f"Opening step b{bid}")))
    return out


def _pick_power_substitute(
    state: GameState,
    planet: PlanetState,
    *,
    is_active: bool,
    offers: Mapping[int, BuildingOffer],
    eff_b: Mapping[str, int],
    eff_r: Mapping[str, int],
    queue_full: bool,
    cfg: StrategyConfig,
) -> PlannedAction | None:
    p_bid, p_name, p_reason = _pick_best_power_building(
        planet,
        eff_b,
        eff_r,
        forbid_planetary_solar=cfg.forbid_planetary_solar,
        config=cfg,
    )
    if not _is_building_allowed_on_planet(planet, p_bid, offers):
        return None
    if not _planet_has_free_building_fields(planet):
        return None
    if catalog.missing_prerequisites("buildings", p_bid, buildings=eff_b, researches=eff_r):
        return None
    p_cur = _eff_level(planet, eff_b, p_bid)
    p_offer = offers.get(p_bid)
    if is_active and (p_offer is None or catalog.safe_optional_int(p_offer.target_level, None) != p_cur + 1):
        return None
    act = _make_build_action(
        "P1",
        planet,
        p_bid,
        p_name,
        f"Opening table power guard: {p_reason}",
        offers,
        effective_level=p_cur,
        researches=eff_r,
        allow_remote_colony_build=cfg.allow_multi_planet and not is_active,
    )
    return _apply_queue_cap_if_full(act, queue_full=queue_full)


def _select_planet_build_action(
    state: GameState,
    planet: PlanetState,
    *,
    is_active: bool,
    is_homeworld: bool,
    candidates: Sequence[tuple[int, int, str]],
    eff_researches: Mapping[str, int],
    queue_full: bool,
    cfg: StrategyConfig,
    plan: Sequence[PlannedAction],
) -> PlannedAction | None:
    if _plan_has_p1_power_guard(plan, planet.planet_id):
        return None
    offers = _offer_map(planet)
    eff_b, proj_net = _effective_building_levels_and_energy(state, planet, is_active_planet=is_active)
    if not _planet_has_free_building_fields(planet):
        return None

    unmet = [(bid, tgt, rsn) for bid, tgt, rsn in candidates if _eff_level(planet, eff_b, bid) < tgt]
    if is_homeworld and any(bid == BLAST_FURNACE for bid, _tgt, _rsn in unmet):
        res_met = _safe_strategy_int(getattr(planet.resources, "metal", 0), 0)
        res_kry = _safe_strategy_int(getattr(planet.resources, "kryptonite", 0), 0)
        if homeworld_blast_catchup_needed(
            state,
            planet,
            cfg,
            pig_lvl=_eff_level(planet, eff_b, PIG_IRON_MINE),
            blast_lvl=_eff_level(planet, eff_b, BLAST_FURNACE),
            res_met=res_met,
            res_kry=res_kry,
        ):
            blast_first = [item for item in unmet if item[0] == BLAST_FURNACE]
            others = [
                item for item in unmet if item[0] != BLAST_FURNACE and item[0] not in (PIG_IRON_MINE, KRYPTONITE_MINE)
            ]
            mine_tail = [item for item in unmet if item[0] in (PIG_IRON_MINE, KRYPTONITE_MINE)]
            unmet = [*blast_first, *others, *mine_tail]

    for bid, tgt, rsn in unmet:
        if not _is_building_allowed_on_planet(planet, bid, offers):
            continue
        if catalog.missing_prerequisites("buildings", bid, buildings=eff_b, researches=eff_researches):
            continue
        cur_lvl = _eff_level(planet, eff_b, bid)
        offer = offers.get(bid)
        if is_active and (offer is None or catalog.safe_optional_int(offer.target_level, None) != cur_lvl + 1):
            continue
        b_info = catalog.BUILDING_BY_ID.get(bid)
        fallback_name = (
            str(b_info["name"]) if isinstance(b_info, Mapping) and b_info.get("name") else f"Building b{bid}"
        )
        act = _make_build_action(
            "P1",
            planet,
            bid,
            fallback_name,
            f"Opening table: {rsn} ({cur_lvl}/{tgt})",
            offers,
            effective_level=cur_lvl,
            researches=eff_researches,
            allow_remote_colony_build=cfg.allow_multi_planet and not is_active,
        )
        act = _apply_queue_cap_if_full(act, queue_full=queue_full)
        if bid not in _POWER_BUILDING_IDS and proj_net is not None:
            guarded = hold_if_negative_projected_energy(act, projected_net=proj_net)
            if guarded is not act:
                power_sub = _pick_power_substitute(
                    state,
                    planet,
                    is_active=is_active,
                    offers=offers,
                    eff_b=eff_b,
                    eff_r=eff_researches,
                    queue_full=queue_full,
                    cfg=cfg,
                )
                return power_sub if power_sub is not None else guarded
        return act
    return None


def append_opening_table_actions(
    state: GameState,
    active: PlanetState,
    planets_to_check: Sequence[PlanetState],
    *,
    research_offers: Mapping[str, ResearchOffer],
    active_queue_full: bool,
    research_queue_busy: bool,
    cfg: StrategyConfig,
    plan: list[PlannedAction],
    now_ts: float | None = None,
) -> None:
    """Promote unmet actionable `opening_table.json` milestones to P1 before planet-cap handoff."""
    if _should_skip_opening(state, cfg, plan, now_ts=now_ts):
        return
    table = load_opening_table()
    phases = table.get("phases")
    if not isinstance(phases, Mapping):
        return
    raw_pre = phases.get("pre_colony")
    raw_exp = phases.get("colonize_expand")
    pre_steps = [s for s in raw_pre if isinstance(s, Mapping)] if isinstance(raw_pre, Sequence) else []
    exp_steps = [s for s in raw_exp if isinstance(s, Mapping)] if isinstance(raw_exp, Sequence) else []
    selected = table.get("selected_policy")
    engine_colonies = coerce_int(selected.get("engine_colonies") if isinstance(selected, Mapping) else 3, 3)

    _, eff_researches = _build_effective_researches(state)
    hw_id = homeworld_planet_id(state)
    hw = next((p for p in state.planets if p.planet_id == hw_id), None)

    _emit_opening_research(
        state,
        active,
        hw,
        planets_to_check,
        pre_steps=pre_steps,
        eff_researches=eff_researches,
        research_offers=research_offers,
        research_queue_busy=research_queue_busy,
        cfg=cfg,
        plan=plan,
    )

    col_ranks = {
        p.planet_id: idx
        for idx, p in enumerate(
            [pl for pl in state.planets if _norm_planet_type(pl) == "normal" and pl.planet_id != hw_id],
            start=1,
        )
    }

    for planet in planets_to_check:
        if _norm_planet_type(planet) != "normal":
            continue
        is_hw = planet.planet_id == hw_id
        if is_hw:
            candidates = _build_step_candidates(pre_steps, allowed_scopes=frozenset({"homeworld"}))
            if eff_researches.get("r4", 0) >= 8 or all(
                _eff_level(
                    planet,
                    _effective_building_levels_and_energy(
                        state, planet, is_active_planet=(planet.planet_id == active.planet_id)
                    )[0],
                    bid,
                )
                >= tgt
                for bid, tgt, _ in candidates
            ):
                candidates.extend(_build_step_candidates(exp_steps, allowed_scopes=frozenset({"homeworld"})))
        else:
            rank = col_ranks.get(planet.planet_id, 999)
            scopes = (
                frozenset({"engine_colony", "colony"}) if rank <= max(0, engine_colonies) else frozenset({"colony"})
            )
            candidates = _build_step_candidates(exp_steps, allowed_scopes=scopes)

        act = _select_planet_build_action(
            state,
            planet,
            is_active=(planet.planet_id == active.planet_id),
            is_homeworld=is_hw,
            candidates=candidates,
            eff_researches=eff_researches,
            queue_full=active_queue_full if planet.planet_id == active.planet_id else False,
            cfg=cfg,
            plan=plan,
        )
        if act is not None:
            plan.append(act)


__all__ = ["append_opening_table_actions"]
