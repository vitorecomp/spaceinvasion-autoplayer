"""Unit tests for Stage A (`opening-fixes`) opening heuristics rules (Rules 1, 2, 4, 5)."""

from __future__ import annotations

from dataclasses import replace

from backend.core.config import StrategyConfig
from backend.core.model import (
    BuildingOffer,
    EnergyBalance,
    GameState,
    PlanetState,
    QueueJob,
    ResearchOffer,
    Resources,
    TutorialStatus,
    TutorialTask,
    UnitOffer,
)
from backend.planner.heuristics import (
    BLAST_FURNACE,
    PIG_IRON_MINE,
    plan_actions,
    plan_fleet_and_attack_actions,
    plan_fleet_research_actions,
)


def _hw(
    *,
    resources: Resources | None = None,
    energy: EnergyBalance | None = None,
    buildings: dict[str, int] | None = None,
    ships: dict[str, int] | None = None,
    building_offers: tuple[BuildingOffer, ...] = (),
    ship_offers: tuple[UnitOffer, ...] = (),
) -> PlanetState:
    return PlanetState(
        planet_id=12476,
        name="Homeworld",
        coords="02:380:12",
        planet_type="normal",
        temperature=24,
        fields_used=40,
        fields_max=228,
        resources=resources or Resources(50_000, 30_000, 50_000, 20_000),
        storage=Resources(500_000, 500_000, 500_000, 500_000),
        energy=energy or EnergyBalance(1000, 400),
        buildings=buildings or {"b1": 6, "b2": 6, "b3": 5, "b4": 4, "b5": 9, "b7": 3, "b8": 3, "b9": 1},
        ships=ships or {},
        building_offers=building_offers,
        ship_offers=ship_offers,
    )


def test_tutorial_never_suppresses_economy_or_research() -> None:
    tut = TutorialStatus(
        step=6,
        total_steps=11,
        can_complete=False,
        tasks=(
            TutorialTask("Increase your Weapons factory level 1 / 2", "Weapons factory", 9, 1, 2, "building"),
            TutorialTask("Have a successful fight 0 / 1", "Have a successful fight", None, 0, 1, "milestone"),
        ),
    )
    offers = (
        BuildingOffer(1, "Pig iron mine", 6, 7, Resources(500, 0, 200, 0), True, "Build level 7", "h1"),
        BuildingOffer(9, "Weapons factory", 1, 2, Resources(600, 400, 0, 700), True, "Build level 2", "h9"),
    )
    r_offers = (
        ResearchOffer(4, "r4", "Rocket engine", 1, 2, Resources(0, 800, 700, 200), True, "Research level 2", "r4"),
    )
    hw = _hw(building_offers=offers)
    st = GameState(
        31,
        1,
        "pilot",
        1000.0,
        (hw,),
        active_planet_id=12476,
        researches={"r2": 1, "r3": 2, "r4": 1},
        research_offers=r_offers,
        tutorial=tut,
    )
    cfg = StrategyConfig(allow_research=True, allow_shipyard=True, allow_galaxy_scan=True, allow_raids=True)
    acts = plan_actions(st, config=cfg, scanned_systems={}, now_ts=1000.0)
    assert any(a.kind == "BUILD" and a.target_id == PIG_IRON_MINE and a.executable_now for a in acts)
    assert any(a.kind == "RESEARCH" and a.target_id == 4 and a.executable_now for a in acts)
    assert any(a.kind == "BUILD_SHIP" and a.priority == "P1" and a.target_id == 4 for a in acts)
    scans = [a for a in acts if a.kind == "SCAN_GALAXY"]
    assert scans and scans[0].priority == "P1" and "02:380" in scans[0].target_name


