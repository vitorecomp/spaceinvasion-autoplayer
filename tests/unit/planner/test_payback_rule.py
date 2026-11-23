"""Unit and integration tests for Starbase bottleneck pricing and 14-day payback gating."""

from __future__ import annotations

import time

from backend.core import catalog as game_data
from backend.core.model import (
    BuildingOffer,
    EnergyBalance,
    GameState,
    PlanetState,
    ResearchOffer,
    Resources,
    UnitOffer,
)
from backend.planner import ai as ap


def _planet(
    pid: int,
    coords: str,
    name: str,
    *,
    temperature: int = 20,
    fields_max: int = 300,
    buildings: dict[str, int] | None = None,
    resources: Resources | None = None,
    storage: Resources | None = None,
    energy: EnergyBalance | None = None,
    ships: dict[str, int] | None = None,
    ship_offers: tuple[UnitOffer, ...] = (),
    building_offers: tuple[BuildingOffer, ...] = (),
) -> PlanetState:
    bmap = dict(
        buildings
        or {
            "b1": 18,
            "b2": 10,
            "b3": 16,
            "b4": 14,
            "b5": 16,
            "b7": 6,
            "b8": 0,
            "b9": 1,
            "b11": 10,
            "b12": 10,
            "b13": 10,
            "b14": 10,
        }
    )
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        planet_type="normal",
        temperature=temperature,
        fields_used=sum(bmap.values()),
        fields_max=fields_max,
        resources=resources or Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        storage=storage or Resources(200_000_000, 200_000_000, 200_000_000, 200_000_000),
        energy=energy or EnergyBalance(produced=4000, used=4000),
        buildings=bmap,
        ships=dict(ships or {}),
        ship_offers=ship_offers,
        building_offers=building_offers,
    )


def _state(
    planets: tuple[PlanetState, ...],
    *,
    active_planet_id: int | None = None,
    researches: dict[str, int] | None = None,
    speedup_factor: float = 20.0,
    timestamp: float = 1_700_000_000.0,
    research_offers: tuple[ResearchOffer, ...] = (),
) -> GameState:
    return GameState(
        universe_id=1,
        user_id=100,
        nickname="Tester",
        timestamp=timestamp,
        planets=planets,
        active_planet_id=active_planet_id if active_planet_id is not None else planets[0].planet_id,
        researches=dict(researches or {"r1": 12, "r2": 10, "r4": 8}),
        speedup_factor=speedup_factor,
        research_offers=research_offers,
    )


def _target_cfg(
    state: GameState,
    *,
    specialization: str = "Miner",
    manual_pinned_pids: set[int] | None = None,
    extra_planet_targets: dict[int, dict[str, int]] | None = None,
    research_overrides: dict[str, int] | None = None,
    extra_placeholders: tuple[dict[str, object], ...] = (),
) -> dict[str, object]:
    manual = manual_pinned_pids or set()
    extras = extra_planet_targets or {}
    res = {f"r{i}": int(state.researches.get(f"r{i}", 0)) for i in range(1, 16)}
    if research_overrides:
        res.update(research_overrides)
    planets_list: list[dict[str, object]] = []
    for slot, p in enumerate(state.planets, start=1):
        tgts = dict(p.buildings)
        tgts.update(extras.get(p.planet_id, {}))
        entry: dict[str, object] = {
            "slot": slot,
            "slot_index": slot,
            "planet_id": p.planet_id,
            "coords": p.coords,
            "name": p.name,
            "is_placeholder": False,
            "planet_status": "colonized",
            "is_central_planet": slot == 1,
            "pays_for_research": p.building_level(8) > 0,
            "temperature": p.temperature,
            "temperature_c": p.temperature,
            "fields_max": p.fields_max,
            "specialization": specialization,
            "manual_pinned": p.planet_id in manual,
            "buildings": [{"key": k, "target_level": v} for k, v in tgts.items()],
        }
        planets_list.append(entry)
    planets_list.extend(extra_placeholders)
    return {
        "schema_version": 1,
        "generated_at": "2026-11-23T01:00:00+00:00",
        "meta_parameters": {"min_fleet_per_planet": {"s2": 10, "s10": 10, "s11": 10}},
        "inputs": {"universe_speedup_factor": state.speedup_factor},
        "planned_research_levels": res,
        "summary": {"target_ship": "Imperial starbase", "ships_per_month": 10.0},
        "planets": planets_list,
    }


