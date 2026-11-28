"""Priority-band ranking, deduplication, and tutorial/economy phase routing for plan assembly."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.combat.slot_yardstick import parse_reason_rph
from backend.core import catalog
from backend.core.action_priority import extract_yardstick_r_hi_floor, is_high_value_recycle
from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlanetState, ResearchOffer
from backend.core.raid_slots import is_large_raid
from backend.planner.heuristics._common import (
    _norm_planet_type,
    _offer_map,
    _safe_strategy_str,
    _ship_offer_map,
)
from backend.planner.heuristics._queues import (
    _count_planet_building_queues,
    _effective_building_levels_and_energy,
    _max_build_slots,
    _queued_building_counts,
)
from backend.planner.heuristics._shipyard_quota_guards import apply_economy_shipyard_quota_guards
from backend.planner.heuristics._types import (
    AI_ALIEN_FLEET_TAG,
    AI_INFRA_CARGO_TAG,
    AI_RAID_CARGO_TAG,
    COLONY_ESCAPE_RESERVE_TAG,
    RUBBLE_FLEET_ORDER_TAG,
    PlannedAction,
)
from backend.planner.heuristics.economy import _plan_economy_for_planet
from backend.planner.heuristics.tutorial import _plan_tutorial_actions

_PRIORITY_RANK: dict[str, int] = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}


def dedupe_actions(actions: Sequence[PlannedAction]) -> list[PlannedAction]:
    deduped: list[PlannedAction] = []
    seen_keys: set[tuple[str, int, int | None, str]] = set()
    for act in actions:
        key = (act.kind, act.planet_id, act.target_id, act.target_name)
        if key not in seen_keys:
            seen_keys.add(key)
            deduped.append(act)
    return deduped


def summarize_plan(actions: Sequence[PlannedAction]) -> dict[str, object]:
    """Return deterministic priority/kind/planet summary counts for a heuristic plan."""
    by_priority: dict[str, int] = {}
    by_kind: dict[str, int] = {}
    by_planet: dict[str, int] = {}
    for act in actions:
        by_priority[act.priority] = by_priority.get(act.priority, 0) + 1
        by_kind[act.kind] = by_kind.get(act.kind, 0) + 1
        by_planet[str(act.planet_id)] = by_planet.get(str(act.planet_id), 0) + 1
    first = next((a for a in actions if a.executable_now), None)
    return {
        "total": len(actions),
        "executable_now": sum(1 for a in actions if a.executable_now),
        "by_priority": by_priority,
        "by_kind": by_kind,
        "by_planet_id": by_planet,
        "first_executable": (
            None
            if first is None
            else {
                "priority": first.priority,
                "kind": first.kind,
                "planet_id": first.planet_id,
                "target_name": first.target_name,
                "target_level": first.target_level,
            }
        ),
    }


def _hi_recycle_subrank(
    act: PlannedAction, *, state: object | None = None, recycle_floor_rph: float | None = None
) -> tuple[int, int] | None:
    eff = (
        recycle_floor_rph
        if recycle_floor_rph is not None
        else (
            extract_yardstick_r_hi_floor(state, act.planet_id)
            if (state is not None and act.kind == "RECYCLE")
            else None
        )
    )
    if not is_high_value_recycle(act, rph_floor=eff):
        return None
    return (1, -min(1_000_000_000, max(1, round(parse_reason_rph(act.reason) or 0.0))))


def fleet_subrank(
    act: PlannedAction, *, state: object | None = None, recycle_floor_rph: float | None = None
) -> tuple[int, int]:
    if act.priority == "P0":
        return (0, 0 if act.kind == "ALERT_HOSTILE" else (1 if act.kind == "ESCAPE_FLIGHT" else 2))
    if act.priority == "P1":
        if act.kind == "CLAIM_TUTORIAL":
            return (0, -2)
        if act.kind in ("ESCAPE_FLIGHT", "RECALL_FLEET"):
            return (0, -1)
        if act.kind == "ABANDON_COLONY":
            return (0, 0)
        if act.kind == "SPECIALIZATION_SPEND":
            return (0, 1)
        if act.kind == "SPY":
            return (0, 1 if "(free slot)" in _safe_strategy_str(act.target_name).lower() else 2)
        if act.kind == "TRANSPORT":
            return (0, 3)
        if act.kind == "COLONIZE":
            return (0, 4)
        if act.kind == "ALIEN_ATTACK":
            return (0, 5)
        if act.kind == "ATTACK":
            return (0, 6)
        if act.kind == "BUILD_SHIP" and catalog.safe_optional_int(act.target_id, None) == 8:
            return (0, 7)
        if act.kind == "BUILD_SHIP" and catalog.safe_optional_int(act.target_id, None) == 10:
            return (0, 8)
        if act.kind == "BUILD_SHIP" and (
            AI_RAID_CARGO_TAG in _safe_strategy_str(act.reason) or act.target_id in (1, 4)
        ):
            return (0, 8)
        if act.kind == "SCAN_GALAXY":
            return (0, 9)
        return (1, 0)
    if act.priority == "P2":
        rsn = _safe_strategy_str(act.reason)
        if act.kind == "BUILD_SHIP" and (
            AI_INFRA_CARGO_TAG in rsn or AI_RAID_CARGO_TAG in rsn or COLONY_ESCAPE_RESERVE_TAG in rsn
        ):
            return (0, 5)
        if act.kind == "BUILD_SHIP" and AI_ALIEN_FLEET_TAG in rsn:
            return (0, 6)
        if RUBBLE_FLEET_ORDER_TAG in rsn and act.kind in ("BUILD", "BUILD_SHIP"):
            return (0, 7)
        if (rec_sub := _hi_recycle_subrank(act, state=state, recycle_floor_rph=recycle_floor_rph)) is not None:
            return rec_sub
        if act.kind == "SPY":
            return (1 if "(free slot)" in _safe_strategy_str(act.target_name).lower() else 2, 0)
        if act.kind == "COLONIZE":
            return (3, 5)
        if act.kind == "ATTACK" and is_large_raid(act):
            rph_val = max(0, round(parse_reason_rph(rsn) or 0.0))
            return (4, -min(1_000_000_000, rph_val))
        if act.kind == "TRANSPORT":
            return (4, 2)
        if act.kind == "STATION":
            return (4, 5)
        if act.kind in ("ATTACK", "RECYCLE"):
            return (5, 0)
        if act.kind == "RESEARCH":
            return (5, 4 if act.target_id in (3, 4) else 5)
        return (6, 0)
    return (0, 0)


def plan_band_subrank(
    act: PlannedAction,
    *,
    state: object | None = None,
    recycle_floor_rph: float | None = None,
) -> tuple[int, int]:
    if act.priority == "P1":
        if act.kind == "CLAIM_TUTORIAL":
            return (0, -2)
        if act.kind in ("ESCAPE_FLIGHT", "RECALL_FLEET"):
            return (0, -1)
        if act.kind == "ABANDON_COLONY":
            return (0, 0)
        if act.kind == "SPECIALIZATION_SPEND":
            return (0, 1)
        if act.kind == "SPY":
            return (0, 1 if "(free slot)" in _safe_strategy_str(act.target_name).lower() else 2)
        if act.kind == "MERCHANT_TRADE":
            return (0, 3)
        if act.kind == "TRANSPORT":
            return (0, 4)
        if act.kind == "COLONIZE":
            return (0, 5)
        if act.kind == "ALIEN_ATTACK":
            return (0, 5)
        if act.kind == "ATTACK":
            return (0, 6)
        if act.kind == "BUILD_SHIP" and catalog.safe_optional_int(act.target_id, None) == 8:
            return (0, 7)
        if (
            act.kind == "BUILD_SHIP"
            and catalog.safe_optional_int(act.target_id, None) == 10
            and (
                "designated spy" in _safe_strategy_str(act.reason).lower()
                or "first spy probe" in _safe_strategy_str(act.reason).lower()
            )
        ):
            return (0, 8)
        if act.kind == "SCAN_GALAXY":
            return (0, 9)
        if "negative energy" in _safe_strategy_str(act.reason).lower():
            return (1, 0)
        rsn_s = _safe_strategy_str(act.reason)
        if act.kind == "BUILD_SHIP" and AI_RAID_CARGO_TAG in rsn_s:
            return (1, 5)
        if act.kind == "RESEARCH" and rsn_s.startswith(("Research program:", "Urplasma-extraction:")):
            return (2, 0)
        if rsn_s.startswith(("Starbase program:", "Starbase capacity:")):
            return (2, 1)
        return (2, 2)
    if act.priority != "P2":
        return (0, 0)
    if act.kind == "MERCHANT_TRADE":
        return (-1, 0)
    if act.kind == "CLAIM_TUTORIAL":
        return (0, 0)
    if act.kind == "SPACE_PASS_CLAIM":
        return (0, 5)
    if (rec_sub := _hi_recycle_subrank(act, state=state, recycle_floor_rph=recycle_floor_rph)) is not None:
        return rec_sub
    if act.kind == "SPY":
        return (1 if "(free slot)" in _safe_strategy_str(act.target_name).lower() else 2, 0)
    if act.kind == "ALIEN_PROBE":
        return (2, 6)
    if act.kind == "TRANSPORT" and not _safe_strategy_str(act.reason).startswith("Hub convoy:"):
        return (3, 0)
    if act.kind == "COLONIZE":
        return (4, 0)
    if act.kind == "STATION":
        return (4, 5)
    rsn_p2 = _safe_strategy_str(act.reason)
    if RUBBLE_FLEET_ORDER_TAG in rsn_p2 and act.kind in ("BUILD", "BUILD_SHIP"):
        return (4, 8)
    if act.kind == "BUILD" and rsn_p2.startswith("Teleporter experiment:"):
        return (4, 9)
    if (act.kind == "BUILD_SHIP" and AI_ALIEN_FLEET_TAG in rsn_p2) or act.kind == "TRANSPORT":
        return (5, 1)
    if act.kind == "BUILD_SHIP" and rsn_p2.startswith(("Starbase program:", "Starbase sink:")):
        return (5, 2)
    if act.kind == "RESEARCH":
        return (5, -1 if act.target_id in (3, 4) else 0)
    return (5, 0)


def _append_cross_planet_economy(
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
    all_mines: list[tuple[float, PlannedAction]] = []
    all_advisories: list[PlannedAction] = []
    for planet in planets_to_check:
        if _norm_planet_type(planet) == "raid":
            continue
        is_active = planet.planet_id == active.planet_id
        eff_b, proj_net = _effective_building_levels_and_energy(state, planet, is_active_planet=is_active)
        planet_q_full = (
            active_queue_full
            if is_active
            else _count_planet_building_queues(state, planet, is_active_planet=False) >= _max_build_slots(planet, state)
        )
        mines, extra_builds, adv = _plan_economy_for_planet(
            state,
            planet,
            _offer_map(planet),
            research_offers if is_active else {},
            _ship_offer_map(planet),
            eff_b,
            proj_net,
            planet_q_full,
            research_queue_busy,
            cfg.allow_multi_planet and not is_active,
            cfg,
            now_ts=now_ts,
        )
        all_mines.extend(mines)
        plan.extend(extra_builds)
        all_advisories.extend(adv)

    all_mines.sort(key=lambda pair: pair[0])
    plan.extend(act for _, act in all_mines)
    plan.extend(apply_economy_shipyard_quota_guards(state, all_advisories, cfg=cfg, existing_plan=plan, now_ts=now_ts))


def plan_tutorial_or_economy(
    state: GameState,
    active: PlanetState,
    planets_to_check: Sequence[PlanetState],
    *,
    research_offers: Mapping[str, ResearchOffer],
    queued_counts: Mapping[int, int],
    active_queue_full: bool,
    research_queue_busy: bool,
    cfg: StrategyConfig,
    plan: list[PlannedAction],
    now_ts: float | None = None,
) -> list[PlannedAction]:
    active_offers = _offer_map(active)
    active_eff, active_proj_net = _effective_building_levels_and_energy(state, active, is_active_planet=True)
    if state.tutorial and state.tutorial.can_complete:
        plan.append(
            PlannedAction(
                priority="P2",
                kind="CLAIM_TUTORIAL",
                planet_id=active.planet_id,
                planet_coords=_safe_strategy_str(active.coords),
                target_name=(
                    f"Tutorial {catalog.fmt_compact_int(state.tutorial.step)}/"
                    f"{catalog.fmt_compact_int(state.tutorial.total_steps)} Reward"
                ),
                reason=f"All tasks complete; claim {_safe_strategy_str(state.tutorial.reward_text) or 'tutorial reward'}",
                executable_now=True,
            )
        )

    tutorial_actions: list[PlannedAction] = []
    if state.tutorial and not state.tutorial.can_complete:
        for tut_planet in planets_to_check:
            if _norm_planet_type(tut_planet) == "raid":
                continue
            is_tut_active = tut_planet.planet_id == active.planet_id
            if is_tut_active:
                t_offers, t_eff, t_proj_net = active_offers, active_eff, active_proj_net
                t_q_counts: Mapping[int, int] = queued_counts
                t_q_full, t_r_offers = active_queue_full, research_offers
            else:
                t_offers = _offer_map(tut_planet)
                t_eff, t_proj_net = _effective_building_levels_and_energy(state, tut_planet, is_active_planet=False)
                t_q_counts = _queued_building_counts(state, tut_planet, is_active_planet=False)
                t_q_full = _count_planet_building_queues(state, tut_planet, is_active_planet=False) >= _max_build_slots(
                    tut_planet, state
                )
                t_r_offers = {}
            tutorial_actions = _plan_tutorial_actions(
                state,
                tut_planet,
                t_offers,
                t_r_offers,
                t_q_counts,
                t_eff,
                t_proj_net,
                t_q_full,
                research_queue_busy,
                cfg,
                allow_remote_colony_build=(cfg.allow_multi_planet and not is_tut_active),
                allow_live_research=is_tut_active,
            )
            if tutorial_actions:
                break

    if tutorial_actions:
        plan.extend(tutorial_actions)
    if state.tutorial and state.tutorial.can_complete:
        return tutorial_actions

    _append_cross_planet_economy(
        state,
        active,
        planets_to_check,
        research_offers=research_offers,
        active_queue_full=active_queue_full,
        research_queue_busy=research_queue_busy,
        cfg=cfg,
        plan=plan,
        now_ts=now_ts,
    )
    return tutorial_actions


def fleet_action_sort_key(
    action: PlannedAction, *, state: object | None = None, recycle_floor_rph: float | None = None
) -> tuple[int, int, tuple[int, int]]:
    """Return sort key ordering Fleet Planner actions by priority band, readiness, and tactical rank."""
    return (
        _PRIORITY_RANK.get(action.priority, 9),
        -1 if action.kind == "ALERT_HOSTILE" else (0 if action.executable_now else 1),
        fleet_subrank(action, state=state, recycle_floor_rph=recycle_floor_rph),
    )


def plan_band_sort_key(action: PlannedAction, *, state: object | None = None) -> tuple[int, int, tuple[int, int]]:
    """Return sort key ordering heuristic plan actions with value-ranked RECYCLEs."""
    return (
        _PRIORITY_RANK.get(action.priority, 9),
        0 if action.executable_now else 1,
        plan_band_subrank(action, state=state),
    )
