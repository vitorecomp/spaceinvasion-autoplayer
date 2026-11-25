"""Unit tests for U31 opening replay calibration, offline policy search, and opening-table heuristics."""

from __future__ import annotations

from dataclasses import replace

from backend.core import catalog
from backend.core.config import StrategyConfig, apply_autonomy_profile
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
)
from backend.core.settings import AUTONOMY_PROFILES
from backend.planner.heuristics import (
    BLAST_FURNACE,
    FUSION_PLANT,
    append_opening_table_actions,
    plan_actions,
)
from backend.planner.opening import (
    OPENING_TABLE_PATH,
    build_opening_table_dict,
    load_opening_table,
    run_u31_opening_replay,
)


def _offer_buildings(
    buildings: dict[int, int] | dict[str, int],
    *,
    exclude: set[int] | None = None,
) -> tuple[BuildingOffer, ...]:
    b_map = {int(str(k).lstrip("b")): int(v) for k, v in buildings.items()}
    offers: list[BuildingOffer] = []
    for bid in sorted(catalog.BUILDING_BY_ID):
        if exclude and bid in exclude:
            continue
        cur = b_map.get(bid, 0)
        b_info = catalog.BUILDING_BY_ID[bid]
        name = str(b_info.get("name") or f"Building b{bid}")
        offers.append(
            BuildingOffer(
                building_id=bid,
                name=name,
                current_level=cur,
                target_level=cur + 1,
                cost=Resources(1_000, 500, 200, 50),
                can_build=True,
                status_text="Build",
                build_href=f"game.php?action=internalBuildings&build={bid}",
            )
        )
    return tuple(offers)


def _offer_research(rkey: str, current_level: int, *, can_research: bool = True) -> ResearchOffer:
    rid = int(rkey[1:])
    r_info = catalog.RESEARCH_BY_ID.get(rkey) or {}
    return ResearchOffer(
        research_id=rid,
        research_key=rkey,
        name=str(r_info.get("name") or rkey),
        current_level=current_level,
        target_level=current_level + 1,
        cost=Resources(1_500, 1_000, 500, 200),
        can_research=can_research,
        status_text="Research",
        research_href=f"game.php?action=internalResearch&research={rid}",
    )


def _make_planet(
    pid: int,
    coords: str,
    *,
    buildings: dict[str, int],
    energy: EnergyBalance | None = None,
    resources: Resources | None = None,
    with_offers: bool = True,
    exclude_offer_bids: set[int] | None = None,
    ships: dict[str, int] | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"Planet {pid}",
        coords=coords,
        planet_type="normal",
        temperature=24,
        fields_used=sum(buildings.values()),
        fields_max=250,
        resources=resources or Resources(50_000, 50_000, 30_000, 20_000),
        storage=Resources(500_000, 500_000, 500_000, 500_000),
        energy=energy or EnergyBalance(produced=2_500, used=400),
        buildings=dict(buildings),
        ships=dict(ships or {}),
        building_offers=_offer_buildings(buildings, exclude=exclude_offer_bids) if with_offers else (),
    )


def _make_state(
    planets: tuple[PlanetState, ...],
    *,
    researches: dict[str, int] | None = None,
    research_offers: tuple[ResearchOffer, ...] = (),
    active_queues: tuple[QueueJob, ...] = (),
    tutorial: TutorialStatus | None = None,
    raid_stats: dict[str, object] | None = None,
) -> GameState:
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="tester",
        timestamp=1_795_400_000.0,
        active_planet_id=planets[0].planet_id if planets else None,
        planets=planets,
        researches=dict(researches or {}),
        active_queues=active_queues,
        research_offers=research_offers,
        tutorial=tutorial,
        raid_stats=dict(raid_stats or {}),
        speedup_factor=20.0,
    )


