"""Regression tests for unified Blast furnace control, 60m cooldown, emergencies, and #472 smelting rule."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

from backend.core import catalog as game_data
from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.planner.ai import reconcile_live_ai_actions, run_ai_planner
from backend.planner.heuristics import (
    BLAST_FURNACE,
    THROTTLE_COOLDOWN_SECONDS,
    decide_planet_blast_furnace,
    plan_actions,
    plan_ai_blast_furnace_throttles,
)
from backend.runtime.bridge import GameApiBridge
from backend.session.executor import ActionExecutor, ExecutionResult

BASE_TS = 1_795_616_500.0


def _planet(
    pid: int,
    coords: str,
    *,
    b1: int = 26,
    b2: int = 26,
    b2_pct: int = 0,
    pig: int = 6_400_000,
    metal: int = 500_000,
    kry: int = 2_000_000,
    spice: int = 2_000_000,
    sto_m: int = 80_000_000,
    sto_p: int = 80_000_000,
    e_prod: int = 16_000,
    e_used: int = 12_000,
    temp: int = 25,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"Col-{pid}",
        coords=coords,
        planet_type="normal",
        temperature=temp,
        fields_used=160,
        fields_max=300,
        resources=Resources(pig_iron=pig, metal=metal, kryptonite=kry, spice=spice),
        storage=Resources(pig_iron=sto_p, metal=sto_m, kryptonite=sto_m, spice=sto_m),
        energy=EnergyBalance(produced=e_prod, used=e_used),
        buildings={"b1": b1, "b2": b2, "b3": 24, "b4": 22, "b5": 27, "b7": 10, "b9": 10, "b10": 12},
        economy_rates={"resource1": 100, "resource2": b2_pct, "resource3": 100, "resource4": 100},
    )


def _empire_state(planets: tuple[PlanetState, ...], *, ts: float = BASE_TS, speedup: float = 20.0) -> GameState:
    return GameState(
        universe_id=31,
        user_id=103603,
        nickname="tester",
        timestamp=ts,
        speedup_factor=speedup,
        active_planet_id=planets[0].planet_id,
        planets=planets,
        researches={"r1": 14, "r2": 10, "r15": 8},
    )


def _step(
    seq: int,
    pid: int,
    coords: str,
    *,
    entity_key: str,
    entity_name: str,
    target_level: int,
    start_sec: float,
    pig: int = 0,
    metal: int = 0,
    kry: int = 0,
    spice: int = 0,
) -> dict[str, object]:
    return {
        "seq": seq,
        "kind": "BUILD",
        "planet_id": pid,
        "planet_coords": coords,
        "entity_key": entity_key,
        "entity_name": entity_name,
        "target_level": target_level,
        "start_sec": start_sec,
        "cost": {"pig_iron": pig, "metal": metal, "kryptonite": kry, "spice": spice},
    }


def _wait_step(
    pid: int,
    coords: str,
    *,
    name: str,
    cost_pig: int = 0,
    cost_met: int = 0,
    cost_kry: int = 0,
    miss_pig: int = 0,
    miss_met: int = 0,
    miss_kry: int = 0,
    priority: str = "P1",
    tid: int = 3,
    tlvl: int = 25,
) -> PlannedAction:
    return PlannedAction(
        priority=priority,
        kind="WAIT_RESOURCES",
        planet_id=pid,
        planet_coords=coords,
        target_id=tid,
        target_name=name,
        target_level=tlvl,
        cost=Resources(pig_iron=cost_pig, metal=cost_met, kryptonite=cost_kry, spice=0),
        missing=Resources(pig_iron=miss_pig, metal=miss_met, kryptonite=miss_kry, spice=0),
        reason=f"AI-Planner #1: {name}",
        executable_now=False,
    )


def test_replay_02_379_06_and_hub_zero_flipflops_and_high_smelting_rate() -> None:
    """Reproducing the `02:379:06` + `02:380:12` oscillation yields 0 toggles after initial settle and >= 1.8M Metal/h."""
    hub = _planet(12476, "02:380:12", b1=24, b2=26, b2_pct=0, pig=6_770_000, metal=1_300_000)
    col_379_06 = _planet(12454, "02:379:06", b1=26, b2=27, b2_pct=0, pig=6_422_000, metal=500_000)
    col_big = tuple(
        _planet(12470 + i, f"02:380:0{i + 1}", b1=26, b2=26, b2_pct=100, pig=8_000_000, metal=500_000) for i in range(8)
    )
    all_planets = (hub, col_379_06, *col_big)
    st0 = _empire_state(all_planets, ts=BASE_TS)

    # AI-Planner prices match Run 72 Metal-bound shadow prices (`w_1 = 1.0 > 2*w_0`) and upcoming steps
    # exceed `pig_iron_net_rate * 24h` when furnace is ON (`~8.5M`) vs OFF (`~20.3M`), which previously caused
    # `02:379:06` and `02:380:12` to toggle 0% <-> 100% on alternate ticks.
    ai_plan = {
        "created_ts": BASE_TS,
        "summary": {
            "valuation": "starbase",
            "prices": {"pig_iron": 0.42875, "metal": 1.0, "kryptonite": 0.3287, "spice": 0.2383},
        },
        "steps": [
            _step(
                1,
                12454,
                "02:379:06",
                entity_key="b3",
                entity_name="Kryptonite mine",
                target_level=26,
                start_sec=6 * 3600.0,
                pig=2_683_000,
                kry=1_000_000,
            ),
            _step(
                2,
                12454,
                "02:379:06",
                entity_key="b5",
                entity_name="Fusion plant",
                target_level=28,
                start_sec=12 * 3600.0,
                pig=12_264_000,
                kry=3_000_000,
            ),
            _step(
                3,
                12476,
                "02:380:12",
                entity_key="b10",
                entity_name="Fleet base",
                target_level=16,
                start_sec=14 * 3600.0,
                pig=25_000_000,
                metal=20_000_000,
            ),
        ],
    }
    cfg = StrategyConfig(
        planner_mode="ai_planner",
        planner_valuation="starbase",
        ai_adaptive_execution=True,
        allow_multi_planet=True,
        allow_transport=True,
        auto_throttle_blast_furnace=True,
        merchant_pig_keep_hours=24.0,
    )
    # Waiting steps have plenty of Metal locally & wait on Kryptonite (the old flip-flop trigger).
    waiting = [
        _wait_step(
            12454, "02:379:06", name="Kryptonite mine L25", cost_pig=2_683_000, cost_kry=5_000_000, miss_kry=3_000_000
        ),
    ]
    acts_t0 = plan_ai_blast_furnace_throttles(
        st0,
        waiting,
        [],
        cfg,
        enable_donor_smelting=True,
        enable_surplus_smelting=True,
        ai_plan_result=ai_plan,
        now_ts=BASE_TS,
    )
    # Both Hub and 02:379:06 turn ON to 100% cleanly on initial sync.
    by_pid = {a.planet_id: a for a in acts_t0}
    assert by_pid[12476].target_level == 100
    assert by_pid[12454].target_level == 100

    # Apply the 100% state on Hub + 02:379:06 and replay across repeated ticks -> ZERO subsequent toggles!
    cooldowns = {12476: BASE_TS, 12454: BASE_TS}
    events = {
        pid: {"ts": BASE_TS, "target_pct": 100, "reason": act.reason, "emergency": False} for pid, act in by_pid.items()
    }
    settled_planets = tuple(replace(p, economy_rates={**p.economy_rates, "resource2": 100}) for p in st0.planets)
    for delta_s in (120.0, 300.0, 1800.0, 3600.0, 7200.0):
        tick_st = _empire_state(settled_planets, ts=BASE_TS + delta_s)
        tick_acts = plan_ai_blast_furnace_throttles(
            tick_st,
            waiting,
            [],
            cfg,
            throttle_cooldowns=cooldowns,
            throttle_events=events,
            enable_donor_smelting=True,
            enable_surplus_smelting=True,
            ai_plan_result=ai_plan,
            now_ts=BASE_TS + delta_s,
        )
        assert tick_acts == [], f"Unexpected toggle at +{delta_s}s: {tick_acts}"

    # Verify total empire smelting throughput >= 1.8M Metal/h.
    total_metal_per_hr = sum(
        (game_data.blast_furnace_pig_iron_used(p.building_level(BLAST_FURNACE)) * st0.speedup_factor / 2.0)
        * (int(p.economy_rates.get("resource2", 0)) / 100.0)
        for p in settled_planets
    )
    assert total_metal_per_hr >= 1_800_000.0


def test_60m_cooldown_limits_non_emergency_swings_to_at_most_3_per_day() -> None:
    """Normal switches enforce THROTTLE_COOLDOWN_SECONDS (3600s) regardless of rapid condition flips."""
    assert THROTTLE_COOLDOWN_SECONDS == 3600.0
    p = _planet(901, "02:380:01", b2=20, b2_pct=0, pig=1_000_000, metal=100_000)
    last_ts = BASE_TS - 3599.0
    blocked = decide_planet_blast_furnace(
        p,
        cur_b2_pct=0,
        want_target_pct=100,
        want_priority="P2",
        want_reason="AI-Planner surplus: spare Pig iron",
        metal_full_with_pig_space=False,
        metal_has_resume_space=True,
        was_overflow_paused=False,
        metal_cap_pct=0.01,
        bf_pig_used_full=100_000.0,
        ref_now=BASE_TS,
        cooldown_map={901: last_ts},
        events_map={901: {"ts": last_ts, "target_pct": 0, "reason": "non-emergency", "emergency": False}},
    )
    assert blocked.action is None
    assert blocked.suppressed_by_cooldown is True

    allowed = decide_planet_blast_furnace(
        p,
        cur_b2_pct=0,
        want_target_pct=100,
        want_priority="P2",
        want_reason="AI-Planner surplus: spare Pig iron",
        metal_full_with_pig_space=False,
        metal_has_resume_space=True,
        was_overflow_paused=False,
        metal_cap_pct=0.01,
        bf_pig_used_full=100_000.0,
        ref_now=BASE_TS + 1.0,
        cooldown_map={901: last_ts},
        events_map={901: {"ts": last_ts, "target_pct": 0, "reason": "non-emergency", "emergency": False}},
    )
    assert allowed.action is not None and allowed.action.target_level == 100


def test_emergency_enters_immediately_and_cannot_flip_back_within_60m() -> None:
    """Overflow, heuristic e_net < 0, and P0/P1 blocked emergencies bypass 60m cooldown to enter, never flip back <1h."""
    p_on = _planet(902, "02:380:02", b2=20, b2_pct=100, pig=50_000, metal=500_000, sto_m=500_000, sto_p=500_000)

    # 1. Metal overflow enters immediately only 60s after a non-emergency 100% turn-on.
    ovf_enter = decide_planet_blast_furnace(
        p_on,
        cur_b2_pct=100,
        want_target_pct=0,
        want_priority="P1",
        want_reason="",
        metal_full_with_pig_space=True,
        metal_has_resume_space=False,
        was_overflow_paused=False,
        metal_cap_pct=1.0,
        bf_pig_used_full=100_000.0,
        ref_now=BASE_TS,
        cooldown_map={902: BASE_TS - 60.0},
        events_map={902: {"ts": BASE_TS - 60.0, "target_pct": 100, "emergency": False}},
    )
    assert ovf_enter.action is not None and ovf_enter.action.target_level == 0
    assert ovf_enter.is_emergency is True

    # 2. Metal drains to 90% (<95%) 5 minutes later -> STILL cannot flip back inside 3600s!
    p_drained = replace(
        p_on, economy_rates={**p_on.economy_rates, "resource2": 0}, resources=Resources(50_000, 450_000, 0, 0)
    )
    for dt_s in (300.0, 1800.0, 3599.0):
        locked = decide_planet_blast_furnace(
            p_drained,
            cur_b2_pct=0,
            want_target_pct=100,
            want_priority="P1",
            want_reason="AI-Planner: P1 wants Metal",
            metal_full_with_pig_space=False,
            metal_has_resume_space=True,
            was_overflow_paused=True,
            metal_cap_pct=0.90,
            bf_pig_used_full=100_000.0,
            ref_now=BASE_TS + dt_s,
            cooldown_map={902: BASE_TS},
            events_map={902: {"ts": BASE_TS, "target_pct": 0, "reason": ovf_enter.action.reason, "emergency": True}},
            p01_blocked_now_emergency=True,
        )
        assert locked.action is None

    # After 3600s, overflow clears and resumes 100%.
    resumed = decide_planet_blast_furnace(
        p_drained,
        cur_b2_pct=0,
        want_target_pct=100,
        want_priority="P1",
        want_reason="AI-Planner: P1 wants Metal",
        metal_full_with_pig_space=False,
        metal_has_resume_space=True,
        was_overflow_paused=True,
        metal_cap_pct=0.90,
        bf_pig_used_full=100_000.0,
        ref_now=BASE_TS + 3600.0,
        cooldown_map={902: BASE_TS},
        events_map={902: {"ts": BASE_TS, "target_pct": 0, "reason": ovf_enter.action.reason, "emergency": True}},
        p01_blocked_now_emergency=True,
    )
    assert resumed.action is not None and resumed.action.target_level == 100

    # 3. Heuristic e_net < 0 emergency pauses immediately bypassing non-emergency 100% toggle, then locks 1h.
    st_neg = GameState(
        universe_id=31,
        user_id=1,
        nickname="u",
        timestamp=BASE_TS,
        speedup_factor=1.0,
        active_planet_id=902,
        planets=(
            PlanetState(
                planet_id=902,
                name="H",
                coords="02:380:02",
                planet_type="normal",
                temperature=20,
                fields_used=50,
                fields_max=200,
                resources=Resources(100, 10_000, 10_000, 10_000),
                storage=Resources(500_000, 500_000, 500_000, 500_000),
                energy=EnergyBalance(produced=500, used=800),
                buildings={"b1": 2, "b2": 8, "b3": 4, "b4": 4, "b5": 5},
                economy_rates={"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
            ),
        ),
    )
    acts_emg = plan_actions(
        st_neg,
        config=StrategyConfig(planner_mode="priority", auto_throttle_blast_furnace=True),
        throttle_cooldowns={902: BASE_TS - 30.0},
        throttle_events={902: {"ts": BASE_TS - 30.0, "target_pct": 100, "emergency": False}},
        now_ts=BASE_TS,
    )
    th_pause = [a for a in acts_emg if a.kind == "THROTTLE_BUILDING"]
    assert len(th_pause) == 1 and th_pause[0].target_level == 0

    # P0/P1 blocked right now emergency (Pig shortage) bypasses non-emergency 100%, then cannot flip back <1h!
    p01_enter = decide_planet_blast_furnace(
        p_on,
        cur_b2_pct=100,
        want_target_pct=0,
        want_priority="P1",
        want_reason="AI-Planner: P1 step waits for Pig iron — disable Blast furnace",
        metal_full_with_pig_space=False,
        metal_has_resume_space=True,
        was_overflow_paused=False,
        metal_cap_pct=0.20,
        bf_pig_used_full=100_000.0,
        ref_now=BASE_TS,
        cooldown_map={902: BASE_TS - 120.0},
        events_map={902: {"ts": BASE_TS - 120.0, "target_pct": 100, "emergency": False}},
        p01_blocked_now_emergency=True,
    )
    assert p01_enter.action is not None and p01_enter.action.target_level == 0 and p01_enter.is_emergency
    p01_flipback = decide_planet_blast_furnace(
        p_drained,
        cur_b2_pct=0,
        want_target_pct=100,
        want_priority="P1",
        want_reason="AI-Planner: P1 step needs Metal",
        metal_full_with_pig_space=False,
        metal_has_resume_space=True,
        was_overflow_paused=False,
        metal_cap_pct=0.20,
        bf_pig_used_full=100_000.0,
        ref_now=BASE_TS + 600.0,
        cooldown_map={902: BASE_TS},
        events_map={902: {"ts": BASE_TS, "target_pct": 0, "reason": p01_enter.action.reason, "emergency": True}},
        p01_blocked_now_emergency=True,
    )
    assert p01_flipback.action is None


def test_own_metal_satisfied_or_idle_never_disables_when_profitable_and_covered() -> None:
    """#472 rule: profitable furnace stays ON even if own step has Metal or colony is idle; stops on Pig shortage."""
    col_on = _planet(905, "02:380:05", b1=24, b2=24, b2_pct=100, pig=3_000_000, metal=2_000_000)
    st = _empire_state((col_on,), ts=BASE_TS)
    ai_prof = {
        "created_ts": BASE_TS,
        "summary": {
            "valuation": "starbase",
            "prices": {"pig_iron": 0.25, "metal": 1.0, "kryptonite": 0.4, "spice": 0.2},
        },
        "steps": [],
    }
    cfg = StrategyConfig(
        planner_mode="ai_planner",
        planner_valuation="starbase",
        ai_adaptive_execution=True,
        allow_multi_planet=True,
        allow_transport=True,
        auto_throttle_blast_furnace=True,
    )
    own_met_ok = _wait_step(
        905,
        "02:380:05",
        name="Kryptonite mine L25",
        cost_pig=500_000,
        cost_met=1_000_000,
        cost_kry=3_000_000,
        miss_kry=1_500_000,
    )
    # Neither own Metal satisfied nor idle turns off a profitable covered furnace!
    assert (
        plan_ai_blast_furnace_throttles(
            st, [own_met_ok], [], cfg, enable_surplus_smelting=True, ai_plan_result=ai_prof, now_ts=BASE_TS
        )
        == []
    )
    assert (
        plan_ai_blast_furnace_throttles(
            st, [], [], cfg, enable_surplus_smelting=True, ai_plan_result=ai_prof, now_ts=BASE_TS
        )
        == []
    )

    # When 2*w_0 >= w_1 (unprofitable) with idle Pig / K-bound -> turns OFF cleanly.
    ai_unprof = {
        "created_ts": BASE_TS,
        "summary": {
            "valuation": "starbase",
            "prices": {"pig_iron": 0.60, "metal": 1.0, "kryptonite": 0.4, "spice": 0.2},
        },
        "steps": [],
    }
    off_acts = plan_ai_blast_furnace_throttles(
        st, [own_met_ok], [], cfg, enable_surplus_smelting=True, ai_plan_result=ai_unprof, now_ts=BASE_TS
    )
    assert len(off_acts) == 1 and off_acts[0].target_level == 0 and "2*w0 >= w1" in off_acts[0].reason


