"""Unit tests for the Merchant Assistant planner rule (`backend.planner.merchant`)."""

from __future__ import annotations

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.parsing.trade import DEFAULT_TRADE_RATES, decode_merchant_target_id, expected_trade_receive
from backend.planner.heuristics import plan_actions
from backend.planner.merchant import (
    MERCHANT_MAX_TRADES_PER_CYCLE,
    compute_merchant_bulk_metal_pig,
    plan_merchant_actions,
)


def _planet(
    pid: int,
    coords: str,
    *,
    pig_iron: int = 0,
    metal: int = 0,
    kryptonite: int = 0,
    spice: int = 0,
    storage: Resources | None = None,
    buildings: dict[str, int] | None = None,
    energy: EnergyBalance | None = None,
    ships: dict[str, int] | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"P{pid}",
        coords=coords,
        planet_type="normal",
        temperature=20,
        fields_used=50,
        fields_max=300,
        resources=Resources(pig_iron=pig_iron, metal=metal, kryptonite=kryptonite, spice=spice),
        storage=storage or Resources(),
        energy=energy or EnergyBalance(produced=5000, used=1000),
        buildings=dict(buildings or {}),
        ships=dict(ships or {}),
    )


def _state(*planets: PlanetState, speedup: float = 1.0) -> GameState:
    return GameState(
        universe_id=1,
        user_id=1,
        nickname="tester",
        timestamp=1_700_000_000.0,
        speedup_factor=speedup,
        active_planet_id=planets[0].planet_id if planets else 0,
        planets=tuple(planets),
    )


def _active_status(
    *,
    first_seen_ts: float = 1_700_000_000.0,
    cooldown_until_ts: float | None = None,
    active: bool = True,
) -> dict[str, object]:
    return {
        "active": active,
        "first_seen_ts": first_seen_ts,
        "last_seen_ts": first_seen_ts,
        "last_error": "",
        "cooldown_until_ts": cooldown_until_ts,
        "rates": dict(DEFAULT_TRADE_RATES),
    }


def test_merchant_rule_is_off_by_default_and_respects_status_and_cooldown() -> None:
    default_cfg = StrategyConfig()
    assert default_cfg.merchant_auto is False
    st = _state(_planet(101, "02:381:04", pig_iron=20_000_000))
    now = 1_700_000_500.0

    # Default config -> zero merchant actions
    assert plan_merchant_actions(st, default_cfg, merchant_status=_active_status(), now_ts=now) == []

    on_cfg = StrategyConfig(merchant_auto=True)
    # Inactive merchant_status -> zero actions
    assert plan_merchant_actions(st, on_cfg, merchant_status=_active_status(active=False), now_ts=now) == []

    # Active 30-min failure cooldown -> zero actions
    cd_status = _active_status(cooldown_until_ts=now + 900.0)
    assert plan_merchant_actions(st, on_cfg, merchant_status=cd_status, now_ts=now) == []

    # Cooldown expired -> emits bulk actions
    expired_status = _active_status(cooldown_until_ts=now - 1.0)
    assert len(plan_merchant_actions(st, on_cfg, merchant_status=expired_status, now_ts=now)) >= 1


def test_unblock_formula_plus_one_margin_and_spare_pig_cap() -> None:
    # Planet has 5,000,000 Pig iron; P1 Fusion plant 26 needs 1,000,000 Pig iron and is missing 1,500,000 Metal.
    # Spare Pig iron = 4,000,000. Needed Pig iron = ceil(1,500,000 * 6 / 2.5) + 1 = 3,600,001.
    p = _planet(101, "02:381:04", pig_iron=5_000_000, metal=100_000)
    st = _state(p)
    p1_build = PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=101,
        planet_coords="02:381:04",
        target_id=5,
        target_name="Fusion plant",
        target_level=26,
        cost=Resources(pig_iron=1_000_000, metal=1_600_000),
        missing=Resources(metal=1_500_000),
        reason="Fusion plant 26",
        executable_now=False,
    )
    cfg = StrategyConfig(merchant_auto=True, merchant_min_trade=10_000_000)
    acts = plan_merchant_actions(
        st, cfg, existing_plan=[p1_build], merchant_status=_active_status(), now_ts=1_700_000_500.0
    )
    assert len(acts) == 1
    act = acts[0]
    assert act.priority == "P1"
    assert act.kind == "MERCHANT_TRADE"
    assert decode_merchant_target_id(act.target_id) == (1, 2)
    assert act.target_level == 3_600_001
    assert expected_trade_receive(act.target_level, 1, 2, DEFAULT_TRADE_RATES) >= 1_500_000
    assert "3,600,001 Pig iron -> 1,500,000 Metal" in act.reason
    assert "[02:381:04]" in act.reason
    assert "Fusion plant 26" in act.reason

    # Cap by spare Pig iron when spare < needed: 2,000,000 total - 1,000,000 P1 need = 1,000,000 spare.
    p_tight = _planet(101, "02:381:04", pig_iron=2_000_000, metal=100_000)
    acts_tight = plan_merchant_actions(
        _state(p_tight), cfg, existing_plan=[p1_build], merchant_status=_active_status(), now_ts=1_700_000_500.0
    )
    assert len(acts_tight) == 1
    assert acts_tight[0].target_level == 1_000_000