def test_tutorial_fight_prefers_nearest_undefended_target_with_small_fighter() -> None:
    tut = TutorialStatus(
        step=6,
        total_steps=11,
        can_complete=False,
        tasks=(TutorialTask("Have a successful fight 0 / 1", "Have a successful fight", None, 0, 1, "milestone"),),
    )
    hw = _hw(ships={"s4": 1})
    targets = (
        {
            "target_coords": "02:388:04",
            "owner": "FarRich",
            "status_color": "yellow",
            "pig_iron": 50_000,
            "metal": 40_000,
            "fleet": {},
            "defense": {},
            "is_spacia": False,
        },
        {
            "target_coords": "02:380:04",
            "owner": "NearDefended",
            "status_color": "yellow",
            "pig_iron": 5_000,
            "fleet": {"s4": 2},
            "defense": {},
            "is_spacia": False,
        },
        {
            "target_coords": "02:380:09",
            "owner": "Spacia",
            "status_color": "purple",
            "pig_iron": 2_000,
            "fleet": {},
            "defense": {},
            "is_spacia": True,
        },
    )
    st = GameState(
        31,
        1,
        "pilot",
        2000.0,
        (hw,),
        active_planet_id=12476,
        researches={"r2": 1, "r3": 2, "r4": 1},
        tutorial=tut,
        raid_targets=targets,
    )
    cfg = StrategyConfig(allow_raids=True, allow_shipyard=True, allow_galaxy_scan=True)
    acts = plan_actions(st, config=cfg, scanned_systems={"02:380": 1990.0}, now_ts=2000.0)
    atks = [a for a in acts if a.kind == "ATTACK" and a.executable_now]
    assert atks and atks[0].priority == "P1"
    assert "02:380:09" in atks[0].target_name

    # When only defended targets exist, tutorial fight scans next system instead of stopping.
    st_only_def = replace(st, raid_targets=(targets[1],))
    acts_def = plan_actions(st_only_def, config=cfg, scanned_systems={"02:380": 1990.0}, now_ts=2000.0)
    scans = [a for a in acts_def if a.kind == "SCAN_GALAXY" and a.executable_now]
    assert scans and scans[0].priority == "P1" and "02:381" in scans[0].target_name


def test_pre_colony_research_locks_non_colony_tech_and_prioritizes_r4() -> None:
    hw = _hw(buildings={"b1": 6, "b2": 6, "b3": 5, "b4": 4, "b5": 9, "b7": 3, "b8": 3, "b9": 3})
    r_offers = (
        ResearchOffer(1, "r1", "Mining technology", 0, 1, Resources(1000, 0, 500, 0), True, "Research", "r1"),
        ResearchOffer(4, "r4", "Rocket engine", 4, 5, Resources(0, 6400, 5600, 1600), True, "Research", "r4"),
        ResearchOffer(5, "r5", "Diffusion engine", 0, 1, Resources(0, 300, 300, 200), True, "Research", "r5"),
        ResearchOffer(7, "r7", "Spy technology", 0, 1, Resources(0, 500, 2000, 300), True, "Research", "r7"),
    )
    st = GameState(
        31,
        1,
        "pilot",
        3000.0,
        (hw,),
        active_planet_id=12476,
        researches={"r1": 0, "r2": 4, "r3": 6, "r4": 4, "r5": 0, "r7": 0},
        research_offers=r_offers,
    )
    cfg = StrategyConfig(
        allow_research=True,
        allow_fleet_research=True,
        allow_shipyard=True,
        allow_colonize=True,
        shipyard_targets={"recycler": 4, "spy-probe": 4, "colony-ship": 1},
    )
    res_acts = plan_fleet_research_actions(st, cfg)
    assert [a.target_id for a in res_acts] == [4]
    full_res = [a for a in plan_actions(st, config=cfg, now_ts=3000.0) if a.kind == "RESEARCH"]
    assert all(a.target_id in (2, 3, 4) for a in full_res)

    # Once b9 >= 4 and r4 >= 8, optional tech (r1, r5, r7) unlocks normally.
    hw_unlocked = replace(hw, buildings={**hw.buildings, "b9": 4})
    st_unlocked = replace(st, planets=(hw_unlocked,), researches={**st.researches, "r4": 8})
    unlocked_res = plan_fleet_research_actions(st_unlocked, cfg)
    assert any(a.target_id in (5, 7) for a in unlocked_res)


