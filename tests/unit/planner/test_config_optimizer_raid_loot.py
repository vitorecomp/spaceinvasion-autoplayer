"""Unit tests for Config Optimizer external raid-loot modeling and `[RK]` raid-colony targets."""

from __future__ import annotations

import json

import numpy as np

from backend.core import catalog as game_data
from backend.core.model import (
    RAID_COLONY_FORBIDDEN_BUILDINGS,
    EnergyBalance,
    GameState,
    PlanetState,
    Resources,
    is_building_allowed_on_planet_type,
)
from backend.planner import config_optimizer as co
from backend.planner.config_optimizer.tech_graph import research_requirements


def _make_planet(
    pid: int,
    coords: str,
    name: str,
    *,
    planet_type: str = "normal",
    fields_max: int = 300,
    temp: int = 20,
    buildings: dict[str, int] | None = None,
    res: tuple[int, int, int, int] = (5_000_000, 4_000_000, 3_000_000, 1_500_000),
) -> PlanetState:
    blds = dict(buildings or {})
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        planet_type=planet_type,
        fields_used=sum(blds.values()),
        fields_max=fields_max,
        temperature=temp,
        resources=Resources(*res),
        storage=Resources(500_000_000, 500_000_000, 500_000_000, 500_000_000),
        energy=EnergyBalance(produced=250_000, used=20_000),
        buildings=blds,
        ships={"s2": 10, "s10": 10, "s11": 10},
    )


def _strip_volatile(obj: object) -> object:
    if isinstance(obj, dict):
        return {k: _strip_volatile(v) for k, v in obj.items() if k not in ("generated_at", "elapsed_ms", "updated_at")}
    if isinstance(obj, list):
        return [_strip_volatile(v) for v in obj]
    return obj


def _spacia_split_hourly(speq_per_day: float) -> dict[str, float]:
    """Build hourly ``{pig_iron, metal, kryptonite, spice}`` at measured Spacia split (10.1/32.5/35.9/21.5%)."""
    shares = {"pig_iron": 0.101, "metal": 0.325, "kryptonite": 0.359, "spice": 0.215}
    speq_per_unit = sum(shares[rk] / float(game_data.MERCHANT_RATES_IN_SPICE[rk]) for rk in shares)
    raw_per_hour = (float(speq_per_day) / 24.0) / speq_per_unit
    return {rk: round(raw_per_hour * frac, 2) for rk, frac in shares.items()}


def _spice_bound_empire(
    *,
    planet_count: int = 14,
    specs: dict[str, int] | None = None,
    raid_stats: dict[str, object] | None = None,
    extra_planets: tuple[PlanetState, ...] = (),
) -> GameState:
    """Build a realistic warm/mid-temp 14-planet `s16` empire whose mine output is Spice-bound."""
    planets: list[PlanetState] = []
    for idx in range(planet_count):
        blds = {
            "b1": 45,
            "b2": 45,
            "b3": 42,
            "b4": 34,
            "b5": 46,
            "b7": 12,
            "b8": 16 if idx == 0 else 0,
            "b9": 14 if idx < 2 else 8,
            "b10": 8,
            "b11": 14,
            "b12": 14,
            "b13": 14,
            "b14": 13,
            "b17": 5,
            "b18": 1,
        }
        planets.append(
            _make_planet(
                1001 + idx,
                f"02:380:{idx + 1:02d}",
                f"Colony {idx + 1}",
                fields_max=360,
                temp=25,
                buildings=blds,
            )
        )
    planets.extend(extra_planets)
    return GameState(
        universe_id=31,
        user_id=7,
        nickname="RaidLootTester",
        timestamp=1_700_000_000.0,
        planets=tuple(planets),
        active_planet_id=1001,
        researches={"r1": 22, "r2": 22, "r3": 10, "r6": 12, "r13": 10, "r14": 6, "r15": 2},
        specs=dict(specs or {}),
        raid_stats=dict(raid_stats or {}),
        speedup_factor=10.0,
    )