def test_ai_rollout_starbase_valuation_keeps_smelting_without_flipflop() -> None:
    """In starbase valuation (`w_1 > 2*w_0`), AI rollout must not toggle all furnaces OFF whenever reserved needs 0 Metal."""
    hub = PlanetState(
        planet_id=101,
        name="Hub",
        coords="02:380:01",
        planet_type="normal",
        temperature=25,
        fields_used=120,
        fields_max=300,
        resources=Resources(pig_iron=8_000_000, metal=200_000, kryptonite=1_000_000, spice=1_000_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        energy=EnergyBalance(produced=15_000, used=10_000),
        buildings={"b1": 24, "b2": 22, "b3": 20, "b4": 18, "b5": 24, "b7": 8, "b8": 8, "b9": 8, "b10": 10},
        economy_rates={"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
    )
    col = replace(
        hub,
        planet_id=102,
        name="Col",
        coords="02:380:02",
        resources=Resources(pig_iron=8_000_000, metal=200_000, kryptonite=50_000, spice=500_000),
        buildings={"b1": 24, "b2": 22, "b3": 10, "b4": 18, "b5": 24, "b7": 8, "b8": 0, "b9": 0, "b10": 5},
    )
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="u",
        timestamp=BASE_TS,
        speedup_factor=20.0,
        active_planet_id=101,
        planets=(hub, col),
        researches={"r1": 12, "r2": 8, "r15": 1},
    )
    target = {
        "schema_version": 1,
        "generated_at": "2026-11-25T00:00:00+00:00",
        "meta_parameters": {},
        "inputs": {"universe_speedup_factor": 20.0},
        "planned_research_levels": {"r1": 13, "r2": 9, "r15": 1},
        "summary": {"target_ship": "Imperial starbase", "ships_per_month": 10.0},
        "planets": [
            {
                "slot": 1,
                "slot_index": 1,
                "planet_id": 101,
                "coords": "02:380:01",
                "name": "Hub",
                "is_placeholder": False,
                "planet_status": "colonized",
                "is_central_planet": True,
                "pays_for_research": True,
                "temperature": 25,
                "temperature_c": 25,
                "fields_max": 300,
                "buildings": [
                    {"key": k, "target_level": v}
                    for k, v in (
                        ("b1", 24),
                        ("b2", 22),
                        ("b3", 23),
                        ("b4", 18),
                        ("b5", 24),
                        ("b7", 8),
                        ("b8", 8),
                        ("b9", 12),
                        ("b10", 12),
                        ("b11", 12),
                        ("b12", 12),
                        ("b13", 12),
                        ("b14", 12),
                    )
                ],
            },
            {
                "slot": 2,
                "slot_index": 2,
                "planet_id": 102,
                "coords": "02:380:02",
                "name": "Col",
                "is_placeholder": False,
                "planet_status": "colonized",
                "is_central_planet": False,
                "pays_for_research": False,
                "temperature": 25,
                "temperature_c": 25,
                "fields_max": 300,
                "buildings": [
                    {"key": k, "target_level": v}
                    for k, v in (
                        ("b1", 24),
                        ("b2", 22),
                        ("b3", 14),
                        ("b4", 18),
                        ("b5", 25),
                        ("b7", 8),
                        ("b8", 0),
                        ("b9", 0),
                        ("b10", 5),
                        ("b11", 12),
                        ("b12", 12),
                        ("b13", 12),
                        ("b14", 12),
                    )
                ],
            },
        ],
    }
    cfg = StrategyConfig(planner_mode="ai_planner", planner_valuation="starbase", ai_pig_build_value_enabled=True)
    plan = run_ai_planner(
        st,
        target,
        params={
            "reward_weeks": 2,
            "ga_generations": 0,
            "planner_valuation": "starbase",
            "payback_window_days": 0.0,
            "ai_pig_build_value_enabled": True,
        },
        starbase_config=cfg,
    )
    summary = plan["summary"]
    assert summary["prices"]["metal"] > 2.0 * summary["prices"]["pig_iron"]
    # Previously old rollout immediately disabled smelting at t=0.0 and flip-flopped 41 times;
    # now zero flip-flops during the 36h idle-Pig window and hysteresis keeps total toggles low.
    early_events = [ev for ev in plan["smelting"]["smelting_events"] if float(ev.get("time_hours", 0.0)) <= 36.0]
    assert early_events == []
    assert summary["smelting_toggles_count"] <= 25
    assert plan["smelting"]["metal_smelted"] > 40_000_000


def test_furnace_toggles_24h_dashboard_counter(tmp_path: Path) -> None:
    """Dashboard payload exposes `furnace_toggles_24h` per planet from live executed DB actions."""
    import time

    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text('{"planner_mode":"priority","auto_throttle_blast_furnace":true}\n', encoding="utf-8")
    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.current_url = "https://spaceinvasion.bitmeup.com/indexInternal.es"
    st = _empire_state(
        (_planet(12454, "02:379:06", b2=25, b2_pct=100), _planet(12476, "02:380:12", b2=25, b2_pct=0)),
        ts=BASE_TS,
    )
    mock_client.read_full_snapshot.return_value = st
    mock_client.last_snapshot_observed_active_planet = True
    mock_client.state_cache_hint = None
    bridge = GameApiBridge(
        debug_port=19999,
        env_file=tmp_path / "no.env",
        config_path=cfg_path,
        db_path=tmp_path / "toggles.db",
        log_dir=None,
        client_factory=lambda _: mock_client,
        ensure_session_fn=lambda: None,
    )
    try:
        bridge.state_cache.record_state(
            st,
            fetched_buildings=True,
            fetched_research=True,
            fetched_shipyard=True,
            fetched_home=True,
            observed_active_planet=True,
        )
        t_now = time.time()
        mock_exec = MagicMock(
            side_effect=lambda _c, _s, action, **_kw: ExecutionResult(
                executed=True, dry_run=bool(action.reason == "dry"), action=action, message="ok", validated=True
            )
        )
        with patch.object(ActionExecutor, "execute_action", mock_exec):
            # 1 stale toggle >24h ago must NOT count.
            with patch("time.time", return_value=t_now - 90_000.0):
                bridge.handle_command(
                    {
                        "command": "throttle_building",
                        "planet_id": 12454,
                        "building_id": 2,
                        "percentage": 0,
                        "reason": "stale",
                        "dry_run": False,
                    }
                )
            # 1 dry-run toggle within 24h must NOT count.
            bridge.handle_command(
                {
                    "command": "throttle_building",
                    "planet_id": 12454,
                    "building_id": 2,
                    "percentage": 0,
                    "reason": "dry",
                    "dry_run": True,
                }
            )
            # 2 live toggles on 12454 + 1 live toggle on 12476 within 24h MUST count.
            with patch("time.time", return_value=t_now - 3600.0):
                bridge.handle_command(
                    {
                        "command": "throttle_building",
                        "planet_id": 12454,
                        "building_id": 2,
                        "percentage": 0,
                        "reason": "pause",
                        "dry_run": False,
                    }
                )
            with patch("time.time", return_value=t_now - 600.0):
                bridge.handle_command(
                    {
                        "command": "throttle_building",
                        "planet_id": 12454,
                        "building_id": 2,
                        "percentage": 100,
                        "reason": "resume",
                        "dry_run": False,
                    }
                )
            resp = bridge.handle_command(
                {
                    "command": "throttle_building",
                    "planet_id": 12476,
                    "building_id": 2,
                    "percentage": 100,
                    "reason": "enable",
                    "dry_run": False,
                }
            )
        assert resp["executed"] is True
        bridge.publish_snapshot()
        dash = bridge.get_dashboard()
        assert dash["furnace_toggles_24h"] == {"12454": 2, "12476": 1}
        assert dash["planet_economies"]["12454"]["furnace_toggles_24h"] == 2
        assert dash["planet_economies"]["12476"]["furnace_toggles_24h"] == 1
        acts, _ = reconcile_live_ai_actions(st, {"created_ts": BASE_TS, "steps": []}, StrategyConfig())
        assert isinstance(acts, list)
    finally:
        bridge.close()
