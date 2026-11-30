"""Top-level P0-P3 heuristic plan assembly (`plan_actions` & `plan_fleet_and_attack_actions`)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace

from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlanetState, Resources
from backend.core.open_price import open_price_night_pricing_scope
from backend.core.shipyard_ledger import empire_shipyard_queue_models
from backend.planner import alien_wave_rules, specialization, teleporter_program
from backend.planner._urplasma_co import (
    append_starbase_sink_with_research_reserve,
    attach_save_cargo_reserves_with_research,
)
from backend.planner.eta import attach_action_etas as _attach_etas_impl
from backend.planner.heuristics._actions import _plan_synth_action, _plan_transmitter_action
from backend.planner.heuristics._assembly_escape import init_fleet_escape_and_save
from backend.planner.heuristics._assembly_guards import (
    _append_post_throttle_actions,
    hold_hostile_locked_fleet_actions,
)
from backend.planner.heuristics._assembly_plan import _build_pre_throttle_plan
from backend.planner.heuristics._assembly_rank import (
    dedupe_actions,
    fleet_action_sort_key,
    plan_band_sort_key,
)
from backend.planner.heuristics._building_upgrades import plan_building_upgrade_action
from backend.planner.heuristics._cargo_helpers import (
    _adaptive_execution_enabled,
    _in_flight_ship_counts,
    compute_infra_transport_targets,
    plan_raid_cargo_actions,
)
from backend.planner.heuristics._common import _resolve_storage_warn_ratio, _ship_offer_map
from backend.planner.heuristics._escape_reserve import plan_colony_escape_build_actions
from backend.planner.heuristics._hub_raid_s3_station import log_raid_origin_telemetry
from backend.planner.heuristics._shipyard_quota_guards import collect_empire_shipyard_targets
from backend.planner.heuristics._types import PlannedAction
from backend.planner.heuristics.blast_furnace import _plan_blast_furnace_throttle
from backend.planner.heuristics.fleet_missions import _plan_combat_and_raid_actions
from backend.planner.heuristics.shipyard_budgets import (
    _plan_fleet_research_actions,
    _plan_planet_shipyard_targets,
    filter_shipyard_actions_by_spare_budget,
)


def attach_action_etas(state: GameState, actions: Sequence[PlannedAction]) -> list[PlannedAction]:
    """Attach computed ETA fields to heuristic `PlannedAction` entries."""
    return [a for a in _attach_etas_impl(state, list(actions)) if isinstance(a, PlannedAction)]


def _append_shipyard_target_actions(
    actions: list[PlannedAction],
    state_for_plan: GameState,
    active: PlanetState | None,
    cfg: StrategyConfig,
    *,
    transport_demand: Mapping[str, object] | None,
    raid_cargo_acts: Sequence[PlannedAction],
    existing_plan: Sequence[PlannedAction] = (),
    planned_research_rows: Sequence[Mapping[str, object]] | None = None,
    now_ts: float | None,
) -> None:
    active_pid = getattr(active, "planet_id", None)
    planets_for_ships = list(state_for_plan.planets) if cfg.allow_multi_planet else ([active] if active else [])
    planets_for_ships.sort(key=lambda p: 0 if p.planet_id == active_pid else 1)
    q_models, emp_unfinished = empire_shipyard_queue_models(state_for_plan, now_ts=now_ts)
    adaptive = _adaptive_execution_enabled(cfg)
    flights_now = _in_flight_ship_counts(state_for_plan) if adaptive else None
    infra_targets = (
        compute_infra_transport_targets(
            state_for_plan, cfg, transport_demand, in_flight_counts=flights_now, now_ts=now_ts
        )
        if adaptive
        else None
    )
    actions.extend(
        collect_empire_shipyard_targets(
            planets_for_ships,
            rc_pids={a.planet_id for a in raid_cargo_acts},
            state_for_plan=state_for_plan,
            cfg=cfg,
            existing_plan=existing_plan,
            planned_research_rows=planned_research_rows,
            now_ts=now_ts,
            plan_planet_fn=_plan_planet_shipyard_targets,
            offer_map_fn=_ship_offer_map,
            extra_kwargs={
                "transport_demand": transport_demand if adaptive else None,
                "in_flight_counts": flights_now,
                "infra_transport_targets": infra_targets,
                "now_ts": now_ts,
                "planet_models": q_models,
                "empire_unfinished": emp_unfinished,
            },
        )
    )


def _append_alien_fleet_actions(
    actions: list[PlannedAction],
    state_for_plan: GameState,
    cfg: StrategyConfig,
    *,
    alien_status: Mapping[str, object] | None,
    existing_plan: Sequence[PlannedAction],
    priority_resource_need: Mapping[int, object] | None,
    now_ts: float | None,
) -> None:
    for fn in (alien_wave_rules.plan_alien_attack_action, alien_wave_rules.plan_alien_probe_action):
        act = fn(state_for_plan, cfg, alien_status=alien_status, now_ts=now_ts)
        if act is not None:
            actions.append(act)
    w_act = alien_wave_rules.plan_alien_warship_action(
        state_for_plan,
        cfg,
        alien_status=alien_status,
        existing_plan=existing_plan,
        priority_resource_need=priority_resource_need,
        now_ts=now_ts,
    )
    if w_act is not None:
        actions[:] = [
            a for a in actions if not (a.kind == "BUILD_SHIP" and a.planet_id == w_act.planet_id and a.target_id == 5)
        ]
        actions.append(w_act)


def plan_fleet_and_attack_actions(
    state: GameState,
    *,
    config: StrategyConfig | None = None,
    scanned_systems: Mapping[str, float] | None = None,
    now_ts: float | None = None,
    raid_stats: Mapping[str, object] | None = None,
    transmitter_status: Mapping[str, object] | None = None,
    building_upgrades: Mapping[str, object] | None = None,
    synth_status: Mapping[str, object] | None = None,
    existing_plan: Sequence[PlannedAction] = (),
    priority_resource_need: Mapping[int, object] | None = None,
    spare_budget: Mapping[str, object] | None = None,
    transport_demand: Mapping[str, object] | None = None,
    alien_status: Mapping[str, object] | None = None,
    resource_weights: Mapping[str, float] | None = None,
    planned_research_rows: Sequence[Mapping[str, object]] | None = None,
) -> list[PlannedAction]:
    """Generate the tactical Fleet / Attack Planner action layer (Tab 4 & hybrid AI-Planner layer)."""
    cfg = config or StrategyConfig()
    state_for_plan = replace(state, raid_stats=dict(raid_stats)) if isinstance(raid_stats, Mapping) else state
    active = state_for_plan.active_planet()
    if active is None:
        return []

    with open_price_night_pricing_scope(bool(getattr(cfg, "open_price_night_pricing", False))):
        actions = init_fleet_escape_and_save(state_for_plan, active, cfg, existing_plan, now_ts)
        raid_cargo_acts = plan_raid_cargo_actions(
            state_for_plan,
            cfg,
            existing_plan=[*existing_plan, *actions],
            priority_resource_need=priority_resource_need,
            now_ts=now_ts,
            resource_weights=resource_weights,
        )
        actions.extend(raid_cargo_acts)
        actions.extend(
            plan_colony_escape_build_actions(
                state_for_plan, cfg, existing_plan=[*existing_plan, *actions], now_ts=now_ts
            )
        )
        combined_context = [*existing_plan, *actions]
        actions.extend(
            _plan_combat_and_raid_actions(
                state_for_plan,
                active,
                cfg,
                scanned_systems=scanned_systems,
                now_ts=now_ts,
                existing_plan=combined_context,
                priority_resource_need=priority_resource_need,
                resource_weights=resource_weights,
                planned_research_rows=planned_research_rows,
            )
        )
        actions.extend(_plan_fleet_research_actions(state_for_plan, cfg, existing_plan=combined_context))

        _append_shipyard_target_actions(
            actions,
            state_for_plan,
            active,
            cfg,
            transport_demand=transport_demand,
            raid_cargo_acts=raid_cargo_acts,
            existing_plan=[*combined_context, *actions],
            planned_research_rows=planned_research_rows,
            now_ts=now_ts,
        )
        _append_alien_fleet_actions(
            actions,
            state_for_plan,
            cfg,
            alien_status=alien_status,
            existing_plan=[*combined_context, *actions],
            priority_resource_need=priority_resource_need,
            now_ts=now_ts,
        )
        _append_auxiliary_plan_actions(
            actions,
            state_for_plan,
            cfg,
            transmitter_status=transmitter_status,
            building_upgrades=building_upgrades,
            synth_status=synth_status,
            specialization_status=None,
            now_ts=now_ts,
            include_specialization=False,
        )
        return _finalize_fleet_and_attack_actions(
            state,
            state_for_plan,
            actions,
            cfg,
            spare_budget=spare_budget,
            existing_plan=existing_plan,
            now_ts=now_ts,
            planned_research_rows=planned_research_rows,
        )


def _finalize_fleet_and_attack_actions(
    state: GameState,
    state_for_plan: GameState,
    actions: list[PlannedAction],
    cfg: StrategyConfig,
    *,
    spare_budget: Mapping[str, object] | None,
    existing_plan: Sequence[PlannedAction],
    now_ts: float | None,
    planned_research_rows: Sequence[Mapping[str, object]] | None = None,
) -> list[PlannedAction]:
    if spare_budget is not None:
        actions = filter_shipyard_actions_by_spare_budget(
            state_for_plan,
            actions,
            spare_budget,
            existing_plan=existing_plan,
            config=cfg,
            planned_research_rows=planned_research_rows,
            now_ts=now_ts,
        )
    actions = hold_hostile_locked_fleet_actions(state_for_plan, actions, now_ts=now_ts)
    actions.sort(key=lambda a: fleet_action_sort_key(a, state=state_for_plan))
    out = attach_save_cargo_reserves_with_research(
        state,
        attach_action_etas(state, dedupe_actions(actions)),
        cfg,
        planned_research_rows=planned_research_rows,
        extra_plan=existing_plan,
        now_ts=now_ts,
    )
    log_raid_origin_telemetry(state_for_plan, out, cfg, now_ts=now_ts)
    return out


def _append_auxiliary_plan_actions(
    plan: list[PlannedAction],
    state_for_plan: GameState,
    cfg: StrategyConfig,
    *,
    transmitter_status: Mapping[str, object] | None,
    building_upgrades: Mapping[str, object] | None,
    synth_status: Mapping[str, object] | None,
    specialization_status: Mapping[str, object] | None,
    now_ts: float | None,
    include_specialization: bool = True,
) -> None:
    plan.extend(
        act
        for act in (
            _plan_transmitter_action(state_for_plan, cfg, transmitter_status=transmitter_status),
            plan_building_upgrade_action(state_for_plan, cfg, building_upgrades=building_upgrades, now_ts=now_ts),
            _plan_synth_action(state_for_plan, cfg, synth_status=synth_status),
            specialization.plan_specialization_action(
                state_for_plan, specialization_status=specialization_status, now_ts=now_ts
            )
            if include_specialization
            else None,
        )
        if act is not None
    )


def _apply_plan_throttles(
    state: GameState,
    planets_to_check: Sequence[PlanetState],
    plan: list[PlannedAction],
    cfg: StrategyConfig,
    *,
    throttle_cooldowns: Mapping[int, float] | None,
    throttle_events: Mapping[int, object] | None,
    warn_ratio: float,
    now_ts: float | None,
) -> None:
    if not (cfg.auto_throttle_blast_furnace and not cfg.merchant_mode):
        return
    cooldown_map = throttle_cooldowns or {}
    for planet in planets_to_check:
        throttle_act = _plan_blast_furnace_throttle(
            state,
            planet,
            plan,
            cfg,
            last_throttle_ts=cooldown_map.get(planet.planet_id),
            now_ts=now_ts,
            storage_warn_ratio=warn_ratio,
            pre_throttle_plan_fn=_build_pre_throttle_plan,
            throttle_events=throttle_events,
        )
        if throttle_act is not None:
            plan.append(throttle_act)


def plan_actions(
    state: GameState,
    *,
    storage_warn_ratio: float | None = None,
    config: StrategyConfig | None = None,
    scanned_systems: Mapping[str, float] | None = None,
    throttle_cooldowns: Mapping[int, float] | None = None,
    throttle_events: Mapping[int, object] | None = None,
    now_ts: float | None = None,
    raid_stats: Mapping[str, object] | None = None,
    transmitter_status: Mapping[str, object] | None = None,
    building_upgrades: Mapping[str, object] | None = None,
    synth_status: Mapping[str, object] | None = None,
    priority_resource_need: Mapping[int, object] | None = None,
    alien_status: Mapping[str, object] | None = None,
    merchant_status: Mapping[str, object] | None = None,
    space_pass_status: Mapping[str, object] | None = None,
    specialization_status: Mapping[str, object] | None = None,
    resource_weights: Mapping[str, float] | None = None,
    extra_reserves: Mapping[str, Resources | Iterable[Resources]] | None = None,
    planned_research_rows: Sequence[Mapping[str, object]] | None = None,
    urplasma_lab_ledger: Mapping[str, object] | None = None,
) -> list[PlannedAction]:
    """Generate an ETA-annotated action plan via the configured planner (`priority` or `ai_planner`)."""
    cfg = config or StrategyConfig()
    warn_ratio = _resolve_storage_warn_ratio(cfg, storage_warn_ratio)
    state_for_plan = replace(state, raid_stats=dict(raid_stats)) if isinstance(raid_stats, Mapping) else state

    with open_price_night_pricing_scope(bool(getattr(cfg, "open_price_night_pricing", False))):
        plan, planets_to_check = _build_pre_throttle_plan(
            state_for_plan,
            warn_ratio=warn_ratio,
            cfg=cfg,
            scanned_systems=scanned_systems,
            now_ts=now_ts,
            include_combat=True,
            priority_resource_need=priority_resource_need,
            alien_status=alien_status,
            resource_weights=resource_weights,
            space_pass_status=space_pass_status,
            planned_research_rows=planned_research_rows,
            urplasma_lab_ledger=urplasma_lab_ledger,
        )
        _append_auxiliary_plan_actions(
            plan,
            state_for_plan,
            cfg,
            transmitter_status=transmitter_status,
            building_upgrades=building_upgrades,
            synth_status=synth_status,
            specialization_status=specialization_status,
            now_ts=now_ts,
        )
        if not planets_to_check:
            return attach_action_etas(state, hold_hostile_locked_fleet_actions(state_for_plan, plan, now_ts=now_ts))

        plan.extend(teleporter_program.plan_teleporter_pair_actions(state_for_plan, cfg, existing_plan=plan))
        append_starbase_sink_with_research_reserve(
            plan,
            state,
            state_for_plan,
            cfg,
            planned_research_rows=planned_research_rows,
            merchant_status=merchant_status,
            now_ts=now_ts,
        )

        _apply_plan_throttles(
            state,
            planets_to_check,
            plan,
            cfg,
            throttle_cooldowns=throttle_cooldowns,
            throttle_events=throttle_events,
            warn_ratio=warn_ratio,
            now_ts=now_ts,
        )
        _append_post_throttle_actions(
            plan,
            state_for_plan,
            cfg,
            merchant_status=merchant_status,
            space_pass_status=space_pass_status,
            now_ts=now_ts,
        )
        plan = hold_hostile_locked_fleet_actions(state_for_plan, plan, now_ts=now_ts)
        plan.sort(key=lambda a: plan_band_sort_key(a, state=state_for_plan))
        acts = attach_action_etas(state, dedupe_actions(plan))
        out = attach_save_cargo_reserves_with_research(
            state, acts, cfg, planned_research_rows=planned_research_rows, extra_reserves=extra_reserves, now_ts=now_ts
        )
        log_raid_origin_telemetry(state_for_plan, out, cfg, now_ts=now_ts)
        return out
