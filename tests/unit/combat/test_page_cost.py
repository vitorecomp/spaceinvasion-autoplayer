"""Unit and planner tests for rolling 7-day flight page-cost economics and non-event RECYCLE gate."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from backend.combat.slot_yardstick import summarize_slot_yardstick
from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.core.page_cost import (
    DEFAULT_PAGE_PRICE_RES,
    MAX_PAGE_PRICE_RES,
    MIN_PAGE_PRICE_RES,
    compute_page_cost_economics,
    extract_attack_page_cost_params,
    should_hold_attack_by_page_cost,
    should_reject_recycle_by_page_cost,
)
from backend.planner.heuristics import plan_actions
from backend.planner.plan_eval_fleet import hold_labels
from backend.runtime.bridge._helpers_validation import validate_config_patch

_BERLIN = ZoneInfo("Europe/Berlin")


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
        ships={"s11": 20, "s3": 10, "s10": 5},
    )


def _cfg(**overrides: object) -> StrategyConfig:
    base = {
        "planner_mode": "priority",
        "allow_raids": True,
        "allow_galaxy_scan": False,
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
        "flight_page_cost_enabled": True,
    }
    base.update(overrides)
    return StrategyConfig(**base)


def _debris(coords: str, *, known: int) -> dict[str, object]:
    if known > 0:
        return {
            "coords": coords,
            "owner": "",
            "planet_name": "",
            "status_color": "free",
            "is_inactive": False,
            "is_spacia": False,
            "has_debris": True,
            "debris": {"pig_iron": known, "metal": 0, "kryptonite": 0, "spice": 0},
        }
    return {
        "coords": coords,
        "owner": "",
        "planet_name": "",
        "status_color": "free",
        "is_inactive": False,
        "is_spacia": False,
        "has_debris": True,
    }


def _econ_payload(*, gates_used: int = 4, page_price_res: int = 4000, est_rec: float = 6.5) -> dict[str, object]:
    return {
        "window_days": 7,
        "gates_used": gates_used,
        "median_stop_hours": 1.65,
        "pages_per_gate": 2900.0,
        "fleet_res_per_run_hour": 7_000_000.0,
        "raw_page_price_res": float(page_price_res),
        "page_price_res": page_price_res,
        "using_default_price": gates_used < 3,
        "est_pages": {"RECYCLE": est_rec, "ATTACK": 6.5, "TRANSPORT": 5.6, "SPY": 5.6},
        "sample_flights": {"RECYCLE": 50, "ATTACK": 30, "TRANSPORT": 100, "SPY": 40},
        "sample_pages": {"RECYCLE": 50 * est_rec, "ATTACK": 195.0, "TRANSPORT": 560.0, "SPY": 224.0},
    }


def test_compute_page_cost_economics_gates_clamp_and_boot_resets() -> None:
    base_ts = 1_795_000_000.0
    page_samples = [
        (base_ts, "boot-a", {"recycle": 10.0, "attack": 5.0}),
        (base_ts + 3600.0, "boot-a", {"recycle": 23.0, "attack": 11.0, "galaxy": 100.0}),
        # Process restart resets counters in boot-b -> full counters count as new pages!
        (base_ts + 7200.0, "boot-b", {"recycle": 13.0, "attack": 7.0, "galaxy": 200.0}),
        (base_ts + 10_800.0, "boot-b", {"recycle": 26.0, "attack": 17.0, "galaxy": 2_900.0}),
    ]
    # 10 hours of running minutes (100s steps -> 30 steps = 3000s ... use 60s steps across 10h? Use 360 steps? 60 steps = 1h).
    series_ts = [base_ts + i * 60.0 for i in range(61)]  # 1.0 running hour
    loot = [(base_ts - 600.0, 5_000_000.0, 2_000_000.0)]  # 7M / 1h = 7M res/h
    act_counts = {"RECYCLE": 6, "ATTACK": 4, "TRANSPORT": 2, "SPY": 0}  # TRANSPORT < 3 -> None

    # Fewer than 3 gates -> default 4000 res/page.
    two_gates = [
        (base_ts + 100.0, "gate_detected"),
        (base_ts + 100.0 + 5400.0, "gate_cleared"),
        (base_ts + 6000.0, "gate_detected"),
        (base_ts + 6000.0 + 5400.0, "gate_cleared"),
    ]
    res_2 = compute_page_cost_economics(
        page_samples, (), two_gates, series_ts, loot, act_counts, now_ts=base_ts + 14_400.0
    )
    assert res_2["gates_used"] == 2
    assert res_2["using_default_price"] is True
    assert res_2["page_price_res"] == int(DEFAULT_PAGE_PRICE_RES)
    assert res_2["est_pages"]["RECYCLE"] == 6.5  # (13 + 13 + 13) / 6
    assert res_2["est_pages"]["ATTACK"] == 5.75  # (6 + 7 + 10) / 4
    assert res_2["est_pages"]["TRANSPORT"] is None  # < 3 flights

    # 3 gates (1.5h each) across 3000 total pages (~1500/span) -> 7M * 1.5 / 1500 = 7000 res/page.
    three_gates = [
        *two_gates,
        (base_ts + 8000.0, "gate_detected"),
        (base_ts + 8000.0 + 5400.0, "gate_cleared"),
    ]
    res_3 = compute_page_cost_economics(
        page_samples, (), three_gates, series_ts, loot, act_counts, now_ts=base_ts + 14_400.0
    )
    assert res_3["gates_used"] == 3
    assert res_3["using_default_price"] is False
    assert res_3["median_stop_hours"] == 1.5
    assert int(MIN_PAGE_PRICE_RES) <= res_3["page_price_res"] <= int(MAX_PAGE_PRICE_RES)

    # Low & high clamping [1500, 12000].
    tiny_loot = [(base_ts - 600.0, 1_000.0, 0.0)]
    huge_loot = [(base_ts - 600.0, 500_000_000.0, 0.0)]
    assert compute_page_cost_economics(
        page_samples, (), three_gates, series_ts, tiny_loot, act_counts, now_ts=base_ts + 14_400.0
    )["page_price_res"] == int(MIN_PAGE_PRICE_RES)
    assert compute_page_cost_economics(
        page_samples, (), three_gates, series_ts, huge_loot, act_counts, now_ts=base_ts + 14_400.0
    )["page_price_res"] == int(MAX_PAGE_PRICE_RES)


def test_should_reject_recycle_by_page_cost_rules() -> None:
    assert should_reject_recycle_by_page_cost(known_debris=20_000, exp_rubble=20_000, threshold_res=26_000.0) is True
    assert should_reject_recycle_by_page_cost(known_debris=30_000, exp_rubble=30_000, threshold_res=26_000.0) is False
    # Unknown-amount keeps today's handling (never rejected by page cost).
    assert should_reject_recycle_by_page_cost(known_debris=0, exp_rubble=12_000, threshold_res=26_000.0) is False
    # Rubblefields event & tutorial exempt.
    assert (
        should_reject_recycle_by_page_cost(
            known_debris=20_000, exp_rubble=20_000, threshold_res=26_000.0, is_event=True
        )
        is False
    )
    assert (
        should_reject_recycle_by_page_cost(
            known_debris=20_000, exp_rubble=20_000, threshold_res=26_000.0, is_tutorial=True
        )
        is False
    )


def test_planner_rejects_small_known_recycle_preserves_unknown_and_avoids_double_counting() -> None:
    now_ts = datetime(2026, 11, 25, 12, 0, tzinfo=_BERLIN).timestamp()
    p1 = _colony()
    targets = (
        _debris("02:380:13", known=40_000),  # passes both floor (20k/h) & page cost (26k)
        _debris("02:380:14", known=18_000),  # close & fast (>= 20k/h? check below; < 26k page cost)
        _debris("02:100:05", known=80_000),  # distant slow (< 20k/h floor, >= 26k page cost)
        _debris("02:380:15", known=0),  # unknown-amount keeps today's handling
    )
    # Use r_hi = 100_000 -> floor with 0.10 = 10,000 res/h:
    # 02:380:14 (18k, 1.38h RT -> ~13k res/h >= 10k floor, rejected ONLY by page_cost < 26k)
    # 02:100:05 (80k, distant -> ~4k res/h < 10k floor, rejected ONLY by floor)
    rs = {
        "page_cost_economics": _econ_payload(gates_used=4, page_price_res=4000, est_rec=6.5),
        "slot_yardstick_history": {
            "empire": {"hi_count_24h": 12, "hi_rt_count": 12, "hi_mean_rt_h": 1.0, "r_hi": 100_000.0, "r_hi_count": 12},
            "by_planet": {
                "101": {"hi_count_24h": 12, "hi_rt_count": 12, "hi_mean_rt_h": 1.0, "r_hi": 100_000.0, "r_hi_count": 12}
            },
            "recent_classes": [],
        },
    }
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now_ts,
        active_planet_id=101,
        planets=(p1,),
        researches={"r4": 8, "r5": 8, "r6": 8, "r15": 0},
        raid_targets=targets,
        raid_stats=rs,
    )
    cfg_both = _cfg(harvest_floor_r_hi_share=0.10, flight_page_cost_enabled=True)
    acts = plan_actions(st, config=cfg_both, now_ts=now_ts)
    rec_names = [a.target_name for a in acts if a.kind == "RECYCLE"]
    assert any("02:380:13" in t for t in rec_names)
    assert any("02:380:15" in t for t in rec_names)  # unknown debris untouched!
    assert not any("02:380:14" in t for t in rec_names)  # caught by page_cost!
    assert not any("02:100:05" in t for t in rec_names)  # caught by floor!

    snap = summarize_slot_yardstick(st, cfg_both)
    assert snap.page_cost_enabled is True
    assert snap.page_price_res == 4000
    assert snap.recycle_page_cost_threshold_res == 26000
    assert snap.rejected_by_floor == {"RECYCLE": 1, "ATTACK": 0, "TRANSPORT": 0, "SPY": 0}
    assert snap.rejected_by_page_cost == {"RECYCLE": 1, "ATTACK": 0, "TRANSPORT": 0, "SPY": 0}
    assert snap.pages_saved_per_hour_est > 0.0

    # Turning off flight_page_cost_enabled restores 02:380:14 cleanly.
    acts_off = plan_actions(
        st, config=_cfg(harvest_floor_r_hi_share=0.10, flight_page_cost_enabled=False), now_ts=now_ts
    )
    assert any("02:380:14" in a.target_name for a in acts_off if a.kind == "RECYCLE")


def test_rubblefields_event_exempts_small_clear_from_page_cost_and_validates_setting() -> None:
    now_ts = datetime(2026, 11, 28, 12, 0, tzinfo=_BERLIN).timestamp()
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now_ts,
        active_planet_id=101,
        planets=(_colony(),),
        researches={"r4": 8, "r5": 8, "r6": 8, "r15": 0},
        raid_targets=(_debris("02:380:14", known=18_000),),
        raid_stats={
            "page_cost_economics": _econ_payload(gates_used=4, page_price_res=4000, est_rec=6.5),
            "event_calendar": {
                "active_event": "rubblefields",
                "entries": [
                    {
                        "slug": "rubblefields",
                        "name": "Rubblefields",
                        "start_date": "2026-11-27",
                        "end_date": "2026-12-03",
                        "active": True,
                    }
                ],
            },
            "space_pass_status": {
                "read_ts": now_ts,
                "tasks": [{"name": "Recycle 100 full rubblefields", "done": 10, "goal": 100, "free_collected": False}],
            },
        },
    )
    acts = plan_actions(st, config=_cfg(flight_page_cost_enabled=True), now_ts=now_ts)
    recs = [a for a in acts if a.kind == "RECYCLE" and a.reason.startswith("Rubblefields event:")]
    assert len(recs) == 1
    assert summarize_slot_yardstick(st, _cfg()).rejected_by_page_cost["RECYCLE"] == 0

    validate_config_patch({"flight_page_cost_enabled": False})
    with pytest.raises(Exception):
        validate_config_patch({"flight_page_cost_enabled": "yes"})


def test_attack_page_cost_params_and_hold_rule() -> None:
    econ = _econ_payload(gates_used=4, page_price_res=2_000, est_rec=6.5)
    econ["est_pages"]["ATTACK"] = 6.5  # type: ignore[index]
    stats = {"page_cost_economics": econ}

    assert extract_attack_page_cost_params(stats, _cfg(flight_page_cost_enabled=True)) == (True, 2_000.0, 6.5, 13_000.0)
    assert extract_attack_page_cost_params(stats, _cfg(flight_page_cost_enabled=False)) == (False, 2_000.0, 6.5, 0.0)

    econ_sparse = _econ_payload(gates_used=4, page_price_res=2_000, est_rec=6.5)
    econ_sparse["est_pages"]["ATTACK"] = None  # type: ignore[index]
    assert extract_attack_page_cost_params({"page_cost_economics": econ_sparse}, _cfg()) == (
        True,
        2_000.0,
        None,
        0.0,
    )

    assert should_hold_attack_by_page_cost(expected_loot=12_999, threshold_res=13_000.0) is True
    assert should_hold_attack_by_page_cost(expected_loot=13_000, threshold_res=13_000.0) is False
    assert should_hold_attack_by_page_cost(expected_loot=6_000, threshold_res=13_000.0, has_known_stock=False) is False
    assert should_hold_attack_by_page_cost(expected_loot=6_000, threshold_res=13_000.0, is_tutorial=True) is False


def test_planner_holds_low_loot_attack_by_page_cost_preserves_unscouted_and_toggle() -> None:
    now_ts = datetime(2026, 11, 25, 12, 0, tzinfo=_BERLIN).timestamp()
    econ = _econ_payload(gates_used=4, page_price_res=2_000, est_rec=6.5)
    econ["est_pages"]["ATTACK"] = 6.5  # type: ignore[index] -> 13,000 threshold
    raid_stats = {"page_cost_economics": econ}
    targets = (
        {
            "coords": "02:380:14",
            "owner": "Spacia",
            "planet_name": "Spacia",
            "status_color": "inactive",
            "is_inactive": True,
            "is_spacia": True,
            "resources": {"pig_iron": 6_000, "metal": 6_000, "kryptonite": 6_000, "spice": 0},  # ~9,000 loot
            "ships": {},
            "defense": {},
            "spy_ts": now_ts - 300.0,
            "spy_fresh": True,
        },
        {
            "coords": "02:380:15",
            "owner": "Spacia",
            "planet_name": "Spacia",
            "status_color": "inactive",
            "is_inactive": True,
            "is_spacia": True,
            "resources": {"pig_iron": 15_000, "metal": 15_000, "kryptonite": 15_000, "spice": 0},  # ~22,500 loot
            "ships": {},
            "defense": {},
            "spy_ts": now_ts - 300.0,
            "spy_fresh": True,
        },
        {
            "coords": "02:380:16",
            "owner": "Yellow",
            "planet_name": "Unscouted",
            "status_color": "inactive",
            "is_inactive": True,
            "is_spacia": False,
        },
    )
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now_ts,
        active_planet_id=101,
        planets=(_colony(),),
        researches={"r4": 8, "r5": 8, "r6": 8},
        raid_targets=targets,
        raid_stats=raid_stats,
        speed_bonus={"fleet_speed": 1.0},
    )

    acts = [a for a in plan_actions(st, config=_cfg(), raid_stats=raid_stats, now_ts=now_ts) if a.kind == "ATTACK"]
    by_coord = {str(a.target_name).split()[0]: a for a in acts}
    assert by_coord["02:380:14"].executable_now is False
    assert hold_labels(by_coord["02:380:14"].reason) == ["expected loot below page cost"]
    assert "below 13,000 page cost" in by_coord["02:380:14"].reason
    assert by_coord["02:380:15"].executable_now is True
    assert "02:380:16" not in by_coord

    acts_off = [
        a
        for a in plan_actions(st, config=_cfg(flight_page_cost_enabled=False), raid_stats=raid_stats, now_ts=now_ts)
        if a.kind == "ATTACK"
    ]
    by_coord_off = {str(a.target_name).split()[0]: a for a in acts_off}
    assert by_coord_off["02:380:14"].executable_now is True
