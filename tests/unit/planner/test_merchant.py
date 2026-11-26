"""Unit tests for the Merchant Assistant planner rule (`backend.planner.merchant`)."""

from __future__ import annotations

from backend.core.config import StrategyConfig
from backend.core.merchant_status import (
    MERCHANT_CLOSE_MARGIN_SECONDS,
    MERCHANT_DURATION_SECONDS,
    MERCHANT_END_MENU_REFRESH_DELAY_SECONDS,
    MERCHANT_SWEEP_BEFORE_END_SECONDS,
    apply_merchant_menu_refresh,
    is_merchant_expired,
    is_merchant_final_sweep,
    is_merchant_window_closed,
    merchant_status_public_view,
    needs_merchant_end_menu_refresh,
    needs_merchant_space_pass_recheck,
    normalize_merchant_status,
)
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.parsing.trade import DEFAULT_TRADE_RATES, decode_merchant_target_id, expected_trade_receive
from backend.planner.heuristics import plan_actions
from backend.planner.merchant import (
    MERCHANT_MAX_TRADES_PER_CYCLE,
    MERCHANT_UNBLOCK_MIN_GIVE,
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

    # Partial cover when spare Pig iron < needed (1,000,000 < 3,600,001) -> no trade (transports supply the colony).
    p_tight = _planet(101, "02:381:04", pig_iron=2_000_000, metal=100_000)
    acts_tight = plan_merchant_actions(
        _state(p_tight), cfg, existing_plan=[p1_build], merchant_status=_active_status(), now_ts=1_700_000_500.0
    )
    assert acts_tight == []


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


def test_final_sweep_drops_min_trade_to_100k_from_sweep_from_ts() -> None:
    claim_ts = 1_700_000_000.0
    first_seen = claim_ts + 2 * 3600.0
    # Spare Pig iron = 750,000 - 500,000 floor = 250,000 (below 3,000,000 default, above 100,000 final sweep)
    p = _planet(101, "02:381:04", pig_iron=750_000, metal=100_000, kryptonite=100_000)
    cfg = StrategyConfig(merchant_auto=True, merchant_pig_floor=500_000, merchant_min_trade=3_000_000)

    # Window anchored to Assistant pack claim (started_ts = claim_ts, sweep_from_ts = ends - 90 min = claim_ts + 22.5h)
    ms = normalize_merchant_status(
        _active_status(first_seen_ts=first_seen),
        now_ts=first_seen + 60.0,
        assistant_pack_claim_ts=claim_ts,
    )
    assert ms["started_ts"] == claim_ts
    assert ms["ends_ts_estimate"] == claim_ts + MERCHANT_DURATION_SECONDS
    sweep_from = claim_ts + MERCHANT_DURATION_SECONDS - MERCHANT_SWEEP_BEFORE_END_SECONDS
    assert ms["sweep_from_ts"] == sweep_from

    before_sweep = plan_merchant_actions(_state(p), cfg, merchant_status=ms, now_ts=sweep_from - 60.0)
    assert before_sweep == []

    # Before sweep_from_ts, large eligible bulk trades stay P2.
    p_large = _planet(101, "02:381:04", pig_iron=10_000_000, metal=100_000, kryptonite=100_000)
    before_large = plan_merchant_actions(_state(p_large), cfg, merchant_status=ms, now_ts=sweep_from - 60.0)
    assert len(before_large) >= 1
    assert all(a.priority == "P2" for a in before_large)
    assert all("final sweep" not in a.reason for a in before_large)

    # Active at sweep_from_ts (even though only 20.5h after first_seen_ts!): drops min_trade to 100k AND promotes to P1.
    in_sweep = plan_merchant_actions(_state(p), cfg, merchant_status=ms, now_ts=sweep_from)
    assert len(in_sweep) >= 1
    assert all(a.priority == "P1" for a in in_sweep)
    assert all("final sweep" in a.reason for a in in_sweep)

    in_sweep_large = plan_merchant_actions(_state(p_large), cfg, merchant_status=ms, now_ts=sweep_from)
    assert len(in_sweep_large) >= 1
    assert all(a.priority == "P1" for a in in_sweep_large)
    assert all("final sweep" in a.reason for a in in_sweep_large)


def test_merchant_window_claim_vs_first_seen_fallback_and_passive_expiry() -> None:
    t0 = 1_700_000_000.0
    first_seen = t0 + 3 * 3600.0

    # 1. Recent claim within 25h anchors started_ts -> ends_ts_estimate (+24h) & sweep_from_ts (-90m)
    pub_claim = merchant_status_public_view(
        _active_status(first_seen_ts=first_seen),
        now_ts=first_seen + 30.0,
        assistant_pack_claim_ts=t0,
    )
    assert pub_claim["active"] is True
    assert pub_claim["started_ts"] == t0
    assert pub_claim["ends_ts_estimate"] == t0 + MERCHANT_DURATION_SECONDS
    assert pub_claim["sweep_from_ts"] == t0 + MERCHANT_DURATION_SECONDS - MERCHANT_SWEEP_BEFORE_END_SECONDS

    # 2. Missing or stale (>25h) claim falls back to first_seen_ts
    pub_stale = merchant_status_public_view(
        _active_status(first_seen_ts=first_seen),
        now_ts=first_seen + 30.0,
        assistant_pack_claim_ts=first_seen - 26 * 3600.0,
    )
    assert pub_stale["started_ts"] == first_seen
    assert pub_stale["ends_ts_estimate"] == first_seen + MERCHANT_DURATION_SECONDS

    # 3. Window closes at ends_ts_estimate - 120 s (final sweep is [sweep_from_ts, ends - 120 s))
    ends = t0 + MERCHANT_DURATION_SECONDS
    close_at = ends - MERCHANT_CLOSE_MARGIN_SECONDS
    still_live = normalize_merchant_status(
        _active_status(first_seen_ts=first_seen),
        now_ts=close_at - 1.0,
        assistant_pack_claim_ts=t0,
    )
    assert still_live["active"] is True
    assert is_merchant_expired(still_live, now_ts=close_at - 1.0) is False
    assert is_merchant_window_closed(still_live, now_ts=close_at - 1.0) is False
    assert is_merchant_final_sweep(still_live, now_ts=close_at - 1.0) is True
    assert needs_merchant_end_menu_refresh(still_live, now_ts=close_at - 1.0) is False

    closed = normalize_merchant_status(still_live, now_ts=close_at, assistant_pack_claim_ts=t0)
    assert closed["active"] is False
    assert is_merchant_expired(closed, now_ts=close_at) is True
    assert is_merchant_window_closed(closed, now_ts=close_at) is True
    assert is_merchant_final_sweep(closed, now_ts=close_at) is False
    assert is_merchant_final_sweep(still_live, now_ts=close_at) is False
    # Planner also refuses stale active=True dict once ends - 120 s is reached
    st = _state(_planet(101, "02:381:04", pig_iron=20_000_000))
    assert (
        plan_merchant_actions(st, StrategyConfig(merchant_auto=True), merchant_status=still_live, now_ts=close_at) == []
    )
    assert "end_menu_refreshed_started_ts" not in merchant_status_public_view(closed, now_ts=close_at)

    # 4. Single post-end menu_refresh triggers at ends_ts_estimate + 60 s (never before)
    refresh_at = ends + MERCHANT_END_MENU_REFRESH_DELAY_SECONDS
    assert needs_merchant_end_menu_refresh(closed, now_ts=close_at) is False
    assert needs_merchant_end_menu_refresh(closed, now_ts=ends) is False
    assert needs_merchant_end_menu_refresh(closed, now_ts=refresh_at - 1.0) is False
    assert needs_merchant_end_menu_refresh(closed, now_ts=refresh_at) is True

    # 5. menu_refresh without a newer claim (or with the same old claim) stays inactive and marks once-per-window
    same_claim_refresh = apply_merchant_menu_refresh(
        closed,
        navi_has_merchant=True,
        now_ts=refresh_at,
        assistant_pack_claim_ts=t0,
        mark_end_refreshed=True,
    )
    assert same_claim_refresh["active"] is False
    assert needs_merchant_end_menu_refresh(same_claim_refresh, now_ts=refresh_at + 300.0) is False
    assert needs_merchant_space_pass_recheck(same_claim_refresh, now_ts=refresh_at + 10.0) is False
    assert needs_merchant_space_pass_recheck(same_claim_refresh, now_ts=refresh_at + 24 * 3600.0) is True

    gone_refresh = apply_merchant_menu_refresh(
        closed,
        navi_has_merchant=False,
        now_ts=refresh_at,
        assistant_pack_claim_ts=None,
        mark_end_refreshed=True,
    )
    assert gone_refresh["active"] is False
    assert gone_refresh["navi_has_merchant"] is False
    assert needs_merchant_end_menu_refresh(gone_refresh, now_ts=refresh_at + 300.0) is False
    assert needs_merchant_space_pass_recheck(gone_refresh, now_ts=refresh_at + 24 * 3600.0) is False

    no_claim_refresh = apply_merchant_menu_refresh(
        closed, navi_has_merchant=True, now_ts=refresh_at + 120.0, assistant_pack_claim_ts=None
    )
    assert no_claim_refresh["active"] is False

    # 6. menu_refresh with internalTrade AND a newer claim reactivates with the new window
    new_claim = refresh_at + 180.0
    reactivated = apply_merchant_menu_refresh(
        same_claim_refresh,
        navi_has_merchant=True,
        now_ts=new_claim + 5.0,
        assistant_pack_claim_ts=new_claim,
        mark_end_refreshed=True,
    )
    assert reactivated["active"] is True
    assert reactivated["started_ts"] == new_claim
    assert reactivated["ends_ts_estimate"] == new_claim + MERCHANT_DURATION_SECONDS
    assert reactivated["sweep_from_ts"] == new_claim + MERCHANT_DURATION_SECONDS - MERCHANT_SWEEP_BEFORE_END_SECONDS
    assert reactivated["end_menu_refreshed_started_ts"] is None


def test_p1_unblock_and_p2_bulk_caps_are_counted_separately() -> None:
    # 6 planets each have a P1 missing Metal AND abundant spare Pig iron for P2 bulk trades.
    # P1 unblock cap (6) must NOT starve P2 bulk trades (up to 6 more -> 12 total).
    planets = [
        _planet(100 + i, f"02:381:{i:02d}", pig_iron=25_000_000, metal=100_000, kryptonite=100_000) for i in range(1, 7)
    ]
    p1_plan = [
        PlannedAction(
            priority="P1",
            kind="WAIT_RESOURCES",
            planet_id=100 + i,
            planet_coords=f"02:381:{i:02d}",
            target_id=5,
            target_name="Fusion plant",
            target_level=26,
            cost=Resources(pig_iron=500_000, metal=600_000),
            missing=Resources(metal=500_000),
            reason=f"Fusion plant 26 on {i}",
            executable_now=False,
        )
        for i in range(1, 7)
    ]
    cfg = StrategyConfig(merchant_auto=True, merchant_pig_floor=500_000, merchant_min_trade=3_000_000)
    acts = plan_merchant_actions(
        _state(*planets), cfg, existing_plan=p1_plan, merchant_status=_active_status(), now_ts=1_700_000_500.0
    )
    p1_acts = [a for a in acts if a.priority == "P1"]
    p2_acts = [a for a in acts if a.priority == "P2"]
    assert len(p1_acts) == MERCHANT_MAX_TRADES_PER_CYCLE == 6
    assert len(p2_acts) == MERCHANT_MAX_TRADES_PER_CYCLE == 6


def test_unblock_full_cover_crumbs_and_20k_floor_rules() -> None:
    cfg = StrategyConfig(merchant_auto=True, merchant_min_trade=50_000_000)
    now = 1_700_000_500.0

    # 1. Brand-new colony crumbs case: 115 Pig iron cannot cover 500 missing Metal (needs 1,201 Pig iron),
    # even with long wait_seconds -> NO TRADE (transports supply the colony).
    p_new = _planet(101, "02:378:04", pig_iron=115, metal=0, buildings={})
    dev_center = PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=101,
        planet_coords="02:378:04",
        target_id=6,
        target_name="Development center",
        target_level=1,
        cost=Resources(metal=500),
        missing=Resources(metal=500),
        wait_seconds=7200.0,
        reason="Development center 1",
        executable_now=False,
    )
    assert (
        plan_merchant_actions(
            _state(p_new), cfg, existing_plan=[dev_center], merchant_status=_active_status(), now_ts=now
        )
        == []
    )

    # 2. Full-cover small trade (< 20,000) where all other resources are already present -> TRADE EMITTED.
    p_small_ok = _planet(101, "02:378:04", pig_iron=2_000, metal=0, buildings={})
    acts_small_ok = plan_merchant_actions(
        _state(p_small_ok), cfg, existing_plan=[dev_center], merchant_status=_active_status(), now_ts=now
    )
    assert len(acts_small_ok) == 1
    assert acts_small_ok[0].priority == "P1"
    assert acts_small_ok[0].target_level == 1_201
    assert 0 < int(acts_small_ok[0].target_level or 0) < MERCHANT_UNBLOCK_MIN_GIVE
    assert expected_trade_receive(int(acts_small_ok[0].target_level or 0), 1, 2, DEFAULT_TRADE_RATES) >= 500

    # 3. Full-cover small trade (< 20,000) while another resource is still missing -> NO TRADE (wait_seconds ignored).
    dev_two_missing = PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=101,
        planet_coords="02:378:04",
        target_id=6,
        target_name="Development center",
        target_level=1,
        cost=Resources(metal=500, kryptonite=1_000),
        missing=Resources(metal=500, kryptonite=1_000),
        wait_seconds=7200.0,
        reason="Development center 1",
        executable_now=False,
    )
    assert (
        plan_merchant_actions(
            _state(p_small_ok), cfg, existing_plan=[dev_two_missing], merchant_status=_active_status(), now_ts=now
        )
        == []
    )

    # 4. No partial unblock: when one missing leg is affordable (>= 20,000) but another stays missing -> NO TRADE.
    p_large = _planet(101, "02:381:04", pig_iron=500_000, metal=0, kryptonite=0)
    big_two_missing = PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=101,
        planet_coords="02:381:04",
        target_id=5,
        target_name="Fusion plant",
        target_level=20,
        cost=Resources(metal=10_000, kryptonite=500_000),
        missing=Resources(metal=10_000, kryptonite=500_000),
        wait_seconds=60.0,
        reason="Fusion plant 20",
        executable_now=False,
    )
    assert (
        plan_merchant_actions(
            _state(p_large), cfg, existing_plan=[big_two_missing], merchant_status=_active_status(), now_ts=now
        )
        == []
    )

    # When BOTH missing legs are covered by the same plan -> BOTH trades emit cleanly.
    p_both_covered = _planet(101, "02:381:04", pig_iron=2_000_000, metal=0, kryptonite=0)
    acts_both = plan_merchant_actions(
        _state(p_both_covered), cfg, existing_plan=[big_two_missing], merchant_status=_active_status(), now_ts=now
    )
    assert [decode_merchant_target_id(a.target_id) for a in acts_both] == [(1, 3), (1, 2)]

    # 5. Storage cap prevents full cover -> NO TRADE.
    p_capped = _planet(
        101,
        "02:381:04",
        pig_iron=500_000,
        metal=9_400,
        storage=Resources(pig_iron=1_000_000, metal=10_000, kryptonite=1_000_000, spice=1_000_000),
    )
    assert (
        plan_merchant_actions(
            _state(p_capped), cfg, existing_plan=[dev_center], merchant_status=_active_status(), now_ts=now
        )
        == []
    )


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


