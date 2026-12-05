"""Hermetic unit tests for `EVENT_FLIGHT` vs fleet-tier slot reservation (zero double-booking)."""

from __future__ import annotations

from datetime import datetime, timezone

from backend.core.config import StrategyConfig
from backend.core.event_rules import EVENT_TREASURE_CHESTS
from backend.core.model import EnergyBalance, GameState, PlanetState, QueueJob, Resources
from backend.planner.heuristics import plan_actions

_NOW = datetime(2026, 12, 5, 14, 0, 0, tzinfo=timezone.utc).timestamp()


def _planet(
    pid: int,
    coords: str,
    *,
    ships: dict[str, int] | None = None,
    resources: Resources | None = None,
    buildings: dict[str, int] | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"Colony {pid}",
        coords=coords,
        planet_type="normal",
        temperature=20,
        fields_used=50,
        fields_max=300,
        resources=resources or Resources(pig_iron=800_000, metal=800_000, kryptonite=800_000, spice=400_000),
        storage=Resources(pig_iron=10_000_000, metal=10_000_000, kryptonite=10_000_000, spice=10_000_000),
        energy=EnergyBalance(1000, 200),
        buildings=dict(buildings or {"b1": 20, "b2": 20, "b3": 20, "b4": 20, "b6": 20, "b8": 10, "b9": 10, "b12": 12}),
        ships=dict(ships or {"s10": 5, "s3": 120, "s11": 50}),
    )


def _in_flight_jobs(origin_coords: str, count: int) -> tuple[QueueJob, ...]:
    return tuple(
        QueueJob(
            category="fleet",
            name=f"Attack → [02:380:{10 + i:02d}]",
            remaining_text="00:15:00",
            remaining_seconds=900.0,
            finish_ts=_NOW + 900.0,
            origin_coords=origin_coords,
            detail="Outbound · 5x s3",
        )
        for i in range(count)
    )


def _event_target(coords: str = "02:380:04") -> dict[str, object]:
    return {
        "coords": coords,
        "status_color": "free",
        "owner": "",
        "has_debris": False,
        "is_event_planet": True,
        "event_planet_image": "/img/planet/planet_71_small.gif",
        "event_cooldown_until_ts": 0.0,
    }


def _raid_target(coords: str = "02:380:05", *, is_spacia: bool = False) -> dict[str, object]:
    return {
        "coords": coords,
        "status_color": "yellow",
        "owner": "Spacia" if is_spacia else "InactiveFarm",
        "is_spacia": is_spacia,
        "has_debris": False,
        "last_spied_ts": _NOW - 300.0,
        "spy_report_ts": _NOW - 300.0,
        "spy_resources": {"pig_iron": 3_000_000, "metal": 3_000_000, "kryptonite": 2_000_000, "spice": 1_000_000},
        "spy_ships": {},
        "spy_defenses": {},
        "ships_seen": True,
        "defenses_seen": True,
    }


def _spy_target(coords: str = "02:380:06") -> dict[str, object]:
    return {
        "coords": coords,
        "status_color": "yellow",
        "owner": "UnspiedFarm",
        "has_debris": False,
        "last_spied_ts": 0.0,
    }


def _make_state(
    planets: tuple[PlanetState, ...],
    *,
    slot_limits: dict[str, int],
    queues: tuple[QueueJob, ...],
    raid_targets: tuple[dict[str, object], ...],
    raid_stats: dict[str, object] | None = None,
) -> GameState:
    rs: dict[str, object] = {"fleet_slot_limits": slot_limits}
    if raid_stats:
        rs.update(raid_stats)
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="Hero",
        active_planet_id=planets[0].planet_id,
        planets=planets,
        researches={"r4": 8, "r5": 8, "r6": 10, "r7": 8, "r12": 6},
        raid_targets=raid_targets,
        raid_stats=rs,
        active_queues=queues,
        timestamp=_NOW,
    )


def _exec_fleet_on(actions: list[object], pid: int) -> list[object]:
    fleet_kinds = {"EVENT_FLIGHT", "ATTACK", "TRANSPORT", "RECYCLE", "COLONIZE", "STATION", "SPY"}
    return [
        a
        for a in actions
        if getattr(a, "planet_id", None) == pid
        and getattr(a, "executable_now", False)
        and getattr(a, "kind", "") in fleet_kinds
    ]