def _small_fast_empire(*, raid_stats: dict[str, object] | None = None) -> GameState:
    p1 = _make_planet(
        101,
        "02:380:06",
        "Hub",
        fields_max=280,
        temp=20,
        buildings={
            "b1": 22,
            "b2": 20,
            "b3": 20,
            "b4": 16,
            "b5": 22,
            "b7": 12,
            "b8": 14,
            "b9": 12,
            "b10": 6,
            "b11": 10,
            "b12": 10,
            "b13": 10,
            "b14": 9,
            "b17": 2,
            "b18": 1,
        },
    )
    p2 = _make_planet(
        102,
        "02:380:08",
        "Forge",
        fields_max=300,
        temp=15,
        buildings={
            "b1": 22,
            "b2": 20,
            "b3": 18,
            "b4": 14,
            "b5": 22,
            "b7": 12,
            "b9": 8,
            "b10": 4,
            "b11": 10,
            "b12": 10,
            "b13": 9,
            "b14": 8,
        },
    )
    return GameState(
        universe_id=31,
        user_id=7,
        nickname="IdentityTester",
        timestamp=1_700_000_000.0,
        planets=(p1, p2),
        active_planet_id=101,
        researches={"r1": 12, "r2": 12, "r3": 8, "r6": 10, "r13": 10, "r14": 6, "r15": 2},
        raid_stats=dict(raid_stats or {}),
        speedup_factor=10.0,
    )


def _fast_steady_params(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "horizon_years": None,
        "teleporter_all_planets": False,
        "catalogue_grid_size": 48,
        "catalogue_priority_steps": 2,
        "ga_population_size": 12,
        "ga_generations": 5,
        "hill_climb_step_sizes": [1, 2],
        "ai_slot_saturation_enabled": False,
    }
    base.update(overrides)
    return base


def _build_steady_model(
    state: GameState,
    *,
    external_loot_per_hour: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0),
) -> tuple[co.EmpireProductionModel, list[dict[str, object]], np.ndarray]:
    opt_max = {"b1": 100, "b2": 100, "b3": 100, "b4": 100, "b5": 100, "b9": 100, "b17": 100}
    misc = {
        "b6": 0,
        "b7": 12,
        "b8": 0,
        "b10": 1,
        "b11": 0,
        "b12": 0,
        "b13": 0,
        "b14": 0,
        "b15": 0,
        "b16": 0,
        "b18": 0,
        "b19": 0,
        "b20": 0,
        "b21": 0,
    }
    plans = co.build_planet_plans(
        list(state.planets),
        owned_count=len(state.planets),
        optimized_max_levels=opt_max,
        misc_levels=misc,
        misc_levels_by_slot={1: {"b8": 12}},
        min_fleet={"s2": 10, "s10": 10, "s11": 10},
        central_planet_slot=1,
        central_min_warehouse_level=12,
        research_costs=[],
        reserved_floors_by_planet={},
        slot_saturation_enabled=False,
    )
    acct_ctx = {
        "speedup_factor": float(state.speedup_factor or 1.0),
        "r1_mining_tech": int(state.researches.get("r1", 0)),
        "r2_energy_tech": int(state.researches.get("r2", 0)),
    }
    p_ctxs = [{**acct_ctx, "planet_temperature_c": p["temperature_c"]} for p in plans]
    model = co.EmpireProductionModel(
        plans,
        p_ctxs,
        optimized_keys=tuple(opt_max),
        target_ship_key="s16",
        month_days=30.0,
        warehouse_hours=0.0,
        external_loot_per_hour=external_loot_per_hour,
    )
    built_levels = np.array(
        [[int(p["built_levels"][k]) for k in model.optimized_keys] for p in plans],
        dtype=np.int64,
    )
    return model, plans, built_levels