def test_u31_replay_meets_10_pct_across_all_4_checkpoints() -> None:
    report = run_u31_opening_replay()
    assert report.within_10_pct is True
    assert report.max_rel_error <= 0.10
    assert report.sim_result.negative_energy_events == 0
    assert report.sim_result.founded_count == 11

    by_name = {cp.name: cp for cp in report.checkpoints}
    assert set(by_name) == {"t_r4_8_h", "t_first_s8_launch_h", "t_eleven_planets_h", "speq_per_h_96h"}
    for cp in report.checkpoints:
        assert cp.within_10_pct is True, cp
        assert cp.rel_error <= 0.10, cp
        assert cp.simulated is not None


def test_opening_table_artifact_matches_deterministic_search() -> None:
    assert OPENING_TABLE_PATH.is_file()
    loaded = load_opening_table()
    built = build_opening_table_dict()
    assert built == loaded
    assert loaded["schema_version"] == 1

    benchmarks = loaded["benchmarks"]
    assert isinstance(benchmarks, dict)
    eleven = benchmarks["eleven_planets"]
    fourteen = benchmarks["fourteen_planets"]
    assert eleven["t_r4_8_h"] is not None and fourteen["t_r4_8_h"] is not None
    assert eleven["t_first_s8_launch_h"] <= 30.0
    assert fourteen["t_first_s8_launch_h"] <= 30.0
    assert eleven["t_planet_cap_h"] <= 60.0
    assert fourteen["t_planet_cap_h"] <= 60.0

    selected = loaded["selected_policy"]
    assert isinstance(selected, dict)
    assert selected["engine_colonies"] == 3
    assert selected["hw_mine_cap"] == 16

    phases = loaded["phases"]
    assert isinstance(phases, dict)
    assert phases["pre_colony"] and phases["colonize_expand"]


def test_opening_table_setting_defaults_and_profiles() -> None:
    cfg = StrategyConfig()
    assert cfg.opening_table_enabled is False
    assert AUTONOMY_PROFILES["safe"]["opening_table_enabled"] is False
    assert AUTONOMY_PROFILES["autonomous"]["opening_table_enabled"] is True

    auto_cfg = apply_autonomy_profile(cfg, "autonomous")
    assert auto_cfg.opening_table_enabled is True
    safe_cfg = apply_autonomy_profile(auto_cfg, "safe")
    assert safe_cfg.opening_table_enabled is False


def test_opening_table_heuristics_promotion_and_allow_research_flag() -> None:
    hw = _make_planet(
        101,
        "02:380:12",
        buildings={"b1": 3, "b2": 3, "b3": 3, "b4": 2, "b5": 3, "b7": 2, "b8": 1},
    )
    state = _make_state(
        (hw,),
        researches={"r2": 0, "r3": 0, "r4": 0},
        research_offers=(_offer_research("r2", 0), _offer_research("r4", 0)),
    )
    off_cfg = StrategyConfig(opening_table_enabled=False, allow_research=True, allow_raids=False)
    off_plan = plan_actions(state, config=off_cfg)
    assert not any("Opening table" in act.reason for act in off_plan)

    on_cfg = replace(off_cfg, opening_table_enabled=True)
    on_plan = plan_actions(state, config=on_cfg)
    p1_builds = [a for a in on_plan if a.priority == "P1" and a.kind == "BUILD" and "Opening table" in a.reason]
    p1_res = [a for a in on_plan if a.priority == "P1" and a.kind == "RESEARCH" and "Opening table" in a.reason]
    assert len(p1_builds) == 1 and p1_builds[0].target_id == 7 and p1_builds[0].target_level == 3
    assert len(p1_res) == 1 and p1_res[0].target_id == 2 and p1_res[0].target_level == 1

    no_res_plan = plan_actions(state, config=replace(on_cfg, allow_research=False))
    assert not any(a.kind == "RESEARCH" and "Opening table" in a.reason for a in no_res_plan)
    assert any(a.priority == "P1" and a.kind == "BUILD" and "Opening table" in a.reason for a in no_res_plan)


