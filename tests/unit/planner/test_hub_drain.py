"""Tests for Hub surplus `P1 STATION` drain `(a)` and zero-`s11` Hub/harvest transport rules `(b)`."""

from __future__ import annotations

from dataclasses import replace

from backend.combat.slot_yardstick import ColonyYardstickMetrics, EmpireYardstickSummary, SlotYardstickSnapshot
from backend.core.action_priority import ai_tick_rank_key
from backend.core.config import StrategyConfig
from backend.core.hub_drain import (
    HUB_SURPLUS_STATION_TAG,
    colony_has_ready_harvest_debris,
    compute_hub_surplus_slot_reserves,
    is_hub_surplus_recycler_station,
    is_hub_transport_destination,
)
from backend.core.model import (
    EnergyBalance,
    GameState,
    PlanetState,
    PlannedAction,
    QueueJob,
    Resources,
)
from backend.parsing.fleet_page import parse_station_ships_spec
from backend.planner.heuristics import (
    FLEET_SLOT_LIMITS_KEY,
    plan_fleet_and_attack_actions,
    plan_hub_convoys,
    plan_interplanet_stationing,
    plan_interplanet_transports,
)
from backend.session.executor.missions import compute_transport_cargo_and_ships

NOW = 1_795_820_000.0
RESEARCH = {"r4": 11, "r5": 10, "r6": 10, "r15": 1}


def _cfg(**overrides: object) -> StrategyConfig:
    base: dict[str, object] = {
        "planner_mode": "priority",
        "allow_research": False,
        "allow_shipyard": False,
        "allow_transport": True,
        "allow_multi_planet": True,
        "allow_colonize": True,
        "allow_raids": True,
        "allow_galaxy_scan": False,
        "hub_convoy_enabled": True,
        "hub_lender_enabled": True,
        "slot_yardstick_enabled": True,
        "reserved_spy_slots": 0,
        "colony_escape_reserved_slots": 1,
        "min_colony_fields": 300,
        "recycler_transport_reserve": 20,
    }
    base.update(overrides)
    return StrategyConfig(**base)


def _planet(
    pid: int,
    coords: str,
    *,
    name: str = "Planet",
    b8: int = 0,
    b10: int = 12,
    b16: int = 1,
    s16: int = 0,
    res: Resources | None = None,
    storage: Resources | None = None,
    ships: dict[str, int] | None = None,
) -> PlanetState:
    bldgs = {"b8": b8, "b9": 12, "b10": b10, "b16": b16}
    all_ships = dict(ships or {})
    if s16 > 0:
        all_ships["s16"] = s16
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        planet_type="normal",
        temperature=20,
        fields_used=40,
        fields_max=400,
        resources=res or Resources(1_000_000, 1_000_000, 1_000_000, 3_000_000),
        storage=storage or Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        energy=EnergyBalance(produced=2_000, used=1_000),
        buildings=bldgs,
        ships=all_ships,
    )


def _debris_row(coords: str, amt: int) -> dict[str, object]:
    return {
        "coords": coords,
        "debris_pig_iron": amt,
        "debris_metal": 0,
        "debris_kryptonite": 0,
        "debris_spice": 0,
        "has_debris": True,
    }


def _hub_queues(count: int, *, origin: str = "02:380:12") -> tuple[QueueJob, ...]:
    return tuple(
        QueueJob(
            category="fleet",
            name=f"Attack [02:399:{i + 1:02d}]",
            detail="Fleet returning",
            origin_coords=origin,
        )
        for i in range(count)
    )


def _yardstick(col_rows: list[tuple[int, str, int, float]]) -> SlotYardstickSnapshot:
    cols = {
        pid: ColonyYardstickMetrics(
            planet_id=pid,
            coords=coords,
            name=f"P-{pid}",
            max_slots=max_s,
            reserved_spy_slots=0,
            in_flight_high=0,
            in_flight_low=0,
            L_hi=l_hi,
            H_hi=2.0,
            peak_hi=0,
            low_cap=max(0, max_s - round(l_hi)),
            R_hi=150_000.0,
            raid_R_hi=150_000.0,
            hi_launches_24h=8,
            cap_active=False,
        )
        for pid, coords, max_s, l_hi in col_rows
    }
    return SlotYardstickSnapshot(
        enabled=True,
        sigma=2.0,
        harvest_floor_raid_share=0.5,
        empire=EmpireYardstickSummary(
            max_slots=sum(c.max_slots for c in cols.values()),
            in_flight_high=0,
            in_flight_low=0,
            L_hi=sum(c.L_hi for c in cols.values()),
            H_hi=2.0,
            peak_hi=0,
            low_cap=0,
            R_hi=150_000.0,
            raid_R_hi=150_000.0,
            hi_launches_24h=20,
        ),
        colonies=cols,
    )


