"""AI-Planner orbital Solar cells (``s9``) target trimming and ``ships`` step helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import math

from backend.core import catalog as game_data
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.model import normalize_planet_type
from backend.core.ship_timing import max_ship_order_quantity_48h
from backend.planner.ai._sim_types import int_mapping, mapping_or_empty
from backend.planner.ai._types import GameStateLike, PlanetLike
from backend.planner.config_optimizer import (
    RESOURCE_KEYS,
    WAREHOUSE_KEYS,
    building_level_flows,
    warehouse_capacity,
)
from backend.planner.heuristics._queues import queued_solar_cells_for_planet


def _cost_tuple(raw_cost: object) -> tuple[float, float, float, float]:
    cm: Mapping[str, object] = raw_cost if isinstance(raw_cost, Mapping) else {}
    return (
        float(max(0, coerce_int(cm.get("pig_iron"), 0))),
        float(max(0, coerce_int(cm.get("metal"), 0))),
        float(max(0, coerce_int(cm.get("kryptonite"), 0))),
        float(max(0, coerce_int(cm.get("spice"), 0))),
    )


def _target_energy_balance(
    target_levels: Mapping[str, int],
    *,
    temp_c: int,
    r2_level: int,
    stationed_and_queued_s9: int,
) -> tuple[float, float]:
    """Compute `(energy_produced_without_new_s9, energy_used)` at `target_levels`."""
    ctx: dict[str, object] = {
        "speedup_factor": 1.0,
        "r1_mining_tech": 0,
        "r2_energy_tech": int(r2_level),
        "planet_temperature_c": int(temp_c),
    }
    e_prod = 0.0
    e_used = 0.0
    for bkey, raw_lvl in target_levels.items():
        lvl = max(0, int(raw_lvl))
        if lvl <= 0:
            continue
        flows = building_level_flows(str(bkey), lvl, ctx)
        e_prod += float(flows[6])
        e_used += float(flows[7])
    if stationed_and_queued_s9 > 0:
        e_prod += float(stationed_and_queued_s9) * game_data.solar_cell_energy_per_unit(temp_c, r2_level)
    return e_prod, e_used


def _solve_trimmed_b5_and_s9(
    raw_tlvls: Mapping[str, int],
    *,
    raw_lvls: Mapping[str, object],
    in_prog_b_max: Mapping[tuple[int, str], int],
    idx: int,
    temp_c: int,
    r2_target: int,
    already_s9: int,
    solar_settings: game_data.SolarSettings,
    crossover: int,
) -> tuple[dict[str, int], int, int, int, float, float, float]:
    cur_b5 = max(coerce_int(raw_lvls.get("b5", 0), 0), coerce_int(in_prog_b_max.get((idx, "b5"), 0), 0))
    orig_tgt_b5 = coerce_int(raw_tlvls.get("b5", 0), 0)
    trimmed_b5 = min(orig_tgt_b5, max(cur_b5, crossover - 1))
    trial_targets = {str(k): coerce_int(v, 0) for k, v in raw_tlvls.items()}
    trial_targets["b5"] = trimmed_b5
    e_prod, e_used = _target_energy_balance(
        trial_targets,
        temp_c=temp_c,
        r2_level=r2_target,
        stationed_and_queued_s9=already_s9,
    )
    cell_e = game_data.solar_cell_energy_per_unit(temp_c, r2_target)
    target_deficit = max(0.0, e_used - e_prod)
    remaining_cap = max(0, solar_settings.max_per_planet - already_s9)
    cells_to_cover = (
        math.ceil(max(0.0, target_deficit / cell_e - 1e-9)) if (target_deficit > 0.0 and cell_e > 0.0) else 0
    )
    return trial_targets, trimmed_b5, orig_tgt_b5, min(cells_to_cover, remaining_cap), e_used, cell_e, target_deficit


def _backfill_fusion_under_cap(
    trial_targets: dict[str, int],
    *,
    trimmed_b5: int,
    orig_tgt_b5: int,
    e_used: float,
    covered_e: float,
    target_deficit: float,
    temp_c: int,
    r2_target: int,
    already_s9: int,
) -> int:
    residual = target_deficit - covered_e
    while residual > 1e-9 and trimmed_b5 < orig_tgt_b5:
        trimmed_b5 += 1
        trial_targets["b5"] = trimmed_b5
        e_prod, _ = _target_energy_balance(
            trial_targets,
            temp_c=temp_c,
            r2_level=r2_target,
            stationed_and_queued_s9=already_s9,
        )
        residual = max(0.0, e_used - e_prod) - covered_e
    return orig_tgt_b5 if (residual > 1e-9 and orig_tgt_b5 > trimmed_b5) else trimmed_b5


def _unlock_wf_if_feasible(
    p_entry: Mapping[str, object],
    raw_tlvls: dict[str, int],
    *,
    cur_b9: int,
    tgt_b9: int,
    cur_b7: int,
    tgt_b7: int,
    r2_target: int,
    trimmed_b5: int,
) -> tuple[bool, bool]:
    needs_b9_unlock = max(cur_b9, tgt_b9) < 1
    if not needs_b9_unlock:
        return True, False
    if r2_target < 1:
        return False, False
    fields_max = coerce_int(p_entry.get("fields_max"), 0)
    extra_b7 = max(0, 3 - max(cur_b7, tgt_b7))
    new_fields = sum(coerce_int(v, 0) for k, v in raw_tlvls.items() if k != "b5") + trimmed_b5 + 1 + extra_b7
    if fields_max > 0 and new_fields > fields_max:
        return False, False
    raw_tlvls["b9"] = 1
    if max(cur_b7, tgt_b7) < 3:
        raw_tlvls["b7"] = 3
    return True, True


def _finalize_solar_target_entry(
    p_entry: dict[str, object],
    raw_tlvls: dict[str, int],
    *,
    trimmed_b5: int,
    new_s9_total: int,
    temp_c: int,
    r2_target: int,
    solar_settings: game_data.SolarSettings,
    needs_b9_unlock: bool,
    crossover_b5: int = -1,
) -> None:
    raw_tlvls["b5"] = trimmed_b5
    ms = dict(mapping_or_empty(p_entry.get("missing_ships")))
    ms["s9"] = new_s9_total
    p_entry["missing_ships"] = ms
    if crossover_b5 >= 0:
        p_entry["solar_crossover_b5"] = crossover_b5
    cmp_level = min(trimmed_b5, crossover_b5) if crossover_b5 >= 0 else trimmed_b5
    cmp_hint = game_data.compare_solar_vs_fusion(
        temp_c,
        cmp_level,
        r2_target,
        vs_fusion_cost_ratio=solar_settings.vs_fusion_cost_ratio,
        include_weapons_factory_unlock=needs_b9_unlock,
    )
    p_entry["solar_batch_hint"] = max(1, cmp_hint.cells_for_fusion)


def _apply_solar_planet_transform(
    p_entry: dict[str, object],
    *,
    idx: int,
    live_planet: PlanetLike | None,
    is_active: bool,
    state: GameStateLike,
    research_now: Mapping[str, int],
    research_target: Mapping[str, int],
    in_prog_b_max: Mapping[tuple[int, str], int],
    solar_settings: game_data.SolarSettings,
) -> None:
    pid = coerce_int(p_entry.get("planet_id"), 0)
    if not game_data.solar_cells_planet_enabled(solar_settings, pid):
        return
    if live_planet is not None and normalize_planet_type(live_planet) != "normal":
        return

    queued_s9 = (
        queued_solar_cells_for_planet(state, live_planet, is_active_planet=is_active) if live_planet is not None else 0
    )
    if queued_s9 > 0:
        p_entry["queued_solar_cells"] = queued_s9

    raw_lvls = p_entry.get("levels")
    raw_tlvls = p_entry.get("target_levels")
    if not isinstance(raw_lvls, Mapping) or not isinstance(raw_tlvls, dict):
        return

    stationed_s9 = max(0, coerce_int(p_entry.get("solar_cells"), 0))
    already_s9 = stationed_s9 + queued_s9
    temp_c = coerce_int(p_entry.get("temperature_c"), 0)
    r2_target = max(0, coerce_int(research_target.get("r2", research_now.get("r2", 0)), 0))
    cur_b9 = max(coerce_int(raw_lvls.get("b9", 0), 0), coerce_int(in_prog_b_max.get((idx, "b9"), 0), 0))
    tgt_b9 = coerce_int(raw_tlvls.get("b9", 0), 0)
    cur_b7 = max(coerce_int(raw_lvls.get("b7", 0), 0), coerce_int(in_prog_b_max.get((idx, "b7"), 0), 0))
    tgt_b7 = coerce_int(raw_tlvls.get("b7", 0), 0)
    include_wf_unlock = cur_b9 < 1 and tgt_b9 < 1

    crossover = game_data.solar_crossover_fusion_level(
        temp_c,
        r2_target,
        vs_fusion_cost_ratio=solar_settings.vs_fusion_cost_ratio,
        include_weapons_factory_unlock=include_wf_unlock,
    )
    if crossover is None:
        return

    solved = _solve_trimmed_b5_and_s9(
        raw_tlvls,
        raw_lvls=raw_lvls,
        in_prog_b_max=in_prog_b_max,
        idx=idx,
        temp_c=temp_c,
        r2_target=r2_target,
        already_s9=already_s9,
        solar_settings=solar_settings,
        crossover=crossover,
    )
    trial_targets, trimmed_b5, orig_tgt_b5, new_s9_total, e_used, cell_e, target_deficit = solved
    crossover_b5 = trimmed_b5

    if new_s9_total <= 0:
        if orig_tgt_b5 > trimmed_b5 and target_deficit <= 1e-9:
            raw_tlvls["b5"] = trimmed_b5
        return

    trimmed_b5 = _backfill_fusion_under_cap(
        trial_targets,
        trimmed_b5=trimmed_b5,
        orig_tgt_b5=orig_tgt_b5,
        e_used=e_used,
        covered_e=float(new_s9_total) * cell_e,
        target_deficit=target_deficit,
        temp_c=temp_c,
        r2_target=r2_target,
        already_s9=already_s9,
    )
    ok_wf, needs_b9_unlock = _unlock_wf_if_feasible(
        p_entry,
        raw_tlvls,
        cur_b9=cur_b9,
        tgt_b9=tgt_b9,
        cur_b7=cur_b7,
        tgt_b7=tgt_b7,
        r2_target=r2_target,
        trimmed_b5=trimmed_b5,
    )
    if ok_wf:
        _finalize_solar_target_entry(
            p_entry,
            raw_tlvls,
            trimmed_b5=trimmed_b5,
            new_s9_total=new_s9_total,
            temp_c=temp_c,
            r2_target=r2_target,
            solar_settings=solar_settings,
            needs_b9_unlock=needs_b9_unlock,
            crossover_b5=crossover_b5,
        )


def apply_solar_cells_plan_transforms(
    state: GameStateLike,
    problem_planets: Sequence[dict[str, object]],
    *,
    research_now: Mapping[str, int],
    research_target: Mapping[str, int],
    in_prog_b_max: Mapping[tuple[int, str], int],
    solar_settings: game_data.SolarSettings | None,
) -> None:
    """Trim unbuilt post-crossover ``b5`` targets and register needed ``s9`` cells per planet."""
    if solar_settings is None or solar_settings.mode == "off":
        return
    owned_by_pid = {int(p.planet_id): p for p in state.planets if int(p.planet_id) > 0}
    active_p = state.active_planet()
    active_pid = int(active_p.planet_id) if active_p is not None else 0
    for idx, p_entry in enumerate(problem_planets):
        pid = coerce_int(p_entry.get("planet_id"), 0)
        _apply_solar_planet_transform(
            p_entry,
            idx=idx,
            live_planet=owned_by_pid.get(pid),
            is_active=(pid > 0 and pid == active_pid),
            state=state,
            research_now=research_now,
            research_target=research_target,
            in_prog_b_max=in_prog_b_max,
            solar_settings=solar_settings,
        )


def _max_batch_for_warehouses(target_levels: Mapping[str, int], unit_cost: Mapping[str, int]) -> int:
    limit = 1_000_000_000
    for res_key, wh_key in zip(RESOURCE_KEYS, WAREHOUSE_KEYS, strict=True):
        c = max(0, int(unit_cost.get(res_key, 0)))
        if c <= 0:
            continue
        cap = warehouse_capacity(max(0, coerce_int(target_levels.get(wh_key, 0), 0)))
        limit = min(limit, int(cap // c))
    return max(1, limit)


def _chunk_solar_batches(
    planet: Mapping[str, object], *, needed: int, batch_cap: int, cum: int, r2_now: int
) -> list[int]:
    hint = max(10, coerce_int(planet.get("solar_batch_hint"), 20))
    first_batch = 0
    cur_lvls = int_mapping(planet.get("levels"))
    if cur_lvls:
        temp_c, r2_i = coerce_int(planet.get("temperature_c"), 0), max(0, int(r2_now))
        cur_prod, cur_used = _target_energy_balance(cur_lvls, temp_c=temp_c, r2_level=r2_i, stationed_and_queued_s9=cum)
        cur_def, cell_e = max(0.0, cur_used - cur_prod), game_data.solar_cell_energy_per_unit(temp_c, r2_i)
        if cur_def > 1e-9 and cell_e > 0.0:
            cur_cells = min(needed, batch_cap, max(1, math.ceil(cur_def / cell_e - 1e-9)))
            if 0 < cur_cells < needed:
                first_batch = cur_cells
    batches: list[int] = [first_batch] if first_batch > 0 else []
    rem = needed - first_batch
    if rem <= 0:
        return batches
    if rem <= batch_cap and rem <= max(45, hint):
        return [*batches, rem]
    chunk = max(1, min(batch_cap, max(hint, math.ceil(rem / 12), 20)))
    while rem > 0:
        take = min(rem, chunk)
        batches.append(take)
        rem -= take
    return batches


def add_solar_ship_steps(
    steps: list[dict[str, object]],
    problem_planets: Sequence[Mapping[str, object]],
    *,
    append_step_fn: Callable[[list[dict[str, object]], dict[str, object], tuple[float, float, float, float]], None],
    speedup: float = 1.0,
    r2_now: int = 0,
) -> None:
    """Emit chained ``('ships', idx, 's9')`` batch steps into ``steps``."""
    ship_info = game_data.SHIPS.get(game_data.SOLAR_CELL_SLUG, {})
    base_build_s = coerce_finite_float(ship_info.get("base_build_time_s"), 1013.3333)
    ship_name = str(ship_info.get("name") or "Solar cells")
    unit_cost = game_data.solar_cell_cost()
    planet_count = len(problem_planets)

    for idx, planet in enumerate(problem_planets):
        needed = coerce_int(mapping_or_empty(planet.get("missing_ships")).get("s9"), 0)
        if needed <= 0:
            continue
        tlvl = int_mapping(planet.get("target_levels"))
        wh_limit = _max_batch_for_warehouses(tlvl, unit_cost)
        wf_tgt = max(1, coerce_int(tlvl.get("b9"), 1))
        micro_tgt = max(0, coerce_int(tlvl.get("b17"), 0))
        ship_48h = max_ship_order_quantity_48h(
            game_data.SOLAR_CELL_ID, wf_level=wf_tgt, micro_level=micro_tgt, speedup=speedup
        )
        batch_cap = wh_limit if ship_48h is None else min(wh_limit, ship_48h)
        cum = coerce_int(planet.get("solar_cells"), 0) + coerce_int(planet.get("queued_solar_cells"), 0)
        batches = _chunk_solar_batches(planet, needed=needed, batch_cap=batch_cap, cum=cum, r2_now=r2_now)
        for qty in batches:
            cum_from = cum
            cum_to = cum + qty
            cum = cum_to
            step_cost = {rk: int(unit_cost.get(rk, 0)) * int(qty) for rk in RESOURCE_KEYS}
            append_step_fn(
                steps,
                {
                    "kind": "ships",
                    "planet": idx,
                    "key": game_data.SOLAR_CELL_KEY,
                    "name": ship_name,
                    "level_from": 0,
                    "level_to": int(qty),
                    "solar_cumulative_from": int(cum_from),
                    "solar_cumulative_to": int(cum_to),
                    "base_hours": float(qty) * base_build_s / 3600.0,
                    "queue": planet_count + 1 + idx,
                    "pay_planet": idx,
                    "requires": [(idx, "b9", 1)],
                    "chain": ("ships", idx, game_data.SOLAR_CELL_KEY),
                },
                _cost_tuple(step_cost),
            )
