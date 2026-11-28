"""Regression & invariant tests for `#1018` `shipyard-quota`: empire quotas, Starbase/colony guards, and STATION refill."""

from __future__ import annotations

from dataclasses import replace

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
from backend.parsing.fleet_page import parse_station_ships_spec
from backend.planner.heuristics import (
    compute_infra_transport_targets,
    compute_spare_ship_budget,
    filter_shipyard_actions_by_spare_budget,
    plan_actions,
    plan_fleet_and_attack_actions,
    plan_interplanet_stationing,
    plan_planet_shipyard_targets,
)


def _offers(planet_ships: dict[str, int] | None = None) -> tuple[UnitOffer, ...]:
    ships = planet_ships or {}
    return (
        UnitOffer("ship", 1, "Small transport", ships.get("s1", 0), Resources(2_000, 2_000, 0, 0), True, "s1"),
        UnitOffer("ship", 2, "Large transport", ships.get("s2", 0), Resources(6_000, 6_000, 0, 0), True, "s2"),
        UnitOffer("ship", 4, "Small fighter", ships.get("s4", 0), Resources(3_000, 1_000, 0, 0), True, "s4"),
        UnitOffer("ship", 6, "Starcruiser", ships.get("s6", 0), Resources(0, 20_000, 7_000, 2_000), True, "s6"),
        UnitOffer("ship", 7, "Phoenix", ships.get("s7", 0), Resources(0, 35_000, 15_000, 5_000), True, "s7"),
        UnitOffer("ship", 8, "Colony ship", ships.get("s8", 0), Resources(0, 10_000, 20_000, 10_000), True, "s8"),
        UnitOffer("ship", 10, "Spy probe", ships.get("s10", 0), Resources(0, 0, 1_000, 200), True, "s10"),
        UnitOffer("ship", 11, "Recycler", ships.get("s11", 0), Resources(0, 10_000, 6_000, 2_000), True, "s11"),
        UnitOffer("ship", 13, "Battleship", ships.get("s13", 0), Resources(0, 45_000, 15_000, 0), True, "s13"),
        UnitOffer(
            "ship",
            16,
            "Imperial starbase",
            ships.get("s16", 0),
            Resources(0, 3_000_000, 2_000_000, 500_000),
            True,
            "s16",
        ),
    )


def _yard(
    pid: int,
    coords: str,
    *,
    name: str = "Yard",
    b9: int = 13,
    b10: int = 2,
    resources: Resources | None = None,
    ships: dict[str, int] | None = None,
    building_offers: tuple[BuildingOffer, ...] = (),
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        planet_type="normal",
        temperature=20,
        fields_used=60,
        fields_max=320,
        resources=resources or Resources(500_000, 500_000, 500_000, 200_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        energy=EnergyBalance(5000, 1000),
        buildings={"b1": 20, "b2": 18, "b3": 18, "b4": 15, "b5": 22, "b7": 8, "b8": 10, "b9": b9, "b10": b10},
        ships=ships or {},
        building_offers=building_offers,
        ship_offers=_offers(ships),
    )


def _state(
    planets: tuple[PlanetState, ...],
    *,
    now_ts: float = 1_700_000_100.0,
    researches: dict[str, int] | None = None,
    queues: tuple[QueueJob, ...] = (),
    shipyard_orders: dict[str, list[dict[str, object]]] | None = None,
    raid_targets: tuple[dict[str, object], ...] = (),
) -> GameState:
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="cmdr",
        timestamp=now_ts,
        planets=planets,
        active_planet_id=planets[0].planet_id,
        researches=researches
        or {"r1": 10, "r2": 10, "r3": 8, "r4": 8, "r5": 8, "r6": 10, "r13": 10, "r14": 6, "r15": 1},
        active_queues=queues,
        raid_stats={"shipyard_orders": shipyard_orders or {}},
        raid_targets=raid_targets,
    )


