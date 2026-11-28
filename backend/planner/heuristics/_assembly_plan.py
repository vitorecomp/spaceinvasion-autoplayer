"""Pre-throttle heuristic plan builder shared by plan assembly and Blast furnace checks."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlanetState
from backend.planner import alien_wave_rules, research_program, starbase_program
from backend.planner._escape_recall import plan_escape_recall_actions
from backend.planner._spy_safety_research import plan_spy_safety_research_action
from backend.planner._standing_save import plan_standing_starbase_save_actions
from backend.planner.heuristics._assembly_guards import (
    append_hostile_escape_actions,
    append_negative_energy_guard,
    select_planets_and_abandon_actions,
)
from backend.planner.heuristics._assembly_pre import (
    append_storage_overflow_guard,
    append_thermosolar_teardown_guard,
    append_warehouse_guards_and_cap_expansions,
)
from backend.planner.heuristics._assembly_rank import plan_tutorial_or_economy
from backend.planner.heuristics._cargo_helpers import (
    hold_program_steps_for_p1_raid_cargo,
    plan_raid_cargo_actions,
)
from backend.planner.heuristics._common import (
    _norm_planet_type,
    _offer_map,
    _research_offer_map,
)
from backend.planner.heuristics._escape_reserve import plan_colony_escape_build_actions
from backend.planner.heuristics._opening import append_opening_table_actions
from backend.planner.heuristics._queues import (
    _count_planet_building_queues,
    _effective_building_levels_and_energy,
    _max_build_slots,
    _queued_building_counts,
)
from backend.planner.heuristics._rubble_fleet_orders import append_rubble_event_fleet_and_wf_orders
from backend.planner.heuristics._tutorial_tasks import (
    _tutorial_colonize_task,
    _tutorial_fight_task,
    _tutorial_recycle_task,
    _tutorial_spy_task,
)
from backend.planner.heuristics._types import PlannedAction
from backend.planner.heuristics.fleet_missions import _plan_combat_and_raid_actions
from backend.planner.heuristics.tutorial import _plan_tutorial_fleet_milestones
from backend.planner.urplasma_research import plan_balanced_lab_research


def _append_alien_wave_actions(
    state: GameState,
    cfg: StrategyConfig,
    *,
    plan: list[PlannedAction],
    alien_status: Mapping[str, object] | None,
    priority_resource_need: Mapping[int, object] | None,
    now_ts: float | None,
) -> None:
    alien_atk_act = alien_wave_rules.plan_alien_attack_action(
        state,
        cfg,
        alien_status=alien_status,
        now_ts=now_ts,
    )
    if alien_atk_act is not None:
        plan.append(alien_atk_act)
    alien_probe_act = alien_wave_rules.plan_alien_probe_action(
        state,
        cfg,
        alien_status=alien_status,
        now_ts=now_ts,
    )
    if alien_probe_act is not None:
        plan.append(alien_probe_act)
    alien_warship_act = alien_wave_rules.plan_alien_warship_action(
        state,
        cfg,
        alien_status=alien_status,
        existing_plan=plan,
        priority_resource_need=priority_resource_need,
        now_ts=now_ts,
    )
    if alien_warship_act is not None:
        plan[:] = [
            a
            for a in plan
            if not (a.kind == "BUILD_SHIP" and a.planet_id == alien_warship_act.planet_id and a.target_id == 5)
        ]
        plan.append(alien_warship_act)


def _append_post_economy_phases(
    state: GameState,
    active: PlanetState,
    planets_to_check: Sequence[PlanetState],
    tutorial_actions: Sequence[PlannedAction],
    queued_counts: Mapping[int, int],
    *,
    active_queue_full: bool,
    cfg: StrategyConfig,
    scanned_systems: Mapping[str, float] | None,
    now_ts: float | None,
    include_combat: bool,
    priority_resource_need: Mapping[int, object] | None,
    plan: list[PlannedAction],
    alien_status: Mapping[str, object] | None = None,
    resource_weights: Mapping[str, float] | None = None,
    planned_research_rows: Sequence[Mapping[str, object]] | None = None,
) -> None:
    if state.tutorial and state.tutorial.can_complete:
        return
    if state.tutorial is not None:
        tut_emitted_b = {
            (a.planet_id, int(a.target_id))
            for a in tutorial_actions
            if a.kind in ("BUILD", "WAIT_RESOURCES") and a.target_id is not None
        }
        tut_emitted_r = {
            f"r{int(a.target_id)}" for a in tutorial_actions if a.kind == "RESEARCH" and a.target_id is not None
        }
        plan.extend(
            _plan_tutorial_fleet_milestones(
                state,
                active,
                cfg,
                planets_to_check=planets_to_check,
                emitted_build_ids=tut_emitted_b,
                emitted_res_keys=tut_emitted_r,
            )
        )
    append_warehouse_guards_and_cap_expansions(
        state, active, planets_to_check, queued_counts, active_queue_full=active_queue_full, cfg=cfg, plan=plan
    )
    if include_combat:
        raid_cargo_acts = plan_raid_cargo_actions(
            state,
            cfg,
            existing_plan=plan,
            priority_resource_need=priority_resource_need,
            now_ts=now_ts,
            resource_weights=resource_weights,
        )
        if raid_cargo_acts:
            rc_pids = {a.planet_id for a in raid_cargo_acts}
            plan[:] = [a for a in plan if not (a.kind == "BUILD_SHIP" and a.planet_id in rc_pids and a.target_id == 3)]
            plan.extend(raid_cargo_acts)
            hold_program_steps_for_p1_raid_cargo(state, plan, raid_cargo_acts)
        plan.extend(plan_colony_escape_build_actions(state, cfg, existing_plan=plan, now_ts=now_ts))
    if include_combat and (
        not tutorial_actions
        or _tutorial_fight_task(state) is not None
        or _tutorial_spy_task(state) is not None
        or _tutorial_recycle_task(state) is not None
        or _tutorial_colonize_task(state) is not None
        or cfg.allow_colonize
        or cfg.allow_galaxy_scan
        or getattr(cfg, "allow_transport", False)
    ):
        plan.extend(
            _plan_combat_and_raid_actions(
                state,
                active,
                cfg,
                scanned_systems=scanned_systems,
                now_ts=now_ts,
                existing_plan=plan,
                priority_resource_need=priority_resource_need,
                resource_weights=resource_weights,
                planned_research_rows=planned_research_rows,
            )
        )
    if include_combat:
        append_rubble_event_fleet_and_wf_orders(
            plan, state, cfg, existing_plan=(), priority_resource_need=priority_resource_need, now_ts=now_ts
        )
    if include_combat:
        _append_alien_wave_actions(
            state,
            cfg,
            plan=plan,
            alien_status=alien_status,
            priority_resource_need=priority_resource_need,
            now_ts=now_ts,
        )


def _append_planet_guards(
    state: GameState,
    active: PlanetState,
    planets_to_check: Sequence[PlanetState],
    *,
    warn_ratio: float,
    cfg: StrategyConfig,
    plan: list[PlannedAction],
) -> None:
    for planet in planets_to_check:
        is_active = planet.planet_id == active.planet_id
        offers = _offer_map(planet)
        eff_buildings, projected_net = _effective_building_levels_and_energy(state, planet, is_active_planet=is_active)
        queue_full = _count_planet_building_queues(state, planet, is_active_planet=is_active) >= _max_build_slots(
            planet, state
        )
        allow_remote = cfg.allow_multi_planet and not is_active
        ptype_now = _norm_planet_type(planet)
        append_negative_energy_guard(
            state,
            planet,
            offers,
            eff_buildings,
            ptype_now=ptype_now,
            queue_full=queue_full,
            allow_remote=allow_remote,
            cfg=cfg,
            plan=plan,
            projected_net=projected_net,
        )
        append_thermosolar_teardown_guard(
            state,
            planet,
            offers,
            eff_buildings,
            projected_net=projected_net,
            ptype_now=ptype_now,
            is_active=is_active,
            queue_full=queue_full,
            allow_remote=allow_remote,
            cfg=cfg,
            plan=plan,
        )
        append_storage_overflow_guard(
            state,
            planet,
            offers,
            eff_buildings,
            ptype_now=ptype_now,
            warn_ratio=warn_ratio,
            queue_full=queue_full,
            allow_remote=allow_remote,
            plan=plan,
        )


def _append_plan_research_actions(
    state: GameState,
    cfg: StrategyConfig,
    plan: list[PlannedAction],
    *,
    research_queue_busy: bool,
    space_pass_status: Mapping[str, object] | None,
    planned_research_rows: Sequence[Mapping[str, object]] | None,
    urplasma_lab_ledger: Mapping[str, object] | None,
    now_ts: float | None,
) -> None:
    if any(a.kind == "RESEARCH" and "Opening table" in str(a.reason or "") for a in plan):
        return
    if (
        prog_act := research_program.plan_program_research_action(state, cfg, research_queue_busy=research_queue_busy)
    ) is not None:
        plan.append(prog_act)
        return
    if research_queue_busy:
        return
    if (spy_res_act := plan_spy_safety_research_action(state, cfg, research_queue_busy=False)) is not None:
        plan[:] = [a for a in plan if a.kind != "RESEARCH"]
        plan.append(spy_res_act)
        return
    balanced_act, _meta = plan_balanced_lab_research(
        state,
        cfg,
        planned_research_rows=planned_research_rows,
        urplasma_lab_ledger=urplasma_lab_ledger,
        space_pass_status=space_pass_status,
        existing_plan=plan,
        research_queue_busy=False,
        now_ts=now_ts,
    )
    if balanced_act is not None:
        plan[:] = [a for a in plan if a.kind != "RESEARCH"]
        plan.append(balanced_act)


def _build_pre_throttle_plan(
    state: GameState,
    *,
    warn_ratio: float,
    cfg: StrategyConfig,
    scanned_systems: Mapping[str, float] | None = None,
    now_ts: float | None = None,
    include_combat: bool = True,
    priority_resource_need: Mapping[int, object] | None = None,
    alien_status: Mapping[str, object] | None = None,
    resource_weights: Mapping[str, float] | None = None,
    space_pass_status: Mapping[str, object] | None = None,
    planned_research_rows: Sequence[Mapping[str, object]] | None = None,
    urplasma_lab_ledger: Mapping[str, object] | None = None,
) -> tuple[list[PlannedAction], list[PlanetState]]:
    plan: list[PlannedAction] = []
    active = state.active_planet()
    if active is None:
        return plan, []

    append_hostile_escape_actions(state, active, cfg, plan, now_ts=now_ts)
    plan.extend(plan_standing_starbase_save_actions(state, cfg, existing_plan=plan, now_ts=now_ts))
    plan.extend(plan_escape_recall_actions(state, cfg, now_ts=now_ts))
    queued_counts = _queued_building_counts(state, active, is_active_planet=True)
    active_queue_full = _count_planet_building_queues(state, active, is_active_planet=True) >= _max_build_slots(
        active, state
    )
    research_offers = _research_offer_map(state)
    research_queue_busy = any(q.category == "research" for q in state.active_queues) or any(
        o.active for o in state.research_offers
    )
    planets_to_check = select_planets_and_abandon_actions(state, active, cfg, plan)

    _append_planet_guards(state, active, planets_to_check, warn_ratio=warn_ratio, cfg=cfg, plan=plan)

    tutorial_actions = plan_tutorial_or_economy(
        state,
        active,
        planets_to_check,
        research_offers=research_offers,
        queued_counts=queued_counts,
        active_queue_full=active_queue_full,
        research_queue_busy=research_queue_busy,
        cfg=cfg,
        plan=plan,
        now_ts=now_ts,
    )
    _append_plan_research_actions(
        state,
        cfg,
        plan,
        research_queue_busy=research_queue_busy,
        space_pass_status=space_pass_status,
        planned_research_rows=planned_research_rows,
        urplasma_lab_ledger=urplasma_lab_ledger,
        now_ts=now_ts,
    )
    plan.extend(
        starbase_program.plan_starbase_program_actions(
            state,
            cfg,
            existing_plan=plan,
            include_factory=True,
            include_squadron=True,
            include_sink=False,
        )
    )
    _append_post_economy_phases(
        state,
        active,
        planets_to_check,
        tutorial_actions,
        queued_counts,
        active_queue_full=active_queue_full,
        cfg=cfg,
        scanned_systems=scanned_systems,
        now_ts=now_ts,
        include_combat=include_combat,
        priority_resource_need=priority_resource_need,
        plan=plan,
        alien_status=alien_status,
        resource_weights=resource_weights,
        planned_research_rows=planned_research_rows,
    )
    append_opening_table_actions(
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
    return plan, planets_to_check