def test_zero_loot_identity_and_trailing_telemetry_resolution() -> None:
    """Default params stay byte-identical to zero-loot baseline; trailing telemetry only activates when enabled."""
    rs = {
        "realized_loot_hourly": {
            "hourly_loot": {
                "pig_iron": 400_000.0,
                "metal": 1_200_000.0,
                "kryptonite": 1_000_000.0,
                "spice": 600_000.0,
            }
        }
    }
    state_empty = _small_fast_empire()
    state_with_rs = _small_fast_empire(raid_stats=rs)
    uni_max = {"r1": 18, "r2": 18, "r6": 12, "r13": 12, "r14": 8, "r15": 2}

    # Steady-state: default params ignore raid_stats and emit zero external-loot or [RK] keys.
    base_ss = co.run_config_optimizer(state_empty, universe_research_max=uni_max, params=_fast_steady_params())
    rs_default_ss = co.run_config_optimizer(state_with_rs, universe_research_max=uni_max, params=_fast_steady_params())
    assert _strip_volatile(base_ss) == _strip_volatile(rs_default_ss)
    assert "external_loot_per_hour" not in base_ss["summary"]
    assert "raid_colony_targets" not in base_ss
    assert "external_raid_loot_per_hour" not in base_ss["meta_parameters"]
    assert "include_trailing_raid_loot" not in base_ss["meta_parameters"]

    # Horizon mode: explicit zero external loot matches default run identically.
    base_h = co.run_config_optimizer(
        state_empty, universe_research_max=uni_max, params={"horizon_years": 3, "ai_slot_saturation_enabled": False}
    )
    zero_h = co.run_config_optimizer(
        state_with_rs,
        universe_research_max=uni_max,
        params={
            "horizon_years": 3,
            "ai_slot_saturation_enabled": False,
            "external_raid_loot_per_hour": {},
            "include_trailing_raid_loot": False,
        },
    )
    assert base_h["summary"] == {k: v for k, v in zero_h["summary"].items() if k != "elapsed_ms"} | {
        "elapsed_ms": base_h["summary"]["elapsed_ms"]
    }

    # Trailing telemetry extraction applies 0.75x conservative discount, and explicit override takes precedence.
    resolved_trailing = co.resolve_external_raid_loot_per_hour(state_with_rs, {"include_trailing_raid_loot": True})
    assert resolved_trailing == (
        400_000.0 * co.TRAILING_RAID_LOOT_DISCOUNT,
        1_200_000.0 * co.TRAILING_RAID_LOOT_DISCOUNT,
        1_000_000.0 * co.TRAILING_RAID_LOOT_DISCOUNT,
        600_000.0 * co.TRAILING_RAID_LOOT_DISCOUNT,
    )
    resolved_explicit = co.resolve_external_raid_loot_per_hour(
        state_with_rs,
        {"include_trailing_raid_loot": True, "external_raid_loot_per_hour": {"metal": 5_000_000.0}},
    )
    assert resolved_explicit == (0.0, 5_000_000.0, 0.0, 0.0)

    # loot_recycle_hourly summary fallback works cleanly too.
    state_lrh = _small_fast_empire(
        raid_stats={
            "loot_recycle_hourly": {
                "summary": {
                    "window_hours": 24,
                    "stolen_pig_iron": 240_000.0,
                    "recycled_pig_iron": 240_000.0,
                    "stolen_metal": 2_400_000.0,
                    "recycled_metal": 0.0,
                    "stolen_kryptonite": 1_200_000.0,
                    "recycled_kryptonite": 1_200_000.0,
                    "stolen_spice": 480_000.0,
                    "recycled_spice": 480_000.0,
                }
            }
        }
    )
    assert co.resolve_external_raid_loot_per_hour(state_lrh, {"include_trailing_raid_loot": True}) == (
        20_000.0 * 0.75,
        100_000.0 * 0.75,
        100_000.0 * 0.75,
        40_000.0 * 0.75,
    )
    assert co.resolve_external_raid_loot_per_hour(state_empty, {"include_trailing_raid_loot": True}) == (
        0.0,
        0.0,
        0.0,
        0.0,
    )


