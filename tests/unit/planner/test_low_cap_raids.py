"""Planner tests for A2 low-cap ATTACK holds (page-cost floor and 48h RECYCLE median yield)."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from backend.combat.harvest_floor import ReadyHarvestDemand, raid_competes_with_ready_harvest
from backend.core._model_types import TutorialStatus, TutorialTask
from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.planner.heuristics import plan_actions
from backend.planner.plan_eval_fleet import hold_labels

_BERLIN = ZoneInfo("Europe/Berlin")


def _planet(pid: int = 101, coords: str = "02:380:12", *, ships: dict[str, int] | None = None) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"Colony-{pid}",
        coords=coords,
        temperature=20,
        fields_used=60,
        fields_max=300,
        energy=EnergyBalance(5_000, 4_000),
        planet_type="normal",
        buildings={"b1": 15, "b2": 15, "b3": 15, "b4": 10, "b9": 12, "b10": 9},
        resources=Resources(0, 1_000_000, 1_000_000, 1_000_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        ships={"s1": 20, "s2": 20} if ships is None else dict(ships),
    )


def _cfg(**overrides: object) -> StrategyConfig:
    base: dict[str, object] = {
        "planner_mode": "priority",
        "allow_raids": True,
        "allow_galaxy_scan": False,
        "allow_colonize": False,
        "allow_research": False,
        "allow_shipyard": False,
        "allow_transport": False,
        "allow_multi_planet": True,
        "reserved_spy_slots": 0,
        "slot_yardstick_enabled": True,
        "harvest_floor_raid_share": 0.0,
        "harvest_floor_r_hi_share": 0.0,
        "recycle_min_res_per_hour": 0.0,
        "flight_page_cost_enabled": True,
    }
    base.update(overrides)
    return StrategyConfig(**base)


def _target(
    coords: str,
    stock_each: int,
    *,
    spy_ts: float,
    defense: dict[str, int] | None = None,
) -> dict[str, object]:
    return {
        "coords": coords,
        "owner": "Spacia",
        "planet_name": "Spacia",
        "status_color": "inactive",
        "is_inactive": True,
        "is_spacia": True,
        "resources": {
            "pig_iron": stock_each,
            "metal": stock_each,
            "kryptonite": stock_each,
            "spice": 0,
        },
        "ships": {},
        "defense": {} if defense is None else dict(defense),
        "last_spied_ts": spy_ts,
        "spy_ts": spy_ts,
        "spy_fresh": True,
    }


def _debris_target(coords: str, debris_each: int) -> dict[str, object]:
    return {
        "coords": coords,
        "owner": "Debris",
        "planet_name": "Debris",
        "status_color": "free",
        "is_inactive": False,
        "is_spacia": False,
        "debris": {"pig_iron": debris_each, "metal": debris_each},
        "resources": {"pig_iron": 0, "metal": 0, "kryptonite": 0, "spice": 0},
        "ships": {},
        "defense": {},
    }


def test_attack_held_below_48h_recycle_median_only_when_competing_for_slot_and_s11() -> None:
    now_ts = datetime(2026, 11, 25, 17, 0, tzinfo=_BERLIN).timestamp()
    rs = {
        "page_cost_economics": {"page_price_res": 2_000, "est_pages": {"ATTACK": 6.5}},
        "recycle_median_rph_48h": 3_000.0,
        # Simulate low_cap=0 on slot yardstick: ATTACK above floor remains launchable.
        "slot_yardstick_history": {"empire": {"hi_threshold_rph": 200_000.0, "low_value_fraction": 0.5, "counts": {}}},
    }
    targets = (
        # Close good raid (~30k loot, >13k+fuel page cost, >3k/h yield).
        _target("02:381:05", 20_000, spy_ts=now_ts - 600.0),
        # Distant slow raid (~45k loot passes 13k+fuel, <3,000 res/h 48h RECYCLE median):
        # with NO ready RECYCLE on 02:380:12, non-s11 raid is released!
        _target("02:100:09", 30_000, spy_ts=now_ts - 600.0),
        # Tiny distant raid (~6k loot fails 13k+fuel page cost).
        _target("02:228:09", 4_000, spy_ts=now_ts - 600.0),
    )
    st = GameState(
        timestamp=now_ts,
        universe_id="1",
        user_id=1,
        nickname="Tester",
        planets=(_planet(),),
        raid_targets=targets,
        raid_stats=rs,
        speed_bonus={"fleet_speed": 1.0},
    )
    acts = [a for a in plan_actions(st, config=_cfg(), raid_stats=rs, now_ts=now_ts) if a.kind == "ATTACK"]
    by_coord = {str(a.target_name).split()[0]: a for a in acts}

    assert by_coord["02:381:05"].executable_now is True
    assert by_coord["02:100:09"].executable_now is True
    assert by_coord["02:228:09"].executable_now is False
    assert hold_labels(by_coord["02:228:09"].reason) == ["expected loot below page cost"]
    assert "fuel)" in by_coord["02:228:09"].reason

    # Non-s11 raids (e.g. s3 Transmitters) NEVER compete with ready RECYCLE s11 hulls even alongside active debris.
    p_s3 = PlanetState(
        planet_id=101,
        name="CompS3",
        coords="02:380:12",
        temperature=20,
        fields_used=60,
        fields_max=300,
        energy=EnergyBalance(5_000, 4_000),
        planet_type="normal",
        buildings={"b1": 15, "b2": 15, "b3": 15, "b4": 10, "b9": 12, "b10": 1},
        resources=Resources(0, 1_000_000, 1_000_000, 1_000_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        ships={"s11": 5, "s3": 5},
    )
    st_s3 = GameState(
        timestamp=now_ts,
        universe_id="1",
        user_id=1,
        nickname="Tester",
        planets=(p_s3,),
        raid_targets=(_debris_target("02:380:13", 50_000), _target("02:100:09", 40_000, spy_ts=now_ts - 600.0)),
        raid_stats={"recycle_median_rph_48h": 50_000.0},
        speed_bonus={"fleet_speed": 1.0},
    )
    acts_s3 = [
        a
        for a in plan_actions(
            st_s3,
            config=_cfg(flight_page_cost_enabled=False),
            raid_stats={"recycle_median_rph_48h": 50_000.0},
            now_ts=now_ts,
        )
        if a.kind == "ATTACK"
    ]
    assert len(acts_s3) == 1
    assert acts_s3[0].executable_now is True


def test_raid_competes_with_ready_harvest_requires_slot_and_s11_hull_contention() -> None:
    demand = ReadyHarvestDemand(
        ready_slots_by_pid={101: 1, 102: 0},
        ready_low_slots_by_pid={101: 1, 102: 0},
        ready_s11_by_pid={101: 5, 102: 0},
        docked_s11_by_pid={101: 8, 102: 8},
    )
    # Non-s11 hulls never compete even when slots are fully consumed by ready harvests.
    assert raid_competes_with_ready_harvest(demand, planet_id=101, ships={"s3": 10}, free_slots=1) is False
    # Zero ready harvests -> never competes.
    assert raid_competes_with_ready_harvest(demand, planet_id=102, ships={"s11": 5}, free_slots=1) is False
    # Spare free slot (free_slots=2 > ready_slots=1) -> does NOT compete for slot.
    assert raid_competes_with_ready_harvest(demand, planet_id=101, ships={"s11": 5}, free_slots=2) is False
    # Spare docked s11 (8 >= 5 + 3) -> does NOT compete for hulls even when slot is shared.
    assert raid_competes_with_ready_harvest(demand, planet_id=101, ships={"s11": 3}, free_slots=1) is False
    # Contests BOTH slot (free_slots <= ready_slots) AND s11 hulls (8 < 5 + 5) -> True.
    assert raid_competes_with_ready_harvest(demand, planet_id=101, ships={"s11": 5}, free_slots=1) is True
    # Contests low-value slot cap (free_low_slots <= ready_low_slots) AND s11 hulls -> True.
    assert (
        raid_competes_with_ready_harvest(
            demand, planet_id=101, ships={"s11": 5}, free_slots=3, free_low_slots=1, is_low_value=True
        )
        is True
    )


def test_page_plus_fuel_floor_blocks_unprofitable_raids_and_stale_respy() -> None:
    now_ts = datetime(2026, 11, 25, 17, 0, tzinfo=_BERLIN).timestamp()
    # Guarded target at 02:150:09 requires 100x s5 (~57.4k Spice round-trip fuel):
    # 18k loot (12k stock/res) clears 13k page_cost alone, but fails 13,000 + 57,400 page+fuel!
    p_heavy = _planet(ships={"s5": 100, "s10": 10})
    rs = {
        "page_cost_economics": {"page_price_res": 2_000, "est_pages": {"ATTACK": 6.5}},  # 13,000 page cost
        "recycle_median_rph_48h": 500_000.0,
    }
    t_unprofitable = _target("02:150:09", 12_000, spy_ts=now_ts - 600.0, defense={"d1": 5})
    st = GameState(
        timestamp=now_ts,
        universe_id="1",
        user_id=1,
        nickname="Tester",
        planets=(p_heavy,),
        raid_targets=(t_unprofitable,),
        raid_stats=rs,
        researches={"r4": 8, "r5": 8, "r6": 8},
        speed_bonus={"fleet_speed": 1.0},
    )
    acts = [a for a in plan_actions(st, config=_cfg(), raid_stats=rs, now_ts=now_ts) if a.kind == "ATTACK"]
    assert len(acts) == 1
    assert acts[0].executable_now is False
    assert hold_labels(acts[0].reason) == ["expected loot below page cost"]
    assert "fuel)" in acts[0].reason

    # Even with flight_page_cost_enabled=False, loot (18k) < fuel (57.4k) still blocks unprofitable raid!
    st_fuel_only = GameState(
        timestamp=now_ts,
        universe_id="1",
        user_id=1,
        nickname="Tester",
        planets=(p_heavy,),
        raid_targets=(t_unprofitable,),
        raid_stats={"recycle_median_rph_48h": 500_000.0},
        researches={"r4": 8, "r5": 8, "r6": 8},
        speed_bonus={"fleet_speed": 1.0},
    )
    acts_fuel = [
        a
        for a in plan_actions(
            st_fuel_only,
            config=_cfg(flight_page_cost_enabled=False),
            raid_stats={"recycle_median_rph_48h": 500_000.0},
            now_ts=now_ts,
        )
        if a.kind == "ATTACK"
    ]
    assert len(acts_fuel) == 1
    assert acts_fuel[0].executable_now is False
    assert hold_labels(acts_fuel[0].reason) == ["expected loot below fuel cost"]

    # Stale target re-spy follows identical competition + page+fuel rule:
    # Non-competing s3 target below 500k/h recycle median triggers re-spy when loot > page+fuel;
    # unprofitable guarded target below page+fuel suppresses re-spy!
    stale_s3_target = _target("02:200:09", 40_000, spy_ts=now_ts - 6 * 3600.0)
    st_respy = GameState(
        timestamp=now_ts,
        universe_id="1",
        user_id=1,
        nickname="Tester",
        planets=(_planet(ships={"s3": 5, "s10": 10}),),
        raid_targets=(stale_s3_target,),
        raid_stats=rs,
        speed_bonus={"fleet_speed": 1.0},
    )
    spy_acts = [
        a
        for a in plan_actions(
            st_respy, config=_cfg(reserved_spy_slots=1, allow_galaxy_scan=True), raid_stats=rs, now_ts=now_ts
        )
        if a.kind == "SPY"
    ]
    assert any("refresh stale intel" in a.reason.lower() and a.executable_now for a in spy_acts)

    stale_unprof = _target("02:150:09", 12_000, spy_ts=now_ts - 6 * 3600.0, defense={"d1": 5})
    st_respy_unprof = GameState(
        timestamp=now_ts,
        universe_id="1",
        user_id=1,
        nickname="Tester",
        planets=(p_heavy,),
        raid_targets=(stale_unprof,),
        raid_stats=rs,
        researches={"r4": 8, "r5": 8, "r6": 8},
        speed_bonus={"fleet_speed": 1.0},
    )
    spy_unprof = [
        a
        for a in plan_actions(
            st_respy_unprof, config=_cfg(reserved_spy_slots=1, allow_galaxy_scan=True), raid_stats=rs, now_ts=now_ts
        )
        if a.kind == "SPY"
    ]
    assert not any("refresh stale intel" in a.reason.lower() for a in spy_unprof)


def test_low_yield_trickle_pair_launches_without_harvest_competition() -> None:
    now_ts = datetime(2026, 11, 25, 17, 0, tzinfo=_BERLIN).timestamp()
    rs = {
        "page_cost_economics": {"page_price_res": 2_000, "est_pages": {"ATTACK": 6.5}},
        "recycle_median_rph_48h": 3_000.0,
    }
    # Colony 101 raids nearby 02:381:05 with s2; Colony 102 has s1 (~36k loot >= page+fuel) and NO ready harvests -> launches!
    p1 = _planet(101, "02:380:12", ships={"s2": 3})
    p2 = _planet(102, "02:380:06", ships={"s1": 6})
    targets = (
        _target("02:381:05", 60_000, spy_ts=now_ts - 600.0),
        _target("02:180:14", 200_000, spy_ts=now_ts - 600.0),
    )
    st = GameState(
        timestamp=now_ts,
        universe_id="1",
        user_id=1,
        nickname="Tester",
        planets=(p1, p2),
        raid_targets=targets,
        raid_stats=rs,
        speed_bonus={"fleet_speed": 1.0},
    )
    acts = [a for a in plan_actions(st, config=_cfg(), raid_stats=rs, now_ts=now_ts) if a.kind == "ATTACK"]
    ready = [a for a in acts if a.executable_now]
    assert len(ready) == 2
    assert {a.planet_coords for a in ready} == {"02:380:12", "02:380:06"}


def test_tutorial_fight_and_zero_ships_bypass_low_yield_holds() -> None:
    now_ts = datetime(2026, 11, 25, 17, 0, tzinfo=_BERLIN).timestamp()
    rs = {
        "page_cost_economics": {"page_price_res": 2_000, "est_pages": {"ATTACK": 6.5}},
        "recycle_median_rph_48h": 3_000.0,
    }
    targets = (_target("02:228:09", 4_000, spy_ts=now_ts - 600.0),)

    tut = TutorialStatus(
        step=6,
        total_steps=11,
        tasks=(TutorialTask("Have a successful fight 0 / 1", "Have a successful fight", None, 0, 1, "milestone"),),
    )
    st_tut = GameState(
        timestamp=now_ts,
        universe_id="1",
        user_id=1,
        nickname="Tester",
        planets=(_planet(ships={"s1": 5}),),
        raid_targets=targets,
        raid_stats=rs,
        tutorial=tut,
        speed_bonus={"fleet_speed": 1.0},
    )
    acts_tut = [a for a in plan_actions(st_tut, config=_cfg(), raid_stats=rs, now_ts=now_ts) if a.kind == "ATTACK"]
    assert len(acts_tut) == 1
    assert acts_tut[0].executable_now is True

    st_zero = GameState(
        timestamp=now_ts,
        universe_id="1",
        user_id=1,
        nickname="Tester",
        planets=(_planet(ships={}),),
        raid_targets=(_target("02:100:09", 30_000, spy_ts=now_ts - 600.0),),
        raid_stats=rs,
        speed_bonus={"fleet_speed": 1.0},
    )
    acts_zero = [a for a in plan_actions(st_zero, config=_cfg(), raid_stats=rs, now_ts=now_ts) if a.kind == "ATTACK"]
    assert len(acts_zero) == 1
    assert acts_zero[0].executable_now is False
    assert hold_labels(acts_zero[0].reason) == ["need stationed attack/transport ships"]


def test_low_yield_held_attacks_remain_visible_past_harvest_cap() -> None:
    now_ts = datetime(2026, 11, 25, 17, 0, tzinfo=_BERLIN).timestamp()
    rs = {
        "page_cost_economics": {"page_price_res": 2_000, "est_pages": {"ATTACK": 6.5}},
        "recycle_median_rph_48h": 3_000.0,
    }
    # 1 ready raid + 15 high-RPH hull-waiting raids + 1 low-yield target held by page cost & 48h median.
    p = _planet(ships={"s2": 10})
    high_targets = [_target(f"02:{370 - i}:05", 100_000 + i * 5_000, spy_ts=now_ts - 600.0) for i in range(16)]
    low_target = _target("02:228:09", 4_000, spy_ts=now_ts - 600.0)
    st = GameState(
        timestamp=now_ts,
        universe_id="1",
        user_id=1,
        nickname="Tester",
        planets=(p,),
        raid_targets=(*high_targets, low_target),
        raid_stats=rs,
        speed_bonus={"fleet_speed": 1.0},
    )
    acts = [a for a in plan_actions(st, config=_cfg(), raid_stats=rs, now_ts=now_ts) if a.kind == "ATTACK"]
    held_low = [a for a in acts if str(a.target_name).split()[0] == "02:228:09"]
    assert len(held_low) == 1
    assert held_low[0].executable_now is False
    assert hold_labels(held_low[0].reason) == ["expected loot below page cost"]


def test_weighted_resource_weights_scale_fuel_cost_in_same_units() -> None:
    now_ts = datetime(2026, 11, 25, 17, 0, tzinfo=_BERLIN).timestamp()
    # Guarded target at 02:150:09 requires 100x s5 -> 57,400 Spice round-trip fuel.
    # Loot: 25,000 cargo cap -> 12,000 each P/M/K -> 18,000 raw loot (or weighted ~17,580 under kryp=0.93).
    p_heavy = _planet(ships={"s5": 100, "s3": 1})
    rs = {"page_cost_economics": {"page_price_res": 2_000, "est_pages": {"ATTACK": 6.5}}}  # 13,000 page cost
    # Make target have enough stock for higher cap if needed (s5=100 cap=25,000): 16,667 total max plunder -> wait 25k.
    # Use 02:050:09 (fuel=24,734 Spice; stock=16,600 each -> 24,900 loot across P/M/K, passes 13k+0.2*24.7k=17,947, fails 13k+24.7k=37.7k!)
    t_guarded = _target("02:050:09", 16_600, spy_ts=now_ts - 600.0, defense={"d1": 5})
    st = GameState(
        timestamp=now_ts,
        universe_id="1",
        user_id=1,
        nickname="Tester",
        planets=(p_heavy,),
        raid_targets=(t_guarded,),
        raid_stats=rs,
        researches={"r4": 8, "r5": 8, "r6": 8},
        speed_bonus={"fleet_speed": 1.0},
    )
    # 1) Low Spice weight (spice=0.2, others=1.0 -> weighted_loot=24,900 > 13,000 + 4,947 = 17,947):
    # Unweighted fuel (13,000 + 24,734 = 37,734) wrongly held this on d2eb7f1c2; weighted fuel releases it!
    w_low_spice = {"pig_iron": 1.0, "metal": 1.0, "kryptonite": 1.0, "spice": 0.2}
    acts_low = [
        a
        for a in plan_actions(st, config=_cfg(), raid_stats=rs, now_ts=now_ts, resource_weights=w_low_spice)
        if a.kind == "ATTACK"
    ]
    assert len(acts_low) == 1
    assert acts_low[0].executable_now is True

    # 2) High Spice weight (spice=1.5): weighted_loot=24,900 < 13,000 + 1.5*24,734 = 50,101 -> HELD cleanly.
    w_hi_spice = {"pig_iron": 1.0, "metal": 1.0, "kryptonite": 1.0, "spice": 1.5}
    acts_hi = [
        a
        for a in plan_actions(st, config=_cfg(), raid_stats=rs, now_ts=now_ts, resource_weights=w_hi_spice)
        if a.kind == "ATTACK"
    ]
    assert len(acts_hi) == 1
    assert acts_hi[0].executable_now is False
    assert hold_labels(acts_hi[0].reason) == ["expected loot below page cost"]
