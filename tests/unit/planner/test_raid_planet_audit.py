"""Comprehensive raid-colony audit suite using a real 14-normal + 1-raid ``GameState`` dataclass."""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import MagicMock

from backend.combat.target_discovery import raid_origins_and_reference_ships
from backend.core.config import StrategyConfig
from backend.core.model import (
    BuildingOffer,
    EnergyBalance,
    FleetAlert,
    GameState,
    PlanetState,
    PlannedAction,
    QueueJob,
    Resources,
    TutorialStatus,
    TutorialTask,
    UnitOffer,
    count_allocated_normal_planets,
    extract_in_flight_colonize_coords,
    extract_in_flight_raid_colonize_coords,
    is_building_allowed_on_planet_type,
    is_undersized_fresh_colony,
)
from backend.core.planet_limit import (
    count_normal_planets_owned,
    owned_normal_planet_ids,
    program_gate_planet_limit,
    settled_normal_planet_ids,
    should_latch_program_phase,
)
from backend.planner.ai import build_path_problem, plan_live_fill_actions, reconcile_live_ai_actions
from backend.planner.config_optimizer import run_config_optimizer
from backend.planner.heuristics import (
    plan_actions,
    plan_ai_blast_furnace_throttles,
    plan_blast_furnace_throttle,
    plan_interplanet_stationing,
    plan_interplanet_transports,
    plan_planet_shipyard_targets,
    plan_raid_cargo_actions,
    select_planets_and_abandon_actions,
    summarize_hub_convoy,
    summarize_hub_lender,
)
from backend.planner.merchant import plan_merchant_actions
from backend.planner.research_program import select_lab_planet
from backend.planner.starbase_program import (
    count_docked_starbases,
    plan_starbase_gather_actions,
    plan_starbase_program_actions,
    select_hub_planet,
)
from backend.runtime.bridge._colony_refusal import (
    default_colony_refusal_state,
    evaluate_colony_refusals_for_ctx,
)
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._plan_finders import find_build_action
from backend.session.client import GameBrowserClient
from backend.session.executor import ActionExecutor

HUB_PID = 101
RAID_PID = 901
BASE_TS = 1_700_000_000.0
ALLOWED_RAID_BUILDINGS: frozenset[int] = frozenset({7, 9, 10, 15, 16, 17, 18})


