"""Unit tests for merchant-6: hub starbase recipe balance and multi-resource P1 unblock."""

from __future__ import annotations

import pytest

from backend.core.config import StrategyConfig
from backend.core.merchant_status import (
    MERCHANT_DURATION_SECONDS,
    MERCHANT_SWEEP_BEFORE_END_SECONDS,
    normalize_merchant_status,
)
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, QueueJob, Resources
from backend.core.settings import SETTING_SPEC_BY_KEY, SettingsValidationError, validate_config_patch
from backend.parsing.trade import DEFAULT_TRADE_RATES, decode_merchant_target_id, expected_trade_receive
from backend.planner.merchant import plan_merchant_actions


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
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"P{pid}",
        coords=coords,
        planet_type="normal",
        temperature=20,
        fields_used=60,
        fields_max=300,
        resources=Resources(pig_iron=pig_iron, metal=metal, kryptonite=kryptonite, spice=spice),
        storage=storage or Resources(),
        energy=EnergyBalance(produced=5000, used=1000),
        buildings=dict(buildings or {}),
    )


def _state(
    *planets: PlanetState,
    active_queues: tuple[QueueJob, ...] = (),
    now_ts: float = 1_700_000_500.0,
) -> GameState:
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="tester",
        timestamp=now_ts,
        speedup_factor=1.0,
        active_planet_id=planets[0].planet_id if planets else 0,
        planets=tuple(planets),
        active_queues=active_queues,
    )


def _active_status(first_seen_ts: float = 1_700_000_000.0) -> dict[str, object]:
    return normalize_merchant_status(
        {
            "active": True,
            "first_seen_ts": first_seen_ts,
            "last_seen_ts": first_seen_ts,
            "last_error": "",
            "cooldown_until_ts": None,
            "rates": dict(DEFAULT_TRADE_RATES),
        },
        now_ts=first_seen_ts + 60.0,
    )


def test_hub_recipe_balance_matches_live_numbers_and_sweep_promotion() -> None:
    # Live hub numbers (#366): Metal 32.3M, Kryptonite 12.26M, Spice 20.86M, reserve 2M ->
    # payable rises from 6.13 to ~15.15 via Spice -> Kryptonite (largest deficit first) and Spice -> Metal.
    claim_ts = 1_700_000_000.0
    ms = _active_status(claim_ts)
    sweep_from = claim_ts + MERCHANT_DURATION_SECONDS - MERCHANT_SWEEP_BEFORE_END_SECONDS
    hub = _planet(
        101,
        "02:381:04",
        pig_iron=0,
        metal=32_300_000,
        kryptonite=12_260_000,
        spice=20_860_000,
        buildings={"b8": 12, "b9": 12},
    )
    cfg = StrategyConfig(merchant_auto=True, merchant_recipe_balance=True, merchant_spice_reserve=2_000_000)
    acts = plan_merchant_actions(_state(hub), cfg, merchant_status=ms, now_ts=sweep_from - 600.0)
    assert len(acts) == 2
    assert all(a.priority == "P2" for a in acts)
    assert decode_merchant_target_id(acts[0].target_id) == (4, 3)  # Spice -> Kryptonite (largest deficit first)
    assert decode_merchant_target_id(acts[1].target_id) == (4, 2)  # Spice -> Metal

    give_k = int(acts[0].target_level or 0)
    give_m = int(acts[1].target_level or 0)
    recv_k = expected_trade_receive(give_k, 4, 3, DEFAULT_TRADE_RATES)
    recv_m = expected_trade_receive(give_m, 4, 2, DEFAULT_TRADE_RATES)
    post_m = 32_300_000 + recv_m
    post_k = 12_260_000 + recv_k
    post_s = 20_860_000 - give_k - give_m
    assert post_s >= 2_000_000
    payable_after = min(post_m / 3_000_000.0, post_k / 2_000_000.0, (post_s - 2_000_000) / 500_000.0)
    assert payable_after == pytest.approx((18.86 + 12.92 + 12.26 / 3.0) / (2_366_666.6667 / 1_000_000.0), abs=0.05)
    assert all("recipe balance: 6.1 -> 15.2 starbases payable" in a.reason for a in acts)

    # From sweep_from_ts on, recipe-balance trades are promoted to P1 (as merchant-5).
    sweep_acts = plan_merchant_actions(_state(hub), cfg, merchant_status=ms, now_ts=sweep_from)
    assert len(sweep_acts) == 2
    assert all(a.priority == "P1" and "final sweep" in a.reason for a in sweep_acts)