def test_bulk_split_formula_matches_spec_numbers() -> None:
    # M0 = 33.3M, K0 = 26.7M, P = 84M -> x* = 59.7857M (~59.8M) to Metal!
    x_star = compute_merchant_bulk_metal_pig(33_300_000.0, 26_700_000.0, 84_000_000.0, DEFAULT_TRADE_RATES)
    assert abs(x_star - 59_785_714.2857) < 10.0

    # Clamps cleanly to [0, P]
    assert compute_merchant_bulk_metal_pig(0.0, 1_000_000_000.0, 10_000_000.0, DEFAULT_TRADE_RATES) == 10_000_000.0
    assert compute_merchant_bulk_metal_pig(1_000_000_000.0, 0.0, 10_000_000.0, DEFAULT_TRADE_RATES) == 0.0

    # End-to-end across two planets summing to P = 84M convertible Pig iron (after 500k floor each)
    p1 = _planet(101, "02:381:04", pig_iron=50_500_000, metal=20_000_000, kryptonite=16_700_000)
    p2 = _planet(102, "02:381:05", pig_iron=34_500_000, metal=13_300_000, kryptonite=10_000_000)
    cfg = StrategyConfig(merchant_auto=True, merchant_pig_floor=500_000, merchant_min_trade=3_000_000)
    acts = plan_merchant_actions(_state(p1, p2), cfg, merchant_status=_active_status(), now_ts=1_700_000_500.0)
    to_metal = sum(int(a.target_level or 0) for a in acts if decode_merchant_target_id(a.target_id) == (1, 2))
    to_krypt = sum(int(a.target_level or 0) for a in acts if decode_merchant_target_id(a.target_id) == (1, 3))
    assert to_metal + to_krypt == 84_000_000
    assert abs(to_metal - 59_785_714) <= 5
    # Same share applied on both planets
    p1_met = next(int(a.target_level or 0) for a in acts if a.planet_id == 101 and a.target_id == 12)
    p2_met = next(int(a.target_level or 0) for a in acts if a.planet_id == 102 and a.target_id == 12)
    assert abs((p1_met / 50_000_000) - (p2_met / 34_000_000)) < 1e-4


def test_storage_cap_95_percent_clamps_received_amount() -> None:
    # Metal storage = 10,000,000 -> 95% cap = 9,500,000. Current Metal = 9,000,000 -> max receive = 500,000.
    # Max Pig iron for 500,000 Metal = 1,200,000.
    p = _planet(
        101,
        "02:381:04",
        pig_iron=20_500_000,
        metal=9_000_000,
        kryptonite=9_400_000,
        storage=Resources(pig_iron=100_000_000, metal=10_000_000, kryptonite=10_000_000, spice=10_000_000),
    )
    cfg = StrategyConfig(merchant_auto=True, merchant_pig_floor=500_000, merchant_min_trade=3_000_000)
    acts = plan_merchant_actions(_state(p), cfg, merchant_status=_active_status(), now_ts=1_700_000_500.0)
    for act in acts:
        pair = decode_merchant_target_id(act.target_id)
        assert pair is not None
        recv = expected_trade_receive(int(act.target_level or 0), pair[0], pair[1], DEFAULT_TRADE_RATES)
        if pair[1] == 2:
            assert 9_000_000 + recv <= 9_500_000
        elif pair[1] == 3:
            assert 9_400_000 + recv <= 9_500_000


