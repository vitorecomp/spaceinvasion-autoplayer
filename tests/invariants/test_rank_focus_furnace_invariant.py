"""Demand-driven Blast furnace invariants for `economy_focus='rank'` (`rank-focus`).

Tagged ``@pytest.mark.invariants``. Protects against `b2` turning ON for the Starbase sink in
`rank` mode while preserving funded non-starbase Metal smelting, >=99%/95% Pig storage overflow
hysteresis, and byte-identical furnace behavior in `starbases` and `growth` modes. Never delete.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from backend.core.config import StrategyConfig
from backend.core.economy_focus import ECONOMY_FOCUS_GROWTH, ECONOMY_FOCUS_RANK, ECONOMY_FOCUS_STARBASES
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.core.starbase_hub_truth import HUB_TRUTH_META_KEY
from backend.planner.heuristics import plan_actions, plan_ai_blast_furnace_throttles

pytestmark = pytest.mark.invariants

BASE_TS: float = 1_795_950_000.0


def _make_planet(
    pid: int,
    coords: str,
    *,
    b2_pct: int = 100,
    pig: int = 12_000_000,
    metal: int = 500_000,
    pig_cap: int = 50_000_000,
    metal_cap: int = 50_000_000,
    b8: int = 0,
    b9: int = 12,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"P{pid}",
        coords=coords,
        planet_type="normal",
        temperature=25,
        fields_used=180,
        fields_max=320,
        energy=EnergyBalance(produced=45_000, used=28_000),
        buildings={"b1": 31, "b2": 26, "b3": 28, "b4": 24, "b5": 30, "b7": 10, "b8": b8, "b9": b9, "b10": 10},
        resources=Resources(pig_iron=pig, metal=metal, kryptonite=4_000_000, spice=4_000_000),
        storage=Resources(pig_iron=pig_cap, metal=metal_cap, kryptonite=50_000_000, spice=25_000_000),
        ships={"s3": 500, "s16": 97} if b8 > 0 else {"s3": 100},
        economy_rates={"resource1": 100, "resource2": b2_pct, "resource3": 100, "resource4": 100},
    )


def _make_empire(*, b2_pct: int, col_pig: int = 12_000_000, col_metal: int = 500_000) -> GameState:
    hub = _make_planet(100, "02:380:01", b2_pct=b2_pct, pig=10_000_000, metal=2_000_000, b8=14, b9=13)
    col1 = _make_planet(201, "02:380:05", b2_pct=b2_pct, pig=col_pig, metal=col_metal)
    col2 = _make_planet(202, "02:380:08", b2_pct=b2_pct, pig=15_000_000, metal=500_000)
    return GameState(
        universe_id=31,
        user_id=103603,
        nickname="cmdr",
        timestamp=BASE_TS,
        speedup_factor=20.0,
        active_planet_id=100,
        planets=[hub, col1, col2],
        researches={"r1": 14, "r2": 10, "r15": 2},
        raid_stats={
            HUB_TRUTH_META_KEY: {
                "weights": {"pig_iron": 0.0, "metal": 1.0, "kryptonite": 0.25, "spice": 0.01},
                "binding": "metal",
                "raw_binding": "metal",
                "pig_build_value": 0.0,
                "pig_headroom": 0.0,
                "evaluated_ts": BASE_TS,
            }
        },
    )


def _rank_cfg() -> StrategyConfig:
    return StrategyConfig(
        planner_mode="ai_planner",
        planner_valuation="starbase",
        economy_focus=ECONOMY_FOCUS_RANK,
        ai_adaptive_execution=True,
        allow_multi_planet=True,
        allow_transport=True,
        auto_throttle_blast_furnace=True,
        max_planets=14,
        starbase_program_enabled=True,
        starbase_sink_enabled=True,
        starbase_value_enabled=True,
        ai_pig_build_value_enabled=True,
    )


def test_invariant_rank_never_runs_blast_furnaces_for_starbase_sink() -> None:
    """In `rank` mode, Blast furnaces NEVER turn ON for Starbase sink orders and running furnaces pause to 0%."""
    cfg = _rank_cfg()
    ai_plan = {
        "created_ts": BASE_TS,
        "summary": {
            "valuation": "points",
            "prices": {"pig_iron": 1.0, "metal": 1.0, "kryptonite": 1.0, "spice": 0.0},
        },
        "steps": [],
    }
    starbase_sink_order = PlannedAction(
        priority="P2",
        kind="BUILD_SHIP",
        planet_id=100,
        planet_coords="02:380:01",
        target_id=16,
        target_name="Imperial starbase",
        target_level=1,
        cost=Resources(metal=3_000_000, kryptonite=2_000_000, spice=500_000),
        missing=Resources(metal=1_000_000),
        reason="Starbase sink: queue 1 Imperial starbase",
        executable_now=False,
    )

    # All 3 planets start with b2=0% -> ZERO furnaces may switch ON even with idle_complete + surplus + starbase sink!
    st_off = _make_empire(b2_pct=0)
    acts_off = plan_ai_blast_furnace_throttles(
        st_off,
        [starbase_sink_order],
        [],
        cfg,
        enable_donor_smelting=True,
        enable_surplus_smelting=True,
        idle_complete_pids={100, 201, 202},
        ai_plan_result=ai_plan,
        now_ts=BASE_TS,
    )
    assert [a for a in acts_off if a.target_level == 100] == []

    # All 3 planets start with b2=100% -> ALL 3 must pause to 0% when only Starbase sink wants Metal!
    st_on = _make_empire(b2_pct=100)
    acts_on = plan_ai_blast_furnace_throttles(
        st_on,
        [starbase_sink_order],
        [],
        cfg,
        enable_donor_smelting=True,
        enable_surplus_smelting=True,
        idle_complete_pids={100, 201, 202},
        ai_plan_result=ai_plan,
        now_ts=BASE_TS,
    )
    off_pids = {a.planet_id for a in acts_on if a.target_level == 0}
    assert off_pids == {100, 201, 202}
    assert [a for a in acts_on if a.target_level == 100] == []


def test_invariant_rank_runs_furnace_only_for_funded_non_starbase_metal_gap() -> None:
    """In `rank` mode, a funded non-starbase Metal gap turns b2 ON, while an unfunded Pig step keeps b2 OFF."""
    cfg = _rank_cfg()
    st_off = _make_empire(b2_pct=0, col_pig=12_000_000, col_metal=500_000)

    # Unfunded on Pig iron (missing Pig > 0 AND missing Metal > 0) -> b2 MUST stay OFF (never burn needed Pig!).
    unfunded_step = PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=201,
        planet_coords="02:380:05",
        target_id=5,
        target_name="Fusion plant",
        target_level=31,
        cost=Resources(pig_iron=18_000_000, metal=3_000_000, kryptonite=2_000_000),
        missing=Resources(pig_iron=6_000_000, metal=2_500_000),
        reason="AI-Planner #1: Fusion plant L31",
        executable_now=False,
    )
    acts_unfunded = plan_ai_blast_furnace_throttles(
        st_off, [unfunded_step], [], cfg, enable_donor_smelting=False, enable_surplus_smelting=True, now_ts=BASE_TS
    )
    assert [a for a in acts_unfunded if a.planet_id == 201 and a.target_level == 100] == []

    # Pig iron is funded (missing.pig_iron == 0) with a real Metal gap -> colony 201 b2 MUST switch ON to 100%!
    funded_step = PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=201,
        planet_coords="02:380:05",
        target_id=5,
        target_name="Fusion plant",
        target_level=31,
        cost=Resources(pig_iron=10_000_000, metal=3_000_000, kryptonite=2_000_000),
        missing=Resources(pig_iron=0, metal=2_500_000),
        reason="AI-Planner #1: Fusion plant L31",
        executable_now=False,
    )
    acts_funded = plan_ai_blast_furnace_throttles(
        st_off, [funded_step], [], cfg, enable_donor_smelting=False, enable_surplus_smelting=True, now_ts=BASE_TS
    )
    on_pids = {a.planet_id for a in acts_funded if a.target_level == 100}
    assert 201 in on_pids
    assert 100 not in on_pids and 202 not in on_pids


def test_invariant_rank_pig_storage_overflow_99_on_95_off_hysteresis() -> None:
    """In `rank` mode, Pig overflow backstop turns b2 ON at >=99%, holds ON down to 95%, and pauses below 95%."""
    cfg = _rank_cfg()
    cap = 50_000_000

    # 99.0% full while OFF -> MUST switch ON to 100% (overflow backstop).
    st_99_off = _make_empire(b2_pct=0, col_pig=int(cap * 0.99))
    acts_99 = plan_ai_blast_furnace_throttles(st_99_off, [], [], cfg, now_ts=BASE_TS)
    assert {a.planet_id for a in acts_99 if a.target_level == 100} == {201}

    # 96.0% full while already ON -> MUST stay ON (no pause action emitted for 201; 100 & 202 pause).
    st_96_on = _make_empire(b2_pct=100, col_pig=int(cap * 0.96))
    acts_96_on = plan_ai_blast_furnace_throttles(st_96_on, [], [], cfg, now_ts=BASE_TS)
    assert 201 not in {a.planet_id for a in acts_96_on if a.target_level == 0}
    assert {100, 202}.issubset({a.planet_id for a in acts_96_on if a.target_level == 0})

    # 96.0% full while OFF -> MUST stay OFF (below 99% activation threshold).
    st_96_off = _make_empire(b2_pct=0, col_pig=int(cap * 0.96))
    acts_96_off = plan_ai_blast_furnace_throttles(st_96_off, [], [], cfg, now_ts=BASE_TS)
    assert [a for a in acts_96_off if a.planet_id == 201 and a.target_level == 100] == []

    # 94.0% full while ON -> MUST pause to 0% (below 95% release threshold).
    st_94_on = _make_empire(b2_pct=100, col_pig=int(cap * 0.94))
    acts_94_on = plan_ai_blast_furnace_throttles(st_94_on, [], [], cfg, now_ts=BASE_TS)
    assert 201 in {a.planet_id for a in acts_94_on if a.target_level == 0}

    # Heuristic mode (`plan_actions`): when a Hub convoy can drain Pig below 99%, b2 stays OFF (#1491 #4);
    # when transport is disabled so no convoy drains Pig, b2 enables at >=99% to prevent overflow!
    heur_tr_cfg = replace(cfg, planner_mode="heuristic", allow_galaxy_scan=False, allow_transport=True)
    heur_tr_acts = plan_actions(st_99_off, config=heur_tr_cfg, now_ts=BASE_TS)
    assert any(a.kind == "TRANSPORT" and a.planet_id == 201 and a.cost.pig_iron > 0 for a in heur_tr_acts)
    assert not any(a.kind == "THROTTLE_BUILDING" and a.target_id == 2 and a.target_level == 100 for a in heur_tr_acts)

    heur_no_tr_cfg = replace(cfg, planner_mode="heuristic", allow_galaxy_scan=False, allow_transport=False)
    heur_acts = plan_actions(st_99_off, config=heur_no_tr_cfg, now_ts=BASE_TS)
    b2_throttles = [a for a in heur_acts if a.kind == "THROTTLE_BUILDING" and a.target_id == 2]
    assert any(a.planet_id == 201 and a.target_level == 100 for a in b2_throttles)
    assert not any(a.planet_id in (100, 202) and a.target_level == 100 for a in b2_throttles)

    # Planned outgoing Hub convoy draining Pig below 99% suppresses overflow smelting (#1491 #4).
    convoy_out = PlannedAction(
        priority="P2",
        kind="TRANSPORT",
        planet_id=201,
        planet_coords="02:380:05",
        target_id=100,
        target_name="Hub convoy -> 02:380:01",
        cost=Resources(pig_iron=15_000_000),
        reason="Hub convoy: drain Pig iron",
        executable_now=True,
    )
    acts_convoy = plan_ai_blast_furnace_throttles(st_99_off, [], [convoy_out], cfg, now_ts=BASE_TS)
    assert [a for a in acts_convoy if a.planet_id == 201 and a.target_level == 100] == []


def test_invariant_rank_furnaces_pause_outside_start_horizon_or_when_non_metal_unfunded() -> None:
    """In `rank` mode, furnaces pause when a waiting step is outside start horizon or unfunded on Kry."""
    cfg = _rank_cfg()
    st_on = _make_empire(b2_pct=100, col_pig=12_000_000, col_metal=500_000)

    # Funded step whose build queue is busy for 24h (far outside <1h smelt runway) -> local + donors pause to 0%!
    distant_step = PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=201,
        planet_coords="02:380:05",
        target_id=5,
        target_name="Fusion plant",
        target_level=31,
        cost=Resources(pig_iron=10_000_000, metal=3_000_000, kryptonite=2_000_000),
        missing=Resources(pig_iron=0, metal=2_500_000),
        reason="AI-Planner #1: Fusion plant L31",
        executable_now=False,
    )
    acts_far = plan_ai_blast_furnace_throttles(
        st_on,
        [distant_step],
        [],
        cfg,
        in_progress_rem_by_planet={201: 24.0 * 3600.0},
        enable_donor_smelting=True,
        enable_surplus_smelting=True,
        now_ts=BASE_TS,
    )
    assert {a.planet_id for a in acts_far if a.target_level == 0} == {100, 201, 202}

    # Unfunded on Kryptonite (local & empire short of Kry) -> b2 stays OFF!
    st_off = _make_empire(b2_pct=0, col_pig=12_000_000, col_metal=500_000)
    unfunded_kry = PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=201,
        planet_coords="02:380:05",
        target_id=3,
        target_name="Kryptonite mine",
        target_level=29,
        cost=Resources(pig_iron=10_000_000, metal=3_000_000, kryptonite=40_000_000),
        missing=Resources(pig_iron=0, metal=2_500_000, kryptonite=36_000_000),
        reason="AI-Planner #1: Kryptonite mine L29",
        executable_now=False,
    )
    acts_kry = plan_ai_blast_furnace_throttles(
        st_off,
        [unfunded_kry],
        [],
        cfg,
        enable_donor_smelting=True,
        enable_surplus_smelting=True,
        now_ts=BASE_TS,
    )
    assert [a for a in acts_kry if a.target_level == 100] == []


def test_invariant_rank_hub_funded_research_not_blocked_by_unfunded_sibling_build() -> None:
    """In `rank` mode, a funded Hub RESEARCH step needing Metal keeps b2 ON even with an unfunded sibling BUILD."""
    cfg = _rank_cfg()
    funded_research = PlannedAction(
        priority="P1",
        kind="RESEARCH",
        planet_id=100,
        planet_coords="02:380:01",
        target_id=1,
        target_name="Mining technology",
        target_level=15,
        cost=Resources(pig_iron=0, metal=5_000_000, kryptonite=3_000_000),
        missing=Resources(pig_iron=0, metal=3_000_000),
        reason="AI-Planner #1: Mining technology L15",
        executable_now=False,
    )
    unfunded_build = PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=100,
        planet_coords="02:380:01",
        target_id=3,
        target_name="Kryptonite mine",
        target_level=29,
        cost=Resources(pig_iron=23_000_000, metal=4_000_000, kryptonite=2_000_000),
        missing=Resources(pig_iron=13_000_000, metal=2_000_000),
        reason="AI-Planner #2: Kryptonite mine L29",
        executable_now=False,
    )

    # Hub already ON (100%) -> MUST stay ON (never shut off because sibling BUILD needs 13M Pig).
    st_on = _make_empire(b2_pct=100)
    acts_on = plan_ai_blast_furnace_throttles(
        st_on, [funded_research, unfunded_build], [], cfg, enable_donor_smelting=False, now_ts=BASE_TS
    )
    assert not any(a.planet_id == 100 and a.target_level == 0 for a in acts_on)

    # Hub starts OFF (0%) -> MUST enable to 100% for the funded idle-lab RESEARCH step.
    st_off = _make_empire(b2_pct=0)
    acts_off = plan_ai_blast_furnace_throttles(
        st_off, [funded_research, unfunded_build], [], cfg, enable_donor_smelting=False, now_ts=BASE_TS
    )
    assert any(a.planet_id == 100 and a.target_level == 100 for a in acts_off)


def test_invariant_rank_skips_boost_prep_furnace_lock() -> None:
    """In `rank` mode, boost-prep Phase 4 and live multi-production boosts NEVER lock idle furnaces at 100%."""
    import datetime as dt

    boost_iso = dt.datetime.fromtimestamp(BASE_TS + 600.0, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    live_stack = {"boost_events": [{"kind": "multi_production", "multiplier": 2.0, "active": True}]}
    st_off = replace(
        _make_empire(b2_pct=0), raid_stats={**_make_empire(b2_pct=0).raid_stats, "economy_stacking": live_stack}
    )
    st_on = replace(
        _make_empire(b2_pct=100), raid_stats={**_make_empire(b2_pct=100).raid_stats, "economy_stacking": live_stack}
    )
    cfg_rank = replace(_rank_cfg(), boost_day_start_utc=boost_iso)

    # AI-planner mode: 0% stays OFF, 100% pauses to 0% despite Phase 4 boost-day & live 2x multi-prod.
    assert [
        a for a in plan_ai_blast_furnace_throttles(st_off, [], [], cfg_rank, now_ts=BASE_TS) if a.target_level == 100
    ] == []
    assert {
        a.planet_id
        for a in plan_ai_blast_furnace_throttles(st_on, [], [], cfg_rank, now_ts=BASE_TS)
        if a.target_level == 0
    } == {100, 201, 202}

    # Heuristic mode (`plan_actions`): never locks at 100% in rank mode.
    heur_rank = replace(cfg_rank, planner_mode="heuristic", allow_galaxy_scan=False, allow_transport=False)
    heur_acts = plan_actions(st_off, config=heur_rank, now_ts=BASE_TS)
    assert not any(a.kind == "THROTTLE_BUILDING" and a.target_id == 2 and a.target_level == 100 for a in heur_acts)

    # Control: `starbases` mode STILL engages the boost-prep 100% furnace lock.
    cfg_sb = replace(cfg_rank, economy_focus=ECONOMY_FOCUS_STARBASES)
    sb_acts = plan_ai_blast_furnace_throttles(st_off, [], [], cfg_sb, now_ts=BASE_TS)
    assert {a.planet_id for a in sb_acts if a.target_level == 100} == {100, 201, 202}


def test_invariant_rank_donor_smelting_excludes_waiting_planet_own_kry_from_pool() -> None:
    """In `rank` mode, donor smelting checks Kry/Spice shortfalls against OTHER planets' stock (no double-count)."""
    cfg = _rank_cfg()
    # Colony 201 has 6M Kry, needs 10M Kry (missing 4M Kry + 2M Metal). Hub & col2 have 0 Kry -> empire short!
    hub_zero = replace(
        _make_planet(100, "02:380:01", b2_pct=0, pig=15_000_000, metal=0, b8=14, b9=13),
        resources=Resources(pig_iron=15_000_000, metal=0, kryptonite=0, spice=4_000_000),
    )
    col1 = replace(
        _make_planet(201, "02:380:05", b2_pct=0, pig=15_000_000, metal=0),
        resources=Resources(pig_iron=15_000_000, metal=0, kryptonite=6_000_000, spice=4_000_000),
    )
    col2_zero = replace(
        _make_planet(202, "02:380:08", b2_pct=0, pig=15_000_000, metal=0),
        resources=Resources(pig_iron=15_000_000, metal=0, kryptonite=0, spice=4_000_000),
    )
    base = _make_empire(b2_pct=0)
    st_short = replace(base, planets=[hub_zero, col1, col2_zero])
    step_need_kry = PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=201,
        planet_coords="02:380:05",
        target_id=3,
        target_name="Kryptonite mine",
        target_level=29,
        cost=Resources(pig_iron=10_000_000, metal=2_000_000, kryptonite=10_000_000),
        missing=Resources(pig_iron=0, metal=2_000_000, kryptonite=4_000_000),
        reason="AI-Planner #1: Kryptonite mine L29",
        executable_now=False,
    )
    acts_short = plan_ai_blast_furnace_throttles(
        st_short, [step_need_kry], [], cfg, enable_donor_smelting=True, enable_surplus_smelting=True, now_ts=BASE_TS
    )
    assert [a for a in acts_short if a.target_level == 100] == []

    # When Hub holds 5M Kry (>= 4M missing on col1), empire CAN fund Kry -> donors smelt for the 2M Metal gap!
    hub_funded = replace(
        hub_zero, resources=Resources(pig_iron=15_000_000, metal=0, kryptonite=5_000_000, spice=4_000_000)
    )
    st_funded = replace(base, planets=[hub_funded, col1, col2_zero])
    acts_funded = plan_ai_blast_furnace_throttles(
        st_funded, [step_need_kry], [], cfg, enable_donor_smelting=True, enable_surplus_smelting=True, now_ts=BASE_TS
    )
    assert any(a.planet_id in (100, 202) and a.target_level == 100 for a in acts_funded)


@pytest.mark.parametrize("mode", [ECONOMY_FOCUS_STARBASES, ECONOMY_FOCUS_GROWTH])
def test_invariant_starbases_and_growth_furnaces_stay_unchanged(mode: str) -> None:
    """`starbases` and `growth` still keep healthy Metal-binding furnaces ON (byte-identical behavior)."""
    cfg = replace(_rank_cfg(), economy_focus=mode)
    st_off = _make_empire(b2_pct=0)
    acts = plan_ai_blast_furnace_throttles(
        st_off,
        [],
        [],
        cfg,
        enable_donor_smelting=True,
        enable_surplus_smelting=True,
        now_ts=BASE_TS,
    )
    assert {a.planet_id for a in acts if a.target_level == 100} == {100, 201, 202}
