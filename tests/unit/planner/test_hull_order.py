"""Unit tests for `hull-order`: fast `s1 -> s2 -> unreserved s3 -> s11` while rubble is ready."""

from __future__ import annotations

from datetime import datetime, timezone

from backend.combat.cargo import select_transport_ships as plan_select_ships
from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.core.transport_hulls import (
    RUBBLE_READY_TRANSPORT_HULL_ORDER,
    TRANSPORT_HULL_ORDER,
    load_transport_hulls,
    resolve_transport_exec_prefer_fast,
)
from backend.planner.heuristics import plan_actions, plan_fleet_and_attack_actions, plan_interplanet_transports
from backend.session.executor.missions import compute_transport_cargo_and_ships


def _rubble_stats(*, active: bool = True, r_hi: float = 220_000.0) -> dict[str, object]:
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
                {"name": "Recycle 100 full rubblefields", "done": 38, "goal": 100, "free_collected": False},
            ],
        },
        "slot_yardstick": {"R_hi": r_hi, "raid_R_hi": r_hi, "H_hi": 2.4, "L_hi": 32.0},
    }


def _planet(
    pid: int,
    coords: str,
    *,
    name: str | None = None,
    b1: int = 15,
    b8: int = 5,
    b9: int = 8,
    b10: int = 11,
    b16: int = 0,
    lab: int = 0,
    resources: Resources | None = None,
    storage: Resources | None = None,
    buildings: dict[str, int] | None = None,
    ships: dict[str, int] | None = None,
) -> PlanetState:
    blds = {
        "b1": b1,
        "b2": 15,
        "b3": 15,
        "b4": 10,
        "b5": 10,
        "b6": 8,
        "b7": lab,
        "b8": b8,
        "b9": b9,
        "b10": b10,
        "b11": 10,
        "b12": 10,
        "b13": 10,
        "b14": 10,
        "b15": 10,
        "b16": b16,
    }
    if buildings:
        blds.update(buildings)
    return PlanetState(
        planet_id=pid,
        name=name or f"Colony-{pid}",
        coords=coords,
        temperature=20,
        fields_used=90,
        fields_max=300,
        energy=EnergyBalance(5_000, 4_000),
        planet_type="normal",
        buildings=blds,
        resources=resources or Resources(0, 0, 0, 100_000),
        storage=storage or Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        ships=dict(ships or {}),
    )


def _debris_target(coords: str, *, amount: int = 3_000_000) -> dict[str, object]:
    return {
        "coords": coords,
        "owner": "",
        "planet_name": "",
        "has_debris": True,
        "debris_pig_iron": amount,
        "debris_metal": 0,
        "debris_kryptonite": 0,
        "debris_spice": 0,
    }


def _spacia_target(coords: str, *, stock_each: int = 2_000_000) -> dict[str, object]:
    return {
        "coords": coords,
        "owner": "Spacia",
        "planet_name": "Spacia Planet",
        "score": 500,
        "defense_power": 0,
        "fleet_power": 0,
        "is_inactive": True,
        "is_spacia": True,
        "ships": True,
        "resources": {
            "pig_iron": stock_each,
            "metal": stock_each,
            "kryptonite": stock_each,
            "spice": stock_each,
        },
        "age_hours": 0.2,
    }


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
        "max_planets": 4,
        "starbase_program_enabled": True,
        "hub_convoy_enabled": False,
        "hub_lender_enabled": True,
        "slot_yardstick_enabled": False,
    }
    base.update(overrides)
    return StrategyConfig(**base)


def test_leaf_load_order_switches_on_rubble_ready_and_respects_raid_reserve_and_shortfall() -> None:
    assert TRANSPORT_HULL_ORDER == ("s1", "s11", "s2", "s3")
    assert RUBBLE_READY_TRANSPORT_HULL_ORDER == ("s1", "s2", "s3", "s11")

    for select in (plan_select_ships,):
        # 13:50:10 live shape: 335 unreserved s3 + 841 s11 carrying ~465k -> 2x s3 while rubble ready.
        assert select({"s3": 335, "s11": 841}, 465_268, prefer_fast_before_recycler=True) == {"s3": 2}
        # Outside rubble-ready state: unchanged legacy s1 -> s11 -> s2 -> s3.
        assert select({"s3": 335, "s11": 841}, 465_268, prefer_fast_before_recycler=False) == {"s11": 19}

        # Mixed order s1 -> s2 -> unreserved s3 -> s11 while raid-reserved s3 stays home.
        # Unreserved s3 = 10 - 9 = 1 (250k) + 5x s1 (30k) + 4x s2 (120k) = 400k; remaining 65k falls back to 3x s11.
        mixed = select(
            {"s1": 5, "s2": 4, "s3": 10, "s11": 80},
            465_000,
            prefer_fast_before_recycler=True,
            raid_s3_reserve=9,
        )
        assert mixed == {"s1": 5, "s2": 4, "s3": 1, "s11": 3}

        # Direct 1x s3 shortfall fallback onto s11.
        assert select({"s3": 1, "s11": 80}, 465_000, prefer_fast_before_recycler=True) == {"s3": 1, "s11": 9}

    # If even s1 + s2 + unreserved s3 + s11 fall short, raid-reserved s3 covers only the remainder.
    assert load_transport_hulls(
        {"s3": 4, "s11": 1},
        600_000,
        lambda k: 250_000 if k == "s3" else 25_000,
        prefer_fast_before_recycler=True,
        raid_s3_reserve=3,
    ) == {"s3": 3, "s11": 1}