def _starbase_params(**overrides: object) -> dict[str, object]:
    params: dict[str, object] = {
        "planner_valuation": "starbase",
        "payback_window_days": 14.0,
        "horizon_weeks": 26,
        "weekly_discount": 0.90,
        "ga_generations": 0,
        "ga_population_size": 0,
        "pad_generic_colonies": False,
    }
    params.update(overrides)
    return params


def test_starbase_price_vector_headroom_exhaustion_and_blend() -> None:
    assert ap.STARBASE_RECIPE == (0.0, 3_000_000.0, 2_000_000.0, 500_000.0)

    # Positive Pig headroom: mined + spare/24 < 2 * b2_cap -> w_0 > 0
    w_pos, meta_pos = ap.compute_starbase_price_vector(
        mined_pig_per_hour=50_000.0,
        b2_metal_cap_per_hour=100_000.0,
        kryptonite_per_hour=100_000.0,
        spice_per_hour=25_000.0,
        spare_pig_stock=0.0,
    )
    assert w_pos[0] > 0.0 and max(w_pos) == 1.0
    assert float(meta_pos["potential_starbases_per_day"]) > 0.0

    # Exhausted Pig headroom: mined_pig + spare/24 >= 2 * b2_cap -> w_0 == 0 even after 50% blend
    prev = (0.4, 1.0, 0.3, 0.8)
    w_zero, meta_zero = ap.compute_starbase_price_vector(
        mined_pig_per_hour=220_000.0,
        b2_metal_cap_per_hour=100_000.0,
        kryptonite_per_hour=100_000.0,
        spice_per_hour=25_000.0,
        spare_pig_stock=2_400_000.0,
        prev_prices=prev,
    )
    assert w_zero[0] == 0.0 and float(meta_zero["pig_headroom"]) == 0.0

    # 50% blend keeps Pig nonzero when current headroom > 0 and renormalizes max(w) == 1.0
    w_blend, _ = ap.compute_starbase_price_vector(
        mined_pig_per_hour=10_000.0,
        b2_metal_cap_per_hour=80_000.0,
        kryptonite_per_hour=400_000.0,
        spice_per_hour=200_000.0,
        prev_prices=prev,
    )
    assert w_blend[0] > 0.0 and abs(max(w_blend) - 1.0) < 1e-9


def test_attack_telemetry_won_loot_24h_feeds_starbase_prices() -> None:
    now = 1_700_000_000.0
    p1 = _planet(1, "01:010:01", "Hub", buildings={"b1": 24, "b2": 18, "b3": 20, "b4": 18, "b5": 20, "b8": 8})
    st = _state((p1,), timestamp=now)

    empty_tel = ap.compute_attack_telemetry([], [], state=st, now_ts=now)
    assert empty_tel["won_loot_24h_per_hour"] == {
        "pig_iron": 0.0,
        "metal": 0.0,
        "kryptonite": 0.0,
        "spice": 0.0,
    }

    msgs = [
        # Recent win inside 24h window -> included
        {
            "ts": now - 3600.0,
            "target_coords": "01:010:02",
            "outcome": "win",
            "pig_iron": 240_000.0,
            "metal": 480_000.0,
            "kryptonite": 120_000.0,
            "spice": 24_000.0,
            "loot_spice_eq": 1.0,
        },
        # Recent loss -> excluded
        {
            "ts": now - 1800.0,
            "target_coords": "01:010:03",
            "outcome": "loss",
            "pig_iron": 999_000.0,
            "metal": 999_000.0,
            "kryptonite": 0.0,
            "spice": 0.0,
            "loot_spice_eq": 1.0,
        },
        # Stale win (> 24h) -> excluded
        {
            "ts": now - 90_000.0,
            "target_coords": "01:010:04",
            "outcome": "win",
            "pig_iron": 9_600_000.0,
            "metal": 0.0,
            "kryptonite": 0.0,
            "spice": 0.0,
            "loot_spice_eq": 1.0,
        },
    ]
    tel = ap.compute_attack_telemetry([], msgs, state=st, now_ts=now)
    assert tel["won_loot_24h_per_hour"] == {
        "pig_iron": 10_000.0,
        "metal": 20_000.0,
        "kryptonite": 5_000.0,
        "spice": 1_000.0,
    }
    prob = ap.build_path_problem(st, _target_cfg(st), expand_economy_beyond_targets=True)
    _, meta_empty = ap.compute_problem_starbase_prices(prob, attack_telemetry=empty_tel)
    _, meta_raid = ap.compute_problem_starbase_prices(prob, attack_telemetry=tel)
    assert float(meta_raid["potential_starbases_per_day"]) > float(meta_empty["potential_starbases_per_day"])