def test_empire_wide_quotas_across_four_shipyards_and_per_planet_infra() -> None:
    """Four shipyards share one empire-wide deficit per hull and emit at most one quota order per hull per cycle."""
    now_ts = 1_700_000_100.0
    p1 = _yard(101, "02:380:12", name="Hub")
    p2 = _yard(102, "02:381:05", name="ColA")
    p3 = _yard(103, "02:382:05", name="ColB")
    p4 = _yard(104, "02:383:05", name="ColC")
    targets = {
        "small-fighter": 12,
        "starcruiser": 6,
        "phoenix": 4,
        "battleship": 4,
        "spy-probe": 10,
        "recycler": 4,
        "colony-ship": 1,
    }
    cfg = StrategyConfig(
        allow_shipyard=True,
        allow_multi_planet=True,
        allow_colonize=False,
        allow_raids=False,
        shipyard_targets=targets,
        fleet_research_targets={},
    )
    st_open = _state((p1, p2, p3, p4), now_ts=now_ts)

    for mode_acts in (
        plan_fleet_and_attack_actions(st_open, config=cfg, now_ts=now_ts),
        plan_actions(st_open, config=replace(cfg, planner_mode="priority"), now_ts=now_ts),
    ):
        quota_ships = [
            a
            for a in mode_acts
            if a.kind == "BUILD_SHIP" and a.priority == "P2" and a.reason.startswith("Fleet build target")
        ]
        assert len(quota_ships) == len(targets)
        assert len({a.target_id for a in quota_ships}) == len(targets)

    # Empire-wide ownership distributed across colonies/docked/ledger closes quotas on ALL 4 yards.
    p1_full = replace(p1, ships={"s4": 6, "s6": 2, "s7": 2, "s10": 5})
    p2_full = replace(p2, ships={"s4": 6, "s6": 2, "s8": 1, "s10": 5, "s11": 2})
    p3_full = replace(p3, ships={"s6": 2, "s7": 2, "s11": 2})
    st_covered = _state(
        (p1_full, p2_full, p3_full, p4),
        now_ts=now_ts,
        shipyard_orders={
            "104": [
                {
                    "ts": now_ts - 10.0,
                    "planet_id": 104,
                    "planet_coords": p4.coords,
                    "ship_id": 13,
                    "quantity": 4,
                }
            ]
        },
    )
    assert [
        a
        for a in plan_fleet_and_attack_actions(st_covered, config=cfg, now_ts=now_ts)
        if a.kind == "BUILD_SHIP" and a.reason.startswith("Fleet build target")
    ] == []
    assert [
        a
        for a in plan_actions(st_covered, config=replace(cfg, planner_mode="priority"), now_ts=now_ts)
        if a.kind == "BUILD_SHIP" and a.reason.startswith("Fleet build target")
    ] == []

    # Per-planet infra_transport_targets remains per-planet even alongside empire quotas.
    cfg_ai = replace(cfg, ai_adaptive_execution=True, max_planets=4, shipyard_targets={"large-transport": 2})
    p1_tr = replace(p1, ships={"s2": 2, "s10": 5})
    st_infra = _state((p1_tr, p2), now_ts=now_ts)
    demand = {"cargo_per_hour_24h": 300_000.0, "round_trips_per_hour": 2.5, "realized_utilization": 0.5}
    infra = compute_infra_transport_targets(st_infra, cfg_ai, demand, now_ts=now_ts)
    assert len(infra) == 2
    p2_ships = plan_planet_shipyard_targets(
        st_infra, p2, {o.unit_id: o for o in p2.ship_offers}, cfg_ai, infra_transport_targets=infra, now_ts=now_ts
    )
    assert any(a.target_id == 2 and "[Plan infra cargo target]" in a.reason for a in p2_ships)


