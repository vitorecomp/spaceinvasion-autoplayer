"""Canonical report assembly and runner bridge for horizon-bounded Config Optimizer runs."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import time

import numpy as np

from backend.planner.config_optimizer._external_loot import (
    ZERO_EXTERNAL_LOOT,
    ExternalLootRate,
    attach_external_loot_summary,
)
from backend.planner.config_optimizer._horizon_tables import HorizonTables
from backend.planner.config_optimizer._horizon_tables_build import build_horizon_tables
from backend.planner.config_optimizer._protocols import as_int_dict, map_float, map_int, map_str
from backend.planner.config_optimizer._rk_targets import attach_raid_colony_targets
from backend.planner.config_optimizer._runner_report import (
    PreparedInputs,
    ReportInputs,
    StabilitySelection,
    assemble_optimizer_result,
)
from backend.planner.config_optimizer._solar_co import attach_planned_solar_summary
from backend.planner.config_optimizer.constants import RESOURCE_KEYS, WAREHOUSE_KEYS, IntArray
from backend.planner.config_optimizer.horizon_search import HorizonSearchResult, run_horizon_search
from backend.planner.config_optimizer.model import EmpireProductionModel
from backend.planner.config_optimizer.stability import _extract_previous_planet_state
from backend.planner.config_optimizer.tech_graph import largest_costs, research_upgrade_costs


def _update_prepared_research(prepared: PreparedInputs, tables: HorizonTables, target_r: IntArray) -> PreparedInputs:
    new_levels: dict[str, int] = {rk: int(target_r[i]) for i, rk in enumerate(tables.res_keys)}
    new_rows: list[dict[str, object]] = []
    for row in prepared.planned_research_rows:
        rk = str(row["key"])
        lvl = new_levels.get(rk, map_int(row, "planned_level", 0))
        own = map_int(row, "own_level", 0)
        req = map_int(row, "required_level", 0)
        if lvl == 0:
            set_by = "not needed"
        elif lvl == own:
            set_by = "current level"
        elif lvl == req:
            set_by = "prerequisite"
        else:
            set_by = "horizon optimizer"
        new_rows.append({**row, "planned_level": lvl, "set_by": set_by})
    return PreparedInputs(
        roster_planets=prepared.roster_planets,
        owned_count=prepared.owned_count,
        own_researches=prepared.own_researches,
        uni_max=prepared.uni_max,
        planned_research_rows=new_rows,
        planned_research_levels=new_levels,
    )


def _sync_plans_for_horizon_report(
    planet_plans: list[dict[str, object]],
    tables: HorizonTables,
    target_b: IntArray,
    opt_keys: tuple[str, ...],
    res_costs: list[tuple[str, dict[str, object]]],
) -> None:
    """Write horizon-selected levels and feasible warehouses onto ``planet_plans`` for report assembly."""
    for pi, plan in enumerate(planet_plans):
        fixed = as_int_dict(plan["fixed_levels"])
        for fk in list(fixed):
            fixed[fk] = int(target_b[pi, tables.b_idx[fk]])
        fixed_fields = int(sum(fixed.values()))
        plan["fixed_levels"] = fixed
        plan["fixed_fields"] = fixed_fields
        plan["free_fields"] = map_int(plan, "fields_max", 0) - fixed_fields
        plan["warehouse_min_levels"] = {wk: int(target_b[pi, tables.b_idx[wk]]) for wk in WAREHOUSE_KEYS}
        plan["min_levels"] = {ok: int(target_b[pi, tables.b_idx[ok]]) for ok in opt_keys}
        plan["max_levels"] = {ok: int(target_b[pi, tables.b_idx[ok]]) for ok in opt_keys}
        if pi == tables.pays_research_idx:
            cf = tables.cap_fixed[pi]
            combined: list[tuple[str, Mapping[str, object]]] = [
                *((f"fixed:{r}", {r: cf[i]}) for i, r in enumerate(RESOURCE_KEYS) if cf[i] > 0.0),
                *res_costs,
            ]
            plan["capacity_needed"], plan["capacity_needed_for"] = largest_costs(combined)


def _annotate_horizon_metadata(
    result: dict[str, object],
    hres: HorizonSearchResult,
    cfg: Mapping[str, object],
    t0: float,
) -> None:
    out = hres.outcome
    pig_pct = (
        round(100.0 * out.steady_pig_left_hr / out.steady_pig_mined_hr, 2) if out.steady_pig_mined_hr > 0.0 else 0.0
    )
    summary = result.get("summary")
    if isinstance(summary, dict):
        summary["horizon_years"] = hres.horizon_years
        summary["horizon_objective"] = hres.objective
        summary["net_ships_built_over_horizon"] = round(out.net_ships_built, 1)
        summary["gross_ships_over_horizon"] = round(out.gross_ships_cum, 1)
        summary["horizon_end_ships_per_week"] = round(out.end_wk_rate, 2)
        summary["horizon_completion_years"] = (
            round(out.completion_years, 2) if out.completion_years is not None else None
        )
        summary["horizon_completed_all"] = bool(out.completed_all)
        summary["steady_pig_leftover_pct"] = pig_pct
        summary["teleporter_all_planets"] = bool(cfg["teleporter_all_planets"])
        summary["shipyard_planets_count"] = int(hres.shipyard_planets_count)
        summary["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
    search_s = result.get("search")
    if isinstance(search_s, dict):
        search_s["mode"] = "horizon"
        search_s["horizon_years"] = hres.horizon_years
        search_s["horizon_objective"] = hres.objective
        search_s["evaluations"] = int(hres.evaluations)
        search_s["shipyard_planets_count"] = int(hres.shipyard_planets_count)
        search_s["polished_seeds"] = int(hres.polished_seeds)
    result["description"] = (
        f"Horizon-bounded Config Optimizer result ({hres.horizon_years}y, objective={hres.objective}, "
        "hard built-level and reserved-floor preservation)."
    )


def execute_horizon_optimizer(
    *,
    t0: float,
    cfg: Mapping[str, object],
    speedup: float,
    prepared: PreparedInputs,
    planet_plans: list[dict[str, object]],
    required_research: Mapping[str, int],
    previous_result: Mapping[str, object] | None,
    progress_cb: Callable[[str, float], None] | None,
    state: object | None = None,
    external_loot_per_hour: ExternalLootRate = ZERO_EXTERNAL_LOOT,
) -> dict[str, object]:
    """Run the horizon-bounded Config Optimizer and assemble the canonical CO result payload."""
    horizon_years = map_int(cfg, "horizon_years", 15)
    objective = map_str(cfg, "horizon_objective", "net_ships")
    target_ship_key = map_str(cfg, "target_ship_key", "s16")
    opt_keys = tuple(as_int_dict(cfg["optimized_building_max_levels"]))

    tables = build_horizon_tables(
        planet_plans,
        prepared.roster_planets,
        speedup_factor=speedup,
        target_ship_key=target_ship_key,
        own_researches=prepared.own_researches,
        required_research=required_research,
        uni_max=prepared.uni_max,
        allow_demolition=bool(cfg["allow_demolition"]),
        external_loot_per_hour=external_loot_per_hour,
    )
    if progress_cb is not None:
        progress_cb("searching", 0.08)
    hres = run_horizon_search(tables, horizon_years=horizon_years, objective=objective, progress_cb=progress_cb)
    if progress_cb is not None:
        progress_cb("finalizing", 0.96)

    upd_prepared = _update_prepared_research(prepared, tables, hres.target_r)
    res_costs = research_upgrade_costs(upd_prepared.own_researches, upd_prepared.planned_research_levels)
    _sync_plans_for_horizon_report(planet_plans, tables, hres.target_b, opt_keys, res_costs)

    acct_ctx: dict[str, object] = {
        "speedup_factor": speedup,
        "r1_mining_tech": upd_prepared.planned_research_levels.get("r1", 0),
        "r2_energy_tech": upd_prepared.planned_research_levels.get("r2", 0),
    }
    planet_contexts: list[dict[str, object]] = [
        {
            **acct_ctx,
            "slot_index": p["slot_index"],
            "planet_id": p["planet_id"],
            "coords": p["coords"],
            "planet_status": p["planet_status"],
            "planet_temperature_c": p["temperature_c"],
        }
        for p in planet_plans
    ]
    report_model = EmpireProductionModel(
        planet_plans,
        planet_contexts,
        optimized_keys=opt_keys,
        target_ship_key=target_ship_key,
        month_days=map_float(cfg, "production_month_days", 30.0),
        warehouse_hours=0.0,
        external_loot_per_hour=external_loot_per_hour,
    )
    opt_levels: IntArray = np.array(
        [[int(hres.target_b[pi, tables.b_idx[ok]]) for ok in opt_keys] for pi in range(tables.n_planets)],
        dtype=np.int64,
    )
    _prev_t, prev_roles = _extract_previous_planet_state(planet_plans, opt_keys, previous_result)
    ships_mo = float(report_model.ships_per_month(opt_levels[None])[0])
    selection = StabilitySelection(report_model, opt_levels, prev_roles, ships_mo, None, False)
    result = assemble_optimizer_result(
        ReportInputs(
            t0=t0,
            cfg=cfg,
            speedup_factor=speedup,
            prepared=upd_prepared,
            planet_plans=planet_plans,
            selection=selection,
            reserve_rounds=(),
            catalogues=(),
            ga_history=(),
            ga_levels=opt_levels,
        )
    )
    attach_planned_solar_summary(result, report_model, opt_levels, planet_plans)
    attach_external_loot_summary(result, report_model, opt_levels)
    attach_raid_colony_targets(result, state)
    _annotate_horizon_metadata(result, hres, cfg, t0)
    return result


__all__ = ["execute_horizon_optimizer"]
