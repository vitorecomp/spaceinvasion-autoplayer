"""Comprehensive unit tests for orbital Solar cells (``s9``) across catalog, priority, CO, and AI-Planner."""

from __future__ import annotations

from dataclasses import replace
import math
import time
import unittest

from backend.core import catalog as game_data
from backend.core.config import StrategyConfig
from backend.core.model import (
    BuildingOffer,
    EnergyBalance,
    GameState,
    PlanetState,
    PlannedAction,
    QueueJob,
    Resources,
    UnitOffer,
)
from backend.core.ship_timing import max_ship_order_quantity_48h
from backend.planner import ai as ap
from backend.planner import config_optimizer as co
from backend.planner import starbase_program
from backend.planner.ai._solar_ai import add_solar_ship_steps
from backend.planner.heuristics import (
    compute_raid_cargo_target,
    effective_building_levels_and_energy,
    filter_shipyard_actions_by_spare_budget,
    plan_actions,
    plan_interplanet_transports,
    planet_next_build_reserve,
)
from backend.planner.heuristics._queues import queued_solar_cells_for_planet
from backend.runtime.bridge._plan_helpers import extract_ai_resource_targets


def _planet(
    pid: int,
    coords: str,
    name: str,
    *,
    temperature: int = 0,
    fields_max: int = 250,
    buildings: dict[str, int] | None = None,
    ships: dict[str, int] | None = None,
    energy: EnergyBalance | None = None,
    resources: Resources | None = None,
    storage: Resources | None = None,
    ship_offers: tuple[UnitOffer, ...] = (),
    building_offers: tuple[BuildingOffer, ...] = (),
) -> PlanetState:
    bmap = dict(
        buildings
        or {
            "b1": 24,
            "b2": 16,
            "b3": 22,
            "b4": 20,
            "b5": 19,
            "b7": 5,
            "b9": 1,
            "b11": 8,
            "b12": 8,
            "b13": 8,
            "b14": 8,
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
        storage=storage or Resources(20_000_000, 20_000_000, 20_000_000, 20_000_000),
        energy=energy or EnergyBalance(produced=4000, used=4000),
        buildings=bmap,
        ships=dict(ships or {}),
        ship_offers=ship_offers,
        building_offers=building_offers,
    )


def _state(
    planets: tuple[PlanetState, ...],
    *,
    active_planet_id: int | None = 1,
    researches: dict[str, int] | None = None,
    active_queues: tuple[QueueJob, ...] = (),
    timestamp: float = 1_700_000_000.0,
) -> GameState:
    return GameState(
        universe_id=1,
        user_id=100,
        nickname="Tester",
        timestamp=timestamp,
        planets=planets,
        active_planet_id=active_planet_id,
        researches=dict(researches or {}),
        active_queues=active_queues,
        speedup_factor=1.0,
    )


def _solar_offer(*, can_build: bool = True, owned: int = 0) -> UnitOffer:
    return UnitOffer(
        unit_type="ship",
        unit_id=9,
        name="Solar cells",
        owned=owned,
        cost=Resources(0, 2000, 200, 400),
        can_build=can_build,
    )


def _fusion_offer(level: int, *, can_build: bool = True) -> BuildingOffer:
    nxt = level + 1
    c = game_data.building_cost(5, nxt)
    return BuildingOffer(
        building_id=5,
        name="Fusion plant",
        current_level=level,
        target_level=nxt,
        cost=Resources(c["pig_iron"], c["metal"], c["kryptonite"], c["spice"]),
        can_build=can_build,
        status_text="",
    )


def _wf_offer(*, can_build: bool = True) -> BuildingOffer:
    c = game_data.building_cost(9, 1)
    return BuildingOffer(
        building_id=9,
        name="Weapons factory",
        current_level=0,
        target_level=1,
        cost=Resources(c["pig_iron"], c["metal"], c["kryptonite"], c["spice"]),
        can_build=can_build,
        status_text="",
    )


def _fast_co_params(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "catalogue_grid_size": 256,
        "catalogue_priority_steps": 2,
        "ga_population_size": 16,
        "ga_generations": 15,
        "ga_random_seed": 20261123,
        "central_planet_min_warehouse_level": 6,
    }
    base.update(overrides)
    return base


class SolarCatalogAndPriorityTests(unittest.TestCase):
    def test_catalog_costs_crossovers_and_mode_precedence(self) -> None:
        self.assertEqual(game_data.solar_cell_cost(), {"pig_iron": 0, "metal": 2000, "kryptonite": 200, "spice": 400})
        self.assertAlmostEqual(game_data.solar_cell_spice_eq(), 2000.0 / 2.5 + 200.0 / 3.0 + 400.0, places=9)
        self.assertEqual(
            game_data.weapons_factory_unlock_cost(), {"pig_iron": 300, "metal": 200, "kryptonite": 0, "spice": 350}
        )
        self.assertAlmostEqual(game_data.spice_equivalent(game_data.weapons_factory_unlock_cost()), 480.0, places=9)

        e_neg40_r0 = game_data.solar_cell_energy_per_unit(-40, 0)
        e_0_r0 = game_data.solar_cell_energy_per_unit(0, 0)
        e_80_r0 = game_data.solar_cell_energy_per_unit(80, 0)
        self.assertLess(e_neg40_r0, e_0_r0)
        self.assertLess(e_0_r0, e_80_r0)
        self.assertAlmostEqual(game_data.solar_cell_energy_per_unit(0, 12), e_0_r0 * 1.12, places=9)

        self.assertEqual(game_data.solar_crossover_fusion_level(-40, 0), 21)
        self.assertEqual(game_data.solar_crossover_fusion_level(0, 0), 19)
        self.assertEqual(game_data.solar_crossover_fusion_level(80, 0), 17)
        self.assertEqual(game_data.solar_crossover_fusion_level(80, 0, include_weapons_factory_unlock=True), 18)

        self.assertFalse(game_data.compare_solar_vs_fusion(0, 5, 0).solar_wins)
        cmp_80_16_nowf = game_data.compare_solar_vs_fusion(80, 16, 0, include_weapons_factory_unlock=False)
        cmp_80_16_wf = game_data.compare_solar_vs_fusion(80, 16, 0, include_weapons_factory_unlock=True)
        self.assertTrue(cmp_80_16_nowf.solar_wins)
        self.assertFalse(cmp_80_16_wf.solar_wins)

        cfg_off = StrategyConfig(solar_cells_mode="off", solar_cells_trial_planet_id=1, forbid_planetary_solar=True)
        cfg_trial = StrategyConfig(solar_cells_mode="trial", solar_cells_trial_planet_id=1, forbid_planetary_solar=True)
        cfg_all = StrategyConfig(solar_cells_mode="all", solar_cells_trial_planet_id=99, forbid_planetary_solar=True)
        self.assertFalse(game_data.solar_cells_planet_enabled(cfg_off, 1))
        self.assertTrue(game_data.solar_cells_planet_enabled(cfg_trial, 1))
        self.assertFalse(game_data.solar_cells_planet_enabled(cfg_trial, 2))
        self.assertTrue(game_data.solar_cells_planet_enabled(cfg_all, 2))

    def test_priority_mode_batches_trial_vs_fusion_fallback_and_wf_unlock(self) -> None:
        p1 = _planet(
            1,
            "1:1:1",
            "Trial",
            temperature=0,
            energy=EnergyBalance(produced=4000, used=4800),
            ship_offers=(_solar_offer(),),
            building_offers=(_fusion_offer(19),),
        )
        p2 = _planet(
            2,
            "1:2:1",
            "Control",
            temperature=0,
            energy=EnergyBalance(produced=4000, used=4800),
            ship_offers=(_solar_offer(),),
            building_offers=(_fusion_offer(19),),
        )
        cfg = StrategyConfig(
            planner_mode="priority",
            solar_cells_mode="trial",
            solar_cells_trial_planet_id=1,
            forbid_planetary_solar=True,
            allow_shipyard=True,
            allow_research=False,
            allow_transport=False,
            allow_raids=False,
            allow_colonize=False,
            allow_galaxy_scan=False,
        )
        actions = plan_actions(_state((p1, p2), researches={"r2": 0}), config=cfg)

        p1_solar = [a for a in actions if a.planet_id == 1 and a.kind == "BUILD_SHIP" and a.target_id == 9]
        p2_fusion = [a for a in actions if a.planet_id == 2 and a.kind == "BUILD" and a.target_id == 5]
        p2_solar = [a for a in actions if a.planet_id == 2 and a.kind == "BUILD_SHIP" and a.target_id == 9]
        self.assertEqual(len(p1_solar), 1)
        self.assertGreater(int(p1_solar[0].target_level or 0), 1)
        self.assertIn("Solar cells", p1_solar[0].reason)
        self.assertIn("Spice-eq", p1_solar[0].reason)
        self.assertTrue(p2_fusion)
        self.assertEqual(p2_solar, [])

        # Missing b9 above crossover unlocks b9 1, and when b5=5 early it refuses b9 1.
        p_nob9 = _planet(
            1,
            "1:1:1",
            "TrialNoWF",
            temperature=0,
            buildings={"b1": 24, "b2": 16, "b3": 22, "b4": 20, "b5": 19, "b7": 3, "b9": 0, "b11": 8},
            energy=EnergyBalance(produced=4000, used=4800),
            building_offers=(_wf_offer(), _fusion_offer(19)),
        )
        acts_unlock = plan_actions(_state((p_nob9,), researches={"r2": 1}), config=cfg)
        self.assertTrue(any(a.kind == "BUILD" and a.target_id == 9 and a.target_level == 1 for a in acts_unlock))

        p_early = _planet(
            1,
            "1:1:1",
            "Early",
            temperature=0,
            buildings={"b1": 10, "b2": 6, "b3": 10, "b4": 8, "b5": 5, "b7": 3, "b9": 0, "b11": 4},
            energy=EnergyBalance(produced=100, used=300),
            building_offers=(_wf_offer(), _fusion_offer(5)),
        )
        acts_early = plan_actions(_state((p_early,), researches={"r2": 1}), config=cfg)
        self.assertFalse(any(a.target_id == 9 for a in acts_early))
        self.assertTrue(any(a.kind == "BUILD" and a.target_id == 5 for a in acts_early))

    def test_queue_dedup_hybrid_budget_exemption_and_battle_loss(self) -> None:
        now_ts = time.time()
        p1 = _planet(
            1,
            "1:1:1",
            "Trial",
            temperature=0,
            buildings={"b1": 24, "b2": 16, "b3": 22, "b4": 20, "b5": 19, "b7": 3, "b9": 1, "b11": 8},
            ships={"s9": 10},
            energy=EnergyBalance(produced=4000, used=4500),
            ship_offers=(_solar_offer(owned=10),),
        )
        q_ship = QueueJob(category="ship", name="15x Solar cells", finish_ts=now_ts + 600, origin_coords="1:1:1")
        q_expired = QueueJob(category="shipyard", name="50x Solar cells", finish_ts=now_ts - 5, origin_coords="1:1:1")
        q_fleet = QueueJob(
            category="fleet",
            detail="Weapons factory",
            name="Solar cells (20)",
            finish_ts=now_ts + 800,
            origin_coords="1:1:1",
        )
        state_q = _state((p1,), active_queues=(q_ship, q_expired, q_fleet), researches={"r2": 0}, timestamp=now_ts)
        self.assertEqual(queued_solar_cells_for_planet(state_q, p1, is_active_planet=True), 35)
        _, proj_net = effective_building_levels_and_energy(state_q, p1, is_active_planet=True)
        self.assertGreater(proj_net, 0)

        cfg = StrategyConfig(
            planner_mode="priority",
            solar_cells_mode="trial",
            solar_cells_trial_planet_id=1,
            forbid_planetary_solar=True,
            allow_shipyard=True,
            allow_research=False,
            allow_transport=False,
            allow_raids=False,
            allow_colonize=False,
            allow_galaxy_scan=False,
        )
        acts_q = plan_actions(state_q, config=cfg)
        self.assertEqual([a for a in acts_q if a.kind == "BUILD_SHIP" and a.target_id == 9], [])

        # Zero spare budget in hybrid filter still preserves P1 BUILD_SHIP s9.
        p1_bare = _planet(
            1, "1:1:1", "Trial", energy=EnergyBalance(produced=4000, used=4600), ship_offers=(_solar_offer(),)
        )
        st_bare = _state((p1_bare,), researches={"r2": 0})
        acts_bare = plan_actions(st_bare, config=cfg)
        kept = filter_shipyard_actions_by_spare_budget(
            st_bare,
            acts_bare,
            {"free_after_reserve": {"pig_iron": 0, "metal": 0, "kryptonite": 0, "spice": 0}, "reserve_active": True},
        )
        self.assertTrue(any(a.kind == "BUILD_SHIP" and a.target_id == 9 and a.priority == "P1" for a in kept))

        # Battle loss reduces stationed s9 & energy, triggering automatic P1 replenishment.
        p_lost = _planet(
            1,
            "1:1:1",
            "Trial",
            ships={"s9": 2},
            energy=EnergyBalance(produced=4050, used=4500),
            ship_offers=(_solar_offer(owned=2),),
        )
        acts_lost = plan_actions(_state((p_lost,), researches={"r2": 0}), config=cfg)
        replenish = [a for a in acts_lost if a.kind == "BUILD_SHIP" and a.target_id == 9 and a.priority == "P1"]
        self.assertEqual(len(replenish), 1)
        self.assertGreaterEqual(
            int(replenish[0].target_level or 0), math.ceil(450.0 / game_data.solar_cell_energy_per_unit(0, 0))
        )


class SolarOptimizerAndAiTests(unittest.TestCase):
    def test_co_off_vs_trial_virtual_solar_and_max_cap(self) -> None:
        self.assertFalse(any(k.startswith("solar_") for k in co.DEFAULT_CONFIG_OPTIMIZER_PARAMS))
        bmap = {
            "b1": 24,
            "b2": 14,
            "b3": 22,
            "b4": 20,
            "b5": 19,
            "b7": 5,
            "b9": 1,
            "b11": 10,
            "b12": 10,
            "b13": 10,
            "b14": 10,
        }
        p_trial = _planet(1, "1:1:1", "Trial", temperature=0, fields_max=250, buildings=bmap)
        p_ctrl = _planet(2, "1:2:1", "Control", temperature=0, fields_max=250, buildings=bmap)
        st = _state((p_trial, p_ctrl), researches={f"r{i}": 10 for i in range(1, 16)})

        res_off = co.run_config_optimizer(st, params=_fast_co_params())
        self.assertFalse(any(k.startswith("solar_") for k in res_off["meta_parameters"]))

        res_trial = co.run_config_optimizer(
            st,
            params=_fast_co_params(
                solar_cells_mode="trial", solar_cells_trial_planet_id=1, solar_cells_max_per_planet=5000
            ),
        )
        t_cfg = res_trial["planets"]
        trial_entry = next(p for p in t_cfg if p["planet_id"] == 1)
        ctrl_entry = next(p for p in t_cfg if p["planet_id"] == 2)
        trial_b5 = next(int(b["target_level"]) for b in trial_entry["buildings"] if b["key"] == "b5")
        ctrl_b5 = next(int(b["target_level"]) for b in ctrl_entry["buildings"] if b["key"] == "b5")
        self.assertEqual(trial_b5, 19)
        self.assertGreater(int(trial_entry.get("solar_cells", 0)), 0)
        self.assertEqual(int(ctrl_entry.get("solar_cells", 0)), 0)
        self.assertGreater(ctrl_b5, trial_b5)

        # Tiny max_per_planet cap caps solar_cells and lets Fusion b5 handle residual need.
        res_capped = co.run_config_optimizer(
            st,
            params=_fast_co_params(
                solar_cells_mode="trial", solar_cells_trial_planet_id=1, solar_cells_max_per_planet=2
            ),
        )
        capped_entry = next(p for p in res_capped["planets"] if p["planet_id"] == 1)
        capped_b5 = next(int(b["target_level"]) for b in capped_entry["buildings"] if b["key"] == "b5")
        self.assertLessEqual(int(capped_entry.get("solar_cells", 0)), 2)
        self.assertGreater(capped_b5, 19)

    def test_ai_planner_reconcile_dedup_battle_loss_and_delivery(self) -> None:
        self.assertFalse(any(k.startswith("solar_") for k in ap.DEFAULT_AI_PLANNER_PARAMS))
        bmap = {
            "b1": 20,
            "b2": 12,
            "b3": 18,
            "b4": 16,
            "b5": 18,
            "b7": 5,
            "b9": 1,
            "b11": 10,
            "b12": 10,
            "b13": 10,
            "b14": 10,
        }
        p_trial = _planet(
            1,
            "1:1:1",
            "Trial",
            temperature=0,
            buildings=bmap,
            energy=EnergyBalance(produced=2500, used=2400),
            resources=Resources(1_000_000, 1_000_000, 1_000_000, 1_000_000),
        )
        p_donor = _planet(
            2,
            "1:2:1",
            "Donor",
            temperature=0,
            buildings=bmap,
            ships={"s3": 20},
            resources=Resources(10_000_000, 10_000_000, 10_000_000, 10_000_000),
        )
        common_targets = [
            {"key": "b1", "target_level": 24},
            {"key": "b2", "target_level": 16},
            {"key": "b3", "target_level": 24},
            {"key": "b4", "target_level": 22},
            {"key": "b5", "target_level": 22},
            {"key": "b9", "target_level": 1},
            {"key": "b11", "target_level": 10},
            {"key": "b12", "target_level": 10},
            {"key": "b13", "target_level": 10},
            {"key": "b14", "target_level": 10},
        ]
        target_cfg = {
            "schema_version": 1,
            "inputs": {"universe_speedup_factor": 5.0},
            "planned_research_levels": {f"r{i}": 4 for i in range(1, 16)},
            "planets": [
                {
                    "slot": 1,
                    "slot_index": 1,
                    "planet_id": 1,
                    "coords": "1:1:1",
                    "name": "Trial",
                    "is_central_planet": True,
                    "pays_for_research": True,
                    "temperature": 0,
                    "temperature_c": 0,
                    "fields_max": 250,
                    "buildings": list(common_targets),
                },
                {
                    "slot": 2,
                    "slot_index": 2,
                    "planet_id": 2,
                    "coords": "1:2:1",
                    "name": "Donor",
                    "temperature": 0,
                    "temperature_c": 0,
                    "fields_max": 250,
                    "buildings": list(common_targets),
                },
            ],
        }
        st = _state((p_trial, p_donor), researches={f"r{i}": 4 for i in range(1, 16)})
        plan_res = ap.run_ai_planner(
            st,
            target_cfg,
            params={
                "path_max_steps": 60,
                "solar_cells_mode": "trial",
                "solar_cells_trial_planet_id": 1,
                "solar_vs_fusion_cost_ratio": 0.5,
                "solar_cells_max_per_planet": 500,
                "planner_valuation": "merchant",
                "payback_window_days": 0.0,
            },
        )
        steps = plan_res["steps"]
        s9_steps = [s for s in steps if s.get("kind") == "SHIPS" and s.get("entity_key") == "s9"]
        self.assertTrue(s9_steps)
        self.assertTrue(all(int(s.get("planet_id") or 0) == 1 for s in s9_steps))
        self.assertFalse(
            any(
                int(s.get("planet_id") or 0) == 1
                and s.get("entity_key") == "b5"
                and int(s.get("target_level") or 0) >= 20
                for s in steps
            )
        )
        self.assertTrue(
            any(
                int(s.get("planet_id") or 0) == 2
                and s.get("entity_key") == "b5"
                and int(s.get("target_level") or 0) >= 20
                for s in steps
            )
        )

        # Poor trial colony reconciles waiting BUILD_SHIP s9 + concurrent BUILD + transport delivery.
        p_poor = _planet(
            1,
            "1:1:1",
            "Trial",
            temperature=0,
            buildings=bmap,
            resources=Resources(500_000, 10_000, 10_000, 100),
            ship_offers=(_solar_offer(can_build=False),),
            building_offers=(
                BuildingOffer(
                    building_id=2,
                    name="Blast furnace",
                    current_level=12,
                    target_level=13,
                    cost=Resources(10_000, 5_000, 2_000, 0),
                    can_build=True,
                    status_text="",
                ),
            ),
        )
        st_poor = _state((p_poor, p_donor), researches={f"r{i}": 4 for i in range(1, 16)})
        cfg = StrategyConfig(
            planner_mode="ai_planner",
            solar_cells_mode="trial",
            solar_cells_trial_planet_id=1,
            colony_escape_reserve_max_per_planet=0,
            allow_shipyard=True,
            allow_transport=True,
            allow_raids=False,
            allow_colonize=False,
            allow_galaxy_scan=False,
        )
        ai_acts, _ = ap.reconcile_live_ai_actions(st_poor, plan_res, config=cfg)
        ship_acts = [a for a in ai_acts if a.kind == "BUILD_SHIP" and a.target_id == 9]
        build_acts = [a for a in ai_acts if a.planet_id == 1 and a.kind == "BUILD"]
        self.assertEqual(len(ship_acts), 1)
        self.assertTrue(build_acts)
        self.assertFalse(ship_acts[0].executable_now)
        self.assertIn("AI-Planner #", ship_acts[0].reason)

        reserved, prio_needs = extract_ai_resource_targets(ai_acts)
        self.assertGreater(reserved.metal, 2000)
        self.assertIn(1, prio_needs)
        needs = ap.compute_early_transport_needs(st_poor, plan_res, ai_acts, config=cfg)
        self.assertIn(1, needs)
        self.assertGreater(int(needs[1]["metal"]), 0)
        tr_acts = plan_interplanet_transports(
            st_poor,
            cfg,
            ai_acts,
            priority_resource_need=needs,
        )
        self.assertTrue(any(a.kind == "TRANSPORT" and a.planet_id == 2 for a in tr_acts))

        now_ts = time.time()
        q_s9 = QueueJob(
            category="ship",
            name=f"{ship_acts[0].target_level}x Solar cells",
            finish_ts=now_ts + 500,
            origin_coords="1:1:1",
        )
        st_q = _state(
            (p_trial, p_donor),
            active_queues=(q_s9,),
            researches={f"r{i}": 4 for i in range(1, 16)},
            timestamp=now_ts,
        )
        q_acts, _ = ap.reconcile_live_ai_actions(st_q, plan_res, config=cfg)
        self.assertEqual([a for a in q_acts if a.kind == "BUILD_SHIP" and a.target_id == 9], [])

        # Battle loss dropping stationed s9 below cum_target re-emits replacement batch.
        p_battle_loss = _planet(
            1, "1:1:1", "Trial", temperature=0, buildings=bmap, ships={"s9": 10}, ship_offers=(_solar_offer(owned=10),)
        )
        loss_acts, _ = ap.reconcile_live_ai_actions(
            _state((p_battle_loss, p_donor), researches={f"r{i}": 4 for i in range(1, 16)}), plan_res, config=cfg
        )
        loss_ship = [a for a in loss_acts if a.kind == "BUILD_SHIP" and a.target_id == 9]
        self.assertEqual(len(loss_ship), 1)
        self.assertEqual(loss_ship[0].target_level, int(ship_acts[0].target_level or 0) - 10)

    def test_ai_b9_prereq_unlock_and_early_ship_delivery(self) -> None:
        bmap_nob9 = {
            "b1": 20,
            "b2": 12,
            "b3": 18,
            "b4": 16,
            "b5": 18,
            "b7": 3,
            "b9": 0,
            "b11": 10,
            "b12": 10,
            "b13": 10,
            "b14": 10,
        }
        p_trial = _planet(
            1, "1:1:1", "Trial", temperature=0, buildings=bmap_nob9, resources=Resources(500_000, 100, 100, 100)
        )
        p_donor = _planet(
            2,
            "1:2:1",
            "Donor",
            temperature=0,
            buildings={**bmap_nob9, "b9": 1},
            ships={"s3": 20},
            resources=Resources(10_000_000, 10_000_000, 10_000_000, 10_000_000),
        )
        tcfg = {
            "schema_version": 1,
            "inputs": {"universe_speedup_factor": 5.0},
            "planned_research_levels": {f"r{i}": 4 for i in range(1, 16)},
            "planets": [
                {
                    "slot": 1,
                    "slot_index": 1,
                    "planet_id": 1,
                    "coords": "1:1:1",
                    "name": "Trial",
                    "is_central_planet": True,
                    "pays_for_research": True,
                    "temperature": 0,
                    "temperature_c": 0,
                    "fields_max": 250,
                    "buildings": [
                        {"key": "b1", "target_level": 24},
                        {"key": "b2", "target_level": 16},
                        {"key": "b3", "target_level": 24},
                        {"key": "b4", "target_level": 22},
                        {"key": "b5", "target_level": 22},
                        {"key": "b7", "target_level": 3},
                        {"key": "b11", "target_level": 10},
                        {"key": "b12", "target_level": 10},
                        {"key": "b13", "target_level": 10},
                        {"key": "b14", "target_level": 10},
                    ],
                },
            ],
        }
        st = _state((p_trial, p_donor), researches={f"r{i}": 4 for i in range(1, 16)})
        plan_res = ap.run_ai_planner(
            st,
            tcfg,
            params={
                "path_max_steps": 60,
                "solar_cells_mode": "trial",
                "solar_cells_trial_planet_id": 1,
                "solar_cells_max_per_planet": 500,
                "planner_valuation": "merchant",
                "payback_window_days": 0.0,
            },
        )
        steps = plan_res["steps"]
        b9_idx = next(i for i, s in enumerate(steps) if s.get("entity_key") == "b9")
        s9_idx = next(i for i, s in enumerate(steps) if s.get("kind") == "SHIPS" and s.get("entity_key") == "s9")
        self.assertLess(b9_idx, s9_idx)

        # While b9 L1 is in construction, reconcile emits waiting BUILD_SHIP s9 and early transport pre-ships s9 cost.
        now_ts = time.time()
        q_b9 = QueueJob(
            category="building",
            name="Weapons factory (Level 1)",
            building_id=9,
            target_level=1,
            remaining_seconds=30.0,
            finish_ts=now_ts + 30.0,
            origin_coords="1:1:1",
        )
        st_b9 = _state(
            (p_trial, p_donor), active_queues=(q_b9,), researches={f"r{i}": 4 for i in range(1, 16)}, timestamp=now_ts
        )
        cfg = StrategyConfig(planner_mode="ai_planner", solar_cells_mode="trial", solar_cells_trial_planet_id=1)
        acts_b9, _ = ap.reconcile_live_ai_actions(st_b9, plan_res, config=cfg)
        s9_wait = [a for a in acts_b9 if a.kind == "BUILD_SHIP" and a.target_id == 9]
        self.assertEqual(len(s9_wait), 1)
        self.assertFalse(s9_wait[0].executable_now)
        self.assertIn("Weapons factory L1 in construction", s9_wait[0].reason)
        early_needs = ap.compute_early_transport_needs(st_b9, plan_res, acts_b9, config=cfg)
        self.assertIn(1, early_needs)
        self.assertGreater(int(early_needs[1]["metal"]), 0)

    def test_48h_shipyard_clamp_caps_solar_batches(self) -> None:
        max_48h = max_ship_order_quantity_48h(9, wf_level=1, micro_level=0, speedup=1.0)
        assert max_48h is not None
        p_cold = _planet(
            1,
            "1:1:1",
            "Cold",
            temperature=-40,
            buildings={
                "b1": 15,
                "b2": 10,
                "b3": 15,
                "b4": 10,
                "b5": 22,
                "b7": 3,
                "b9": 1,
                "b10": 3,
                "b11": 20,
                "b12": 20,
                "b13": 20,
                "b14": 20,
            },
            energy=EnergyBalance(produced=100, used=4500),
            resources=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
            storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
            ship_offers=(_solar_offer(),),
        )
        cfg_prio = StrategyConfig(
            planner_mode="priority", max_planets=1, solar_cells_mode="all", solar_cells_max_per_planet=500
        )
        acts_prio = plan_actions(_state((p_cold,), researches={"r2": 0, "r3": 1}), config=cfg_prio)
        s9_prio = [a for a in acts_prio if a.kind == "BUILD_SHIP" and a.target_id == 9]
        self.assertEqual(len(s9_prio), 1)
        self.assertEqual(s9_prio[0].target_level, max_48h)

        # AI-Planner problem steps + live reconcile + early transport all cap to max_48h.
        steps_out: list[dict[str, object]] = []
        add_solar_ship_steps(
            steps_out,
            [
                {
                    "planet_id": 1,
                    "coords": "1:1:1",
                    "solar_cells": 0,
                    "queued_solar_cells": 0,
                    "solar_batch_hint": 500,
                    "missing_ships": {"s9": 500},
                    "target_levels": {"b9": 1, "b11": 20, "b12": 20, "b13": 20, "b14": 20},
                }
            ],
            append_step_fn=lambda lst, step, _cost: lst.append(step),
            speedup=1.0,
        )
        self.assertTrue(all(int(st["level_to"]) <= max_48h for st in steps_out))
        self.assertEqual(sum(int(st["level_to"]) for st in steps_out), 500)

        p_short = replace(p_cold, resources=Resources(0, 0, 0, 0))
        p_donor = _planet(2, "1:2:1", "Donor", ships={"s3": 20})
        st_ai = _state((p_short, p_donor), researches={"r2": 0, "r3": 1})
        oversized_plan = {
            "steps": [{"seq": 1, "kind": "SHIPS", "planet_id": 1, "entity_key": "s9", "target_level": max_48h + 80}]
        }
        cfg_ai = StrategyConfig(
            planner_mode="ai_planner", max_planets=2, solar_cells_mode="all", solar_cells_max_per_planet=500
        )
        acts_ai, _ = ap.reconcile_live_ai_actions(st_ai, oversized_plan, config=cfg_ai)
        s9_ai = [a for a in acts_ai if a.kind == "BUILD_SHIP" and a.target_id == 9]
        self.assertEqual(len(s9_ai), 1)
        self.assertEqual(s9_ai[0].target_level, max_48h)
        unit_cost = game_data.solar_cell_cost()
        early = ap.compute_early_transport_needs(st_ai, oversized_plan, [], config=cfg_ai)
        self.assertIn(1, early)
        self.assertIn(f"{max_48h}x Solar cells", str(early[1].get("label", "")))
        self.assertGreater(int(early[1]["metal"]), 0)
        self.assertLessEqual(int(early[1]["metal"]), int(unit_cost["metal"]) * max_48h)

    def test_starbase_program_build_and_p1_solar_ship_do_not_block_each_other(self) -> None:
        wf_offer = BuildingOffer(9, "Weapons factory", 8, 9, Resources(0, 50_000, 25_000, 0), True, "Build")
        bmap = {"b1": 24, "b2": 16, "b3": 22, "b4": 20, "b5": 19, "b7": 5, "b8": 10, "b9": 8, "b10": 3}
        hub = _planet(
            1,
            "1:1:1",
            "Hub",
            temperature=0,
            buildings=bmap,
            energy=EnergyBalance(produced=3800, used=4000),
            resources=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
            building_offers=(wf_offer,),
            ship_offers=(_solar_offer(),),
        )
        col = _planet(2, "1:2:1", "Colony", buildings=bmap)
        res = {"r2": 10, "r3": 10, "r6": 10, "r13": 10, "r15": 2}
        cfg_prio = StrategyConfig(planner_mode="priority", max_planets=2, solar_cells_mode="all")

        # Both executable simultaneously in priority mode (building queue vs shipyard queue).
        prio_acts = plan_actions(_state((hub, col), researches=res), config=cfg_prio)
        sb_build = [a for a in prio_acts if a.kind == "BUILD" and a.target_id == 9 and "Starbase program:" in a.reason]
        s9_ship = [a for a in prio_acts if a.kind == "BUILD_SHIP" and a.target_id == 9 and a.priority == "P1"]
        self.assertTrue(sb_build and sb_build[0].executable_now)
        self.assertTrue(s9_ship and s9_ship[0].executable_now)

        # Building queue busy (b9 -> 9) does NOT block P1 BUILD_SHIP s9; shipyard queue (s9) does NOT block b9 BUILD.
        q_b9 = QueueJob(
            category="building", name="Weapons factory (Level 9)", building_id=9, target_level=9, origin_coords="1:1:1"
        )
        prio_bq = plan_actions(_state((hub, col), researches=res, active_queues=(q_b9,)), config=cfg_prio)
        self.assertTrue(any(a.kind == "BUILD_SHIP" and a.target_id == 9 and a.executable_now for a in prio_bq))

        q_s9 = QueueJob(category="ship", name="10x Solar cells", origin_coords="1:1:1")
        prio_sq = plan_actions(_state((hub, col), researches=res, active_queues=(q_s9,)), config=cfg_prio)
        self.assertTrue(
            any(
                a.kind == "BUILD" and a.target_id == 9 and "Starbase program:" in a.reason and a.executable_now
                for a in prio_sq
            )
        )

        # Both executable simultaneously in AI mode (starbase b9 BUILD + SHIPS s9).
        cfg_ai = StrategyConfig(planner_mode="ai_planner", max_planets=2, solar_cells_mode="all")
        step_plan = {"steps": [{"seq": 1, "kind": "SHIPS", "planet_id": 1, "entity_key": "s9", "target_level": 20}]}
        ai_acts, _ = ap.reconcile_live_ai_actions(_state((hub, col), researches=res), step_plan, config=cfg_ai)
        self.assertTrue(
            any(
                a.kind == "BUILD" and a.target_id == 9 and "Starbase program:" in a.reason and a.executable_now
                for a in ai_acts
            )
        )
        self.assertTrue(
            any(
                a.kind == "BUILD_SHIP" and a.target_id == 9 and a.target_level == 20 and a.executable_now
                for a in ai_acts
            )
        )

        ai_bq, _ = ap.reconcile_live_ai_actions(
            _state((hub, col), researches=res, active_queues=(q_b9,)), step_plan, config=cfg_ai
        )
        self.assertTrue(any(a.kind == "BUILD_SHIP" and a.target_id == 9 and a.executable_now for a in ai_bq))

        ai_sq, _ = ap.reconcile_live_ai_actions(
            _state((hub, col), researches=res, active_queues=(q_s9,)), step_plan, config=cfg_ai
        )
        self.assertTrue(
            any(
                a.kind == "BUILD" and a.target_id == 9 and "Starbase program:" in a.reason and a.executable_now
                for a in ai_sq
            )
        )

    def test_solar_batches_reserved_in_raid_cargo_and_starbase_sink_only_when_p1(self) -> None:
        s9_unit = Resources(0, 1_000, 1_500, 500)
        p1_s9 = PlannedAction(
            "P1",
            "BUILD_SHIP",
            1,
            "1:1:1",
            target_id=9,
            target_name="Solar cells",
            target_level=20,
            cost=s9_unit,
            reason="Solar power",
            executable_now=True,
        )
        p2_s9 = PlannedAction(
            "P2",
            "BUILD_SHIP",
            1,
            "1:1:1",
            target_id=9,
            target_name="Solar cells",
            target_level=20,
            cost=s9_unit,
            reason="Fleet target s9",
            executable_now=True,
        )
        hub_mine = PlannedAction(
            "P2",
            "BUILD",
            1,
            "1:1:1",
            target_id=1,
            target_name="Pig iron mine",
            target_level=25,
            cost=Resources(0, 100_000, 50_000, 0),
            reason="Mine ROI",
            executable_now=True,
        )
        bmap = {"b1": 24, "b2": 16, "b3": 22, "b4": 20, "b5": 19, "b7": 5, "b8": 10, "b9": 13, "b10": 8}
        res = {"r2": 10, "r4": 8, "r5": 8, "r6": 10, "r13": 10, "r15": 2}
        # Hub has 3.01M M / 2.02M K / 505k S -> enough for 1 s16 (3M/2M/500k) UNTIL P1 20x s9 (20k/30k/10k) is reserved!
        hub = _planet(
            1,
            "1:1:1",
            "Hub",
            buildings=bmap,
            ships={"s16": 3},
            resources=Resources(100_000, 3_010_000, 2_020_000, 505_000),
        )
        cfg = StrategyConfig(planner_mode="priority", max_planets=1, allow_shipyard=True, raid_cargo_auto=True)

        self.assertEqual(
            starbase_program.compute_hub_reserved_cost(hub, [p1_s9, hub_mine]), Resources(0, 120_000, 80_000, 10_000)
        )
        self.assertEqual(starbase_program.compute_hub_reserved_cost(hub, [p2_s9]), Resources())
        self.assertEqual(
            starbase_program.plan_starbase_program_actions(_state((hub,), researches=res), cfg, existing_plan=[p1_s9]),
            [],
        )
        self.assertEqual(
            len(
                starbase_program.plan_starbase_program_actions(
                    _state((hub,), researches=res), cfg, existing_plan=[p2_s9]
                )
            ),
            1,
        )

        # raid-cargo reserve & extract_ai_resource_targets count P1 s9 * qty and ignore P2 s9.
        self.assertEqual(planet_next_build_reserve(hub, [p1_s9], None), Resources(0, 20_000, 30_000, 10_000))
        self.assertEqual(planet_next_build_reserve(hub, [p2_s9], None), Resources())
        self.assertEqual(extract_ai_resource_targets([p1_s9])[0], Resources(0, 20_000, 30_000, 10_000))
        self.assertEqual(extract_ai_resource_targets([p2_s9])[0], Resources())

        tgt = {
            "coords": "1:2:7",
            "owner": "Spacia",
            "planet_name": "Spacia",
            "is_spacia": True,
            "status_color": "purple",
            "has_spy_intel": True,
            "last_spied_ts": 1_700_000_000.0,
            "resources": {"pig_iron": 0, "metal": 100_000_000, "kryptonite": 100_000_000, "spice": 0},
            "fleet": {},
            "defense": {},
        }
        # Hub has 60k M / 60k K / 60k S -> minus P1 s9 (20k/30k/10k) leaves only 40k/30k/50k (<5x s3), vs minus P2 s9 leaves 60k/60k/60k.
        s3_info = game_data.SHIPS["transmitter"]["base_cost"]
        min_5x_s3 = Resources(
            0,
            max(0, int(s3_info.get("metal", 0))) * 5,
            max(0, int(s3_info.get("kryptonite", 0))) * 5,
            max(0, int(s3_info.get("spice", 0))) * 5,
        )
        tight_hub = replace(
            hub,
            resources=Resources(0, min_5x_s3.metal + 10_000, min_5x_s3.kryptonite + 10_000, min_5x_s3.spice + 10_000),
        )
        cfg_p2 = replace(cfg, raid_cargo_fast_payback_hours=0.0)
        st_rc = replace(_state((tight_hub,), researches={"r4": 8, "r5": 8, "r15": 2}), raid_targets=(tgt,))
        self.assertIsNone(compute_raid_cargo_target(st_rc, cfg_p2, existing_plan=[p1_s9]).action)
        self.assertIsNotNone(compute_raid_cargo_target(st_rc, cfg_p2, existing_plan=[p2_s9]).action)
