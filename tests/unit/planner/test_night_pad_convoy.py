"""Unit tests for `night-pad (2)`: night convoy launch hold, storage-cap exemption, and open-price hook."""

from __future__ import annotations

from datetime import datetime, timezone

from backend.core.config import StrategyConfig
from backend.core.hub_convoy_policy import (
    NIGHT_CONVOY_HOLD_REASON,
    evaluate_hub_convoy_launch_window,
)
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.planner.heuristics import plan_actions, plan_fleet_and_attack_actions, summarize_hub_convoy

HUB_ID = 101
COL_ID = 102


def _utc(hour: int, minute: int = 0, second: int = 0, *, day: int = 29) -> float:
    return datetime(2026, 11, day, hour, minute, second, tzinfo=timezone.utc).timestamp()


def _planet(
    pid: int,
    coords: str,
    *,
    name: str,
    b8: int = 5,
    resources: Resources | None = None,
    storage: Resources | None = None,
    ships: dict[str, int] | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        temperature=20,
        fields_used=300 if pid == HUB_ID else 60,
        fields_max=300,
        energy=EnergyBalance(5_000, 4_000),
        planet_type="normal",
        buildings={
            "b1": 15,
            "b2": 15,
            "b3": 15,
            "b4": 15,
            "b5": 15,
            "b7": 12 if pid == HUB_ID else 0,
            "b8": b8,
            "b9": 13 if pid == HUB_ID else 10,
            "b10": 6,
        },
        resources=resources or Resources(0, 600_000, 400_000, 300_000),
        storage=storage or Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        ships=dict(ships or {}),
    )


def _cfg(**overrides: object) -> StrategyConfig:
    base: dict[str, object] = {
        "planner_mode": "priority",
        "allow_transport": True,
        "allow_multi_planet": True,
        "allow_raids": False,
        "allow_colonize": False,
        "allow_galaxy_scan": False,
        "allow_research": False,
        "allow_shipyard": False,
        "reserved_spy_slots": 0,
        "max_planets": 2,
        "starbase_program_enabled": True,
        "hub_convoy_enabled": True,
        "hub_convoy_spice_floor": 100_000,
        "hub_convoy_min_load": 400_000,
        "storage_warn_ratio": 0.85,
        "colony_escape_reserve_max_per_planet": 0,
    }
    base.update(overrides)
    return StrategyConfig(**base)


def _state(*planets: PlanetState, now_ts: float, raid_targets: tuple[dict[str, object], ...] = ()) -> GameState:
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now_ts,
        speedup_factor=20.0,
        active_planet_id=planets[0].planet_id,
        planets=tuple(planets),
        researches={
            "r1": 8,
            "r2": 8,
            "r3": 8,
            "r4": 8,
            "r5": 8,
            "r6": 8,
            "r7": 8,
            "r8": 8,
            "r9": 8,
            "r12": 8,
            "r14": 8,
            "r15": 2,
        },
        raid_targets=raid_targets,
    )