def test_direct_metal_invariant_steady_state_and_horizon() -> None:
    """External Metal adds directly AFTER 2:1 smelting without consuming Pig iron; external Pig uses spare b2."""
    # Metal-limited planet with positive leftover Pig iron (b1=30, b2=25 -> b1 produces > 2*b2 demand).
    p_metal = _make_planet(
        201,
        "02:380:01",
        "MetalBound",
        fields_max=300,
        temp=-40,
        buildings={
            "b1": 30,
            "b2": 25,
            "b3": 36,
            "b4": 34,
            "b5": 42,
            "b7": 12,
            "b8": 12,
            "b9": 14,
            "b10": 6,
            "b11": 12,
            "b12": 12,
            "b13": 12,
            "b14": 12,
            "b17": 4,
            "b18": 1,
        },
    )
    state = GameState(
        universe_id=31,
        user_id=7,
        nickname="DirectMetal",
        timestamp=1_700_000_000.0,
        planets=(p_metal,),
        active_planet_id=201,
        researches={"r1": 15, "r2": 15, "r3": 10, "r6": 12, "r13": 10, "r14": 6, "r15": 2},
        speedup_factor=10.0,
    )

    m_base, plans, built_lvl = _build_steady_model(state, external_loot_per_hour=(0.0, 0.0, 0.0, 0.0))
    m_ext, _, _ = _build_steady_model(state, external_loot_per_hour=(0.0, 5_000_000.0, 0.0, 0.0))
    sim_base = m_base.simulate(built_lvl[None])
    sim_ext = m_ext.simulate(built_lvl[None])
    net_base = m_base.empire_net_per_hour(sim_base)[0]
    net_ext = m_ext.empire_net_per_hour(sim_ext)[0]

    assert net_base[0] > 0.0
    assert np.isclose(net_ext[0], net_base[0], rtol=0.0, atol=1e-6), "Direct external Metal must NOT consume Pig iron"
    assert np.isclose(net_ext[1], net_base[1] + 5_000_000.0, rtol=1e-9, atol=1e-3)
    assert np.isclose(net_ext[2], net_base[2], rtol=0.0, atol=1e-6)
    assert np.isclose(net_ext[3], net_base[3], rtol=0.0, atol=1e-6)
    assert float(m_ext.ships_per_month(built_lvl[None])[0]) > float(m_base.ships_per_month(built_lvl[None])[0])

    # Spare Blast Furnace test: b1=0, b2=25 -> external Pig iron smelts at 2:1 up to spare capacity.
    p_spare = _make_planet(
        202,
        "02:380:02",
        "SpareFurnace",
        fields_max=300,
        temp=0,
        buildings={"b1": 0, "b2": 25, "b3": 20, "b4": 20, "b5": 32, "b7": 12, "b8": 12, "b9": 12, "b17": 2},
    )
    st_spare = GameState(
        universe_id=31,
        user_id=7,
        nickname="SpareFurnace",
        timestamp=1_700_000_000.0,
        planets=(p_spare,),
        active_planet_id=202,
        researches={"r1": 10, "r2": 10, "r3": 10, "r6": 12, "r13": 10, "r14": 6, "r15": 2},
        speedup_factor=10.0,
    )
    ms_base, _, lv_spare = _build_steady_model(st_spare, external_loot_per_hour=(0.0, 0.0, 0.0, 0.0))
    ms_pig, _, _ = _build_steady_model(st_spare, external_loot_per_hour=(200_000.0, 0.0, 0.0, 0.0))
    sim_sp_base = ms_base.simulate(lv_spare[None])
    sim_sp_pig = ms_pig.simulate(lv_spare[None])
    net_sp_base = ms_base.empire_net_per_hour(sim_sp_base)[0]
    net_sp_pig = ms_pig.empire_net_per_hour(sim_sp_pig)[0]
    smelted = float(np.asarray(sim_sp_pig["external_pig_smelted_per_hour"], dtype=np.float64)[0])
    assert smelted > 0.0
    assert np.isclose(net_sp_pig[1] - net_sp_base[1], 0.5 * smelted, rtol=1e-6, atol=1e-3)
    assert np.isclose(net_sp_pig[0] - net_sp_base[0], 200_000.0 - smelted, rtol=1e-6, atol=1e-3)

    # Horizon simulator direct-Metal invariant: +5M/h Metal increases ships without raising steady_pig_smelted_hr.
    req_r = research_requirements(["s16", "b1", "b2", "b3", "b4", "b5", "b9", "b17"])
    t_base = co.build_horizon_tables(
        plans,
        list(state.planets),
        speedup_factor=10.0,
        target_ship_key="s16",
        own_researches=state.researches,
        required_research=req_r,
        uni_max=state.researches,
        external_loot_per_hour=(0.0, 0.0, 0.0, 0.0),
    )
    t_ext = co.build_horizon_tables(
        plans,
        list(state.planets),
        speedup_factor=10.0,
        target_ship_key="s16",
        own_researches=state.researches,
        required_research=req_r,
        uni_max=state.researches,
        external_loot_per_hour=(0.0, 5_000_000.0, 0.0, 0.0),
    )
    out_base = co.simulate_horizon(t_base, t_base.live_b, t_base.live_r, 5)
    out_ext = co.simulate_horizon(t_ext, t_ext.live_b, t_ext.live_r, 5)
    assert out_ext.net_ships_built > out_base.net_ships_built
    assert out_ext.end_wk_rate > out_base.end_wk_rate
    assert np.isclose(out_ext.steady_pig_smelted_hr, out_base.steady_pig_smelted_hr, rtol=0.0, atol=1e-3)
    assert np.isclose(out_ext.steady_pig_left_hr, out_base.steady_pig_left_hr, rtol=0.0, atol=1e-3)


