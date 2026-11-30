"""Unlocked `fleet_planner_get` assembly: brief `state_lock` input snapshot + unlocked planner compute."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass

from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlannedAction, Resources
from backend.planner import ai as ai_mod
from backend.planner.graph import build_fleet_planner_graph, merge_strategy_config_overrides
from backend.planner.heuristics import compute_spare_ship_budget, plan_fleet_and_attack_actions
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._context_init import BridgeConstants
from backend.runtime.bridge._helpers import safe_api_float, sanitize_json_dict
from backend.runtime.bridge._helpers_validation import validate_config_patch
from backend.runtime.bridge._ledgers_budgets import (
    get_infra_transport_spend_last_hour,
    get_spare_ship_spend_in_window,
)
from backend.runtime.bridge._ledgers_production import apply_realized_loot_overlay
from backend.runtime.bridge._plan_helpers import extract_ai_resource_targets
from backend.runtime.bridge._planner_jobs_state import get_active_ai_planner, get_planner_state
from backend.runtime.bridge._planner_jobs_telemetry import snapshot_attack_history
from backend.runtime.bridge.ledgers import LedgerTelemetryService
from backend.runtime.bridge.planet_names import PlanetNameService


@dataclass(frozen=True)
class _FleetPlannerSnapshot:
    """Immutable snapshot of mutable bridge state copied out under `ctx.state_lock`."""

    effective_fp_cfg: StrategyConfig
    custom_names: dict[str, str]
    raw_enriched: GameState | None
    active_ai_res: dict[str, object] | None
    fp_adaptive_on: bool
    realized_for_tel: dict[str, object] | None
    realized_for_overlay: dict[str, object] | None
    scanned_mem: dict[str, float] | None
    transmitter_status: dict[str, object]
    building_upgrades: dict[str, object]
    synth_status: dict[str, object]
    alien_status: dict[str, object]
    infra_spend: dict[str, float] | None
    infra_carryover: float
    spare_spend: dict[str, float] | None
    spare_win_h: float
    fp_transport_demand: dict[str, object] | None


def _snapshot_fleet_inputs_locked(
    ctx: BridgeContext,
    names: PlanetNameService,
    ledgers: LedgerTelemetryService,
    raw_fp_cfg: Mapping[str, object] | None,
) -> _FleetPlannerSnapshot:
    effective_fp_cfg, _ = merge_strategy_config_overrides(ctx.strategy_config, raw_fp_cfg)
    snap_state = get_planner_state(ctx)
    custom_names = names.get_custom_planet_names_locked()
    raw_enriched = (
        ledgers.merge_colony_candidates_if_needed(ledgers.attach_raid_stats(snap_state), effective_fp_cfg)
        if snap_state is not None
        else None
    )
    active_ai = get_active_ai_planner(ctx)
    raw_ai_res = active_ai.get("result") if isinstance(active_ai, Mapping) else None
    active_ai_res: dict[str, object] | None = dict(raw_ai_res) if isinstance(raw_ai_res, Mapping) else None

    ctx_adaptive = bool(ctx.strategy_config.ai_adaptive_execution)
    fp_adaptive_on = bool(effective_fp_cfg.ai_adaptive_execution)
    realized_for_tel = ledgers.get_realized_loot_hourly_locked() if ctx_adaptive else None
    if raw_enriched is None:
        return _FleetPlannerSnapshot(
            effective_fp_cfg=effective_fp_cfg,
            custom_names=custom_names,
            raw_enriched=None,
            active_ai_res=active_ai_res,
            fp_adaptive_on=fp_adaptive_on,
            realized_for_tel=realized_for_tel,
            realized_for_overlay=None,
            scanned_mem=None,
            transmitter_status={},
            building_upgrades={},
            synth_status={},
            alien_status={},
            infra_spend=None,
            infra_carryover=1.0,
            spare_spend=None,
            spare_win_h=1.0,
            fp_transport_demand=None,
        )

    realized_for_overlay = (
        realized_for_tel
        if (fp_adaptive_on and ctx_adaptive)
        else (ledgers.get_realized_loot_hourly_locked() if fp_adaptive_on else None)
    )
    scanned_mem: dict[str, float] | None = None if ctx.db is not None else dict(ctx.scanned_systems)
    transmitter_status = ledgers.get_transmitter_status_locked()
    building_upgrades = ledgers.get_building_upgrade_status_locked()
    synth_status = ledgers.get_synth_status_locked()
    alien_status = ledgers.get_alien_status_locked()

    infra_spend: dict[str, float] | None = None
    infra_carryover = 1.0
    spare_spend: dict[str, float] | None = None
    spare_win_h = 1.0
    fp_transport_demand: dict[str, object] | None = None
    if fp_adaptive_on:
        infra_spend, infra_carryover = get_infra_transport_spend_last_hour(ctx)
        spare_spend = get_spare_ship_spend_in_window(ctx)
        spare_win_h = BridgeConstants.SPARE_SHIP_BUDGET_WINDOW_HOURS
        raw_td = active_ai_res.get("transport_demand") if active_ai_res is not None else None
        if isinstance(raw_td, Mapping):
            fp_td = dict(raw_td)
            fp_rt = max(0.25, safe_api_float(fp_td.get("round_trips_per_hour", 2.5), 2.5))
            fp_td["realized_utilization"] = ledgers.recompute_transport_utilization_locked(rt_per_hour=fp_rt)
            fp_td["infra_cargo_ordered_last_hour"] = ledgers.get_infra_cargo_ordered_last_hour_locked()
            fp_transport_demand = fp_td

    return _FleetPlannerSnapshot(
        effective_fp_cfg=effective_fp_cfg,
        custom_names=custom_names,
        raw_enriched=raw_enriched,
        active_ai_res=active_ai_res,
        fp_adaptive_on=fp_adaptive_on,
        realized_for_tel=realized_for_tel,
        realized_for_overlay=realized_for_overlay,
        scanned_mem=scanned_mem,
        transmitter_status=transmitter_status,
        building_upgrades=building_upgrades,
        synth_status=synth_status,
        alien_status=alien_status,
        infra_spend=infra_spend,
        infra_carryover=infra_carryover,
        spare_spend=spare_spend,
        spare_win_h=spare_win_h,
        fp_transport_demand=fp_transport_demand,
    )


def _compute_attack_telemetry_unlocked(
    ctx: BridgeContext,
    ledgers: LedgerTelemetryService,
    state: GameState | None,
    realized: Mapping[str, object] | None,
) -> dict[str, object]:
    """Read thread-safe DB battle history and compute attack telemetry outside `ctx.state_lock`."""
    raid_rows, message_rows = snapshot_attack_history(ctx, ledgers)
    if realized is not None:
        raw_hl, raw_rh, raw_ch, raw_hb = (
            realized.get("hourly_loot"),
            realized.get("raid_hourly_loot"),
            realized.get("recycle_hourly_loot"),
            realized.get("history_buckets"),
        )
        return dict(
            ai_mod.compute_attack_telemetry(
                raid_rows,
                message_rows,
                state=state,
                realized_hourly_loot=dict(raw_hl) if isinstance(raw_hl, Mapping) else None,
                realized_missions_per_hour=safe_api_float(realized.get("missions_per_hour"), 0.0),
                realized_raid_hourly_loot=dict(raw_rh) if isinstance(raw_rh, Mapping) else None,
                realized_recycle_hourly_loot=dict(raw_ch) if isinstance(raw_ch, Mapping) else None,
                realized_history_buckets=[dict(b) for b in raw_hb if isinstance(b, Mapping)]
                if isinstance(raw_hb, Sequence)
                else None,
                realized_window_hours=safe_api_float(realized.get("window_hours"), 24.0),
            )
        )
    return dict(ai_mod.compute_attack_telemetry(raid_rows, message_rows, state=state))


def _resolve_spare_pct(
    active_ai_res: Mapping[str, object] | None,
    effective_fp_cfg: StrategyConfig,
) -> Mapping[str, float] | float:
    default_pct = float(effective_fp_cfg.ai_resource_spare_pct)
    if active_ai_res is None:
        return default_pct
    meta_p = active_ai_res.get("meta_parameters")
    raw_sp = meta_p.get("resource_spare_percent") if isinstance(meta_p, Mapping) else None
    if isinstance(raw_sp, Mapping):
        return {str(k): safe_api_float(v, default_pct) for k, v in raw_sp.items()}
    if raw_sp is not None:
        return safe_api_float(raw_sp, default_pct)
    return default_pct


def _build_fleet_graph_unlocked(
    ctx: BridgeContext,
    ledgers: LedgerTelemetryService,
    snap: _FleetPlannerSnapshot,
    enriched_fp: GameState,
    atk_tel: dict[str, object],
) -> tuple[dict[str, object], dict[str, object], dict[str, object]]:
    reserved_cost = Resources()
    priority_resource_need: dict[int, Resources] = {}
    spare_pct = _resolve_spare_pct(snap.active_ai_res, snap.effective_fp_cfg)
    ai_acts: list[PlannedAction] = []
    if snap.active_ai_res is not None:
        ai_acts, _ = ai_mod.reconcile_live_ai_actions(enriched_fp, snap.active_ai_res, snap.effective_fp_cfg)
        reserved_cost, priority_resource_need = extract_ai_resource_targets(
            ai_acts, state=enriched_fp, plan_result=snap.active_ai_res
        )

    eff_tel = apply_realized_loot_overlay(atk_tel, snap.realized_for_overlay) if snap.fp_adaptive_on else atk_tel
    spare_budget = dict(
        compute_spare_ship_budget(
            enriched_fp,
            spare_pct,
            attack_telemetry=eff_tel,
            reserved_cost=reserved_cost,
            adaptive_execution=snap.fp_adaptive_on,
            config=snap.effective_fp_cfg,
            infra_spend_last_hour=snap.infra_spend,
            infra_carryover_hours=snap.infra_carryover,
            spare_spend_in_window=snap.spare_spend,
            spare_window_hours=snap.spare_win_h,
        )
    )
    scanned_systems = (
        dict(ctx.db.get_galaxy_scans())
        if (snap.scanned_mem is None and ctx.db is not None and not ctx.db_closed)
        else dict(snap.scanned_mem or {})
    )
    fleet_actions = plan_fleet_and_attack_actions(
        enriched_fp,
        config=snap.effective_fp_cfg,
        scanned_systems=scanned_systems,
        transmitter_status=snap.transmitter_status,
        building_upgrades=snap.building_upgrades,
        synth_status=snap.synth_status,
        alien_status=snap.alien_status,
        existing_plan=ai_acts,
        priority_resource_need=priority_resource_need,
        spare_budget=spare_budget,
        transport_demand=snap.fp_transport_demand,
    )
    with ctx.state_lock:
        fleet_actions = ledgers.apply_fleet_slot_cooldowns(fleet_actions, re_sort_priority=True)
        fleet_actions = ledgers.apply_fleet_slot_holds(
            enriched_fp, fleet_actions, cfg=snap.effective_fp_cfg, re_sort_priority=True
        )
    graph_obj = build_fleet_planner_graph(
        enriched_fp, fleet_actions, snap.effective_fp_cfg, attack_telemetry=eff_tel, spare_budget=spare_budget
    )
    return dict(graph_obj), eff_tel, spare_budget


def handle_fleet_planner_get(
    ctx: BridgeContext,
    names: PlanetNameService,
    ledgers: LedgerTelemetryService,
    payload: Mapping[str, object],
) -> dict[str, object]:
    """Assemble the `fleet_planner_get` tactical fleet DAG without holding `ctx.state_lock` across planner CPU."""
    raw_fp_cfg = payload.get("config")
    if raw_fp_cfg is not None:
        if not isinstance(raw_fp_cfg, Mapping):
            raise ApiRequestError("'fleet_planner_get' field 'config' must be a dictionary.")
        validate_config_patch(raw_fp_cfg, strict_bools=False)

    with ctx.state_lock:
        snap = _snapshot_fleet_inputs_locked(ctx, names, ledgers, raw_fp_cfg)

    enriched_fp = (
        names.apply_custom_planet_names_to_state(snap.raw_enriched, snap.custom_names)
        if snap.raw_enriched is not None
        else None
    )
    atk_tel = _compute_attack_telemetry_unlocked(ctx, ledgers, enriched_fp, snap.realized_for_tel)
    if enriched_fp is not None:
        graph_obj, atk_tel, spare_budget = _build_fleet_graph_unlocked(ctx, ledgers, snap, enriched_fp, atk_tel)
    else:
        spare_budget = {
            "spare_percent": {"pig_iron": 10.0, "metal": 10.0, "kryptonite": 10.0, "spice": 10.0},
            "available_budget": {"pig_iron": 0.0, "metal": 0.0, "kryptonite": 0.0, "spice": 0.0},
            "urgent_zero_count_ships": [],
        }
        graph_obj = dict(
            build_fleet_planner_graph(
                None, [], snap.effective_fp_cfg, attack_telemetry=atk_tel, spare_budget=spare_budget
            )
        )

    return sanitize_json_dict(
        {
            "ok": True,
            "command": "fleet_planner_get",
            "graph": graph_obj,
            "slot_budgets": graph_obj.get("slot_budgets", []),
            "attack_telemetry": atk_tel,
            "spare_budget": spare_budget,
            "config": asdict(snap.effective_fp_cfg),
            "custom_planet_names": snap.custom_names,
        }
    )


__all__ = ["handle_fleet_planner_get"]
