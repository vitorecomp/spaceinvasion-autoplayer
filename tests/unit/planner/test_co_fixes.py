"""Unit tests for Commit 1 (`co-fixes`): pin clamp, edited-only lock default, b17 payback, and Hub 248/236 guard."""

from __future__ import annotations

import pytest

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.planner import ai as ai_mod
from backend.planner import config_optimizer as co
from backend.planner.ai._end_date import step_kept_under_end_date


def _planet(
    pid: int,
    coords: str,
    name: str,
    *,
    fields_max: int = 300,
    temp: int = 10,
    buildings: dict[str, int],
    res: tuple[int, int, int, int] = (5_000_000, 5_000_000, 5_000_000, 2_000_000),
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
        storage=Resources(1_000_000_000, 1_000_000_000, 1_000_000_000, 1_000_000_000),
        energy=EnergyBalance(produced=200_000, used=20_000),
        buildings=dict(buildings),
        ships={"s2": 10, "s10": 10, "s11": 10},
    )


def _fast_ga_params(**extra: object) -> dict[str, object]:
    base: dict[str, object] = {
        "horizon_years": None,
        "teleporter_all_planets": False,
        "catalogue_grid_size": 48,
        "catalogue_priority_steps": 2,
        "hill_climb_step_sizes": [1, 2],
        "ga_population_size": 8,
        "ga_generations": 3,
        "ga_random_seed": 20261126,
        "pad_generic_colonies": False,
        "central_planet_min_warehouse_level": 10,
    }
    base.update(extra)
    return base


def test_pin_clamp_never_undercuts_built_reserved_or_prereqs_and_trims_slack() -> None:
    """Stale whole-planet pin must never undercut built/reserved/prereq floors and trims only slack if over fields."""
    p1 = _planet(
        101,
        "02:100:04",
        "Hub",
        fields_max=300,
        buildings={"b1": 15, "b2": 15, "b3": 15, "b4": 12, "b5": 18, "b7": 12, "b8": 12, "b9": 6, "b10": 4},
    )
    # Colony has 262 max fields; live built includes b18=1, b17=2, b7=12 and reserved b10=8.
    p2 = _planet(
        102,
        "02:100:08",
        "TightColony",
        fields_max=262,
        buildings={
            "b1": 18,
            "b2": 16,
            "b3": 15,
            "b4": 12,
            "b5": 18,
            "b7": 12,
            "b9": 8,
            "b10": 6,
            "b11": 8,
            "b12": 8,
            "b13": 8,
            "b14": 8,
            "b17": 2,
            "b18": 1,
        },
    )
    state = GameState(
        universe_id=31,
        user_id=1,
        nickname="ClampTest",
        timestamp=1_700_000_000.0,
        planets=(p1, p2),
        active_planet_id=101,
        researches={"r1": 10, "r2": 12, "r3": 8, "r6": 10, "r13": 10, "r14": 1, "r15": 2},
        speedup_factor=4.0,
    )
    # Stale pin fills all 262 fields WITHOUT b18/b17 and with b10=4 (< built 6 & reserved 8).
    stale_pin = {
        "b1": 40,
        "b2": 40,
        "b3": 40,
        "b4": 36,
        "b5": 42,
        "b7": 12,
        "b9": 8,
        "b10": 4,
        "b11": 10,
        "b12": 10,
        "b13": 10,
        "b14": 10,
        "b17": 0,
        "b18": 0,
    }
    assert sum(stale_pin.values()) == 262
    res = co.run_config_optimizer(
        state,
        universe_research_max={"r1": 10, "r2": 12, "r3": 8, "r6": 10, "r13": 10, "r14": 1, "r15": 2},
        params=_fast_ga_params(
            max_planets=2,
            reserved_floors_by_planet={"102": {"b10": 8}},
            manual_planet_configs={"102": {"target_buildings": stale_pin, "auto_warehouses": False}},
        ),
    )
    p2_rec = res["planets"][1]
    assert p2_rec["fields_used_target"] <= 262
    bmap = {r["key"]: int(r["target_level"]) for r in p2_rec["buildings"]}
    assert bmap["b18"] >= 1
    assert bmap["b17"] >= 2
    assert bmap["b7"] >= 12
    assert bmap["b10"] >= 8
    for bk, built_lvl in p2.buildings.items():
        assert bmap.get(bk, 0) >= built_lvl, f"{bk} undercut built level {built_lvl}"


