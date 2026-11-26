"""Unit and ±365d invariance tests for UTC-hour `view_price_res(h)` and all 4 consumers."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.core.page_cost import (
    DEFAULT_AWAKE_STOP_HOURS,
    DEFAULT_DAY_VIEW_PRICE_RES,
    DEFAULT_NIGHT_VIEW_PRICE_RES,
    DEFAULT_QUIET_STOP_HOURS,
    DEFAULT_VIEWS_PER_CHECK,
    MAX_VIEW_PRICE_RES,
    MIN_VIEW_PRICE_RES,
    MIN_VIEWS_PER_CHECK,
    compute_page_cost_economics,
    evaluate_sweep_view_price_cadence,
    extract_view_price_economics,
    resolve_recycle_view_price_gate,
    should_defer_sweep_by_view_price,
    should_hold_yellow_raid_by_view_price,
    should_reject_recycle_by_view_price,
    should_skip_discovery_probe_by_view_price,
    view_price_res_for_hour,
)
from backend.planner.heuristics import plan_actions


def _colony(pid: int = 101, coords: str = "02:380:12") -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"Colony-{pid}",
        coords=coords,
        temperature=20,
        fields_used=60,
        fields_max=300,
        energy=EnergyBalance(5_000, 4_000),
        planet_type="normal",
        buildings={"b1": 15, "b2": 15, "b3": 15, "b4": 10, "b8": 5, "b9": 12, "b10": 9},
        resources=Resources(0, 1_000_000, 1_000_000, 1_000_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        ships={"s11": 40, "s3": 80, "s10": 10},
    )


def _cfg(**overrides: object) -> StrategyConfig:
    base = {
        "planner_mode": "priority",
        "allow_raids": True,
        "allow_galaxy_scan": True,
        "allow_colonize": False,
        "allow_research": False,
        "allow_shipyard": False,
        "allow_transport": False,
        "allow_multi_planet": True,
        "reserved_spy_slots": 0,
        "slot_yardstick_enabled": True,
        "harvest_floor_raid_share": 0.0,
        "harvest_floor_r_hi_share": 0.0,
        "recycle_min_res_per_hour": 0.0,
        "flight_page_cost_enabled": False,
    }
    base.update(overrides)
    return StrategyConfig(**base)


def _bootstrapped_econ(
    *,
    day_price: int = 3_000,
    night_price: int = 150_000,
    fleet_h: float = 10_000_000.0,
    vpc: float = 500.0,
    quiet_window: str = "00:00-08:00",
) -> dict[str, object]:
    day_stop_h = round(float(day_price) * vpc / fleet_h, 4)
    night_stop_h = round(float(night_price) * vpc / fleet_h, 4)
    return {
        "window_days": 7,
        "gates_used": 6,
        "fleet_res_per_run_hour": fleet_h,
        "views_per_check": vpc,
        "day_stop_hours": day_stop_h,
        "night_stop_hours": night_stop_h,
        "day_view_price_res": day_price,
        "night_view_price_res": night_price,
        "using_default_view_price": False,
        "quiet_bucket_window_utc": quiet_window,
        "gate_stops": [
            {"hour_utc": 15, "minute_utc": 900, "stop_hours": day_stop_h},
            {"hour_utc": 17, "minute_utc": 1020, "stop_hours": day_stop_h},
            {"hour_utc": 4, "minute_utc": 240, "stop_hours": night_stop_h},
            {"hour_utc": 6, "minute_utc": 360, "stop_hours": night_stop_h},
        ],
    }


def test_view_price_partition_thin_fallbacks_clamps_and_dynamic_repartition() -> None:
    anchor = datetime(2026, 11, 25, 22, 0, tzinfo=timezone.utc).timestamp()
    base = anchor - 50.0 * 3600.0
    page_samples = [
        (base, "b1", {"galaxy": 10.0}),
        (anchor - 10.0, "b1", {"galaxy": 2_010.0}),
    ]
    series_ts = [base + i * 60.0 for i in range(61)]  # 1.0 run hour
    loot = [(base, 12_000_000.0, 0.0)]  # full 1h overlap -> 12M res/run-h

    # Pre-bootstrap (< 3 resolved checks): 3,500 awake / 150,000 quiet, fallback views_per_check=500.
    two_gates = [
        (base + 1_000.0, "gate_detected"),
        (base + 1_540.0, "gate_cleared"),
        (base + 4_000.0, "gate_detected"),
        (base + 4_360.0, "gate_cleared"),
    ]
    pre = compute_page_cost_economics(page_samples, (), two_gates, series_ts, loot, {}, now_ts=anchor)
    assert pre["gates_used"] == 2
    assert pre["using_default_view_price"] is True
    assert pre["views_per_check"] == DEFAULT_VIEWS_PER_CHECK
    assert pre["day_view_price_res"] == DEFAULT_DAY_VIEW_PRICE_RES
    assert pre["night_view_price_res"] == DEFAULT_NIGHT_VIEW_PRICE_RES
    assert view_price_res_for_hour({"page_cost_economics": pre}, hour_utc=15) == 4_000
    assert view_price_res_for_hour({"page_cost_economics": pre}, hour_utc=3) == 150_000

    # >= 3 resolved checks, thin quiet bucket (< 2 quiet stops -> 6.0h fallback), floor >= 100 views_per_check.
    # Day bucket has 3 stops [0.10h, 0.15h, 0.20h] -> med 0.15h; quiet bucket has 1 stop -> 6.0h fallback.
    det1 = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc).timestamp()
    det2 = datetime(2026, 11, 24, 18, 0, tzinfo=timezone.utc).timestamp()
    det3 = datetime(2026, 11, 24, 21, 0, tzinfo=timezone.utc).timestamp()
    det4 = datetime(2026, 11, 25, 4, 0, tzinfo=timezone.utc).timestamp()
    gates_thin_night = [
        (det1, "gate_detected"),
        (det1 + 360.0, "gate_cleared"),  # 0.10h day
        (det2, "gate_detected"),
        (det2 + 540.0, "gate_cleared"),  # 0.15h day
        (det3, "gate_detected"),
        (det3 + 720.0, "gate_cleared"),  # 0.20h day
        (det4, "gate_detected"),
        (det4 + 28_800.0, "gate_cleared"),  # 8.0h night (only 1 sample -> fallback 6.0h)
    ]
    # Explicit small view counts -> floored at MIN_VIEWS_PER_CHECK (100.0).
    small_gv = {det1: 40, det2: 50, det3: 60, det4: 70}
    res_thin = compute_page_cost_economics(
        page_samples,
        (),
        gates_thin_night,
        series_ts,
        loot,
        {},
        now_ts=anchor,
        quiet_hours_utc="03:30-13:30",
        gate_galaxy_views=small_gv,
    )
    assert res_thin["gates_used"] == 4
    assert res_thin["views_per_check"] == MIN_VIEWS_PER_CHECK
    assert res_thin["day_stop_hours"] == DEFAULT_AWAKE_STOP_HOURS
    assert res_thin["night_stop_hours"] == DEFAULT_QUIET_STOP_HOURS
    # 12M * 0.15 / 100 = 18,000 day; 12M * 6.0 / 100 = 720,000 -> clamped MAX_VIEW_PRICE_RES (300,000).
    assert res_thin["day_view_price_res"] == 18_000
    assert res_thin["night_view_price_res"] == int(MAX_VIEW_PRICE_RES)

    # Low floor clamp [1,500] and rolling views_per_check median across inter-gate galaxy scans.
    tiny_loot = [(base - 600.0, 100_000.0, 0.0)]  # 100k res/h -> 100k * 0.15 / 500 = 30 -> clamped 1,500
    gscans = (
        [det1 + 400.0 + i for i in range(400)]
        + [det2 + 600.0 + i for i in range(600)]
        + [det3 + 800.0 + i for i in range(800)]
    )
    res_clamp = compute_page_cost_economics(
        page_samples,
        gscans,
        gates_thin_night,
        series_ts,
        tiny_loot,
        {},
        now_ts=anchor,
        quiet_hours_utc="03:30-13:30",
    )
    assert res_clamp["views_per_check"] == 600.0
    assert res_clamp["day_view_price_res"] == int(MIN_VIEW_PRICE_RES)

    # Operator updates quiet window dynamically: hour 10 transitions from quiet -> awake!
    vp_stats = {
        "page_cost_economics": _bootstrapped_econ(day_price=3_000, night_price=150_000, quiet_window="00:00-08:00")
    }
    assert view_price_res_for_hour(vp_stats, hour_utc=10, quiet_hours_utc="00:00-08:00") == 3_000
    assert view_price_res_for_hour(vp_stats, hour_utc=10, quiet_hours_utc="03:30-13:30") == 150_000
    assert extract_view_price_economics(vp_stats, hour_utc=10, quiet_hours_utc="03:30-13:30")["is_quiet_bucket"] is True


@pytest.mark.parametrize("clock_offset_days", [0, 365, -365])
def test_view_price_all_four_consumers_day_vs_night_and_clock_invariance(clock_offset_days: int) -> None:
    shift = timedelta(days=clock_offset_days)
    day_ts = (datetime(2026, 11, 25, 16, 0, tzinfo=timezone.utc) + shift).timestamp()
    night_ts = (datetime(2026, 11, 25, 5, 0, tzinfo=timezone.utc) + shift).timestamp()
    rs = {"page_cost_economics": _bootstrapped_econ(day_price=3_000, night_price=150_000, quiet_window="00:00-08:00")}
    cfg_day_night = SimpleNamespace(
        **{**_cfg().__dict__, "operator_quiet_hours_utc": "00:00-08:00", "recycle_hit_price_enabled": True}
    )

    # 1) RECYCLE 1-hit gate: 3k day vs 150k night (unmeasured allowed by day, held at night; event/tutorial exempt).
    en_d, p_d, q_d = resolve_recycle_view_price_gate(rs, cfg_day_night, now_ts=day_ts)
    en_n, p_n, q_n = resolve_recycle_view_price_gate(rs, cfg_day_night, now_ts=night_ts)
    assert (en_d, p_d, q_d) == (True, 3_000, False)
    assert (en_n, p_n, q_n) == (True, 150_000, True)
    assert should_reject_recycle_by_view_price(known_debris=2_900, view_price_res=p_d, is_quiet_bucket=q_d) is True
    assert should_reject_recycle_by_view_price(known_debris=3_100, view_price_res=p_d, is_quiet_bucket=q_d) is False
    assert should_reject_recycle_by_view_price(known_debris=0, view_price_res=p_d, is_quiet_bucket=q_d) is False
    assert should_reject_recycle_by_view_price(known_debris=100_000, view_price_res=p_n, is_quiet_bucket=q_n) is True
    assert should_reject_recycle_by_view_price(known_debris=0, view_price_res=p_n, is_quiet_bucket=q_n) is True
    assert should_reject_recycle_by_view_price(known_debris=200_000, view_price_res=p_n, is_quiet_bucket=q_n) is False
    assert (
        should_reject_recycle_by_view_price(known_debris=50_000, view_price_res=p_n, is_quiet_bucket=q_n, is_event=True)
        is False
    )

    # 2) SWEEP cadence: 400 * view_price_res(h) vs newly discovered loot, scaling + night deferral.
    cad_day = evaluate_sweep_view_price_cadence(rs, cfg_day_night, base_max_age_minutes=1440, now_ts=day_ts)
    cad_night = evaluate_sweep_view_price_cadence(rs, cfg_day_night, base_max_age_minutes=1440, now_ts=night_ts)
    assert cad_day["block_cost_res"] == 400 * 3_000
    assert cad_night["block_cost_res"] == 400 * 150_000
    assert should_defer_sweep_by_view_price(rs, cfg_day_night, base_max_age_minutes=1440, now_ts=day_ts)[0] is False
    assert should_defer_sweep_by_view_price(rs, cfg_day_night, base_max_age_minutes=1440, now_ts=night_ts)[0] is True
    assert int(cad_night["scaled_max_age_minutes"]) > int(cad_day["scaled_max_age_minutes"])  # type: ignore[arg-type]

    # View-price cadence never shortens configured base age (4320 -> >=4320; 10080 -> >=10080 across hours 0..23).
    cfg_4320 = _cfg(operator_quiet_hours_utc="03:30-13:30", galaxy_block_max_age_minutes=4320)
    cfg_10080 = _cfg(operator_quiet_hours_utc="03:30-13:30", galaxy_block_max_age_minutes=10080)
    for hr in range(24):
        c_4320 = evaluate_sweep_view_price_cadence(rs, cfg_4320, base_max_age_minutes=4320, hour_utc=hr)
        c_10080 = evaluate_sweep_view_price_cadence(rs, cfg_10080, base_max_age_minutes=10080, hour_utc=hr)
        assert int(c_4320["scaled_max_age_minutes"]) >= 4320  # type: ignore[arg-type]
        assert int(c_10080["scaled_max_age_minutes"]) >= 10080  # type: ignore[arg-type]

    # 3) Yellow ATTACK 1-hit gate in planner (<3k day, <150k night while >150k & Spacia run).
    assert (
        should_hold_yellow_raid_by_view_price(expected_loot=2_500, view_price_res=3_000, status_color="yellow") is True
    )
    assert (
        should_hold_yellow_raid_by_view_price(expected_loot=5_000, view_price_res=3_000, status_color="yellow") is False
    )
    assert (
        should_hold_yellow_raid_by_view_price(expected_loot=100_000, view_price_res=150_000, status_color="yellow")
        is True
    )
    assert (
        should_hold_yellow_raid_by_view_price(expected_loot=200_000, view_price_res=150_000, status_color="yellow")
        is False
    )
    assert should_hold_yellow_raid_by_view_price(expected_loot=1_000, view_price_res=150_000, is_spacia=True) is False

    targets = (
        {
            "coords": "02:380:13",
            "owner": "Spacia",
            "planet_name": "Spacia",
            "status_color": "inactive",
            "is_inactive": True,
            "is_spacia": True,
            "resources": {"pig_iron": 40_000, "metal": 40_000, "kryptonite": 40_000, "spice": 0},  # ~60k loot
            "ships": {},
            "defense": {},
            "spy_ts": night_ts - 300.0,
            "spy_fresh": True,
        },
        {
            "coords": "02:380:14",
            "owner": "SmallYellow",
            "planet_name": "SmallY",
            "status_color": "yellow",
            "is_inactive": True,
            "is_spacia": False,
            "resources": {"pig_iron": 30_000, "metal": 30_000, "kryptonite": 30_000, "spice": 0},  # ~45k < 150k
            "ships": {},
            "defense": {},
            "spy_ts": night_ts - 300.0,
            "spy_fresh": True,
        },
        {
            "coords": "02:380:15",
            "owner": "RichYellow",
            "planet_name": "RichY",
            "status_color": "yellow",
            "is_inactive": True,
            "is_spacia": False,
            "resources": {"pig_iron": 200_000, "metal": 200_000, "kryptonite": 200_000, "spice": 0},  # ~300k > 150k
            "ships": {},
            "defense": {},
            "spy_ts": night_ts - 300.0,
            "spy_fresh": True,
        },
    )
    st_night = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=night_ts,
        active_planet_id=101,
        planets=(_colony(),),
        researches={"r4": 8, "r5": 8, "r6": 8},
        raid_targets=targets,
        raid_stats=rs,
        speed_bonus={"fleet_speed": 1.0},
    )
    acts_night = [
        a for a in plan_actions(st_night, config=cfg_day_night, raid_stats=rs, now_ts=night_ts) if a.kind == "ATTACK"
    ]
    by_c = {str(a.target_name).split()[0]: a for a in acts_night}
    assert by_c["02:380:13"].executable_now is True  # Spacia unaffected
    assert by_c["02:380:14"].executable_now is False  # 45k < 150k held at night
    assert by_c["02:380:15"].executable_now is True  # 300k > 150k still launches at night

    # At day (3k/hit), 45k SmallYellow executes cleanly!
    st_day = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=day_ts,
        active_planet_id=101,
        planets=(_colony(),),
        researches={"r4": 8, "r5": 8, "r6": 8},
        raid_targets=targets,
        raid_stats=rs,
        speed_bonus={"fleet_speed": 1.0},
    )
    acts_day = [
        a for a in plan_actions(st_day, config=cfg_day_night, raid_stats=rs, now_ts=day_ts) if a.kind == "ATTACK"
    ]
    by_c_day = {str(a.target_name).split()[0]: a for a in acts_day}
    assert by_c_day["02:380:14"].executable_now is True

    # 4) Discovery pace: 0-hit internalFleet ungated; spy_via_galaxy_bar=True gates on >= 2 * view_price_res(h).
    assert (
        should_skip_discovery_probe_by_view_price(expected_loot=1_000, view_price_res=150_000, spy_via_galaxy_bar=False)
        is False
    )
    assert (
        should_skip_discovery_probe_by_view_price(expected_loot=5_900, view_price_res=3_000, spy_via_galaxy_bar=True)
        is True
    )
    assert (
        should_skip_discovery_probe_by_view_price(expected_loot=6_000, view_price_res=3_000, spy_via_galaxy_bar=True)
        is False
    )
    assert (
        should_skip_discovery_probe_by_view_price(
            expected_loot=299_000, view_price_res=150_000, spy_via_galaxy_bar=True
        )
        is True
    )
    assert (
        should_skip_discovery_probe_by_view_price(
            expected_loot=300_000, view_price_res=150_000, spy_via_galaxy_bar=True
        )
        is False
    )

    # Seed 5 low-stock spied yellows so empirical unspied yellow prior = 3,000 (< 6,000 = 2*3,000 day gate),
    # while unspied Spacia keeps high prior (> 6,000) -> bar mode gates unspied yellow but internalFleet keeps it.
    low_spied_yellows = tuple(
        {
            "coords": f"02:381:{i:02d}",
            "owner": f"LowY{i}",
            "planet_name": f"LowP{i}",
            "status_color": "yellow",
            "is_inactive": True,
            "is_spacia": False,
            "resources": {"pig_iron": 6_000, "metal": 0, "kryptonite": 0, "spice": 0},
            "ships": {},
            "defense": {},
            "last_spied_ts": day_ts - 600.0,
            "spy_ts": day_ts - 600.0,
            "spy_fresh": True,
        }
        for i in range(1, 6)
    )
    unspied = low_spied_yellows + (
        {
            "coords": "02:380:16",
            "owner": "UnknownYellow",
            "planet_name": "LowUnspiedY",
            "status_color": "yellow",
            "is_inactive": True,
            "is_spacia": False,
            "last_scanned_ts": day_ts - 600.0,
        },
        {
            "coords": "02:380:17",
            "owner": "Spacia",
            "planet_name": "Spacia",
            "status_color": "inactive",
            "is_inactive": True,
            "is_spacia": True,
            "last_scanned_ts": day_ts - 600.0,
        },
    )
    st_disc = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=day_ts,
        active_planet_id=101,
        planets=(_colony(),),
        researches={"r4": 8, "r5": 8, "r6": 8},
        raid_targets=unspied,
        raid_stats=rs,
        speed_bonus={"fleet_speed": 1.0},
    )
    cfg_bar = SimpleNamespace(
        **{**_cfg().__dict__, "spy_via_galaxy_bar": True, "operator_quiet_hours_utc": "00:00-08:00"}
    )
    cfg_internal = SimpleNamespace(
        **{**_cfg().__dict__, "spy_via_galaxy_bar": False, "operator_quiet_hours_utc": "00:00-08:00"}
    )
    spies_bar = [
        str(a.target_name).split()[0]
        for a in plan_actions(st_disc, config=cfg_bar, raid_stats=rs, now_ts=day_ts)
        if a.kind == "SPY"
    ]
    spies_int = [
        str(a.target_name).split()[0]
        for a in plan_actions(st_disc, config=cfg_internal, raid_stats=rs, now_ts=day_ts)
        if a.kind == "SPY"
    ]
    assert "02:380:16" not in spies_bar and "02:380:17" in spies_bar
    assert "02:380:16" in spies_int and "02:380:17" in spies_int
