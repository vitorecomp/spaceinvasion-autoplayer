"""Focused tests for concentrated one-colony build pooling, busy donors, and fragmented waves."""

from __future__ import annotations

from dataclasses import replace

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, QueueJob, Resources
from backend.planner.heuristics.transport_station import plan_interplanet_transports

NOW: float = 1_760_000_000.0


def _cfg(**overrides: object) -> StrategyConfig:
    base = StrategyConfig(
        allow_transport=True,
        allow_multi_planet=True,
        planner_mode="ai_planner",
        ai_adaptive_execution=True,
        economy_focus="starbases",
        hub_lender_enabled=True,
        hub_lender_reserve_mode="capacity",
        hub_convoy_enabled=False,
        starbase_program_enabled=True,
        starbase_queue_horizon_hours=12.0,
        recycler_transport_reserve=0,
        colony_escape_reserved_slots=0,
        full_boost_enabled=True,
    )
    return replace(base, **overrides)  # type: ignore[arg-type]


def _planet(
    pid: int,
    coords: str,
    *,
    name: str | None = None,
    res: Resources = Resources(),
    storage: Resources = Resources(50_000_000, 50_000_000, 50_000_000, 1_000_000),
    ships: dict[str, int] | None = None,
    buildings: dict[str, int] | None = None,
) -> PlanetState:
    b_map = dict(buildings or {"b1": 12, "b2": 12, "b3": 12, "b4": 12, "b7": 10, "b8": 10, "b9": 10})
    return PlanetState(
        planet_id=pid,
        name=name or f"Colony-{pid}",
        coords=coords,
        planet_type="normal",
        temperature=30,
        fields_used=80,
        fields_max=350,
        resources=res,
        storage=storage,
        energy=EnergyBalance(produced=500, used=100),
        buildings=b_map,
        ships=dict(ships or {}),
    )


def _wait_step(
    pid: int,
    coords: str,
    rank: int,
    *,
    cost: Resources,
    missing: Resources,
    label: str = "Development center L12",
    suffix: str = "payback 2.0d",
) -> PlannedAction:
    return PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=pid,
        planet_coords=coords,
        target_id=7,
        target_name=label,
        target_level=12,
        cost=cost,
        missing=missing,
        reason=f"AI-Planner #{rank}: build {label} ({suffix})",
        executable_now=False,
    )


def _state(
    *planets: PlanetState,
    queues: tuple[QueueJob, ...] = (),
    researches: dict[str, int] | None = None,
    speedup_factor: float = 20.0,
) -> GameState:
    return GameState(
        universe_id=1,
        user_id=1,
        nickname="tester",
        timestamp=NOW,
        planets=tuple(planets),
        active_planet_id=planets[0].planet_id,
        researches=dict(researches or {"r1": 10, "r4": 8, "r5": 8, "r6": 8}),
        active_queues=queues,
        speedup_factor=speedup_factor,
    )