def test_expand_candidates_covers_spec_locked_manual_pinned_warehouses_and_field_reservation() -> None:
    p1 = _planet(
        1,
        "01:010:01",
        "LabHub",
        fields_max=280,
        buildings={
            "b1": 24,
            "b2": 18,
            "b3": 22,
            "b4": 20,
            "b5": 24,
            "b8": 10,
            "b11": 10,
            "b12": 10,
            "b13": 10,
            "b14": 10,
        },
    )
    # Tight colony: only 2 free fields left, and 1 non-econ step (b7 5->6) must keep 1 field reserved
    base_tight = {"b1": 18, "b2": 12, "b3": 16, "b4": 14, "b5": 16, "b7": 5, "b11": 8, "b12": 8, "b13": 8, "b14": 8}
    p2 = _planet(2, "01:010:02", "PinnedTight", fields_max=sum(base_tight.values()) + 2, buildings=base_tight)
    st = _state((p1, p2), researches={"r1": 11, "r2": 10, "r4": 8})
    tcfg = _target_cfg(
        st,
        specialization="Fleeter",
        manual_pinned_pids={2},
        extra_planet_targets={2: {"b7": 6}},
    )
    prob = ap.build_path_problem(st, tcfg, expand_economy_beyond_targets=True)

    # r1/r2 expanded (+3)
    assert prob["research_target"]["r1"] == 14
    assert prob["research_target"]["r2"] == 13

    # Spec-locked fleeter & manual_pinned planet still get expanded b1..b5 (+8) targets and warehouse coverage
    p1_tgt = prob["planets"][0]["target_levels"]
    p2_tgt = prob["planets"][1]["target_levels"]
    assert p1_tgt["b1"] == 32 and p1_tgt["b2"] == 26
    assert p2_tgt["b1"] == 26 and p2_tgt["b5"] == 24
    # Warehouse self-cost check: b11 metal cost never exceeds b12 capacity
    b11_cost = game_data.building_cost(11, int(p1_tgt["b11"]))
    b12_cap = int(game_data.building_level_stats(12, int(p1_tgt["b12"])).get("storage_capacity") or 0)
    assert int(b11_cost["metal"]) <= b12_cap

    # Simulator obeys field reservation on tight manual_pinned planet (never consumes b7's last free field, never demolishes)
    sim = ap.EmpirePathSimulator(
        prob,
        {},
        valuation_mode="starbase",
        payback_window_hours=14.0 * 24.0,
        starbase_prices=(0.2, 1.0, 0.3, 0.4),
    )
    res = sim.run(ap.PathStrategy("balanced", rule="payback"))
    assert all(s["kind"] != "demolish" for s in sim.steps)
    p2_final = res["final_levels"][1]
    assert p2_final["b7"] == 6
    assert sum(int(v) for v in p2_final.values()) <= p2.fields_max


