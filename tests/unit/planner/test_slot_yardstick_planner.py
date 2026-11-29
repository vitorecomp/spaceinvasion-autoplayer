"""Planner unit tests for unified slot-yardstick caps, multi-colony spreading, and floors."""

from __future__ import annotations

from backend.combat.slot_yardstick import SLOT_RESERVE_HOLD_NEEDLE
from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, QueueJob, Resources
from backend.planner.heuristics import plan_actions
from backend.planner.plan_eval import build_plan_eval_sample


def _colony(
    pid: int,
    coords: str,
    *,
    b9: int = 13,
    b10: int = 8,
    lab: int = 0,
    ships: dict[str, int] | None = None,
    resources: Resources | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"Colony-{pid}",
        coords=coords,
        temperature=20,
        fields_used=60,
        fields_max=300,
        energy=EnergyBalance(5_000, 4_000),
        planet_type="normal",
        buildings={"b1": 15, "b2": 15, "b3": 15, "b4": 10, "b7": lab, "b8": 5, "b9": b9, "b10": b10},
        resources=resources or Resources(0, 1_000_000, 1_000_000, 1_000_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        ships=dict(ships or {"s11": 30, "s3": 10}),
    )


def _cfg(**overrides: object) -> StrategyConfig:
    base = {
        "planner_mode": "priority",
        "allow_raids": True,
        "allow_galaxy_scan": False,
        "allow_colonize": False,
        "allow_research": False,
        "allow_shipyard": False,
        "allow_transport": True,
        "allow_multi_planet": True,
        "reserved_spy_slots": 0,
        "colony_escape_reserved_slots": 0,
        "max_planets": 2,
        "raid_cargo_auto": False,
        "slot_yardstick_enabled": True,
        "slot_reserve_sigma": 2.0,
        "harvest_floor_r_hi_share": 0.0,
        "harvest_floor_raid_share": 0.0,
        "recycle_min_res_per_hour": 0.0,
    }
    base.update(overrides)
    return StrategyConfig(**base)


def _active_history(
    pid: int, *, l_hi: float = 4.0, r_hi: float = 200_000.0, raid_r_hi: float = 200_000.0
) -> dict[str, object]:
    hi_cnt = max(5, round(l_hi * 24.0))
    return {
        "empire": {
            "hi_count_24h": hi_cnt,
            "hi_rt_count": hi_cnt,
            "hi_mean_rt_h": 1.0,
            "r_hi": r_hi,
            "r_hi_count": hi_cnt,
            "raid_r_hi": raid_r_hi,
            "raid_r_hi_count": hi_cnt,
        },
        "by_planet": {
            str(pid): {
                "hi_count_24h": hi_cnt,
                "hi_rt_count": hi_cnt,
                "hi_mean_rt_h": 1.0,
                "r_hi": r_hi,
                "r_hi_count": hi_cnt,
                "raid_r_hi": raid_r_hi,
                "raid_r_hi_count": hi_cnt,
            }
        },
        "recent_classes": [],
    }


def _debris_target(coords: str, pig: int = 30_000, met: int = 18_000) -> dict[str, object]:
    return {
        "coords": coords,
        "owner": "",
        "planet_name": "",
        "status_color": "free",
        "is_inactive": False,
        "is_spacia": False,
        "has_debris": True,
        "debris": {"pig_iron": pig, "metal": met, "kryptonite": 0, "spice": 0},
    }


def test_low_cap_holds_low_value_recycle_and_allows_rich_nearby_override() -> None:
    # Colony 101: max_slots = 10 (b10=9), reserved_spy=0, L_hi=2.25 -> peak_hi=ceil(2.25+3)=6 -> low_cap = 10-0-6 = 4.
    # Put 3 RECYCLE jobs already in flight -> only 1 low-value slot left!
    p1 = _colony(101, "02:380:12", b10=9, lab=12, ships={"s11": 100, "s10": 5})
    in_flight = tuple(
        QueueJob(
            category="fleet",
            name=f"Recycle → [02:39{i}:05]",
            remaining_text="18h",
            remaining_seconds=64800.0,
            queue_slot=i + 1,
            detail="Outbound · 3x s11",
            origin_coords="02:380:12",
        )
        for i in range(3)
    )
    # Distant small debris (~48k far away -> low res/h < 200k) vs rich next-door debris (2,000,000 right next door!).
    targets = (
        _debris_target("02:380:13", pig=1_200_000, met=800_000),  # same system! beats R_hi=200k easily
        _debris_target("02:320:05", pig=30_000, met=18_000),  # distant slow rubble (<200k) #1 -> fits 4th cap slot
        _debris_target("02:321:05", pig=25_000, met=15_000),  # distant slow rubble (<200k) #2 -> HELD at cap 4!
    )
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=1_700_000_000.0,
        active_planet_id=101,
        planets=(p1,),
        researches={"r4": 8, "r5": 8, "r6": 8, "r15": 2},
        active_queues=in_flight,
        raid_targets=targets,
        raid_stats={"slot_yardstick_history": _active_history(101, l_hi=2.25, r_hi=200_000.0)},
    )
    actions = plan_actions(st, config=_cfg(), now_ts=1_700_000_000.0)
    recycles = [a for a in actions if a.kind == "RECYCLE"]
    assert len(recycles) == 3

    by_coord = {a.target_name: a for a in recycles}
    rich = next(a for t, a in by_coord.items() if "02:380:13" in t)
    low_ok = next(a for t, a in by_coord.items() if "02:320:05" in t)
    low_held = next(a for t, a in by_coord.items() if "02:321:05" in t)

    # Rich nearby field overrides the cap and launches even though low_cap is used by low_ok!
    assert rich.executable_now is True
    assert low_ok.executable_now is True
    assert low_held.executable_now is False
    assert SLOT_RESERVE_HOLD_NEEDLE in low_held.reason.lower()
    assert "cap 4 low-value of 10 slots" in low_held.reason

    # Disabling slot_yardstick_enabled releases the held recycle (legacy behavior).
    legacy_acts = plan_actions(st, config=_cfg(slot_yardstick_enabled=False), now_ts=1_700_000_000.0)
    legacy_rec = [a for a in legacy_acts if a.kind == "RECYCLE"]
    assert all(a.executable_now for a in legacy_rec)