def test_spacia_raid_loot_flips_bottleneck_spice_to_metal_steady_and_horizon() -> None:
    """Injecting +350M SpEq/d Spacia-split raid loot raises s16 output and flips bottleneck spice -> metal."""
    state = _spice_bound_empire(planet_count=14)
    spacia_350m = _spacia_split_hourly(350_000_000.0)
    ext_tuple = (
        spacia_350m["pig_iron"],
        spacia_350m["metal"],
        spacia_350m["kryptonite"],
        spacia_350m["spice"],
    )

    # 1. Steady-state EmpireProductionModel flip on the 14-planet baseline.
    m_base, plans, built_lvl = _build_steady_model(state, external_loot_per_hour=(0.0, 0.0, 0.0, 0.0))
    m_raid, _, _ = _build_steady_model(state, external_loot_per_hour=ext_tuple)
    lim_base = m_base.empire_limits(m_base.simulate(built_lvl[None]))[0]
    lim_raid = m_raid.empire_limits(m_raid.simulate(built_lvl[None]))[0]
    bn_base = m_base.limit_names[int(np.argmin(lim_base))]
    bn_raid = m_raid.limit_names[int(np.argmin(lim_raid))]
    assert bn_base == "spice"
    assert bn_raid == "metal"
    assert float(lim_raid.min()) > float(lim_base.min())

    # 2. Steady-state run_config_optimizer report fields & bottleneck flip (pinned built levels -> exact check).
    uni_max = {"r1": 22, "r2": 22, "r6": 12, "r13": 10, "r14": 6, "r15": 2}
    manual_pins = {
        str(p.planet_id): {"target_buildings": dict(p.buildings), "auto_warehouses": False} for p in state.planets
    }
    ss_base = co.run_config_optimizer(
        state,
        universe_research_max=uni_max,
        params=_fast_steady_params(manual_planet_configs=manual_pins, warehouse_hours_of_production=0.0),
    )
    ss_raid = co.run_config_optimizer(
        state,
        universe_research_max=uni_max,
        params=_fast_steady_params(
            manual_planet_configs=manual_pins,
            warehouse_hours_of_production=0.0,
            external_raid_loot_per_hour=spacia_350m,
        ),
    )
    assert ss_base["summary"]["limiting_factor"] == "spice"
    assert ss_raid["summary"]["limiting_factor"] == "metal"
    assert ss_raid["summary"]["mine_only_limiting_factor"] == "spice"
    assert ss_raid["summary"]["combined_limiting_factor"] == "metal"
    assert float(ss_raid["summary"]["ships_per_month"]) > float(ss_base["summary"]["ships_per_month"])
    assert float(ss_raid["summary"]["combined_ships_per_month"]) > float(
        ss_raid["summary"]["mine_only_ships_per_month"]
    )
    assert float(ss_raid["summary"]["external_loot_per_hour"]["spice_eq"]) > 0.0

    # 3. Horizon CO simulator + run_config_optimizer (15y horizon): net s16 rises & bottleneck flips spice -> metal.
    req_r = research_requirements(["s16", "b1", "b2", "b3", "b4", "b5", "b9", "b17"])
    ht_base = co.build_horizon_tables(
        plans,
        list(state.planets),
        speedup_factor=10.0,
        target_ship_key="s16",
        own_researches=state.researches,
        required_research=req_r,
        uni_max=uni_max,
        external_loot_per_hour=(0.0, 0.0, 0.0, 0.0),
    )
    ht_raid = co.build_horizon_tables(
        plans,
        list(state.planets),
        speedup_factor=10.0,
        target_ship_key="s16",
        own_researches=state.researches,
        required_research=req_r,
        uni_max=uni_max,
        external_loot_per_hour=ext_tuple,
    )
    ho_base = co.simulate_horizon(ht_base, ht_base.live_b, ht_base.live_r, 15)
    ho_raid = co.simulate_horizon(ht_raid, ht_raid.live_b, ht_raid.live_r, 15)
    assert ho_base.bottleneck == "spice"
    assert ho_raid.bottleneck == "metal"
    assert ho_raid.net_ships_built > ho_base.net_ships_built
    assert ho_raid.end_wk_rate > ho_base.end_wk_rate

    h_base = co.run_config_optimizer(
        state,
        universe_research_max=uni_max,
        params={
            "horizon_years": 15,
            "horizon_objective": "net_ships",
            "ai_slot_saturation_enabled": False,
            "manual_planet_configs": manual_pins,
        },
    )
    h_raid = co.run_config_optimizer(
        state,
        universe_research_max=uni_max,
        params={
            "horizon_years": 15,
            "horizon_objective": "net_ships",
            "ai_slot_saturation_enabled": False,
            "manual_planet_configs": manual_pins,
            "external_raid_loot_per_hour": spacia_350m,
        },
    )
    assert h_base["summary"]["limiting_factor"] == "spice"
    assert h_raid["summary"]["limiting_factor"] == "metal"
    assert float(h_raid["summary"]["net_ships_built_over_horizon"]) > float(
        h_base["summary"]["net_ships_built_over_horizon"]
    )
    assert float(h_raid["summary"]["horizon_end_ships_per_week"]) > float(
        h_base["summary"]["horizon_end_ships_per_week"]
    )
    assert h_raid["summary"]["mine_only_limiting_factor"] == "spice"
    assert h_raid["summary"]["combined_limiting_factor"] == "metal"

    # 4. Unpinned Horizon CO optimization: external Spacia raid loot raises net s16 & completes faster / higher rate.
    st_free = _spice_bound_empire(planet_count=3)
    uni_free = {"r1": 24, "r2": 24, "r6": 12, "r13": 10, "r14": 6, "r15": 2}
    h_free_base = co.run_config_optimizer(
        st_free,
        universe_research_max=uni_free,
        params={"horizon_years": 4, "horizon_objective": "net_ships", "ai_slot_saturation_enabled": False},
    )
    h_free_raid = co.run_config_optimizer(
        st_free,
        universe_research_max=uni_free,
        params={
            "horizon_years": 4,
            "horizon_objective": "net_ships",
            "ai_slot_saturation_enabled": False,
            "external_raid_loot_per_hour": spacia_350m,
        },
    )
    assert float(h_free_raid["summary"]["net_ships_built_over_horizon"]) > float(
        h_free_base["summary"]["net_ships_built_over_horizon"]
    )
    assert float(h_free_raid["summary"]["horizon_end_ships_per_week"]) > float(
        h_free_base["summary"]["horizon_end_ships_per_week"]
    )
    assert h_free_raid["summary"]["limiting_factor"] == "metal"