def test_payback_gate_blocks_100day_research_urgent_colonize_and_cheapest() -> None:
    # Research r1 L14 has base_time_s > 8_640_000 (100 days -> NO speedup -> ~474h)
    r1_l14 = game_data.RESEARCH_BY_ID["r1"]["levels"][14]
    r1_base_s = float(r1_l14["base_time_s"])
    assert r1_base_s > float(game_data.RESEARCH_SPEEDUP_MAX_BASE_SECONDS)
    r1_time_h = game_data.research_seconds(r1_base_s, 10, 20.0) / 3600.0
    assert r1_time_h > 400.0
    pb_r1 = ap.evaluate_payback_hours(
        duration_hours=r1_time_h,
        price=1_000_000.0,
        added=500.0,
    )
    assert pb_r1 is not None and pb_r1 > 14.0 * 24.0

    # Strategy comparisons omit "cheapest step first" under active payback and restore under merchant or 0d
    p1 = _planet(
        1,
        "01:010:01",
        "Main",
        buildings={
            "b1": 28,
            "b2": 18,
            "b3": 40,
            "b4": 22,
            "b5": 28,
            "b8": 10,
            "b11": 16,
            "b12": 16,
            "b13": 16,
            "b14": 16,
        },
        resources=Resources(500_000_000, 500_000_000, 500_000_000, 500_000_000),
    )
    st = _state((p1,), researches={"r1": 13, "r2": 12, "r4": 8})
    placeholder = {
        "slot": 2,
        "slot_index": 2,
        "planet_id": -2,
        "coords": "EMPTY:02",
        "name": "Future Colony",
        "is_placeholder": True,
        "planet_status": "empty_colony_slot",
        "is_central_planet": False,
        "pays_for_research": False,
        "temperature": -50,
        "temperature_c": -50,
        "fields_max": 200,
        "buildings": [{"key": "b1", "target_level": 1}, {"key": "b3", "target_level": 1}],
    }
    tcfg = _target_cfg(
        st,
        extra_planet_targets={1: {"b3": 41}},
        research_overrides={"r1": 14},
        extra_placeholders=(placeholder,),
    )
    tcfg["planets"][0]["urgent_buildings"] = {"b3": 41}

    plan_sb = ap.run_ai_planner(
        st,
        tcfg,
        params=_starbase_params(colony_founding_hours=1.0, payback_window_days=14.0),
    )
    sb_strats = {row["strategy"] for row in plan_sb["search"]["strategy_comparisons"]}
    assert "cheapest step first" not in sb_strats
    assert plan_sb["summary"]["status"] == "reached"
    planned_keys = {(s.get("planet_id"), s.get("entity_key"), s.get("target_level")) for s in plan_sb["steps"]}
    assert (1, "b3", 41) not in planned_keys
    assert all(s.get("kind") != "RESEARCH" or s.get("entity_key") != "r1" for s in plan_sb["steps"])
    # Colony whose founding time exceeds the 14d payback window is rejected cleanly without stalling
    plan_col_rej = ap.run_ai_planner(
        st,
        _target_cfg(st, extra_placeholders=(placeholder,)),
        params=_starbase_params(colony_founding_hours=400.0, payback_window_days=14.0),
    )
    assert plan_col_rej["summary"]["status"] == "reached"
    assert all(s.get("kind") != "COLONIZE" for s in plan_col_rej["steps"])

    # Merchant & 0d restore "cheapest step first"
    plan_merch = ap.run_ai_planner(
        st,
        _target_cfg(st, extra_planet_targets={1: {"b1": 29}}),
        params=_starbase_params(planner_valuation="merchant"),
    )
    merch_strats = {row["strategy"] for row in plan_merch["search"]["strategy_comparisons"]}
    assert "cheapest step first" in merch_strats

    plan_zero = ap.run_ai_planner(
        st,
        _target_cfg(st, extra_planet_targets={1: {"b1": 29}}),
        params=_starbase_params(payback_window_days=0.0),
    )
    zero_strats = {row["strategy"] for row in plan_zero["search"]["strategy_comparisons"]}
    assert "cheapest step first" in zero_strats