def test_1350_hub_loan_prefers_unreserved_s3_while_rubble_ready_and_reverts_when_no_rubble() -> None:
    now_ts = datetime(2026, 11, 28, 13, 50, tzinfo=timezone.utc).timestamp()
    hub = _planet(
        12476,
        "02:380:12",
        name="Hub",
        lab=14,
        b8=12,
        b9=13,
        b10=14,
        b16=1,
        buildings={"b17": 1},
        resources=Resources(2_000_000, 50_000_000, 50_000_000, 12_000_000),
        ships={"s3": 412, "s11": 841},
    )
    # Colony needs ~451,716 Kryptonite (+3% buffer = 465,268) for Pig iron mine 31 -> P1 hub loan.
    dest = _planet(
        12453,
        "02:379:05",
        name="#TT",
        b1=30,
        b8=1,
        b9=5,
        b10=11,
        buildings={"b1": 30, "b2": 10, "b3": 10, "b4": 10, "b5": 10, "b10": 11, "b13": 10},
        resources=Resources(2_000_000, 2_000_000, 100_000, 500_000),
        ships={"s3": 25},
    )
    wait_step = PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=12453,
        planet_coords="02:379:05",
        target_id=1,
        target_name="Pig iron mine",
        target_level=31,
        cost=Resources(600_000, 600_000, 551_716, 0),
        missing=Resources(0, 0, 451_716, 0),
        reason="AI-Planner #10: build Pig iron mine L31 (payback 2.1d)",
        executable_now=False,
        wait_hours=14.0,
    )
    cfg = _cfg(ai_adaptive_execution=True)
    st_ready = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now_ts,
        active_planet_id=12476,
        planets=(hub, dest),
        researches={"r15": 2},
        raid_targets=(_debris_target("02:380:13", amount=3_000_000),),
        raid_stats=_rubble_stats(active=True),
    )
    acts_ready = plan_fleet_and_attack_actions(st_ready, config=cfg, existing_plan=[wait_step], now_ts=now_ts)
    tr_ready = [a for a in acts_ready if a.kind == "TRANSPORT" and a.planet_id == 12476 and a.target_id == 12453]
    assert len(tr_ready) == 1
    assert tr_ready[0].reason.startswith("Hub loan:")
    assert "x s3]" in tr_ready[0].reason and "x s11" not in tr_ready[0].reason
    assert resolve_transport_exec_prefer_fast(st_ready, cfg, reason=tr_ready[0].reason) is True
    _cargo, exec_ships, exec_err = compute_transport_cargo_and_ships(st_ready, hub, tr_ready[0], cfg=cfg)
    assert exec_err is None and set(exec_ships) == {"s3"} and exec_ships["s3"] >= 2

    # Outside event / no ready rubble: same P1 hub loan reverts to legacy s11 order (`s1 -> s11 -> s2 -> s3`).
    st_off = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now_ts,
        active_planet_id=12476,
        planets=(hub, dest),
        researches={"r15": 2},
        raid_targets=(),
        raid_stats=_rubble_stats(active=False),
    )
    acts_off = plan_fleet_and_attack_actions(st_off, config=cfg, existing_plan=[wait_step], now_ts=now_ts)
    tr_off = [a for a in acts_off if a.kind == "TRANSPORT" and a.planet_id == 12476 and a.target_id == 12453]
    assert len(tr_off) == 1
    assert tr_off[0].reason.startswith("Hub loan:")
    assert "x s11]" in tr_off[0].reason and "x s3" not in tr_off[0].reason
    assert resolve_transport_exec_prefer_fast(st_off, cfg, reason=tr_off[0].reason) is False
    _cargo2, exec_off, err_off = compute_transport_cargo_and_ships(st_off, hub, tr_off[0], cfg=cfg)
    assert err_off is None and set(exec_off) == {"s11"}


