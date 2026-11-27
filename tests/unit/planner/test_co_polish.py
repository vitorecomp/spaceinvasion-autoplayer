"""Unit tests for `co-polish`: full-planet swaps, variable shipyards, hub b8=16 reserve, and top-2 stability."""

from __future__ import annotations

import numpy as np

from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.planner import config_optimizer as co
from backend.planner.config_optimizer._horizon_polish import polish_horizon_candidate, steady_utilization
from backend.planner.config_optimizer._horizon_tables_build import build_horizon_tables
from backend.planner.config_optimizer.horizon_sim import simulate_horizon
from backend.planner.config_optimizer.model import build_planet_plans
from backend.planner.config_optimizer.tech_graph import research_requirements


def _planet(
    pid: int,
    coords: str,
    name: str,
    *,
    fields_max: int = 310,
    temp: int = 10,
    buildings: dict[str, int],
    res: tuple[int, int, int, int] = (2_000_000, 1_500_000, 1_000_000, 500_000),
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        planet_type="normal",
        fields_used=sum(buildings.values()),
        fields_max=fields_max,
        temperature=temp,
        resources=Resources(*res),
        storage=Resources(500_000_000, 500_000_000, 500_000_000, 500_000_000),
        energy=EnergyBalance(produced=200_000, used=30_000),
        buildings=dict(buildings),
        ships={"s2": 10, "s10": 10, "s11": 10},
    )


def _multi_colony_state(
    *,
    hub_res: tuple[int, int, int, int] = (2_000_000, 1_500_000, 1_000_000, 500_000),
    hub_fields: int = 254,
    hub_b8: int = 12,
    n_colonies: int = 4,
) -> GameState:
    hub = _planet(
        101,
        "02:380:06",
        "Hub",
        fields_max=hub_fields,
        temp=25,
        buildings={
            "b1": 28,
            "b2": 26,
            "b3": 26,
            "b4": 22,
            "b5": 28,
            "b7": 12,
            "b8": hub_b8,
            "b9": 12,
            "b10": 12,
            "b11": 10,
            "b12": 10,
            "b13": 10,
            "b14": 9,
            "b17": 2,
            "b18": 1,
        },
        res=hub_res,
    )
    temps = (15, -35, 30, -10, 5)
    cols = [
        _planet(
            102 + idx,
            f"02:380:{8 + idx:02d}",
            f"Colony{idx + 1}",
            fields_max=320,
            temp=temps[idx % len(temps)],
            buildings={
                "b1": 26,
                "b2": 24,
                "b3": 26,
                "b4": 20,
                "b5": 26,
                "b7": 12,
                "b9": 6,
                "b10": 6,
                "b11": 10,
                "b12": 10,
                "b13": 9,
                "b14": 9,
                "b17": 2,
                "b18": 1,
            },
        )
        for idx in range(n_colonies)
    ]
    return GameState(
        universe_id=31,
        user_id=7,
        nickname="PolishTester",
        timestamp=1_700_000_000.0,
        planets=(hub, *cols),
        active_planet_id=101,
        researches={"r1": 14, "r2": 13, "r3": 8, "r6": 12, "r13": 12, "r14": 6, "r15": 2},
        speedup_factor=10.0,
    )


