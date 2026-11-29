"""Tests for just-in-time Research lab (`b8`) scheduling and live-reconciliation deferral."""

from __future__ import annotations

import datetime as dt

import pytest

from backend.core.config import StrategyConfig
from backend.core.model import BuildingOffer, EnergyBalance, GameState, PlanetState, QueueJob, Resources, ShipOffer
from backend.core.quiet_hours import is_quiet_hours_utc, seconds_until_quiet_window_ends
from backend.planner.ai import (
    LAB_JIT_BUFFER_HOURS,
    LAB_JIT_LEAD_HOURS,
    active_research_remaining_seconds,
    compute_lab_jit_schedule,
    is_lab_upgrade_deferred_live,
    plan_live_fill_actions,
    planned_lab_chain_build_seconds,
    reconcile_live_ai_actions,
    run_ai_planner,
)
from backend.planner.starbase_program import compute_planet_reserved_cost

_SNAP_DT = dt.datetime(2026, 11, 29, 2, 0, 0, tzinfo=dt.timezone.utc)
_SNAP_TS = _SNAP_DT.timestamp()
_RES_END_DT = dt.datetime(2026, 12, 11, 18, 52, 0, tzinfo=dt.timezone.utc)
_RES_END_TS = _RES_END_DT.timestamp()
_RES_REM_S = _RES_END_TS - _SNAP_TS  # 304.87h


def _make_hub_and_colony_state(
    *,
    hub_b8: int = 15,
    hub_b3: int = 28,
    hub_resources: Resources | None = None,
    research_rem_s: float | None = _RES_REM_S,
    researches: dict[str, int] | None = None,
    include_b8_offer: bool = True,
    include_s16_offer: bool = True,
) -> GameState:
    hub_res = hub_resources or Resources(pig_iron=4_000_000, metal=18_000_000, kryptonite=12_000_000, spice=6_000_000)
    b_offers: list[BuildingOffer] = []
    if include_b8_offer:
        b_offers.append(
            BuildingOffer(
                building_id=8,
                name="Research lab",
                current_level=hub_b8,
                target_level=hub_b8 + 1,
                cost=Resources(metal=26_214_400, spice=9_830_400)
                if hub_b8 == 15
                else Resources(metal=13_107_200, spice=4_915_200),
                can_build=hub_res.metal >= 26_214_400 and hub_res.spice >= 9_830_400,
                status_text="Not enough resources" if hub_res.metal < 26_214_400 else "Build",
                build_href="indexInternal.es?action=internalBuildings&build=8" if hub_res.metal >= 26_214_400 else "",
            )
        )
    s_offers: list[ShipOffer] = []
    if include_s16_offer:
        s_offers.append(
            ShipOffer(
                unit_type="ship",
                unit_id=16,
                name="Imperial starbase",
                owned=0,
                cost=Resources(metal=3_000_000, kryptonite=2_000_000, spice=500_000),
                can_build=True,
                status_text="Build",
            )
        )
    hub = PlanetState(
        planet_id=12476,
        name="Hub",
        coords="02:380:12",
        planet_type="normal",
        temperature=-30,
        fields_used=240,
        fields_max=340,
        resources=hub_res,
        storage=Resources(pig_iron=150_000_000, metal=150_000_000, kryptonite=150_000_000, spice=150_000_000),
        energy=EnergyBalance(produced=200_000, used=100_000),
        buildings={
            "b1": 34,
            "b2": 29,
            "b3": hub_b3,
            "b4": 25,
            "b5": 35,
            "b7": 12,
            "b8": hub_b8,
            "b9": 13,
            "b10": 14,
            "b11": 14,
            "b12": 14,
            "b13": 14,
            "b14": 14,
            "b17": 2,
        },
        ships={"s1": 200, "s2": 500, "s3": 200},
        building_offers=b_offers,
        ship_offers=s_offers,
    )
    colony = PlanetState(
        planet_id=12477,
        name="Colony",
        coords="02:380:06",
        planet_type="normal",
        temperature=-10,
        fields_used=200,
        fields_max=320,
        resources=Resources(pig_iron=10_000_000, metal=10_000_000, kryptonite=8_000_000, spice=5_000_000),
        storage=Resources(pig_iron=100_000_000, metal=100_000_000, kryptonite=100_000_000, spice=100_000_000),
        energy=EnergyBalance(produced=200_000, used=100_000),
        buildings={
            "b1": 33,
            "b2": 28,
            "b3": 27,
            "b4": 24,
            "b5": 30,
            "b7": 12,
            "b8": 0,
            "b9": 8,
            "b10": 10,
            "b11": 13,
            "b12": 13,
            "b13": 13,
            "b14": 13,
            "b17": 1,
        },
        ships={"s2": 400},
    )
    queues: list[QueueJob] = []
    if research_rem_s is not None and research_rem_s > 0.0:
        queues.append(
            QueueJob(
                category="research",
                name="Mining technology (Level 14)",
                target_level=14,
                remaining_seconds=research_rem_s,
                finish_ts=_SNAP_TS + research_rem_s,
            )
        )
    return GameState(
        timestamp=_SNAP_TS,
        universe_id=31,
        user_id=1,
        nickname="tester",
        active_planet_id=12476,
        speedup_factor=20.0,
        planets=[hub, colony],
        researches=researches or {"r1": 13, "r2": 12, "r4": 14, "r5": 15, "r15": 2},
        active_queues=queues,
    )


