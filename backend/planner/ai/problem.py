"""Causal path-problem construction from live ``GameState`` to ``target_config``."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence

from backend.core import catalog as game_data
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.model import normalize_planet_type
from backend.planner._starbase_pig_value import compute_hub_metal_reserve_shortfall
from backend.planner.ai._event_horizon import resolve_problem_event_income_horizon
from backend.planner.ai._lab_jit import extract_quiet_hours_utc
from backend.planner.ai._payback_expand import (
    expand_payback_candidates,
    expand_starbase_capacity_target,
    tag_accelerator_metadata,
    tag_payback_extra_steps,
)
from backend.planner.ai._problem_in_progress import _extract_live_in_progress_state
from backend.planner.ai._problem_planets import (
    _extract_explicit_demolition_targets,
    _extract_target_buildings,
    _match_live_planet,
    resolve_problem_planets,
    summarize_problem_meta,
)
from backend.planner.ai._problem_steps import (
    _path_requirements,
    aggregate_start_stock,
    apply_in_progress_floors,
    compute_transport_matrices,
    generate_and_validate_steps,
)
from backend.planner.ai._slot_sat_helpers import build_problem_slot_saturation_payload
from backend.planner.ai._solar_ai import apply_solar_cells_plan_transforms
from backend.planner.ai._types import GameStateLike, PlanetLike, safe_speedup
from backend.planner.config_optimizer import (
    build_monotonic_base_times,
    normalize_planet_names_map,
    research_catalog,
)


def planet_hourly_output(totals: Sequence[float]) -> tuple[float, float, float, float, float, float, float]:
    """Return ``(pig_iron_mined, pig_iron_left, metal, kryptonite, spice, power_ratio, smelting_ratio)``."""
    pig_iron, metal, kryptonite, spice, pig_iron_used, spice_used, energy_produced, energy_used = totals
    power_ratio = min(1.0, energy_produced / energy_used) if energy_used > 0.0 else 1.0
    mined = pig_iron * power_ratio
    wanted = pig_iron_used * power_ratio
    smelting_ratio = min(1.0, mined / wanted) if wanted > 0.0 else 1.0
    return (
        mined,
        mined - wanted * smelting_ratio,
        metal * power_ratio * smelting_ratio,
        kryptonite * power_ratio,
        spice * power_ratio - spice_used,
        power_ratio,
        smelting_ratio,
    )


def _resolve_target_meta(
    target_config: Mapping[str, object], planet_names: Mapping[str, str] | None
) -> tuple[dict[str, str], bool]:
    merged: dict[str, str] = {}
    tc_meta, tc_summary = target_config.get("meta_parameters"), target_config.get("summary")
    allow_demo = False
    if isinstance(tc_meta, Mapping):
        merged.update(normalize_planet_names_map(tc_meta.get("planet_names")))
        merged.update(normalize_planet_names_map(tc_meta.get("custom_planet_names")))
        allow_demo = bool(tc_meta.get("allow_demolition", False) or tc_meta.get("ALLOW_DEMOLITION", False))
    if not allow_demo and isinstance(tc_summary, Mapping):
        allow_demo = bool(tc_summary.get("allow_demolition", False))
    merged.update(normalize_planet_names_map(target_config.get("planet_names")))
    merged.update(normalize_planet_names_map(target_config.get("custom_planet_names")))
    if isinstance(planet_names, Mapping):
        merged.update(normalize_planet_names_map(planet_names))
    return merged, allow_demo


def _select_central_and_lab_planets(problem_planets: Sequence[dict[str, object]]) -> tuple[int, int]:
    central = next((coerce_int(p["index"], 0) for p in problem_planets if bool(p["is_central_planet"])), 0)
    problem_planets[central]["is_central_planet"] = True
    lab = next((coerce_int(p["index"], -1) for p in problem_planets if bool(p["pays_for_research"])), -1)
    if lab < 0:
        best_lab = max(
            problem_planets,
            key=lambda p: (
                coerce_int(p["target_levels"].get("b8", 0) if isinstance(p["target_levels"], Mapping) else 0, 0),
                coerce_int(p["levels"].get("b8", 0) if isinstance(p["levels"], Mapping) else 0, 0),
            ),
        )
        b_tl = best_lab["target_levels"]
        if isinstance(b_tl, Mapping) and coerce_int(b_tl.get("b8", 0), 0) > 0:
            lab = coerce_int(best_lab["index"], 0)
            problem_planets[lab]["pays_for_research"] = True
    return central, lab


def _make_base_hours_fn() -> Callable[[str, int], float]:
    base_times: dict[str, dict[int, float]] = {}

    def _base_hours(key: str, level: int) -> float:
        if key not in base_times:
            info = (
                game_data.BUILDING_BY_ID.get(int(key[1:])) if key.startswith("b") else game_data.RESEARCH_BY_ID.get(key)
            )
            if not isinstance(info, Mapping):
                base_times[key] = {}
                return 0.0
            lmap = info.get("levels") or {}
            base_times[key] = build_monotonic_base_times(
                lmap, max(int(info.get("max_table_level") or len(lmap)), level)
            )
        return float(base_times[key].get(level, 0.0)) / 3600.0

    return _base_hours


def _assemble_problem_payload(
    *,
    state: GameStateLike,
    problem_planets: list[dict[str, object]],
    owned_normal: Sequence[PlanetLike],
    used_ids: set[int],
    central_planet: int,
    lab_planet: int,
    speedup: float,
    allow_demo: bool,
    research_now: Mapping[str, int],
    research_target: Mapping[str, int],
    steps: list[dict[str, object]],
    in_prog_builds: Sequence[Mapping[str, object]],
    in_prog_res: Sequence[Mapping[str, object]],
    in_flight: Sequence[Mapping[str, object]],
    use_measured_travel_law: bool = True,
    pig_build_value_enabled: bool = True,
    accelerator_payback_enabled: bool = False,
    hub_metal_reserve_shortfall: float = 0.0,
    slot_saturation_payload: Mapping[str, object] | None = None,
    operator_quiet_hours_utc: str = "",
) -> dict[str, object]:
    """Assemble the complete causal problem dict."""
    stock = aggregate_start_stock(state, problem_planets, used_ids, central_planet)
    emp_ships, fb_dist, fb_factor, t_sec, t_hrs, d_units, hulls, avg_sec, max_sec = compute_transport_matrices(
        problem_planets, owned_normal, research_now, use_measured_travel_law=use_measured_travel_law
    )
    init_bf, demo_by_pid = summarize_problem_meta(problem_planets)
    return {
        **(dict(slot_saturation_payload) if slot_saturation_payload is not None else {}),
        "speedup_factor": speedup,
        "planets": problem_planets,
        "allow_demolition": bool(allow_demo),
        "demolish_targets": demo_by_pid,
        "initial_blast_furnace": init_bf,
        "research_levels": dict(research_now),
        "research_target": dict(research_target),
        "lab_planet": lab_planet,
        "central_planet": central_planet,
        "start_stock": tuple(stock),
        "steps": steps,
        "in_progress_builds": in_prog_builds,
        "in_progress_research": in_prog_res,
        "in_flight_arrivals": in_flight,
        "empire_transport_ships": emp_ships,
        "fallback_distance_units": fb_dist,
        "fallback_time_factor": fb_factor,
        "use_measured_travel_law": bool(use_measured_travel_law),
        "pig_build_value_enabled": bool(pig_build_value_enabled),
        "accelerator_payback_enabled": bool(accelerator_payback_enabled),
        "hub_metal_reserve_shortfall": round(max(0.0, float(hub_metal_reserve_shortfall)), 2),
        "travel_seconds": t_sec,
        "travel_hours": t_hrs,
        "distance_units": d_units,
        "transport_hull_by_planet": hulls,
        "avg_transport_travel_seconds": round(avg_sec, 2),
        "max_transport_travel_seconds": round(max_sec, 2),
        "live_snapshot_ts": max(0.0, coerce_finite_float(state.timestamp, 0.0)),
        "operator_quiet_hours_utc": operator_quiet_hours_utc,
        "started_from_live_state": True,
    }


def _extract_problem_inputs(
    state: GameStateLike,
    target_config: Mapping[str, object],
    planet_names: Mapping[str, str] | None,
) -> tuple[Sequence[object], dict[str, str], bool, float, list[PlanetLike], dict[str, int], dict[str, int]]:
    if not isinstance(target_config, Mapping) or target_config.get("schema_version") != 1:
        found = (
            target_config.get("schema_version") if isinstance(target_config, Mapping) else type(target_config).__name__
        )
        raise ValueError(f"target_config must be a schema_version=1 dict, got {found!r}")
    raw_planets = target_config.get("planets")
    if not isinstance(raw_planets, Sequence) or isinstance(raw_planets, (str, bytes)) or not raw_planets:
        raise ValueError("target_config['planets'] must be a non-empty sequence")
    merged_names, allow_demo = _resolve_target_meta(target_config, planet_names)
    raw_inputs = target_config.get("inputs")
    speed_in = raw_inputs.get("universe_speedup_factor") if isinstance(raw_inputs, Mapping) else None
    speedup = safe_speedup(state, {"speedup_factor": speed_in})
    owned_normal = [p for p in state.planets if normalize_planet_type(p) == "normal"]
    research_now = {str(k): max(0, int(state.researches.get(str(k), 0) or 0)) for k, _ in research_catalog()}
    raw_pr = target_config.get("planned_research_levels")
    pr_map: Mapping[str, object] = raw_pr if isinstance(raw_pr, Mapping) else {}
    research_target = {k: max(research_now[k], max(0, coerce_int(pr_map.get(k, 0), 0))) for k in research_now}
    return raw_planets, merged_names, allow_demo, speedup, owned_normal, research_now, research_target


def _build_problem_steps(
    state: GameStateLike,
    problem_planets: list[dict[str, object]],
    *,
    research_now: dict[str, int],
    research_target: dict[str, int],
    in_prog_builds: list[dict[str, object]],
    in_prog_res: list[dict[str, object]],
    central_planet: int,
    lab_planet: int,
    base_hours: Callable[[str, int], float],
    speedup: float,
    allow_demo: bool,
    demolition_time_factor: float,
    colony_founding_hours: float,
    solar_settings: game_data.SolarSettings | None,
    expand_economy_beyond_targets: bool,
    cap_buildings_to_co_targets: bool,
    starbase_config: object | None,
    owned_normal: Sequence[PlanetLike],
    accelerator_payback_enabled: bool,
) -> list[dict[str, object]]:
    in_prog_b_max, in_prog_r_max = apply_in_progress_floors(
        problem_planets, research_target, in_prog_builds, in_prog_res
    )
    co_research_target = (
        expand_payback_candidates(
            problem_planets,
            lab_planet=lab_planet,
            research_now=research_now,
            research_target=research_target,
            in_prog_b_max=in_prog_b_max,
            in_prog_r_max=in_prog_r_max,
            expand_accelerators=accelerator_payback_enabled,
            cap_buildings_to_co_targets=cap_buildings_to_co_targets,
        )
        if expand_economy_beyond_targets
        else dict(research_target)
    )
    if expand_economy_beyond_targets and not cap_buildings_to_co_targets:
        expand_starbase_capacity_target(
            state,
            problem_planets,
            research_now=research_now,
            research_target=research_target,
            starbase_config=starbase_config,
        )
    apply_solar_cells_plan_transforms(
        state,
        problem_planets,
        research_now=research_now,
        research_target=research_target,
        in_prog_b_max=in_prog_b_max,
        solar_settings=solar_settings,
        allow_wf_unlock=not cap_buildings_to_co_targets,
    )
    steps = generate_and_validate_steps(
        problem_planets,
        research_now=research_now,
        research_target=research_target,
        in_progress_b_max=in_prog_b_max,
        in_progress_r_max=in_prog_r_max,
        allow_demolition=allow_demo,
        demolition_time_factor=demolition_time_factor,
        colony_founding_hours=colony_founding_hours,
        lab_planet=lab_planet,
        central_planet=central_planet,
        base_hours=base_hours,
        speedup=speedup,
    )
    if accelerator_payback_enabled:
        tag_accelerator_metadata(
            steps,
            problem_planets,
            state=state,
            owned_normal=owned_normal,
            starbase_config=starbase_config,
        )
    if expand_economy_beyond_targets:
        tag_payback_extra_steps(steps, problem_planets, co_research_target)
    return steps


def build_path_problem(
    state: GameStateLike,
    target_config: Mapping[str, object],
    *,
    pad_generic_colonies: bool = False,
    colony_founding_hours: float = 0.0,
    demolition_time_factor: float = 1.0,
    planet_names: Mapping[str, str] | None = None,
    solar_settings: game_data.SolarSettings | None = None,
    expand_economy_beyond_targets: bool = False,
    cap_buildings_to_co_targets: bool = False,
    starbase_config: object | None = None,
    use_measured_travel_law: bool = True,
    pig_build_value_enabled: bool = True,
    slot_saturation_enabled: bool = False,
    accelerator_payback_enabled: bool = False,
    attack_telemetry: Mapping[str, object] | None = None,
    fixed_income: Mapping[str, float] | None = None,
    slot_income: Mapping[str, float] | None = None,
) -> dict[str, object]:
    """Build the causal step problem from live ``state`` to ``target_config``."""
    raw_planets, merged_names, allow_demo, speedup, owned_normal, research_now, research_target = (
        _extract_problem_inputs(state, target_config, planet_names)
    )

    problem_planets, used_ids = resolve_problem_planets(
        raw_planets,
        owned_normal,
        allow_demolition=allow_demo,
        pad_generic_colonies=pad_generic_colonies,
        merged_planet_names=merged_names,
    )
    central_planet, lab_planet = _select_central_and_lab_planets(problem_planets)
    event_ctx = resolve_problem_event_income_horizon(state, attack_telemetry)
    sat_payload = build_problem_slot_saturation_payload(
        state,
        attack_telemetry,
        problem_planets=problem_planets,
        fixed_income=fixed_income,
        slot_income=slot_income,
        slot_saturation_enabled=slot_saturation_enabled,
        expand_targets=(expand_economy_beyond_targets and not cap_buildings_to_co_targets),
        event_ctx=event_ctx,
    )
    if event_ctx is not None:
        sat_payload["event_income_horizon"] = event_ctx
    base_hours = _make_base_hours_fn()
    in_prog_builds, in_prog_res, in_flight = _extract_live_in_progress_state(
        state,
        problem_planets,
        speedup=speedup,
        research_now=research_now,
        base_hours_fn=base_hours,
        lab_planet_index=lab_planet,
    )
    steps = _build_problem_steps(
        state,
        problem_planets,
        research_now=research_now,
        research_target=research_target,
        in_prog_builds=in_prog_builds,
        in_prog_res=in_prog_res,
        central_planet=central_planet,
        lab_planet=lab_planet,
        base_hours=base_hours,
        speedup=speedup,
        allow_demo=allow_demo,
        demolition_time_factor=demolition_time_factor,
        colony_founding_hours=colony_founding_hours,
        solar_settings=solar_settings,
        expand_economy_beyond_targets=expand_economy_beyond_targets,
        cap_buildings_to_co_targets=cap_buildings_to_co_targets,
        starbase_config=starbase_config,
        owned_normal=owned_normal,
        accelerator_payback_enabled=accelerator_payback_enabled,
    )
    return _assemble_problem_payload(
        state=state,
        problem_planets=problem_planets,
        owned_normal=owned_normal,
        used_ids=used_ids,
        central_planet=central_planet,
        lab_planet=lab_planet,
        speedup=speedup,
        allow_demo=allow_demo,
        research_now=research_now,
        research_target=research_target,
        steps=steps,
        in_prog_builds=in_prog_builds,
        in_prog_res=in_prog_res,
        in_flight=in_flight,
        use_measured_travel_law=use_measured_travel_law,
        pig_build_value_enabled=pig_build_value_enabled,
        accelerator_payback_enabled=accelerator_payback_enabled,
        hub_metal_reserve_shortfall=compute_hub_metal_reserve_shortfall(state, starbase_config),
        slot_saturation_payload=sat_payload,
        operator_quiet_hours_utc=extract_quiet_hours_utc(starbase_config),
    )


__all__ = [
    "_extract_explicit_demolition_targets",
    "_extract_target_buildings",
    "_match_live_planet",
    "_path_requirements",
    "build_path_problem",
    "planet_hourly_output",
]
