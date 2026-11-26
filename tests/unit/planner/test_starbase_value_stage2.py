"""Real-dataclass Stage 2 tests for Starbase resource value wiring across AI-Planner, Solar, Recycle, Commander, Dashboard, and Scoreboard (#595, #628, #633)."""

from __future__ import annotations

from dataclasses import asdict
import datetime as dt
import json
from typing import cast

import pytest

from backend.combat.harvest_floor import (
    debris_known_resources,
    extract_recycle_cost_gate,
    weighted_debris_value,
)
from backend.core.action_priority import (
    action_weighted_cargo_value,
    ai_tick_rank_key,
    extract_action_rph,
)
from backend.core.catalog.solar_power import compare_solar_vs_fusion
from backend.core.config import StrategyConfig
from backend.core.galaxy_budget import resolve_recycle_galaxy_hit_price_res
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.core.page_cost import resolve_recycle_view_price_gate, view_price_res_for_hour
from backend.core.starbase_value import (
    NEUTRAL_WEIGHTS,
    STARBASE_RECIPE_COST,
    StarbaseValueWeights,
    starbase_value_weights,
)
from backend.planner._starbase_value_state import (
    compute_state_starbase_value,
    resolve_live_starbase_resource_weights,
)
from backend.planner.ai._starbase_payback_value import furnace_pause_metal_opportunity_cost
from backend.planner.ai.runner import run_ai_planner
from backend.planner.heuristics._furnace_decision import FurnaceDecision
from backend.planner.heuristics._furnace_starbase_pig import starbase_pig_cooldown_suppressed
from backend.planner.heuristics.assembly import plan_actions, plan_fleet_and_attack_actions
from backend.runtime.bridge._views_starbase_value import (
    annotate_hourly_prod_weighted,
    annotate_loot_recycle_summary_weighted,
    build_dashboard_starbase_value,
)
from backend.runtime.commander.executor import pick_next_ready_action
from scripts._mission_scoreboard_metrics import (
    BattleRow,
    TransportRow,
    build_utc_days,
    hub_logistics_for_day,
    parse_utc,
    raids_for_day,
    running_income_stats,
)
from scripts._plan_outcomes_metrics import Period
from scripts.mission_scoreboard import format_scoreboard

BASE_TS: float = 1_795_640_000.0
YEAR_S: float = 365.0 * 86_400.0


def _make_planet(
    pid: int,
    coords: str,
    *,
    name: str = "Colony",
    temp: int = 20,
    b1: int = 26,
    b2: int = 25,
    b3: int = 26,
    b4: int = 20,
    b5: int = 27,
    b7: int = 12,
    b8: int = 1,
    b9: int = 13,
    b10: int = 11,
    b11: int = 10,
    b12: int = 10,
    b13: int = 10,
    b14: int = 9,
    b17: int = 2,
    resources: Resources | None = None,
    ships: dict[str, int] | None = None,
    energy: EnergyBalance | None = None,
) -> PlanetState:
    bldgs = {
        "b1": b1,
        "b2": b2,
        "b3": b3,
        "b4": b4,
        "b5": b5,
        "b7": b7,
        "b8": b8,
        "b9": b9,
        "b10": b10,
        "b11": b11,
        "b12": b12,
        "b13": b13,
        "b14": b14,
        "b17": b17,
    }
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        planet_type="normal",
        temperature=temp,
        fields_used=sum(v for v in bldgs.values() if v > 0),
        fields_max=320,
        energy=energy or EnergyBalance(produced=15_000, used=12_000),
        resources=resources or Resources(500_000, 1_000_000, 1_000_000, 500_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        buildings={k: v for k, v in bldgs.items() if v > 0},
        ships=dict(ships or {}),
    )


def _unlocked_state(
    *planets: PlanetState, ts: float = BASE_TS, raid_targets: tuple[dict[str, object], ...] = ()
) -> GameState:
    return GameState(
        timestamp=ts,
        universe_id=31,
        user_id=7,
        nickname="SBStage2",
        active_planet_id=planets[0].planet_id,
        speedup_factor=20.0,
        researches={
            "r1": 14,
            "r2": 10,
            "r3": 14,
            "r4": 12,
            "r5": 12,
            "r6": 12,
            "r7": 12,
            "r8": 12,
            "r9": 12,
            "r10": 10,
            "r11": 10,
            "r12": 10,
            "r13": 12,
            "r15": 2,
        },
        planets=tuple(planets),
        raid_targets=raid_targets,
    )