def test_hub_100_idle_s11_p1_station_respects_escape_reserve_and_beats_p1_transport() -> None:
    """Hub >= 100 s11 emits P1 [Hub surplus], holds at 13/14 escape slot, and drains in 1 flight at 12/14."""
    hub = _planet(
        12476,
        "02:380:12",
        name="Hub",
        b8=15,
        b10=14,
        s16=5,
        res=Resources(2_000_000, 10_000_000, 10_000_000, 8_000_000),
        ships={"s11": 100, "s3": 20},
    )
    col_oa = _planet(12485, "02:381:05", name="#OA", b10=12, ships={"s11": 0})
    col_full = _planet(12488, "02:381:08", name="#Full", b10=12, ships={"s11": 0})
    p1_wait = PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=col_oa.planet_id,
        planet_coords=col_oa.coords,
        target_id=2,
        target_name="Metal mine",
        target_level=30,
        cost=Resources(600_000, 600_000, 0, 0),
        missing=Resources(0, 500_000, 0, 0),
        reason="Need Metal",
        executable_now=False,
    )
    ys = _yardstick([(hub.planet_id, hub.coords, 13, 12.0), (col_oa.planet_id, col_oa.coords, 11, 2.0)])
    base_stats: dict[str, object] = {
        FLEET_SLOT_LIMITS_KEY: {str(hub.planet_id): 14, str(col_oa.planet_id): 12, str(col_full.planet_id): 12},
        "galaxy_debris_amounts": {"02:385:04": 1_800_000},
    }

    # 13/14 Hub slots occupied (14th reserved for starbase escape): [Hub surplus] emits as P1 and MUST hold!
    st_13_14 = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=NOW,
        active_planet_id=hub.planet_id,
        planets=(hub, col_oa, col_full),
        researches=RESEARCH,
        active_queues=_hub_queues(13) + _hub_queues(12, origin=col_full.coords),
        raid_targets=(_debris_row("02:382:09", 3_500_000),),
        raid_stats=base_stats,
    )
    acts_13 = plan_fleet_and_attack_actions(st_13_14, config=_cfg(), existing_plan=[p1_wait], now_ts=NOW)
    surplus_13 = [a for a in acts_13 if is_hub_surplus_recycler_station(a)]
    assert len(surplus_13) == 1
    assert HUB_SURPLUS_STATION_TAG in surplus_13[0].reason
    assert surplus_13[0].priority == "P1"
    assert surplus_13[0].target_id == col_oa.planet_id  # col_full (0 free slots) is skipped
    assert surplus_13[0].executable_now is False
    assert "starbase escape" in surplus_13[0].reason.lower()

    # 12/14 Hub slots occupied (1 free non-escape slot): [Hub surplus] flies all 100 s11 in 1 flight & beats P1 TRANSPORT.
    st_12_14 = replace(st_13_14, active_queues=_hub_queues(12) + _hub_queues(12, origin=col_full.coords))
    acts_12 = plan_fleet_and_attack_actions(st_12_14, config=_cfg(), existing_plan=[p1_wait], now_ts=NOW)
    surplus_12 = [a for a in acts_12 if is_hub_surplus_recycler_station(a)]
    assert len(surplus_12) == 1
    assert surplus_12[0].executable_now is True
    assert parse_station_ships_spec(surplus_12[0].target_name) == {"s11": 100}

    p1_tr = PlannedAction(
        priority="P1",
        kind="TRANSPORT",
        planet_id=hub.planet_id,
        planet_coords=hub.coords,
        target_id=col_oa.planet_id,
        target_name="Transport -> 02:381:05",
        reason="Hub loan: 500k Metal via 2x s3",
        executable_now=True,
    )
    p0_esc = PlannedAction(
        priority="P0",
        kind="ESCAPE_FLIGHT",
        planet_id=hub.planet_id,
        planet_coords=hub.coords,
        target_name="Escape -> colony",
        reason="Hostile attack",
        executable_now=True,
    )
    own_rec = PlannedAction(
        priority="P1",
        kind="RECYCLE",
        planet_id=hub.planet_id,
        planet_coords=hub.coords,
        target_name=f"Recycle {hub.coords}",
        reason="Harvest 500,000/h",
        executable_now=True,
    )
    ranked = sorted([p1_tr, surplus_12[0], own_rec, p0_esc], key=lambda a: ai_tick_rank_key(a, set(), state=st_12_14))
    assert ranked == [p0_esc, own_rec, surplus_12[0], p1_tr]
    hub_res = compute_hub_surplus_slot_reserves(
        acts_12,
        {p.planet_id: p for p in st_12_14.planets},
        hub,
        allow_transport=True,
        spy_res_by_pid={},
        usable_slots_for=lambda _p: 1,
    )
    assert hub_res == {hub.planet_id: 1}
    assert ys.colonies.get(hub.planet_id) is not None


