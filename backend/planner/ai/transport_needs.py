"""Distance- and dispatch-delay-aware live transport needs for AI-Planner steps."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence

from backend.core import catalog as game_data
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.planner import research_program
from backend.planner.ai._end_date import filter_steps_for_end_date
from backend.planner.ai._payback import PigValueConfigLike
from backend.planner.ai._problem_queues import (
    TravelLawConfigLike,
    make_donor_lead_lookup,
    travel_law_settings_effective_key,
)
from backend.planner.ai._reconcile_helpers import (
    PlannedActionLike,
    ReadConfigLike,
    index_planets,
    match_step_planet,
    resource_value,
)
from backend.planner.ai._reconcile_solar import apply_early_ship_steps
from backend.planner.ai._transport_helpers import (
    apply_program_research_need,
    extract_in_progress_maps,
    make_base_hours_fn,
    merge_need_entry,
    planet_hourly_rates,
    process_rule_a_actions,
    projected_gap,
    select_lab_planet_index,
    storage_cap_ratio_for,
)
from backend.planner.ai._types import GameStateLike, PlanetLike, safe_speedup
from backend.planner.ai.telemetry import fmt_path_time
from backend.planner.config_optimizer import RESOURCE_KEYS, full_cost, research_catalog


def _apply_early_build_step(
    step: Mapping[str, object],
    *,
    entity_key: str,
    target_level: int,
    seq: int,
    planets_by_id: Mapping[int, PlanetLike],
    planets_by_coords: Mapping[str, PlanetLike],
    research_now: Mapping[str, int],
    eff_buildings_by_pid: Mapping[int, Mapping[str, int]],
    eff_researches: Mapping[str, int],
    queue_rem_by_pid: Mapping[int, float],
    exec_dur_by_pid: Mapping[int, float],
    exec_cost_by_pid: Mapping[int, Sequence[float]],
    inbound_cargo_by_pid: Mapping[int, Sequence[float]],
    early_checked_planets: set[int],
    needs: dict[int, dict[str, object]],
    lead_for_planet: Callable[[PlanetLike], float],
    speedup: float,
) -> None:
    planet = match_step_planet(step, planets_by_id, planets_by_coords)
    if planet is None:
        return
    pid = int(planet.planet_id)
    if pid in early_checked_planets or not (entity_key.startswith("b") and entity_key[1:].isdigit()):
        return
    bid = int(entity_key[1:])
    b_info = game_data.BUILDING_BY_ID.get(bid)
    if not b_info:
        return
    eff_b = eff_buildings_by_pid.get(pid, {})
    cur_eff = eff_b.get(entity_key, 0)
    if cur_eff >= target_level or target_level != cur_eff + 1:
        return
    if game_data.missing_prerequisites("buildings", bid, buildings=eff_b, researches=eff_researches):
        return
    if planet.fields_max > 0 and planet.fields_used >= planet.fields_max:
        early_checked_planets.add(pid)
        return

    rem_s = max(queue_rem_by_pid.get(pid, 0.0), exec_dur_by_pid.get(pid, 0.0))
    if rem_s <= 0.0:
        return
    lead_s = lead_for_planet(planet)
    early_checked_planets.add(pid)
    if rem_s > lead_s + 1e-6:
        return

    cost_dict = full_cost(game_data.building_cost(bid, target_level))
    cost_vals = [float(cost_dict[r]) for r in RESOURCE_KEYS]
    if bid not in (11, 12, 13, 14) and any(
        (cap := resource_value(planet.storage, r)) > 0 and cost_vals[pos] > cap for pos, r in enumerate(RESOURCE_KEYS)
    ):
        return

    rem_hr = rem_s / 3600.0
    gap = projected_gap(
        planet,
        cost_vals,
        exec_cost_by_pid.get(pid, (0.0, 0.0, 0.0, 0.0)),
        inbound_cargo_by_pid.get(pid, (0.0, 0.0, 0.0, 0.0)),
        planet_hourly_rates(planet, speedup=speedup, research_now=research_now),
        rem_hr,
    )
    if sum(gap) <= 0:
        return
    b_name = str(step.get("entity_name") or b_info["name"])
    needs[pid] = {
        "pig_iron": gap[0],
        "metal": gap[1],
        "kryptonite": gap[2],
        "spice": gap[3],
        "label": (
            f"early pre-ship #{seq}: {b_name} L{target_level} "
            f"(queue free in {fmt_path_time(rem_hr)}, lead {fmt_path_time(lead_s / 3600.0)})"
        ),
        "need_by_sec": round(rem_s, 1),
        "lead_sec": round(lead_s, 1),
        "storage_cap_ratio": storage_cap_ratio_for(planet, cost_vals),
    }


def _apply_early_research_step(
    step: Mapping[str, object],
    *,
    entity_key: str,
    target_level: int,
    seq: int,
    lab_planet: PlanetLike,
    research_now: Mapping[str, int],
    eff_buildings_by_pid: Mapping[int, Mapping[str, int]],
    eff_researches: Mapping[str, int],
    research_rem_sec: float,
    exec_res_dur: float,
    exec_cost_by_pid: Mapping[int, Sequence[float]],
    inbound_cargo_by_pid: Mapping[int, Sequence[float]],
    needs: dict[int, dict[str, object]],
    lead_for_planet: Callable[[PlanetLike], float],
    speedup: float,
) -> bool:
    """Return True when the global early-research slot has been evaluated (consuming the single check)."""
    r_info = game_data.RESEARCH_BY_ID.get(entity_key)
    if not r_info:
        return False
    cur_eff = eff_researches.get(entity_key, 0)
    if cur_eff >= target_level or target_level != cur_eff + 1:
        return False
    lab_pid = int(lab_planet.planet_id)
    if game_data.missing_prerequisites(
        "research", entity_key, buildings=eff_buildings_by_pid.get(lab_pid, {}), researches=eff_researches
    ):
        return False

    rem_s = max(research_rem_sec, exec_res_dur)
    if rem_s <= 0.0:
        return False
    lead_s = lead_for_planet(lab_planet)
    if rem_s > lead_s + 1e-6:
        return True

    levels_raw = r_info.get("levels")
    levels_map: Mapping[object, object] = levels_raw if isinstance(levels_raw, Mapping) else {}
    lvl_row = levels_map.get(target_level)
    raw_c = lvl_row.get("cost") if isinstance(lvl_row, Mapping) else None
    cost_dict = full_cost(raw_c or {})
    cost_vals = [float(cost_dict[r]) for r in RESOURCE_KEYS]
    rem_hr = rem_s / 3600.0
    gap = projected_gap(
        lab_planet,
        cost_vals,
        exec_cost_by_pid.get(lab_pid, (0.0, 0.0, 0.0, 0.0)),
        inbound_cargo_by_pid.get(lab_pid, (0.0, 0.0, 0.0, 0.0)),
        planet_hourly_rates(lab_planet, speedup=speedup, research_now=research_now),
        rem_hr,
    )
    if sum(gap) <= 0:
        return True
    r_name = str(step.get("entity_name") or r_info["name"])
    merge_need_entry(
        needs,
        lab_pid,
        gap=gap,
        label=(
            f"early pre-ship #{seq}: {r_name} L{target_level} "
            f"(lab free in {fmt_path_time(rem_hr)}, lead {fmt_path_time(lead_s / 3600.0)})"
        ),
        need_by_sec=rem_s,
        lead_sec=lead_s,
        cap_ratio=storage_cap_ratio_for(lab_planet, cost_vals),
    )
    return True


def _apply_early_preship_steps(
    steps: Sequence[object],
    *,
    prog_active: bool,
    planet_index: tuple[Mapping[int, PlanetLike], Mapping[str, PlanetLike], Sequence[PlanetLike]],
    lab_planet: PlanetLike | None,
    research_now: Mapping[str, int],
    eff_buildings_by_pid: Mapping[int, Mapping[str, int]],
    eff_researches: Mapping[str, int],
    queue_timing: tuple[
        Mapping[int, float],
        Mapping[int, float],
        float,
        float,
        Mapping[int, Sequence[float]],
        Mapping[int, Sequence[float]],
    ],
    needs: dict[int, dict[str, object]],
    lead_for_planet: Callable[[PlanetLike], float],
    speedup: float,
) -> None:
    planets_by_id, planets_by_coords, _normal_planets = planet_index
    queue_rem_by_pid, exec_dur_by_pid, research_rem_sec, exec_res_dur, exec_cost_by_pid, inbound_cargo_by_pid = (
        queue_timing
    )
    early_checked_planets: set[int] = set(needs.keys())
    early_checked_research = False
    for step in steps:
        if not isinstance(step, Mapping):
            continue
        kind = str(step.get("kind") or "").strip().upper()
        entity_key = str(step.get("entity_key") or "").strip()
        target_level = coerce_int(step.get("target_level"), 0)
        seq = coerce_int(step.get("seq"), 0)
        if not entity_key or target_level <= 0:
            continue
        if kind == "BUILD":
            _apply_early_build_step(
                step,
                entity_key=entity_key,
                target_level=target_level,
                seq=seq,
                planets_by_id=planets_by_id,
                planets_by_coords=planets_by_coords,
                research_now=research_now,
                eff_buildings_by_pid=eff_buildings_by_pid,
                eff_researches=eff_researches,
                queue_rem_by_pid=queue_rem_by_pid,
                exec_dur_by_pid=exec_dur_by_pid,
                exec_cost_by_pid=exec_cost_by_pid,
                inbound_cargo_by_pid=inbound_cargo_by_pid,
                early_checked_planets=early_checked_planets,
                needs=needs,
                lead_for_planet=lead_for_planet,
                speedup=speedup,
            )
        elif kind == "RESEARCH" and not early_checked_research and lab_planet is not None:
            if prog_active:
                continue
            early_checked_research = _apply_early_research_step(
                step,
                entity_key=entity_key,
                target_level=target_level,
                seq=seq,
                lab_planet=lab_planet,
                research_now=research_now,
                eff_buildings_by_pid=eff_buildings_by_pid,
                eff_researches=eff_researches,
                research_rem_sec=research_rem_sec,
                exec_res_dur=exec_res_dur,
                exec_cost_by_pid=exec_cost_by_pid,
                inbound_cargo_by_pid=inbound_cargo_by_pid,
                needs=needs,
                lead_for_planet=lead_for_planet,
                speedup=speedup,
            )


def _collect_early_transport_setup(
    state: GameStateLike,
    plan_result: Mapping[str, object],
    normal_planets: Sequence[PlanetLike],
    config: object = None,
) -> tuple[float, bool, dict[str, int], float, dict[str, int]]:
    raw_meta = plan_result.get("meta_parameters")
    meta: Mapping[str, object] = raw_meta if isinstance(raw_meta, Mapping) else {}
    raw_delay = (
        meta.get("transport_dispatch_delay_minutes")
        if "transport_dispatch_delay_minutes" in meta
        else (config.transport_dispatch_delay_minutes if isinstance(config, PigValueConfigLike) else 30.0)
    )
    dispatch_delay_sec = min(1440.0, max(0.0, coerce_finite_float(raw_delay, 30.0))) * 60.0
    use_measured = (
        bool(config.ai_use_measured_travel_law)
        if isinstance(config, TravelLawConfigLike)
        else (travel_law_settings_effective_key(meta) if "ai_use_measured_travel_law" in meta else True)
    )
    empire_ships = {
        sk: sum(max(0, int((p.ships or {}).get(sk, 0) or 0)) for p in normal_planets) for sk in ("s1", "s2", "s3")
    }
    speedup = safe_speedup(state, {})
    research_now = {
        str(key): max(0, int((state.researches or {}).get(str(key), 0) or 0)) for key, _ in research_catalog()
    }
    return dispatch_delay_sec, use_measured, empire_ships, speedup, research_now


def compute_early_transport_needs(
    state: GameStateLike,
    plan_result: Mapping[str, object],
    ai_actions: Sequence[PlannedActionLike] = (),
    *,
    config: ReadConfigLike | None = None,
) -> dict[int, dict[str, object]]:
    """Compute distance- & dispatch-delay-aware live transport needs for AI-Planner steps."""
    if not isinstance(plan_result, Mapping):
        return {}
    prog_active = research_program.program_blocks_other_research(state, config)
    steps = plan_result.get("steps")
    if not isinstance(steps, Sequence) or isinstance(steps, (str, bytes)) or (not steps and not prog_active):
        return {}
    steps = filter_steps_for_end_date(state, steps, config)
    planets_by_id, planets_by_coords, normal_planets = index_planets(state.planets or (), normal_only=True)
    if len(normal_planets) < 2:
        return {}

    dispatch_delay_sec, use_measured, empire_ships, speedup, research_now = _collect_early_transport_setup(
        state, plan_result, normal_planets, config=config
    )
    lab_idx = select_lab_planet_index(state, normal_planets)
    base_hours_fn = make_base_hours_fn()
    researches = state.researches or {}
    lead_fn = make_donor_lead_lookup(normal_planets, empire_ships, researches, dispatch_delay_sec, use_measured)

    inbound_by_pid, queue_rem_by_pid, eff_buildings_by_pid, research_rem_sec, eff_researches = extract_in_progress_maps(
        state,
        normal_planets,
        speedup=speedup,
        research_now=research_now,
        lab_idx=lab_idx,
        base_hours_fn=base_hours_fn,
    )
    needs, exec_cost_by_pid, exec_dur_by_pid, exec_res_dur = process_rule_a_actions(
        ai_actions,
        planets_by_id=planets_by_id,
        normal_planets=normal_planets,
        empire_ships=empire_ships,
        researches=researches,
        inbound_cargo_by_pid=inbound_by_pid,
        eff_buildings_by_pid=eff_buildings_by_pid,
        eff_researches=eff_researches,
        dispatch_delay_sec=dispatch_delay_sec,
        speedup=speedup,
        base_hours_fn=base_hours_fn,
        use_measured_travel_law=use_measured,
    )
    lab_planet = normal_planets[lab_idx] if 0 <= lab_idx < len(normal_planets) else None
    apply_program_research_need(
        state,
        prog_active=prog_active,
        lab_planet=lab_planet,
        normal_planets=normal_planets,
        empire_ships=empire_ships,
        researches=researches,
        research_rem_sec=research_rem_sec,
        exec_res_dur=exec_res_dur,
        exec_cost_by_pid=exec_cost_by_pid,
        inbound_cargo_by_pid=inbound_by_pid,
        needs=needs,
        dispatch_delay_sec=dispatch_delay_sec,
        use_measured_travel_law=use_measured,
    )
    initial_need_pids = set(needs.keys())
    planet_idx = (planets_by_id, planets_by_coords, normal_planets)
    qt = (queue_rem_by_pid, exec_dur_by_pid, research_rem_sec, exec_res_dur, exec_cost_by_pid, inbound_by_pid)
    in_prog = (eff_buildings_by_pid, queue_rem_by_pid, exec_dur_by_pid, exec_cost_by_pid, inbound_by_pid)
    _apply_early_preship_steps(
        steps,
        prog_active=prog_active,
        planet_index=planet_idx,
        lab_planet=lab_planet,
        research_now=research_now,
        eff_buildings_by_pid=eff_buildings_by_pid,
        eff_researches=eff_researches,
        queue_timing=qt,
        needs=needs,
        lead_for_planet=lead_fn,
        speedup=speedup,
    )
    apply_early_ship_steps(
        state,
        steps,
        planet_index=planet_idx,
        ship_and_research=(empire_ships, research_now),
        in_progress_maps=in_prog,
        initial_need_pids=initial_need_pids,
        needs=needs,
        dispatch_delay_sec=dispatch_delay_sec,
        speedup=speedup,
        use_measured_travel_law=use_measured,
    )
    return needs


__all__ = ["compute_early_transport_needs"]
