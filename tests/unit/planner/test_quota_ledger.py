"""Unit tests for Commit 1 (`quota-ledger`): ledger-backed shipyard target & empire helper quotas."""

from __future__ import annotations

from dataclasses import replace

from backend.core.alien_status import normalize_alien_status
from backend.core.config import StrategyConfig
from backend.core.model import (
    EnergyBalance,
    GameState,
    PlanetState,
    QueueJob,
    Resources,
    UnitOffer,
)
from backend.planner.alien_wave_rules import compute_alien_warship_target
from backend.planner.heuristics import (
    compute_infra_transport_targets,
    plan_actions,
    plan_fleet_and_attack_actions,
    plan_planet_shipyard_targets,
    ship_offer_map,
)


def _ship_offers() -> tuple[UnitOffer, ...]:
    return (
        UnitOffer("ship", 1, "Small transport", 0, Resources(0, 3_000, 3_000, 0), True, "ship[1]"),
        UnitOffer("ship", 2, "Large transport", 0, Resources(0, 8_000, 6_000, 0), True, "ship[2]"),
        UnitOffer("ship", 4, "Small fighter", 0, Resources(1_500, 3_000, 500, 0), True, "ship[4]"),
        UnitOffer("ship", 5, "Warship", 0, Resources(0, 8_000, 4_000, 300), True, "ship[5]"),
        UnitOffer("ship", 8, "Colony ship", 0, Resources(10_000, 20_000, 15_000, 8_000), True, "ship[8]"),
        UnitOffer("ship", 10, "Spy probe", 0, Resources(0, 0, 1_000, 0), True, "ship[10]"),
    )


def _colony(
    pid: int,
    coords: str,
    *,
    b9: int = 8,
    ships: dict[str, int] | None = None,
    res: Resources | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"P{pid}",
        coords=coords,
        planet_type="normal",
        temperature=20,
        fields_used=40,
        fields_max=310,
        resources=res or Resources(500_000, 500_000, 500_000, 500_000),
        storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        energy=EnergyBalance(5000, 1000),
        buildings={"b1": 15, "b2": 15, "b3": 15, "b4": 15, "b5": 18, "b7": 6, "b8": 6, "b9": b9, "b10": 6},
        ships=dict(ships or {}),
        ship_offers=_ship_offers(),
    )


def _order(ts: float, pid: int, coords: str, ship_id: int, qty: int) -> dict[str, object]:
    return {"ts": ts, "planet_id": pid, "planet_coords": coords, "ship_id": ship_id, "quantity": qty}


def _empire_state(
    *planets: PlanetState,
    now_ts: float = 1_700_000_100.0,
    shipyard_orders: dict[str, list[dict[str, object]]] | None = None,
    queues: tuple[QueueJob, ...] = (),
    raid_targets: tuple[dict[str, object], ...] = (),
) -> GameState:
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="tester",
        timestamp=now_ts,
        planets=tuple(planets),
        active_planet_id=planets[0].planet_id,
        researches={"r1": 10, "r2": 10, "r3": 6, "r4": 8, "r5": 8, "r6": 6, "r7": 8, "r8": 8, "r9": 4},
        active_queues=queues,
        raid_targets=raid_targets,
        speedup_factor=20.0,
        raid_stats={"shipyard_orders": shipyard_orders or {}},
    )