def test_convoy_launch_window_boundaries_and_open_price_hook() -> None:
    # Night arrival at 02:30Z -> hold.
    d_night = evaluate_hub_convoy_launch_window(
        now_ts=_utc(2, 10),
        one_way_seconds=1_200.0,
        cargo_total=1_200_000,
        relieves_capped_storage=False,
    )
    assert d_night.allowed is False
    assert d_night.hold_reason == NIGHT_CONVOY_HOLD_REASON

    # Pre-window boundary: 22:30Z + 20m = 22:50Z allowed; 22:45Z + 20m = 23:05Z held.
    assert (
        evaluate_hub_convoy_launch_window(
            now_ts=_utc(22, 30, day=28),
            one_way_seconds=1_200.0,
            cargo_total=1_200_000,
            relieves_capped_storage=False,
        ).allowed
        is True
    )
    assert (
        evaluate_hub_convoy_launch_window(
            now_ts=_utc(22, 45, day=28),
            one_way_seconds=1_200.0,
            cargo_total=1_200_000,
            relieves_capped_storage=False,
        ).allowed
        is False
    )

    # Morning recovery boundary: 05:30Z + 20m = 05:50Z held; 05:45Z + 20m = 06:05Z launches early!
    assert (
        evaluate_hub_convoy_launch_window(
            now_ts=_utc(5, 30),
            one_way_seconds=1_200.0,
            cargo_total=1_200_000,
            relieves_capped_storage=False,
        ).allowed
        is False
    )
    assert (
        evaluate_hub_convoy_launch_window(
            now_ts=_utc(5, 45),
            one_way_seconds=1_200.0,
            cargo_total=1_200_000,
            relieves_capped_storage=False,
        ).allowed
        is True
    )

    # Storage-cap overflow safety valve ALWAYS allows launch.
    assert (
        evaluate_hub_convoy_launch_window(
            now_ts=_utc(2, 10),
            one_way_seconds=1_200.0,
            cargo_total=1_200_000,
            relieves_capped_storage=True,
            open_cost=10_000_000.0,
            convoy_value=100_000.0,
        ).allowed
        is True
    )

    # Explicit open-price hook cleanly replaces the fixed night clock check when provided.
    d_open_hold = evaluate_hub_convoy_launch_window(
        now_ts=_utc(14, 0),
        one_way_seconds=1_200.0,
        cargo_total=1_200_000,
        relieves_capped_storage=False,
        open_cost=200_000.0,
        convoy_value=150_000.0,
    )
    assert d_open_hold.allowed is False and "Fleet open-price" in d_open_hold.hold_reason
    assert (
        evaluate_hub_convoy_launch_window(
            now_ts=_utc(2, 10),
            one_way_seconds=1_200.0,
            cargo_total=1_200_000,
            relieves_capped_storage=False,
            open_cost=200_000.0,
            convoy_value=250_000.0,
        ).allowed
        is True
    )
    assert (
        evaluate_hub_convoy_launch_window(
            now_ts=_utc(14, 0),
            one_way_seconds=1_200.0,
            cargo_total=150_000,
            relieves_capped_storage=False,
            open_cost=200_000.0,
        ).allowed
        is False
    )