def test_update_planet_default_locks_only_edited_buildings_and_explicit_lock_pins_planet() -> None:
    """`apply_manual_planet_override` defaults to edited-buildings lock; whole-planet pin requires `lock_for_ga=True`."""
    p1 = _planet(
        201,
        "02:200:04",
        "Hub",
        fields_max=300,
        buildings={"b1": 14, "b2": 14, "b3": 12, "b4": 10, "b5": 16, "b7": 12, "b8": 12, "b9": 6, "b10": 2},
    )
    p2 = _planet(
        202,
        "02:200:08",
        "Colony",
        fields_max=300,
        buildings={"b1": 12, "b2": 10, "b3": 10, "b4": 8, "b5": 14, "b7": 12, "b9": 6, "b10": 2},
    )
    state = GameState(
        universe_id=31,
        user_id=1,
        nickname="LockTest",
        timestamp=1_700_000_000.0,
        planets=(p1, p2),
        active_planet_id=201,
        researches={"r1": 10, "r2": 12, "r3": 8, "r6": 10, "r13": 10, "r14": 1, "r15": 2},
        speedup_factor=4.0,
    )
    uni_max = {"r1": 10, "r2": 12, "r3": 8, "r6": 10, "r13": 10, "r14": 1, "r15": 2}
    # 1. Default lock_for_ga=False on a partial edit {"b18": 1} locks ONLY b18 (not mines).
    edited = co.apply_manual_planet_override(
        state,
        planet_id=202,
        target_buildings={"b18": 1},
        universe_research_max=uni_max,
        params=_fast_ga_params(max_planets=2),
    )
    pins = edited["meta_parameters"]["manual_planet_configs"]
    assert "202" in pins
    assert pins["202"]["lock_scope"] == "edited_buildings"
    assert pins["202"]["locked_buildings"] == ["b18"]
    assert pins["202"]["target_buildings"] == {"b18": 1}

    # Re-running optimizer preserves b18=1 (and prereq b17>=2, b7>=12) while freely optimizing mines above built!
    after_opt = co.run_config_optimizer(
        state,
        universe_research_max=uni_max,
        params=edited["meta_parameters"],
        previous_result=edited,
    )
    p2_blds = {r["key"]: int(r["target_level"]) for r in after_opt["planets"][1]["buildings"]}
    assert p2_blds["b18"] == 1
    assert p2_blds["b17"] >= 2
    assert p2_blds["b7"] >= 12
    assert sum(p2_blds.get(k, 0) for k in ("b1", "b2", "b3", "b4", "b5")) > sum(
        p2.buildings[k] for k in ("b1", "b2", "b3", "b4", "b5")
    )

    # 2. UI-style full building map changing ONLY b4 locks ONLY ["b4"] when lock_for_ga=False.
    full_modal_map = {r["key"]: int(r["target_level"]) for r in after_opt["planets"][1]["buildings"]}
    for bid in range(1, 22):
        full_modal_map.setdefault(f"b{bid}", 0)
    full_modal_map["b4"] = max(1, full_modal_map.get("b4", 8) - 1)
    edited_ui = co.apply_manual_planet_override(
        state,
        base_result=after_opt,
        planet_id=202,
        target_buildings=full_modal_map,
        lock_for_ga=False,
        universe_research_max=uni_max,
        params=after_opt["meta_parameters"],
    )
    ui_pin = edited_ui["meta_parameters"]["manual_planet_configs"]["202"]
    assert ui_pin["lock_scope"] == "edited_buildings"
    assert ui_pin["locked_buildings"] == ["b4", "b18"] or set(ui_pin["locked_buildings"]) == {"b4", "b18"}

    # 3. Explicit lock_for_ga=True pins the entire planet.
    whole_pin_res = co.apply_manual_planet_override(
        state,
        base_result=after_opt,
        planet_id=202,
        target_buildings={"b4": 15},
        lock_for_ga=True,
        universe_research_max=uni_max,
        params=after_opt["meta_parameters"],
    )
    whole_pin = whole_pin_res["meta_parameters"]["manual_planet_configs"]["202"]
    assert "lock_scope" not in whole_pin
    assert len(whole_pin["target_buildings"]) >= 18