def test_hub_950_idle_s11_fills_destination_by_free_slots_in_at_most_two_flights() -> None:
    """950 idle s11 on a saturated Hub drains into free-slot colonies up to dest_free_slots * wave (~140/slot)."""
    hub = _planet(12476, "02:380:12", name="Hub", b8=15, b10=14, s16=5, ships={"s11": 950})
    col_a = _planet(12485, "02:381:05", name="#OA", b10=10, ships={"s11": 0})
    col_b = _planet(12486, "02:382:05", name="#OB", b10=10, ships={"s11": 0})
    ys = _yardstick(
        [
            (hub.planet_id, hub.coords, 13, 12.0),
            (col_a.planet_id, col_a.coords, 10, 5.0),  # 5 free slots -> 5 * 140 = 700 goal
            (col_b.planet_id, col_b.coords, 10, 6.0),  # 4 free slots -> 4 * 140 = 560 goal
        ]
    )
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=NOW,
        active_planet_id=hub.planet_id,
        planets=(hub, col_a, col_b),
        researches=RESEARCH,
        active_queues=_hub_queues(12),
        raid_targets=(_debris_row("02:383:04", 3_500_000),),  # ceil(3.5M / 25k) = 140 wave
        raid_stats={
            FLEET_SLOT_LIMITS_KEY: {str(hub.planet_id): 14, str(col_a.planet_id): 10, str(col_b.planet_id): 10}
        },
    )
    stations = plan_interplanet_stationing(st, _cfg(), yardstick=ys, now_ts=NOW)
    assert len(stations) == 2
    assert all(is_hub_surplus_recycler_station(s) for s in stations)
    specs = [parse_station_ships_spec(s.target_name)["s11"] for s in stations]
    assert specs == [560, 390]  # 9-5=4 slots * 140 = 560, then 9-6=3 slots absorbs remaining 390 <= 420
    assert sum(specs) == 950