def test_colony_ship_quota_is_empire_wide_across_ledger_docked_and_in_flight() -> None:
    """Colony ship quota counts docked + ledger anywhere (+ in flight when adaptive); none on other colonies."""
    now_ts = 1_700_000_100.0
    hub = _colony(101, "02:380:12", b9=13)
    c1 = _colony(102, "02:381:05", b9=6)
    c2 = _colony(103, "02:381:08", b9=5)

    st_ledger = _empire_state(
        hub,
        c1,
        c2,
        now_ts=now_ts,
        shipyard_orders={"101": [_order(now_ts - 60.0, 101, "02:380:12", 8, 1)]},
    )
    cfg = StrategyConfig(
        planner_mode="priority",
        allow_shipyard=True,
        allow_multi_planet=True,
        allow_colonize=False,
        shipyard_targets={"colony-ship": 1},
    )
    for mode_acts in (
        plan_fleet_and_attack_actions(st_ledger, config=cfg, now_ts=now_ts),
        plan_actions(st_ledger, config=cfg, now_ts=now_ts),
    ):
        s8_acts = [a for a in mode_acts if a.kind == "BUILD_SHIP" and a.target_id == 8]
        assert s8_acts == []

    # Higher quota of 2 shows 1/2 (not 0/2) on another shipyard colony.
    cfg_two = replace(cfg, shipyard_targets={"colony-ship": 2})
    c1_acts = plan_planet_shipyard_targets(st_ledger, c1, ship_offer_map(c1), cfg_two, now_ts=now_ts)
    assert len(c1_acts) == 1
    assert "(1/2 Colony ship)" in c1_acts[0].reason

    # Docked s8 on hub covers c1/c2 as well.
    st_docked = _empire_state(_colony(101, "02:380:12", b9=13, ships={"s8": 1}), c1, c2, now_ts=now_ts)
    assert [a for a in plan_fleet_and_attack_actions(st_docked, config=cfg, now_ts=now_ts) if a.target_id == 8] == []

    # In-flight s8 covers other planets only when ai_adaptive_execution=True (preserving legacy gate).
    col_flight = QueueJob(
        "fleet",
        "Colonize -> 02:390:01",
        remaining_seconds=600.0,
        origin_coords="02:380:12",
        detail="Outbound · 1 Colony ship",
    )
    st_flight = _empire_state(hub, c1, now_ts=now_ts, queues=(col_flight,))
    assert [
        a
        for a in plan_fleet_and_attack_actions(
            st_flight, config=replace(cfg, ai_adaptive_execution=True), now_ts=now_ts
        )
        if a.target_id == 8
    ] == []
    assert [a for a in plan_fleet_and_attack_actions(st_flight, config=cfg, now_ts=now_ts) if a.target_id == 8]


def test_empire_wide_quotas_prevent_duplicate_orders_across_yards() -> None:
    """Spy probe & Small fighter are empire-wide: A's ledger covers empire quota so B stops too."""
    now_ts = 1_700_000_100.0
    pa = _colony(101, "02:380:12", b9=8, ships={"s10": 4})
    pb = _colony(102, "02:381:05", b9=8)
    st = _empire_state(
        pa,
        pb,
        now_ts=now_ts,
        shipyard_orders={
            "101": [
                _order(now_ts - 5.0, 101, "02:380:12", 4, 12),  # 12/12 Small fighters queued on A
                _order(now_ts - 2.0, 101, "02:380:12", 10, 6),  # 4 docked + 6 queued = 10/10 Spy probes on A
            ]
        },
    )
    cfg = StrategyConfig(
        allow_shipyard=True,
        allow_multi_planet=True,
        allow_colonize=False,
        shipyard_targets={"spy-probe": 10, "small-fighter": 12},
    )
    acts = plan_fleet_and_attack_actions(st, config=cfg, now_ts=now_ts)
    by_pid = {(a.planet_id, a.target_id): a for a in acts if a.kind == "BUILD_SHIP"}
    assert (101, 10) not in by_pid
    assert (101, 4) not in by_pid
    assert (102, 10) not in by_pid
    assert (102, 4) not in by_pid

    # Partial block in A's ledger updates the n/m numerator instead of staying at 0/12.
    st_partial = _empire_state(
        _colony(101, "02:380:12", b9=13),
        now_ts=now_ts,
        shipyard_orders={"101": [_order(now_ts - 2.0, 101, "02:380:12", 4, 5)]},
    )
    p_acts = plan_planet_shipyard_targets(
        st_partial, st_partial.planets[0], ship_offer_map(st_partial.planets[0]), cfg, now_ts=now_ts
    )
    s4_a = next(a for a in p_acts if a.target_id == 4)
    assert "(5/12 Small fighter)" in s4_a.reason

    # Multi-yard cycle emits at most ONE quota order per hull across yards when deficit remains.
    st_open = _empire_state(pa, pb, now_ts=now_ts)
    open_acts = plan_fleet_and_attack_actions(st_open, config=cfg, now_ts=now_ts)
    assert len([a for a in open_acts if a.kind == "BUILD_SHIP" and a.target_id == 4]) == 1
    assert len([a for a in open_acts if a.kind == "BUILD_SHIP" and a.target_id == 10]) == 1


