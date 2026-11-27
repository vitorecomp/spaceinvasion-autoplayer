"""Planner unit tests for harvest floor, 24h outbound cap, and Rubblefields event mode."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from backend.combat.flight import estimate_fleet_flight_seconds
from backend.combat.harvest_floor import MAX_RECYCLE_OUTBOUND_SECONDS
from backend.combat.slot_yardstick import summarize_slot_yardstick
from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, QueueJob, Resources
from backend.planner.heuristics import plan_actions
from backend.planner.provenance import PLAN_TAG_EVENT_RUBBLE, classify_plan_reason
from backend.runtime.bridge._helpers_validation import validate_config_patch

_BERLIN = ZoneInfo("Europe/Berlin")


def _berlin_ts(year: int, month: int, day: int, hour: int = 12) -> float:
    return datetime(year, month, day, hour, 0, tzinfo=_BERLIN).timestamp()


def _colony(
    pid: int,
    coords: str,
    *,
    b10: int = 9,
    lab: int = 0,
    ships: dict[str, int] | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"Colony-{pid}",
        coords=coords,
        temperature=20,
        fields_used=60,
        fields_max=300,
        energy=EnergyBalance(5_000, 4_000),
        planet_type="normal",
        buildings={"b1": 15, "b2": 15, "b3": 15, "b4": 10, "b7": lab, "b8": 5, "b9": 12, "b10": b10},
        resources=Resources(0, 1_000_000, 1_000_000, 1_000_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        ships=dict(ships or {"s11": 20}),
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
        "max_planets": 2,
        "slot_yardstick_enabled": True,
        "slot_reserve_sigma": 2.0,
        "harvest_floor_raid_share": 0.0,
        "recycle_min_res_per_hour": 0.0,
    }
    base.update(overrides)
    return StrategyConfig(**base)


def _debris(coords: str, pig: int, met: int = 0) -> dict[str, object]:
    return {
        "coords": coords,
        "owner": "",
        "planet_name": "",
        "status_color": "free",
        "is_inactive": False,
        "is_spacia": False,
        "has_debris": True,
        "debris": {"pig_iron": pig, "metal": met, "kryptonite": 0, "spice": 0},
    }


def _history(pid: int, *, l_hi: float = 0.5, r_hi: float = 200_000.0) -> dict[str, object]:
    hi_cnt = max(5, round(l_hi * 24.0))
    entry = {
        "hi_count_24h": hi_cnt,
        "hi_rt_count": hi_cnt,
        "hi_mean_rt_h": 1.0,
        "r_hi": r_hi,
        "r_hi_count": hi_cnt,
        "raid_r_hi": r_hi,
        "raid_r_hi_count": hi_cnt,
    }
    return {"empire": dict(entry), "by_planet": {str(pid): dict(entry)}, "recent_classes": []}


def _rubble_stats(
    *,
    active_slug: str = "rubblefields",
    sp_done: int = 0,
    goal: int = 100,
    free_collected: bool = False,
    clears_since_sp: int = 0,
    sp_read_ts: float = 1_795_000_000.0,
    r_hi: float = 200_000.0,
    l_hi: float = 0.5,
) -> dict[str, object]:
    return {
        "slot_yardstick_history": _history(101, l_hi=l_hi, r_hi=r_hi),
        "event_calendar": {
            "active_event": active_slug,
            "entries": [
                {
                    "slug": active_slug,
                    "name": active_slug.title(),
                    "start_date": "2026-11-27",
                    "end_date": "2026-12-03",
                    "active": True,
                }
            ],
        },
        "space_pass_status": {
            "read_ts": sp_read_ts,
            "tasks": [
                {
                    "name": "Recycle 100 full rubblefields",
                    "period": "27. -> 3. December",
                    "done": sp_done,
                    "goal": goal,
                    "free_collected": free_collected,
                }
            ],
        },
        "rubble_event_progress": {
            "clears_since_space_pass_read": clears_since_sp,
            "clears_in_window": sp_done + clears_since_sp,
        },
    }


def test_derived_harvest_floor_defaults_off_and_rejects_when_enabled() -> None:
    p1 = _colony(101, "02:380:12", ships={"s11": 20})
    targets = (
        _debris("02:380:13", pig=200_000, met=100_000),  # fast nearby (> 100k res/h)
        _debris("02:100:05", pig=30_000, met=18_000),  # slow distant (< 10k res/h < 0.10 * 200k)
    )
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=1_700_000_000.0,
        active_planet_id=101,
        planets=(p1,),
        researches={"r4": 8, "r5": 8, "r6": 8, "r15": 0},
        raid_targets=targets,
        raid_stats={"slot_yardstick_history": _history(101, r_hi=200_000.0)},
    )
    # Default harvest_floor_r_hi_share=0.0 leaves both fields open.
    default_cfg = _cfg()
    assert default_cfg.harvest_floor_r_hi_share == 0.0
    acts_off = plan_actions(st, config=default_cfg, now_ts=1_700_000_000.0)
    assert len([a for a in acts_off if a.kind == "RECYCLE"]) == 2
    assert summarize_slot_yardstick(st, default_cfg).harvest_floor_rejected_count == 0

    # Enabling harvest_floor_r_hi_share=0.10 (floor=20,000 res/h) keeps close field, drops slow distant one.
    on_cfg = _cfg(harvest_floor_r_hi_share=0.10)
    acts = plan_actions(st, config=on_cfg, now_ts=1_700_000_000.0)
    recycles = [a for a in acts if a.kind == "RECYCLE"]
    assert len(recycles) == 1
    assert "02:380:13" in recycles[0].target_name

    snap = summarize_slot_yardstick(st, on_cfg)
    assert snap.harvest_floor_r_hi_share == 0.10
    assert snap.harvest_floor_rejected_count == 1
    assert snap.harvest_floor_rejected_value_per_day > 0.0


def test_24h_outbound_cap_enforced_in_and_out_of_event(monkeypatch: pytest.MonkeyPatch) -> None:
    p1 = _colony(101, "01:001:01", ships={"s11": 20})
    far_coords = "01:400:15"
    near_coords = "01:002:01"
    real_est = estimate_fleet_flight_seconds

    def _mock_flight(origin: object, target: object, ships: object, **kwargs: object) -> float:
        if str(target) == far_coords:
            return 2.0 * (MAX_RECYCLE_OUTBOUND_SECONDS + 120.0)
        return real_est(origin, target, ships, **kwargs)  # type: ignore[arg-type]

    for mod_path in ("backend.planner.heuristics._fleet_harvest", "backend.planner.heuristics._rubble_event"):
        monkeypatch.setattr(f"{mod_path}.estimate_fleet_flight_seconds", _mock_flight)

    now_ts = _berlin_ts(2026, 11, 28)
    targets = (_debris(far_coords, pig=50_000), _debris(near_coords, pig=10_000))
    for raid_stats in ({}, _rubble_stats(r_hi=0.0)):
        st = GameState(
            universe_id=31,
            user_id=1,
            nickname="Cmdr",
            timestamp=now_ts,
            active_planet_id=101,
            planets=(p1,),
            researches={"r4": 0, "r5": 0, "r6": 0, "r15": 0},
            raid_targets=targets,
            raid_stats=raid_stats,
        )
        acts = plan_actions(st, config=_cfg(harvest_floor_r_hi_share=0.0), now_ts=now_ts)
        rec_targets = [a.target_name for a in acts if a.kind == "RECYCLE"]
        assert any(near_coords in t for t in rec_targets)
        assert not any(far_coords in t for t in rec_targets)


def test_rubblefields_week_ranks_value_single_shot_skips_partial_and_respects_gates() -> None:
    now_ts = _berlin_ts(2026, 11, 28)
    p1 = _colony(101, "02:380:12", b10=9, ships={"s11": 5})  # 5 * per_rec_cap <= 150k -> 200k is partial!
    targets = (
        _debris("02:380:14", pig=200_000),  # partial (> 5 * s11 cap) -> skipped!
        _debris("02:385:04", pig=50_000),  # highest res/h single-shot (needs 2 s11)
        _debris("02:380:13", pig=18_000),  # nearest but lower res/h (needs 1 s11)
        _debris("02:382:05", pig=35_000),  # second highest res/h single-shot (needs 2 s11)
    )
    # 1) When calendar says Spacia-Raid (even though Space Pass already shows Rubblefields task), do NOT activate!
    spacia_st = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now_ts,
        active_planet_id=101,
        planets=(p1,),
        researches={"r4": 8, "r5": 8, "r6": 8, "r15": 0},
        raid_targets=targets,
        raid_stats=_rubble_stats(active_slug="spacia_raid", r_hi=2_000_000.0),
    )
    spacia_acts = plan_actions(spacia_st, config=_cfg(), now_ts=now_ts)
    assert all("Rubblefields event:" not in a.reason for a in spacia_acts if a.kind == "RECYCLE")

    # 2) During Rubblefields week with l_hi=4 (low_cap=0): bypasses low_cap & floor, picks highest res/h single-shot first,
    #    skips partial 200k field, and caps total slots at (remaining=3 - in_flight=1) = 2!
    in_flight = (
        QueueJob(
            category="fleet",
            name="Recycle → [02:399:01]",
            remaining_text="20m",
            remaining_seconds=1200.0,
            queue_slot=1,
            detail="Outbound · 1x s11",
            origin_coords="02:380:12",
        ),
    )
    ev_st = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now_ts,
        active_planet_id=101,
        planets=(p1,),
        researches={"r4": 8, "r5": 8, "r6": 8, "r15": 0},
        active_queues=in_flight,
        raid_targets=targets,
        raid_stats=_rubble_stats(active_slug="rubblefields", sp_done=95, clears_since_sp=2, goal=100, l_hi=4.0),
    )
    ev_acts = plan_actions(ev_st, config=_cfg(rubble_event_bypass_low_cap=True), now_ts=now_ts)
    ev_rec = [a for a in ev_acts if a.kind == "RECYCLE" and a.reason.startswith("Rubblefields event:")]
    assert len(ev_rec) == 2
    assert "02:385:04" in ev_rec[0].target_name
    assert "02:382:05" in ev_rec[1].target_name
    assert all(a.executable_now is True for a in ev_rec)
    assert not any("02:380:14" in a.target_name for a in ev_rec)
    assert classify_plan_reason("RECYCLE", ev_rec[0].reason) == (PLAN_TAG_EVENT_RUBBLE, None)

    # 3) Respects rubble_event_max_concurrent_slots=2 (1 in flight -> at most 1 new launch).
    capped_acts = plan_actions(ev_st, config=_cfg(rubble_event_max_concurrent_slots=2), now_ts=now_ts)
    assert len([a for a in capped_acts if a.kind == "RECYCLE" and a.reason.startswith("Rubblefields event:")]) == 1

    # 4) Once goal is reached (sp_done + clears_since_sp >= 100), Rubblefields mode stops.
    done_st = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now_ts,
        active_planet_id=101,
        planets=(p1,),
        researches={"r4": 8, "r5": 8, "r6": 8, "r15": 0},
        raid_targets=targets,
        raid_stats=_rubble_stats(active_slug="rubblefields", sp_done=95, clears_since_sp=5, goal=100),
    )
    done_acts = plan_actions(done_st, config=_cfg(), now_ts=now_ts)
    assert all("Rubblefields event:" not in a.reason for a in done_acts if a.kind == "RECYCLE")


def test_rubblefields_eligibility_big_fields_and_pace_guard() -> None:
    from datetime import timezone as _tz

    # Night UTC quiet hours (`04:00Z` -> `05:00` Berlin, `view-price` rejects tiny `< 150k` unless pace is behind).
    now_ts = datetime(2026, 11, 29, 4, 0, tzinfo=_tz.utc).timestamp()
    p1 = _colony(101, "02:380:12", b10=9, ships={"s11": 80})
    targets = (
        _debris("02:300:05", pig=1_500_000),  # >= 250k (needs 60 s11), > 6h RT -> STILL eligible (>= 100k)!
        _debris("02:290:05", pig=80_000),  # < 100k AND > 6h RT -> excluded!
        _debris("02:380:13", pig=1_200),  # < 100k, <= 6h RT, cheap (< night view-price)
    )
    # 1) On pace (`done=80/100` in 53h -> 1.51/h >= 20/79h=0.25/h): 1.5M gets 60 s11, <100k/>6h excluded, cheap held.
    on_pace_rs = _rubble_stats(active_slug="rubblefields", sp_done=80, goal=100, sp_read_ts=now_ts - 60.0)
    on_pace_st = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now_ts,
        active_planet_id=101,
        planets=(p1,),
        researches={"r4": 8, "r5": 8, "r6": 8, "r15": 0},
        raid_targets=targets,
        raid_stats=on_pace_rs,
    )
    cfg_night = _cfg(
        recycle_hit_price_enabled=True,
        operator_quiet_hours_utc="03:00-13:30",
        rubble_event_max_concurrent_slots=12,
    )
    acts_on = plan_actions(on_pace_st, config=cfg_night, now_ts=now_ts)
    ev_on = [a for a in acts_on if a.kind == "RECYCLE" and a.reason.startswith("Rubblefields event:")]
    assert len(ev_on) == 1
    assert "02:300:05" in ev_on[0].target_name
    assert ev_on[0].target_level == 60  # all 60 docked Recyclers needed to clear 1.5M in one flight

    # 2) Behind pace (`done=10/100` in 53h -> 0.19/h < 90/79h=1.14/h): short cheap <= 6h clear allowed again up to cap!
    behind_rs = _rubble_stats(active_slug="rubblefields", sp_done=10, goal=100, sp_read_ts=now_ts - 60.0)
    behind_st = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now_ts,
        active_planet_id=101,
        planets=(p1,),
        researches={"r4": 8, "r5": 8, "r6": 8, "r15": 0},
        raid_targets=targets,
        raid_stats=behind_rs,
    )
    acts_behind = plan_actions(behind_st, config=cfg_night, now_ts=now_ts)
    ev_behind = [a for a in acts_behind if a.kind == "RECYCLE" and a.reason.startswith("Rubblefields event:")]
    by_coord = {a.target_name.split()[-1]: a for a in ev_behind}
    assert list(by_coord.keys()) == ["02:300:05", "02:380:13"]  # value-first; 02:290:05 (<100k, >6h) stays excluded!
    assert "02:290:05" not in by_coord


def test_validate_config_patch_for_new_event_and_floor_settings() -> None:
    validate_config_patch(
        {
            "harvest_floor_r_hi_share": 0.15,
            "event_calendar_enabled": False,
            "rubble_event_enabled": True,
            "rubble_event_bypass_low_cap": False,
            "rubble_event_max_concurrent_slots": 6,
        }
    )
    with pytest.raises(Exception):
        validate_config_patch({"harvest_floor_r_hi_share": 6.0})
    with pytest.raises(Exception):
        validate_config_patch({"rubble_event_max_concurrent_slots": -1})