def test_co_polish_full_planet_swap_improves_k_oversaturated_empire() -> None:
    """Stage-2 full-planet swaps reclaim excess Kryptonite fields on 100%-full planets and raise net Starbases."""
    hub_b = {
        "b1": 30,
        "b2": 28,
        "b3": 28,
        "b4": 24,
        "b5": 30,
        "b7": 12,
        "b8": 16,
        "b9": 13,
        "b10": 8,
        "b11": 12,
        "b12": 12,
        "b13": 12,
        "b14": 12,
        "b17": 3,
        "b18": 1,
    }
    col_b = {
        "b1": 28,
        "b2": 26,
        "b3": 28,
        "b4": 24,
        "b5": 28,
        "b7": 12,
        "b9": 6,
        "b10": 6,
        "b11": 12,
        "b12": 12,
        "b13": 12,
        "b14": 12,
        "b17": 3,
        "b18": 1,
    }
    hub = _planet(201, "02:380:01", "Hub", fields_max=sum(hub_b.values()) + 6, temp=15, buildings=hub_b)
    col1 = _planet(202, "02:380:02", "ColA", fields_max=sum(col_b.values()) + 6, temp=-20, buildings=col_b)
    col2 = _planet(203, "02:380:03", "ColB", fields_max=sum(col_b.values()) + 6, temp=10, buildings=col_b)
    researches = {**research_requirements(["s16", "b18"]), "r1": 15, "r2": 15}
    opt_max = {"b1": 50, "b2": 50, "b3": 50, "b4": 50, "b5": 50, "b9": 30, "b17": 10}
    misc_base = dict(co.DEFAULT_CONFIG_OPTIMIZER_PARAMS["misc_building_levels"])  # type: ignore[arg-type]
    plans = build_planet_plans(
        [hub, col1, col2],
        owned_count=3,
        optimized_max_levels=opt_max,
        misc_levels={**misc_base, "b7": 12, "b10": 6, "b18": 1},
        misc_levels_by_slot={},
        min_fleet={"s11": 1},
        central_planet_slot=1,
        central_min_warehouse_level=12,
        research_costs={},
        reserved_floors_by_planet={},
        min_warehouse_level=12,
        min_weapons_factory_level=0,
        planet_specializations={},
        allow_demolition=False,
    )
    tables = build_horizon_tables(
        plans,
        [hub, col1, col2],
        speedup_factor=10.0,
        target_ship_key="s16",
        own_researches=researches,
        required_research=research_requirements(["s16", "b18"]),
        uni_max={**researches, "r1": 18, "r2": 18},
        allow_demolition=False,
    )
    # Build a 100%-full K-oversaturated starting target (+10 b3 on every planet, filling all remaining fields).
    start_r = np.array(tables.min_r, dtype=np.int64)
    start_b = np.array(tables.size_all_warehouses(tables.min_b, tables.min_r), dtype=np.int64)
    for pi in range(tables.n_planets):
        row = start_b[pi].tolist()
        while sum(row) < tables.fields_max[pi]:
            row[tables.bi_b3] += 1
            row = tables.size_warehouses_for_planet(pi, row, start_r.tolist())
            if sum(row) > tables.fields_max[pi]:
                row[tables.bi_b3] -= 1
                row = tables.size_warehouses_for_planet(pi, row, start_r.tolist())
                break
        start_b[pi] = row
        assert sum(start_b[pi]) >= tables.fields_max[pi] - 1

    _um0, uk0, _us0, _uyd0 = steady_utilization(tables, start_b, start_r)
    assert uk0 < 0.85, f"expected K-oversaturated start, got u_k={uk0:.3f}"
    start_out = simulate_horizon(tables, start_b, start_r, 15)
    assert start_out.completed_all

    pol_b, pol_r, pol_out, evals = polish_horizon_candidate(tables, start_b, start_r, start_out, 15, "net_ships")
    assert evals > 0
    assert pol_out.completed_all
    assert pol_out.net_ships_built > start_out.net_ships_built * 1.05
    assert int(pol_b[:, tables.bi_b3].sum()) < int(start_b[:, tables.bi_b3].sum())
    for pi in range(tables.n_planets):
        assert int(sum(pol_b[pi])) <= tables.fields_max[pi]
        for bi in range(tables.num_b):
            assert int(pol_b[pi, bi]) >= tables.live_b[pi][bi]
    _um1, uk1, _us1, _uyd1 = steady_utilization(tables, pol_b, pol_r)
    assert uk1 > uk0