def test_multi_origin_harvest_spreads_recycle_to_quiet_colony() -> None:
    # Busy colony 101 has b10=7 (max_slots=8), L_hi=4 -> peak_hi=8 -> low_cap = 0.
    # Quiet colony 102 has L_hi=0 -> low_cap = 9 (free!). Both have Recyclers.
    busy = _colony(101, "02:380:12", b10=7, lab=12, ships={"s11": 20, "s10": 5})
    quiet = _colony(102, "02:385:04", b10=8, lab=0, ships={"s11": 20})
    # Place debris next to busy colony 101 (so 101 would win on rph), yet 101 has low_cap=0!
    targets = (_debris_target("02:380:15", pig=30_000, met=18_000),)
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=1_700_000_000.0,
        active_planet_id=101,
        planets=(busy, quiet),
        researches={"r4": 8, "r5": 8, "r6": 8, "r15": 2},
        raid_targets=targets,
        raid_stats={"slot_yardstick_history": _active_history(101, l_hi=4.0, r_hi=500_000.0)},
    )
    actions = plan_actions(st, config=_cfg(), now_ts=1_700_000_000.0)
    recycles = [a for a in actions if a.kind == "RECYCLE"]
    assert len(recycles) == 1
    assert recycles[0].planet_id == 102
    assert recycles[0].executable_now is True