def _target_config_for(
    state: GameState,
    *,
    hub_b8_target: int = 16,
    hub_b3_target: int = 29,
    planned_research: dict[str, int] | None = None,
) -> dict[str, object]:
    planets_cfg: list[dict[str, object]] = []
    for p in state.planets:
        tgt = dict(p.buildings)
        if p.planet_id == 12476:
            tgt["b8"] = hub_b8_target
            tgt["b3"] = max(tgt.get("b3", 0), hub_b3_target)
        planets_cfg.append(
            {
                "planet_id": p.planet_id,
                "coords": p.coords,
                "name": p.name,
                "fields_max": p.fields_max,
                "temperature_c": p.temperature,
                "buildings": tgt,
            }
        )
    return {
        "schema_version": 1,
        "inputs": {"universe_speedup_factor": 20.0},
        "planets": planets_cfg,
        "planned_research_levels": planned_research or {},
    }


def _fast_ai_params() -> dict[str, object]:
    return {
        "ga_generations": 0,
        "reward_weeks": 6,
        "payback_window_days": 14.0,
        "planner_valuation": "starbase",
    }


@pytest.mark.parametrize("quiet_hours", ["", "03:00-13:30"])
def test_ai_planner_schedules_b8_jit_and_completes_before_running_research_ends(quiet_hours: str) -> None:
    """AI-Planner defers Hub b8 L16 until JIT before Mining 14 ends, respecting quiet hours with zero lab idle."""
    state = _make_hub_and_colony_state(hub_b8=15, hub_b3=27, research_rem_s=_RES_REM_S)
    target = _target_config_for(state, hub_b8_target=16, hub_b3_target=29, planned_research={"r1": 15})
    cfg = StrategyConfig(planner_mode="ai_planner", operator_quiet_hours_utc=quiet_hours)

    plan = run_ai_planner(state, target, params=_fast_ai_params(), starbase_config=cfg)
    steps = plan["steps"]
    assert isinstance(steps, list)
    b8_steps = [s for s in steps if s.get("entity_key") == "b8"]
    b3_hub_steps = [s for s in steps if s.get("entity_key") == "b3" and s.get("planet_id") == 12476]
    r1_steps = [s for s in steps if s.get("kind") == "RESEARCH" and s.get("entity_key") == "r1"]

    assert len(b8_steps) == 1
    assert len(b3_hub_steps) >= 1
    b8_step = b8_steps[0]
    b8_start_h = float(b8_step["start_sec"]) / 3600.0
    b8_finish_h = float(b8_step["finish_sec"]) / 3600.0
    b3_start_h = float(b3_hub_steps[0]["start_sec"]) / 3600.0
    res_end_h = _RES_REM_S / 3600.0

    # Hub mine runs early; b8 L16 is NOT built at t=0 and finishes BEFORE running Mining 14 ends.
    assert b3_start_h < 24.0
    assert b8_start_h > 250.0
    assert b8_finish_h < res_end_h

    # Exact quiet-hours check: nominal start (11 Dec 07:02 UTC) is inside 03:00-13:30 UTC, so it pulls to 02:59 UTC.
    if quiet_hours:
        start_ts = _SNAP_TS + float(b8_step["start_sec"])
        assert not is_quiet_hours_utc(quiet_hours, now_ts=start_ts)
        assert b8_finish_h <= res_end_h - 9.5
    else:
        assert abs((res_end_h - b8_finish_h) - LAB_JIT_BUFFER_HOURS) < 0.25

    # Both user invariants: b8 reaches 16 AND next research starts immediately when Mining 14 ends (0 idle).
    if r1_steps:
        assert float(r1_steps[0]["start_sec"]) / 3600.0 <= res_end_h + 0.05