def test_p2_bulk_merchant_ranks_first_among_p2_and_final_sweep_promotes_to_p1() -> None:
    claim_ts = 1_700_000_000.0
    ms = normalize_merchant_status(_active_status(first_seen_ts=claim_ts), now_ts=claim_ts + 60.0)
    sweep_from = claim_ts + MERCHANT_DURATION_SECONDS - MERCHANT_SWEEP_BEFORE_END_SECONDS
    before_ts = sweep_from - 600.0
    p1 = _planet(
        101,
        "02:381:04",
        pig_iron=20_000_000,
        metal=500_000,
        kryptonite=500_000,
        spice=500_000,
        storage=Resources(pig_iron=50_000_000, metal=50_000_000, kryptonite=50_000_000, spice=50_000_000),
        buildings={"b1": 15, "b2": 10, "b3": 10, "b4": 8, "b5": 15, "b10": 5},
        ships={"s11": 50, "s10": 20, "s3": 100},
    )
    raid_target: dict[str, object] = {
        "coords": "02:381:06",
        "owner": "Idle06",
        "planet_name": "Ruins",
        "is_inactive": True,
        "status_color": "yellow",
        "last_scanned_ts": before_ts - 5.0,
        "last_spied_ts": before_ts - 5.0,
        "resources": {"pig_iron": 500_000, "metal": 500_000, "kryptonite": 500_000, "spice": 500_000},
    }
    spy_target: dict[str, object] = {
        "coords": "02:381:08",
        "owner": "Idle08",
        "planet_name": "Dormant",
        "is_inactive": True,
        "status_color": "yellow",
        "last_scanned_ts": before_ts - 5.0,
        "last_spied_ts": 0.0,
        "resources": {},
    }
    st = GameState(
        universe_id=1,
        user_id=1,
        nickname="tester",
        timestamp=before_ts,
        speedup_factor=1.0,
        active_planet_id=101,
        planets=(p1,),
        researches={"r1": 5, "r2": 5, "r3": 5, "r4": 5, "r5": 5, "r8": 5},
        raid_targets=(raid_target, spy_target),
    )
    cfg = StrategyConfig(
        merchant_auto=True,
        merchant_pig_floor=500_000,
        merchant_min_trade=3_000_000,
        space_pass_auto_claim=True,
        allow_raids=True,
        reserved_spy_slots=0,
    )
    sp_status = {
        "tasks": [
            {
                "period": "daily",
                "name": "Daily harvest",
                "done": 1,
                "goal": 1,
                "controls": [{"row": "free", "forbidden": False}],
            }
        ]
    }

    # Before sweep_from_ts: bulk trades are P2 and rank strictly before all other ready P2 actions
    # (including SPACE_PASS_CLAIM and ATTACK).
    plan_before = plan_actions(
        st,
        config=cfg,
        merchant_status=ms,
        space_pass_status=sp_status,
        now_ts=before_ts,
    )
    ready_p2 = [a for a in plan_before if a.priority == "P2" and a.executable_now]
    p2_merch_idx = [i for i, a in enumerate(ready_p2) if a.kind == "MERCHANT_TRADE"]
    p2_other_idx = [i for i, a in enumerate(ready_p2) if a.kind != "MERCHANT_TRADE"]
    p2_other_kinds = {ready_p2[i].kind for i in p2_other_idx}
    assert p2_merch_idx, f"Expected P2 bulk MERCHANT_TRADE in plan: {[(a.priority, a.kind) for a in plan_before]}"
    assert {"SPACE_PASS_CLAIM", "ATTACK"}.issubset(p2_other_kinds), (
        f"Expected SPACE_PASS_CLAIM and ATTACK in ready P2, got {[(a.kind, a.target_name) for a in ready_p2]}"
    )
    assert max(p2_merch_idx) < min(p2_other_idx), (
        f"P2 bulk MERCHANT_TRADE must precede all other P2 actions, got {[(a.kind, a.target_name) for a in ready_p2]}"
    )

    # At sweep_from_ts: bulk trades are promoted to P1 so they cannot starve behind P1 actions either.
    plan_sweep = plan_actions(
        st,
        config=cfg,
        merchant_status=ms,
        space_pass_status=sp_status,
        now_ts=sweep_from,
    )
    p1_bulk = [a for a in plan_sweep if a.priority == "P1" and a.kind == "MERCHANT_TRADE" and "(bulk)" in a.target_name]
    assert len(p1_bulk) >= 1
    assert all("final sweep" in a.reason for a in p1_bulk)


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