def test_homeworld_never_plans_negative_energy_and_keeps_blast_in_step() -> None:
    # 1. Queued mine leaves projected_net < 0: never execute another mine, emit P1 power.
    offers = (
        BuildingOffer(1, "Pig iron mine", 5, 6, Resources(600, 0, 200, 0), True, "Build", "h1"),
        BuildingOffer(3, "Kryptonite mine", 4, 5, Resources(700, 0, 400, 0), True, "Build", "h3"),
        BuildingOffer(5, "Fusion plant", 5, 6, Resources(500, 0, 220, 0), True, "Build", "h5"),
    )
    hw_tight = _hw(
        energy=EnergyBalance(100, 95),
        buildings={"b1": 5, "b2": 5, "b3": 4, "b4": 2, "b5": 5},
        building_offers=offers,
    )
    st_q = GameState(
        31,
        1,
        "pilot",
        4000.0,
        (hw_tight,),
        active_planet_id=12476,
        active_queues=(QueueJob("building", "Kryptonite mine", building_id=3, target_level=5),),
    )
    acts_q = plan_actions(st_q, config=StrategyConfig(), now_ts=4000.0)
    assert acts_q[0].priority == "P1" and acts_q[0].target_id == 5
    exec_mines = [a for a in acts_q if a.kind == "BUILD" and a.target_id in (1, 2, 3, 4) and a.executable_now]
    assert not exec_mines

    # 2. Homeworld Metal < 5,000 while Kryptonite piles up: Blast furnace matches Pig iron mine ahead of b1/b3.
    hw_scarce = _hw(
        resources=Resources(20_000, 400, 120_000, 5_000),
        energy=EnergyBalance(1200, 400),
        buildings={"b1": 6, "b2": 4, "b3": 5, "b4": 4, "b5": 10},
        building_offers=(
            BuildingOffer(1, "Pig iron mine", 6, 7, Resources(900, 0, 300, 0), True, "Build", "h1"),
            BuildingOffer(2, "Blast furnace", 4, 5, Resources(390, 0, 130, 0), True, "Build", "h2"),
            BuildingOffer(3, "Kryptonite mine", 5, 6, Resources(700, 0, 420, 0), True, "Build", "h3"),
        ),
    )
    st_scarce = GameState(31, 1, "pilot", 4500.0, (hw_scarce,), active_planet_id=12476)
    acts_scarce = plan_actions(st_scarce, config=StrategyConfig(), now_ts=4500.0)
    mine_order = [a.target_id for a in acts_scarce if a.kind == "BUILD" and a.target_id in (1, 2, 3)]
    assert mine_order[0] == BLAST_FURNACE


def test_parallel_colonize_under_open_tutorial_and_u31_position_preference() -> None:
    tut11 = TutorialStatus(
        step=11,
        total_steps=11,
        can_complete=False,
        tasks=(TutorialTask("Colonize a planet 0 / 1", "Colonize a planet", None, 0, 1, "milestone"),),
    )
    hw = _hw(
        buildings={"b1": 10, "b2": 10, "b3": 9, "b4": 7, "b5": 14, "b7": 5, "b8": 5, "b9": 4, "b10": 6},
        ships={"s8": 2, "s10": 4},
    )
    targets = (
        {"coords": "02:380:07", "status_color": "free"},
        {"coords": "02:380:08", "status_color": "free"},
        {"coords": "02:380:10", "status_color": "free"},
        {"coords": "02:381:08", "status_color": "free", "uninhabited_fields": 325},
        {"coords": "02:381:09", "status_color": "free", "uninhabited_fields": 318},
    )
    st = GameState(
        31,
        1,
        "pilot",
        5000.0,
        (hw,),
        active_planet_id=12476,
        researches={"r4": 8},
        tutorial=tut11,
        raid_targets=targets,
        active_queues=(QueueJob("fleet", "Colonize -> [02:382:08]", remaining_seconds=900.0, detail="Outbound"),),
    )
    cfg = StrategyConfig(
        allow_colonize=True,
        allow_galaxy_scan=True,
        allow_shipyard=True,
        max_planets=14,
        reserved_spy_slots=1,
    )
    acts = plan_fleet_and_attack_actions(st, config=cfg, now_ts=5000.0)
    col_acts = [a for a in acts if a.kind == "COLONIZE" and a.executable_now]
    assert len(col_acts) == 2
    free_spies = [a for a in acts if a.kind == "SPY" and "(Free slot)" in a.target_name and a.executable_now]
    assert free_spies and "02:380:10" in free_spies[0].target_name