def test_colony_escape_reserved_s3_and_hub_raid_reserved_s3_keep_s11_fallback() -> None:
    now_ts = datetime(2026, 11, 28, 13, 50, tzinfo=timezone.utc).timestamp()
    hub = _planet(
        12476,
        "02:380:12",
        name="Hub",
        lab=14,
        b8=12,
        b9=13,
        b10=14,
        b16=1,
        resources=Resources(5_000_000, 0, 0, 200_000),
        ships={"s3": 0, "s11": 0},
    )
    # Colony donor holds 60 s11 (1.5M) + 10 s3 (2.5M) = 4.0M capacity, while M+K+S = 5.0M -> ALL 10 s3 escape-reserved!
    col_donor = _planet(
        101,
        "02:379:04",
        b8=0,
        resources=Resources(10_000_000, 3_000_000, 1_500_000, 500_000),
        ships={"s3": 10, "s11": 60},
    )
    dest = _planet(102, "02:379:05", b8=0, resources=Resources(0, 0, 0, 100_000))
    need_p1 = [
        PlannedAction(
            priority="P1",
            kind="WAIT_RESOURCES",
            planet_id=102,
            planet_coords="02:379:05",
            target_name="Warehouse 11",
            reason="Need Pig iron",
            missing=Resources(400_000, 0, 0, 0),
            executable_now=False,
        )
    ]
    st_esc = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now_ts,
        active_planet_id=12476,
        planets=(hub, col_donor, dest),
        raid_targets=(_debris_target("02:379:06", amount=3_000_000),),
        raid_stats=_rubble_stats(active=True),
    )
    tr_esc = plan_interplanet_transports(st_esc, _cfg(hub_lender_enabled=False), existing_plan=need_p1, now_ts=now_ts)
    assert len(tr_esc) == 1
    assert "x s11" in tr_esc[0].reason and "x s3" not in tr_esc[0].reason

    # Hub with 20 s3 all needed for a ready Spacia raid + 80 s11 + P1 Hub loan (465k): keeps raid s3 & uses s11.
    hub_raid_only = _planet(
        12476,
        "02:380:12",
        name="Hub",
        lab=14,
        b8=12,
        b9=13,
        b10=14,
        b16=1,
        buildings={"b17": 1},
        resources=Resources(2_000_000, 50_000_000, 50_000_000, 12_000_000),
        ships={"s3": 20, "s11": 80},
    )
    dest_tt = _planet(
        12453,
        "02:379:05",
        b8=1,
        b9=5,
        buildings={"b1": 30, "b2": 10, "b3": 10, "b4": 10, "b5": 10, "b10": 11, "b13": 10},
        resources=Resources(2_000_000, 2_000_000, 100_000, 500_000),
    )
    wait_tt = PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=12453,
        planet_coords="02:379:05",
        target_id=1,
        target_name="Pig iron mine",
        target_level=31,
        cost=Resources(600_000, 600_000, 551_716, 0),
        missing=Resources(0, 0, 451_716, 0),
        reason="AI-Planner #10: build Pig iron mine L31 (payback 2.1d)",
        executable_now=False,
        wait_hours=14.0,
    )
    st_raid = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now_ts,
        active_planet_id=12476,
        planets=(hub_raid_only, dest_tt),
        researches={"r15": 2},
        raid_targets=(_spacia_target("02:379:10", stock_each=2_500_000), _debris_target("02:380:13")),
        raid_stats=_rubble_stats(active=True),
    )
    acts_raid = plan_fleet_and_attack_actions(
        st_raid, config=_cfg(ai_adaptive_execution=True), existing_plan=[wait_tt], now_ts=now_ts
    )
    tr_hub_raid = [a for a in acts_raid if a.kind == "TRANSPORT" and a.planet_id == 12476]
    assert len(tr_hub_raid) == 1
    assert tr_hub_raid[0].reason.startswith("Hub loan:")
    assert "x s11]" in tr_hub_raid[0].reason and "x s3" not in tr_hub_raid[0].reason
    _c3, exec_raid, err_raid = compute_transport_cargo_and_ships(st_raid, hub_raid_only, tr_hub_raid[0], cfg=_cfg())
    assert err_raid is None and set(exec_raid) == {"s11"}