@pytest.mark.parametrize("low_stock", [False, True])
def test_multi_level_b8_chain_sums_all_levels_and_finishes_before_research_ends(low_stock: bool) -> None:
    """Multi-level Hub b8 chain (L15 + L16) sums both durations so ALL levels complete before research ends."""
    stock = (
        Resources(pig_iron=500_000, metal=500_000, kryptonite=500_000, spice=500_000)
        if low_stock
        else Resources(pig_iron=20_000_000, metal=60_000_000, kryptonite=20_000_000, spice=25_000_000)
    )
    state = _make_hub_and_colony_state(hub_b8=14, hub_resources=stock, research_rem_s=_RES_REM_S)
    target = _target_config_for(state, hub_b8_target=16, hub_b3_target=28)
    cfg = StrategyConfig(planner_mode="ai_planner", operator_quiet_hours_utc="")

    plan = run_ai_planner(state, target, params=_fast_ai_params(), starbase_config=cfg)
    b8_steps = [s for s in plan["steps"] if s.get("entity_key") == "b8"]
    assert [s["target_level"] for s in b8_steps] == [15, 16]

    res_end_h = _RES_REM_S / 3600.0
    l15_start_h = float(b8_steps[0]["start_sec"]) / 3600.0
    l16_finish_h = float(b8_steps[1]["finish_sec"]) / 3600.0
    assert l15_start_h > 200.0
    assert l16_finish_h <= res_end_h - LAB_JIT_BUFFER_HOURS + 0.25

    # Live chain-duration helper also sums L15 + L16 (~2.917h + 5.835h = 8.752h).
    hub = state.planets[0]
    chain_h = planned_lab_chain_build_seconds(state, hub, plan["steps"]) / 3600.0
    assert 8.70 <= chain_h <= 8.80


@pytest.mark.parametrize("res_end_err_hours", [-12.0, 0.0, 12.0])
@pytest.mark.parametrize("inflow_scale", [1.0, 0.5])
def test_quiet_hours_and_research_end_error_preserve_both_user_invariants(
    res_end_err_hours: float,
    inflow_scale: float,
) -> None:
    """With 03:00-13:30 UTC quiet hours and +/-12h research_end error, b8 L16 completes before research ends.

    Models live Hub accumulation from 0 stock at measured 7d net inflow (2.05M M/h, 0.83M S/h) and half-rate
    stress (1.025M M/h, 0.415M S/h), with zero browser clicks during quiet hours.
    """
    quiet_utc = "03:00-13:30"
    b8_l16_build_s = 21_005.13  # exact 5h 50m 05s at b7=12, b17=2, x20
    sched = compute_lab_jit_schedule(
        _RES_END_TS,
        b8_l16_build_s,
        buffer_seconds=LAB_JIT_BUFFER_HOURS * 3600.0,
        lead_seconds=LAB_JIT_LEAD_HOURS * 3600.0,
        quiet_hours_utc=quiet_utc,
    )
    # Planned start shifts before 03:00 UTC quiet open; reserve window opens on 9 Dec.
    assert not is_quiet_hours_utc(quiet_utc, now_ts=sched.planned_start_ts)
    reserve_dt = dt.datetime.fromtimestamp(sched.reserve_start_ts, tz=dt.timezone.utc)
    assert reserve_dt.date() in (dt.date(2026, 12, 9), dt.date(2026, 12, 10))

    # Starting from 0 Hub stock once the reserve window opens, Hub stops Starbase drain and accumulates b8 cost.
    metal_per_s = (2_050_000.0 * inflow_scale) / 3600.0
    spice_per_s = (830_000.0 * inflow_scale) / 3600.0
    fill_s = max(26_214_400.0 / metal_per_s, 9_830_400.0 / spice_per_s)
    affordable_ts = sched.reserve_start_ts + fill_s

    # If affordability lands inside 03:00-13:30 UTC quiet hours, the BUILD click waits until quiet hours end.
    quiet_wait_s = seconds_until_quiet_window_ends(quiet_utc, now_ts=affordable_ts) or 0.0
    click_ts = affordable_ts + quiet_wait_s
    finish_ts = click_ts + b8_l16_build_s

    actual_res_end_ts = _RES_END_TS + (res_end_err_hours * 3600.0)
    assert finish_ts < actual_res_end_ts, (
        f"b8 L16 finished at {dt.datetime.fromtimestamp(finish_ts, dt.timezone.utc).isoformat()} "
        f">= actual research_end {dt.datetime.fromtimestamp(actual_res_end_ts, dt.timezone.utc).isoformat()} "
        f"(err={res_end_err_hours:+.0f}h, inflow_scale={inflow_scale})"
    )