def test_hub_wait_step_lends_to_earlier_borrower_while_protecting_research_and_starbases() -> None:
    # Hub holds 30M Pig (>=85% of 35M storage -> 0 cushion) + exact 7-starbase horizon reserve (21M M, 14M K, 3.5M S)
    # and has a 5.5M Pig research step reserved -> pure lendable surplus for #186 is 0, wait-pool is 24.5M Pig.
    hub = _planet(
        100,
        "02:380:12",
        name="Hub",
        res=Resources(pig_iron=30_000_000, metal=21_000_000, kryptonite=14_000_000, spice=4_000_000),
        storage=Resources(pig_iron=35_000_000, metal=24_000_000, kryptonite=16_000_000, spice=4_000_000),
        ships={"s3": 1000},
        buildings={"b1": 12, "b2": 12, "b3": 12, "b4": 12, "b7": 12, "b8": 12, "b9": 13, "b17": 0},
    )
    borrower = _planet(
        103,
        "02:380:04",
        res=Resources(pig_iron=5_000_000, metal=0, kryptonite=0, spice=100_000),
        storage=Resources(pig_iron=60_000_000, metal=60_000_000, kryptonite=60_000_000, spice=5_000_000),
    )
    hub_research = PlannedAction(
        priority="P1",
        kind="RESEARCH",
        planet_id=100,
        planet_coords="02:380:12",
        target_id=1,
        target_name="Mining technology",
        target_level=11,
        cost=Resources(pig_iron=5_500_000),
        missing=Resources(pig_iron=5_500_000),
        reason="Research queue: Mining technology L11 (waiting)",
        executable_now=False,
    )
    hub_wait = _wait_step(
        100,
        "02:380:12",
        186,
        cost=Resources(pig_iron=24_500_000, kryptonite=1_000_000),
        missing=Resources(kryptonite=1_000_000),
    )
    b_wait = _wait_step(
        103,
        "02:380:04",
        3,
        cost=Resources(pig_iron=30_000_000, metal=5_000_000),
        missing=Resources(pig_iron=25_000_000, metal=5_000_000),
    )
    st = _state(hub, borrower, researches={"r1": 10, "r4": 8, "r5": 8, "r6": 8, "r15": 2})
    needs = {
        103: Resources(pig_iron=25_000_000, metal=5_000_000),
        100: Resources(kryptonite=1_000_000),
    }

    acts = plan_interplanet_transports(
        st, _cfg(), [b_wait, hub_wait, hub_research], now_ts=NOW, priority_resource_need=needs
    )
    loans = [a for a in acts if a.kind == "TRANSPORT" and a.planet_id == 100 and a.target_id == 103]
    assert len(loans) == 1
    assert loans[0].cost.pig_iron == 24_500_000
    assert loans[0].cost.metal == 0
    assert loans[0].cost.kryptonite == 0
    assert "Plan order loan" in loans[0].reason

    # Earlier-ranked Hub step (#2 < #3) must never lend to a later borrower step.
    hub_earlier = _wait_step(
        100,
        "02:380:12",
        2,
        cost=Resources(pig_iron=24_500_000, kryptonite=1_000_000),
        missing=Resources(kryptonite=1_000_000),
    )
    assert (
        plan_interplanet_transports(
            st, _cfg(), [hub_earlier, b_wait, hub_research], now_ts=NOW, priority_resource_need=needs
        )
        == []
    )


def test_two_donor_convergence_onto_one_top_idle_colony() -> None:
    dest = _planet(
        201, "02:380:04", res=Resources(spice=500), storage=Resources(40_000_000, 40_000_000, 40_000_000, 500)
    )
    donor_a = _planet(
        202,
        "02:380:06",
        res=Resources(pig_iron=6_255_000, spice=500),
        storage=Resources(40_000_000, 40_000_000, 40_000_000, 500),
        ships={"s3": 300},
    )
    donor_b = _planet(
        203,
        "02:380:08",
        res=Resources(pig_iron=5_155_000, spice=500),
        storage=Resources(40_000_000, 40_000_000, 40_000_000, 500),
        ships={"s3": 300},
    )
    other = _planet(
        204, "02:380:10", res=Resources(spice=500), storage=Resources(40_000_000, 40_000_000, 40_000_000, 500)
    )
    plan = [
        _wait_step(201, "02:380:04", 3, cost=Resources(pig_iron=11_400_000), missing=Resources(pig_iron=11_400_000)),
        _wait_step(204, "02:380:10", 8, cost=Resources(pig_iron=5_000_000), missing=Resources(pig_iron=5_000_000)),
        _wait_step(
            202,
            "02:380:06",
            20,
            cost=Resources(pig_iron=8_000_000, metal=1_000_000),
            missing=Resources(metal=1_000_000),
        ),
        _wait_step(
            203,
            "02:380:08",
            30,
            cost=Resources(pig_iron=7_000_000, metal=1_000_000),
            missing=Resources(metal=1_000_000),
        ),
    ]
    needs = {
        201: Resources(pig_iron=11_400_000),
        204: Resources(pig_iron=5_000_000),
        202: Resources(metal=1_000_000),
        203: Resources(metal=1_000_000),
    }

    acts = plan_interplanet_transports(
        _state(dest, donor_a, donor_b, other), _cfg(), plan, now_ts=NOW, priority_resource_need=needs
    )
    by_donor = {a.planet_id: a for a in acts if a.kind == "TRANSPORT"}
    assert set(by_donor) == {202, 203}
    assert all(a.target_id == 201 for a in by_donor.values())
    assert by_donor[202].cost.pig_iron == 6_250_000
    assert by_donor[203].cost.pig_iron == 5_150_000