def test_low_value_p2_attack_capped_while_hub_convoy_is_high_value() -> None:
    hub = _colony(
        101,
        "02:380:12",
        b10=10,
        lab=12,
        ships={"s16": 3},
        resources=Resources(0, 5_000_000, 5_000_000, 5_000_000),
    )
    busy = _colony(
        102,
        "02:381:04",
        b9=4,
        b10=7,
        ships={"s3": 10, "s1": 20, "s10": 5},
        resources=Resources(0, 1_000_000, 800_000, 300_000),
    )
    # Weak inactive target 1 galaxy away yielding small loot (< R_hi=200k res/h).
    weak_target = {
        "coords": "04:100:05",
        "owner": "Sleepy",
        "planet_name": "Farm",
        "status_color": "yellow",
        "is_inactive": True,
        "is_spacia": False,
        "has_debris": False,
        "has_spy_intel": True,
        "resources": {"pig_iron": 20_000, "metal": 20_000, "kryptonite": 0, "spice": 0},
        "fleet": {},
        "defense": {},
    }
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=1_700_000_000.0,
        active_planet_id=101,
        planets=(hub, busy),
        researches={"r4": 8, "r5": 8, "r6": 8, "r15": 2},
        raid_targets=(weak_target,),
        raid_stats={"slot_yardstick_history": _active_history(102, l_hi=4.0, r_hi=200_000.0)},
    )
    actions = plan_actions(st, config=_cfg(starbase_program_enabled=True), now_ts=1_700_000_000.0)
    convoys = [a for a in actions if a.kind == "TRANSPORT" and a.reason.startswith("Hub convoy:")]
    attacks = [a for a in actions if a.kind == "ATTACK"]

    # Hub convoy (~1.1M over ~2h RT = ~550k res/h >= 200k R_hi) is high-value and launches!
    assert len(convoys) == 1
    assert convoys[0].executable_now is True
    assert "res/h)" in convoys[0].reason

    # P2 raid (< 200k R_hi) is never low-value: launches even with low_cap=0.
    assert len(attacks) == 1
    assert attacks[0].executable_now is True
    assert SLOT_RESERVE_HOLD_NEEDLE not in attacks[0].reason.lower()


def test_colony_full_of_recycles_at_low_cap_still_launches_low_rph_hub_convoy_and_p2_attack() -> None:
    hub = _colony(
        101,
        "02:380:12",
        b10=10,
        lab=12,
        ships={"s16": 3},
        resources=Resources(0, 5_000_000, 5_000_000, 5_000_000),
    )
    # 02:381:04 (max_slots=8, b10=7): 9 recycles in flight (7 > low_cap), R_hi=1,000,000 (> convoy rph),
    # ready Hub convoy (~0.5M total, < R_hi) STILL launches, and small P2 attack (< R_hi) is held.
    # Use b10=11 -> max_slots=12 so 9 recycles leave free physical slots while exceeding low_cap=4 (l_hi=4, peak=8).
    busy = _colony(
        102,
        "02:381:04",
        b9=4,
        b10=11,
        ships={"s3": 10, "s1": 20, "s10": 5},
        resources=Resources(0, 500_000, 300_000, 150_000),
    )
    in_flight_recycles = tuple(
        QueueJob(
            category="fleet",
            name=f"Recycle → [02:385:{i:02d}]",
            remaining_text="4h",
            remaining_seconds=14_400.0,
            detail="Outbound · 3x s11",
            origin_coords="02:381:04",
        )
        for i in range(1, 10)
    )
    weak_target = {
        "coords": "04:100:05",
        "owner": "Sleepy",
        "planet_name": "Farm",
        "status_color": "yellow",
        "is_inactive": True,
        "is_spacia": False,
        "has_debris": False,
        "has_spy_intel": True,
        "resources": {"pig_iron": 20_000, "metal": 20_000, "kryptonite": 0, "spice": 0},
        "fleet": {},
        "defense": {},
    }
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=1_700_000_000.0,
        active_planet_id=101,
        planets=(hub, busy),
        researches={"r4": 8, "r5": 8, "r6": 8, "r15": 2},
        active_queues=in_flight_recycles,
        raid_targets=(weak_target,),
        raid_stats={"slot_yardstick_history": _active_history(102, l_hi=4.0, r_hi=1_000_000.0)},
    )
    actions = plan_actions(st, config=_cfg(starbase_program_enabled=True), now_ts=1_700_000_000.0)
    convoys = [a for a in actions if a.kind == "TRANSPORT" and a.reason.startswith("Hub convoy:")]
    attacks = [a for a in actions if a.kind == "ATTACK"]

    assert len(convoys) == 1
    assert convoys[0].executable_now is True
    assert SLOT_RESERVE_HOLD_NEEDLE not in convoys[0].reason.lower()
    assert len(attacks) == 1
    assert attacks[0].executable_now is True
    assert SLOT_RESERVE_HOLD_NEEDLE not in attacks[0].reason.lower()