def test_live_reconcile_drops_b8_reserve_today_resumes_starbases_and_returns_in_lead_window() -> None:
    """Today (>59.8h left): b8 L16 + 26.2M M / 9.83M S reserve vanish and Hub s16 resumes; returns on 9 Dec."""
    state = _make_hub_and_colony_state(hub_b8=15, research_rem_s=_RES_REM_S)
    cfg = StrategyConfig(
        planner_mode="ai_planner",
        max_planets=2,
        allow_multi_planet=True,
        allow_shipyard=True,
        starbase_program_enabled=True,
        starbase_sink_enabled=True,
        operator_quiet_hours_utc="03:00-13:30",
    )
    saved_plan = {
        "steps": [
            {
                "seq": 1,
                "kind": "BUILD",
                "planet_id": 12476,
                "planet_coords": "02:380:12",
                "entity_key": "b8",
                "entity_name": "Research lab",
                "target_level": 16,
            },
            {
                "seq": 2,
                "kind": "BUILD",
                "planet_id": 12476,
                "planet_coords": "02:380:12",
                "entity_key": "b3",
                "entity_name": "Kryptonite mine",
                "target_level": 29,
                "payback_days": 6.3,
            },
        ]
    }
    hub = state.planets[0]

    # Today (29 Nov 02:00 UTC): b8 L16 is deferred, its Metal/Spice reserve is 0, Hub s16 orders fire.
    assert is_lab_upgrade_deferred_live(state, hub, saved_plan["steps"], cfg, now_ts=_SNAP_TS)
    acts_today, _ = reconcile_live_ai_actions(state, saved_plan, cfg, now_ts=_SNAP_TS)
    hub_today = [a for a in acts_today if a.planet_id == 12476]
    assert not any(a.target_id == 8 and a.kind in ("BUILD", "WAIT_RESOURCES") for a in hub_today)
    assert any(a.target_id == 3 and a.target_level == 29 for a in hub_today)
    sb_today = [a for a in hub_today if a.kind == "BUILD_SHIP" and a.target_id == 16]
    assert sb_today and sb_today[0].executable_now
    resv_today = compute_planet_reserved_cost(hub, acts_today)
    assert resv_today.metal == 0 and resv_today.spice == 0

    # Live fill must NOT backfill deferred b8 L16 even when Hub can afford it while b3 L29 waits.
    rich_state = _make_hub_and_colony_state(
        hub_b8=15,
        hub_resources=Resources(pig_iron=1_000_000, metal=40_000_000, kryptonite=1_000_000, spice=15_000_000),
        research_rem_s=_RES_REM_S,
    )
    fills = plan_live_fill_actions(rich_state, saved_plan, cfg, acts_today, now_ts=_SNAP_TS)
    assert not any(a.planet_id == 12476 and a.target_id == 8 for a in fills)

    # Entering lead window on 9 Dec 07:30 UTC: Research lab L16 and its 26.2M M / 9.83M S reserve return automatically.
    dec9_ts = dt.datetime(2026, 12, 9, 7, 30, 0, tzinfo=dt.timezone.utc).timestamp()
    assert not is_lab_upgrade_deferred_live(state, hub, saved_plan["steps"], cfg, now_ts=dec9_ts)
    acts_dec9, _ = reconcile_live_ai_actions(state, saved_plan, cfg, now_ts=dec9_ts)
    hub_dec9 = [a for a in acts_dec9 if a.planet_id == 12476]
    lab_rows = [a for a in hub_dec9 if a.target_id == 8 and a.target_level == 16]
    assert len(lab_rows) == 1
    assert lab_rows[0].kind == "WAIT_RESOURCES"
    resv_dec9 = compute_planet_reserved_cost(hub, acts_dec9)
    assert resv_dec9.metal == 26_214_400 and resv_dec9.spice == 9_830_400