def test_fragmented_pool_completion_dispatches_full_wave_and_blocks_lone_fragment() -> None:
    dest = _planet(
        301, "02:380:04", res=Resources(spice=500), storage=Resources(40_000_000, 40_000_000, 40_000_000, 500)
    )
    donors = [
        _planet(
            302 + idx,
            f"02:380:{6 + idx:02d}",
            res=Resources(pig_iron=2_405_000, spice=500),
            storage=Resources(40_000_000, 40_000_000, 40_000_000, 500),
            ships={"s3": 120},
        )
        for idx in range(5)
    ]
    plan_dest = _wait_step(
        301, "02:380:04", 3, cost=Resources(pig_iron=12_000_000), missing=Resources(pig_iron=12_000_000)
    )
    donor_steps = [
        _wait_step(
            d.planet_id,
            d.coords,
            21 + idx,
            cost=Resources(pig_iron=3_000_000, metal=1_000_000),
            missing=Resources(metal=1_000_000),
        )
        for idx, d in enumerate(donors)
    ]
    needs_all = {301: Resources(pig_iron=12_000_000), **{d.planet_id: Resources(metal=1_000_000) for d in donors}}

    # 1 lone 2.4M donor (< 25% of 12M) and 4 donors (9.6M < 12M) must NOT trigger fragmented loans.
    assert (
        plan_interplanet_transports(
            _state(dest, donors[0]), _cfg(), [plan_dest, donor_steps[0]], now_ts=NOW, priority_resource_need=needs_all
        )
        == []
    )
    assert (
        plan_interplanet_transports(
            _state(dest, *donors[:4]),
            _cfg(),
            [plan_dest, *donor_steps[:4]],
            now_ts=NOW,
            priority_resource_need=needs_all,
        )
        == []
    )

    # 5 donors jointly close 100% of the 12M shortfall -> full wave of 5 transports dispatches.
    acts = plan_interplanet_transports(
        _state(dest, *donors), _cfg(), [plan_dest, *donor_steps], now_ts=NOW, priority_resource_need=needs_all
    )
    assert len(acts) == 5
    assert all(a.target_id == 301 and a.cost.pig_iron == 2_400_000 for a in acts)
    assert sum(a.cost.pig_iron for a in acts) == 12_000_000