def _target_config_for(state: GameState, target_overrides: dict[int, dict[str, int]]) -> dict[str, object]:
    planets_cfg: list[dict[str, object]] = []
    for idx, p in enumerate(state.planets):
        bld = dict(p.buildings)
        bld.update(target_overrides.get(p.planet_id, {}))
        planets_cfg.append(
            {
                "slot": idx + 1,
                "slot_index": idx,
                "planet_id": p.planet_id,
                "name": p.name,
                "coords": p.coords,
                "temperature_c": p.temperature,
                "fields_max": p.fields_max,
                "is_central_planet": idx == 0,
                "pays_for_research": idx == 0,
                "buildings": bld,
            }
        )
    return {
        "schema_version": 1,
        "speedup_factor": state.speedup_factor,
        "research": dict(state.researches),
        "planets": planets_cfg,
    }


def test_cap_saturation_drops_k_and_s_floors_and_snaps_hysteresis_to_zero() -> None:
    """#633: K/S weights drop floor to 0.0 and snap immediately through hysteresis when empire stock covers remaining cap."""
    # Cap = 10 SB -> needs 20M K, 5M S. Give 22M K (saturated) and 2M S (not saturated).
    res_k_only = starbase_value_weights(
        enabled=True,
        starbase_unlocked=True,
        has_hub=True,
        hub_stock={"pig_iron": 0.0, "metal": 3_000_000.0, "kryptonite": 22_000_000.0, "spice": 2_000_000.0},
        hub_inflow_per_hour={"pig_iron": 0.0, "metal": 1_000_000.0, "kryptonite": 2_000_000.0, "spice": 500_000.0},
        empire_gross_pig_per_hour=4_000_000.0,
        empire_furnace_pig_cap_per_hour=2_000_000.0,
        empire_stock={"pig_iron": 0.0, "metal": 3_000_000.0, "kryptonite": 22_000_000.0, "spice": 2_000_000.0},
        remaining_starbase_cap=10,
        prev_weights=StarbaseValueWeights(0.0, 1.0, 0.25, 0.10),
    )
    assert res_k_only.active is True
    assert res_k_only.meta["kryptonite_cap_saturated"] is True
    assert res_k_only.meta["spice_cap_saturated"] is False
    assert res_k_only.weights.kryptonite == 0.0
    assert res_k_only.weights.spice >= 0.02

    # Both K and S saturated -> both drop to exact 0.0 immediately even with high previous hysteresis weights.
    res_both = starbase_value_weights(
        enabled=True,
        starbase_unlocked=True,
        has_hub=True,
        hub_stock={"pig_iron": 0.0, "metal": 3_000_000.0, "kryptonite": 25_000_000.0, "spice": 8_000_000.0},
        hub_inflow_per_hour={"pig_iron": 0.0, "metal": 1_000_000.0, "kryptonite": 2_000_000.0, "spice": 500_000.0},
        empire_gross_pig_per_hour=4_000_000.0,
        empire_furnace_pig_cap_per_hour=2_000_000.0,
        empire_stock={"pig_iron": 0.0, "metal": 3_000_000.0, "kryptonite": 25_000_000.0, "spice": 8_000_000.0},
        remaining_starbase_cap=10,
        prev_weights=StarbaseValueWeights(0.0, 1.0, 0.50, 0.40),
    )
    assert res_both.weights.kryptonite == 0.0
    assert res_both.weights.spice == 0.0
    assert res_both.weights.metal == 1.0

    # Real GameState guard: if no normal planet has b9 >= min_wf, cap is NOT auto-computed (remains None).
    no_wf_hub = _make_planet(
        101,
        "02:380:12",
        name="Hub",
        b8=12,
        b9=10,
        resources=Resources(1_000_000, 3_000_000, 30_000_000, 15_000_000),
    )
    st_no_wf = _unlocked_state(no_wf_hub)
    end_2h = dt.datetime.fromtimestamp(BASE_TS + 2.0 * 3600.0, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    res_no_wf = compute_state_starbase_value(
        st_no_wf,
        StrategyConfig(max_planets=1, account_end_utc=end_2h, starbase_min_weapons_factory_level=13),
        now_ts=BASE_TS,
    )
    assert res_no_wf.meta["remaining_starbase_cap"] is None
    assert res_no_wf.weights.kryptonite >= 0.05


def test_furnace_pause_metal_opportunity_cost_and_ai_planner_drops_pig_hungry_fusion() -> None:
    """#628(a): furnace-pause Metal cost matches formula (2.14M M on #PP) and drops Pig-hungry b5 L29 before end date."""
    # Exact #PP math: bf_pig_hr=413.4k, gross_pig_hr=710.9k, shortfall=7.355M Pig -> 2.138M Metal.
    pp_pause_m = furnace_pause_metal_opportunity_cost(
        shortfall_pig=8_211_917.0 - 856_556.0,
        bf_pig_hr=413_400.0,
        gross_pig_hr=710_900.0,
        w_metal=1.0,
        w_pig=0.0,
    )
    assert pp_pause_m == pytest.approx(2_138_631.48, rel=1e-3)
    assert furnace_pause_metal_opportunity_cost(shortfall_pig=0.0, bf_pig_hr=413_400.0, gross_pig_hr=710_900.0) == 0.0
    assert furnace_pause_metal_opportunity_cost(shortfall_pig=5_000_000.0, bf_pig_hr=0.0, gross_pig_hr=710_900.0) == 0.0

    # Real 2-planet unlocked state with #PP-like hub: b5 L29 + b2 L27 payback (~3.0d) drops under a 2.0d end-date!
    pp = _make_planet(
        12476,
        "02:380:12",
        name="#PP",
        temp=31,
        b1=27,
        b2=26,
        b3=27,
        b4=21,
        b5=28,
        b8=12,
        b9=13,
        b10=14,
        resources=Resources(856_556, 4_000_000, 18_000_000, 15_000_000),
    )
    col = _make_planet(
        12472,
        "02:380:08",
        name="#TA",
        temp=15,
        b1=27,
        b2=25,
        b3=26,
        b4=20,
        b5=28,
        b9=13,
        resources=Resources(2_000_000, 2_000_000, 12_000_000, 10_000_000),
    )
    state = _unlocked_state(pp, col)
    co = _target_config_for(state, {12476: {"b5": 29, "b2": 27}, 12472: {"b2": 26}})

    # Long horizon (no end date): #PP builds b5 L29 + b2 L27 with leaf Starbase weights active.
    cfg_long = StrategyConfig(max_planets=2, starbase_value_enabled=True, solar_cells_mode="off")
    res_long = run_ai_planner(
        state,
        co,
        params={
            "valuation_mode": "starbase",
            "solar_cells_mode": "off",
            "starbase_value_enabled": True,
            "ga_generations": 0,
        },
        starbase_config=cfg_long,
    )
    summ_long = cast(dict[str, object], res_long["summary"])
    sb_val_meta = cast(dict[str, object], summ_long["starbase_value"])
    assert sb_val_meta["active"] is True
    assert cast(dict[str, float], sb_val_meta["weights"])["metal"] == pytest.approx(1.0)
    long_pp = [
        (s["entity_key"], s["target_level"])
        for s in cast(list[dict[str, object]], res_long["steps"])
        if s["planet_id"] == 12476
    ]
    assert ("b5", 29) in long_pp

    # Short 48h end-date: furnace-pause Metal cost (~2.14M M) pushes #PP b5 L29 past 2.0d -> b5 L29 DROPS!
    end_48h = dt.datetime.fromtimestamp(BASE_TS + 48.0 * 3600.0, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    cfg_short = StrategyConfig(
        max_planets=2, starbase_value_enabled=True, solar_cells_mode="off", account_end_utc=end_48h
    )
    res_short = run_ai_planner(
        state,
        co,
        params={
            "valuation_mode": "starbase",
            "solar_cells_mode": "off",
            "account_end_utc": end_48h,
            "starbase_value_enabled": True,
            "ga_generations": 0,
        },
        starbase_config=cfg_short,
    )
    short_pp = [
        (s["entity_key"], s["target_level"])
        for s in cast(list[dict[str, object]], res_short["steps"])
        if s["planet_id"] == 12476
    ]
    assert ("b5", 29) not in short_pp


def test_solar_cells_trial_sizes_first_batch_to_live_deficit_and_beats_fusion() -> None:
    """#628(b): #GG trial planet builds b9 L1 + exact live-deficit first s9 batch instead of b5 L28."""
    hub = _make_planet(
        12476,
        "02:380:12",
        name="#PP",
        temp=31,
        b8=12,
        b9=13,
        resources=Resources(2_000_000, 6_000_000, 20_000_000, 25_000_000),
    )
    gg = _make_planet(
        12487,
        "02:381:07",
        name="#GG",
        temp=1,
        b1=26,
        b2=25,
        b3=28,
        b4=21,
        b5=27,
        b7=12,
        b8=1,
        b9=0,
        b17=2,
        resources=Resources(444_522, 500_000, 500_000, 500_000),
        energy=EnergyBalance(produced=13_164, used=13_407),
    )
    state = _unlocked_state(hub, gg)
    co = _target_config_for(state, {12487: {"b5": 29, "b2": 26}})
    end_5d = dt.datetime.fromtimestamp(BASE_TS + 123.0 * 3600.0, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    cfg = StrategyConfig(
        max_planets=2,
        starbase_value_enabled=True,
        solar_cells_mode="trial",
        solar_cells_trial_planet_id=12487,
        account_end_utc=end_5d,
    )
    res = run_ai_planner(
        state,
        co,
        params={
            "valuation_mode": "starbase",
            "solar_cells_mode": "trial",
            "solar_cells_trial_planet_id": 12487,
            "account_end_utc": end_5d,
            "starbase_value_enabled": True,
            "ga_generations": 0,
        },
        starbase_config=cfg,
    )
    gg_steps = [s for s in cast(list[dict[str, object]], res["steps"]) if s["planet_id"] == 12487]
    gg_keys = [(s["entity_key"], s["target_level"]) for s in gg_steps]
    assert ("b9", 1) in gg_keys
    assert ("b5", 28) not in gg_keys
    s9_batches = [int(s["target_level"]) for s in gg_steps if s["entity_key"] == "s9"]
    assert s9_batches and s9_batches[0] == 64  # exact live full-power deficit 2122.6 E / 33.275 E/cell = 63.79 -> 64

    # Direct compare_solar_vs_fusion with weighted M-eq + furnace pause cost vs default Merchant Spice-eq.
    w_live = {"pig_iron": 0.0, "metal": 1.0, "kryptonite": 0.05, "spice": 0.02}
    cmp_weighted = compare_solar_vs_fusion(
        1,
        28,
        10,
        include_weapons_factory_unlock=True,
        resource_weights=w_live,
        fusion_extra_cost=1_449_809.0,
    )
    assert cmp_weighted.solar_wins is True
    assert cmp_weighted.fusion_cost_spice_eq > 1_500_000.0
    assert cmp_weighted.solar_cost_for_fusion < 200_000.0


def test_fresh_account_pre_unlock_neutral_weights_and_byte_identical_plans() -> None:
    """#595(c): fresh account stays neutral 1:1:1:1 and produces byte-identical heuristic & AI plans."""
    starter = _make_planet(
        501,
        "01:100:05",
        name="Home",
        temp=25,
        b1=6,
        b2=4,
        b3=5,
        b4=3,
        b5=7,
        b7=2,
        b8=3,
        b9=2,
        b10=1,
        b11=2,
        b12=2,
        b13=2,
        b14=2,
        b17=0,
        resources=Resources(25_000, 15_000, 10_000, 5_000),
        energy=EnergyBalance(produced=250, used=180),
    )
    fresh = GameState(
        timestamp=BASE_TS,
        universe_id=31,
        user_id=99,
        nickname="FreshPlayer",
        active_planet_id=501,
        speedup_factor=20.0,
        researches={"r1": 2, "r2": 2, "r3": 2},
        planets=(starter,),
    )
    cfg_on = StrategyConfig(starbase_value_enabled=True)
    cfg_off = StrategyConfig(starbase_value_enabled=False)

    sv_on = compute_state_starbase_value(fresh, cfg_on, now_ts=BASE_TS)
    assert sv_on.active is False
    assert sv_on.weights == NEUTRAL_WEIGHTS
    assert resolve_live_starbase_resource_weights(fresh, cfg_on, now_ts=BASE_TS) is None

    act_on = [asdict(a) for a in plan_actions(fresh, config=cfg_on, now_ts=BASE_TS)]
    act_off = [asdict(a) for a in plan_actions(fresh, config=cfg_off, now_ts=BASE_TS)]
    assert json.dumps(act_on, sort_keys=True) == json.dumps(act_off, sort_keys=True)

    co = _target_config_for(fresh, {501: {"b1": 8, "b2": 6, "b3": 7}})
    ai_on = run_ai_planner(
        fresh,
        co,
        params={"valuation_mode": "starbase", "starbase_value_enabled": True, "ga_generations": 0},
        starbase_config=cfg_on,
    )
    ai_off = run_ai_planner(
        fresh,
        co,
        params={"valuation_mode": "starbase", "starbase_value_enabled": False, "ga_generations": 0},
        starbase_config=cfg_off,
    )
    assert json.dumps(ai_on["steps"], sort_keys=True) == json.dumps(ai_off["steps"], sort_keys=True)


def test_weighted_recycle_valuation_and_view_price_scaling_rejects_k_only_debris() -> None:
    """#595: weighted debris valuation + view_price scaling drop K-only probe debris and keep Metal debris."""
    w_live = {"pig_iron": 0.0, "metal": 1.0, "kryptonite": 0.05, "spice": 0.02}
    w_ksat = {"pig_iron": 0.0, "metal": 1.0, "kryptonite": 0.0, "spice": 0.0}

    vp_raw = view_price_res_for_hour(None, hour_utc=12, cfg=StrategyConfig())
    vp_w = view_price_res_for_hour(None, hour_utc=12, cfg=StrategyConfig(), resource_weights=w_live)
    assert vp_raw == 4_000
    assert vp_w == int(round(4_000 * (1.07 / 4.0)))
    assert (
        resolve_recycle_view_price_gate(None, StrategyConfig(), now_ts=BASE_TS, resource_weights=w_live)[1]
        < resolve_recycle_view_price_gate(None, StrategyConfig(), now_ts=BASE_TS)[1]
    )
    assert (
        resolve_recycle_galaxy_hit_price_res(StrategyConfig(), now_ts=BASE_TS, resource_weights=w_live)[1]
        < resolve_recycle_galaxy_hit_price_res(StrategyConfig(), now_ts=BASE_TS)[1]
    )

    k_only_res = debris_known_resources({"debris_kryptonite": 18_000})
    m_only_res = debris_known_resources({"debris_metal": 18_000})
    assert weighted_debris_value(
        known_debris=18_000, exp_rubble=18_000, debris_res=k_only_res, resource_weights=w_live
    ) == pytest.approx(900.0)
    assert weighted_debris_value(
        known_debris=18_000, exp_rubble=18_000, debris_res=m_only_res, resource_weights=w_live
    ) == pytest.approx(18_000.0)

    hub = _make_planet(
        101,
        "02:380:12",
        name="Hub",
        b8=12,
        b9=13,
        ships={"s11": 20},
        resources=Resources(2_000_000, 4_000_000, 20_000_000, 20_000_000),
    )
    targets = (
        {
            "coords": "02:380:04",
            "has_debris": True,
            "debris_kryptonite": 18_000,
            "debris_metal": 0,
            "debris_total": 18_000,
        },
        {
            "coords": "02:380:05",
            "has_debris": True,
            "debris_kryptonite": 0,
            "debris_metal": 18_000,
            "debris_total": 18_000,
        },
    )
    st = _unlocked_state(hub, raid_targets=targets)
    cfg = StrategyConfig(max_planets=1, starbase_value_enabled=True)
    gate_w = extract_recycle_cost_gate(st, cfg, resource_weights=w_live)
    assert gate_w.rejects(known_debris=18_000, exp_rubble=18_000, debris_res=k_only_res) is True
    assert gate_w.rejects(known_debris=18_000, exp_rubble=18_000, debris_res=m_only_res) is False

    # Under K cap-saturation (w_K = 0.0), even 500k K-only debris is rejected!
    gate_ksat = extract_recycle_cost_gate(st, cfg, resource_weights=w_ksat)
    assert gate_ksat.rejects(known_debris=500_000, exp_rubble=500_000, debris_res=Resources(kryptonite=500_000)) is True
    assert gate_ksat.rejects(known_debris=18_000, exp_rubble=18_000, debris_res=m_only_res) is False

    # Full fleet planner emits ONLY the Metal debris recycle and drops the K-only probe debris!
    acts = plan_fleet_and_attack_actions(st, config=cfg, now_ts=BASE_TS)
    rec_targets = [a.target_name for a in acts if a.kind == "RECYCLE"]
    assert any("02:380:05" in t for t in rec_targets)
    assert not any("02:380:04" in t for t in rec_targets)


def test_commander_pick_order_breaks_ties_by_metal_equivalent_value() -> None:
    """#595: commander pick order ranks Metal-heavy Tier 1 TRANSPORT and higher M-eq/h RECYCLE first, preserving P0."""
    w_live = {"pig_iron": 0.0, "metal": 1.0, "kryptonite": 0.05, "spice": 0.02}

    tr_k = PlannedAction(
        priority="P1",
        kind="TRANSPORT",
        planet_id=101,
        planet_coords="02:380:12",
        target_name="Col [02:380:04]",
        cost=Resources(pig_iron=1_000_000, kryptonite=1_000_000),
        executable_now=True,
        reason="Hub loan: pig/kry",
    )
    tr_m = PlannedAction(
        priority="P1",
        kind="TRANSPORT",
        planet_id=101,
        planet_coords="02:380:12",
        target_name="Col [02:380:05]",
        cost=Resources(metal=800_000),
        executable_now=True,
        reason="Hub convoy: metal",
    )
    assert action_weighted_cargo_value(tr_m, w_live) > action_weighted_cargo_value(tr_k, w_live)
    assert ai_tick_rank_key(tr_m, set(), resource_weights=w_live) < ai_tick_rank_key(
        tr_k, set(), resource_weights=w_live
    )

    rec_k = PlannedAction(
        priority="P2",
        kind="RECYCLE",
        planet_id=101,
        planet_coords="02:380:12",
        target_name="[02:380:06]",
        executable_now=True,
        reason="Recycle debris (~40,000 res, 2,000 M-eq/h)",
    )
    rec_m = PlannedAction(
        priority="P2",
        kind="RECYCLE",
        planet_id=101,
        planet_coords="02:380:12",
        target_name="[02:380:07]",
        executable_now=True,
        reason="Recycle debris (~25,000 res, 25,000 M-eq/h)",
    )
    assert extract_action_rph(rec_m) == pytest.approx(25_000.0)
    assert extract_action_rph(rec_k) == pytest.approx(2_000.0)

    picked = pick_next_ready_action([rec_k, rec_m], set(), set(), is_ai_planner=True, resource_weights=w_live)
    assert picked is not None and picked.target_name == "[02:380:07]"

    # P0 escape strictly outranks everything regardless of resource weights.
    esc = PlannedAction(
        priority="P0",
        kind="ESCAPE_FLIGHT",
        planet_id=101,
        planet_coords="02:380:12",
        target_name="Safe [02:380:08]",
        executable_now=True,
        reason="Escape hostile attack",
    )
    picked_p0 = pick_next_ready_action([tr_m, rec_m, esc], set(), set(), is_ai_planner=True, resource_weights=w_live)
    assert picked_p0 is not None and picked_p0.kind == "ESCAPE_FLIGHT"


def test_scoreboard_weighted_meq_columns_and_dashboard_weighted_telemetry() -> None:
    """#595: scoreboard & dashboard report M-eq weighted columns alongside raw sums."""
    w_live = {"pig_iron": 0.0, "metal": 1.0, "kryptonite": 0.05, "spice": 0.02}
    day0 = parse_utc("2026-11-25T00:00:00Z")
    period = Period("2026-11-25", day0, day0 + 3600.0)

    series = [(day0 + 300.0 * i, 10, 4_000_000.0, 1_500_000.0, 2_000_000.0, 500_000.0) for i in range(13)]
    loot_11 = [
        (day0, 4_000_000.0, 200_000.0, 1_000_000.0, 1_000_000.0, 1_000_000.0, 1_000_000.0, 0.0, 0.0, 200_000.0, 0.0)
    ]
    inc = running_income_stats(series, loot_11, period, weights=w_live)
    assert inc["mines_per_running_hour"] == pytest.approx(8_000_000.0)
    assert inc["mines_weighted_meq_per_running_hour"] == pytest.approx(1_610_000.0)
    assert inc["fleet_per_running_hour"] == pytest.approx(4_200_000.0)
    assert inc["fleet_weighted_meq_per_running_hour"] == pytest.approx(1_080_000.0)
    assert inc["recycled_total"] == pytest.approx(200_000.0)
    assert inc["recycled_weighted_meq"] == pytest.approx(10_000.0)

    battles: list[BattleRow] = [(day0 + 600.0, "win", 1_000_000.0, 1_000_000.0, 1_000_000.0, 1_000_000.0, 0.0)]
    raids = raids_for_day([day0 + 500.0], battles, period, weights=w_live)
    assert raids["loot_total"] == 4_000_000
    assert raids["loot_weighted_meq"] == 1_070_000

    transports: list[TransportRow] = [
        (
            day0 + 1200.0,
            101,
            "02:380:12",
            102,
            "02:381:07",
            "convoy",
            {"pig_iron": 0.0, "metal": 1_000_000.0, "kryptonite": 1_000_000.0, "spice": 0.0},
            600.0,
        )
    ]
    hub_log = hub_logistics_for_day(transports, period, weights=w_live)
    assert hub_log["convoys_cargo_total"] == 2_000_000
    assert hub_log["convoys_cargo_weighted_meq"] == 1_050_000

    days = build_utc_days(day0, day0 + 3600.0)
    txt = format_scoreboard(
        {
            "since": day0,
            "until": day0 + 3600.0,
            "starbase_value_weights": {"active": True, "binding": "metal", "weights": w_live},
            "days": [
                {
                    "date": days[0].label,
                    "start": days[0].start,
                    "end": days[0].end,
                    "hours": 1.0,
                    "running_hours": 1.0,
                    "income_per_running_hour": {
                        "mines": inc["mines_per_running_hour"],
                        "mines_weighted_meq": inc["mines_weighted_meq_per_running_hour"],
                        "fleet": inc["fleet_per_running_hour"],
                        "fleet_weighted_meq": inc["fleet_weighted_meq_per_running_hour"],
                        "total": inc["total_per_running_hour"],
                        "total_weighted_meq": inc["total_weighted_meq_per_running_hour"],
                        "recycled_total": inc["recycled_total"],
                        "recycled_weighted_meq": inc["recycled_weighted_meq"],
                    },
                    "raids": raids,
                    "hub_logistics": hub_log,
                }
            ],
        }
    )
    assert "starbase value weights" in txt
    assert "M-eq" in txt

    # Dashboard view helpers on real unlocked GameState.
    hub = _make_planet(
        101, "02:380:12", name="Hub", b8=12, b9=13, resources=Resources(2_000_000, 3_000_000, 20_000_000, 20_000_000)
    )
    st = _unlocked_state(hub)
    sv_view = build_dashboard_starbase_value(
        st, StrategyConfig(max_planets=1, starbase_value_enabled=True), now_ts=BASE_TS
    )
    assert sv_view["active"] is True
    prod_out = annotate_hourly_prod_weighted(
        {
            "pig_iron_per_hour": 4_000_000.0,
            "metal_per_hour": 1_500_000.0,
            "kryptonite_per_hour": 2_000_000.0,
            "spice_per_hour": 500_000.0,
        },
        sv_view,
    )
    assert float(cast(float, prod_out["weighted_meq_per_hour"])) > 1_500_000.0
    lr_out = annotate_loot_recycle_summary_weighted(
        {
            "total_stolen": 4_000_000.0,
            "total_recycled": 200_000.0,
            "stolen_pig_iron": 1_000_000.0,
            "stolen_metal": 1_000_000.0,
            "stolen_kryptonite": 1_000_000.0,
            "stolen_spice": 1_000_000.0,
            "recycled_kryptonite": 200_000.0,
        },
        sv_view,
    )
    assert lr_out["total_stolen_weighted_meq"] == pytest.approx(1_070_000.0)
    assert lr_out["total_recycled_weighted_meq"] == pytest.approx(10_000.0)
    assert lr_out["grand_total_weighted_meq"] == pytest.approx(1_080_000.0)


@pytest.mark.parametrize("shift_s", [-YEAR_S, 0.0, YEAR_S])
def test_stage2_clock_invariance_plus_minus_365_days(shift_s: float) -> None:
    """All Stage 2 gates and weights depend only on relative timestamps (`±365d` invariant)."""
    ts = BASE_TS + shift_s
    end_48h = dt.datetime.fromtimestamp(ts + 48.0 * 3600.0, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    hub = _make_planet(
        101, "02:380:12", name="Hub", b8=12, b9=13, resources=Resources(2_000_000, 3_000_000, 30_000_000, 15_000_000)
    )
    st = _unlocked_state(hub, ts=ts)
    cfg = StrategyConfig(max_planets=1, starbase_value_enabled=True, account_end_utc=end_48h)

    sv = compute_state_starbase_value(st, cfg, now_ts=ts)
    assert sv.active is True
    assert sv.window_hours == pytest.approx(48.0, abs=0.05)
    assert sv.weights.metal == pytest.approx(1.0)
    assert sv.weights.pig_iron == pytest.approx(0.0)
    assert resolve_live_starbase_resource_weights(st, cfg, now_ts=ts) == sv.weights.as_mapping()

    gate = extract_recycle_cost_gate(st, cfg, resource_weights=sv.weights.as_mapping())
    assert gate.hit_price_res == pytest.approx(
        resolve_recycle_galaxy_hit_price_res(cfg, now_ts=ts, resource_weights=sv.weights.as_mapping())[1]
    )
    assert STARBASE_RECIPE_COST["metal"] == 3_000_000


def test_saturated_pig_furnace_off_to_on_uses_base_60m_while_on_to_off_keeps_8h_widening() -> None:
    """#651: when Pig is saturated (`w_pig == 0`), OFF->ON is never held past base 60m; ON->OFF keeps 8h widening."""
    act_on = PlannedAction(
        priority="P1",
        kind="THROTTLE_BUILDING",
        planet_id=12454,
        planet_coords="02:379:06",
        target_id=2,
        target_name="Blast furnace",
        target_level=100,
        executable_now=True,
        reason="Resume furnace",
    )
    act_off = PlannedAction(
        priority="P1",
        kind="THROTTLE_BUILDING",
        planet_id=12454,
        planet_coords="02:379:06",
        target_id=2,
        target_name="Blast furnace",
        target_level=0,
        executable_now=True,
        reason="Pause furnace",
    )
    last_2h_ago = {12454: BASE_TS - 2.0 * 3600.0}
    toggles_high = {12454: 33}

    # OFF -> ON at 2h elapsed (>60m base cooldown) is NOT suppressed even with 33 toggles in 24h!
    assert (
        starbase_pig_cooldown_suppressed(
            12454,
            FurnaceDecision(action=act_on),
            starbase_value_saturated=True,
            ref_now=BASE_TS,
            cooldown_map=last_2h_ago,
            events_map=None,
            toggles_24h_map=toggles_high,
            was_overflow_paused=False,
        )
        is False
    )
    # ON -> OFF at 2h elapsed (<8h widened OFF cooldown) IS still suppressed!
    assert (
        starbase_pig_cooldown_suppressed(
            12454,
            FurnaceDecision(action=act_off),
            starbase_value_saturated=True,
            ref_now=BASE_TS,
            cooldown_map=last_2h_ago,
            events_map=None,
            toggles_24h_map=toggles_high,
            was_overflow_paused=False,
        )
        is True
    )