def test_raid_colony_targets_emitter_legal_buildings_only_and_normal_roster_isolated() -> None:
    """Owned `[RK]` colonies and open Fleeter slots get legal `b7`/`b10` targets only; normal roster is untouched."""
    rk_owned = _make_planet(
        9001,
        "05:370:08",
        "[RK] G5 Forward",
        planet_type="raid",
        fields_max=50,
        temp=0,
        buildings={"b7": 4, "b10": 3},
    )
    rk_tight = _make_planet(
        9002,
        "06:107:07",
        "[RK] G6 Tight",
        planet_type="raid",
        fields_max=22,
        temp=0,
        buildings={"b7": 2, "b10": 2},
    )
    state = _spice_bound_empire(
        planet_count=2,
        specs={"fleeter": 3},
        extra_planets=(rk_owned, rk_tight),
    )
    uni_max = {"r1": 22, "r2": 22, "r6": 12, "r13": 10, "r14": 6, "r15": 2}
    res_ss = co.run_config_optimizer(state, universe_research_max=uni_max, params=_fast_steady_params())
    res_h = co.run_config_optimizer(
        state,
        universe_research_max=uni_max,
        params={"horizon_years": 3, "ai_slot_saturation_enabled": False},
    )

    for res in (res_ss, res_h):
        # Strictly JSON-serializable.
        json.dumps(res, allow_nan=False)
        # Normal planet roster MUST exclude all [RK] planets.
        normal_ids = [int(p["planet_id"]) for p in res["planets"]]
        assert normal_ids == [1001, 1002]
        assert 9001 not in normal_ids and 9002 not in normal_ids

        rk_targets = res.get("raid_colony_targets")
        assert isinstance(rk_targets, list)
        # 2 owned [RK] + 1 open Fleeter T3 slot (allowance=3).
        assert len(rk_targets) == 3
        assert [t["status"] for t in rk_targets] == ["colonized", "colonized", "available_slot"]
        assert rk_targets[0]["planet_id"] == 9001
        assert rk_targets[0]["coords"] == "05:370:08"
        assert rk_targets[0]["target_buildings"] == {"b7": 12, "b10": 12}
        assert rk_targets[0]["target_fleet_slots"] == 13
        assert rk_targets[0]["current_fleet_slots"] == 4
        assert float(rk_targets[0]["upgrade_cost_spice_eq"]) > 0.0
        assert float(rk_targets[0]["cumulative_cost_spice_eq"]) > float(rk_targets[0]["upgrade_cost_spice_eq"])

        # Tight 22-field [RK] stays within its field limit and targets b7/b10 in 10..12.
        tight_tb = rk_targets[1]["target_buildings"]
        assert tight_tb["b7"] + tight_tb["b10"] <= 22
        assert 10 <= tight_tb["b7"] <= 12 and 10 <= tight_tb["b10"] <= 12

        # ZERO forbidden buildings on ANY emitted [RK] target.
        for entry in rk_targets:
            assert entry["raid_colony_allowance"] == 3
            tb = entry["target_buildings"]
            assert set(tb) == {"b7", "b10"}
            for bkey in tb:
                bid = int(bkey[1:])
                assert bid not in RAID_COLONY_FORBIDDEN_BUILDINGS
                assert is_building_allowed_on_planet_type("raid", bid)
            for row in entry["buildings"]:
                bid = int(str(row["key"])[1:])
                assert bid not in RAID_COLONY_FORBIDDEN_BUILDINGS
                assert is_building_allowed_on_planet_type("raid", bid)
            assert entry["target_fleet_slots"] == 1 + int(tb["b10"])
            assert float(entry["cumulative_cost_spice_eq"]) > 0.0