def test_recipe_balance_skips_balanced_stock_and_gain_below_one() -> None:
    ms = _active_status()
    cfg = StrategyConfig(merchant_auto=True, merchant_recipe_balance=True, merchant_spice_reserve=2_000_000)

    # Exactly balanced for 10.0 starbases (30M M, 20M K, 5M convertible Spice + 2M reserve) -> no trade.
    hub_balanced = _planet(
        101,
        "02:381:04",
        pig_iron=0,
        metal=30_000_000,
        kryptonite=20_000_000,
        spice=7_000_000,
        buildings={"b8": 12},
    )
    assert plan_merchant_actions(_state(hub_balanced), cfg, merchant_status=ms, now_ts=1_700_000_500.0) == []

    # Slight Spice surplus (+1.5M -> N* = 10.63, gain = 0.63 < 1.0) -> no trade.
    hub_small_gain = _planet(
        101,
        "02:381:04",
        pig_iron=0,
        metal=30_000_000,
        kryptonite=20_000_000,
        spice=8_500_000,
        buildings={"b8": 12},
    )
    assert plan_merchant_actions(_state(hub_small_gain), cfg, merchant_status=ms, now_ts=1_700_000_500.0) == []

    # Excess Pig iron worth < 1 starbase gain (+3.5M Pig -> +0.25 starbases < 1.0) -> no trade on hub.
    hub_small_pig = _planet(
        101,
        "02:381:04",
        pig_iron=4_000_000,
        metal=30_000_000,
        kryptonite=20_000_000,
        spice=7_000_000,
        buildings={"b8": 12},
    )
    assert plan_merchant_actions(_state(hub_small_pig), cfg, merchant_status=ms, now_ts=1_700_000_500.0) == []


def test_recipe_balance_respects_95_percent_storage_guard() -> None:
    ms = _active_status()
    cfg = StrategyConfig(merchant_auto=True, merchant_recipe_balance=True, merchant_spice_reserve=2_000_000)

    # Metal storage = 40M -> 95% cap = 38M (headroom = 5.7M Metal). K storage = 100M (plenty).
    hub_m_cap = _planet(
        101,
        "02:381:04",
        metal=32_300_000,
        kryptonite=12_260_000,
        spice=20_860_000,
        storage=Resources(pig_iron=100_000_000, metal=40_000_000, kryptonite=100_000_000, spice=100_000_000),
        buildings={"b8": 12},
    )
    acts = plan_merchant_actions(_state(hub_m_cap), cfg, merchant_status=ms, now_ts=1_700_000_500.0)
    assert len(acts) == 2
    m_act = next(a for a in acts if decode_merchant_target_id(a.target_id) == (4, 2))
    recv_m = expected_trade_receive(int(m_act.target_level or 0), 4, 2, DEFAULT_TRADE_RATES)
    assert 32_300_000 + recv_m <= 38_000_000
    assert "6.1 -> 12.7 starbases payable" in m_act.reason

    # Bottleneck K storage = 14M -> 95% cap = 13.3M (max 6.65 starbases -> gain 0.52 < 1.0) -> no trade.
    hub_k_blocked = _planet(
        101,
        "02:381:04",
        metal=32_300_000,
        kryptonite=12_260_000,
        spice=20_860_000,
        storage=Resources(pig_iron=100_000_000, metal=100_000_000, kryptonite=14_000_000, spice=100_000_000),
        buildings={"b8": 12},
    )
    assert plan_merchant_actions(_state(hub_k_blocked), cfg, merchant_status=ms, now_ts=1_700_000_500.0) == []