def test_no_s11_on_hub_transports_or_colony_harvest_transports_and_executor_aborts_cleanly() -> None:
    """Rule (b): never load s11 toward Hub or from colonies with ready harvest; keep s2/s3 or return clean abort."""
    hub = _planet(12476, "02:380:12", name="Hub", b8=15, b10=14, ships={"s11": 0})
    col_harv = _planet(
        12480,
        "02:378:04",
        name="#Harv",
        b10=10,
        res=Resources(500_000, 1_500_000, 1_500_000, 500_000),
        storage=Resources(5_000_000, 1_600_000, 5_000_000, 5_000_000),
        ships={"s11": 50},
    )
    col_other = _planet(12485, "02:381:05", name="#Dest", b10=10, ships={"s11": 0})
    p1_hub = PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=hub.planet_id,
        planet_coords=hub.coords,
        target_id=16,
        target_name="Starbase",
        cost=Resources(0, 600_000, 0, 0),
        missing=Resources(0, 500_000, 0, 0),
        reason="Need Metal",
        executable_now=False,
    )
    p1_other = replace(p1_hub, planet_id=col_other.planet_id, planet_coords=col_other.coords)

    # 1) Heading TO Hub: never loads s11 (even for P1 Hub need or capped warehouse Hub convoy outside event week).
    st_to_hub = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=NOW,
        active_planet_id=hub.planet_id,
        planets=(hub, col_harv, col_other),
        researches=RESEARCH,
        raid_stats={},
    )
    assert plan_hub_convoys(st_to_hub, _cfg(), now_ts=NOW) == []
    assert (
        plan_interplanet_transports(st_to_hub, _cfg(hub_lender_enabled=False), existing_plan=[p1_hub], now_ts=NOW) == []
    )
    assert is_hub_transport_destination(st_to_hub, target_id=hub.planet_id) is True

    act_to_hub = PlannedAction(
        priority="P2",
        kind="TRANSPORT",
        planet_id=col_harv.planet_id,
        planet_coords=col_harv.coords,
        target_id=hub.planet_id,
        target_name=f"Transport -> {hub.coords}",
        cost=Resources(0, 500_000, 0, 0),
        reason="Hub convoy: [20x s11]",
        executable_now=True,
    )
    _c, ships_h, err_h = compute_transport_cargo_and_ships(st_to_hub, col_harv, act_to_hub, cfg=_cfg())
    assert (
        not ships_h
        and err_h is not None
        and err_h.executed is False
        and "cannot transport towards Hub" in err_h.message
    )

    # With s2 also docked, losing s11 still dispatches s2!
    col_with_s2 = replace(col_harv, ships={"s2": 20, "s11": 50})
    st_with_s2 = replace(st_to_hub, planets=(hub, col_with_s2, col_other))
    act_mix = replace(act_to_hub, reason="Hub convoy: [2x s2, 18x s11]")
    _c2, ships_mix, err_mix = compute_transport_cargo_and_ships(st_with_s2, col_with_s2, act_mix, cfg=_cfg())
    assert err_mix is None and ships_mix.get("s11", 0) == 0 and ships_mix.get("s2", 0) > 0

    # 2) Non-Hub transport from a colony with ready cross-system harvest in galaxy_debris_amounts (~5h+ RT):
    st_harv = replace(st_to_hub, raid_stats={"galaxy_debris_amounts": {"02:388:05": 800_000}})
    assert colony_has_ready_harvest_debris(st_harv, col_harv) is True
    assert (
        plan_interplanet_transports(st_harv, _cfg(hub_lender_enabled=False), existing_plan=[p1_other], now_ts=NOW) == []
    )
    act_col = PlannedAction(
        priority="P1",
        kind="TRANSPORT",
        planet_id=col_harv.planet_id,
        planet_coords=col_harv.coords,
        target_id=col_other.planet_id,
        target_name=f"Transport -> {col_other.coords}",
        cost=Resources(0, 500_000, 0, 0),
        reason="Supply [02:381:05] [Explicit hulls: 20x s11]",
        executable_now=True,
    )
    _c3, ships_ch, err_ch = compute_transport_cargo_and_ships(st_harv, col_harv, act_col, cfg=_cfg())
    assert not ships_ch and err_ch is not None and err_ch.executed is False and "ready harvest work" in err_ch.message

    # 3) Colony with all s3 escape-reserved, 0 s1/s2, and <= 20 s11 drops P1 TRANSPORT cleanly (#OA 01:56-02:11 fix).
    col_oa = _planet(
        12485,
        "02:381:05",
        name="#OA",
        b10=12,
        res=Resources(7_700_000, 2_400_000, 6_800_000, 8_500_000),
        ships={"s3": 25, "s11": 20},
    )
    st_oa = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=NOW,
        active_planet_id=hub.planet_id,
        planets=(hub, col_oa, col_other),
        researches=RESEARCH,
        raid_stats={
            "event_calendar": {"active_event": "rubblefields", "entries": [{"slug": "rubblefields", "active": True}]}
        },
    )
    assert (
        plan_interplanet_transports(st_oa, _cfg(hub_lender_enabled=False), existing_plan=[p1_other], now_ts=NOW) == []
    )