def test_idle_before_busy_priority_and_busy_long_donor_eligibility() -> None:
    busy_7 = _planet(
        401,
        "02:380:04",
        res=Resources(pig_iron=6_005_000, spice=500),
        storage=Resources(40_000_000, 40_000_000, 40_000_000, 500),
        ships={"s3": 300},
    )
    idle_10 = _planet(
        402,
        "02:380:06",
        res=Resources(pig_iron=0, spice=500),
        storage=Resources(40_000_000, 40_000_000, 40_000_000, 500),
        ships={"s3": 300},
    )
    donor_20 = _planet(
        403,
        "02:380:08",
        res=Resources(pig_iron=6_005_000, spice=500),
        storage=Resources(40_000_000, 40_000_000, 40_000_000, 500),
        ships={"s3": 300},
    )
    q_busy_4h = QueueJob(
        category="building",
        name="Metal refinery 14",
        building_id=2,
        target_level=14,
        remaining_seconds=14_400.0,
        origin_coords="02:380:04",
    )

    # 1. Idle #10 sorts strictly ahead of busy #7 when competing for a single donor's stock.
    busy_step = _wait_step(
        401,
        "02:380:04",
        7,
        cost=Resources(pig_iron=6_000_000, metal=1_000_000),
        missing=Resources(pig_iron=6_000_000, metal=1_000_000),
        suffix="build queue full",
    )
    idle_step = _wait_step(
        402, "02:380:06", 10, cost=Resources(pig_iron=6_000_000), missing=Resources(pig_iron=6_000_000)
    )
    donor_step = _wait_step(
        403, "02:380:08", 20, cost=Resources(pig_iron=8_000_000, metal=1_000_000), missing=Resources(metal=1_000_000)
    )
    busy_empty = replace(busy_7, resources=Resources(pig_iron=0, spice=500))
    acts_prio = plan_interplanet_transports(
        _state(busy_empty, idle_10, donor_20, queues=(q_busy_4h,)),
        _cfg(),
        [busy_step, idle_step, donor_step],
        now_ts=NOW,
        priority_resource_need={
            401: Resources(pig_iron=6_000_000, metal=1_000_000),
            402: Resources(pig_iron=6_000_000),
            403: Resources(metal=1_000_000),
        },
    )
    assert [(a.planet_id, a.target_id, a.cost.pig_iron) for a in acts_prio] == [(403, 402, 6_000_000)]

    # 2. Busy-long (>=2h) donor #7 can lend to idle borrower #10 even though 7 <= 10.
    busy_donor_step = _wait_step(
        401,
        "02:380:04",
        7,
        cost=Resources(pig_iron=8_000_000, metal=1_000_000),
        missing=Resources(metal=1_000_000),
        suffix="build queue full",
    )
    acts_busy_lend = plan_interplanet_transports(
        _state(busy_7, idle_10, queues=(q_busy_4h,)),
        _cfg(),
        [busy_donor_step, idle_step],
        now_ts=NOW,
        priority_resource_need={401: Resources(metal=1_000_000), 402: Resources(pig_iron=6_000_000)},
    )
    assert [(a.planet_id, a.target_id, a.cost.pig_iron) for a in acts_busy_lend] == [(401, 402, 6_000_000)]

    # 3. Short-busy (<2h) donor #7 must NOT lend earlier->later to #10 even with '(build queue full)'.
    q_busy_1h = replace(q_busy_4h, remaining_seconds=3600.0)
    assert (
        plan_interplanet_transports(
            _state(busy_7, idle_10, queues=(q_busy_1h,)),
            _cfg(),
            [busy_donor_step, idle_step],
            now_ts=NOW,
            priority_resource_need={401: Resources(metal=1_000_000), 402: Resources(pig_iron=6_000_000)},
        )
        == []
    )

    # 4. Idle earlier #10 does NOT lend to idle later #50.
    idle_50_step = replace(
        idle_step, planet_id=402, planet_coords="02:380:06", reason="AI-Planner #50: build Development center L12"
    )
    idle_10_donor = replace(busy_donor_step, reason="AI-Planner #10: build Development center L12 (payback 2.0d)")
    assert (
        plan_interplanet_transports(
            _state(busy_7, idle_10),
            _cfg(),
            [idle_10_donor, idle_50_step],
            now_ts=NOW,
            priority_resource_need={401: Resources(metal=1_000_000), 402: Resources(pig_iron=6_000_000)},
        )
        == []
    )

    # 5. Busy-long #7 must NOT lend forward to ANOTHER busy colony #10.
    q_busy_10 = replace(q_busy_4h, origin_coords="02:380:06")
    assert (
        plan_interplanet_transports(
            _state(busy_7, idle_10, queues=(q_busy_4h, q_busy_10)),
            _cfg(),
            [busy_donor_step, idle_step],
            now_ts=NOW,
            priority_resource_need={401: Resources(metal=1_000_000), 402: Resources(pig_iron=6_000_000)},
        )
        == []
    )


def test_hub_wait_step_with_spare_metal_defers_partial_loan_and_combines_in_pass1() -> None:
    # Qualified Hub holds 24.5M Pig in #186 + 25M Metal (4M spare above 21M 7-starbase horizon reserve).
    hub = _planet(
        500,
        "02:380:12",
        name="Hub",
        res=Resources(pig_iron=24_500_000, metal=25_000_000, kryptonite=14_000_000, spice=4_000_000),
        storage=Resources(pig_iron=28_000_000, metal=29_000_000, kryptonite=16_000_000, spice=4_000_000),
        ships={"s3": 1000},
        buildings={"b1": 12, "b2": 12, "b3": 12, "b4": 12, "b7": 12, "b8": 12, "b9": 13, "b17": 0},
    )
    col_3 = _planet(
        503,
        "02:380:04",
        res=Resources(spice=500),
        storage=Resources(40_000_000, 40_000_000, 40_000_000, 500),
    )
    hub_wait = _wait_step(
        500,
        "02:380:12",
        186,
        cost=Resources(pig_iron=24_500_000, kryptonite=1_000_000),
        missing=Resources(kryptonite=1_000_000),
    )
    col_3_wait = _wait_step(
        503,
        "02:380:04",
        3,
        cost=Resources(pig_iron=11_400_000, metal=2_000_000),
        missing=Resources(pig_iron=11_400_000, metal=2_000_000),
    )
    st = _state(hub, col_3, researches={"r1": 10, "r4": 8, "r5": 8, "r6": 8, "r15": 2})
    needs = {503: Resources(pig_iron=11_400_000, metal=2_000_000), 500: Resources(kryptonite=1_000_000)}

    acts = plan_interplanet_transports(st, _cfg(), [col_3_wait, hub_wait], now_ts=NOW, priority_resource_need=needs)
    assert [(a.planet_id, a.target_id, a.cost.pig_iron, a.cost.metal) for a in acts] == [
        (500, 503, 11_400_000, 2_000_000)
    ]

    # When Hub lacks Pig and sends a partial Hub loan (2.06M Metal), #3 still receives 11.4M Pig from Col7.
    hub_metal_only = replace(
        hub, resources=Resources(pig_iron=0, metal=25_000_000, kryptonite=14_000_000, spice=4_000_000)
    )
    col_7 = _planet(
        507,
        "02:380:08",
        res=Resources(pig_iron=11_405_000, spice=500),
        storage=Resources(40_000_000, 40_000_000, 40_000_000, 500),
        ships={"s3": 400},
    )
    col_7_wait = _wait_step(
        507, "02:380:08", 7, cost=Resources(pig_iron=12_000_000, spice=1_000_000), missing=Resources(spice=1_000_000)
    )
    acts_split = plan_interplanet_transports(
        _state(hub_metal_only, col_3, col_7, researches={"r1": 10, "r4": 8, "r5": 8, "r6": 8, "r15": 2}),
        _cfg(),
        [col_3_wait, col_7_wait],
        now_ts=NOW,
        priority_resource_need={503: Resources(pig_iron=11_400_000, metal=2_000_000), 507: Resources(spice=1_000_000)},
    )
    to_col3 = [a for a in acts_split if a.target_id == 503]
    assert sum(a.cost.pig_iron for a in to_col3) == 11_400_000
    assert sum(a.cost.metal for a in to_col3) >= 2_000_000