def test_planner_holds_night_convoy_unless_capped_storage_or_post_0600z_arrival() -> None:
    hub = _planet(
        HUB_ID,
        "02:380:12",
        name="Hub",
        resources=Resources(0, 10_000_000, 10_000_000, 10_000_000),
        ships={"s3": 20},
    )
    normal_col = _planet(
        COL_ID,
        "02:381:04",
        name="Col-Normal",
        resources=Resources(0, 800_000, 500_000, 300_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        ships={"s3": 10},
    )
    # At 02:00Z (arrives ~02:38Z in lull): held with executable_now=False and counted in waiting_colonies.
    t_night = _utc(2, 0)
    st_night = _state(hub, normal_col, now_ts=t_night)
    acts_night = plan_actions(st_night, config=_cfg(), now_ts=t_night)
    hc_night = next(
        a for a in acts_night if a.kind == "TRANSPORT" and a.planet_id == COL_ID and a.reason.startswith("Hub convoy:")
    )
    assert hc_night.executable_now is False
    assert f"[Hold: {NIGHT_CONVOY_HOLD_REASON}]" in hc_night.reason
    assert summarize_hub_convoy(st_night, _cfg(), actions=acts_night, now_ts=t_night)["waiting_colonies"] == 1

    # At 05:55Z (one-way flight ~38m -> arrives ~06:33Z after window): launches executable_now=True!
    t_pre_dawn = _utc(5, 55)
    st_pre_dawn = _state(hub, normal_col, now_ts=t_pre_dawn)
    acts_pre_dawn = plan_actions(st_pre_dawn, config=_cfg(), now_ts=t_pre_dawn)
    hc_pre_dawn = next(
        a
        for a in acts_pre_dawn
        if a.kind == "TRANSPORT" and a.planet_id == COL_ID and a.reason.startswith("Hub convoy:")
    )
    assert hc_pre_dawn.executable_now is True
    assert "Hold:" not in hc_pre_dawn.reason

    # At 02:00Z with capped colony storage (>= 85% storage_warn_ratio): overflow exemption allows immediate launch!
    capped_col = _planet(
        COL_ID,
        "02:381:04",
        name="Col-Capped",
        resources=Resources(0, 44_000_000, 500_000, 300_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        ships={"s3": 200},
    )
    st_capped = _state(hub, capped_col, now_ts=t_night)
    acts_capped = plan_actions(st_capped, config=_cfg(), now_ts=t_night)
    hc_capped = next(
        a for a in acts_capped if a.kind == "TRANSPORT" and a.planet_id == COL_ID and a.reason.startswith("Hub convoy:")
    )
    assert hc_capped.executable_now is True


def test_night_held_hub_convoy_does_not_reserve_colony_raid_slots() -> None:
    hub = _planet(
        HUB_ID,
        "02:380:12",
        name="Hub",
        resources=Resources(0, 10_000_000, 10_000_000, 10_000_000),
        ships={"s3": 2},
    )
    # Single-slot colony (fields full so builds don't reserve surplus, b10=0 -> max 1 slot) with small raid + convoy.
    col = PlanetState(
        **{
            **_planet(
                COL_ID,
                "02:381:04",
                name="Col-Slot1",
                resources=Resources(0, 900_000, 600_000, 300_000),
                ships={"s3": 12},
            ).__dict__,
            "fields_used": 300,
            "buildings": {**_planet(COL_ID, "02:381:04", name="Col-Slot1").buildings, "b10": 0},
        }
    )
    small_idle = {
        "coords": "02:381:10",
        "owner": "Idle",
        "planet_name": "Idle",
        "is_spacia": False,
        "status_color": "yellow",
        "has_spy_intel": True,
        "resources": {"pig_iron": 40_000, "metal": 120_000, "kryptonite": 40_000, "spice": 10_000},
        "fleet": {},
        "defense": {},
    }
    # Daytime (12:00Z): Hub convoy launches and reserves the colony's 1 slot against the small raid.
    t_day = _utc(12, 0)
    st_day = _state(hub, col, now_ts=t_day, raid_targets=({**small_idle, "last_spied_ts": t_day - 60.0},))
    acts_day = plan_fleet_and_attack_actions(
        st_day,
        config=_cfg(allow_raids=True),
        existing_plan=(),
        priority_resource_need={},
        now_ts=t_day,
    )
    conv_day = [
        a for a in acts_day if a.kind == "TRANSPORT" and a.planet_id == COL_ID and a.reason.startswith("Hub convoy:")
    ]
    atk_day = [a for a in acts_day if a.kind == "ATTACK" and a.planet_id == COL_ID]
    assert len(conv_day) == 1 and conv_day[0].executable_now is True
    assert len(atk_day) == 1 and atk_day[0].executable_now is False and "reserved for Transport" in atk_day[0].reason

    # Night (02:00Z): Hub convoy is held (`Night lull arrival`) and MUST NOT consume the colony's slot.
    t_night = _utc(2, 0)
    st_night = _state(hub, col, now_ts=t_night, raid_targets=({**small_idle, "last_spied_ts": t_night - 60.0},))
    acts_night = plan_fleet_and_attack_actions(
        st_night,
        config=_cfg(allow_raids=True),
        existing_plan=(),
        priority_resource_need={},
        now_ts=t_night,
    )
    conv_night = [
        a for a in acts_night if a.kind == "TRANSPORT" and a.planet_id == COL_ID and a.reason.startswith("Hub convoy:")
    ]
    atk_night = [a for a in acts_night if a.kind == "ATTACK" and a.planet_id == COL_ID]
    assert len(conv_night) == 1 and conv_night[0].executable_now is False
    assert len(atk_night) == 1 and atk_night[0].executable_now is True
