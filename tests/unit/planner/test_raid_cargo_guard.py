"""Landing 3 (d) tests: guard raid-cargo Transmitter (`s3`) orders when idle hulls exist or Hub slots saturate."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, QueueJob, Resources
from backend.planner.heuristics import compute_raid_cargo_target

_BERLIN = ZoneInfo("Europe/Berlin")
NOW = datetime(2026, 11, 29, 1, 0, tzinfo=_BERLIN).timestamp()


def _planet(
    pid: int,
    coords: str,
    *,
    b16: int = 0,
    b10: int = 12,
    wf: int = 12,
    ships: dict[str, int] | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"P-{pid}",
        coords=coords,
        planet_type="normal",
        temperature=20,
        fields_used=60,
        fields_max=300,
        energy=EnergyBalance(5_000, 4_000),
        buildings={"b1": 15, "b2": 15, "b3": 15, "b4": 10, "b8": 5, "b9": wf, "b10": b10, "b16": b16},
        resources=Resources(0, 8_000_000, 6_000_000, 2_000_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        ships=dict(ships or {}),
    )


def _cfg() -> StrategyConfig:
    return StrategyConfig(
        planner_mode="priority",
        raid_cargo_auto=True,
        allow_shipyard=True,
        allow_multi_planet=True,
        allow_raids=True,
        colony_escape_reserved_slots=1,
        colony_escape_reserve_max_per_planet=25,
    )


def _shortfalls(count: int = 10) -> list[dict[str, object]]:
    return [
        {
            "ts": NOW - 1800.0 * (i + 1),
            "rt_s": 5.0 * 3600.0,
            "ships": {"s3": 10},
            "remaining_stock": {"pig_iron": 5_000_000, "metal": 5_000_000, "kryptonite": 5_000_000, "spice": 5_000_000},
            "won_total": 2_500_000,
        }
        for i in range(count)
    ]


def _target(coords: str, res_each: int = 1_000_000) -> dict[str, object]:
    return {
        "coords": coords,
        "owner": "Spacia",
        "planet_name": f"Spacia-{coords}",
        "is_spacia": True,
        "status_color": "yellow",
        "is_inactive": True,
        "last_spied_ts": NOW - 120.0,
        "resources": {"pig_iron": res_each, "metal": res_each, "kryptonite": res_each, "spice": res_each},
        "ships": {},
        "defense": {},
    }


def test_blocks_order_when_idle_docked_s3_exceeds_order_even_on_colonies() -> None:
    # Live 00:08-01:26 UTC pattern: Hub has 363 idle docked s3 while colonies hold 25 reserve s3 each.
    hub = _planet(101, "02:380:12", b16=1, b10=13, wf=13, ships={"s16": 90, "s3": 363})
    col = _planet(102, "02:379:05", b16=0, b10=11, wf=9, ships={"s3": 25})
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=NOW,
        active_planet_id=101,
        planets=(hub, col),
        researches={"r4": 8, "r5": 8, "r6": 8, "r15": 2},
        raid_targets=(_target("02:381:09", res_each=2_000_000),),
        raid_stats={"raid_shortfalls": _shortfalls(12)},
    )
    plan = compute_raid_cargo_target(st, _cfg(), now_ts=NOW)
    assert plan.want > plan.cargo_have
    assert plan.order_qty == 0 and plan.action is None and plan.actions == ()


def test_blocks_hub_order_when_hub_slots_saturated_but_allows_uncongested_colony() -> None:
    # Hub holds 0 spare s3 and 12/14 slots active (b10=13 -> 13 usable - 12 = 1 free <= 2); colony has 0 s3 and free slots.
    hub = _planet(101, "02:380:12", b16=1, b10=13, wf=13, ships={"s16": 2, "s3": 0})
    col = _planet(102, "02:379:05", b16=0, b10=11, wf=9, ships={"s3": 0})
    busy_hub = tuple(
        QueueJob(
            category="fleet",
            name=f"Flight {i}",
            remaining_text="1h",
            remaining_seconds=3600.0,
            queue_slot=i + 1,
            origin_coords="02:380:12",
        )
        for i in range(12)
    )
    st_both = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=NOW,
        active_planet_id=101,
        planets=(hub, col),
        researches={"r4": 8, "r5": 8, "r6": 8, "r15": 2},
        active_queues=busy_hub,
        raid_stats={"raid_shortfalls": _shortfalls(12)},
    )
    # Hub-only saturated -> zero orders emitted.
    st_hub_only = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=NOW,
        active_planet_id=101,
        planets=(hub,),
        researches={"r4": 8, "r5": 8, "r6": 8, "r15": 2},
        active_queues=busy_hub,
        raid_stats={"raid_shortfalls": _shortfalls(12)},
    )
    assert compute_raid_cargo_target(st_hub_only, _cfg(), now_ts=NOW).order_qty == 0

    # With idle uncongested colony col, colony receives the order while saturated Hub gets none.
    plan_both = compute_raid_cargo_target(st_both, _cfg(), now_ts=NOW)
    assert plan_both.order_qty > 0
    assert all(a.planet_id == 102 for a in plan_both.actions)


def test_blocks_small_idle_s3_when_exceeding_order_and_covering_lootable() -> None:
    # 8 spare docked s3 (2.4M cargo >= ~2.0M lootable) exceeds batch_qty=6 shortfall -> blocked.
    hub = _planet(101, "02:380:12", b16=0, b10=8, wf=10, ships={"s3": 8})
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=NOW,
        active_planet_id=101,
        planets=(hub,),
        researches={"r4": 8, "r5": 8, "r6": 8, "r15": 2},
        raid_targets=(_target("02:381:09", res_each=800_000),),
        raid_stats={
            "raid_shortfalls": [
                {
                    "ts": NOW - 3600.0,
                    "rt_hours": 2.0,
                    "cargo_sent": 300_000,
                    "won_total": 300_000,
                    "lootable_share": 1_800_000,
                }
            ]
        },
    )
    assert compute_raid_cargo_target(st, _cfg(), now_ts=NOW).order_qty == 0