def test_eleven_planet_20x_starbase_skips_b1_with_71m_pig_stock_under_10s() -> None:
    b_hub = {
        "b1": 27,
        "b2": 19,
        "b3": 25,
        "b4": 24,
        "b5": 28,
        "b7": 8,
        "b8": 10,
        "b9": 1,
        "b11": 16,
        "b12": 16,
        "b13": 16,
        "b14": 16,
    }
    b_col = {
        "b1": 27,
        "b2": 19,
        "b3": 25,
        "b4": 24,
        "b5": 28,
        "b7": 5,
        "b8": 0,
        "b9": 1,
        "b11": 16,
        "b12": 16,
        "b13": 16,
        "b14": 16,
    }
    per_planet_pig = 71_000_000 // 11
    planets = tuple(
        _planet(
            100 + i,
            f"02:200:{i + 1:02d}",
            "Hub" if i == 0 else f"Col{i}",
            temperature=30 - 3 * i,
            buildings=dict(b_hub if i == 0 else b_col),
            resources=Resources(per_planet_pig, 20_000_000, 15_000_000, 8_000_000),
            storage=Resources(300_000_000, 300_000_000, 300_000_000, 300_000_000),
        )
        for i in range(11)
    )
    st = _state(planets, researches={"r1": 13, "r2": 13, "r4": 10}, speedup_factor=20.0)
    tcfg = _target_cfg(st, specialization="Miner")

    t0 = time.perf_counter()
    plan = ap.run_ai_planner(
        st,
        tcfg,
        params=_starbase_params(ga_generations=4, ga_population_size=6),
    )
    elapsed = time.perf_counter() - t0

    assert elapsed < 10.0, f"11-planet run took {elapsed:.2f}s >= 10s"
    assert plan["summary"]["status"] == "reached"
    steps = plan["steps"]
    assert all(s.get("entity_key") != "b1" for s in steps), "Excess 71M Pig + surplus mining must plan zero b1 upgrades"
    assert any(s.get("entity_key") == "b2" for s in steps), "Must expand Blast furnace (b2)"
    for step in steps:
        if step.get("entity_key") in ap.PAYBACK_GATED_KEYS:
            pb = step.get("payback_days")
            assert isinstance(pb, (int, float)) and 0.0 <= float(pb) <= 14.0, step


def test_20x_solar_cells_build_before_backfill_fusion_under_payback() -> None:
    p1 = _planet(
        1,
        "01:010:01",
        "HotHub",
        temperature=120,
        buildings={
            "b1": 24,
            "b2": 20,
            "b3": 22,
            "b4": 20,
            "b5": 24,
            "b7": 8,
            "b8": 8,
            "b9": 1,
            "b11": 15,
            "b12": 15,
            "b13": 15,
            "b14": 15,
        },
        resources=Resources(40_000_000, 40_000_000, 20_000_000, 20_000_000),
        energy=EnergyBalance(produced=6000, used=5950),
    )
    st = _state((p1,), researches={"r1": 12, "r2": 10, "r4": 8}, speedup_factor=20.0)
    tcfg = _target_cfg(st, specialization="Miner")
    plan = ap.run_ai_planner(
        st,
        tcfg,
        params=_starbase_params(
            solar_cells_mode="all",
            solar_cells_max_per_planet=500,
        ),
    )
    assert plan["summary"]["status"] == "reached"
    solar_idx = [i for i, s in enumerate(plan["steps"]) if s.get("kind") == "SHIPS" and s.get("entity_key") == "s9"]
    b5_above_xover = [
        i
        for i, s in enumerate(plan["steps"])
        if s.get("kind") == "BUILD" and s.get("entity_key") == "b5" and int(s.get("target_level") or 0) > 24
    ]
    assert solar_idx, "20x Starbase mode should build Solar cells (s9) once payback passes"
    if b5_above_xover:
        assert min(solar_idx) < min(b5_above_xover)