def test_edge_cases_rk_name_marker_internal_specs_battle_reports_and_horizon_parallel() -> None:
    """Cover `[rk]` name isolation, `internal_specs` allowance, `battle_reports` fallback, and multi-worker parity."""
    # 1. [RK]-named planet (even before planet_type tag is parsed) is isolated from normal roster.
    rk_named = _make_planet(
        9101,
        "07:353:08",
        "[RK] G7 Staging",
        planet_type="normal",
        fields_max=40,
        buildings={"b7": 1, "b10": 1},
    )
    st_named = _spice_bound_empire(
        planet_count=1,
        raid_stats={
            "internal_specs": {"last_read_ts": 1_700_000_000.0, "tiers": {"fleeter": 2}},
            "battle_reports": [
                {
                    "ts": 1_699_990_000.0,
                    "outcome": "win",
                    "loot": {"pig_iron": 240_000, "metal": 720_000, "kryptonite": 480_000, "spice": 240_000},
                },
                {
                    "ts": 1_699_995_000.0,
                    "outcome": "loss",
                    "loot": {"pig_iron": 9_999_999, "metal": 9_999_999, "kryptonite": 9_999_999, "spice": 9_999_999},
                },
            ],
        },
        extra_planets=(rk_named,),
    )
    trailing = co.resolve_external_raid_loot_per_hour(st_named, {"include_trailing_raid_loot": True})
    assert trailing == (10_000.0 * 0.75, 30_000.0 * 0.75, 20_000.0 * 0.75, 10_000.0 * 0.75)

    rk_targets = co.build_raid_colony_targets(st_named)
    assert len(rk_targets) == 2
    assert rk_targets[0]["planet_id"] == 9101 and rk_targets[0]["status"] == "colonized"
    assert rk_targets[1]["status"] == "available_slot"
    assert rk_targets[0]["raid_colony_allowance"] == 2

    res_named = co.run_config_optimizer(
        st_named,
        universe_research_max={"r1": 22, "r2": 22, "r6": 12, "r13": 10, "r14": 6, "r15": 2},
        params=_fast_steady_params(include_trailing_raid_loot=True),
    )
    assert [int(p["planet_id"]) for p in res_named["planets"]] == [1001]
    assert len(res_named["raid_colony_targets"]) == 2
    assert float(res_named["summary"]["external_loot_per_hour"]["metal"]) == 22_500.0

    # 2. Multi-worker Horizon search produces bit-exact results with non-zero external raid loot.
    st_par = _small_fast_empire()
    _, plans_par, _ = _build_steady_model(st_par)
    req_r = research_requirements(["s16", "b1", "b2", "b3", "b4", "b5", "b9", "b17"])
    uni_par = {"r1": 18, "r2": 18, "r6": 12, "r13": 12, "r14": 8, "r15": 2}
    ht_par = co.build_horizon_tables(
        plans_par,
        list(st_par.planets),
        speedup_factor=10.0,
        target_ship_key="s16",
        own_researches=st_par.researches,
        required_research=req_r,
        uni_max=uni_par,
        external_loot_per_hour=(100_000.0, 2_000_000.0, 1_500_000.0, 800_000.0),
    )
    r1 = co.run_horizon_search(ht_par, horizon_years=3, objective="net_ships", max_workers=1)
    r2 = co.run_horizon_search(ht_par, horizon_years=3, objective="net_ships", max_workers=2)
    assert np.array_equal(r1.target_b, r2.target_b)
    assert np.array_equal(r1.target_r, r2.target_r)
    assert r1.outcome.net_ships_built == r2.outcome.net_ships_built
    assert r1.outcome.bottleneck == r2.outcome.bottleneck