def test_opening_table_energy_guard_blast_catchup_and_fallbacks() -> None:
    cfg = StrategyConfig(opening_table_enabled=True, allow_research=True, allow_raids=False)

    # 1. Negative energy risk triggers power guard substitution instead of emitting mine b1
    starved_hw = _make_planet(
        101,
        "02:380:12",
        buildings={"b1": 5, "b2": 5, "b3": 5, "b4": 2, "b5": 3, "b7": 3, "b8": 1},
        energy=EnergyBalance(produced=400, used=399),
    )
    starved_plan = plan_actions(_make_state((starved_hw,), researches={"r2": 1, "r3": 2}), config=cfg)
    power_acts = [a for a in starved_plan if a.priority == "P1" and a.kind == "BUILD" and a.planet_id == 101]
    assert power_acts and power_acts[0].target_id == FUSION_PLANT

    # 2. If power guard is blocked/unoffered, falls back to WAIT_RESOURCES rather than net-negative BUILD
    no_power_hw = _make_planet(
        101,
        "02:380:12",
        buildings={"b1": 5, "b2": 5, "b3": 5, "b4": 2, "b5": 3, "b7": 3, "b8": 1},
        energy=EnergyBalance(produced=400, used=399),
        exclude_offer_bids={FUSION_PLANT, 12},
    )
    no_power_plan = plan_actions(_make_state((no_power_hw,), researches={"r2": 1, "r3": 2}), config=cfg)
    opening_no_power = [
        a for a in no_power_plan if "Opening table" in a.reason and a.kind in ("BUILD", "WAIT_RESOURCES")
    ]
    assert opening_no_power and opening_no_power[0].kind == "WAIT_RESOURCES"

    # 3. Blast furnace catch-up reorders b2 ahead of lagging mine advancement when Pig iron bottlenecks
    blast_hw = _make_planet(
        101,
        "02:380:12",
        buildings={"b1": 5, "b2": 2, "b3": 5, "b4": 2, "b5": 3, "b7": 3, "b8": 1},
        resources=Resources(90_000, 1_000, 30_000, 20_000),
    )
    blast_plan = plan_actions(_make_state((blast_hw,), researches={"r2": 1, "r3": 2}), config=cfg)
    blast_builds = [a for a in blast_plan if a.priority == "P1" and a.kind == "BUILD" and "Opening table" in a.reason]
    assert blast_builds and blast_builds[0].target_id == BLAST_FURNACE

    # 4. Unoffered milestone skips cleanly; active queue full holds with WAIT_RESOURCES
    unoffered_hw = _make_planet(
        101,
        "02:380:12",
        buildings={"b1": 3, "b2": 3, "b3": 3, "b4": 2, "b5": 3, "b7": 2, "b8": 1},
        exclude_offer_bids={7},
    )
    unoffered_plan = plan_actions(_make_state((unoffered_hw,)), config=cfg)
    skip_builds = [
        a for a in unoffered_plan if a.priority == "P1" and a.kind == "BUILD" and "Opening table" in a.reason
    ]
    assert skip_builds and skip_builds[0].target_id != 7

    queued_hw = _make_planet(
        101,
        "02:380:12",
        buildings={"b1": 3, "b2": 3, "b3": 3, "b4": 2, "b5": 3, "b7": 2, "b8": 1},
    )
    full_queues = tuple(
        QueueJob(category="building", name="Pig iron mine", detail=f"Level {4 + i}", origin_coords="02:380:12")
        for i in range(5)
    )
    queued_plan = plan_actions(_make_state((queued_hw,), active_queues=full_queues), config=cfg)
    queued_open = [a for a in queued_plan if "Opening table" in a.reason and a.kind in ("BUILD", "WAIT_RESOURCES")]
    assert queued_open and queued_open[0].executable_now is False