def test_escape_return_and_station_flights_prevent_refill_and_rebuild_1016_shape() -> None:
    """#1016 03:20->03:23 shape: escaping/returning garrison is not empty; outbound STATION is counted without adaptive."""
    now_ts = 1_700_000_100.0
    hub = _yard(
        201,
        "02:380:12",
        name="Hub",
        ships={"s4": 30, "s10": 5, "s11": 20, "s1": 6},
        resources=Resources(2_000_000, 2_000_000, 2_000_000, 500_000),
    )
    col = _yard(
        202,
        "02:381:05",
        name="#TA",
        ships={},
        resources=Resources(200_000, 200_000, 200_000, 50_000),
    )

    # 1. Default station_combat_hulls_enabled=False does NOT deploy combat hulls (even with 0 docked on #TA).
    st_empty = _state(
        (hub, col),
        now_ts=now_ts,
        raid_targets=({"coords": "02:381:09", "has_debris": True, "debris_metal": 80_000},),
    )
    cfg_default = StrategyConfig(allow_transport=True, allow_multi_planet=True, min_colony_fields=300)
    st_acts_default = plan_interplanet_stationing(st_empty, cfg_default, now_ts=now_ts)
    assert len(st_acts_default) == 1
    spec_def = parse_station_ships_spec(st_acts_default[0].target_name)
    assert spec_def.get("s11", 0) >= 2 and spec_def.get("s4", 0) == 0

    # 2. Even when station_combat_hulls_enabled=True, colony away on ESCAPE_FLIGHT (parsed or blank Returning) is NOT empty.
    cfg_combat_st = replace(cfg_default, station_combat_hulls_enabled=True)
    escape_job = QueueJob(
        "fleet",
        "Escape -> 02:380:12",
        remaining_seconds=900.0,
        origin_coords="02:381:05",
        detail="Outbound · 10x Small fighter",
    )
    st_escaping = _state((hub, col), now_ts=now_ts, queues=(escape_job,))
    assert plan_interplanet_stationing(st_escaping, cfg_combat_st, now_ts=now_ts) == []

    return_unparsed_job = QueueJob(
        "fleet",
        "↩ Save -> 02:381:05",
        remaining_seconds=300.0,
        origin_coords="02:381:05",
        detail="Returning",
    )
    st_returning = _state((hub, col), now_ts=now_ts, queues=(return_unparsed_job,))
    assert plan_interplanet_stationing(st_returning, cfg_combat_st, now_ts=now_ts) == []

    # 3. Donor with outbound STATION (10x s4) OR ESCAPE_FLIGHT (10x s4) keeps 30+10=40/40 even with ai_adaptive_execution=False.
    outbound_station = QueueJob(
        "fleet",
        "Station -> 02:381:05",
        remaining_seconds=180.0,
        origin_coords="02:380:12",
        detail="One-way · 10 Small fighter",
    )
    cfg_quota = StrategyConfig(
        allow_shipyard=True,
        allow_multi_planet=True,
        allow_colonize=False,
        allow_raids=False,
        ai_adaptive_execution=False,
        shipyard_targets={"small-fighter": 40},
        fleet_research_targets={},
    )
    st_donor_station = _state((hub, col), now_ts=now_ts, queues=(outbound_station,))
    assert [
        a
        for a in plan_fleet_and_attack_actions(st_donor_station, config=cfg_quota, now_ts=now_ts)
        if a.kind == "BUILD_SHIP" and a.target_id == 4
    ] == []

    escape_s4 = QueueJob(
        "fleet",
        "Escape -> 02:390:01",
        remaining_seconds=600.0,
        origin_coords="02:380:12",
        detail="Outbound · 10 Small fighter",
    )
    st_donor_escape = _state((hub, col), now_ts=now_ts, queues=(escape_s4,))
    assert [
        a
        for a in plan_fleet_and_attack_actions(st_donor_escape, config=cfg_quota, now_ts=now_ts)
        if a.kind == "BUILD_SHIP" and a.target_id == 4
    ] == []