def test_hub_low_cap_zero_releases_below_median_attacks_while_holding_recycle() -> None:
    # Mirrors live hub #PP (02:380:12): 14 slots, low_cap=0 (high R_hi=800k), 1 RECYCLE < R_hi still held,
    # while P2 ATTACKs < R_hi launch unblocked.
    hub = _colony(
        101,
        "02:380:12",
        b10=13,
        lab=12,
        ships={"s3": 50, "s11": 20, "s10": 5},
        resources=Resources(0, 5_000_000, 5_000_000, 5_000_000),
    )
    targets = (
        {
            "coords": "02:357:08",
            "owner": "Spacia",
            "planet_name": "Spacia Planet",
            "status_color": "yellow",
            "is_inactive": True,
            "is_spacia": True,
            "has_debris": False,
            "has_spy_intel": True,
            "resources": {"pig_iron": 1_500_000, "metal": 1_500_000, "kryptonite": 1_500_000, "spice": 1_000_000},
            "fleet": {},
            "defense": {},
        },
        _debris_target("02:360:05", pig=30_000, met=18_000),
    )
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=1_700_000_000.0,
        active_planet_id=101,
        planets=(hub,),
        researches={"r4": 8, "r5": 8, "r6": 10},
        raid_targets=targets,
        raid_stats={"slot_yardstick_history": _active_history(101, l_hi=9.0, r_hi=800_000.0, raid_r_hi=900_000.0)},
    )
    acts = plan_actions(st, config=_cfg(), now_ts=1_700_000_000.0)
    atks = [a for a in acts if a.kind == "ATTACK"]
    recs = [a for a in acts if a.kind == "RECYCLE"]
    assert len(atks) == 1
    assert atks[0].executable_now is True
    assert SLOT_RESERVE_HOLD_NEEDLE not in atks[0].reason.lower()
    assert len(recs) == 1
    assert recs[0].executable_now is False
    assert SLOT_RESERVE_HOLD_NEEDLE in recs[0].reason.lower()


def test_optional_harvest_floor_raid_share_and_plan_eval_empire_sums() -> None:
    p1 = _colony(101, "02:380:12", b10=8, lab=12, ships={"s11": 20})
    targets = (
        _debris_target("02:380:13", pig=200_000, met=100_000),  # close & rich (> 40k res/h)
        _debris_target("02:100:05", pig=30_000, met=18_000),  # slow distant (~4k res/h)
    )
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=1_700_000_000.0,
        active_planet_id=101,
        planets=(p1,),
        researches={"r4": 8, "r5": 8, "r6": 8, "r15": 2},
        raid_targets=targets,
        raid_stats={"slot_yardstick_history": _active_history(101, l_hi=0.5, r_hi=180_000.0, raid_r_hi=200_000.0)},
    )
    # Default harvest_floor_raid_share=0.0 keeps both debris fields (uncapped slot = free income).
    acts_default = plan_actions(st, config=_cfg(harvest_floor_raid_share=0.0), now_ts=1_700_000_000.0)
    assert len([a for a in acts_default if a.kind == "RECYCLE"]) == 2

    # With harvest_floor_raid_share=0.25 -> floor = 50,000 res/h -> filters distant 4k run cleanly.
    acts_floored = plan_actions(st, config=_cfg(harvest_floor_raid_share=0.25), now_ts=1_700_000_000.0)
    rec_floored = [a for a in acts_floored if a.kind == "RECYCLE"]
    assert len(rec_floored) == 1
    assert "02:380:13" in rec_floored[0].target_name

    # Plan eval empire sums contain exact yardstick keys.
    sample = build_plan_eval_sample(st, acts_default, config=_cfg(), fleet_slot_limits={101: 9}, now_ts=1_700_000_000.0)
    sy_emp = sample["empire"]["slot_yardstick"]
    assert set(("max_slots", "in_flight_high", "in_flight_low", "L_hi", "peak_hi", "low_cap", "R_hi")).issubset(
        sy_emp.keys()
    )
    assert sy_emp["max_slots"] == 9
    assert sy_emp["R_hi"] == 180_000.0