def test_p2_event_flight_never_doublebooks_last_non_escape_slot_with_attack_or_transport() -> None:
    """With `full_events_mode=False` and 1 free non-escape slot (9/11 + 1 P0 escape), P2 `EVENT_FLIGHT` never double-books."""
    # Single colony p1: physical 11 slots, 1 reserved for P0 escape -> 10 usable, 9 in flight -> 1 free non-escape slot!
    p1 = _planet(101, "02:380:01")
    st_single = _make_state(
        (p1,),
        slot_limits={"101": 11},
        queues=_in_flight_jobs("02:380:01", 9),
        raid_targets=(_event_target("02:380:04"), _raid_target("02:380:05")),
    )
    cfg_attack = StrategyConfig(
        allow_raids=True,
        allow_galaxy_scan=True,
        allow_transport=False,
        allow_research=False,
        allow_shipyard=False,
        full_events_mode=False,
        reserved_spy_slots=0,
        slot_yardstick_enabled=False,
    )
    plan_single = plan_actions(st_single, config=cfg_attack, now_ts=_NOW)
    atk_single = [a for a in plan_single if a.kind == "ATTACK" and a.planet_id == 101]
    ev_single = [a for a in plan_single if a.kind == "EVENT_FLIGHT"]
    assert any(a.executable_now for a in atk_single)
    assert len(ev_single) == 1
    assert ev_single[0].priority == "P2"
    assert ev_single[0].executable_now is False
    assert "hold:" in ev_single[0].reason.lower()
    assert len(_exec_fleet_on(plan_single, 101)) == 1

    # Add a second colony p2 with free slots -> ATTACK keeps p1's last slot, EVENT_FLIGHT shifts to p2!
    p2 = _planet(102, "02:380:02", ships={"s10": 5})
    st_two = _make_state(
        (p1, p2),
        slot_limits={"101": 11, "102": 11},
        queues=_in_flight_jobs("02:380:01", 9),
        raid_targets=(_event_target("02:380:04"), _raid_target("02:380:05")),
    )
    plan_two = plan_actions(st_two, config=cfg_attack, now_ts=_NOW)
    ev_two = [a for a in plan_two if a.kind == "EVENT_FLIGHT"]
    assert len(ev_two) == 1
    assert ev_two[0].executable_now is True
    assert ev_two[0].planet_id == 102
    assert len(_exec_fleet_on(plan_two, 101)) == 1

    # Transport claiming p1's 1 free non-escape slot -> P2 EVENT_FLIGHT holds (no double-book on p1).
    p1_donor = _planet(
        101,
        "02:380:01",
        ships={"s10": 5, "s3": 200},
        resources=Resources(pig_iron=8_000_000, metal=8_000_000, kryptonite=8_000_000, spice=4_000_000),
    )
    p2_need = _planet(
        102,
        "02:380:02",
        ships={"s10": 0, "s3": 0},
        resources=Resources(pig_iron=0, metal=0, kryptonite=0, spice=0),
        buildings={"b1": 25, "b2": 25, "b3": 25, "b4": 25, "b6": 25, "b8": 10, "b9": 10, "b12": 12},
    )
    st_tr = _make_state(
        (p1_donor, p2_need),
        slot_limits={"101": 11, "102": 11},
        queues=_in_flight_jobs("02:380:01", 9),
        raid_targets=(_event_target("02:380:04"),),
    )
    cfg_tr = StrategyConfig(
        allow_raids=False,
        allow_galaxy_scan=True,
        allow_transport=True,
        allow_research=False,
        allow_shipyard=False,
        full_events_mode=False,
        reserved_spy_slots=0,
        slot_yardstick_enabled=False,
    )
    plan_tr = plan_actions(st_tr, config=cfg_tr, now_ts=_NOW)
    tr_exec = [a for a in plan_tr if a.kind == "TRANSPORT" and a.planet_id == 101 and a.executable_now]
    ev_tr = [a for a in plan_tr if a.kind == "EVENT_FLIGHT"]
    if tr_exec:
        assert len(ev_tr) == 1 and ev_tr[0].executable_now is False
    assert len(_exec_fleet_on(plan_tr, 101)) <= 1