def test_b18_target_preserves_colony_b17_payback_and_end_date_exemption() -> None:
    """Setting `b18>=1` in CO target must NOT strip colony `b17` from AI-Planner payback acceleration."""
    p1 = _planet(
        301,
        "02:300:01",
        "ColonyA",
        fields_max=300,
        buildings={
            "b1": 28,
            "b2": 26,
            "b3": 24,
            "b4": 22,
            "b5": 28,
            "b7": 12,
            "b9": 6,
            "b10": 6,
            "b11": 12,
            "b12": 12,
            "b13": 12,
            "b14": 10,
            "b17": 0,
            "b18": 0,
        },
        res=(50_000_000, 50_000_000, 50_000_000, 20_000_000),
    )
    state = GameState(
        universe_id=31,
        user_id=1,
        nickname="TeleB17",
        timestamp=1_700_000_000.0,
        planets=(p1,),
        active_planet_id=301,
        researches={"r1": 14, "r2": 14, "r14": 6},
        speedup_factor=1.0,
    )
    cfg = StrategyConfig(teleporter_pair_auto=False, ai_accelerator_payback_enabled=True)
    target_cfg = {
        "schema_version": 1,
        "planets": [
            {
                "planet_id": 301,
                "buildings": {
                    "b1": 34,
                    "b2": 32,
                    "b3": 30,
                    "b4": 28,
                    "b5": 33,
                    "b7": 12,
                    "b17": 2,
                    "b18": 1,
                },
            }
        ],
        "planned_research_levels": {"r1": 14, "r2": 14, "r14": 6},
    }
    prob = ai_mod.build_path_problem(
        state,
        target_cfg,
        expand_economy_beyond_targets=False,
        starbase_config=cfg,
        accelerator_payback_enabled=True,
    )
    b17_steps = [s for s in prob["steps"] if s["key"] == "b17"]
    assert len(b17_steps) == 2
    assert all(bool(s.get("is_teleporter_prereq")) for s in b17_steps)
    # end_date exemption remains intact
    for s in b17_steps:
        assert step_kept_under_end_date(s, rem_end_h=1.0, payback_window_days=14.0) is True

    sim = ai_mod.EmpirePathSimulator(
        prob,
        {"pig_iron": 0.0, "metal": 0.0, "kryptonite": 0.0, "spice": 0.0},
        valuation_mode="starbase",
        payback_window_hours=336.0,
    )
    for idx, step_dict in enumerate(prob["steps"]):
        if step_dict["key"] == "b17":
            assert sim.is_economy_step[idx] is True

    run = sim.run(ai_mod.PathStrategy("pb", rule="payback"))
    order_keys = [(sim.key[s], sim.level_to[s]) for s in run["order"]]
    assert ("b17", 1) in order_keys
    # b17 L1 should build BEFORE the last mine step (not dropped/deferred to end)
    b17_pos = order_keys.index(("b17", 1))
    mine_positions = [i for i, (k, _) in enumerate(order_keys) if k in ("b1", "b2", "b3", "b4")]
    assert mine_positions and b17_pos < max(mine_positions)


def test_hub_overfull_minimum_design_raises_actionable_diagnostic() -> None:
    """Overfull research Hub (`248/236`) fails with exact breakdown and remediation hints."""
    hub = _planet(
        401,
        "02:380:06",
        "Hub",
        fields_max=236,
        buildings={
            "b1": 28,
            "b2": 26,
            "b3": 26,
            "b4": 24,
            "b5": 29,
            "b7": 12,
            "b8": 14,
            "b9": 12,
            "b10": 10,
            "b11": 10,
            "b12": 11,
            "b13": 10,
            "b14": 10,
        },
    )
    assert sum(hub.buildings.values()) == 222
    state = GameState(
        universe_id=31,
        user_id=1,
        nickname="HubGuard",
        timestamp=1_700_000_000.0,
        planets=(hub,),
        active_planet_id=401,
        researches={"r1": 14, "r2": 14, "r6": 12},
        speedup_factor=4.0,
    )
    with pytest.raises(ValueError) as exc_info:
        co.run_config_optimizer(
            state,
            universe_research_max={"r1": 30, "r2": 28, "r6": 25},
            params=_fast_ga_params(
                max_planets=1,
                research_percent_of_universe_max=80.0,
                central_planet_min_warehouse_level=15,
            ),
        )
    msg = str(exc_info.value)
    assert "236 fields" in msg
    assert "live built=222" in msg
    assert "warehouses=" in msg
    assert "b11=L" in msg
    assert "research_percent_of_universe_max" in msg
    assert "horizon_years" in msg