def test_hub_starbase_sink_metal_kryp_shortfall_holds_non_urgent_hub_quotas() -> None:
    """When r15>=2 hub sink lacks Metal or Kryptonite above reserve/planned s16, non-urgent hub quotas wait."""
    now_ts = 1_700_000_100.0
    # Hub has 4M Metal, 1.5M Kryptonite -> short of 2M Kryptonite for next s16.
    hub_short_k = _yard(
        301,
        "02:380:12",
        name="Hub",
        b9=13,
        resources=Resources(5_000_000, 4_000_000, 1_500_000, 1_000_000),
        ships={"s1": 4, "s10": 3},
    )
    cfg = StrategyConfig(
        allow_shipyard=True,
        allow_multi_planet=True,
        allow_raids=False,
        allow_colonize=False,
        max_planets=1,
        starbase_program_enabled=True,
        starbase_sink_enabled=True,
        shipyard_targets={"starcruiser": 6, "small-fighter": 12, "spy-probe": 10},
        fleet_research_targets={},
    )
    st_k = _state((hub_short_k,), now_ts=now_ts, researches={"r1": 10, "r2": 10, "r6": 10, "r13": 10, "r15": 2})

    acts_fleet = plan_fleet_and_attack_actions(st_k, config=cfg, now_ts=now_ts)
    for act in [a for a in acts_fleet if a.kind == "BUILD_SHIP" and a.planet_id == 301 and a.target_id in (4, 6, 10)]:
        assert act.executable_now is False
        assert "Starbase sink" in act.reason

    acts_prio = plan_actions(st_k, config=replace(cfg, planner_mode="priority"), now_ts=now_ts)
    for act in [a for a in acts_prio if a.kind == "BUILD_SHIP" and a.planet_id == 301 and a.target_id in (4, 6, 10)]:
        assert act.executable_now is False

    # Urgent zero-hull replacement (s10 == 0) is NOT held even during sink shortage!
    hub_no_s10 = replace(hub_short_k, ships={"s1": 4, "s10": 0}, ship_offers=_offers({"s1": 4, "s10": 0}))
    st_urg = replace(st_k, planets=(hub_no_s10,))
    urg_acts = plan_fleet_and_attack_actions(st_urg, config=cfg, now_ts=now_ts)
    s10_act = next(a for a in urg_acts if a.kind == "BUILD_SHIP" and a.target_id == 10)
    assert s10_act.executable_now is True

    # Planned s16 in existing_plan consumes 3M M / 2M K leaving 0.5M M / 0.5M K -> holds remaining hub quota.
    hub_after_s16 = replace(hub_short_k, resources=Resources(5_000_000, 3_500_000, 2_500_000, 1_000_000))
    st_after = replace(st_k, planets=(hub_after_s16,))
    planned_s16 = PlannedAction(
        priority="P2",
        kind="BUILD_SHIP",
        planet_id=301,
        planet_coords="02:380:12",
        target_id=16,
        target_name="Imperial starbase",
        target_level=1,
        cost=Resources(0, 3_000_000, 2_000_000, 500_000),
        reason="Starbase sink: hub stock",
        executable_now=True,
    )
    acts_after = plan_fleet_and_attack_actions(st_after, config=cfg, existing_plan=(planned_s16,), now_ts=now_ts)
    s6_after = next(a for a in acts_after if a.kind == "BUILD_SHIP" and a.target_id == 6)
    assert s6_after.executable_now is False

    # Sufficient Metal & Kryptonite above planned s16 allows hub quota builds.
    hub_rich = replace(hub_short_k, resources=Resources(10_000_000, 10_000_000, 10_000_000, 5_000_000))
    acts_rich = plan_fleet_and_attack_actions(
        replace(st_k, planets=(hub_rich,)), config=cfg, existing_plan=(planned_s16,), now_ts=now_ts
    )
    assert any(a.kind == "BUILD_SHIP" and a.target_id == 6 and a.executable_now for a in acts_rich)


