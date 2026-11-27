"""Constructor argument validation, static problem indexing, and final-state metrics."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.core import catalog as game_data
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.config import safe_cfg_bool
from backend.planner._late_game_policy import is_late_game_horizon_hours
from backend.planner.ai._end_date import build_capped_horizon_suffix, is_teleporter_experiment_step
from backend.planner.ai._payback_sim import build_sim_payback_setup
from backend.planner.ai._problem_queues import DEFAULT_FALLBACK_TIME_FACTOR, build_initial_blast_furnace
from backend.planner.ai._sim_production import ProductionModel, compute_sim_attack_vectors
from backend.planner.ai._sim_types import (
    ChainIndex,
    FinalMetrics,
    SimProblemData,
    Vec4,
    build_sim_cost_tables,
    chain_key_from_object,
    int4_from_object,
    int_mapping,
    list_of_mappings,
    mapping_or_empty,
    reqs_from_object,
    validate_simulator_args,
    vec4_from_object,
)
from backend.planner.ai._slot_sat_helpers import extract_planet_slot_tables
from backend.planner.ai._types import PATH_HOURS_PER_WEEK
from backend.planner.ai.problem import planet_hourly_output
from backend.planner.config_optimizer import RESOURCE_KEYS, building_time_divisor, shipyard_time_divisor


def _index_step_chains(
    steps: Sequence[Mapping[str, object]],
    kind: Sequence[str],
    step_planet: Sequence[int],
    planet_count: int,
    research_queue: int,
) -> ChainIndex:
    chains: dict[tuple[str, int, str], list[int]] = {}
    for step in steps:
        chains.setdefault(chain_key_from_object(step.get("chain")), []).append(coerce_int(step.get("id"), 0))
    chain_steps = list(chains.values())
    step_chain = [0] * len(steps)
    build_chains: list[dict[str, int]] = [{} for _ in range(planet_count)]
    demolish_chains: list[list[int]] = [[] for _ in range(planet_count)]
    ship_chains: list[list[int]] = [[] for _ in range(planet_count)]
    colonize_step = [-1] * planet_count
    research_chains: dict[str, int] = {}
    for chain_index, ((ckind, cplanet, ckey), members) in enumerate(chains.items()):
        for member in members:
            step_chain[member] = chain_index
        if ckind == "build":
            build_chains[cplanet][ckey] = chain_index
        elif ckind == "demolish":
            demolish_chains[cplanet].append(chain_index)
        elif ckind == "ships":
            ship_chains[cplanet].append(chain_index)
        elif ckind == "colonize":
            colonize_step[cplanet] = members[0]
        else:
            research_chains[ckey] = chain_index
    target_step_count = sum(1 for k in kind if k != "demolish")
    builds_per_planet = [
        sum(1 for p, k in zip(step_planet, kind, strict=False) if p == idx and k == "build")
        for idx in range(planet_count)
    ]
    research_dependents: dict[str, set[int]] = {}
    for step in steps:
        p_idx = coerce_int(step.get("planet"), -1)
        owner = research_queue if p_idx < 0 else p_idx
        for req_owner, rkey, _lvl in reqs_from_object(step.get("requires")):
            if req_owner < 0:
                research_dependents.setdefault(rkey, set()).add(owner)
    return ChainIndex(
        chain_steps=chain_steps,
        step_chain=step_chain,
        build_chains=build_chains,
        demolish_chains=demolish_chains,
        ship_chains=ship_chains,
        colonize_step=colonize_step,
        research_chains=research_chains,
        target_step_count=target_step_count,
        builds_per_planet=builds_per_planet,
        research_dependents=research_dependents,
    )


type _ArgsT = tuple[Vec4, Vec4, int | None, int, float, float]
type _RatesT = tuple[tuple[float, ...], tuple[float, ...], Vec4, float]
type _PbT = tuple[str, Vec4, float, list[bool], list[bool], list[bool], list[Vec4], list[int], int]
type _TrT = tuple[
    tuple[dict[str, object], ...],
    tuple[dict[str, object], ...],
    dict[str, int],
    float,
    float,
    bool,
    dict[str, object],
    tuple[dict[str, object], ...],
]


def _prepare_rates_and_setup(
    problem: Mapping[str, object],
    planets: list[dict[str, object]],
    steps: list[dict[str, object]],
    kind: list[str],
    step_planet: list[int],
    *,
    spare_percent: Mapping[str, float] | None,
    fleet_command_center_level: int | None,
    reward_weeks: int,
    weekly_discount: float,
    transport_dispatch_delay_minutes: float,
    attack_income: Mapping[str, float],
    slot_attack_income: Mapping[str, float] | None,
    valuation_mode: str,
    payback_window_hours: float,
    starbase_prices: Vec4 | None,
    use_measured_travel_law: bool | None,
    horizon_cap_hours: float | None = None,
) -> tuple[_ArgsT, _RatesT, tuple[Vec4, Vec4, Vec4], _PbT, _TrT]:
    args_t = validate_simulator_args(
        spare_percent=spare_percent,
        fleet_command_center_level=fleet_command_center_level,
        reward_weeks=reward_weeks,
        weekly_discount=weekly_discount,
        transport_dispatch_delay_minutes=transport_dispatch_delay_minutes,
        resource_keys=RESOURCE_KEYS,
    )
    rates_t: _RatesT = build_capped_horizon_suffix(
        args_t[3], args_t[4], PATH_HOURS_PER_WEEK, game_data.MERCHANT_RATES_IN_SPICE, RESOURCE_KEYS, horizon_cap_hours
    )
    atk_t = compute_sim_attack_vectors(planets, attack_income, slot_attack_income, args_t[2], problem=problem)
    pb_t = build_sim_payback_setup(
        problem,
        steps,
        kind,
        step_planet,
        len(planets),
        rates_t[2],
        valuation_mode=valuation_mode,
        payback_window_hours=payback_window_hours,
        starbase_prices=starbase_prices,
    )
    init_bf, b2_capable = build_initial_blast_furnace(problem, planets)
    jobs = list_of_mappings(problem.get("in_progress_builds")) + list_of_mappings(problem.get("in_progress_research"))
    tr_t = (
        tuple(jobs),
        tuple(list_of_mappings(problem.get("in_flight_arrivals"))),
        int_mapping(problem.get("empire_transport_ships")),
        coerce_finite_float(problem.get("fallback_distance_units"), 1175.0),
        coerce_finite_float(problem.get("fallback_time_factor"), DEFAULT_FALLBACK_TIME_FACTOR),
        safe_cfg_bool(problem.get("use_measured_travel_law"), True)
        if use_measured_travel_law is None
        else bool(use_measured_travel_law),
        init_bf,
        b2_capable,
    )
    return args_t, rates_t, atk_t, pb_t, tr_t


def build_problem_data(
    problem: Mapping[str, object],
    attack_income: Mapping[str, float],
    *,
    slot_attack_income: Mapping[str, float] | None = None,
    fleet_command_center_level: int | None = None,
    spare_percent: Mapping[str, float] | None = None,
    reward_weeks: int = 26,
    weekly_discount: float = 0.90,
    transport_dispatch_delay_minutes: float = 30.0,
    model_transport_travel: bool = True,
    valuation_mode: str = "merchant",
    payback_window_hours: float = 0.0,
    starbase_prices: Vec4 | None = None,
    use_measured_travel_law: bool | None = None,
    horizon_cap_hours: float | None = None,
    has_end_date: bool = False,
    account_end_utc: str = "",
) -> SimProblemData:
    """Validate simulator arguments and extract all immutable step/planet tables from ``problem``."""
    planets, steps = list_of_mappings(problem.get("planets")), list_of_mappings(problem.get("steps"))
    kind = [str(s.get("kind") or "") for s in steps]
    step_planet = [coerce_int(s.get("planet"), -1) for s in steps]
    args_t, rates_t, atk_t, pb_t, tr_t = _prepare_rates_and_setup(
        problem,
        planets,
        steps,
        kind,
        step_planet,
        spare_percent=spare_percent,
        fleet_command_center_level=fleet_command_center_level,
        reward_weeks=reward_weeks,
        weekly_discount=weekly_discount,
        transport_dispatch_delay_minutes=transport_dispatch_delay_minutes,
        attack_income=attack_income,
        slot_attack_income=slot_attack_income,
        valuation_mode=valuation_mode,
        payback_window_hours=payback_window_hours,
        starbase_prices=starbase_prices,
        use_measured_travel_law=use_measured_travel_law,
        horizon_cap_hours=horizon_cap_hours,
    )
    return _assemble_sim_problem_data(
        problem,
        planets,
        steps,
        kind,
        step_planet,
        model_transport_travel=bool(model_transport_travel),
        has_end_date=bool(has_end_date),
        account_end_utc=str(account_end_utc or ""),
        args_t=args_t,
        rates_t=rates_t,
        atk_t=atk_t,
        pb_t=pb_t,
        tr_t=tr_t,
    )


def _assemble_sim_problem_data(
    problem: Mapping[str, object],
    planets: list[dict[str, object]],
    steps: list[dict[str, object]],
    kind: list[str],
    step_planet: list[int],
    *,
    model_transport_travel: bool,
    has_end_date: bool,
    account_end_utc: str,
    args_t: _ArgsT,
    rates_t: _RatesT,
    atk_t: tuple[Vec4, Vec4, Vec4],
    pb_t: _PbT,
    tr_t: _TrT,
) -> SimProblemData:
    planet_count = len(planets)
    costs, cost_floor, cost_spice_eq, base_hours = build_sim_cost_tables(steps)
    psa, psmax, psinit = extract_planet_slot_tables(problem, planet_count)
    return SimProblemData(
        problem=problem,
        planets=planets,
        steps=steps,
        spare_percent=args_t[0],
        keep=args_t[1],
        fleet_command_center_level=args_t[2],
        reward_weeks=args_t[3],
        weekly_discount=args_t[4],
        transport_dispatch_delay_minutes=args_t[5],
        dispatch_delay_hours=args_t[5] / 60.0,
        horizon_hours=rates_t[3],
        week_weights=rates_t[0],
        suffix_discounted_hours=rates_t[1],
        merchant_rates=rates_t[2],
        valuation_mode=pb_t[0],
        price_weights=pb_t[1],
        payback_window_hours=pb_t[2],
        speedup=coerce_finite_float(problem.get("speedup_factor"), 1.0),
        fixed_attack=atk_t[0],
        slot_attack=atk_t[1],
        attack=atk_t[2],
        lab_planet=coerce_int(problem.get("lab_planet"), -1),
        central_planet=coerce_int(problem.get("central_planet"), 0),
        planet_count=planet_count,
        research_queue=planet_count,
        queue_count=2 * planet_count + 1,
        temperature=[coerce_int(p.get("temperature_c"), 0) for p in planets],
        fields_max=[coerce_int(p.get("fields_max"), 0) for p in planets],
        model_transport_travel_requested=model_transport_travel,
        model_transport_travel=model_transport_travel and planet_count >= 2,
        initial_jobs=tr_t[0],
        initial_arrivals=tr_t[1],
        initial_blast_furnace=tr_t[6],
        initial_b2_capable_planets=tr_t[7],
        empire_transport_ships=tr_t[2],
        fallback_distance_units=tr_t[3],
        fallback_time_factor=tr_t[4],
        use_measured_travel_law=tr_t[5],
        pig_build_value_enabled=safe_cfg_bool(problem.get("pig_build_value_enabled"), True),
        kind=kind,
        step_planet=step_planet,
        key=[str(s.get("key") or "") for s in steps],
        level_to=[coerce_int(s.get("level_to"), 0) for s in steps],
        cost=costs,
        cost_floor=cost_floor,
        cost_spice_eq=cost_spice_eq,
        base_hours=base_hours,
        research_no_speedup=_step_research_no_speedup(steps),
        queue=[coerce_int(s.get("queue"), -1) for s in steps],
        pay_planet=[coerce_int(s.get("pay_planet"), 0) for s in steps],
        requires=[reqs_from_object(s.get("requires")) for s in steps],
        warehouse_levels=[int4_from_object(s.get("warehouse_levels")) for s in steps],
        payback_econ_building=pb_t[3],
        is_economy_step=pb_t[4],
        is_payback_extra=pb_t[5],
        step_capacity_gain=pb_t[6],
        initial_non_econ_reserved_fields=pb_t[7],
        required_target_step_count=pb_t[8],
        chains=_index_step_chains(steps, kind, step_planet, planet_count, planet_count),
        planet_slot_attack=psa,
        planet_slot_max_b10=psmax,
        planet_slot_init_b10=psinit,
        accelerator_payback_enabled=safe_cfg_bool(problem.get("accelerator_payback_enabled"), False),
        step_shipyard_gain=tuple(vec4_from_object(s.get("shipyard_ledger_gain")) for s in steps),
        is_teleporter_prereq=tuple(bool(s.get("is_teleporter_prereq", False)) for s in steps),
        is_teleporter_exempt=tuple(is_teleporter_experiment_step(s) for s in steps),
        has_end_date=bool(has_end_date),
        account_end_utc=str(account_end_utc or ""),
        t0_price_weights=pb_t[1],
        late_game_horizon=is_late_game_horizon_hours(pb_t[2], valuation_mode=pb_t[0], has_end_date=bool(has_end_date)),
    )


def _step_research_no_speedup(steps: Sequence[Mapping[str, object]]) -> list[bool]:
    return [
        str(s.get("kind")) == "research"
        and (coerce_finite_float(s.get("base_hours"), 0.0) * 3600.0) > game_data.RESEARCH_SPEEDUP_MAX_BASE_SECONDS
        for s in steps
    ]


def compute_final_metrics(data: SimProblemData, prod: ProductionModel) -> FinalMetrics:
    """Precompute target-state steady-state outputs, divisors, in-horizon needs, and reward ceiling."""
    final_research = int_mapping(data.problem.get("research_target"))
    r1, r2 = final_research.get("r1", 0), final_research.get("r2", 0)
    final_levels = [int_mapping(p.get("target_levels")) for p in data.planets]
    final_solar = [
        coerce_int(p.get("solar_cells"), 0)
        + coerce_int(p.get("queued_solar_cells"), 0)
        + coerce_int(mapping_or_empty(p.get("missing_ships")).get("s9"), 0)
        for p in data.planets
    ]
    final_b_div = [
        float(building_time_divisor(lvls.get("b7", 0), lvls.get("b17", 0), data.speedup)) for lvls in final_levels
    ]
    final_s_div = [
        float(shipyard_time_divisor(lvls.get("b9", 0), lvls.get("b17", 0), data.speedup)) for lvls in final_levels
    ]
    lab_b8 = final_levels[data.lab_planet].get("b8", 0) if data.lab_planet >= 0 else 0
    final_r_div = 1.0 / game_data.research_seconds(1.0, lab_b8, data.speedup)
    final_r_no_spd_div = 1.0 / game_data.research_seconds(1.0, lab_b8, 1.0)
    final_output = [
        planet_hourly_output(prod.planet_totals(planet, lvls, final_solar[planet], r1, r2))
        for planet, lvls in enumerate(final_levels)
    ]
    all_founded = [True] * data.planet_count
    final_fleet_slots = prod.fleet_slots_of(final_levels, all_founded)
    final_supply = prod.supply_of(final_output, all_founded, final_levels, final_fleet_slots)
    final_out_total: Vec4 = (
        sum(out[1] for out in final_output),
        sum(out[2] for out in final_output),
        sum(out[3] for out in final_output),
        sum(out[4] for out in final_output),
    )
    ke, fo = data.keep, final_out_total
    final_net_out: Vec4 = (ke[0] * fo[0], ke[1] * fo[1], ke[2] * fo[2], ke[3] * fo[3])
    in_horizon = [False] * len(data.steps)
    h_need = [0.0, 0.0, 0.0, 0.0]
    for step in range(len(data.steps)):
        planet, skind = data.step_planet[step], data.kind[step]
        if skind == "research":
            step_hours = game_data.research_seconds(data.base_hours[step] * 3600.0, lab_b8, data.speedup) / 3600.0
        else:
            divisor = 1.0 if skind == "colonize" else final_s_div[planet] if skind == "ships" else final_b_div[planet]
            step_hours = data.base_hours[step] / divisor
        if step_hours <= data.horizon_hours:
            in_horizon[step] = True
            c = data.cost[step]
            for pos in range(4):
                h_need[pos] += c[pos]
    ceiling_hr = prod.reward_ceiling_per_hour(final_levels)
    return FinalMetrics(
        final_levels=final_levels,
        final_solar=final_solar,
        final_building_divisor=final_b_div,
        final_shipyard_divisor=final_s_div,
        final_research_divisor=final_r_div,
        final_research_no_speedup_divisor=final_r_no_spd_div,
        final_output=final_output,
        final_fleet_slots=final_fleet_slots,
        final_supply=final_supply,
        final_output_total=final_out_total,
        final_net_output_total=final_net_out,
        in_horizon=in_horizon,
        horizon_need_init=(h_need[0], h_need[1], h_need[2], h_need[3]),
        reward_ceiling_spice_eq_per_hour=ceiling_hr,
        reward_upper_bound=ceiling_hr * data.suffix_discounted_hours[0],
    )
