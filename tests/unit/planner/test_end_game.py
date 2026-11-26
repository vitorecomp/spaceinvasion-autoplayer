"""End-game flight horizon cutoffs and hub convoy last-mile policy tests."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

import pytest

from backend.combat.flight import estimate_fleet_flight_seconds
from backend.core.config import StrategyConfig
from backend.core.model import (
    EnergyBalance,
    GameState,
    PlanetState,
    PlannedAction,
    Resources,
)
from backend.core.ship_timing import ship_unit_build_seconds
from backend.core.starbase_value import STARBASE_RECIPE_COST
from backend.planner._starbase_horizon import estimate_queued_starbases_before_end
from backend.planner.heuristics import plan_actions
from backend.planner.heuristics._hub_convoy import plan_hub_convoys, summarize_hub_convoy
from backend.planner.heuristics.transport_station import plan_interplanet_transports

BASE_END_TS = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc).timestamp()


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _planet(
    pid: int,
    coords: str,
    name: str,
    *,
    b1: int = 20,
    b8: int = 10,
    b9: int = 13,
    b17: int = 2,
    pig: int = 1_000_000,
    metal: int = 5_000_000,
    kry: int = 5_000_000,
    spice: int = 2_000_000,
    ships: dict[str, int] | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        planet_type="normal",
        temperature=10,
        fields_used=160,
        fields_max=320,
        resources=Resources(pig, metal, kry, spice),
        storage=Resources(100_000_000, 100_000_000, 100_000_000, 100_000_000),
        energy=EnergyBalance(50_000, 10_000),
        buildings={
            "b1": b1,
            "b2": 20,
            "b3": 20,
            "b4": 18,
            "b5": 22,
            "b7": 10,
            "b8": b8,
            "b9": b9,
            "b10": 8,
            "b11": 20,
            "b12": 20,
            "b13": 20,
            "b14": 20,
            "b17": b17,
        },
        economy_rates={"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
        ships=ships if ships is not None else {"s2": 200, "s3": 200, "s5": 100, "s11": 50},
    )


def _researches(*, r15: int = 2) -> dict[str, int]:
    return {"r1": 10, "r2": 10, "r6": 10, "r8": 10, "r13": 10, "r14": 10, "r15": r15}


def _cfg(*, end_ts: float | None = None, **overrides: object) -> StrategyConfig:
    base = StrategyConfig(
        allow_raids=True,
        allow_galaxy_scan=True,
        allow_transport=True,
        allow_multi_planet=True,
        hub_convoy_enabled=True,
        hub_lender_enabled=True,
        flight_page_cost_enabled=False,
        recycle_hit_price_enabled=False,
        slot_yardstick_enabled=False,
        reserved_spy_slots=0,
        max_planets=12,
        account_end_utc="" if end_ts is None else _iso_utc(end_ts),
    )
    return replace(base, **overrides)  # type: ignore[arg-type]


def test_round_trip_one_hour_margin_for_attack_recycle_transport_and_clock_shift() -> None:
    hub = _planet(
        101,
        "02:380:01",
        "Hub",
        b8=12,
        ships={"s1": 0, "s2": 200, "s3": 500, "s5": 500},
        metal=300_000_000,
        kry=300_000_000,
        spice=200_000_000,
    )
    rec_base = _planet(104, "02:380:02", "RecBase", b8=0, ships={"s11": 100})
    donor_mix = _planet(
        102,
        "02:381:02",
        "DonorMix",
        ships={"s2": 2, "s3": 0, "s11": 20},
        pig=2_000_000,
        metal=2_000_000,
        kry=1_000_000,
        spice=1_000_000,
    )
    dest = _planet(
        103,
        "02:390:05",
        "Dest",
        b8=0,
        b9=1,
        b17=0,
        ships={},
        pig=0,
        metal=0,
        kry=0,
        spice=0,
    )
    researches = _researches(r15=2)

    atk_target = "02:395:05"
    rec_target = "02:396:05"
    ev_target = "02:397:05"
    atk_s = estimate_fleet_flight_seconds(hub.coords, atk_target, {"s3": 20}, researches=researches, round_trip=True)
    rec_s = estimate_fleet_flight_seconds(
        rec_base.coords, rec_target, {"s11": 5}, researches=researches, round_trip=True
    )
    ev_s = estimate_fleet_flight_seconds(rec_base.coords, ev_target, {"s11": 5}, researches=researches, round_trip=True)
    tr_s = estimate_fleet_flight_seconds(hub.coords, dest.coords, {"s2": 5}, researches=researches, round_trip=True)
    assert atk_s > 3600.0 and rec_s > 3600.0 and tr_s > 3600.0

    wait_step = PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=dest.planet_id,
        planet_coords=dest.coords,
        target_id=18,
        target_level=1,
        target_name="Teleporter",
        cost=Resources(0, 500_000, 300_000, 100_000),
        missing=Resources(0, 500_000, 300_000, 100_000),
        reason="AI-Planner #1: Teleporter (90.0d payback)",
        executable_now=False,
    )

    # Normal & event recycles + inactive raid target:
    targets = [
        {
            "coords": atk_target,
            "owner": "IdleAtk",
            "planet_name": "LootCol",
            "status_color": "yellow",
            "is_inactive": True,
            "has_spy_intel": True,
            "last_spied_ts": 100.0,  # populated relative to now in helper below
            "resources": {"pig_iron": 0, "metal": 1_000_000, "kryptonite": 0, "spice": 0},
        },
        {"coords": rec_target, "has_debris": True, "debris_metal": 100_000},
        {"coords": ev_target, "has_debris": True, "debris_metal": 80_000},
    ]

    for delta_s in (0.0, -365 * 86400.0, 365 * 86400.0):
        now = BASE_END_TS - 24.0 * 3600.0 + delta_s
        shifted_targets = [{**t, "last_spied_ts": now - 600.0} if "last_spied_ts" in t else dict(t) for t in targets]
        state_base = GameState(
            universe_id=31,
            user_id=1,
            nickname="T",
            timestamp=now,
            speedup_factor=1.0,
            planets=(hub, dest, rec_base),
            active_planet_id=hub.planet_id,
            researches=researches,
            raid_targets=shifted_targets,
            raid_stats={"rubblefields_event": {"active": True, "remaining": 0, "max_concurrent_slots": 2}},
        )
        # No end date -> ATTACK and RECYCLE dispatch regardless of duration, as does TRANSPORT.
        acts_open = plan_actions(state_base, config=_cfg(end_ts=None), now_ts=now)
        assert {"ATTACK", "RECYCLE"} <= {a.kind for a in acts_open}
        assert len(plan_interplanet_transports(state_base, _cfg(end_ts=None), [wait_step], now_ts=now)) == 1

        # Exact boundary checks per mission type at ±0.05h around (flight_h + 1.0h):
        # 1) ATTACK & RECYCLE (event + normal):
        max_rt_h = max(atk_s, rec_s, ev_s) / 3600.0
        end_ok = now + (max_rt_h + 1.05) * 3600.0
        end_tight = now + (min(atk_s, rec_s, ev_s) / 3600.0 + 0.95) * 3600.0
        state_ev = replace(
            state_base,
            raid_targets=[shifted_targets[0], shifted_targets[1], shifted_targets[2]],
            raid_stats={"rubblefields_event": {"active": True, "remaining": 2, "max_concurrent_slots": 2}},
        )
        acts_ok = plan_actions(state_ev, config=_cfg(end_ts=end_ok), now_ts=now)
        assert any(a.kind == "ATTACK" for a in acts_ok)
        assert len([a for a in acts_ok if a.kind == "RECYCLE"]) == 2
        acts_cut = plan_actions(state_ev, config=_cfg(end_ts=end_tight), now_ts=now)
        assert [a for a in acts_cut if a.kind in ("ATTACK", "RECYCLE")] == []

        # 2) Inter-planet TRANSPORT (`plan_interplanet_transports`) + Hub lender (`plan_hub_lender_loans`):
        tr_ok_h = (tr_s / 3600.0) + 1.05
        tr_cut_h = (tr_s / 3600.0) + 0.95
        st_no_loan = replace(
            state_base,
            planets=(replace(hub, buildings={**hub.buildings, "b8": 0}, ships={"s2": 200}), dest),
        )
        assert (
            len(
                plan_interplanet_transports(
                    st_no_loan, _cfg(end_ts=now + tr_ok_h * 3600.0, hub_lender_enabled=False), [wait_step], now_ts=now
                )
            )
            == 1
        )
        assert (
            plan_interplanet_transports(
                st_no_loan, _cfg(end_ts=now + tr_cut_h * 3600.0, hub_lender_enabled=False), [wait_step], now_ts=now
            )
            == []
        )

        loans_ok = plan_interplanet_transports(
            state_base, _cfg(end_ts=now + tr_ok_h * 3600.0, hub_lender_enabled=True), [wait_step], now_ts=now
        )
        assert len(loans_ok) == 1 and loans_ok[0].planet_id == hub.planet_id
        loans_cut = plan_interplanet_transports(
            state_base, _cfg(end_ts=now + tr_cut_h * 3600.0, hub_lender_enabled=True), [wait_step], now_ts=now
        )
        assert loans_cut == []

    # Pass-2 top-up guard: donor_mix's s2 fits under rem_end_h - 1h, while adding slow s11 exceeds it.
    now0 = BASE_END_TS - 24.0 * 3600.0
    s2_rt_h = (
        estimate_fleet_flight_seconds(donor_mix.coords, dest.coords, {"s2": 2}, researches=researches, round_trip=True)
        / 3600.0
    )
    s11_rt_h = (
        estimate_fleet_flight_seconds(
            donor_mix.coords, dest.coords, {"s2": 2, "s11": 5}, researches=researches, round_trip=True
        )
        / 3600.0
    )
    assert s11_rt_h > s2_rt_h + 0.5
    end_between = now0 + (s2_rt_h + 1.1) * 3600.0
    assert s11_rt_h > (end_between - now0) / 3600.0 - 1.0
    st_topup = GameState(
        universe_id=31,
        user_id=1,
        nickname="T",
        timestamp=now0,
        speedup_factor=1.0,
        planets=(donor_mix, dest),
        active_planet_id=dest.planet_id,
        researches=researches,
    )
    small_need = replace(wait_step, cost=Resources(0, 15_000, 0, 0), missing=Resources(0, 15_000, 0, 0))
    trips_top = plan_interplanet_transports(
        st_topup, _cfg(end_ts=end_between, hub_lender_enabled=False), [small_need], now_ts=now0
    )
    assert len(trips_top) == 1
    assert "s11" not in trips_top[0].reason


def test_hub_convoy_last_mile_build_window_and_metal_only_after_ks_covered() -> None:
    hub_coords = "02:380:01"
    # Same-galaxy close colony (1w < RT <= rem_end_h) AND slow hub (b9=1 -> long s16 build) test build-window cut!
    close_col_coords = "02:382:05"
    researches = _researches(r15=2)
    convoy_rt_s = estimate_fleet_flight_seconds(
        close_col_coords, hub_coords, {"s3": 10}, researches=researches, round_trip=True
    )
    convoy_rt_h = convoy_rt_s / 3600.0
    convoy_1w_h = 0.5 * convoy_rt_h

    hub_fast = _planet(101, hub_coords, "Hub", b8=12, b9=13, b17=2, metal=500_000, kry=1_000_000, spice=200_000)
    col = _planet(
        102,
        close_col_coords,
        "Col",
        b8=0,
        b9=1,
        b17=0,
        pig=0,
        metal=2_000_000,
        kry=2_000_000,
        spice=1_000_000,
        ships={"s3": 100},
    )
    col_ks_only = replace(
        col,
        planet_id=103,
        coords="02:382:06",
        name="ColKS",
        resources=Resources(0, 0, 3_000_000, 1_500_000),
    )

    now = BASE_END_TS - 24.0 * 3600.0
    speedup = 20.0
    unit_s16_fast_h = (ship_unit_build_seconds(16, wf_level=13, micro_level=2, speedup=speedup) or 0.0) / 3600.0
    assert 0.3 < unit_s16_fast_h < 0.6

    # Case 1: RT fits <= rem_end_h AND rem_end_h - 1h < RT (inside final hour return),
    # AND one_way + s16_build + 5m fits -> ACCEPTED!
    rem_fit = max(convoy_rt_h, convoy_1w_h + unit_s16_fast_h + 5.0 / 60.0) + 0.05
    assert rem_fit - convoy_rt_h < 1.0  # Proves convoy does NOT enforce the 1.0h mission margin
    st_fit = GameState(
        universe_id=31,
        user_id=1,
        nickname="T",
        timestamp=now,
        speedup_factor=speedup,
        planets=(hub_fast, col),
        active_planet_id=hub_fast.planet_id,
        researches=researches,
    )
    acts_fit = plan_hub_convoys(
        st_fit, _cfg(end_ts=now + rem_fit * 3600.0, max_planets=2, hub_convoy_spice_floor=100_000), now_ts=now
    )
    assert len(acts_fit) == 1

    # Case 2: RT still fits (< rem_end_h), while one_way + s16_build + 5m exceeds rem_end_h -> REJECTED!
    hub_slow = replace(hub_fast, buildings={**hub_fast.buildings, "b9": 1, "b17": 0})
    unit_s16_slow_h = (ship_unit_build_seconds(16, wf_level=1, micro_level=0, speedup=speedup) or 0.0) / 3600.0
    rem_miss_build = convoy_rt_h + 0.25
    assert rem_miss_build < convoy_1w_h + unit_s16_slow_h + 5.0 / 60.0
    st_slow = replace(st_fit, planets=(hub_slow, col))
    assert plan_hub_convoys(st_slow, _cfg(end_ts=now + rem_miss_build * 3600.0, max_planets=2), now_ts=now) == []

    # Case 3: Metal-only rule once hub K & S already cover remaining_starbase_cap * recipe!
    rem_h = 3.0
    end_ts = now + rem_h * 3600.0
    _q, cap_rem = estimate_queued_starbases_before_end(st_fit, rem_end_h=rem_h, min_wf=13, ref_now=now)
    assert cap_rem > 0
    req_k = cap_rem * STARBASE_RECIPE_COST["kryptonite"]
    req_s = cap_rem * STARBASE_RECIPE_COST["spice"]

    # 3a) K covered, S short by 100k -> still ships K & S alongside Metal:
    hub_s_short = replace(hub_fast, resources=Resources(0, 0, req_k + 500_000, max(0, req_s - 100_000)))
    st_s_short = replace(st_fit, planets=(hub_s_short, col))
    acts_s_short = plan_hub_convoys(
        st_s_short, _cfg(end_ts=end_ts, max_planets=2, hub_convoy_spice_floor=100_000), now_ts=now
    )
    assert len(acts_s_short) == 1
    assert acts_s_short[0].cost.kryptonite > 0 and acts_s_short[0].cost.spice > 0

    # 3b) Both K & S covered -> Col ships Metal ONLY; ColKS ships NOTHING & waiting_colonies == 0!
    hub_ks_covered = replace(hub_fast, resources=Resources(0, 0, req_k, req_s))
    st_covered = replace(st_fit, planets=(hub_ks_covered, col, col_ks_only))
    cfg_cov = _cfg(end_ts=end_ts, max_planets=2, hub_convoy_spice_floor=100_000)
    acts_cov = plan_hub_convoys(st_covered, cfg_cov, now_ts=now)
    assert len(acts_cov) == 1 and acts_cov[0].planet_id == col.planet_id
    assert acts_cov[0].cost.metal > 0
    assert acts_cov[0].cost.kryptonite == 0 and acts_cov[0].cost.spice == 0

    summ_cov = summarize_hub_convoy(st_covered, cfg_cov, actions=acts_cov, now_ts=now)
    assert summ_cov["waiting_colonies"] == 0

    # 3c) Same hub & colonies with account_end_utc="" (unset) -> ColKS STILL ships!
    acts_open = plan_hub_convoys(
        st_covered, _cfg(end_ts=None, max_planets=2, hub_convoy_spice_floor=100_000), now_ts=now
    )
    assert len(acts_open) == 2 and any(a.cost.kryptonite > 0 for a in acts_open)


def test_multi_loan_greedy_slow_hull_cut() -> None:
    researches = _researches(r15=2)
    hub_coords = "02:380:01"
    dest1_coords = "02:390:05"
    dest2_coords = "02:390:06"
    s1_rt_h = (
        estimate_fleet_flight_seconds(hub_coords, dest1_coords, {"s1": 10}, researches=researches, round_trip=True)
        / 3600.0
    )
    s11_rt_h = (
        estimate_fleet_flight_seconds(hub_coords, dest2_coords, {"s11": 5}, researches=researches, round_trip=True)
        / 3600.0
    )
    assert s11_rt_h > s1_rt_h + 0.5

    now = BASE_END_TS - 24.0 * 3600.0
    # Loan 1 consumes all fast s1 hulls fitting (rem_end_h - 1h); loan 2 falls back to slow s11 and must be cut.
    end_s1_only = now + (s1_rt_h + 1.1) * 3600.0
    assert s11_rt_h > (end_s1_only - now) / 3600.0 - 1.0

    hub = _planet(
        101,
        hub_coords,
        "Hub",
        b8=12,
        metal=300_000_000,
        kry=300_000_000,
        spice=200_000_000,
        ships={"s1": 10, "s11": 20},
    )
    dest1 = _planet(102, dest1_coords, "Dest1", b8=0, b9=1, b17=0, ships={}, pig=0, metal=0, kry=0, spice=0)
    dest2 = _planet(103, dest2_coords, "Dest2", b8=0, b9=1, b17=0, ships={}, pig=0, metal=0, kry=0, spice=0)
    step1 = PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=dest1.planet_id,
        planet_coords=dest1_coords,
        target_id=18,
        target_level=1,
        target_name="Teleporter",
        cost=Resources(0, 58_000, 0, 0),
        missing=Resources(0, 58_000, 0, 0),
        reason="AI-Planner #1: Teleporter (90.0d payback)",
        executable_now=False,
    )
    step2 = replace(
        step1,
        planet_id=dest2.planet_id,
        planet_coords=dest2_coords,
        reason="AI-Planner #2: Teleporter (90.0d payback)",
    )
    st_multi = GameState(
        universe_id=31,
        user_id=1,
        nickname="T",
        timestamp=now,
        speedup_factor=1.0,
        planets=(hub, dest1, dest2),
        active_planet_id=hub.planet_id,
        researches=researches,
    )
    loans = plan_interplanet_transports(
        st_multi,
        _cfg(end_ts=end_s1_only, hub_lender_enabled=True),
        [step1, step2],
        now_ts=now,
    )
    assert [loan.target_id for loan in loans] == [dest1.planet_id]


def test_end_game_is_strictly_inert_without_account_end_utc() -> None:
    researches = _researches(r15=2)
    now = BASE_END_TS - 24.0 * 3600.0
    hub = _planet(
        101,
        "02:380:01",
        "Hub",
        b8=12,
        b9=13,
        b17=2,
        pig=50_000_000,
        metal=1_000_000,
        kry=500_000_000,
        spice=200_000_000,
        ships={"s1": 100, "s2": 200, "s5": 100, "s11": 50},
    )
    dest = _planet(102, "02:390:08", "Colony", b8=2, b9=1, b17=0, ships={"s5": 40})
    ks_col = _planet(103, "02:381:05", "KSColony", b8=2, b9=1, b17=0, pig=0, metal=0, kry=600_000, spice=400_000)
    targets = [
        {
            "coords": "02:395:10",
            "owner": "IdleInert",
            "planet_name": "LootCol",
            "status_color": "yellow",
            "is_inactive": True,
            "has_spy_intel": True,
            "last_spied_ts": now - 600.0,
            "resources": {"pig_iron": 0, "metal": 1_000_000, "kryptonite": 0, "spice": 0},
            "has_debris": True,
            "debris_kryptonite": 40_000,
        },
        {
            "coords": "02:380:11",
            "has_debris": True,
            "debris_spice": 30_000,
        },
    ]
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="T",
        timestamp=now,
        speedup_factor=1.0,
        planets=(hub, dest, ks_col),
        active_planet_id=hub.planet_id,
        researches=researches,
        raid_targets=targets,
    )
    cfg_inert = _cfg(end_ts=None, max_planets=3, hub_convoy_spice_floor=100_000)

    acts_base = plan_actions(st, config=cfg_inert, now_ts=now)
    convoys_base = plan_hub_convoys(st, cfg_inert, now_ts=now)
    summ_base = summarize_hub_convoy(st, cfg_inert, actions=convoys_base, now_ts=now)

    # Pure-K and pure-Spice debris are NOT filtered out by end-game, and K/S colonies still ship full cargo.
    assert any(a.kind == "RECYCLE" and "02:395:10" in a.target_name for a in acts_base)
    assert any(a.kind == "RECYCLE" and "02:380:11" in a.target_name for a in acts_base)
    assert any(a.kind == "ATTACK" and "02:395:10" in a.target_name for a in acts_base)
    assert any(c.cost.kryptonite > 0 for c in convoys_base)

    # ±365d wall-clock shift keeps plan_actions, transports, convoys, and convoy summary invariants identical.
    for delta_s in (-365.0 * 86_400.0, 365.0 * 86_400.0):
        t_shift = now + delta_s
        shifted_targets = [
            {**t, "last_spied_ts": t_shift - 600.0} if "last_spied_ts" in t else dict(t) for t in targets
        ]
        st_shift = replace(st, timestamp=t_shift, raid_targets=shifted_targets)
        acts_shift = plan_actions(st_shift, config=cfg_inert, now_ts=t_shift)
        convoys_shift = plan_hub_convoys(st_shift, cfg_inert, now_ts=t_shift)
        summ_shift = summarize_hub_convoy(st_shift, cfg_inert, actions=convoys_shift, now_ts=t_shift)
        assert [(a.kind, a.planet_id, a.target_name, a.target_level, a.cost) for a in acts_shift] == [
            (a.kind, a.planet_id, a.target_name, a.target_level, a.cost) for a in acts_base
        ]
        assert [(a.planet_id, a.target_id, a.cost) for a in convoys_shift] == [
            (a.planet_id, a.target_id, a.cost) for a in convoys_base
        ]
        assert summ_shift == summ_base

        step = PlannedAction(
            priority="P1",
            kind="WAIT_RESOURCES",
            planet_id=dest.planet_id,
            planet_coords=dest.coords,
            target_id=18,
            target_level=1,
            target_name="Teleporter",
            cost=Resources(0, 80_000, 0, 0),
            missing=Resources(0, 80_000, 0, 0),
            reason="AI-Planner #1: Teleporter (90.0d payback)",
            executable_now=False,
        )
        assert plan_interplanet_transports(st_shift, cfg_inert, [step], now_ts=t_shift) == (
            plan_interplanet_transports(st, cfg_inert, [step], now_ts=now)
        )