def test_empire_wide_helpers_account_for_shipyard_ledger() -> None:
    """Empire-wide infra cargo, P1 colonization/probe helpers, and alien warships count the 72h ledger."""
    now_ts = 1_700_000_100.0
    hub = _colony(101, "02:380:12", b9=13)
    c1 = _colony(102, "02:381:05", b9=8)
    demand = {"cargo_per_hour_24h": 300_000.0, "round_trips_per_hour": 2.5, "realized_utilization": 0.5}
    # Target cargo = ceil(300_000 / 2.5 / 0.5) = 240_000 -> 8x s2.
    cfg_ai = StrategyConfig(
        planner_mode="ai_planner",
        ai_adaptive_execution=True,
        allow_shipyard=True,
        allow_multi_planet=True,
        max_planets=2,
        shipyard_targets={},
    )

    # 5x s2 (150k) in ledger leaves only 3x s2 missing (no double subtraction with infra_cargo_ordered_last_hour=150k).
    st_part = _empire_state(
        hub,
        c1,
        now_ts=now_ts,
        shipyard_orders={"101": [_order(now_ts - 2.0, 101, "02:380:12", 2, 5)]},
    )
    t_part = compute_infra_transport_targets(st_part, cfg_ai, demand, now_ts=now_ts)
    assert t_part == {101: {"large-transport": 7}, 102: {"large-transport": 1}}
    t_same = compute_infra_transport_targets(
        st_part, cfg_ai, {**demand, "infra_cargo_ordered_last_hour": 150_000}, now_ts=now_ts
    )
    assert t_same == t_part
    # Only the remaining 2 hulls on hub (7 - 5 = 2) are requested, not 7 again.
    hub_s2 = plan_planet_shipyard_targets(
        st_part, hub, ship_offer_map(hub), cfg_ai, infra_transport_targets=t_part, now_ts=now_ts
    )
    assert len(hub_s2) == 1 and hub_s2[0].target_id == 2 and hub_s2[0].target_level == 2

    # 8x s2 already in ledger covers all 240k cargo -> no infra order needed.
    st_full = _empire_state(
        hub,
        c1,
        now_ts=now_ts,
        shipyard_orders={"101": [_order(now_ts - 2.0, 101, "02:380:12", 2, 8)]},
    )
    assert compute_infra_transport_targets(st_full, cfg_ai, demand, now_ts=now_ts) == {}

    # P1 colony-ship and designated-probe helpers skip duplicate orders when hulls are queued in the 72h ledger.
    col_cfg = StrategyConfig(
        allow_shipyard=True,
        allow_multi_planet=True,
        allow_colonize=True,
        allow_galaxy_scan=True,
        max_planets=3,
        spy_dispatch_planet_id=101,
        shipyard_targets={},
    )
    st_col = _empire_state(
        hub,
        c1,
        now_ts=now_ts,
        shipyard_orders={
            "101": [
                _order(now_ts - 60.0, 101, "02:380:12", 8, 1),
                _order(now_ts - 50.0, 101, "02:380:12", 10, 1),
            ]
        },
        raid_targets=({"coords": "02:382:05", "status_color": "free", "fields_max": 320, "last_scanned_ts": now_ts},),
    )
    helper_acts = plan_fleet_and_attack_actions(st_col, config=col_cfg, now_ts=now_ts)
    assert not any(a.kind == "BUILD_SHIP" and a.target_id in (8, 10) for a in helper_acts)

    # Alien Warships (s5): queued s5 or busy hub factory in ledger stops duplicate P2 Warship orders.
    alien_ok = normalize_alien_status(
        {
            "wave_active": True,
            "fleet_assembled": True,
            "time_left_seconds": 200_000,
            "remaining_ships": {"1": 100},
            "holes": [
                {
                    "hole_id": 1,
                    "galaxy": 2,
                    "system": 381,
                    "level_class": 0,
                    "required_ships": {"5": 50},
                    "required_power": 1000,
                    "reward_emblems": 500,
                }
            ],
            "class_verdicts": {"0": {"status": "ok", "ts": now_ts}},
        },
        now_ts=now_ts,
    )
    st_s5_q = _empire_state(
        _colony(101, "02:380:12", b9=13),
        _colony(102, "02:381:05", b9=8),
        now_ts=now_ts,
        shipyard_orders={"102": [_order(now_ts - 5.0, 102, "02:381:05", 5, 45)]},  # leaves missing=5 < 10
    )
    res_s5 = compute_alien_warship_target(st_s5_q, StrategyConfig(), alien_status=alien_ok, now_ts=now_ts)
    assert res_s5.owned_s5 == 45 and res_s5.order_qty == 0 and res_s5.action is None

    st_hub_busy = _empire_state(
        _colony(101, "02:380:12", b9=13),
        now_ts=now_ts,
        shipyard_orders={"101": [_order(now_ts - 30.0, 101, "02:380:12", 16, 2)]},  # busy for hours
    )
    res_busy = compute_alien_warship_target(st_hub_busy, StrategyConfig(), alien_status=alien_ok, now_ts=now_ts)
    assert res_busy.factory_busy is True and res_busy.action is None