@pytest.mark.parametrize("research_rem_s", [None, 8.0 * 3600.0])
def test_no_running_research_or_within_build_plus_buffer_builds_immediately(research_rem_s: float | None) -> None:
    """When no research is running OR remaining <= b8_build + 6h, both AI-Planner and live reconcile build at once."""
    rich_hub = Resources(pig_iron=20_000_000, metal=40_000_000, kryptonite=20_000_000, spice=15_000_000)
    state = _make_hub_and_colony_state(hub_b8=15, hub_resources=rich_hub, research_rem_s=research_rem_s)
    target = _target_config_for(state, hub_b8_target=16, hub_b3_target=28, planned_research={"r1": 15})
    cfg = StrategyConfig(planner_mode="ai_planner", operator_quiet_hours_utc="")

    if research_rem_s is None:
        assert active_research_remaining_seconds(state, now_ts=_SNAP_TS) == 0.0
    plan = run_ai_planner(state, target, params=_fast_ai_params(), starbase_config=cfg)
    b8_steps = [s for s in plan["steps"] if s.get("entity_key") == "b8"]
    assert len(b8_steps) == 1
    assert float(b8_steps[0]["start_sec"]) / 3600.0 < 1.0

    hub = state.planets[0]
    assert not is_lab_upgrade_deferred_live(state, hub, plan["steps"], cfg, now_ts=_SNAP_TS)
    acts, _ = reconcile_live_ai_actions(state, plan, cfg, now_ts=_SNAP_TS)
    lab_rows = [a for a in acts if a.planet_id == 12476 and a.target_id == 8 and a.target_level == 16]
    assert len(lab_rows) == 1 and lab_rows[0].kind == "BUILD" and lab_rows[0].executable_now


def test_research_prereq_enabler_does_not_pull_b8_early_while_research_runs() -> None:
    """A queued future research requiring a higher b8 must not pull b8 to t=0 while current research is running."""
    rich_hub = Resources(pig_iron=20_000_000, metal=40_000_000, kryptonite=20_000_000, spice=15_000_000)
    state = _make_hub_and_colony_state(
        hub_b8=9,
        hub_resources=rich_hub,
        research_rem_s=200.0 * 3600.0,
        researches={"r1": 13, "r2": 12, "r4": 14, "r5": 15, "r14": 0, "r15": 1},
        include_b8_offer=False,
    )
    target = _target_config_for(state, hub_b8_target=10, hub_b3_target=28, planned_research={"r14": 1})
    cfg = StrategyConfig(planner_mode="ai_planner", operator_quiet_hours_utc="")

    params = {**_fast_ai_params(), "payback_window_days": 0.0, "reward_weeks": 52}
    plan = run_ai_planner(state, target, params=params, starbase_config=cfg)
    b8_steps = [s for s in plan["steps"] if s.get("entity_key") == "b8"]
    r14_steps = [s for s in plan["steps"] if s.get("kind") == "RESEARCH" and s.get("entity_key") == "r14"]
    assert len(b8_steps) == 1 and len(r14_steps) == 1
    assert float(b8_steps[0]["start_sec"]) / 3600.0 > 150.0
    assert float(b8_steps[0]["finish_sec"]) / 3600.0 < 200.0
    assert float(r14_steps[0]["start_sec"]) / 3600.0 <= 200.05


def test_overnight_quiet_hours_and_non_travel_simulator_mode() -> None:
    """Overnight UTC quiet hours pull planned_start across midnight, and non-travel sim never spin-loops."""
    res_end_ts = dt.datetime(2026, 12, 11, 14, 0, 0, tzinfo=dt.timezone.utc).timestamp()
    # 14:00 - 6h build - 6h buffer = 02:00 UTC, inside 22:00-06:00 -> pulled to 21:59 UTC previous day.
    sched = compute_lab_jit_schedule(res_end_ts, 6.0 * 3600.0, quiet_hours_utc="22:00-06:00")
    planned_dt = dt.datetime.fromtimestamp(sched.planned_start_ts, tz=dt.timezone.utc)
    assert planned_dt == dt.datetime(2026, 12, 10, 21, 59, 0, tzinfo=dt.timezone.utc)
    assert not is_quiet_hours_utc("22:00-06:00", now_ts=sched.planned_start_ts)

    rich_hub = Resources(pig_iron=20_000_000, metal=40_000_000, kryptonite=20_000_000, spice=15_000_000)
    state = _make_hub_and_colony_state(hub_b8=15, hub_resources=rich_hub, research_rem_s=100.0 * 3600.0)
    target = _target_config_for(state, hub_b8_target=16, hub_b3_target=28)
    params = {**_fast_ai_params(), "model_transport_travel": False}
    plan = run_ai_planner(state, target, params=params, starbase_config=StrategyConfig(planner_mode="ai_planner"))
    b8_steps = [s for s in plan["steps"] if s.get("entity_key") == "b8"]
    assert len(b8_steps) == 1
    assert 85.0 < float(b8_steps[0]["start_sec"]) / 3600.0 < 90.0
    assert float(b8_steps[0]["finish_sec"]) / 3600.0 < 95.0
