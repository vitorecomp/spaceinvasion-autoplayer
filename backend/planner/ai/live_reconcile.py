"""Live reconciliation mapping a saved AI-Planner path onto causally ready ``PlannedAction``s."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import logging
from typing import cast

from backend.core.account_end import resolve_remaining_end_hours
from backend.core.coercion import coerce_int
from backend.core.config import StrategyConfig
from backend.core.model import GameState as LegacyGameState
from backend.core.model import PlanetState, PlannedAction
from backend.planner import research_program, starbase_program
from backend.planner._spy_safety_research import plan_spy_safety_research_action, spy_safety_research_needed
from backend.planner._urplasma_co import merge_ai_plan_research_rows
from backend.planner.ai._end_date import resolve_end_date_filter_params, step_kept_under_end_date
from backend.planner.ai._lab_jit import deferred_lab_planet_target, is_step_deferred_lab_build
from backend.planner.ai._reconcile_fields import (
    _field_conflict_candidates,
    _is_planet_demolish_energy_safe,
    _resolve_plan_demolish_floors_by_planet,
)
from backend.planner.ai._reconcile_helpers import (
    ReadConfigLike,
    _is_stale_remote_resource_wait,
    _resolve_in_flight_buildings,
    _resolve_in_flight_research,
    config_max_build_slots,
    index_planets,
)
from backend.planner.ai._reconcile_solar import reconcile_ships_step
from backend.planner.ai._reconcile_steps import (
    merge_starbase_program_actions,
    reconcile_build_step,
    reconcile_research_step,
)
from backend.planner.ai._types import GameStateLike, PlanetLike, ResearchOfferLike
from backend.planner.ai.live_fill import plan_live_fill_actions
from backend.planner.eta import attach_action_etas
from backend.planner.storage_truth import merge_storage_truth_actions
from backend.planner.urplasma_research import plan_balanced_lab_research, resolve_urplasma_lab_share

_LOGGER = logging.getLogger(__name__)
_FILL_RECOVERABLE_ERRORS = (ValueError, TypeError, KeyError, LookupError, ArithmeticError, AttributeError)


def _select_lab_planet(state: GameStateLike, non_raid_planets: Sequence[PlanetLike]) -> PlanetLike | None:
    if not non_raid_planets:
        return None
    best_lab = max(
        non_raid_planets,
        key=lambda p: (
            p.building_level(8),
            1 if (state.active_planet_id is not None and p.planet_id == state.active_planet_id) else 0,
        ),
    )
    return best_lab if best_lab.building_level(8) >= 1 else None


def _attach_etas(state: GameStateLike, actions: Sequence[PlannedAction]) -> list[PlannedAction]:
    raw_attached = attach_action_etas(cast(LegacyGameState, state), actions)
    return [act for act in raw_attached if isinstance(act, PlannedAction)]


def _append_step_action(
    state: GameStateLike,
    step: Mapping[str, object],
    config: ReadConfigLike,
    *,
    planets_by_id: Mapping[int, PlanetLike],
    planets_by_coords: Mapping[str, PlanetLike],
    handled_planets: set[int],
    handled_shipyard_planets: set[int],
    in_flight_buildings: Mapping[int, Mapping[str, int]],
    planet_queue_counts: Mapping[int, int],
    max_build_slots: int,
    allow_multi_planet: bool,
    allow_live_demolition: bool,
    demolish_floors_by_pid: Mapping[int, Mapping[str, int]],
    lab_planet: PlanetLike | None,
    in_flight_research: Mapping[str, int],
    research_queue_busy: bool,
    research_offers_by_key: Mapping[str, ResearchOfferLike],
    prog_active: bool,
    handled_research: bool,
    actions: list[PlannedAction],
    field_conflicts: list[dict[str, object]],
    rem_end_h: float | None = None,
    payback_window_days: float = 14.0,
    deferred_lab: tuple[int, str] | None = None,
) -> bool:
    kind = str(step.get("kind") or "").strip().upper()
    if kind in ("COLONIZE_PREVIEW", "COLONIZE", "DEMOLISH", "DEMOLISH_BUILDING"):
        return handled_research
    entity_key = str(step.get("entity_key") or "").strip()
    target_level = coerce_int(step.get("target_level"), 0)
    seq = coerce_int(step.get("seq"), 0)
    if not entity_key or target_level <= 0:
        return handled_research
    if rem_end_h is not None and not step_kept_under_end_date(
        step,
        rem_end_h=rem_end_h,
        payback_window_days=payback_window_days,
        teleporter_auto=resolve_end_date_filter_params(config)[1],
    ):
        return handled_research
    if kind == "BUILD":
        if is_step_deferred_lab_build(step, entity_key, deferred_lab):
            return handled_research
        action, conflict = reconcile_build_step(
            state,
            step,
            entity_key=entity_key,
            target_level=target_level,
            seq=seq,
            planets_by_id=planets_by_id,
            planets_by_coords=planets_by_coords,
            handled_planets=handled_planets,
            in_flight_buildings=in_flight_buildings,
            planet_queue_counts=planet_queue_counts,
            max_build_slots=max_build_slots,
            allow_multi_planet=allow_multi_planet,
            allow_live_demolition=allow_live_demolition,
            demolish_floors_by_pid=demolish_floors_by_pid,
        )
        if action is not None:
            actions.append(action)
        if conflict is not None:
            field_conflicts.append(conflict)
    elif kind == "SHIPS":
        ship_action = reconcile_ships_step(
            state,
            step,
            config,
            entity_key=entity_key,
            target_level=target_level,
            seq=seq,
            planets_by_id=planets_by_id,
            planets_by_coords=planets_by_coords,
            handled_shipyard_planets=handled_shipyard_planets,
            in_flight_buildings=in_flight_buildings,
            allow_multi_planet=allow_multi_planet,
        )
        if ship_action is not None:
            actions.append(ship_action)
    elif kind == "RESEARCH" and not handled_research and not prog_active:
        res_action = reconcile_research_step(
            state,
            step,
            config,
            entity_key=entity_key,
            target_level=target_level,
            seq=seq,
            lab_planet=lab_planet,
            in_flight_research=in_flight_research,
            research_queue_busy=research_queue_busy,
            research_offers_by_key=research_offers_by_key,
            allow_multi_planet=allow_multi_planet,
        )
        if res_action is not None:
            actions.append(res_action)
            return True
    return handled_research


def _finalize_reconciled_actions(
    state: GameStateLike,
    plan_result: Mapping[str, object],
    config: ReadConfigLike,
    actions: list[PlannedAction],
    *,
    prog_active: bool,
    spy_safety_active: bool,
    research_queue_busy: bool,
    in_flight_research: Mapping[str, int],
    lab_planet: PlanetLike | None,
    sb_active: bool,
    in_flight_buildings: Mapping[int, Mapping[str, int]],
    planet_queue_counts: Mapping[int, int],
    max_build_slots: int,
    storage_excluded_pids: frozenset[int],
    planned_research_rows: Sequence[Mapping[str, object]] | None,
    urplasma_lab_ledger: Mapping[str, object] | None,
    space_pass_status: Mapping[str, object] | None,
    now_ts: float | None,
    include_starbase_sink: bool = True,
) -> list[PlannedAction]:
    if not prog_active and not spy_safety_active and not (research_queue_busy or in_flight_research):
        lab_b8 = max(0, lab_planet.building_level(8)) if lab_planet is not None else 0
        merged_rows = merge_ai_plan_research_rows(plan_result, planned_research_rows)
        has_opt_res = any(a.kind == "RESEARCH" and "Horizon optimizer" in str(a.reason or "") for a in actions)
        if (
            has_opt_res
            or bool(planned_research_rows)
            or (
                urplasma_lab_ledger is not None
                and (bool(merged_rows) or (resolve_urplasma_lab_share(config) > 0.0 and lab_b8 >= 10))
            )
        ):
            bal_act, _bal_meta = plan_balanced_lab_research(
                cast(LegacyGameState, state),
                config,
                planned_research_rows=merged_rows,
                urplasma_lab_ledger=urplasma_lab_ledger,
                space_pass_status=space_pass_status,
                ai_plan_result=plan_result,
                existing_plan=actions,
                research_queue_busy=False,
                lab_planet=cast(PlanetState, lab_planet) if lab_planet is not None else None,
                now_ts=now_ts,
            )
            # Single Research Planner authority (#965): never leave raw AI RESEARCH steps to launch standalone.
            actions = [a for a in actions if a.kind != "RESEARCH"]
            if bal_act is not None:
                actions.append(bal_act)
    if sb_active:
        actions = merge_starbase_program_actions(
            state,
            config,
            actions,
            planned_research_rows=planned_research_rows,
            now_ts=now_ts,
            plan_result=plan_result,
            include_sink=include_starbase_sink,
        )
    actions = merge_storage_truth_actions(
        cast(LegacyGameState, state),
        cast(StrategyConfig, config),
        actions,
        in_flight_buildings=in_flight_buildings,
        planet_queue_counts=planet_queue_counts,
        max_build_slots=max_build_slots,
        exclude_planet_ids=storage_excluded_pids,
        now_ts=now_ts,
    )
    if actions and bool(config.ai_adaptive_execution):
        try:
            actions.extend(plan_live_fill_actions(state, plan_result, config, actions, now_ts=now_ts))
        except _FILL_RECOVERABLE_ERRORS as exc:
            _LOGGER.warning("AI-Planner live fill rule failed; continuing with core actions: %s", exc)
    if actions:
        actions = _attach_etas(state, actions)
    return actions


def _reconcile_program_research(
    state: GameStateLike,
    config: ReadConfigLike,
    *,
    prog_active: bool,
    spy_safety_active: bool,
    research_queue_busy: bool,
    in_flight_research: Mapping[str, int],
    lab_planet: PlanetLike | None,
    actions: list[PlannedAction],
    now_ts: float | None = None,
) -> bool:
    if prog_active:
        prog_action = research_program.plan_program_research_action(
            state,
            config,
            research_queue_busy=research_queue_busy or bool(in_flight_research),
            lab_planet=lab_planet,
            now_ts=now_ts,
        )
        if prog_action is not None:
            actions.append(prog_action)
        return True
    if spy_safety_active and not (research_queue_busy or in_flight_research):
        spy_act = plan_spy_safety_research_action(state, config, research_queue_busy=False, lab_planet=lab_planet)
        if spy_act is not None:
            actions.append(spy_act)
            return True
    return False


def _extract_step_maps(plan_result: Mapping[str, object]) -> list[Mapping[str, object]]:
    raw_steps = plan_result.get("steps") if isinstance(plan_result, Mapping) else None
    if not isinstance(raw_steps, Sequence) or isinstance(raw_steps, (str, bytes)):
        return []
    return [s for s in raw_steps if isinstance(s, Mapping)]


def reconcile_live_ai_actions(
    state: GameStateLike,
    plan_result: Mapping[str, object],
    config: ReadConfigLike,
    *,
    planned_research_rows: Sequence[Mapping[str, object]] | None = None,
    urplasma_lab_ledger: Mapping[str, object] | None = None,
    space_pass_status: Mapping[str, object] | None = None,
    now_ts: float | None = None,
    include_starbase_sink: bool = True,
) -> tuple[list[PlannedAction], list[dict[str, object]]]:
    """Map a saved AI-Planner sequential plan onto live causally ready ``PlannedAction``s."""
    if not (state.planets or ()):
        return [], []
    prog_active = research_program.program_blocks_other_research(state, config, now_ts=now_ts)
    sb_active = starbase_program.program_unlock_active(state, config)
    spy_safety_active = spy_safety_research_needed(state)
    step_maps = _extract_step_maps(plan_result)

    planets_by_id, planets_by_coords, non_raid_planets = index_planets(state.planets or ())
    in_flight_buildings, planet_queue_counts = _resolve_in_flight_buildings(state)
    in_flight_research, research_queue_busy = _resolve_in_flight_research(state, now_ts=now_ts)
    max_build_slots, allow_multi_planet = config_max_build_slots(config), bool(config.allow_multi_planet)
    research_offers_by_key: dict[str, ResearchOfferLike] = {
        rk: roff for roff in (state.research_offers or ()) if (rk := str(roff.research_key or "").strip())
    }
    lab_planet = _select_lab_planet(state, non_raid_planets)
    allow_live_demolition, demolish_floors_by_pid = _resolve_plan_demolish_floors_by_planet(
        plan_result, planets_by_id, planets_by_coords
    )

    actions: list[PlannedAction] = []
    field_conflicts: list[dict[str, object]] = []
    handled_planets, handled_shipyard_planets = set[int](), set[int]()
    handled_research = _reconcile_program_research(
        state,
        config,
        prog_active=prog_active,
        spy_safety_active=spy_safety_active,
        research_queue_busy=research_queue_busy,
        in_flight_research=in_flight_research,
        lab_planet=lab_planet,
        actions=actions,
        now_ts=now_ts,
    )

    rem_end_h, pb_win_d = resolve_remaining_end_hours(state, config), resolve_end_date_filter_params(config)[0]
    deferred_lab = deferred_lab_planet_target(state, lab_planet, step_maps, config, in_flight_buildings, now_ts=now_ts)
    for step in step_maps:
        handled_research = _append_step_action(
            state,
            step,
            config,
            planets_by_id=planets_by_id,
            planets_by_coords=planets_by_coords,
            handled_planets=handled_planets,
            handled_shipyard_planets=handled_shipyard_planets,
            in_flight_buildings=in_flight_buildings,
            planet_queue_counts=planet_queue_counts,
            max_build_slots=max_build_slots,
            allow_multi_planet=allow_multi_planet,
            allow_live_demolition=allow_live_demolition,
            demolish_floors_by_pid=demolish_floors_by_pid,
            lab_planet=lab_planet,
            in_flight_research=in_flight_research,
            research_queue_busy=research_queue_busy,
            research_offers_by_key=research_offers_by_key,
            prog_active=prog_active,
            handled_research=handled_research,
            actions=actions,
            field_conflicts=field_conflicts,
            rem_end_h=rem_end_h,
            payback_window_days=pb_win_d,
            deferred_lab=deferred_lab,
        )

    actions = _finalize_reconciled_actions(
        state,
        plan_result,
        config,
        actions,
        prog_active=prog_active,
        spy_safety_active=spy_safety_active,
        research_queue_busy=research_queue_busy,
        in_flight_research=in_flight_research,
        lab_planet=lab_planet,
        sb_active=sb_active,
        in_flight_buildings=in_flight_buildings,
        planet_queue_counts=planet_queue_counts,
        max_build_slots=max_build_slots,
        storage_excluded_pids=frozenset(demolish_floors_by_pid) if allow_live_demolition else frozenset(),
        planned_research_rows=planned_research_rows,
        urplasma_lab_ledger=urplasma_lab_ledger,
        space_pass_status=space_pass_status,
        now_ts=now_ts,
        include_starbase_sink=include_starbase_sink,
    )
    return actions, field_conflicts


__all__ = [
    "_field_conflict_candidates",
    "_is_planet_demolish_energy_safe",
    "_is_stale_remote_resource_wait",
    "_resolve_in_flight_buildings",
    "_resolve_in_flight_research",
    "_resolve_plan_demolish_floors_by_planet",
    "reconcile_live_ai_actions",
]