def test_same_tick_same_resource_ping_pong_between_hub_and_colony_blocked() -> None:
    # Hub #186 (24.5M Pig, 66.7M short), idle #3 (11.4M short), busy 4h Col7 #7 (18.2M Pig, 6.8M short).
    hub = _planet(
        600,
        "02:380:12",
        name="Hub",
        res=Resources(pig_iron=24_500_000, metal=21_000_000, kryptonite=14_000_000, spice=4_000_000),
        storage=Resources(pig_iron=120_000_000, metal=24_000_000, kryptonite=16_000_000, spice=4_000_000),
        ships={"s3": 1000},
        buildings={"b1": 12, "b2": 12, "b3": 12, "b4": 12, "b7": 12, "b8": 12, "b9": 13, "b17": 0},
    )
    col_3 = _planet(
        603,
        "02:380:04",
        res=Resources(spice=500),
        storage=Resources(40_000_000, 40_000_000, 40_000_000, 500),
    )
    col_7 = _planet(
        607,
        "02:380:08",
        res=Resources(pig_iron=18_200_000, spice=500),
        storage=Resources(40_000_000, 40_000_000, 40_000_000, 500),
        ships={"s3": 800},
    )
    q_col7_4h = QueueJob(
        category="building",
        name="Metal refinery 14",
        building_id=2,
        target_level=14,
        remaining_seconds=14_400.0,
        origin_coords="02:380:08",
    )
    hub_wait = _wait_step(
        600,
        "02:380:12",
        186,
        cost=Resources(pig_iron=91_200_000),
        missing=Resources(pig_iron=66_700_000),
    )
    col3_wait = _wait_step(
        603, "02:380:04", 3, cost=Resources(pig_iron=11_400_000), missing=Resources(pig_iron=11_400_000)
    )
    col7_wait = _wait_step(
        607,
        "02:380:08",
        7,
        cost=Resources(pig_iron=25_000_000),
        missing=Resources(pig_iron=6_800_000),
        suffix="build queue full",
    )
    needs = {
        600: Resources(pig_iron=66_700_000),
        603: Resources(pig_iron=11_400_000),
        607: Resources(pig_iron=6_800_000),
    }

    acts = plan_interplanet_transports(
        _state(hub, col_3, col_7, queues=(q_col7_4h,), researches={"r1": 10, "r4": 8, "r5": 8, "r6": 8, "r15": 2}),
        _cfg(),
        [col3_wait, col7_wait, hub_wait],
        now_ts=NOW,
        priority_resource_need=needs,
    )
    pig_senders = {a.planet_id for a in acts if a.cost.pig_iron > 0}
    pig_receivers = {a.target_id for a in acts if a.cost.pig_iron > 0}
    assert pig_senders.isdisjoint(pig_receivers)
    assert not any(a.planet_id == 607 and a.target_id == 600 and a.cost.pig_iron > 0 for a in acts)
    assert sum(a.cost.pig_iron for a in acts if a.target_id == 603) == 11_400_000