def test_p1_event_flight_full_events_and_treasure_chests_reserve_slot_over_attack_transport_and_spy() -> None:
    """When `EVENT_FLIGHT` is P1 (`full_events_mode=True` or `needs_space_pass_chests=True`), it reserves the slot."""
    p1 = _planet(
        101,
        "02:380:01",
        ships={"s10": 5, "s3": 200},
        resources=Resources(pig_iron=8_000_000, metal=8_000_000, kryptonite=8_000_000, spice=4_000_000),
    )
    p2_need = _planet(
        102,
        "02:380:02",
        ships={"s10": 0, "s3": 0},
        resources=Resources(pig_iron=0, metal=0, kryptonite=0, spice=0),
    )

    # (a) full_events_mode=True with 1 free non-escape slot -> EVENT_FLIGHT wins; ATTACK, TRANSPORT, SPY all held!
    st_full = _make_state(
        (p1, p2_need),
        slot_limits={"101": 11, "102": 11},
        queues=_in_flight_jobs("02:380:01", 9),
        raid_targets=(_event_target("02:380:04"), _raid_target("02:380:05"), _spy_target("02:380:06")),
    )
    cfg_full = StrategyConfig(
        allow_raids=True,
        allow_galaxy_scan=True,
        allow_transport=True,
        allow_research=False,
        allow_shipyard=False,
        full_events_mode=True,
        reserved_spy_slots=1,
        slot_yardstick_enabled=False,
    )
    plan_full = plan_actions(st_full, config=cfg_full, now_ts=_NOW)
    exec_full = _exec_fleet_on(plan_full, 101)
    assert len(exec_full) == 1
    assert getattr(exec_full[0], "kind", "") == "EVENT_FLIGHT"
    assert getattr(exec_full[0], "priority", "") == "P1"

    # (b) full_events_mode=False + active Treasure Chests (`needs_space_pass_chests=True`) -> EVENT_FLIGHT P1 reserves!
    tc_stats: dict[str, object] = {
        "event_calendar": {
            "entries": [
                {
                    "slug": EVENT_TREASURE_CHESTS,
                    "name": "Treasure Chests",
                    "start_date": "2026-12-01",
                    "end_date": "2026-12-08",
                    "active": True,
                }
            ]
        },
        "space_pass": {
            "tasks": [{"name": "Treasure Hunt", "description": "Collect 400 Gold chests", "done": 120, "goal": 400}]
        },
    }
    st_tc = _make_state(
        (p1, p2_need),
        slot_limits={"101": 11, "102": 11},
        queues=_in_flight_jobs("02:380:01", 9),
        raid_targets=(_event_target("02:380:04"), _raid_target("02:380:05"), _spy_target("02:380:06")),
        raid_stats=tc_stats,
    )
    cfg_tc = StrategyConfig(
        allow_raids=True,
        allow_galaxy_scan=True,
        allow_transport=True,
        allow_research=False,
        allow_shipyard=False,
        full_events_mode=False,
        reserved_spy_slots=1,
        slot_yardstick_enabled=False,
    )
    plan_tc = plan_actions(st_tc, config=cfg_tc, now_ts=_NOW)
    exec_tc = _exec_fleet_on(plan_tc, 101)
    assert len(exec_tc) == 1
    assert getattr(exec_tc[0], "kind", "") == "EVENT_FLIGHT"
    assert getattr(exec_tc[0], "priority", "") == "P1"

    # (c) full_events_mode=True with Spacia + EVENT_FLIGHT on 1 free non-escape slot -> zero double-book!
    st_spacia = _make_state(
        (p1,),
        slot_limits={"101": 11},
        queues=_in_flight_jobs("02:380:01", 9),
        raid_targets=(_event_target("02:380:04"), _raid_target("02:380:05", is_spacia=True)),
    )
    plan_spacia = plan_actions(st_spacia, config=cfg_full, now_ts=_NOW)
    exec_spacia = _exec_fleet_on(plan_spacia, 101)
    assert len(exec_spacia) == 1
    assert getattr(exec_spacia[0], "kind", "") == "EVENT_FLIGHT"