def test_opening_table_skip_guards_engine_colonies_and_dynamic_cap() -> None:
    cfg = StrategyConfig(
        opening_table_enabled=True,
        allow_research=True,
        allow_raids=False,
        allow_multi_planet=True,
        max_planets=14,
    )
    hw = _make_planet(
        101,
        "02:380:12",
        buildings={"b1": 12, "b2": 12, "b3": 12, "b4": 8, "b5": 16, "b7": 6, "b8": 5, "b9": 4, "b10": 4},
    )
    col1 = _make_planet(102, "02:380:05", buildings={"b1": 5, "b2": 5, "b3": 5, "b4": 2, "b5": 8})
    col4 = _make_planet(105, "02:381:06", buildings={"b1": 5, "b2": 5, "b3": 5, "b4": 2, "b5": 8})
    colonies = tuple(
        _make_planet(102 + idx, f"02:38{idx // 3}:{5 + idx:02d}", buildings={"b1": 5, "b2": 5, "b3": 5, "b5": 8})
        for idx in range(4)
    )

    # Skips when tutorial is ready to claim or fight step needs fleet build
    tut_claim = TutorialStatus(step=1, total_steps=11, can_complete=True, tasks=(), reward_text="5000 Pig iron")
    assert not any(
        "Opening table" in a.reason for a in plan_actions(_make_state((hw,), tutorial=tut_claim), config=cfg)
    )

    tut_fight = TutorialStatus(
        step=6,
        total_steps=11,
        can_complete=False,
        tasks=(
            TutorialTask(description="Build a Small transport", building_name="Small transport", current=0, target=2),
            TutorialTask(description="Have a successful fight", current=0, target=1, category="milestone"),
        ),
    )
    hw_fight = _make_planet(
        101, "02:380:12", buildings={"b1": 6, "b2": 6, "b3": 5, "b4": 4, "b5": 9, "b7": 3, "b8": 3, "b9": 1}
    )
    assert not any(
        "Opening table" in a.reason
        for a in plan_actions(
            _make_state((hw_fight,), researches={"r2": 1, "r3": 2, "r4": 1}, tutorial=tut_fight), config=cfg
        )
    )

    # Skips when ai_planner_latched is set
    latched_state = _make_state(
        (hw, col1), researches={"r2": 1, "r3": 2, "r4": 8}, raid_stats={"ai_planner_latched": True}
    )
    assert not any("Opening table" in a.reason for a in plan_actions(latched_state, config=cfg))

    # Engine colony (rank <= 3) promotes b7 -> 1 for b9=4; colony rank 4 uses regular colony mine bootstrap
    direct_plan: list = []
    append_opening_table_actions(
        _make_state((hw, colonies[0], colonies[1], colonies[2], col4), researches={"r2": 1, "r3": 2, "r4": 8}),
        hw,
        (hw, colonies[0], col4),
        research_offers={},
        active_queue_full=False,
        research_queue_busy=False,
        cfg=cfg,
        plan=direct_plan,
    )
    by_pid = {a.planet_id: a for a in direct_plan if a.kind == "BUILD"}
    assert by_pid[colonies[0].planet_id].target_id == 7
    assert by_pid[col4.planet_id].target_id == 1

    # Dynamic cap: universe planet_limit=9 stops at 9 owned even with cfg.max_planets=14
    cap9_planets = tuple(
        _make_planet(200 + i, f"02:39{i // 4}:{5 + i:02d}", buildings={"b1": 4, "b5": 8}) for i in range(9)
    )
    assert not any(
        "Opening table" in a.reason
        for a in plan_actions(
            _make_state(
                cap9_planets,
                researches={"r4": 8},
                raid_stats={"universe_status": {"planet_limit": 9}},
            ),
            config=cfg,
        )
    )

    # With effective cap=14, 11 planets still promotes opening actions; at 14 planets it hands off & stops
    planets_14 = (hw,) + tuple(
        _make_planet(300 + i, f"02:39{i // 4}:{5 + i:02d}", buildings={"b1": 4, "b5": 8}) for i in range(13)
    )
    plan_11 = plan_actions(_make_state(planets_14[:11], researches={"r2": 1, "r3": 2, "r4": 8}), config=cfg)
    plan_14 = plan_actions(_make_state(planets_14, researches={"r2": 1, "r3": 2, "r4": 8}), config=cfg)
    assert any("Opening table" in a.reason for a in plan_11)
    assert not any("Opening table" in a.reason for a in plan_14)
