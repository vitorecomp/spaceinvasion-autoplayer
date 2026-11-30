"""Core SpaceInvasion Classic economy, tutorial ordering, and advisory invariants.

Tagged ``@pytest.mark.invariants``. These tests protect fundamental economy and
planner invariants through public surfaces and must never be deleted.
"""

from __future__ import annotations

import unittest

import pytest

from backend.core import catalog as game_data
from backend.core.config import StrategyConfig
from backend.core.model import (
    BuildingOffer,
    EnergyBalance,
    FleetAlert,
    GameState,
    PlanetState,
    PlannedAction,
    QueueJob,
    ResearchOffer,
    Resources,
    TutorialStatus,
    TutorialTask,
    UnitOffer,
)
from backend.planner import ai as ai_mod
from backend.planner import config_optimizer as co_mod
from backend.planner.eta import estimate_planet_hourly_economy
from backend.planner.heuristics import plan_actions

pytestmark = pytest.mark.invariants


@pytest.mark.invariants
class TestEconomyInvariants(unittest.TestCase):
    """Blast furnace 2:1, Mining tech exclusion, tutorial Fusion bucket=4, and advisory executable_now=False."""

    def test_blast_furnace_2_to_1_pig_iron_and_not_boosted_by_mining_tech(self) -> None:
        # Exact 2:1 Pig iron consumption per Metal produced across Blast furnace levels,
        # and zero Mining technology (r1) bonus on b2 (unlike b1/b3/b4).
        for lvl in (1, 3, 5, 10, 15, 20):
            met_r0 = game_data.mine_production_per_hour(2, lvl, mining_tech_level=0)
            met_r15 = game_data.mine_production_per_hour(2, lvl, mining_tech_level=15)
            pig_used = game_data.blast_furnace_pig_iron_used(lvl)
            self.assertGreater(met_r0, 0.0)
            self.assertEqual(met_r0, met_r15, f"Blast furnace L{lvl} must not be boosted by Mining tech")
            self.assertAlmostEqual(pig_used, 2.0 * met_r0, places=6)

        # Contrast: Pig iron (b1), Kryptonite (b3), and Spice (b4) mines ARE boosted +2%/lvl by r1.
        for bid in (1, 3, 4):
            base = game_data.mine_production_per_hour(bid, 10, temperature=20, mining_tech_level=0)
            boosted = game_data.mine_production_per_hour(bid, 10, temperature=20, mining_tech_level=10)
            self.assertAlmostEqual(boosted, base * 1.20, places=6)

        # Planet hourly economy preserves exact 2:1 ratio and Mining tech exclusion end-to-end.
        planet = PlanetState(
            planet_id=101,
            name="Smelter",
            coords="02:380:12",
            planet_type="normal",
            temperature=25,
            fields_used=20,
            fields_max=230,
            resources=Resources(50_000, 10_000, 10_000, 5_000),
            storage=Resources(100_000, 100_000, 100_000, 100_000),
            energy=EnergyBalance(produced=500, used=200),
            buildings={"b1": 8, "b2": 6, "b3": 5, "b4": 4, "b5": 10},
            economy_rates={"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
        )
        state_r0 = GameState(31, 1, "Cmdr", 1_700_000_000.0, (planet,), active_planet_id=101, researches={"r1": 0})
        state_r20 = GameState(31, 1, "Cmdr", 1_700_000_000.0, (planet,), active_planet_id=101, researches={"r1": 20})

        econ_r0 = estimate_planet_hourly_economy(state_r0, planet)
        econ_r20 = estimate_planet_hourly_economy(state_r20, planet)

        self.assertEqual(econ_r0["metal_per_hr"], econ_r20["metal_per_hr"])
        self.assertEqual(econ_r0["blast_furnace_pig_used_per_hr"], econ_r20["blast_furnace_pig_used_per_hr"])
        self.assertAlmostEqual(econ_r0["blast_furnace_pig_used_per_hr"], 2.0 * econ_r0["metal_per_hr"], places=1)
        self.assertAlmostEqual(
            econ_r0["pig_iron_per_hr"],
            econ_r0["pig_iron_gross_per_hr"] - econ_r0["blast_furnace_pig_used_per_hr"],
            places=1,
        )
        self.assertGreater(econ_r20["pig_iron_gross_per_hr"], econ_r0["pig_iron_gross_per_hr"])

    def test_tutorial_defers_non_urgent_fusion_plant_behind_mines_when_energy_positive(self) -> None:
        # Comfortably positive net energy (+200): non-urgent Fusion plant (b5) stays in bucket=4,
        # AFTER mines (bucket=3) and Development center (bucket=1).
        offers = (
            BuildingOffer(1, "Pig iron mine", 2, 3, Resources(200, 0, 100, 0), True, "Build", "href_b1"),
            BuildingOffer(3, "Kryptonite mine", 2, 3, Resources(200, 0, 100, 0), True, "Build", "href_b3"),
            BuildingOffer(5, "Fusion plant", 3, 4, Resources(200, 0, 100, 0), True, "Build", "href_b5"),
            BuildingOffer(7, "Development center", 1, 2, Resources(400, 200, 100, 0), True, "Build", "href_b7"),
        )
        tutorial = TutorialStatus(
            step=2,
            total_steps=11,
            tasks=(
                TutorialTask("Upgrade Fusion plant 3/4", "Fusion plant", 5, 3, 4, "building"),
                TutorialTask("Upgrade Pig iron mine 2/3", "Pig iron mine", 1, 2, 3, "building"),
                TutorialTask("Upgrade Kryptonite mine 2/3", "Kryptonite mine", 3, 2, 3, "building"),
                TutorialTask("Upgrade Development center 1/2", "Development center", 7, 1, 2, "building"),
            ),
        )
        planet_surplus = PlanetState(
            planet_id=101,
            name="Home",
            coords="02:380:12",
            planet_type="normal",
            temperature=25,
            fields_used=10,
            fields_max=230,
            resources=Resources(50_000, 50_000, 50_000, 10_000),
            storage=Resources(100_000, 100_000, 100_000, 100_000),
            energy=EnergyBalance(produced=300, used=100),  # net=+200, comfortably positive
            buildings={"b1": 2, "b3": 2, "b5": 3, "b7": 1},
            building_offers=offers,
        )
        state_surplus = GameState(
            31, 1, "Cmdr", 1_700_000_000.0, (planet_surplus,), active_planet_id=101, tutorial=tutorial
        )
        acts_surplus = plan_actions(state_surplus, config=StrategyConfig(planner_mode="priority"))
        tut_build_ids = [a.target_id for a in acts_surplus if a.kind == "BUILD" and "Tutorial" in a.reason]
        self.assertIn(5, tut_build_ids)
        self.assertIn(1, tut_build_ids)
        self.assertIn(3, tut_build_ids)
        self.assertIn(7, tut_build_ids)
        # Development center (bucket=1) < mines (bucket=3) < non-urgent Fusion plant (bucket=4)
        self.assertLess(tut_build_ids.index(7), tut_build_ids.index(1))
        self.assertLess(tut_build_ids.index(1), tut_build_ids.index(5))
        self.assertLess(tut_build_ids.index(3), tut_build_ids.index(5))

        # Contrast: when net energy is negative/starving, Fusion plant is promoted to bucket=0 (before mines).
        planet_deficit = PlanetState(
            planet_id=101,
            name="Home",
            coords="02:380:12",
            planet_type="normal",
            temperature=25,
            fields_used=10,
            fields_max=230,
            resources=Resources(50_000, 50_000, 50_000, 10_000),
            storage=Resources(100_000, 100_000, 100_000, 100_000),
            energy=EnergyBalance(produced=90, used=100),  # net=-10
            buildings={"b1": 2, "b3": 2, "b5": 3, "b7": 1},
            building_offers=offers,
        )
        state_deficit = GameState(
            31, 1, "Cmdr", 1_700_000_000.0, (planet_deficit,), active_planet_id=101, tutorial=tutorial
        )
        acts_deficit = plan_actions(state_deficit, config=StrategyConfig(planner_mode="priority"))
        build_ids_deficit = [a.target_id for a in acts_deficit if a.kind == "BUILD"]
        self.assertGreater(len(build_ids_deficit), 0)
        self.assertEqual(build_ids_deficit[0], 5)

    def test_non_building_advisories_without_live_dom_links_keep_executable_now_false(self) -> None:
        # Planet with locked/non-actionable offers (no live href / can_build=False),
        # hostile alert, and non-building tutorial advisory.
        planet = PlanetState(
            planet_id=101,
            name="Home",
            coords="02:380:12",
            planet_type="normal",
            temperature=25,
            fields_used=10,
            fields_max=230,
            resources=Resources(50, 0, 50, 0),  # unaffordable -> WAIT_RESOURCES advisories
            storage=Resources(100_000, 100_000, 100_000, 100_000),
            energy=EnergyBalance(produced=200, used=100),
            buildings={"b1": 3, "b5": 5, "b7": 2, "b8": 1, "b9": 1},
            building_offers=(
                BuildingOffer(1, "Pig iron mine", 3, 4, Resources(500, 0, 200, 0), False, "Need resources", None),
            ),
            ship_offers=(UnitOffer(4, "Small fighter", 0, Resources(3000, 1000, 0, 0), False, "Locked", None),),
        )
        state = GameState(
            universe_id=31,
            user_id=1,
            nickname="Cmdr",
            timestamp=1_700_000_000.0,
            planets=(planet,),
            active_planet_id=101,
            fleet_alerts=(FleetAlert(mission="Attack", summary="Hostile inbound", hostile=True),),
            research_offers=(
                ResearchOffer("r2", "Energy technology", 0, 1, Resources(0, 800, 400, 0), False, "Locked", None),
            ),
            tutorial=TutorialStatus(
                step=4,
                total_steps=11,
                tasks=(TutorialTask("Rename your home planet 0/1", "Rename planet", None, 0, 1, "other"),),
            ),
        )
        actions = plan_actions(
            state,
            config=StrategyConfig(planner_mode="priority", allow_fleetsave=False, allow_shipyard=True),
        )
        self.assertGreater(len(actions), 0)
        for act in actions:
            if act.kind in ("ALERT_HOSTILE", "WAIT_RESOURCES", "TUTORIAL_TASK", "NONE"):
                self.assertFalse(
                    act.executable_now,
                    f"Advisory action {act.kind} ({act.target_name}) must keep executable_now=False",
                )
            if act.kind in ("RESEARCH", "BUILD_SHIP") and not act.action_href:
                self.assertFalse(
                    act.executable_now,
                    f"Non-building action {act.kind} without live DOM href must keep executable_now=False",
                )

    def test_zero_samples_at_usable_cap_yields_zero_fleet_base_steps_anywhere(self) -> None:
        now_ts = 1_795_976_000.0

        def _col(pid: int, coords: str, b10_lvl: int) -> PlanetState:
            return PlanetState(
                planet_id=pid,
                name=f"Col-{pid}",
                coords=coords,
                planet_type="normal",
                temperature=20,
                fields_used=120,
                fields_max=300,
                resources=Resources(500_000, 500_000, 500_000, 500_000),
                storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
                energy=EnergyBalance(produced=10_000, used=2_000),
                buildings={
                    "b1": 24,
                    "b2": 22,
                    "b3": 24,
                    "b4": 20,
                    "b5": 22,
                    "b7": 12,
                    "b8": 12 if pid == 12476 else 0,
                    "b9": 6,
                    "b10": b10_lvl,
                    "b11": 12,
                    "b12": 12,
                    "b13": 12,
                    "b14": 12,
                },
                building_offers=(
                    BuildingOffer(
                        10, "Fleet base", b10_lvl, b10_lvl + 1, Resources(100, 100, 100, 100), True, "", "/b"
                    ),
                ),
            )

        p1, p2, p3 = _col(12476, "02:380:12", 14), _col(12436, "02:378:04", 7), _col(12500, "02:382:04", 4)
        live_spikes = tuple(
            QueueJob(
                category="fleet",
                name=f"Recycle -> 02:390:{i:02d}",
                building_id=None,
                target_level=None,
                remaining_text="5m",
                remaining_seconds=300.0,
                finish_ts=now_ts + 300.0,
                origin_coords=p3.coords,
            )
            for i in range(1, 4)
        )
        for label, sat_by_p in (
            (
                "400_samples_zero_at_usable_cap",
                {
                    "12476": {
                        "samples": 400,
                        "sat_samples": 0,
                        "last_limit": 14,
                        "last_level": 14,
                        "marginal_rph": 1e6,
                    },
                    "12436": {"samples": 400, "sat_samples": 0, "last_limit": 7, "last_level": 7, "marginal_rph": 1e6},
                    "12500": {"samples": 400, "sat_samples": 0, "last_limit": 4, "last_level": 4, "marginal_rph": 1e6},
                },
            ),
            ("zero_db_samples", {}),
        ):
            sat_root = {
                "window_hours": 48.0,
                "marginal_rph": 1_000_000.0,
                "marginal_basis": "measured_recycle_median",
                "marginal_hourly": {
                    "pig_iron": 250_000.0,
                    "metal": 250_000.0,
                    "kryptonite": 250_000.0,
                    "spice": 250_000.0,
                },
                "by_planet": sat_by_p,
            }
            st = GameState(
                universe_id=31,
                user_id=1,
                nickname="ZeroCapInv",
                timestamp=now_ts,
                planets=(p1, p2, p3),
                active_planet_id=12476,
                researches={"r1": 12, "r2": 12},
                speedup_factor=20.0,
                active_queues=live_spikes,
                raid_stats={"slot_saturation": sat_root, "fleet_slot_limits": {12476: 14, 12436: 7, 12500: 4}},
            )
            # 1) Heuristics: zero b10 actions anywhere.
            heur_acts = plan_actions(
                st,
                config=StrategyConfig(ai_slot_saturation_enabled=True, allow_raids=True),
                now_ts=now_ts,
            )
            self.assertEqual(
                [a for a in heur_acts if a.kind in ("BUILD", "WAIT_RESOURCES") and a.target_id == 10],
                [],
                f"{label}: heuristics emitted unexpected b10 step",
            )
            # 2) Config Optimizer (even with misc.b10=15): holds all planets at built b10 levels.
            co_res = co_mod.run_config_optimizer(
                st,
                universe_research_max={"r1": 12, "r2": 12},
                params={
                    "misc_building_levels": {
                        **co_mod.DEFAULT_CONFIG_OPTIMIZER_PARAMS["misc_building_levels"],
                        "b10": 15,
                    },
                    "ga_population_size": 10,
                    "ga_generations": 2,
                    "catalogue_grid_size": 200,
                },
            )
            co_b10 = {
                int(pr["planet_id"]): next(int(b["target_level"]) for b in pr["buildings"] if b["key"] == "b10")
                for pr in co_res["planets"]
            }
            self.assertEqual(co_b10, {12476: 14, 12436: 7, 12500: 4}, f"{label}: CO raised b10 cleanly")
            # 3) AI-Planner (Starbase & Merchant, even with stale b10=15 target): zero b10 steps.
            stale_tgt = {
                "schema_version": 1,
                "inputs": {"universe_speedup_factor": 20.0},
                "planned_research_levels": {"r1": 12, "r2": 12},
                "planets": [
                    {
                        "planet_id": pl.planet_id,
                        "coords": pl.coords,
                        "name": pl.name,
                        "temperature_c": 20,
                        "fields_max": 300,
                        "target_levels": {**pl.buildings, "b1": 25, "b10": 15},
                    }
                    for pl in (p1, p2, p3)
                ],
            }
            for val_mode in ("starbase", "merchant"):
                ai_res = ai_mod.run_ai_planner(
                    st,
                    stale_tgt,
                    attack_telemetry={"slot_saturation": sat_root},
                    params={
                        "planner_valuation": val_mode,
                        "payback_window_days": 14.0 if val_mode == "starbase" else 0.0,
                        "ai_slot_saturation_enabled": True,
                        "ga_generations": 0,
                        "pad_generic_colonies": False,
                        "reward_weeks": 12,
                    },
                    starbase_config=StrategyConfig(
                        planner_valuation=val_mode, payback_window_days=14.0, ai_slot_saturation_enabled=True
                    ),
                )
                self.assertEqual(
                    [s for s in ai_res["steps"] if s.get("entity_key") == "b10"],
                    [],
                    f"{label} ({val_mode}): AI-Planner emitted unexpected b10 step",
                )
            # 4) Live Fill: zero b10 fills anywhere even with candidate steps in plan.
            waiting = [
                PlannedAction(
                    priority="P1",
                    kind="WAIT_RESOURCES",
                    planet_id=pl.planet_id,
                    planet_coords=pl.coords,
                    target_id=5,
                    target_name="Fusion plant",
                    target_level=99,
                    cost=Resources(pig_iron=250_000),
                    missing=Resources(pig_iron=200_000),
                    reason="Waiting",
                    executable_now=False,
                )
                for pl in (p1, p2, p3)
            ]
            fake_plan = {
                "meta_parameters": {"patience": 0.75, "ai_slot_saturation_enabled": True},
                "steps": [
                    {
                        "seq": i + 1,
                        "kind": "BUILD",
                        "planet_id": pl.planet_id,
                        "coords": pl.coords,
                        "entity_key": "b10",
                        "target_level": pl.building_level(10) + 1,
                    }
                    for i, pl in enumerate((p1, p2, p3))
                ],
            }
            fills = ai_mod.plan_live_fill_actions(
                st, fake_plan, StrategyConfig(allow_multi_planet=True, ai_slot_saturation_enabled=True), waiting
            )
            self.assertEqual([f for f in fills if f.target_id == 10], [], f"{label}: Live fill promoted b10")