def _make_14_normal_plus_1_raid_state(
    *,
    now_ts: float = BASE_TS,
    raid_fields_max: int = 20,
    raid_fields_used: int = 4,
    raid_buildings: dict[str, int] | None = None,
    raid_resources: Resources | None = None,
    raid_storage: Resources | None = None,
    raid_energy: EnergyBalance | None = None,
    raid_ships: dict[str, int] | None = None,
    raid_offers: tuple[BuildingOffer, ...] = (),
    raid_ship_offers: tuple[UnitOffer, ...] = (),
    active_planet_id: int = HUB_PID,
    active_queues: tuple[QueueJob, ...] = (),
    fleet_alerts: tuple[FleetAlert, ...] = (),
    raid_targets: tuple[dict[str, object], ...] = (),
    tutorial: TutorialStatus | None = None,
    specs: dict[str, int] | None = None,
) -> GameState:
    """Build a real ``GameState`` dataclass with 14 normal planets (101..114) and 1 raid colony (901)."""
    planets: list[PlanetState] = []
    for idx in range(14):
        pid = HUB_PID + idx
        is_hub = pid == HUB_PID
        planets.append(
            PlanetState(
                planet_id=pid,
                name="Hub-Home" if is_hub else f"Colony-{idx + 1:02d}",
                coords=f"02:{380 + idx:03d}:{(idx % 12) + 1:02d}",
                planet_type="normal",
                temperature=20,
                fields_used=120,
                fields_max=320,
                resources=Resources(2_000_000, 1_500_000, 1_000_000, 400_000)
                if is_hub
                else Resources(800_000, 100_000, 80_000, 120_000),
                storage=Resources(20_000_000, 20_000_000, 20_000_000, 20_000_000),
                energy=EnergyBalance(produced=6_000, used=4_500),
                buildings={
                    "b1": 24,
                    "b2": 22,
                    "b3": 20,
                    "b4": 18,
                    "b5": 18,
                    "b7": 12 if is_hub else 10,
                    "b8": 14 if is_hub else 0,
                    "b9": 14 if is_hub else 10,
                    "b10": 6 if is_hub else 4,
                    "b11": 8,
                    "b12": 8,
                    "b13": 8,
                    "b14": 8,
                },
                ships={"s3": 20, "s1": 10, "s11": 10, "s4": 30, "s16": 2} if is_hub else {"s3": 4, "s1": 2},
                economy_rates={"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
            )
        )

    raid_planet = PlanetState(
        planet_id=RAID_PID,
        name="[RK] Forward-Base",
        coords="02:289:08",
        planet_type="raid",
        temperature=15,
        fields_used=raid_fields_used,
        fields_max=raid_fields_max,
        resources=raid_resources or Resources(3_000_000, 2_000_000, 1_500_000, 500_000),
        storage=raid_storage or Resources(10_000_000, 10_000_000, 10_000_000, 10_000_000),
        energy=raid_energy or EnergyBalance(produced=100, used=100),
        buildings=dict(raid_buildings if raid_buildings is not None else {"b7": 2, "b10": 2}),
        ships=dict(raid_ships if raid_ships is not None else {"s3": 10, "s4": 20}),
        building_offers=raid_offers,
        ship_offers=raid_ship_offers,
        economy_rates={"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
    )
    planets.append(raid_planet)

    return GameState(
        universe_id=31,
        user_id=103603,
        nickname="Cmdr",
        timestamp=now_ts,
        speedup_factor=20.0,
        active_planet_id=active_planet_id,
        planets=tuple(planets),
        researches={
            "r1": 12,
            "r2": 12,
            "r3": 10,
            "r4": 10,
            "r5": 10,
            "r6": 10,
            "r7": 10,
            "r8": 10,
            "r9": 10,
            "r12": 8,
            "r14": 8,
            "r15": 4,
        },
        active_queues=active_queues,
        fleet_alerts=fleet_alerts,
        raid_targets=raid_targets,
        tutorial=tutorial,
        specs=dict(specs if specs is not None else {"fleeter": 2}),
    )


def _base_cfg(**overrides: object) -> StrategyConfig:
    base: dict[str, object] = {
        "planner_mode": "priority",
        "max_planets": 14,
        "min_colony_fields": 300,
        "allow_multi_planet": True,
        "allow_transport": True,
        "allow_raids": True,
        "allow_colonize": False,
        "allow_galaxy_scan": False,
        "allow_research": True,
        "allow_shipyard": True,
        "merchant_mode": "on",
        "merchant_auto": True,
        "reserved_spy_slots": 0,
        "starbase_program_enabled": True,
        "hub_convoy_enabled": True,
        "hub_convoy_spice_floor": 100_000,
        "hub_convoy_min_load": 400_000,
    }
    base.update(overrides)
    return StrategyConfig(**base)


def test_raid_planet_count_gates_refusal_tracker_and_abandon_protection() -> None:
    rk_outbound = QueueJob(
        category="fleet",
        name="Raid-Colony -> 02:289:09",
        detail="Fleet en route (outbound)",
        remaining_seconds=1200.0,
        finish_ts=BASE_TS + 1200.0,
        origin_coords="02:380:01",
    )
    st = _make_14_normal_plus_1_raid_state(
        raid_fields_max=10,
        raid_fields_used=0,
        raid_buildings={},
        raid_ships={},
        active_queues=(rk_outbound,),
    )
    assert len(st.planets) == 15
    assert count_normal_planets_owned(st) == 14
    assert count_allocated_normal_planets(st) == 14  # raid planet & in-flight raid colony do NOT count!
    assert len(owned_normal_planet_ids(st)) == 14
    assert RAID_PID not in owned_normal_planet_ids(st)
    assert extract_in_flight_colonize_coords(st) == frozenset()
    assert extract_in_flight_raid_colonize_coords(st) == frozenset({"02:289:09"})

    # Program-gate & hand-off planet limits count normal planets only.
    assert program_gate_planet_limit(st, _base_cfg(max_planets=15)) == 15
    assert should_latch_program_phase(st, _base_cfg(max_planets=15)) is False  # 14/15 normal, raid doesn't count
    assert should_latch_program_phase(st, _base_cfg(max_planets=14)) is True  # 14/14 normal
    settled = settled_normal_planet_ids(st, _base_cfg(min_colony_fields=300))
    assert len(settled) == 14 and RAID_PID not in settled

    # Colony refusal tracker MUST ignore outbound Raid-Colony jobs even at 14/14 normal planets.
    class _FakeRefusalCtx:
        db = None
        strategy_config = _base_cfg(max_planets=14)
        colony_refusal_state = default_colony_refusal_state()

    ctx = _FakeRefusalCtx()
    refusals = evaluate_colony_refusals_for_ctx(ctx, st, now_ts=BASE_TS)  # type: ignore[arg-type]
    assert refusals == 0
    assert ctx.colony_refusal_state.get("pending_flights") == []
    assert ctx.colony_refusal_state.get("cap_planets") is None

    # Undersized-fresh-colony abandon rule MUST NEVER abandon a raid colony (even 10 fields & empty).
    raid_p = next(p for p in st.planets if p.planet_id == RAID_PID)
    assert is_undersized_fresh_colony(raid_p, st, 300) is False
    abandon_plan: list[PlannedAction] = []
    selected = select_planets_and_abandon_actions(
        st, raid_p, _base_cfg(allow_colonize=True, min_colony_fields=300), abandon_plan
    )
    assert not any(a.kind == "ABANDON_COLONY" and a.planet_id == RAID_PID for a in abandon_plan)
    assert any(p.planet_id == RAID_PID for p in selected)


def test_raid_planet_excluded_from_config_optimizer_and_ai_planner_stock() -> None:
    # Give the raid colony huge stock to confirm AI-Planner does NOT absorb raid stock into central_planet!
    st = _make_14_normal_plus_1_raid_state(
        raid_resources=Resources(99_000_000, 88_000_000, 77_000_000, 66_000_000),
    )
    co_res = run_config_optimizer(
        st,
        params={
            "pad_generic_colonies": False,
            "max_planets": 14,
            "horizon_years": None,
            "catalogue_grid_size": 32,
            "catalogue_priority_steps": 1,
            "hill_climb_step_sizes": [1],
            "ga_population_size": 4,
            "ga_generations": 2,
            "ga_random_seed": 20261125,
        },
    )
    co_pids = {int(p["planet_id"]) for p in co_res["planets"]}
    assert len(co_pids) == 14
    assert RAID_PID not in co_pids

    problem = build_path_problem(st, co_res)
    prob_pids = {int(p["planet_id"]) for p in problem["planets"]}
    assert len(prob_pids) == 14
    assert RAID_PID not in prob_pids

    # Central planet stock must NOT include the raid colony's 99M/88M/77M/66M stock.
    hub_prob = next(p for p in problem["planets"] if int(p["planet_id"]) == HUB_PID)
    hub_live = next(p for p in st.planets if p.planet_id == HUB_PID)
    hub_res = tuple(int(v) for v in hub_prob["resources"])
    assert hub_res == (
        hub_live.resources.pig_iron,
        hub_live.resources.metal,
        hub_live.resources.kryptonite,
        hub_live.resources.spice,
    )

    # Live AI reconcile & fill emit zero actions on the raid colony.
    reconciled_acts, _reconciled_meta = reconcile_live_ai_actions(
        st, {"steps": [], "target_config": co_res}, config=_base_cfg(planner_mode="ai_planner")
    )
    assert not any(a.planet_id == RAID_PID for a in reconciled_acts)
    filled = plan_live_fill_actions(
        st,
        {"steps": [], "target_config": co_res},
        _base_cfg(planner_mode="ai_planner", ai_adaptive_execution=True),
        reconciled_acts,
    )
    assert not any(a.planet_id == RAID_PID for a in filled)


def test_raid_planet_ignored_by_hub_starbase_shipyard_lender_furnace_merchant_and_solar() -> None:
    # Make raid planet artificially look like a tempting lab/hub/shipyard/furnace/merchant/solar target.
    raid_ship_offers = (
        UnitOffer("ship", 3, "Large Transporter", 10, Resources(20_000, 20_000, 10_000, 0), True, "ship[3]"),
        UnitOffer("ship", 9, "Solar cell", 0, Resources(0, 1_500, 1_000, 0), True, "ship[9]"),
        UnitOffer("ship", 16, "Starbase", 0, Resources(0, 10_000_000, 10_000_000, 2_000_000), True, "ship[16]"),
    )
    st = _make_14_normal_plus_1_raid_state(
        raid_buildings={"b2": 20, "b7": 25, "b8": 25, "b9": 25, "b10": 10},
        raid_resources=Resources(15_000_000, 15_000_000, 15_000_000, 5_000_000),
        raid_storage=Resources(16_000_000, 16_000_000, 16_000_000, 16_000_000),
        raid_energy=EnergyBalance(produced=100, used=2_000),
        raid_ships={"s3": 10, "s16": 99},
        raid_ship_offers=raid_ship_offers,
    )
    cfg = _base_cfg(
        solar_cells_mode="trial",
        solar_cells_trial_planet_id=RAID_PID,
        merchant_mode="on",
        merchant_auto=True,
        merchant_pig_keep_hours=0.0,
    )

    # 1. Hub & lab selection ignore raid planet.
    hub = select_hub_planet(st)
    assert hub is not None and hub.planet_id != RAID_PID
    lab = select_lab_planet(st)
    assert lab is not None and lab.planet_id != RAID_PID

    # 2. Starbase program ignores raid planet.
    assert count_docked_starbases(st) == 2  # only Hub's 2x s16, NOT raid's 99x s16
    sb_acts = plan_starbase_program_actions(st, cfg)
    assert not any(a.planet_id == RAID_PID for a in sb_acts)
    sb_gather = plan_starbase_gather_actions(st, cfg)
    assert not any(a.planet_id == RAID_PID or a.target_id == RAID_PID for a in sb_gather)

    # 3. Shipyard quotas & raid-cargo ship builds ignore raid planet.
    raid_p = next(p for p in st.planets if p.planet_id == RAID_PID)
    raid_offers_map = {o.unit_id: o for o in raid_p.ship_offers}
    assert plan_planet_shipyard_targets(st, raid_p, raid_offers_map, cfg) == []
    rc_acts = plan_raid_cargo_actions(st, cfg)
    assert not any(a.planet_id == RAID_PID for a in rc_acts)

    # 4. Interplanet supply transports & hub lender ignore raid planet.
    tr_acts = plan_interplanet_transports(
        st, cfg, existing_plan=(), priority_resource_need={RAID_PID: Resources(0, 500_000, 0, 0)}
    )
    assert not any(a.planet_id == RAID_PID or a.target_id == RAID_PID for a in tr_acts)
    lender_sum = summarize_hub_lender(st, cfg, actions=tr_acts)
    assert lender_sum is not None

    # 5. Blast furnace throttling ignores raid planet.
    assert plan_blast_furnace_throttle(st, raid_p, [], cfg, now_ts=BASE_TS) is None
    ai_bf = plan_ai_blast_furnace_throttles(st, (), (), cfg, now_ts=BASE_TS)
    assert not any(a.planet_id == RAID_PID for a in ai_bf)

    # 6. Merchant ignores raid planet (zero trades on RAID_PID).
    merch_acts = plan_merchant_actions(st, cfg, existing_plan=(), now_ts=BASE_TS)
    assert not any(a.planet_id == RAID_PID for a in merch_acts)

    # 7. Solar cells & full priority plan emit zero solar cell / shipyard builds on raid planet.
    all_acts = plan_actions(st, config=cfg, now_ts=BASE_TS)
    assert not any(
        a.planet_id == RAID_PID and a.kind in ("BUILD_SHIP", "BUILD_DEFENSE", "MERCHANT_TRADE", "SET_ECONOMY_RATE")
        for a in all_acts
    )


def test_raid_planet_hub_convoy_collects_loot_and_raids_launch_using_own_slots() -> None:
    # Daytime baseline (10:13 UTC): a ~1h12m colony-to-hub convoy lands ~11:25 UTC outside the 23:00-06:00 night lull.
    day_ts = BASE_TS - 12 * 3600.0
    spacia_near_raid = {
        "coords": "02:289:11",
        "owner": "Spacia",
        "planet_name": "Spacia",
        "is_spacia": True,
        "status_color": "purple",
        "has_spy_intel": True,
        "last_spied_ts": day_ts - 120.0,
        "resources": {"pig_iron": 200_000, "metal": 400_000, "kryptonite": 200_000, "spice": 100_000},
        "fleet": {},
        "defense": {},
    }
    # Raid planet has b10=2 -> 3 fleet slots (1 + b10). Put 1 fleet in flight -> 2 slots free (1 raid + 1 convoy).
    one_flight = QueueJob(
        category="fleet",
        name="Attack -> 02:289:05",
        detail="Fleet en route (outbound)",
        remaining_seconds=500.0,
        origin_coords="02:289:08",
    )
    st_free = _make_14_normal_plus_1_raid_state(
        now_ts=day_ts,
        raid_buildings={"b7": 2, "b10": 2},
        raid_resources=Resources(5_000_000, 1_200_000, 800_000, 400_000),
        raid_ships={"s3": 20},
        active_queues=(one_flight,),
        raid_targets=(spacia_near_raid,),
    )
    cfg = _base_cfg(
        allow_raids=True,
        allow_transport=True,
        hub_convoy_enabled=True,
        hub_convoy_spice_floor=100_000,
        colony_escape_reserved_slots=0,
    )

    # Target discovery includes raid-colony coords so nearby targets get short raid reach from the raid base.
    disc_origins, _ref_ships = raid_origins_and_reference_ships(st_free)
    assert "02:289:08" in disc_origins

    acts_free = plan_actions(st_free, config=cfg, now_ts=day_ts)
    raid_attacks = [a for a in acts_free if a.kind == "ATTACK" and a.planet_id == RAID_PID and a.executable_now]
    assert len(raid_attacks) == 1
    assert "02:289:11" in raid_attacks[0].target_name

    raid_convoys = [
        a
        for a in acts_free
        if a.kind == "TRANSPORT"
        and a.planet_id == RAID_PID
        and a.target_id == HUB_PID
        and a.reason.startswith("Hub convoy:")
    ]
    assert len(raid_convoys) == 1
    assert raid_convoys[0].executable_now is True
    # Keeps 100k Spice floor, ignores Pig iron, collects M + K + excess S!
    assert raid_convoys[0].cost == Resources(pig_iron=0, metal=1_200_000, kryptonite=800_000, spice=300_000)
    convoy_summary_before = summarize_hub_convoy(st_free, cfg, actions=(), now_ts=day_ts)
    assert int(convoy_summary_before["waiting_colonies"]) >= 1
    convoy_summary_after = summarize_hub_convoy(st_free, cfg, actions=acts_free, now_ts=day_ts)
    assert int(convoy_summary_after["waiting_colonies"]) == 0

    # Now saturate ALL 3 slots on the raid planet (1 + b10 = 3/3 used) while all 14 normal planets have free slots.
    three_flights = (
        QueueJob(
            category="fleet",
            name="Attack -> 02:289:05",
            detail="Outbound",
            remaining_seconds=500.0,
            origin_coords="02:289:08",
        ),
        QueueJob(
            category="fleet",
            name="Attack -> 02:289:06",
            detail="Outbound",
            remaining_seconds=600.0,
            origin_coords="02:289:08",
        ),
        QueueJob(
            category="fleet",
            name="Attack -> 02:289:07",
            detail="Outbound",
            remaining_seconds=700.0,
            origin_coords="02:289:08",
        ),
    )
    st_full = replace(st_free, active_queues=three_flights)
    acts_full = plan_actions(st_full, config=cfg, now_ts=day_ts)
    # Zero executable raids may start from RAID_PID when its own 1+b10=3 slots are full!
    assert not any(a.kind == "ATTACK" and a.planet_id == RAID_PID and a.executable_now for a in acts_full)


def test_raid_planet_never_receives_station_and_escape_flight_works() -> None:
    # 1. STATION towards a raid planet is NEVER planned even with b10=5 and zero ships on RAID_PID.
    st_station = _make_14_normal_plus_1_raid_state(
        raid_buildings={"b7": 2, "b10": 5},
        raid_ships={},
        raid_targets=({"coords": "02:289:12", "has_debris": True, "debris_metal": 80_000},),
    )
    station_acts = plan_interplanet_stationing(st_station, _base_cfg())
    assert not any(a.target_id == RAID_PID or "02:289:08" in a.target_name for a in station_acts)

    # Executor ALSO refuses manual STATION targeting the raid colony.
    manual_station = PlannedAction(
        priority="P2",
        kind="STATION",
        planet_id=HUB_PID,
        planet_coords="02:380:01",
        target_id=RAID_PID,
        target_name="Station -> 02:289:08 ([RK] Forward-Base) [5x s3]",
        reason="Manual station attempt to raid colony",
        executable_now=True,
    )
    ex = ActionExecutor(dry_run=False, allow_transport=True, action_delay_range=(0.0, 0.0))
    res_st = ex.execute_action(MagicMock(spec=GameBrowserClient), st_station, manual_station)
    assert res_st.executed is False
    assert "raid" in res_st.message.lower()

    # 2. Escape flight FROM the raid planet works cleanly on an incoming hostile FleetAlert.
    hostile = FleetAlert(
        mission="ATTACK",
        hostile=True,
        summary="Incoming attack on [02:289:08] [RK] Forward-Base",
        origin_coords="02:289:01",
        target_coords="02:289:08",
        target_name="[RK] Forward-Base",
        remaining_seconds=600.0,
        arrival_ts=BASE_TS + 600.0,
    )
    st_escape = _make_14_normal_plus_1_raid_state(
        raid_resources=Resources(100_000, 400_000, 300_000, 200_000),
        raid_ships={"s3": 10},
        fleet_alerts=(hostile,),
    )
    esc_acts = plan_actions(st_escape, config=_base_cfg(allow_fleetsave=True), now_ts=BASE_TS)
    assert any(a.kind == "ALERT_HOSTILE" and a.priority == "P0" and a.planet_id == RAID_PID for a in esc_acts)
    escapes = [a for a in esc_acts if a.kind == "ESCAPE_FLIGHT" and a.priority == "P0" and a.planet_id == RAID_PID]
    assert len(escapes) == 1
    assert escapes[0].executable_now is True
    assert not escapes[0].cost.is_zero()


def test_raid_planet_zero_auto_builds_and_manual_allowed_list_enforced_with_365d_invariance() -> None:
    # Allowed list: ONLY {b7, b9, b10, b15, b16, b17, b18}.
    for bid in range(1, 22):
        assert is_building_allowed_on_planet_type("raid", bid) is (bid in ALLOWED_RAID_BUILDINGS)

    # Offer BOTH allowed and forbidden buildings on RAID_PID, make RAID_PID active, negative energy, overflow storage, AND open tutorial!
    raid_offers = (
        BuildingOffer(1, "Pig iron mine", 0, 1, Resources(100, 50, 0, 0), True, "Build", build_href="?b=1"),
        BuildingOffer(4, "Thermosolar plant", 0, 1, Resources(100, 50, 0, 0), True, "Build", build_href="?b=4"),
        BuildingOffer(7, "Development center", 2, 3, Resources(1_000, 1_000, 500, 0), True, "Build", build_href="?b=7"),
        BuildingOffer(9, "Weapons factory", 0, 1, Resources(1_000, 1_000, 500, 0), True, "Build", build_href="?b=9"),
        BuildingOffer(10, "Fleet base", 2, 3, Resources(1_000, 1_000, 500, 0), True, "Build", build_href="?b=10"),
        BuildingOffer(11, "Pig iron warehouse", 0, 1, Resources(500, 500, 0, 0), True, "Build", build_href="?b=11"),
        BuildingOffer(15, "Shield dome", 0, 1, Resources(5_000, 5_000, 2_000, 0), True, "Build", build_href="?b=15"),
        BuildingOffer(16, "Teleporter", 0, 1, Resources(5_000, 5_000, 2_000, 0), True, "Build", build_href="?b=16"),
        BuildingOffer(
            17, "Energy technology", 0, 1, Resources(5_000, 5_000, 2_000, 0), True, "Build", build_href="?b=17"
        ),
        BuildingOffer(
            18, "Spacia-Observatory", 0, 1, Resources(5_000, 5_000, 2_000, 0), True, "Build", build_href="?b=18"
        ),
    )
    tut = TutorialStatus(
        step=2,
        total_steps=11,
        tasks=(TutorialTask("Build Development center 3", "Development center", 7, 2, 3, "building", "b7"),),
    )

    # Automatic planner emits ZERO builds/waits/demolitions on RAID_PID across ±365-day clock shifts!
    cfg = _base_cfg()
    baseline_raid_kinds: set[str] | None = None
    for delta in (-365 * 86_400.0, 0.0, 365 * 86_400.0):
        ts = BASE_TS + delta
        st = _make_14_normal_plus_1_raid_state(
            now_ts=ts,
            active_planet_id=RAID_PID,
            raid_buildings={"b7": 2, "b10": 2},
            raid_resources=Resources(9_900_000, 9_900_000, 9_900_000, 9_900_000),
            raid_storage=Resources(10_000_000, 10_000_000, 10_000_000, 10_000_000),
            raid_energy=EnergyBalance(produced=0, used=500),
            raid_offers=raid_offers,
            tutorial=tut,
        )
        acts = plan_actions(st, config=cfg, now_ts=ts)
        raid_acts = [a for a in acts if a.planet_id == RAID_PID]
        forbidden_auto_kinds = {
            "BUILD",
            "WAIT_RESOURCES",
            "DEMOLISH_BUILDING",
            "BUILD_SHIP",
            "BUILD_DEFENSE",
            "RESEARCH",
        }
        assert not any(a.kind in forbidden_auto_kinds for a in raid_acts)
        # Hub convoy still works on RAID_PID across all ±365d shifts.
        assert any(
            a.kind == "TRANSPORT" and a.target_id == HUB_PID and a.reason.startswith("Hub convoy:") for a in raid_acts
        )
        kinds_set = {a.kind for a in raid_acts}
        if baseline_raid_kinds is None:
            baseline_raid_kinds = kinds_set
        else:
            assert kinds_set == baseline_raid_kinds

    # Explicit operator manual build via find_build_action enforces the exact allowed list.
    st_manual = _make_14_normal_plus_1_raid_state(
        active_planet_id=RAID_PID,
        raid_buildings={"b7": 2, "b10": 2},
        raid_offers=raid_offers,
    )
    for bid in sorted(ALLOWED_RAID_BUILDINGS):
        act_ok = find_build_action(st_manual, bid, RAID_PID)
        assert act_ok.executable_now is True, f"Expected allowed b{bid} to be buildable manually on raid planet"
    for bid in (1, 4, 8, 11):
        act_bad = find_build_action(st_manual, bid, RAID_PID)
        assert act_bad.executable_now is False
        assert "not allowed" in act_bad.reason.lower()