def test_colony_builds_only_from_local_surplus_not_rich_empire_stock() -> None:
    """Colony with build/wait reservation and 0 local surplus must hold quota despite huge empire_stock/spare_budget."""
    now_ts = 1_700_000_100.0
    # Hub has 200M stocks (makes empire spare_budget huge), b9=0 so only colony has shipyard.
    hub = _yard(
        401,
        "02:380:12",
        name="Hub",
        b9=0,
        resources=Resources(200_000_000, 200_000_000, 200_000_000, 50_000_000),
        ships={"s1": 10, "s10": 10},
    )
    # Colony #TA has 2.0M Metal / 1.0M Kryp, but WAIT_RESOURCES/BUILD mine reserves all 2.0M Metal / 1.0M Kryp.
    col_exact = _yard(
        402,
        "02:381:05",
        name="#TA",
        b9=8,
        resources=Resources(1_000_000, 2_000_000, 1_000_000, 500_000),
        building_offers=(
            BuildingOffer(
                1, "Pig iron mine", 20, 21, Resources(3_000_000, 2_000_000, 1_000_000, 0), False, "Wait", "?b=1"
            ),
        ),
    )
    col_build_step = PlannedAction(
        priority="P2",
        kind="WAIT_RESOURCES",
        planet_id=402,
        planet_coords="02:381:05",
        target_id=1,
        target_name="Pig iron mine",
        target_level=21,
        cost=Resources(3_000_000, 2_000_000, 1_000_000, 0),
        missing=Resources(2_000_000, 0, 0, 0),
        reason="Waiting for resources",
        executable_now=False,
    )
    cfg = StrategyConfig(
        planner_mode="ai_planner",
        allow_shipyard=True,
        allow_multi_planet=True,
        allow_raids=False,
        allow_colonize=False,
        ai_resource_spare_pct=25.0,
        shipyard_targets={"starcruiser": 6, "small-fighter": 12},
        fleet_research_targets={},
    )
    st_tight = _state((hub, col_exact), now_ts=now_ts)
    spare = compute_spare_ship_budget(
        st_tight,
        spare_percent=25.0,
        reserved_cost=Resources(3_000_000, 2_000_000, 1_000_000, 0),
        attack_telemetry={
            "hourly_loot": {
                "pig_iron": 200_000_000,
                "metal": 200_000_000,
                "kryptonite": 200_000_000,
                "spice": 50_000_000,
            }
        },
        config=cfg,
    )
    assert float(spare["available_budget"]["metal"]) > 10_000_000.0  # type: ignore[index]

    acts_tight = plan_fleet_and_attack_actions(
        st_tight, config=cfg, existing_plan=(col_build_step,), spare_budget=spare, now_ts=now_ts
    )
    col_ships_tight = [
        a
        for a in acts_tight
        if a.kind == "BUILD_SHIP" and a.planet_id == 402 and a.reason.startswith("Fleet build target")
    ]
    assert col_ships_tight and all(not a.executable_now for a in col_ships_tight)

    # Also verified directly via filter_shipyard_actions_by_spare_budget with rich spare_budget.
    raw_s6 = PlannedAction(
        priority="P2",
        kind="BUILD_SHIP",
        planet_id=402,
        planet_coords="02:381:05",
        target_id=6,
        target_name="Starcruiser",
        target_level=1,
        cost=Resources(0, 20_000, 7_000, 2_000),
        reason="Fleet build target (0/6 Starcruiser)",
        executable_now=True,
    )
    filtered = filter_shipyard_actions_by_spare_budget(
        st_tight, (raw_s6,), spare, existing_plan=(col_build_step,), config=cfg, now_ts=now_ts
    )
    assert filtered[0].executable_now is False
    assert "local build/plan" in filtered[0].reason

    # When colony #TA has real local surplus (2.5M M, 1.5M K above 2.0M M, 1.0M K reserve), it CAN build.
    col_surplus = replace(col_exact, resources=Resources(4_000_000, 2_500_000, 1_500_000, 500_000))
    st_surplus = _state((hub, col_surplus), now_ts=now_ts)
    acts_surplus = plan_fleet_and_attack_actions(
        st_surplus, config=cfg, existing_plan=(col_build_step,), spare_budget=spare, now_ts=now_ts
    )
    assert any(
        a.kind == "BUILD_SHIP" and a.planet_id == 402 and a.reason.startswith("Fleet build target") and a.executable_now
        for a in acts_surplus
    )
