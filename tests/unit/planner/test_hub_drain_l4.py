"""Landing 4 tests: daytime Hub surplus raid `s3` stationing to <=4 free-slot colonies and raid-origin telemetry."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timezone
import logging

import pytest

from backend.core.action_priority import ai_tick_rank_key
from backend.core.config import StrategyConfig
from backend.core.hub_drain import HUB_SURPLUS_STATION_TAG, is_hub_surplus_station_ready
from backend.core.model import EnergyBalance, FleetAlert, GameState, PlanetState, QueueJob, Resources
from backend.planner.heuristics import (
    plan_actions,
    plan_fleet_and_attack_actions,
    plan_interplanet_stationing,
)

DAY_NOW = datetime(2026, 11, 29, 14, 0, tzinfo=timezone.utc).timestamp()
NIGHT_NOW = datetime(2026, 11, 29, 2, 15, tzinfo=timezone.utc).timestamp()
PRE_NIGHT_NOW = datetime(2026, 11, 29, 22, 45, tzinfo=timezone.utc).timestamp()
RESEARCH = {"r4": 11, "r5": 10, "r6": 10, "r15": 1}


def _cfg(**overrides: object) -> StrategyConfig:
    base: dict[str, object] = {
        "planner_mode": "priority",
        "allow_research": False,
        "allow_shipyard": False,
        "allow_transport": True,
        "allow_multi_planet": True,
        "allow_colonize": False,
        "allow_raids": True,
        "allow_galaxy_scan": False,
        "colony_escape_reserved_slots": 1,
        "colony_escape_reserve_max_per_planet": 25,
        "min_colony_fields": 200,
    }
    base.update(overrides)
    return StrategyConfig(**base)


def _planet(
    pid: int,
    coords: str,
    *,
    name: str = "Colony",
    b8: int = 0,
    b10: int = 11,
    b16: int = 0,
    ships: dict[str, int] | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        planet_type="normal",
        temperature=20,
        fields_used=60,
        fields_max=300,
        energy=EnergyBalance(5_000, 4_000),
        buildings={"b1": 15, "b2": 15, "b3": 15, "b4": 10, "b8": b8, "b9": 10, "b10": b10, "b16": b16},
        resources=Resources(500_000, 1_500_000, 1_500_000, 500_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        ships=dict(ships or {}),
    )


def _raid_target(coords: str = "02:385:09", res_each: int = 3_000_000) -> dict[str, object]:
    return {
        "coords": coords,
        "owner": "SpaciaTarget",
        "planet_name": f"Spacia-{coords}",
        "is_spacia": True,
        "status_color": "yellow",
        "is_inactive": True,
        "last_spied_ts": DAY_NOW - 120.0,
        "resources": {"pig_iron": res_each, "metal": res_each, "kryptonite": res_each, "spice": res_each},
        "ships": {},
        "defense": {},
    }


def _hub_and_colonies(
    *,
    hub_s3: int = 363,
    col_s3_list: Sequence[int] | tuple[int, ...] = (25, 25, 25, 25, 25, 25),
    now_ts: float = DAY_NOW,
    alerts: tuple[FleetAlert, ...] = (),
    queues: tuple[QueueJob, ...] = (),
    col_b10: int = 11,
) -> GameState:
    hub = _planet(101, "02:380:12", name="Hub", b8=12, b10=13, b16=1, ships={"s16": 2, "s3": hub_s3})
    colonies = tuple(
        _planet(102 + idx, f"02:381:0{idx + 1}", name=f"Col-{idx + 1}", b10=col_b10, ships={"s3": s3_cnt})
        for idx, s3_cnt in enumerate(col_s3_list)
    )
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now_ts,
        active_planet_id=101,
        planets=(hub, *colonies),
        researches=RESEARCH,
        fleet_alerts=alerts,
        active_queues=queues,
        raid_targets=(_raid_target("02:385:09"), _raid_target("02:386:09")),
        raid_stats={"slot_yardstick_history": {"empire": {"r_hi": 250_000.0, "h_hi": 2.0}}},
    )


def test_daytime_stations_15_to_25_spare_s3_to_at_most_4_colonies_and_keeps_100_on_hub() -> None:
    st = _hub_and_colonies(hub_s3=363, col_s3_list=(25, 25, 25, 25, 25, 25), now_ts=DAY_NOW)
    cfg = _cfg()
    acts = plan_interplanet_stationing(st, cfg, now_ts=DAY_NOW)
    s3_stations = [a for a in acts if a.kind == "STATION" and "s3" in a.target_name]
    assert len(s3_stations) == 4
    for act in s3_stations:
        assert act.priority == "P1"
        assert HUB_SURPLUS_STATION_TAG in act.reason
        assert 15 <= (act.target_level or 0) <= 25
        assert is_hub_surplus_station_ready(act, st) is True
        # Ranks in the same P1 Hub-surplus band ahead of ordinary P2 fleets.
        assert ai_tick_rank_key(act, set(), state=st)[0] == 1

    sent_total = sum(act.target_level or 0 for act in s3_stations)
    assert 363 - sent_total >= 100

    # When Hub keeps >= 100 spare, 120 s3 allows one 20x batch while 114 s3 emits 0.
    st_120 = _hub_and_colonies(hub_s3=120, col_s3_list=(25, 25), now_ts=DAY_NOW)
    s3_120 = [a for a in plan_interplanet_stationing(st_120, cfg, now_ts=DAY_NOW) if "s3" in a.target_name]
    assert len(s3_120) == 1 and s3_120[0].target_level == 20
    assert 120 - (s3_120[0].target_level or 0) >= 100

    st_114 = _hub_and_colonies(hub_s3=114, col_s3_list=(25, 25), now_ts=DAY_NOW)
    assert [a for a in plan_interplanet_stationing(st_114, cfg, now_ts=DAY_NOW) if "s3" in a.target_name] == []


def test_respects_seeded_cap_of_4_and_daytime_only_and_hostile_alert_guards() -> None:
    cfg = _cfg()
    # 3 colonies already hold >= 15 s3 above reserve (45..50 total) -> deploys to at most 1 new colony.
    st_3 = _hub_and_colonies(hub_s3=363, col_s3_list=(50, 45, 40, 25, 25), now_ts=DAY_NOW)
    s3_3 = [a for a in plan_interplanet_stationing(st_3, cfg, now_ts=DAY_NOW) if "s3" in a.target_name]
    assert len(s3_3) == 1
    assert s3_3[0].target_id == 105

    # 4 already seeded -> zero further deploys.
    st_4 = _hub_and_colonies(hub_s3=363, col_s3_list=(50, 45, 40, 40, 25), now_ts=DAY_NOW)
    assert [a for a in plan_interplanet_stationing(st_4, cfg, now_ts=DAY_NOW) if "s3" in a.target_name] == []

    # Night lull (02:15Z), pre-night arrival inside 23:00-06:00Z (22:45Z + ~1h), or quiet hours -> 0 deploys.
    for ts in (NIGHT_NOW, PRE_NIGHT_NOW):
        st_night = _hub_and_colonies(hub_s3=363, col_s3_list=(25, 25), now_ts=ts)
        assert [a for a in plan_interplanet_stationing(st_night, cfg, now_ts=ts) if "s3" in a.target_name] == []
    st_q = _hub_and_colonies(hub_s3=363, col_s3_list=(25, 25), now_ts=DAY_NOW)
    cfg_q = _cfg(operator_quiet_hours_utc="13:00-16:00")
    assert [a for a in plan_interplanet_stationing(st_q, cfg_q, now_ts=DAY_NOW) if "s3" in a.target_name] == []

    # Hostile alert on colony (watching or attacking) -> no deploy to alerted target.
    alert = FleetAlert(
        mission="attack",
        hostile=True,
        summary="Incoming hostile",
        target_coords="02:381:01",
        target_name="Col-1",
        remaining_seconds=1800.0,
    )
    st_alert = _hub_and_colonies(hub_s3=363, col_s3_list=(25, 25), now_ts=DAY_NOW, alerts=(alert,))
    assert [a for a in plan_interplanet_stationing(st_alert, cfg, now_ts=DAY_NOW) if "s3" in a.target_name] == []

    # Colonies with < 3 free slots are ineligible.
    st_tight = _hub_and_colonies(hub_s3=363, col_s3_list=(25, 25), now_ts=DAY_NOW, col_b10=1)
    assert [a for a in plan_interplanet_stationing(st_tight, cfg, now_ts=DAY_NOW) if "s3" in a.target_name] == []


def test_seeded_colony_flies_raids_and_emits_one_telemetry_line_per_plan(caplog: pytest.LogCaptureFixture) -> None:
    # Seeded colony Col-1 holds 50 s3 (25 above reserve) and free slots while Hub holds 13/14 slots busy -> Col-1 raids!
    hub_busy = tuple(
        QueueJob(
            category="fleet",
            name=f"Flight {i}",
            remaining_text="2h",
            remaining_seconds=7200.0,
            queue_slot=i + 1,
            detail="1x s3",
            origin_coords="02:380:12",
        )
        for i in range(12)
    ) + (
        QueueJob(
            category="fleet",
            name="Attack → [02:399:01]",
            remaining_text="2h",
            remaining_seconds=7200.0,
            queue_slot=13,
            detail="10x s3",
            origin_coords="02:380:12",
        ),
    )
    st = _hub_and_colonies(hub_s3=120, col_s3_list=(50, 25), now_ts=DAY_NOW, queues=hub_busy)
    cfg = _cfg()
    with caplog.at_level(logging.INFO, logger="backend.planner.heuristics.hub_raid_s3"):
        fleet_acts = plan_fleet_and_attack_actions(st, config=cfg, now_ts=DAY_NOW)
    colony_attacks = [a for a in fleet_acts if a.kind == "ATTACK" and a.executable_now and a.planet_id == 102]
    assert colony_attacks

    tel_lines = [r.message for r in caplog.records if "Hub-drain raid telemetry:" in r.message]
    assert len(tel_lines) == 1
    assert "in_flight(hub=1 colony=0)" in tel_lines[0]
    assert f"planned_ready(hub=0 colony={len(colony_attacks)})" in tel_lines[0]
    assert "hub_slots=13/14" in tel_lines[0]
    assert "seeded_colonies=1" in tel_lines[0]

    caplog.clear()
    with caplog.at_level(logging.INFO, logger="backend.planner.heuristics.hub_raid_s3"):
        plan_actions(st, config=cfg, now_ts=DAY_NOW)
    assert len([r for r in caplog.records if "Hub-drain raid telemetry:" in r.message]) == 1
