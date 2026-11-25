"""Unit tests for B raid-cargo-2: 12h marginal shortfall payback, parallel idle yards, and origin slots."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.planner.heuristics import (
    AI_RAID_CARGO_TAG,
    compute_raid_cargo_target,
    plan_actions,
    plan_fleet_and_attack_actions,
)

_BERLIN = ZoneInfo("Europe/Berlin")


def _planet(
    pid: int,
    coords: str,
    *,
    wf: int,
    ships: dict[str, int] | None = None,
    res: Resources | None = None,
    ptype: str = "normal",
    fb: int = 2,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"P-{pid}",
        coords=coords,
        temperature=20,
        fields_used=50,
        fields_max=300,
        energy=EnergyBalance(5_000, 4_000),
        planet_type=ptype,
        buildings={"b1": 15, "b2": 15, "b3": 15, "b4": 10, "b8": 5, "b9": wf, "b10": fb},
        resources=res or Resources(0, 500_000, 500_000, 0),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        ships=dict(ships or {}),
    )


def _cfg(**overrides: object) -> StrategyConfig:
    base: dict[str, object] = {
        "planner_mode": "priority",
        "raid_cargo_auto": True,
        "allow_shipyard": True,
        "allow_multi_planet": True,
        "allow_galaxy_scan": False,
        "allow_colonize": False,
        "allow_research": False,
        "allow_transport": False,
        "allow_raids": True,
        "reserved_spy_slots": 0,
    }
    base.update(overrides)
    return StrategyConfig(**base)


def test_24h_shortfall_curve_12h_cutoff_and_non_full_hull_exclusion() -> None:
    now = datetime(2026, 11, 25, 17, 0, tzinfo=_BERLIN).timestamp()
    p1 = _planet(101, "02:380:12", wf=10, ships={"s3": 10})

    # Hull-limited 24h raids (won >= 98% of cargo_sent): 3 trips * 6.0h RT leaving 2.0M shortfall each (8 s3 slots * 6h = 48h each -> 6 extra s3 total across 3 trips? 24 slots * 6h = 144 hull-hours / 24h = 6 s3!).
    sf_full = [
        {
            "ts": now - 3600.0 * (i + 1),
            "rt_s": 6.0 * 3600.0,
            "ships": {"s3": 10},
            "remaining_stock": {
                "pig_iron": 2_000_000,
                "metal": 2_000_000,
                "kryptonite": 2_000_000,
                "spice": 1_900_000,
            },  # @ 57% -> 4.503M; minus 2.5M cargo = 2.003M -> 9 s3 slots * 6h = 54h!
            "won_total": 2_500_000,
        }
        for i in range(3)
    ]
    res_full = compute_raid_cargo_target(
        GameState(
            timestamp=now,
            universe_id=1,
            user_id=1,
            nickname="Cmdr",
            planets=(p1,),
            researches={"r4": 8, "r5": 8, "r6": 8},
            specs={"fleeter": 2},
            raid_stats={"raid_shortfalls": sf_full},
        ),
        _cfg(),
        now_ts=now,
    )
    # Total hull-hours = 3 * 9 * 6h = 162h; 162 // 24 = 6 full s3s (+18h partial still pays back <= 12h -> 7th!).
    assert res_full.s3_owned == 10
    assert res_full.want > res_full.cargo_have
    assert res_full.payback_hours is not None and res_full.payback_hours <= 12.0
    assert res_full.block >= 6

    # Non-hull-limited rows (won_total < 0.98 * cargo_sent) MUST NOT trigger s3 building even with large stock!
    sf_partial = [
        {
            "ts": now - 3600.0,
            "rt_s": 6.0 * 3600.0,
            "ships": {"s3": 10},
            "remaining_stock": {"pig_iron": 10_000_000, "metal": 10_000_000, "kryptonite": 10_000_000, "spice": 0},
            "won_total": 1_200_000,
        }
    ]
    res_no_limit = compute_raid_cargo_target(
        GameState(
            timestamp=now,
            universe_id=1,
            user_id=1,
            nickname="Cmdr",
            planets=(p1,),
            researches={"r4": 8, "r5": 8, "r6": 8},
            raid_stats={
                "raid_shortfalls": sf_partial,
                "battle_reports": [{"ts": now - 3600.0, "won": True, "loot": {"metal": 1_200_000}}],
            },
        ),
        _cfg(),
        now_ts=now,
    )
    assert res_no_limit.want == 0
    assert res_no_limit.order_qty == 0 and res_no_limit.action is None


def test_parallel_idle_colony_yards_emit_small_orders_skipping_busy_hub_and_raid_planets() -> None:
    now = datetime(2026, 11, 25, 17, 0, tzinfo=_BERLIN).timestamp()
    hub = _planet(101, "02:380:12", wf=13, res=Resources(0, 5_000_000, 5_000_000, 1_000_000))
    col_tt = _planet(102, "02:379:05", wf=8, res=Resources(0, 500_000, 500_000, 0))
    col_ta = _planet(103, "02:380:08", wf=8, res=Resources(0, 500_000, 500_000, 0))
    col_low = _planet(104, "02:380:06", wf=7, res=Resources(0, 500_000, 500_000, 0))
    col_raid = _planet(105, "02:390:01", wf=10, ptype="raid", res=Resources(0, 500_000, 500_000, 0))
    col_busy = _planet(106, "02:381:05", wf=9, res=Resources(0, 500_000, 500_000, 0))

    sf = [
        {
            "ts": now - 1800.0 * (i + 1),
            "rt_s": 5.0 * 3600.0,
            "ships": {"s3": 10},
            "remaining_stock": {"pig_iron": 5_000_000, "metal": 5_000_000, "kryptonite": 5_000_000, "spice": 5_000_000},
            "won_total": 2_500_000,
        }
        for i in range(10)
    ]
    # Hub has a busy starbase order; col_busy has an active shipyard order -> neither gets s3.
    # Both idle wf>=8 colonies (#TT and #TA) emit <= 10 s3 each in parallel!
    orders = {
        101: [{"ts": now - 120.0, "ship_id": 16, "quantity": 1}],
        106: [{"ts": now - 120.0, "ship_id": 11, "quantity": 2}],
    }
    st = GameState(
        timestamp=now,
        universe_id=1,
        user_id=1,
        nickname="Cmdr",
        active_planet_id=101,
        planets=(hub, col_tt, col_ta, col_low, col_raid, col_busy),
        researches={"r4": 8, "r5": 8, "r6": 8, "r15": 2},
        raid_stats={"raid_shortfalls": sf, "shipyard_orders": orders},
    )
    acts = plan_actions(st, config=_cfg(), now_ts=now)
    s3_orders = [a for a in acts if a.kind == "BUILD_SHIP" and AI_RAID_CARGO_TAG in a.reason]
    assert [(a.planet_id, a.target_level, a.priority) for a in s3_orders] == [
        (102, 10, "P2"),
        (103, 10, "P2"),
    ]


def test_raids_spread_across_all_origins_with_docked_hulls_and_free_slots() -> None:
    now = datetime(2026, 11, 25, 17, 0, tzinfo=_BERLIN).timestamp()
    p_a = _planet(201, "02:380:12", wf=10, fb=2, ships={"s2": 3})  # 3 slots free (2+1), 90k cargo
    p_b = _planet(202, "02:379:05", wf=8, fb=2, ships={"s2": 3})  # 3 slots free, 90k cargo
    t1 = {
        "coords": "02:380:15",
        "owner": "Spacia",
        "planet_name": "Spacia",
        "is_spacia": True,
        "status_color": "inactive",
        "is_inactive": True,
        "resources": {"pig_iron": 60_000, "metal": 60_000, "kryptonite": 60_000, "spice": 0},
        "ships": {},
        "defense": {},
        "last_spied_ts": now - 300.0,
    }
    t2 = {**t1, "coords": "02:379:06"}
    st = GameState(
        timestamp=now,
        universe_id=1,
        user_id=1,
        nickname="Cmdr",
        active_planet_id=201,
        planets=(p_a, p_b),
        researches={"r4": 8, "r5": 8, "r6": 8},
        raid_targets=(t1, t2),
    )
    acts = plan_fleet_and_attack_actions(st, config=_cfg(allow_shipyard=False), now_ts=now)
    ready_atts = [a for a in acts if a.kind == "ATTACK" and a.executable_now]
    assert {a.planet_id for a in ready_atts} == {201, 202}