def test_qualified_starbase_shipyard_balances_while_normal_colony_keeps_pig_bulk_and_pig_is_source_only() -> None:
    ms = _active_status()
    cfg = StrategyConfig(merchant_auto=True, merchant_recipe_balance=True, merchant_spice_reserve=2_000_000)

    # Planet 101: hub with huge Pig iron only (source-only -> converts Pig iron to M/K/S, never buys Pig iron).
    hub_pig = _planet(
        101,
        "02:381:04",
        pig_iron=40_000_000,
        metal=1_000_000,
        kryptonite=1_000_000,
        spice=2_500_000,
        buildings={"b8": 12, "b9": 12},
    )
    # Planet 102: non-hub qualified starbase shipyard (b9 >= 13) with Spice surplus -> recipe balance runs.
    shipyard_col = _planet(
        102,
        "02:381:05",
        metal=32_300_000,
        kryptonite=12_260_000,
        spice=20_860_000,
        buildings={"b8": 0, "b9": 13},
    )
    # Planet 103: normal colony (b8=0, b9=8) -> keeps existing Pig-iron bulk rule.
    normal_col = _planet(
        103,
        "02:381:06",
        pig_iron=15_500_000,
        metal=500_000,
        kryptonite=500_000,
        spice=5_000_000,
        buildings={"b8": 0, "b9": 8},
    )
    acts = plan_merchant_actions(
        _state(hub_pig, shipyard_col, normal_col), cfg, merchant_status=ms, now_ts=1_700_000_500.0
    )
    hub_acts = [a for a in acts if a.planet_id == 101]
    sy_acts = [a for a in acts if a.planet_id == 102]
    col_acts = [a for a in acts if a.planet_id == 103]
    assert hub_acts and all(decode_merchant_target_id(a.target_id) in ((1, 2), (1, 3), (1, 4)) for a in hub_acts)
    assert all((decode_merchant_target_id(a.target_id) or (0, 0))[1] != 1 for a in hub_acts)
    assert sy_acts and all("recipe balance:" in a.reason for a in sy_acts)
    assert col_acts and all(
        "(bulk" in a.reason and (decode_merchant_target_id(a.target_id) or (0, 0))[0] == 1 for a in col_acts
    )


def test_unblock_from_metal_and_spice_with_idle_builder_and_hub_spice_reserve() -> None:
    ms = _active_status()
    cfg = StrategyConfig(merchant_auto=True, merchant_recipe_balance=True, merchant_spice_reserve=2_000_000)

    # 1. Idle builder at 02:381:10 missing 515,520 Pig iron while holding spare Metal -> Metal -> Pig iron.
    p_metal = _planet(110, "02:381:10", pig_iron=0, metal=1_000_000, kryptonite=100_000, spice=10_000)
    wait_pig = PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=110,
        planet_coords="02:381:10",
        target_id=3,
        target_name="Kryptonite mine",
        target_level=24,
        cost=Resources(pig_iron=515_520, metal=100_000),
        missing=Resources(pig_iron=515_520),
        reason="Kryptonite mine 24",
        executable_now=False,
    )
    acts_m = plan_merchant_actions(
        _state(p_metal), cfg, existing_plan=[wait_pig], merchant_status=ms, now_ts=1_700_000_500.0
    )
    assert len(acts_m) == 1
    assert acts_m[0].priority == "P1"
    assert decode_merchant_target_id(acts_m[0].target_id) == (2, 1)  # Metal -> Pig iron
    assert acts_m[0].target_level == 214_801
    assert expected_trade_receive(214_801, 2, 1, DEFAULT_TRADE_RATES) >= 515_520

    # 2. Idle builder at 02:381:05 missing 933,420 Pig iron + 43,257 K while holding spare Spice ->
    # emits BOTH Spice -> Pig iron (155,571) AND Spice -> K (14,420; >= 20k/6 Spice-value threshold).
    p_spice = _planet(105, "02:381:05", pig_iron=0, metal=10_000, kryptonite=0, spice=250_000)
    wait_both = PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=105,
        planet_coords="02:381:05",
        target_id=5,
        target_name="Fusion plant",
        target_level=22,
        cost=Resources(pig_iron=933_420, kryptonite=43_257),
        missing=Resources(pig_iron=933_420, kryptonite=43_257),
        reason="Fusion plant 22",
        executable_now=False,
    )
    acts_s = plan_merchant_actions(
        _state(p_spice), cfg, existing_plan=[wait_both], merchant_status=ms, now_ts=1_700_000_500.0
    )
    assert len(acts_s) == 2
    pairs = {decode_merchant_target_id(a.target_id): int(a.target_level or 0) for a in acts_s}
    assert pairs == {(4, 1): 155_571, (4, 3): 14_420}

    # 3. Hub Spice reserve (2M) is NEVER breached by unblock trades.
    hub_tight_spice = _planet(
        101,
        "02:381:04",
        pig_iron=0,
        metal=0,
        kryptonite=0,
        spice=2_100_000,
        buildings={"b8": 12},
    )
    wait_hub = PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=101,
        planet_coords="02:381:04",
        target_id=9,
        target_name="Weapons factory",
        target_level=13,
        cost=Resources(pig_iron=900_000),
        missing=Resources(pig_iron=900_000),
        reason="Weapons factory 13",
        executable_now=False,
    )
    # Needs 150,001 Spice, but only 100,000 Spice is above the 2,000,000 hub reserve -> no trade.
    assert (
        plan_merchant_actions(
            _state(hub_tight_spice), cfg, existing_plan=[wait_hub], merchant_status=ms, now_ts=1_700_000_500.0
        )
        == []
    )


