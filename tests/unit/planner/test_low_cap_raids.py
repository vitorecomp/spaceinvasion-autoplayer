"""Planner tests for A2 low-cap ATTACK holds (page-cost floor and 48h RECYCLE median yield)."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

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


def _target(coords: str, stock_each: int, *, spy_ts: float) -> dict[str, object]:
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
        "defense": {},
        "spy_ts": spy_ts,
        "spy_fresh": True,
    }


def test_attack_held_below_48h_recycle_median_while_high_value_stays_launchable() -> None:
    now_ts = datetime(2026, 11, 25, 17, 0, tzinfo=_BERLIN).timestamp()
    rs = {
        "page_cost_economics": {"page_price_res": 2_000, "est_pages": {"ATTACK": 6.5}},
        "recycle_median_rph_48h": 3_000.0,
        # Simulate low_cap=0 on slot yardstick: ATTACK above 48h RECYCLE median must remain launchable.
        "slot_yardstick_history": {"empire": {"hi_threshold_rph": 200_000.0, "low_value_fraction": 0.5, "counts": {}}},
    }
    targets = (
        # Close good raid (~30k loot, >13k page cost, >3k/h yield, <200k R_hi).
        _target("02:381:05", 20_000, spy_ts=now_ts - 600.0),
        # Distant slow raid (~45k loot passes 13k page cost, but <3,000 res/h 48h RECYCLE median).
        _target("02:100:09", 30_000, spy_ts=now_ts - 600.0),
        # Tiny distant raid (~6k loot fails BOTH 13k page cost AND 3,000 res/h 48h RECYCLE median).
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
    assert by_coord["02:100:09"].executable_now is False
    assert hold_labels(by_coord["02:100:09"].reason) == ["yield below res/h recycle median"]
    assert by_coord["02:228:09"].executable_now is False
    assert hold_labels(by_coord["02:228:09"].reason) == [
        "expected loot below page cost",
        "yield below res/h recycle median",
    ]


def test_low_yield_trickle_pair_does_not_launch_when_hulls_busy_elsewhere() -> None:
    now_ts = datetime(2026, 11, 25, 17, 0, tzinfo=_BERLIN).timestamp()
    rs = {
        "page_cost_economics": {"page_price_res": 2_000, "est_pages": {"ATTACK": 6.5}},
        "recycle_median_rph_48h": 3_000.0,
    }
    # Colony 101 has only enough fast cargo (3x s2 = 90k) for one nearby rich raid; Colony 102 only has 6x s1.
    # Target 02:180:14 has huge stock (~300k), so Colony 102's 6x s1 (~36k @ <2k/h) would have launched
    # before A2; with A2 the s1 trickle is held rather than launched.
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
    assert len(ready) == 1
    assert ready[0].planet_coords == "02:380:12"
    assert str(ready[0].target_name).split()[0] == "02:381:05"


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
    assert hold_labels(held_low[0].reason) == [
        "expected loot below page cost",
        "yield below res/h recycle median",
    ]
