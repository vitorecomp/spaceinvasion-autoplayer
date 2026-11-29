"""Part A unit tests for Rubblefields dynamic Recycler reserve and hull protection."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

import pytest

from backend.combat.flight import estimate_fleet_flight_seconds, estimate_resource_per_hour
from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, FleetAlert, GameState, PlanetState, PlannedAction, Resources
from backend.core.rubble_withhold import resolve_transport_exec_s11_limits
from backend.core.transport_hulls import (
    RECYCLER_TRANSPORT_RESERVE,
    hub_convoy_hulls_available,
    resolve_transport_exec_recycler_flags,
    transport_hulls_available,
)
from backend.planner.heuristics import (
    plan_actions,
    plan_hub_convoys,
    plan_interplanet_stationing,
    plan_interplanet_transports,
)
from backend.runtime.bridge._helpers_validation import validate_config_patch


def _rubble_stats(*, active: bool = True, done: int = 40, goal: int = 100) -> dict[str, object]:
    slug = "rubblefields" if active else "spacia_raid"
    return {
        "event_calendar": {
            "active_event": slug,
            "entries": [
                {
                    "slug": slug,
                    "name": "Rubblefields" if active else "Spacia-Raid",
                    "start_date": "2026-11-27",
                    "end_date": "2026-12-03",
                    "active": True,
                }
            ],
        },
        "space_pass_status": {
            "read_ts": 1_795_760_000.0,
            "tasks": [
                {
                    "name": "Recycle 100 full rubblefields",
                    "done": done,
                    "goal": goal,
                    "free_collected": False,
                }
            ],
        },
    }


def _planet(
    pid: int,
    coords: str,
    *,
    name: str | None = None,
    lab: int = 0,
    b10: int = 8,
    b11: int = 10,
    b12: int = 10,
    b13: int = 10,
    b14: int = 10,
    b16: int = 0,
    resources: Resources | None = None,
    ships: dict[str, int] | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=name or f"Colony-{pid}",
        coords=coords,
        temperature=20,
        fields_used=90,
        fields_max=300,
        energy=EnergyBalance(5_000, 4_000),
        planet_type="normal",
        buildings={
            "b1": 15,
            "b2": 15,
            "b3": 15,
            "b4": 10,
            "b7": lab,
            "b8": 5,
            "b9": 8,
            "b10": b10,
            "b11": b11,
            "b12": b12,
            "b13": b13,
            "b14": b14,
            "b16": b16,
        },
        resources=resources or Resources(0, 0, 0, 100_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        ships=dict(ships or {}),
    )


def _cfg(**overrides: object) -> StrategyConfig:
    base: dict[str, object] = {
        "planner_mode": "priority",
        "allow_raids": True,
        "allow_galaxy_scan": False,
        "allow_colonize": False,
        "allow_research": False,
        "allow_shipyard": False,
        "allow_transport": True,
        "allow_multi_planet": True,
        "reserved_spy_slots": 0,
        "max_planets": 3,
        "starbase_program_enabled": True,
        "hub_convoy_enabled": True,
        "hub_convoy_min_load": 400_000,
        "hub_convoy_spice_floor": 100_000,
        "hub_lender_enabled": False,
        "slot_yardstick_enabled": False,
    }
    base.update(overrides)
    return StrategyConfig(**base)


def _debris_target(coords: str, *, pig: int = 1_000_000, met: int = 0, kry: int = 0) -> dict[str, object]:
    return {
        "coords": coords,
        "owner": "",
        "planet_name": "",
        "has_debris": True,
        "debris_pig_iron": pig,
        "debris_metal": met,
        "debris_kryptonite": kry,
        "debris_spice": 0,
    }


def test_recycler_transport_reserve_setting_and_leaf_hulls() -> None:
    cfg = StrategyConfig()
    assert cfg.recycler_transport_reserve == RECYCLER_TRANSPORT_RESERVE == 20
    validate_config_patch({"recycler_transport_reserve": 50})
    with pytest.raises(Exception):
        validate_config_patch({"recycler_transport_reserve": -1})

    assert transport_hulls_available({"s11": 35, "s2": 10}, recycler_reserve=50) == {"s2": 10}
    assert transport_hulls_available({"s11": 20, "s2": 10}, recycler_reserve=0) == {"s11": 20, "s2": 10}
    assert transport_hulls_available({"s11": 50, "s2": 10}, recycler_reserve=0, disallow_recycler=True) == {"s2": 10}
    assert hub_convoy_hulls_available({"s11": 35}, rubble_week=True, recycler_reserve=50) == {}
    assert hub_convoy_hulls_available({"s11": 20}, rubble_week=True, recycler_reserve=0) == {"s11": 20}
    assert hub_convoy_hulls_available({"s11": 50}, rubble_week=True, recycler_reserve=0, disallow_recycler=True) == {}


def test_p2_transport_and_convoy_keep_s11_under_todays_hulls_and_switch_to_transmitters_when_docked() -> None:
    now_ts = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc).timestamp()
    hub = _planet(1, "02:380:12", name="Hub", lab=14, b16=1, resources=Resources(0, 0, 0, 500_000))
    # Today's colony hulls: 0 Transmitters, 3 Small transports (15k < 400k min_load), 20 s11 + nearby 500k rubble.
    col_today_hulls = _planet(
        101,
        "02:378:04",
        resources=Resources(2_000_000, 1_500_000, 500_000, 500_000),
        ships={"s1": 3, "s11": 20},
    )
    # Same colony once Transmitters (s3) arrive (25x s3 target): s3 cover reserve + min_load, switching off s11.
    col_with_s3 = _planet(
        102,
        "02:379:04",
        resources=Resources(2_000_000, 1_500_000, 500_000, 500_000),
        ships={"s1": 3, "s11": 20, "s3": 25},
    )
    debris = (
        _debris_target("02:378:05", pig=500_000),
        _debris_target("02:379:05", pig=500_000),
    )
    cfg = _cfg()

    # Verify ready rubble RPH exceeds slow convoy RPH from 02:378:04 -> 02:380:12 on 20 s11.
    rub_rt = estimate_fleet_flight_seconds("02:378:04", "02:378:05", {"s11": 20}, round_trip=True)
    conv_rt = estimate_fleet_flight_seconds("02:378:04", "02:380:12", {"s11": 20}, round_trip=True)
    assert estimate_resource_per_hour(500_000, rub_rt) > estimate_resource_per_hour(500_000, conv_rt)

    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now_ts,
        active_planet_id=1,
        planets=(hub, col_today_hulls, col_with_s3),
        researches={"r15": 1},
        raid_targets=debris,
        raid_stats=_rubble_stats(active=True),
    )

    # 1) Hub convoys (P2): hub-drain (b) forbids s11 toward Hub even with 0 s3,
    # while col_with_s3 flies on Transmitters and keeps all s11 docked for rubble.
    convoys = plan_hub_convoys(st, cfg, now_ts=now_ts)
    conv_by_pid = {a.planet_id: a for a in convoys}
    assert 101 not in conv_by_pid
    assert 102 in conv_by_pid
    assert "s11" not in conv_by_pid[102].reason and "s3" in conv_by_pid[102].reason

    # 2) Colony transports NEVER load s11 while ready harvest waits on the colony (even with 0 s3, 3 s1),
    # whereas with Transmitters (s3) docked it switches to s3 and leaves s11 docked.
    col_dest = _planet(103, "02:380:09", resources=Resources(0, 0, 0, 50_000))
    st_tr = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now_ts,
        active_planet_id=1,
        planets=(hub, col_today_hulls, col_dest),
        raid_targets=(_debris_target("02:378:05", pig=500_000),),
        raid_stats=_rubble_stats(active=True),
    )
    p2_need = PlannedAction(
        priority="P2",
        kind="WAIT_RESOURCES",
        planet_id=103,
        planet_coords="02:380:09",
        target_name="Metal Mine 16",
        reason="Need Metal",
        missing=Resources(0, 300_000, 0, 0),
        executable_now=False,
    )
    p2_tr_today = plan_interplanet_transports(st_tr, cfg, existing_plan=[p2_need], now_ts=now_ts)
    assert len(p2_tr_today) == 1
    assert p2_tr_today[0].planet_id == 101 and "s11" not in p2_tr_today[0].reason and "s1" in p2_tr_today[0].reason

    st_tr_s3 = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now_ts,
        active_planet_id=1,
        planets=(hub, col_with_s3, col_dest),
        raid_targets=(_debris_target("02:379:05", pig=500_000),),
        raid_stats=_rubble_stats(active=True),
    )
    p2_tr_s3 = plan_interplanet_transports(st_tr_s3, cfg, existing_plan=[p2_need], now_ts=now_ts)
    assert len(p2_tr_s3) == 1
    assert p2_tr_s3[0].planet_id == 102 and "s3" in p2_tr_s3[0].reason and "s11" not in p2_tr_s3[0].reason

    # 3) P1 colony transport also keeps s11 docked while colony has ready harvest work (only non-s11 hulls may fly).
    p1_need = PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=103,
        planet_coords="02:380:09",
        target_name="Starbase",
        reason="Need Metal for Starbase",
        missing=Resources(0, 300_000, 0, 0),
        executable_now=False,
    )
    p1_tr = plan_interplanet_transports(st_tr, cfg, existing_plan=[p1_need], now_ts=now_ts)
    assert len(p1_tr) == 1 and "s11" not in p1_tr[0].reason and "s1" in p1_tr[0].reason
    st_tr_only_s11 = replace(st_tr, planets=(hub, replace(col_today_hulls, ships={"s11": 20}), col_dest))
    assert plan_interplanet_transports(st_tr_only_s11, cfg, existing_plan=[p1_need], now_ts=now_ts) == []
    eff_resv, disallow = resolve_transport_exec_recycler_flags(
        st_tr, cfg, priority="P1", reason="Supply [02:380:09] (via s11)"
    )
    assert eff_resv == 0 and disallow is False
    eff_s11_resv, block_s11, _cap_s11, _withhold = resolve_transport_exec_s11_limits(
        st_tr,
        col_today_hulls,
        target_id=103,
        target_name="Transport -> 02:380:09",
        reason="Supply [02:380:09]",
        total_units=300_000,
        eff_rec_reserve=eff_resv,
        disallow_rec=disallow,
    )
    assert eff_s11_resv == 20 and block_s11 is True and _cap_s11 == 0 and _withhold is True

    # 4) Outside an active Rubblefields event, effective reserve stays 20 (never takes s11 from <= 20 docked).
    col_only_s11 = _planet(
        104,
        "02:377:04",
        resources=Resources(2_000_000, 1_500_000, 500_000, 500_000),
        ships={"s11": 20},
    )
    st_off = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now_ts,
        active_planet_id=1,
        planets=(hub, col_today_hulls, col_dest),
        raid_targets=(_debris_target("02:380:05", pig=500_000),),
        raid_stats=_rubble_stats(active=False),
    )
    p1_off = plan_interplanet_transports(st_off, cfg, existing_plan=[p1_need], now_ts=now_ts)
    assert all("s11" not in a.reason for a in p1_off)
    st_off_only_s11 = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now_ts,
        active_planet_id=1,
        planets=(hub, col_only_s11, col_dest),
        raid_targets=(_debris_target("02:380:05", pig=500_000),),
        raid_stats=_rubble_stats(active=False),
    )
    assert plan_interplanet_transports(st_off_only_s11, cfg, existing_plan=[p1_need], now_ts=now_ts) == []


def test_station_keeps_s11_and_freed_recyclers_launch_1_wave_rubble_event_flight() -> None:
    now_ts = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc).timestamp()
    hub = _planet(
        1,
        "02:380:12",
        name="Hub",
        lab=14,
        b16=1,
        resources=Resources(5_000_000, 5_000_000, 5_000_000, 500_000),
        ships={"s16": 1},
    )
    # Donor colony has 40 s11, huge Metal surplus (for convoy), and a 1.0M rubblefield needing ALL 40 s11!
    col_donor = _planet(
        101,
        "02:379:04",
        b10=8,
        resources=Resources(0, 2_000_000, 0, 400_000),
        ships={"s11": 40},
    )
    col_empty = _planet(
        102, "02:382:04", b10=8, resources=Resources(5_000_000, 5_000_000, 5_000_000, 500_000), ships={}
    )
    targets = (_debris_target("02:379:05", pig=1_000_000),)
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now_ts,
        active_planet_id=1,
        planets=(hub, col_donor, col_empty),
        researches={"r15": 1},
        raid_targets=targets,
        raid_stats=_rubble_stats(active=True),
    )
    cfg = _cfg(allow_galaxy_scan=False)

    # STATION must not donate s11 away from colony donors while ready rubble waits,
    # whereas Hub-as-donor STATION remains exempt so excess Hub Recyclers still disperse to colonies.
    stations = plan_interplanet_stationing(st, cfg, now_ts=now_ts)
    assert not any("s11" in a.reason for a in stations if a.planet_id == 101)

    st_hub_donor = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now_ts,
        active_planet_id=1,
        planets=(
            _planet(
                1, "02:380:12", name="Hub", lab=14, b16=1, resources=Resources(0, 0, 0, 500_000), ships={"s11": 330}
            ),
            col_empty,
        ),
        researches={"r15": 1},
        raid_targets=(_debris_target("02:380:13", pig=500_000),),
        raid_stats=_rubble_stats(active=True),
    )
    hub_stations = plan_interplanet_stationing(st_hub_donor, cfg, now_ts=now_ts)
    assert any(a.planet_id == 1 and "s11" in a.reason for a in hub_stations)

    # Full plan_actions: all 40 s11 stay off Hub convoys and fly 1x clear!
    acts = plan_actions(st, config=cfg, now_ts=now_ts)
    convoys = [a for a in acts if a.kind == "TRANSPORT" and a.planet_id == 101]
    ev_rec = [a for a in acts if a.kind == "RECYCLE" and a.reason.startswith("Rubblefields event:")]
    assert convoys == []
    assert len(ev_rec) == 1
    assert ev_rec[0].planet_id == 101
    assert ev_rec[0].target_level == 40
    assert ev_rec[0].executable_now is True


def test_escape_still_takes_all_docked_s11_during_rubblefields_event() -> None:
    now_ts = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc).timestamp()
    hub = _planet(1, "02:380:12", name="Hub", lab=14)
    col = _planet(
        101,
        "02:380:04",
        resources=Resources(500_000, 500_000, 500_000, 500_000),
        ships={"s11": 40, "s2": 5},
    )
    alert = FleetAlert(
        mission="attack",
        hostile=True,
        summary="Incoming attack on Colony-101 [02:380:04]",
        target_coords="02:380:04",
        target_name="Colony-101",
        origin_coords="02:300:01",
        attacker="Raider",
        remaining_seconds=300.0,
    )
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now_ts,
        active_planet_id=101,
        planets=(hub, col),
        fleet_alerts=(alert,),
        raid_targets=(_debris_target("02:380:05", pig=500_000),),
        raid_stats=_rubble_stats(active=True),
    )
    acts = plan_actions(st, config=_cfg(), now_ts=now_ts)
    esc = [a for a in acts if a.priority == "P0" and a.kind == "ESCAPE_FLIGHT" and a.planet_id == 101]
    assert len(esc) == 1
    assert "into 45 ships" in esc[0].reason