def test_final_sweep_drops_min_trade_to_100k_after_23h() -> None:
    first_seen = 1_700_000_000.0
    # Spare Pig iron = 750,000 - 500,000 floor = 250,000 (below 3,000,000 default, above 100,000 final sweep)
    p = _planet(101, "02:381:04", pig_iron=750_000, metal=100_000, kryptonite=100_000)
    cfg = StrategyConfig(merchant_auto=True, merchant_pig_floor=500_000, merchant_min_trade=3_000_000)

    before_sweep = plan_merchant_actions(
        _state(p), cfg, merchant_status=_active_status(first_seen_ts=first_seen), now_ts=first_seen + 22 * 3600
    )
    assert before_sweep == []

    in_sweep = plan_merchant_actions(
        _state(p), cfg, merchant_status=_active_status(first_seen_ts=first_seen), now_ts=first_seen + 23 * 3600
    )
    assert len(in_sweep) >= 1
    assert all("final sweep" in a.reason for a in in_sweep)


def test_cycle_cap_at_six_merchant_trades() -> None:
    # 6 planets with large spare Pig iron -> each would emit 2 bulk legs (12 total), must cap at 6.
    planets = [
        _planet(100 + i, f"02:381:{i:02d}", pig_iron=15_000_000, metal=1_000_000, kryptonite=1_000_000)
        for i in range(1, 7)
    ]
    cfg = StrategyConfig(merchant_auto=True, merchant_pig_floor=500_000, merchant_min_trade=3_000_000)
    acts = plan_merchant_actions(_state(*planets), cfg, merchant_status=_active_status(), now_ts=1_700_000_500.0)
    assert len(acts) == MERCHANT_MAX_TRADES_PER_CYCLE == 6


def test_p1_merchant_unblock_ranks_before_p1_transport_in_priority_plan() -> None:
    # Planet 101 has negative energy so Fusion plant 20 is P1 and missing Kryptonite (88,030);
    # planet 102 has Kryptonite + transmitters so P1 TRANSPORT is also emitted, and P1 MERCHANT_TRADE ranks first.
    p1_neg = _planet(
        101,
        "02:381:04",
        pig_iron=8_000_000,
        metal=500_000,
        kryptonite=0,
        spice=500_000,
        storage=Resources(pig_iron=50_000_000, metal=50_000_000, kryptonite=50_000_000, spice=50_000_000),
        energy=EnergyBalance(produced=500, used=2000),
        buildings={"b1": 15, "b2": 10, "b3": 10, "b4": 8, "b5": 19},
    )
    p2_ships = _planet(
        102,
        "02:381:05",
        pig_iron=500_000,
        metal=500_000,
        kryptonite=5_000_000,
        spice=500_000,
        storage=Resources(pig_iron=50_000_000, metal=50_000_000, kryptonite=50_000_000, spice=50_000_000),
        buildings={"b1": 10, "b2": 10, "b3": 10, "b4": 8, "b5": 15, "b10": 5},
        ships={"s3": 200},
    )
    cfg = StrategyConfig(merchant_auto=True, allow_transport=True, allow_multi_planet=True)
    plan = plan_actions(_state(p1_neg, p2_ships), config=cfg, merchant_status=_active_status(), now_ts=1_700_000_500.0)
    p1_merch = [i for i, a in enumerate(plan) if a.priority == "P1" and a.kind == "MERCHANT_TRADE"]
    p1_trans = [i for i, a in enumerate(plan) if a.priority == "P1" and a.kind == "TRANSPORT"]
    assert p1_merch, f"Expected P1 MERCHANT_TRADE in plan: {[(a.priority, a.kind, a.target_name) for a in plan]}"
    assert p1_trans, f"Expected P1 TRANSPORT in plan: {[(a.priority, a.kind, a.target_name) for a in plan]}"
    assert p1_merch[0] < p1_trans[0]


def test_commander_payload_translates_merchant_trade() -> None:
    from backend.runtime.commander.payloads import action_to_command_payload

    act = PlannedAction(
        priority="P1",
        kind="MERCHANT_TRADE",
        planet_id=101,
        planet_coords="02:381:04",
        target_id=12,
        target_name="Pig iron -> Metal",
        target_level=3_600_000,
        reason="Merchant: 3,600,000 Pig iron -> 1,500,000 Metal",
        executable_now=True,
    )
    payload = action_to_command_payload(act, dry_run=False)
    assert payload == {
        "command": "merchant_trade",
        "planet_id": 101,
        "from": 1,
        "to": 2,
        "amount": 3_600_000,
        "dry_run": False,
    }