def test_co_polish_variable_shipyards_hub_qualified_and_no_partial_b9() -> None:
    """Horizon mode makes shipyard planet count variable, keeps hub b9>=13, and avoids wasted partial b9."""
    state = _multi_colony_state(n_colonies=4)
    uni_max = {"r1": 20, "r2": 18, "r6": 16, "r13": 14, "r14": 10, "r15": 3}
    res = co.run_config_optimizer(
        state,
        universe_research_max=uni_max,
        params={
            "horizon_years": 15,
            "horizon_objective": "net_ships",
            "teleporter_all_planets": True,
            "allow_demolition": False,
            # Inherited legacy floor must NOT force b9=13 on all 5 planets in horizon mode
            "min_weapons_factory_level": 13,
            "min_fleet_per_planet": {"s11": 1},
        },
    )
    assert res["summary"]["shipyard_planets_count"] == res["search"]["shipyard_planets_count"]
    assert 1 <= int(res["summary"]["shipyard_planets_count"]) < 5
    assert int(res["search"]["polished_seeds"]) >= 1
    assert int(res["summary"]["levels_to_demolish"]) == 0

    by_pid = {
        int(pl["planet_id"]): {row["key"]: int(row["target_level"]) for row in pl["buildings"]} for pl in res["planets"]
    }
    assert by_pid[101]["b9"] >= 13
    assert by_pid[101]["b7"] >= 2
    for pid in (102, 103, 104, 105):
        b9_t = by_pid[pid]["b9"]
        assert b9_t == 6 or b9_t >= 13, f"colony {pid} got wasted partial b9={b9_t}"
    for pl in res["planets"]:
        assert int(pl["fields_used"]) <= int(pl["fields_max"])


def test_co_polish_hub_b8_16_reserved_and_respects_overrides_and_tight_fields() -> None:
    """Horizon mode reserves hub b8>=16 by default, honors higher floors & manual locks, and degrades safely."""
    uni_max = {"r1": 20, "r2": 18, "r6": 16, "r13": 14, "r14": 10, "r15": 3}
    state = _multi_colony_state(n_colonies=2, hub_fields=254, hub_b8=12)

    # 1. Default horizon run reserves b8 >= 16 on hub
    res_def = co.run_config_optimizer(state, universe_research_max=uni_max, params={"horizon_years": 15})
    hub_def = {r["key"]: int(r["target_level"]) for r in res_def["planets"][0]["buildings"]}
    assert hub_def["b8"] >= 16
    assert int(res_def["planets"][0]["fields_used"]) <= 254
    assert int(res_def["summary"]["levels_to_demolish"]) == 0

    # 2. Explicit higher reserved floor overrides 16
    res_hi = co.run_config_optimizer(
        state,
        universe_research_max=uni_max,
        params={"horizon_years": 15, "reserved_floors_by_planet": {"101": {"b8": 17}}},
    )
    hub_hi = {r["key"]: int(r["target_level"]) for r in res_hi["planets"][0]["buildings"]}
    assert hub_hi["b8"] >= 17
    assert int(res_hi["planets"][0]["fields_used"]) <= 254

    # 3. Explicit edited-building lock on b8=13 is honored
    res_lock = co.run_config_optimizer(
        state,
        universe_research_max=uni_max,
        params={
            "horizon_years": 15,
            "manual_planet_configs": {
                "101": {"target_buildings": {"b8": 13}, "lock_scope": "edited_buildings", "locked_buildings": ["b8"]}
            },
        },
    )
    hub_lock = {r["key"]: int(r["target_level"]) for r in res_lock["planets"][0]["buildings"]}
    assert hub_lock["b8"] == 13

    # 4. Tight hub with only +2 fields headroom above built/required floors does NOT fail feasibility
    tight_hub_b = {
        "b1": 28,
        "b2": 26,
        "b3": 26,
        "b4": 22,
        "b5": 28,
        "b7": 12,
        "b8": 12,
        "b9": 13,
        "b10": 12,
        "b11": 10,
        "b12": 10,
        "b13": 10,
        "b14": 9,
        "b17": 2,
        "b18": 1,
    }
    tight_fields = sum(tight_hub_b.values()) + 2  # only 2 fields free -> b8 caps safely at <=14
    tight_hub = _planet(101, "02:380:06", "TightHub", fields_max=tight_fields, temp=25, buildings=tight_hub_b)
    tight_state = GameState(
        universe_id=31,
        user_id=7,
        nickname="TightLab",
        timestamp=1_700_000_000.0,
        planets=(tight_hub, state.planets[1]),
        active_planet_id=101,
        researches=state.researches,
        speedup_factor=10.0,
    )
    res_tight = co.run_config_optimizer(
        tight_state,
        universe_research_max=uni_max,
        params={"horizon_years": 5, "central_planet_min_warehouse_level": 10, "min_warehouse_level": 10},
    )
    hub_tight = {r["key"]: int(r["target_level"]) for r in res_tight["planets"][0]["buildings"]}
    assert 12 <= hub_tight["b8"] <= 14
    assert int(res_tight["planets"][0]["fields_used"]) <= tight_fields


