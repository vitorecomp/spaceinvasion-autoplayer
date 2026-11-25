"""Unit & planner tests for `galaxy-budget-1`: settings, day/night hit-price gate, ±365d invariance, and counters."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from backend.combat.slot_yardstick import summarize_slot_yardstick
from backend.core.config import StrategyConfig
from backend.core.galaxy_budget import (
    GALAXY_HIT_DAY_PRICE_RES,
    GALAXY_HIT_NIGHT_PRICE_RES,
    extract_operator_quiet_hours_utc,
    is_utc_quiet_hours_active,
    resolve_recycle_galaxy_hit_price_res,
    should_reject_recycle_by_galaxy_hit_price,
)
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.core.page_purpose import (
    PAGE_LEDGER,
    RANK_ACTION,
    RANK_PAGE_KIND,
    galaxy_views_snapshot,
    note_galaxy_views,
    page_purpose,
    total_galaxy_views,
)
from backend.planner.heuristics import plan_actions
from backend.runtime.bridge._helpers_validation import validate_config_patch
from scripts._mission_scoreboard_metrics import galaxy_views_for_period
from scripts._plan_outcomes_metrics import PageSample, Period, parse_utc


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
        ships={"s11": 30, "s3": 10, "s10": 5},
    )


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


def test_config_defaults_and_strict_bool_validation() -> None:
    cfg = StrategyConfig()
    assert cfg.spy_via_galaxy_bar is False
    assert cfg.recycle_hit_price_enabled is True
    assert validate_config_patch({"spy_via_galaxy_bar": True, "recycle_hit_price_enabled": False}) is None
    for bad in ("yes", 1, "false", None):
        with pytest.raises(Exception):
            validate_config_patch({"spy_via_galaxy_bar": bad})
        with pytest.raises(Exception):
            validate_config_patch({"recycle_hit_price_enabled": bad})


def test_quiet_hours_and_hit_price_gate_pure_rules() -> None:
    day_ts = datetime(2026, 11, 25, 14, 0, tzinfo=timezone.utc).timestamp()
    night_ts = datetime(2026, 11, 25, 3, 30, tzinfo=timezone.utc).timestamp()

    assert extract_operator_quiet_hours_utc(StrategyConfig()) == ""
    assert extract_operator_quiet_hours_utc(StrategyConfig(operator_quiet_hours_utc=" 01:00-07:00 ")) == ("01:00-07:00")
    assert is_utc_quiet_hours_active("01:00-07:00", now_ts=None) is False
    assert is_utc_quiet_hours_active("01:00-07:00", now_ts=0.0) is False
    assert is_utc_quiet_hours_active("", now_ts=night_ts) is False
    assert is_utc_quiet_hours_active("01:00-07:00", now_ts=day_ts) is False
    assert is_utc_quiet_hours_active("01:00-07:00", now_ts=night_ts) is True
    assert is_utc_quiet_hours_active("22:00-06:00", now_ts=night_ts) is True
    assert is_utc_quiet_hours_active("22:00-06:00", now_ts=day_ts) is False

    cfg_q = StrategyConfig(operator_quiet_hours_utc="01:00-07:00", recycle_hit_price_enabled=True)
    assert resolve_recycle_galaxy_hit_price_res(cfg_q, now_ts=day_ts) == (True, GALAXY_HIT_DAY_PRICE_RES, False)
    assert resolve_recycle_galaxy_hit_price_res(cfg_q, now_ts=night_ts) == (True, GALAXY_HIT_NIGHT_PRICE_RES, True)
    cfg_off = StrategyConfig(operator_quiet_hours_utc="01:00-07:00", recycle_hit_price_enabled=False)
    assert resolve_recycle_galaxy_hit_price_res(cfg_off, now_ts=night_ts) == (False, 0.0, True)

    assert (
        should_reject_recycle_by_galaxy_hit_price(
            known_debris=3_999, exp_rubble=3_999, hit_price_res=4_000.0, is_night=False
        )
        is True
    )
    assert (
        should_reject_recycle_by_galaxy_hit_price(
            known_debris=4_000, exp_rubble=4_000, hit_price_res=4_000.0, is_night=False
        )
        is False
    )
    assert (
        should_reject_recycle_by_galaxy_hit_price(known_debris=0, exp_rubble=0, hit_price_res=4_000.0, is_night=False)
        is False
    )
    assert (
        should_reject_recycle_by_galaxy_hit_price(known_debris=0, exp_rubble=0, hit_price_res=150_000.0, is_night=True)
        is True
    )
    assert (
        should_reject_recycle_by_galaxy_hit_price(
            known_debris=100_000, exp_rubble=100_000, hit_price_res=150_000.0, is_night=True, is_event=True
        )
        is False
    )


def test_planner_holds_day_night_recycles_exempts_event_and_is_365d_invariant() -> None:
    day_ts = datetime(2026, 11, 25, 14, 0, tzinfo=timezone.utc).timestamp()
    night_ts = datetime(2026, 11, 25, 3, 30, tzinfo=timezone.utc).timestamp()

    targets = (
        _debris("02:380:13", known=2_500),  # below day 4k hit price
        _debris("02:380:14", known=40_000),  # passes day >=4k, held during night <150k
        _debris("02:380:15", known=0),  # unknown: passes day, held during night
        _debris("02:380:16", known=200_000),  # passes both day & night (>=150k)
    )
    base_kw: dict[str, object] = {
        "planner_mode": "priority",
        "allow_raids": True,
        "allow_galaxy_scan": False,
        "allow_colonize": False,
        "allow_research": False,
        "allow_shipyard": False,
        "allow_transport": False,
        "reserved_spy_slots": 0,
        "slot_yardstick_enabled": False,
        "harvest_floor_raid_share": 0.0,
        "harvest_floor_r_hi_share": 0.0,
        "recycle_min_res_per_hour": 0.0,
        "flight_page_cost_enabled": False,
        "operator_quiet_hours_utc": "01:00-07:00",
    }
    cfg_on = StrategyConfig(**base_kw, recycle_hit_price_enabled=True)  # type: ignore[arg-type]
    cfg_off = StrategyConfig(**base_kw, recycle_hit_price_enabled=False)  # type: ignore[arg-type]

    def _state(ts_val: float, *, with_event: bool = False) -> GameState:
        rs: dict[str, object] = {}
        if with_event:
            rs = {
                "event_calendar": {
                    "active_event": "rubblefields",
                    "entries": [
                        {
                            "slug": "rubblefields",
                            "name": "Rubblefields",
                            "start_date": "2026-11-24",
                            "end_date": "2026-11-28",
                            "active": True,
                        }
                    ],
                },
                "space_pass_status": {
                    "read_ts": ts_val,
                    "tasks": [
                        {"name": "Recycle 100 full rubblefields", "done": 1, "goal": 100, "free_collected": False}
                    ],
                },
            }
        return GameState(
            universe_id=31,
            user_id=1,
            nickname="Cmdr",
            timestamp=ts_val,
            active_planet_id=101,
            planets=(_colony(),),
            researches={"r4": 8, "r5": 8, "r6": 8, "r15": 0},
            raid_targets=targets,
            raid_stats=rs,
        )

    day_rec = {
        a.target_name.split()[-1]
        for a in plan_actions(_state(day_ts), config=cfg_on, now_ts=day_ts)
        if a.kind == "RECYCLE"
    }
    assert day_rec == {"02:380:14", "02:380:15", "02:380:16"}

    night_rec = {
        a.target_name.split()[-1]
        for a in plan_actions(_state(night_ts), config=cfg_on, now_ts=night_ts)
        if a.kind == "RECYCLE"
    }
    assert night_rec == {"02:380:16"}
    assert summarize_slot_yardstick(_state(night_ts), cfg_on).rejected_by_page_cost["RECYCLE"] == 3

    night_off = {
        a.target_name.split()[-1]
        for a in plan_actions(_state(night_ts), config=cfg_off, now_ts=night_ts)
        if a.kind == "RECYCLE"
    }
    assert night_off == {"02:380:13", "02:380:14", "02:380:15", "02:380:16"}

    # Rubblefields event bypasses night hit-price hold for single-flight clears.
    ev_acts = [
        a
        for a in plan_actions(_state(night_ts, with_event=True), config=cfg_on, now_ts=night_ts)
        if a.kind == "RECYCLE"
    ]
    assert any(a.reason.startswith("Rubblefields event:") for a in ev_acts)

    # ±365d clock shift invariance (planner never reads wall clock).
    for delta in (-365 * 86_400.0, 0.0, 365 * 86_400.0):
        shifted = {
            a.target_name.split()[-1]
            for a in plan_actions(_state(night_ts + delta), config=cfg_on, now_ts=night_ts + delta)
            if a.kind == "RECYCLE"
        }
        assert shifted == night_rec


def test_galaxy_views_counter_and_scoreboard_breakdown() -> None:
    PAGE_LEDGER.reset()
    try:
        with page_purpose("galaxy", rank=RANK_PAGE_KIND):
            note_galaxy_views(2)
            with page_purpose("ATTACK", rank=RANK_ACTION):
                note_galaxy_views(1)
        with page_purpose("RECYCLE", rank=RANK_ACTION):
            note_galaxy_views(1)
        with page_purpose("alien", rank=RANK_ACTION):
            note_galaxy_views(1)
        assert total_galaxy_views() == 5
        snap = galaxy_views_snapshot()
        assert snap == {"total": 5, "by_purpose": {"galaxy": 2, "alien": 1, "attack": 1, "recycle": 1}}
    finally:
        PAGE_LEDGER.reset()

    d0 = parse_utc("2026-11-25T00:00:00Z")
    period = Period("2026-11-25", d0, d0 + 86_400.0)
    samples: list[PageSample] = [
        (d0 + 60.0, "b1", {"galaxy": 10, "scan_galaxy": 5, "attack": 4, "recycle": 6}),
        (d0 + 3600.0, "b1", {"galaxy": 30, "scan_galaxy": 5, "attack": 7, "recycle": 10, "alien": 2}),
        (d0 + 7200.0, "b2", {"auto_sweep": 12, "attack": 2, "spy": 1}),
    ]
    summary = galaxy_views_for_period(samples, period)
    assert summary["has_galaxy_views_ledger"] is True
    assert summary["total"] == pytest.approx(29.0 + 15.0)
    assert summary["non_sweep_total"] == pytest.approx(12.0)
    assert summary["by_kind"] == {"sweep": 32.0, "attack": 5.0, "recycle": 4.0, "alien": 2.0, "spy": 1.0}