def test_unblock_skips_when_builder_lab_or_shipyard_busy_over_10_minutes() -> None:
    ms = _active_status()
    now = 1_700_000_500.0
    cfg = StrategyConfig(merchant_auto=True, merchant_recipe_balance=True, merchant_min_trade=50_000_000)
    p = _planet(110, "02:381:10", pig_iron=0, metal=2_000_000, kryptonite=0, spice=0)
    wait_build = PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=110,
        planet_coords="02:381:10",
        target_id=3,
        target_name="Kryptonite mine",
        target_level=24,
        cost=Resources(pig_iron=500_000),
        missing=Resources(pig_iron=500_000),
        reason="Kryptonite mine 24",
        executable_now=False,
    )

    # Builder busy for 3 hours -> NO unblock trade.
    busy_build = QueueJob(
        category="building", name="Pig iron mine L25", origin_coords="02:381:10", remaining_seconds=10_800.0
    )
    assert (
        plan_merchant_actions(
            _state(p, active_queues=(busy_build,), now_ts=now),
            cfg,
            existing_plan=[wait_build],
            merchant_status=ms,
            now_ts=now,
        )
        == []
    )

    # Builder finishing within 10 minutes (9m = 540s) -> unblock trade IS emitted.
    soon_build = QueueJob(
        category="building", name="Pig iron mine L25", origin_coords="02:381:10", remaining_seconds=540.0
    )
    acts_soon = plan_merchant_actions(
        _state(p, active_queues=(soon_build,), now_ts=now),
        cfg,
        existing_plan=[wait_build],
        merchant_status=ms,
        now_ts=now,
    )
    assert len(acts_soon) == 1
    assert decode_merchant_target_id(acts_soon[0].target_id) == (2, 1)

    # Research lab busy for 2 hours -> NO unblock for P1 RESEARCH, while P1 BUILD on idle planet still runs.
    wait_res = PlannedAction(
        priority="P1",
        kind="RESEARCH",
        planet_id=110,
        planet_coords="02:381:10",
        target_id=13,
        target_name="Graviton technology",
        target_level=5,
        cost=Resources(kryptonite=200_000),
        missing=Resources(kryptonite=200_000),
        reason="Graviton 5",
        executable_now=False,
    )
    busy_lab = QueueJob(category="research", name="Warp engine L10", remaining_seconds=7200.0)
    assert (
        plan_merchant_actions(
            _state(p, active_queues=(busy_lab,), now_ts=now),
            cfg,
            existing_plan=[wait_res],
            merchant_status=ms,
            now_ts=now,
        )
        == []
    )

    # Shipyard busy for 2 hours -> NO unblock for P1 BUILD_SHIP.
    wait_ship = PlannedAction(
        priority="P1",
        kind="BUILD_SHIP",
        planet_id=110,
        planet_coords="02:381:10",
        target_id=16,
        target_name="Imperial starbase",
        target_level=1,
        cost=Resources(kryptonite=200_000),
        missing=Resources(kryptonite=200_000),
        reason="Starbase 1",
        executable_now=False,
    )
    busy_ship = QueueJob(
        category="shipyard", name="10x Large transmitter", origin_coords="02:381:10", remaining_seconds=7200.0
    )
    assert (
        plan_merchant_actions(
            _state(p, active_queues=(busy_ship,), now_ts=now),
            cfg,
            existing_plan=[wait_ship],
            merchant_status=ms,
            now_ts=now,
        )
        == []
    )