def test_co_polish_stock_perturbation_stability() -> None:
    """Top-2 seed polish keeps horizon net Starbases within <1% across large starting-stock swings."""
    uni_max = {"r1": 20, "r2": 18, "r6": 16, "r13": 14, "r14": 10, "r15": 3}
    params = {"horizon_years": 15, "horizon_objective": "net_ships", "teleporter_all_planets": True}
    nets: list[float] = []
    for stock in ((0, 0, 0, 0), (50_000_000, 30_000_000, 20_000_000, 10_000_000), (500_000_000, 0, 150_000_000, 0)):
        res = co.run_config_optimizer(
            _multi_colony_state(hub_res=stock, n_colonies=3), universe_research_max=uni_max, params=params
        )
        assert int(res["search"]["polished_seeds"]) == 2
        nets.append(float(res["summary"]["net_ships_built_over_horizon"]))
    best_net = max(nets)
    for net in nets:
        assert (best_net - net) / best_net < 0.01, f"stock spread too wide: {nets}"


def test_co_polish_legacy_steady_state_still_enforces_min_weapons_factory() -> None:
    """Legacy steady-state mode (`horizon_years=0`) keeps enforcing `min_weapons_factory_level` on all colonies."""
    state = _multi_colony_state(n_colonies=2)
    res = co.run_config_optimizer(
        state,
        universe_research_max={"r1": 14, "r2": 13, "r6": 12, "r13": 12, "r14": 6, "r15": 2},
        params={
            "horizon_years": 0,
            "teleporter_all_planets": False,
            "min_weapons_factory_level": 13,
            "catalogue_grid_size": 64,
            "catalogue_priority_steps": 2,
            "hill_climb_step_sizes": [1, 2],
            "ga_population_size": 8,
            "ga_generations": 3,
        },
    )
    assert res["search"].get("mode") != "horizon"
    for pl in res["planets"]:
        bmap = {row["key"]: int(row["target_level"]) for row in pl["buildings"]}
        assert bmap["b9"] >= 13


def test_co_polish_progress_cb_invoked_every_phase_and_aborts_cleanly() -> None:
    """`progress_cb` fires across seeds, pig-balance, polish, research, and prune, and aborts on cancel."""
    import pytest

    state = _multi_colony_state(n_colonies=2)
    uni_max = {"r1": 18, "r2": 18, "r6": 14, "r13": 14, "r14": 10, "r15": 3}
    params = {"horizon_years": 15, "horizon_objective": "net_ships", "teleporter_all_planets": True}

    seen_phases: set[str] = set()
    co.run_config_optimizer(
        state,
        universe_research_max=uni_max,
        params=params,
        progress_cb=lambda phase, _pct: seen_phases.add(phase),
    )
    assert {"horizon_seeds", "horizon_pig_balance", "horizon_polish", "horizon_research", "horizon_prune"}.issubset(
        seen_phases
    )

    class _Abort(RuntimeError):
        pass

    for target_phase in ("horizon_seeds", "horizon_pig_balance", "horizon_polish"):
        calls = 0

        def _cancel(phase: str, _pct: float, *, _t: str = target_phase) -> None:
            nonlocal calls
            calls += 1
            if phase == _t:
                raise _Abort(_t)

        with pytest.raises(_Abort, match=target_phase):
            co.run_config_optimizer(state, universe_research_max=uni_max, params=params, progress_cb=_cancel)
        assert calls >= 1
