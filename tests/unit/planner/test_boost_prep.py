"""Unit and invariant tests for `boost-prep` Commit 1 (Page 18, `#1342` guards a-f)."""

from __future__ import annotations

import ast
import datetime as dt
from pathlib import Path
from types import SimpleNamespace
from typing import cast

from backend.core import catalog
from backend.core.action_priority import ai_tick_rank_key
from backend.core.boost_prep import (
    BOOST_PREP_NOTIFICATION_CATEGORY,
    BOOST_PREP_REASON_PREFIX,
    BOOST_PREP_WAREHOUSE_MIN_ROI,
    ECONOMY_STACKING_META_KEY,
    build_boost_prep_forecast_summary,
    compute_boost_prep_warehouse_needs,
    resolve_boost_prep_phase,
)
from backend.core.config import StrategyConfig
from backend.core.model import (
    EnergyBalance,
    GameState,
    PlanetState,
    PlannedAction,
    QueueJob,
    Resources,
    SpeedBonusStatus,
)
from backend.core.settings import SettingsValidationError, validate_config_patch
from backend.planner._boost_prep_plan import (
    merge_boost_prep_warehouse_actions,
    plan_boost_prep_furnace_lock_for_planet,
    plan_boost_prep_warehouse_actions,
)
from backend.planner.heuristics import (
    plan_actions,
    plan_ai_blast_furnace_throttles,
)
from backend.planner.heuristics._assembly_rank import plan_band_sort_key
from backend.planner.heuristics._end_date import pick_eligible_lender_step
from backend.planner.storage_truth import merge_storage_truth_actions
from backend.runtime.bridge._boost_prep import (
    attach_boost_prep_to_state,
    get_boost_prep_dashboard_summary,
    maybe_emit_boost_prep_t30_notification,
)
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._db_gateway import RuntimeDatabaseGateway
from backend.runtime.bridge._plan_helpers import (
    dedupe_and_sort_hybrid_actions,
    extract_ai_resource_targets,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
TARGET_UTC = "2026-12-03T12:00:00Z"
TARGET_TS = dt.datetime(2026, 12, 3, 12, 0, 0, tzinfo=dt.timezone.utc).timestamp()


def _make_planet(
    pid: int,
    coords: str,
    *,
    name: str = "Colony",
    buildings: dict[str, int] | None = None,
    resources: Resources | None = None,
    storage: Resources | None = None,
    fields_used: int = 150,
    fields_max: int = 310,
    temperature: int = 20,
    energy: EnergyBalance | None = None,
    economy_rates: dict[str, int] | None = None,
) -> PlanetState:
    bmap = (
        dict(buildings)
        if buildings is not None
        else {"b1": 34, "b2": 29, "b3": 32, "b4": 22, "b7": 12, "b17": 1, "b11": 10, "b12": 8, "b13": 10, "b14": 7}
    )
    sto = storage or Resources(112_640_000, 25_600_000, 102_400_000, 12_800_000)
    res = resources or Resources(10_000_000, 10_000_000, 10_000_000, 5_000_000)
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        planet_type="normal",
        fields_used=fields_used,
        fields_max=fields_max,
        temperature=temperature,
        resources=res,
        storage=sto,
        energy=energy or EnergyBalance(produced=50_000, used=10_000),
        buildings=bmap,
        economy_rates=dict(economy_rates or {"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100}),
    )


def _make_state(
    planets: list[PlanetState],
    *,
    speedup: float = 20.0,
    researches: dict[str, int] | None = None,
    active_queues: list[QueueJob] | None = None,
    raid_stats: dict[str, object] | None = None,
    speed_bonus: SpeedBonusStatus | None = None,
) -> GameState:
    return GameState(
        universe_id=100,
        user_id=42,
        nickname="Commander",
        timestamp=TARGET_TS,
        active_planet_id=planets[0].planet_id if planets else None,
        planets=tuple(planets),
        researches=dict(researches or {"r1": 14, "r2": 12}),
        active_queues=tuple(active_queues or ()),
        speedup_factor=speedup,
        raid_stats=dict(raid_stats or {}),
        speed_bonus=speed_bonus,
    )


def _fake_ctx(db: RuntimeDatabaseGateway | None, cfg: StrategyConfig) -> BridgeContext:
    return cast(BridgeContext, SimpleNamespace(db=db, strategy_config=cfg))


def test_boost_day_start_utc_setting_defaults_empty_and_validates_iso_utc() -> None:
    cfg = StrategyConfig()
    assert cfg.boost_day_start_utc == ""
    valid = validate_config_patch({"boost_day_start_utc": "2026-12-03T12:00:00Z"})
    assert valid["boost_day_start_utc"] == "2026-12-03T12:00Z"
    valid_min = validate_config_patch({"boost_day_start_utc": "2026-12-03T12:00Z"})
    assert valid_min["boost_day_start_utc"] == "2026-12-03T12:00Z"
    try:
        validate_config_patch({"boost_day_start_utc": "not-a-timestamp"})
    except (SettingsValidationError, ValueError) as exc:
        assert "boost_day_start_utc" in str(exc)
    else:
        raise AssertionError("Expected validation error for invalid boost_day_start_utc")


def test_guard_a_empty_setting_no_live_boost_preserves_byte_identical_plans() -> None:
    hub = _make_planet(1, "01:010:04", name="Homeworld", fields_max=254)
    col = _make_planet(2, "01:010:05", name="Colony 2")
    state = _make_state([hub, col])
    cfg = StrategyConfig(allow_multi_planet=True, auto_throttle_blast_furnace=True)

    phase = resolve_boost_prep_phase(cfg, {}, now_ts=TARGET_TS - 12 * 3600)
    assert phase.phase == "off"
    assert not phase.warehouses_active
    assert not phase.furnace_lock_active
    assert not phase.t30_notify_due
    assert build_boost_prep_forecast_summary(state, cfg, {}, now_ts=TARGET_TS - 12 * 3600) is None
    assert get_boost_prep_dashboard_summary(_fake_ctx(None, cfg), state, now_ts=TARGET_TS - 12 * 3600) is None
    assert attach_boost_prep_to_state(_fake_ctx(None, cfg), state, cfg, now_ts=TARGET_TS - 12 * 3600) is state

    base_actions = [
        PlannedAction(
            priority="P2",
            kind="BUILD",
            planet_id=2,
            planet_coords="01:010:05",
            target_id=1,
            target_name="Pig iron mine",
            target_level=25,
            cost=Resources(100_000, 50_000, 0, 0),
            reason="AI-Planner #1: mine",
            executable_now=True,
        )
    ]
    assert merge_boost_prep_warehouse_actions(state, cfg, base_actions, now_ts=TARGET_TS - 12 * 3600) == base_actions
    assert not any(
        str(a.reason or "").startswith(BOOST_PREP_REASON_PREFIX)
        for a in plan_actions(state, config=cfg, now_ts=TARGET_TS - 12 * 3600)
    )
    assert plan_boost_prep_furnace_lock_for_planet(state, col, cfg, now_ts=TARGET_TS - 12 * 3600) == (False, None)


def test_phase1_t48_forecast_read_only_and_warnings() -> None:
    hub = _make_planet(
        1,
        "01:010:04",
        name="Homeworld",
        fields_max=254,
        resources=Resources(10_000_000, 10_000_000, 10_000_000, 8_000_000),
        storage=Resources(3_520_000, 3_200_000, 3_200_000, 10_000_000),
        economy_rates={"resource1": 100, "resource2": 0, "resource3": 100, "resource4": 100},
    )
    col = _make_planet(2, "01:010:05", name="Colony 2")
    sb = SpeedBonusStatus(
        active_until_ts=TARGET_TS + 12 * 3600,
        spice_first=1_000_000_000,
        spice_own=1_800_000,
    )
    state = _make_state([hub, col], speed_bonus=sb)
    cfg = StrategyConfig(boost_day_start_utc=TARGET_UTC)
    now_t36 = TARGET_TS - 36 * 3600

    phase = resolve_boost_prep_phase(cfg, {}, now_ts=now_t36)
    assert phase.phase == "forecast"
    assert not phase.warehouses_active
    assert not phase.furnace_lock_active
    assert not phase.t30_notify_due
    assert plan_boost_prep_warehouse_actions(state, cfg, now_ts=now_t36) == []

    summary = build_boost_prep_forecast_summary(state, cfg, {}, now_ts=now_t36)
    assert summary is not None
    assert summary["phase"] == "forecast"
    assert summary["prep_mode"] == "prep_a"
    assert int(cast(int, summary["missing_warehouses_count"])) > 0
    assert float(cast(float, summary["missing_warehouses_cost_meq"])) > 0.0
    assert summary["furnaces_at_100"] == 1
    assert summary["furnaces_total"] == 2
    assert summary["hub_spice_fill_pct"] == 80.0
    assert summary["speed_bonus_ok"] is False
    warns = cast(list[str], summary["warnings"])
    assert any("defaulting to Prep-A" in w for w in warns)
    assert any("active_until ends before T+24h" in w for w in warns)
    assert any("20x->10x Speed-Up cliff" in w for w in warns)


def test_phase2_dynamic_1p5x_roi_skips_b13_l11_and_differentiates_prep_a_vs_prep_b() -> None:
    # Real Page 18 (16 Dec) numbers: b1=34, b2=29, b3=32, b4=22, r1=14, 20x speedup:
    # - b13 L10 (102.4M) vs 105.5M K -> L11 saves 3.1M K (~2.58M M-eq) vs 1.82M cost -> 1.41x (< 1.5x -> SKIPPED)
    # - b11 L10 (112.64M) vs 206.2M P (Prep-A) -> L11 clears >= 1.5x; L12 (225.28M -> 450.56M) only clears under Prep-B!
    # - b12 L8 (25.6M) vs 42.1M M (Prep-A) -> L9 clears >= 1.5x under Prep-A, skipped under Prep-B (1x Metal = 8.4M)!
    p_cap_10 = int(round(int(catalog.building_level_stats(11, 10)["storage_capacity"]) * 1.10))
    m_cap_8 = int(catalog.building_level_stats(12, 8)["storage_capacity"])
    k_cap_10 = int(catalog.building_level_stats(13, 10)["storage_capacity"])
    s_cap_7 = int(catalog.building_level_stats(14, 7)["storage_capacity"])
    col_a = _make_planet(
        2,
        "01:010:05",
        buildings={
            "b1": 34,
            "b2": 29,
            "b3": 32,
            "b4": 22,
            "b7": 12,
            "b17": 1,
            "b11": 10,
            "b12": 8,
            "b13": 10,
            "b14": 7,
        },
        storage=Resources(p_cap_10, m_cap_8, k_cap_10, s_cap_7),
    )
    hub = _make_planet(
        1,
        "01:010:04",
        name="Homeworld",
        fields_max=254,
        buildings={"b1": 10, "b2": 10, "b3": 10, "b4": 10, "b7": 12, "b11": 12, "b12": 12, "b13": 12, "b14": 12},
        storage=Resources(500_000_000, 500_000_000, 500_000_000, 500_000_000),
    )
    now_t12 = TARGET_TS - 12 * 3600
    cfg = StrategyConfig(boost_day_start_utc=TARGET_UTC, allow_multi_planet=True)

    state_a = _make_state([hub, col_a], raid_stats={ECONOMY_STACKING_META_KEY: {"last_result": {"outcome": "1A"}}})
    needs_a = compute_boost_prep_warehouse_needs(state_a, cfg, prep_mode="prep_a", target_ts=TARGET_TS, now_ts=now_t12)
    wh_ids_a = {n.warehouse_id for n in needs_a if n.planet_id == 2}
    assert 13 not in wh_ids_a  # b13 L11 (~1.41x) strictly skipped by 1.5x ROI floor
    assert 11 in wh_ids_a and 12 in wh_ids_a  # Pig iron L11 + Metal L9 clear >= 1.5x under Prep-A
    assert all(n.one_day_roi >= BOOST_PREP_WAREHOUSE_MIN_ROI for n in needs_a)

    # AI-Planner (merge_storage_truth_actions) AND heuristic (plan_actions) parity in Phase 2
    ai_merged = merge_storage_truth_actions(state_a, cfg, [], now_ts=now_t12)
    assert any(
        a.planet_id == 2 and a.target_id == 12 and str(a.reason).startswith(BOOST_PREP_REASON_PREFIX) for a in ai_merged
    )
    heur_acts = plan_actions(state_a, config=cfg, now_ts=now_t12)
    assert any(
        a.planet_id == 2 and a.target_id == 12 and str(a.reason).startswith(BOOST_PREP_REASON_PREFIX) for a in heur_acts
    )

    # Prep-B (Outcome 1B): with b11=11 (225.28M), Prep-A needs NO b11 L12, whereas Prep-B surges to 273.5M -> queues b11 L12 (6.5x) and skips b12 L9!
    p_cap_11 = int(round(int(catalog.building_level_stats(11, 11)["storage_capacity"]) * 1.10))
    col_b = _make_planet(
        2,
        "01:010:05",
        buildings={
            "b1": 34,
            "b2": 29,
            "b3": 32,
            "b4": 22,
            "b7": 12,
            "b17": 1,
            "b11": 11,
            "b12": 8,
            "b13": 10,
            "b14": 7,
        },
        storage=Resources(p_cap_11, m_cap_8, k_cap_10, s_cap_7),
    )
    state_b = _make_state([hub, col_b], raid_stats={ECONOMY_STACKING_META_KEY: {"last_result": {"outcome": "1B"}}})
    phase_b = resolve_boost_prep_phase(cfg, {"last_result": {"outcome": "1B"}}, now_ts=now_t12)
    assert phase_b.prep_mode == "prep_b"
    assert phase_b.warehouses_active is True
    assert phase_b.furnace_lock_active is False
    needs_b_under_a = compute_boost_prep_warehouse_needs(
        state_b, cfg, prep_mode="prep_a", target_ts=TARGET_TS, now_ts=now_t12
    )
    assert 11 not in {n.warehouse_id for n in needs_b_under_a if n.planet_id == 2}
    needs_b = compute_boost_prep_warehouse_needs(state_b, cfg, prep_mode="prep_b", target_ts=TARGET_TS, now_ts=now_t12)
    wh_ids_b = {n.warehouse_id for n in needs_b if n.planet_id == 2}
    assert 11 in wh_ids_b  # Pig iron L12 clears ~6.5x under 1B
    assert 12 not in wh_ids_b  # Metal stays 1x under 1B (8.4M < 25.6M cap)
    assert 13 not in wh_ids_b  # b13 L11 still skipped (< 1.5x)


def test_guard_b_eta_cutoff_300_field_rule_and_free_fields_with_inflight() -> None:
    now_t6 = TARGET_TS - 6 * 3600
    cfg = StrategyConfig(boost_day_start_utc=TARGET_UTC, min_colony_fields=300, allow_multi_planet=True)

    # 1. Homeworld (254 fields < 300, but IS homeworld -> allowed)
    hw = _make_planet(1, "01:010:04", name="Homeworld", fields_used=200, fields_max=254)
    # 2. Fresh undersized colony (< 300 fields, 0 development -> MUST be skipped even when storage < 24h natural output)
    tiny_col = _make_planet(
        2,
        "01:010:05",
        name="Tiny Colony",
        fields_used=0,
        fields_max=180,
        buildings={},
        storage=Resources(50_000, 50_000, 50_000, 50_000),
    )
    # 3. Colony with 0 free fields after accounting for 1 in-flight building job
    full_inflight = _make_planet(3, "01:010:06", name="Full InFlight", fields_used=309, fields_max=310)
    # 4. Colony whose build queue + warehouse build time finishes AFTER T
    slow_eta = _make_planet(
        4,
        "01:010:07",
        name="Slow ETA",
        fields_used=150,
        fields_max=310,
        buildings={"b1": 34, "b2": 29, "b3": 32, "b4": 22, "b7": 0, "b11": 10, "b12": 8, "b13": 10, "b14": 7},
    )
    # 5. Healthy colony with room and fast builder -> MUST be queued
    good_col = _make_planet(5, "01:010:08", name="Good Colony", fields_used=150, fields_max=310)
    # 6. Control fresh >= 300-field colony with exact same low storage as tiny_col -> allowed!
    fresh_300_col = _make_planet(
        6,
        "01:010:09",
        name="Fresh 310",
        fields_used=0,
        fields_max=310,
        buildings={},
        storage=Resources(50_000, 50_000, 50_000, 50_000),
    )

    queues = [
        QueueJob(
            category="building",
            name="Pig iron mine",
            origin_coords="01:010:06",
            building_id=1,
            target_level=35,
            remaining_seconds=600,
            finish_ts=now_t6 + 600,
        ),
        QueueJob(
            category="building",
            name="Blast furnace",
            origin_coords="01:010:07",
            building_id=2,
            target_level=30,
            remaining_seconds=6 * 3600 + 300,
            finish_ts=TARGET_TS + 300,
        ),
    ]
    state = _make_state([hw, tiny_col, full_inflight, slow_eta, good_col, fresh_300_col], active_queues=queues)
    acts = plan_boost_prep_warehouse_actions(state, cfg, now_ts=now_t6)
    emitted_pids = {a.planet_id for a in acts}

    assert 1 in emitted_pids  # Homeworld allowed despite 254 < 300
    assert 5 in emitted_pids  # Healthy colony allowed
    assert 6 in emitted_pids  # Fresh >= 300-field colony allowed (control vs tiny_col)
    assert 2 not in emitted_pids  # Undersized fresh colony (< 300 fields) NEVER built
    assert 3 not in emitted_pids  # 0 free fields (incl. in-flight building) NEVER built
    assert 4 not in emitted_pids  # ETA finishes after T NEVER built


def test_guard_c_hub_lab_jit_and_starbase_priority_plus_colony_self_funding() -> None:
    now_t12 = TARGET_TS - 12 * 3600
    cfg = StrategyConfig(boost_day_start_utc=TARGET_UTC, allow_multi_planet=True)

    # Hub has stock for lab-16 + s16, with only 50k spare -> NOT enough for Hub b11 L11 or b12 L9!
    lab16_cost = Resources(4_000_000, 6_000_000, 5_000_000, 2_000_000)
    s16_unit = Resources(3_000_000, 2_000_000, 1_500_000, 750_000)
    hub_bld = {
        "b1": 34,
        "b2": 29,
        "b3": 32,
        "b4": 22,
        "b7": 12,
        "b8": 15,
        "b9": 13,
        "b17": 2,
        "b11": 10,
        "b12": 8,
        "b13": 10,
        "b14": 7,
    }
    hub_tight = _make_planet(
        1,
        "01:010:04",
        name="Homeworld",
        fields_max=254,
        buildings=hub_bld,
        resources=Resources(7_050_000, 8_050_000, 7_000_000, 3_000_000),
    )
    poor_col = _make_planet(
        2,
        "01:010:05",
        name="Poor Colony",
        resources=Resources(10_000, 10_000, 10_000, 10_000),
    )
    rich_col = _make_planet(
        3,
        "01:010:06",
        name="Rich Colony",
        resources=Resources(40_000_000, 40_000_000, 5_000_000, 5_000_000),
    )
    lab_act = PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=1,
        planet_coords="01:010:04",
        target_id=8,
        target_name="Research lab",
        target_level=16,
        cost=lab16_cost,
        missing=Resources(),
        reason="AI-Planner #1: Research lab L16 (lab-jit reserve)",
        executable_now=False,
    )
    s16_act = PlannedAction(
        priority="P2",
        kind="BUILD_SHIP",
        planet_id=1,
        planet_coords="01:010:04",
        target_id=16,
        target_name="Starbase",
        target_level=1,
        cost=s16_unit,
        missing=Resources(),
        reason="Starbase sink: queue 1x Starbase",
        executable_now=True,
    )

    state_tight = _make_state([hub_tight, poor_col, rich_col])
    acts_tight = plan_boost_prep_warehouse_actions(state_tight, cfg, existing_plan=[lab_act, s16_act], now_ts=now_t12)
    hub_acts_tight = [a for a in acts_tight if a.planet_id == 1]
    assert hub_acts_tight
    assert all(a.priority == "P3" and not a.executable_now and a.kind == "WAIT_RESOURCES" for a in hub_acts_tight)
    assert any("Hub lab-jit/Starbase reserve" in a.reason for a in hub_acts_tight)

    # Rich colony pays from colony own stock (P1 BUILD), poor colony waits without pulling Hub loans
    rich_acts = [a for a in acts_tight if a.planet_id == 3]
    poor_acts = [a for a in acts_tight if a.planet_id == 2]
    assert rich_acts and all(a.priority == "P1" and a.executable_now and a.kind == "BUILD" for a in rich_acts)
    assert poor_acts and all(
        a.priority == "P2" and not a.executable_now and a.kind == "WAIT_RESOURCES" for a in poor_acts
    )

    # Boost-prep actions must NEVER generate Hub reserved_cost or colony lender requests
    reserved_c, prio_needs = extract_ai_resource_targets(acts_tight)
    assert reserved_c.is_zero()
    assert prio_needs == {}
    assert pick_eligible_lender_step(poor_col, poor_acts, max_payback_days=14.0) is None

    # Even when Hub has abundant stock for lab-16 + s16 + Hub warehouse, lab-16 & s16 sort strictly ahead of Hub warehouse
    hub_rich = _make_planet(
        1,
        "01:010:04",
        name="Homeworld",
        fields_max=254,
        buildings=hub_bld,
        resources=Resources(90_000_000, 90_000_000, 50_000_000, 20_000_000),
    )
    lab_ready = PlannedAction(
        priority="P1",
        kind="BUILD",
        planet_id=1,
        planet_coords="01:010:04",
        target_id=8,
        target_name="Research lab",
        target_level=16,
        cost=lab16_cost,
        reason="AI-Planner #1: Research lab L16",
        executable_now=True,
    )
    state_rich = _make_state([hub_rich])
    acts_rich = plan_boost_prep_warehouse_actions(state_rich, cfg, existing_plan=[lab_ready, s16_act], now_ts=now_t12)
    hub_wh = next(a for a in acts_rich if a.planet_id == 1)
    assert hub_wh.priority == "P3" and hub_wh.executable_now

    hybrid_sorted = dedupe_and_sort_hybrid_actions(state_rich, [hub_wh, s16_act, lab_ready])
    hybrid_order = [(a.kind, a.target_id) for a in hybrid_sorted]
    assert hybrid_order == [("BUILD", 8), ("BUILD_SHIP", 16), ("BUILD", hub_wh.target_id)]
    assert (
        plan_band_sort_key(lab_ready, state=state_rich)
        < plan_band_sort_key(s16_act, state=state_rich)
        < plan_band_sort_key(hub_wh, state=state_rich)
    )
    assert ai_tick_rank_key(lab_ready, set()) < ai_tick_rank_key(s16_act, set()) < ai_tick_rank_key(hub_wh, set())


def test_phase4_furnace_lock_scheduled_live_surprise_safety_abort_and_expire() -> None:
    paused_col = _make_planet(
        2,
        "01:010:05",
        economy_rates={"resource1": 100, "resource2": 0, "resource3": 100, "resource4": 100},
    )
    running_col = _make_planet(
        3,
        "01:010:06",
        economy_rates={"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
    )
    cfg_sched = StrategyConfig(
        boost_day_start_utc=TARGET_UTC, auto_throttle_blast_furnace=True, allow_multi_planet=True
    )
    state_sched = _make_state([paused_col, running_col])

    # T-20m pre-spin: paused furnace resumes to 100%, running furnace stays locked (no 100% -> 0% down-throttle)
    ai_thr = plan_ai_blast_furnace_throttles(state_sched, [], [], cfg_sched, now_ts=TARGET_TS - 20 * 60)
    assert any(a.planet_id == 2 and a.kind == "THROTTLE_BUILDING" and a.target_level == 100 for a in ai_thr)
    assert not any(a.planet_id == 3 and a.kind == "THROTTLE_BUILDING" and a.target_level == 0 for a in ai_thr)

    heur_thr = [
        a
        for a in plan_actions(state_sched, config=cfg_sched, now_ts=TARGET_TS - 20 * 60)
        if a.kind == "THROTTLE_BUILDING"
    ]
    assert any(a.planet_id == 2 and a.target_level == 100 for a in heur_thr)
    assert not any(a.planet_id == 3 and a.target_level == 0 for a in heur_thr)

    # Live surprise multi-prod (prodLeft / eventLeft > 0) locks b2 at 100% EVEN WITH EMPTY boost_day_start_utc
    cfg_empty = StrategyConfig(boost_day_start_utc="", auto_throttle_blast_furnace=True, allow_multi_planet=True)
    live_now = TARGET_TS + 10_000
    for timer_key in ("prod_left", "event_left"):
        live_state = _make_state(
            [paused_col, running_col],
            raid_stats={
                ECONOMY_STACKING_META_KEY: {"last_eco_overview": {"recorded_ts": live_now - 60, timer_key: "12:00:00"}}
            },
        )
        locked_p, act_p = plan_boost_prep_furnace_lock_for_planet(live_state, paused_col, cfg_empty, now_ts=live_now)
        assert locked_p and act_p is not None and act_p.target_level == 100
        locked_r, act_r = plan_boost_prep_furnace_lock_for_planet(live_state, running_col, cfg_empty, now_ts=live_now)
        assert locked_r and act_r is None

    # Safety: full Metal storage OR negative energy releases lock so emergency pause still runs
    full_metal_col = _make_planet(
        4,
        "01:010:07",
        resources=Resources(100_000, 3_200_000, 0, 0),
        storage=Resources(3_520_000, 3_200_000, 3_200_000, 1_600_000),
    )
    neg_energy_col = _make_planet(5, "01:010:08", energy=EnergyBalance(produced=5_000, used=12_000))
    assert plan_boost_prep_furnace_lock_for_planet(state_sched, full_metal_col, cfg_sched, now_ts=TARGET_TS + 600) == (
        False,
        None,
    )
    assert plan_boost_prep_furnace_lock_for_planet(state_sched, neg_energy_col, cfg_sched, now_ts=TARGET_TS + 600) == (
        False,
        None,
    )

    # T+1h abort-release guard: if post-T+15m internalEconomy read observed NO active timer, release lock at T+1h
    no_post_read = resolve_boost_prep_phase(
        cfg_sched, {"baseline": {"recorded_ts": TARGET_TS - 300}}, now_ts=TARGET_TS + 5400
    )
    assert no_post_read.furnace_lock_active is True and no_post_read.abort_released is False
    post_inactive = resolve_boost_prep_phase(
        cfg_sched, {"baseline": {"recorded_ts": TARGET_TS + 1200}}, now_ts=TARGET_TS + 5400
    )
    assert post_inactive.furnace_lock_active is False and post_inactive.abort_released is True

    # Auto-expire at T+24h
    expired = resolve_boost_prep_phase(cfg_sched, {}, now_ts=TARGET_TS + 24 * 3600 + 60)
    assert expired.phase == "off"
    assert not expired.warehouses_active
    assert not expired.furnace_lock_active
    assert build_boost_prep_forecast_summary(state_sched, cfg_sched, {}, now_ts=TARGET_TS + 24 * 3600 + 60) is None


def test_guard_d_t30_bell_only_warning_notification_single_row_no_modal(pg_dsn: str) -> None:
    db = RuntimeDatabaseGateway.from_dsn(pg_dsn)
    try:
        cfg = StrategyConfig(boost_day_start_utc=TARGET_UTC)
        ctx = _fake_ctx(db, cfg)
        hub = _make_planet(1, "01:010:04", name="Homeworld", fields_max=254)
        state = _make_state([hub])

        # Before T-30m -> no notification
        assert maybe_emit_boost_prep_t30_notification(ctx, state, cfg, now_ts=TARGET_TS - 45 * 60) is None
        assert db.get_notifications(limit=20) == []

        # Inside T-30m..T -> emits 1 bell-only warning with readiness line + dry-run command
        rec = maybe_emit_boost_prep_t30_notification(ctx, state, cfg, now_ts=TARGET_TS - 20 * 60)
        assert rec is not None
        assert rec["severity"] == "warning"
        assert rec["category"] == BOOST_PREP_NOTIFICATION_CATEGORY
        assert rec["category"] not in {"captcha_gate", "antibot", "login_gate"}
        assert rec["help_prompt"] == ""
        details = cast(dict[str, object], rec["details"])
        assert details["requires_action"] is False
        assert details["dry_run_only"] is True
        msg = str(rec["message"])
        assert "furnaces" in msg and "Hub Spice=" in msg
        assert '"dry_run":true' in msg and "x5 1 D 00:00:00" in msg

        # Repeated ticks AND even after operator marks it read -> strictly 1 single row for this T
        assert maybe_emit_boost_prep_t30_notification(ctx, state, cfg, now_ts=TARGET_TS - 10 * 60) is None
        db.acknowledge_notification(int(cast(int, rec["id"])), status="read", ts=TARGET_TS - 9 * 60)
        assert maybe_emit_boost_prep_t30_notification(ctx, state, cfg, now_ts=TARGET_TS - 5 * 60) is None
        rows = db.get_notifications(limit=20)
        assert len(rows) == 1
    finally:
        db.close()


def test_guard_e_never_activate_ast_invariant() -> None:
    forbidden = frozenset(
        {
            "inventory_activate",
            "activate_bonus_inventory_item",
            "enableProd",
            "enableAlienBonus",
            "enable_prod",
            "enable_alien_bonus",
        }
    )
    boost_prep_files = (
        REPO_ROOT / "backend" / "core" / "boost_prep.py",
        REPO_ROOT / "backend" / "core" / "_boost_prep_warehouses.py",
        REPO_ROOT / "backend" / "core" / "settings" / "specs_boost.py",
        REPO_ROOT / "backend" / "planner" / "_boost_prep_plan.py",
        REPO_ROOT / "backend" / "runtime" / "bridge" / "_boost_prep.py",
    )
    violations: list[str] = []
    for path in boost_prep_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if any(tok in alias.name for tok in forbidden):
                        violations.append(f"{path.name}:{node.lineno} import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                mod = str(node.module or "")
                for alias in node.names:
                    if any(tok in mod or tok == alias.name for tok in forbidden):
                        violations.append(f"{path.name}:{node.lineno} from {mod} import {alias.name}")
            elif isinstance(node, ast.Attribute) and node.attr in forbidden:
                violations.append(f"{path.name}:{node.lineno} attr .{node.attr}")
            elif isinstance(node, ast.Call):
                fn = node.func
                name = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else "")
                if name in forbidden:
                    violations.append(f"{path.name}:{node.lineno} call {name}()")
    assert violations == [], f"Forbidden activation symbol(s) in boost-prep modules: {violations}"


def test_guard_f_outcome_2_suppresses_all_phases_notification_and_furnace_lock(pg_dsn: str) -> None:
    db = RuntimeDatabaseGateway.from_dsn(pg_dsn)
    try:
        stacking_o2: dict[str, object] = {
            "last_result": {"outcome": "2", "checked_ts": TARGET_TS - 3600},
            "last_eco_overview": {"recorded_ts": TARGET_TS + 100, "prod_left": "23:00:00"},
        }
        db.save_meta_json(ECONOMY_STACKING_META_KEY, stacking_o2, ts=TARGET_TS - 3600)
        cfg = StrategyConfig(boost_day_start_utc=TARGET_UTC, auto_throttle_blast_furnace=True, allow_multi_planet=True)
        ctx = _fake_ctx(db, cfg)
        paused_col = _make_planet(
            2,
            "01:010:05",
            economy_rates={"resource1": 100, "resource2": 0, "resource3": 100, "resource4": 100},
        )
        state = _make_state([paused_col], raid_stats={ECONOMY_STACKING_META_KEY: stacking_o2})

        # Phase 2 suppressed
        p2 = resolve_boost_prep_phase(cfg, stacking_o2, now_ts=TARGET_TS - 12 * 3600)
        assert p2.phase == "suppressed_outcome_2"
        assert not p2.warehouses_active and not p2.furnace_lock_active and not p2.t30_notify_due
        assert plan_boost_prep_warehouse_actions(state, cfg, now_ts=TARGET_TS - 12 * 3600) == []

        # T-30m notification suppressed
        assert maybe_emit_boost_prep_t30_notification(ctx, state, cfg, now_ts=TARGET_TS - 15 * 60) is None
        assert db.get_notifications(limit=20) == []

        # Phase 4 furnace lock suppressed (both scheduled and live timer!)
        assert plan_boost_prep_furnace_lock_for_planet(state, paused_col, cfg, now_ts=TARGET_TS + 600) == (False, None)
        cfg_empty = StrategyConfig(boost_day_start_utc="", auto_throttle_blast_furnace=True)
        p_live_o2 = resolve_boost_prep_phase(cfg_empty, stacking_o2, now_ts=TARGET_TS + 600)
        assert p_live_o2.phase == "off" and not p_live_o2.furnace_lock_active
        assert plan_boost_prep_furnace_lock_for_planet(state, paused_col, cfg_empty, now_ts=TARGET_TS + 600) == (
            False,
            None,
        )
    finally:
        db.close()