def test_legacy_switch_merchant_recipe_balance_false_restores_pig_only_behavior() -> None:
    ms = _active_status()
    now = 1_700_000_500.0
    cfg_legacy = StrategyConfig(merchant_auto=True, merchant_recipe_balance=False)

    # Settings defaults, registry presence, and bounds validation.
    default_cfg = StrategyConfig()
    assert default_cfg.merchant_recipe_balance is True
    assert default_cfg.merchant_spice_reserve == 2_000_000
    assert "merchant_recipe_balance" in SETTING_SPEC_BY_KEY
    assert "merchant_spice_reserve" in SETTING_SPEC_BY_KEY
    assert validate_config_patch({"merchant_recipe_balance": False, "merchant_spice_reserve": 0}) == {
        "merchant_recipe_balance": False,
        "merchant_spice_reserve": 0,
    }
    with pytest.raises(SettingsValidationError):
        validate_config_patch({"merchant_spice_reserve": -1})

    # 1. Today's hub numbers with Pig iron = 0 -> zero Spice trades under legacy switch.
    hub = _planet(
        101,
        "02:381:04",
        pig_iron=0,
        metal=32_300_000,
        kryptonite=12_260_000,
        spice=20_860_000,
        buildings={"b8": 12},
    )
    assert plan_merchant_actions(_state(hub), cfg_legacy, merchant_status=ms, now_ts=now) == []

    # 2. Spare Metal + missing Pig iron -> zero Metal trades under legacy switch.
    p_metal = _planet(110, "02:381:10", pig_iron=0, metal=2_000_000)
    wait_pig = PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=110,
        planet_coords="02:381:10",
        target_id=3,
        target_name="Kryptonite mine",
        target_level=24,
        cost=Resources(pig_iron=500_000),
        missing=Resources(pig_iron=500_000),
        reason="Kryptonite mine 24",
        executable_now=False,
    )
    assert (
        plan_merchant_actions(_state(p_metal), cfg_legacy, existing_plan=[wait_pig], merchant_status=ms, now_ts=now)
        == []
    )

    # 3. Hub with 20M Pig iron under legacy switch -> uses legacy Pig-iron bulk split (not recipe balance).
    hub_pig = _planet(
        101,
        "02:381:04",
        pig_iron=20_000_000,
        metal=1_000_000,
        kryptonite=1_000_000,
        spice=20_000_000,
        buildings={"b8": 12},
    )
    legacy_acts = plan_merchant_actions(_state(hub_pig), cfg_legacy, merchant_status=ms, now_ts=now)
    assert len(legacy_acts) == 2
    assert all("(bulk" in a.reason and (decode_merchant_target_id(a.target_id) or (0, 0))[0] == 1 for a in legacy_acts)


def test_recipe_balance_protects_p01_needs_and_enforces_min_trade_spice_threshold() -> None:
    claim_ts = 1_700_000_000.0
    ms = _active_status(claim_ts)
    sweep_from = claim_ts + MERCHANT_DURATION_SECONDS - MERCHANT_SWEEP_BEFORE_END_SECONDS
    cfg = StrategyConfig(
        merchant_auto=True,
        merchant_recipe_balance=True,
        merchant_pig_floor=500_000,
        merchant_min_trade=3_000_000,
        merchant_spice_reserve=2_000_000,
    )

    # 1. P1 research needing 15M Spice reduces convertible Spice from 18.86M -> 3.86M so total Spice left stays >= 17M.
    hub = _planet(
        101,
        "02:381:04",
        metal=32_300_000,
        kryptonite=12_260_000,
        spice=20_860_000,
        buildings={"b8": 12},
    )
    p1_res = PlannedAction(
        priority="P1",
        kind="RESEARCH",
        planet_id=101,
        planet_coords="02:381:04",
        target_id=15,
        target_name="Black hole research",
        target_level=2,
        cost=Resources(spice=15_000_000),
        missing=Resources(),
        reason="Black hole research 2",
        executable_now=True,
    )
    acts_res = plan_merchant_actions(
        _state(hub), cfg, existing_plan=[p1_res], merchant_status=ms, now_ts=sweep_from - 600.0
    )
    spice_given = sum(
        int(a.target_level or 0) for a in acts_res if (decode_merchant_target_id(a.target_id) or (0, 0))[0] == 4
    )
    assert 20_860_000 - spice_given >= 15_000_000 + 2_000_000

    # 2. Secondary Pig-iron source of 2.0M spare (333k Spice-eq < 500k normal min, >= 16.7k sweep min):
    # skipped before sweep_from_ts, included at sweep_from_ts.
    hub_with_small_pig = _planet(
        101,
        "02:381:04",
        pig_iron=2_500_000,  # 2,000,000 spare -> 333,333 Spice-eq
        metal=32_300_000,
        kryptonite=12_260_000,
        spice=20_860_000,
        buildings={"b8": 12},
    )
    acts_normal = plan_merchant_actions(_state(hub_with_small_pig), cfg, merchant_status=ms, now_ts=sweep_from - 600.0)
    assert not any((decode_merchant_target_id(a.target_id) or (0, 0))[0] == 1 for a in acts_normal)
    acts_sweep = plan_merchant_actions(_state(hub_with_small_pig), cfg, merchant_status=ms, now_ts=sweep_from)
    assert any((decode_merchant_target_id(a.target_id) or (0, 0))[0] == 1 for a in acts_sweep)
    assert all(a.priority == "P1" for a in acts_sweep)
