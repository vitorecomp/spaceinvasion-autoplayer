"""Tests for `stage2-ready`: payback reachability, Hub field reservation, JIT Hub reserve, and speedup drift."""

from __future__ import annotations

import datetime as dt
import logging
from pathlib import Path
from unittest import mock

import pytest

from backend.core.config import StrategyConfig, save_strategy_config
from backend.core.model import (
    EnergyBalance,
    GameState,
    PlanetState,
    PlannedAction,
    QueueJob,
    Resources,
    ShipOffer,
)
from backend.planner._jit_reserve import compute_jit_action_reserve
from backend.planner._urplasma_co import compute_hub_research_reserved_total
from backend.planner.ai import reconcile_live_ai_actions, run_ai_planner
from backend.planner.ai._step_pruning import prune_unreachable_steps, reset_pruned_step_log_cache
from backend.planner.ai._runner_params import detect_ai_speedup_drift, extract_plan_speedup_factor
from backend.planner.ai.problem import build_path_problem
from backend.planner.starbase_program import plan_starbase_program_actions
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._plan_helpers import extract_ai_resource_targets
from backend.runtime.bridge._planner_jobs_telemetry import detect_drift_reason

_NOW_DT = dt.datetime(2026, 11, 29, 2, 12, 0, tzinfo=dt.timezone.utc)
_NOW_TS = _NOW_DT.timestamp()


def _hub_buildings_live(*, full_254: bool = False) -> dict[str, int]:
    """Return live Hub `#PP` (`02:380:12`) buildings either at 230/254 or Day-17 254/254."""
    if full_254:
        return {
            "b1": 36,
            "b2": 31,
            "b3": 32,
            "b4": 22,
            "b5": 34,
            "b6": 0,
            "b7": 12,
            "b8": 16,
            "b9": 13,
            "b10": 14,
            "b11": 12,
            "b12": 9,
            "b13": 10,
            "b14": 8,
            "b17": 4,
            "b18": 1,
        }
    return {
        "b1": 30,
        "b2": 26,
        "b3": 28,
        "b4": 22,
        "b5": 30,
        "b6": 0,
        "b7": 12,
        "b8": 15,
        "b9": 13,
        "b10": 14,
        "b11": 10,
        "b12": 9,
        "b13": 10,
        "b14": 8,
        "b17": 2,
        "b18": 1,
    }


def _make_state(
    *,
    hub_full_254: bool = False,
    r1_level: int = 13,
    speedup: float = 20.0,
    hub_resources: Resources | None = None,
    active_research_rem_s: float = 0.0,
) -> GameState:
    hub_b = _hub_buildings_live(full_254=hub_full_254)
    col_b = {
        "b1": 30,
        "b2": 26,
        "b3": 28,
        "b4": 22,
        "b5": 30,
        "b7": 12,
        "b8": 0,
        "b9": 8,
        "b10": 10,
        "b11": 10,
        "b12": 9,
        "b13": 10,
        "b14": 8,
        "b17": 2,
    }
    hub_res = hub_resources or Resources(pig_iron=8_000_000, metal=6_000_000, kryptonite=4_000_000, spice=2_000_000)
    s16_offer = ShipOffer(
        unit_type="ship",
        unit_id=16,
        name="Imperial starbase",
        owned=10,
        cost=Resources(metal=3_000_000, kryptonite=2_000_000, spice=500_000),
        can_build=True,
        status_text="Build",
    )
    hub = PlanetState(
        planet_id=12476,
        name="#PP",
        coords="02:380:12",
        planet_type="normal",
        temperature=-20,
        fields_used=sum(hub_b.values()),
        fields_max=254,
        resources=hub_res,
        storage=Resources(pig_iron=150_000_000, metal=150_000_000, kryptonite=150_000_000, spice=150_000_000),
        energy=EnergyBalance(produced=200_000, used=100_000),
        buildings=hub_b,
        ships={"s16": 20, "s11": 200, "s3": 100},
        ship_offers=(s16_offer,),
    )
    col = PlanetState(
        planet_id=12477,
        name="#TA",
        coords="02:380:08",
        planet_type="normal",
        temperature=-15,
        fields_used=sum(col_b.values()),
        fields_max=330,
        resources=Resources(pig_iron=5_000_000, metal=2_000_000, kryptonite=2_000_000, spice=1_000_000),
        storage=Resources(pig_iron=150_000_000, metal=150_000_000, kryptonite=150_000_000, spice=150_000_000),
        energy=EnergyBalance(produced=200_000, used=100_000),
        buildings=col_b,
        ships={"s11": 100, "s3": 50},
    )
    queues: tuple[QueueJob, ...] = ()
    if active_research_rem_s > 0.0:
        queues = (
            QueueJob(
                category="research",
                name="Mining technology",
                target_level=r1_level + 1,
                remaining_seconds=active_research_rem_s,
                finish_ts=_NOW_TS + active_research_rem_s,
                origin_coords="02:380:12",
            ),
        )
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="Tester",
        timestamp=_NOW_TS,
        planets=(hub, col),
        active_planet_id=12476,
        researches={"r1": r1_level, "r2": 15, "r15": 2},
        active_queues=queues,
        speedup_factor=speedup,
    )


def _make_co_target(*, hub_r1_target: int = 18) -> dict[str, object]:
    """Config Optimizer target mirroring live Run #32 on Hub `#PP` (`b8=16`, `b17=5`, `b11=11`, `b13=10`, `r1=18`)."""
    hub_tgt = {
        "b1": 32,
        "b2": 35,
        "b3": 29,
        "b4": 27,
        "b5": 32,
        "b7": 12,
        "b8": 16,
        "b9": 13,
        "b10": 14,
        "b11": 11,
        "b12": 9,
        "b13": 10,
        "b14": 8,
        "b17": 5,
        "b18": 1,
    }
    col_tgt = {
        "b1": 34,
        "b2": 34,
        "b3": 32,
        "b4": 26,
        "b5": 34,
        "b7": 12,
        "b8": 0,
        "b9": 8,
        "b10": 10,
        "b11": 11,
        "b12": 9,
        "b13": 10,
        "b14": 8,
        "b17": 2,
    }
    return {
        "schema_version": 1,
        "generated_at": _NOW_DT.isoformat(),
        "inputs": {"universe_speedup_factor": 20.0},
        "planned_research_levels": {"r1": hub_r1_target, "r2": 16, "r15": 2},
        "planets": [
            {
                "planet_id": 12476,
                "coords": "02:380:12",
                "name": "#PP",
                "is_central_planet": True,
                "pays_for_research": True,
                "fields_max": 254,
                "buildings": [{"key": k, "target_level": v} for k, v in hub_tgt.items()],
            },
            {
                "planet_id": 12477,
                "coords": "02:380:08",
                "name": "#TA",
                "is_central_planet": False,
                "pays_for_research": False,
                "fields_max": 330,
                "buildings": [{"key": k, "target_level": v} for k, v in col_tgt.items()],
            },
        ],
    }


@pytest.mark.parametrize("pb_days", [30.0, 90.0])
def test_day17_hub_full_254_replan_never_crashes(pb_days: float) -> None:
    """Day-17 reproduction: Hub at 254/254 with `b13=10` and `CO r1=18` must replan cleanly at 30d and 90d."""
    st = _make_state(hub_full_254=True, r1_level=14, speedup=20.0)
    co = _make_co_target(hub_r1_target=18)
    cfg = StrategyConfig(planner_valuation="starbase", payback_window_days=pb_days, account_end_utc="")
    res = run_ai_planner(
        st,
        co,
        params={"payback_window_days": pb_days, "ga_generations": 1, "ga_population_size": 4},
        starbase_config=cfg,
    )
    assert res["schema_version"] == 1
    assert res["meta_parameters"]["speedup_factor"] == 20.0
    assert res["summary"]["speedup_factor"] == 20.0
    # r1 >= 19 requires b13 >= 11, which is unreachable at 254/254 -> never emitted
    r1_levels = [
        int(s["target_level"])
        for s in (res.get("steps") or [])
        if s.get("kind") == "RESEARCH" and s.get("entity_key") == "r1"
    ]
    assert all(lvl <= 18 for lvl in r1_levels)


def test_r1_ge_16_warehouse_cap_variant_never_crashes() -> None:
    """When `r1 >= 16` pushes candidate expansion to `r1 L20/L21` above Hub `b11`/`b13`, planner caps cleanly."""
    st = _make_state(hub_full_254=True, r1_level=17, speedup=10.0)
    co = _make_co_target(hub_r1_target=18)
    cfg = StrategyConfig(planner_valuation="starbase", payback_window_days=60.0, account_end_utc="")
    res = run_ai_planner(
        st,
        co,
        params={"payback_window_days": 60.0, "ga_generations": 1, "ga_population_size": 4},
        starbase_config=cfg,
    )
    assert res["schema_version"] == 1
    assert res["meta_parameters"]["speedup_factor"] == 10.0


def test_prune_unreachable_steps_drops_candidate_and_logs_once(caplog: pytest.LogCaptureFixture) -> None:
    """Defense-in-depth: an unreachable candidate step is dropped, logged once, and surviving steps keep planning."""
    reset_pruned_step_log_cache()
    problem_planets: list[dict[str, object]] = [
        {
            "coords": "02:380:12",
            "levels": {"b11": 8, "b12": 8, "b13": 8, "b14": 8, "b1": 20},
            "target_levels": {"b11": 8, "b12": 8, "b13": 8, "b14": 8, "b1": 21},
        }
    ]
    raw_steps: list[dict[str, object]] = [
        {
            "id": 0,
            "kind": "build",
            "planet": 0,
            "key": "b1",
            "name": "Pig iron mine",
            "level_to": 21,
            "pay_planet": 0,
            "requires": [],
            "warehouse_levels": (5, 0, 5, 0),
            "chain": ("build", 0, "b1"),
        },
        {
            "id": 1,
            "kind": "research",
            "planet": -1,
            "key": "r1",
            "name": "Mining technology",
            "level_to": 20,
            "pay_planet": 0,
            "requires": [],
            "warehouse_levels": (13, 0, 12, 0),
            "chain": ("research", -1, "r1"),
        },
    ]
    with caplog.at_level(logging.WARNING, logger="backend.planner.ai._step_pruning"):
        kept1 = prune_unreachable_steps(raw_steps, problem_planets, {"r1": 17}, {"r1": 20})
        kept2 = prune_unreachable_steps(raw_steps, problem_planets, {"r1": 17}, {"r1": 20})
    assert [s["key"] for s in kept1] == ["b1"]
    assert [s["key"] for s in kept2] == ["b1"]
    assert kept1[0]["id"] == 0
    # Logged once across repeated invocations
    assert sum("dropped unreachable candidate" in rec.message for rec in caplog.records) == 1


@pytest.mark.parametrize("pb_days", [30.0, 90.0])
def test_hub_reserves_long_plan_fields_before_mines_eat_them(pb_days: float) -> None:
    """Hub `230/254` must reserve fields for `b8 L16`, `b17 L3..5`, `b11 L11..12`, and `b13 L11` before mines eat 254/254."""
    st = _make_state(hub_full_254=False, r1_level=13, speedup=20.0)
    co = _make_co_target(hub_r1_target=18)
    cfg = StrategyConfig(planner_valuation="starbase", payback_window_days=pb_days, account_end_utc="")
    problem = build_path_problem(
        st,
        co,
        expand_economy_beyond_targets=True,
        starbase_config=cfg,
        accelerator_payback_enabled=True,
    )
    hub_prob = next(p for p in problem["planets"] if p["coords"] == "02:380:12")
    assert hub_prob["reserved_warehouse_floors"] == {"b11": 12, "b13": 11}

    res = run_ai_planner(
        st,
        co,
        params={"payback_window_days": pb_days, "ga_generations": 1, "ga_population_size": 4},
        starbase_config=cfg,
    )
    hub_steps = [s for s in (res.get("steps") or []) if s.get("planet_coords") == "02:380:12"]
    hub_pairs = {(str(s["entity_key"]), int(s["target_level"])) for s in hub_steps}
    # Long-plan b8 L16, b17 L3..5, b11 L11..12, b13 L11 are protected: Hub NEVER eats their fields with mines!
    assert ("b8", 16) in hub_pairs
    reserved_pairs = (("b8", 16), ("b17", 3), ("b17", 4), ("b17", 5), ("b11", 11), ("b11", 12), ("b13", 11))
    unbuilt_reserved = sum(1 for pair in reserved_pairs if pair not in hub_pairs)
    assert 230 + len(hub_steps) + unbuilt_reserved <= 254
    assert 230 + len(hub_steps) < 254  # never fills 254/254 while reserved long-plan levels remain unbuilt


@pytest.mark.parametrize(
    ("label", "kind", "target_id", "target_name", "target_level", "cost", "step_key"),
    [
        (
            "b17 L4",
            "WAIT_RESOURCES",
            17,
            "Microsystem accelerator",
            4,
            Resources(metal=4_000_000, kryptonite=8_000_000, spice=2_000_000),
            "b17",
        ),
        (
            "b1 L35",
            "WAIT_RESOURCES",
            1,
            "Pig iron mine",
            35,
            Resources(pig_iron=95_000_000, kryptonite=30_400_000),
            "b1",
        ),
        ("r1 L15", "RESEARCH", 1, "Mining technology", 15, Resources(pig_iron=16_384_000, kryptonite=8_192_000), "r1"),
    ],
)
def test_hub_first_waiting_jit_reserve_keeps_starbases_flowing(
    label: str,
    kind: str,
    target_id: int,
    target_name: str,
    target_level: int,
    cost: Resources,
    step_key: str,
) -> None:
    """Multi-day Hub `b17 L4` / `b1 L35` / `r1 L15` as `first_waiting` with pad below full cost still orders Starbases."""
    _ = label
    # Pad has 3.5M M / 3.0M K / 1.0M S: enough for 1 Imperial Starbase (3M M, 2M K, 0.5M S), BELOW every step's full cost!
    pad = Resources(pig_iron=5_000_000, metal=3_500_000, kryptonite=3_000_000, spice=1_000_000)
    st = _make_state(hub_resources=pad, speedup=20.0)
    cfg = StrategyConfig(
        max_planets=2, starbase_program_enabled=True, starbase_first_squadron=1, starbase_sink_enabled=True
    )
    waiting_act = PlannedAction(
        priority="P1",
        kind=kind,
        planet_id=12476,
        planet_coords="02:380:12",
        target_id=target_id,
        target_name=target_name,
        target_level=target_level,
        cost=cost,
        missing=Resources(
            max(0, cost.pig_iron - pad.pig_iron),
            max(0, cost.metal - pad.metal),
            max(0, cost.kryptonite - pad.kryptonite),
            max(0, cost.spice - pad.spice),
        ),
        reason=f"AI-Planner #1: {target_name} L{target_level}",
        executable_now=False,
    )
    step_kind = "RESEARCH" if kind == "RESEARCH" else "BUILD"

    # Case 1: planned start > 48h away (72h) -> zero reserve, Starbase ordered!
    plan_72h = {
        "generated_at": _NOW_DT.isoformat(),
        "steps": [
            {
                "seq": 1,
                "kind": step_kind,
                "planet_id": 12476,
                "planet_coords": "02:380:12",
                "entity_key": step_key,
                "entity_name": target_name,
                "target_level": target_level,
                "start_sec": 72.0 * 3600.0,
            }
        ],
    }
    resv_72h, _ = extract_ai_resource_targets([waiting_act], state=st, plan_result=plan_72h, now_ts=_NOW_TS)
    assert resv_72h == Resources()
    sb_72h = plan_starbase_program_actions(
        st,
        cfg,
        existing_plan=[waiting_act],
        plan_result=plan_72h,
        include_factory=False,
        include_squadron=False,
        now_ts=_NOW_TS,
    )
    assert any(a.kind == "BUILD_SHIP" and a.target_id == 16 and a.executable_now for a in sb_72h)

    # Case 2: inside 48h window (36h away), empire income covers K/M/S cost -> Starbase still ordered!
    plan_36h = {
        "generated_at": _NOW_DT.isoformat(),
        "steps": [{**plan_72h["steps"][0], "start_sec": 36.0 * 3600.0}],
    }
    resv_36h = compute_jit_action_reserve(waiting_act, state=st, plan_result=plan_36h, now_ts=_NOW_TS)
    assert resv_36h.metal < cost.metal or cost.metal == 0
    assert resv_36h.kryptonite < cost.kryptonite or cost.kryptonite == 0
    sb_36h = plan_starbase_program_actions(
        st,
        cfg,
        existing_plan=[waiting_act],
        plan_result=plan_36h,
        include_factory=False,
        include_squadron=False,
        now_ts=_NOW_TS,
    )
    assert any(a.kind == "BUILD_SHIP" and a.target_id == 16 and a.executable_now for a in sb_36h)

    # Case 3: due NOW (start_sec = 0) -> full cost reserved, Starbase waits so build can fire!
    plan_now = {
        "generated_at": _NOW_DT.isoformat(),
        "steps": [{**plan_72h["steps"][0], "start_sec": 0.0}],
    }
    resv_now, _ = extract_ai_resource_targets([waiting_act], state=st, plan_result=plan_now, now_ts=_NOW_TS)
    assert resv_now == cost
    sb_now = plan_starbase_program_actions(
        st,
        cfg,
        existing_plan=[waiting_act],
        plan_result=plan_now,
        include_factory=False,
        include_squadron=False,
        now_ts=_NOW_TS,
    )
    assert not any(a.kind == "BUILD_SHIP" and a.target_id == 16 for a in sb_now)


def test_hub_research_queue_jit_reserve_under_long_active_research() -> None:
    """`compute_hub_research_reserved_total` reserves 0 when active research still has >48h remaining."""
    st = _make_state(
        r1_level=13,
        hub_resources=Resources(pig_iron=5_000_000, metal=4_000_000, kryptonite=3_000_000, spice=1_000_000),
        active_research_rem_s=10.0 * 86_400.0,
    )
    cfg = StrategyConfig(max_planets=2, allow_research=True, research_urplasma_lab_share=0.30)
    rows = [{"research_key": "r1", "target_level": 15, "cost": {"pig_iron": 16_384_000, "kryptonite": 8_192_000}}]
    assert compute_hub_research_reserved_total(st, cfg, planned_research_rows=rows, now_ts=_NOW_TS) is None

    # End-to-end reconcile_live_ai_actions with multi-day Hub step still emits Starbase sink order
    plan_res = {
        "schema_version": 1,
        "generated_at": _NOW_DT.isoformat(),
        "steps": [
            {
                "seq": 1,
                "kind": "BUILD",
                "planet_id": 12476,
                "planet_coords": "02:380:12",
                "entity_key": "b17",
                "entity_name": "Microsystem accelerator",
                "target_level": 3,
                "start_sec": 96.0 * 3600.0,
                "cost": {"metal": 2_000_000, "kryptonite": 4_000_000, "spice": 1_000_000},
            }
        ],
    }
    acts, _ = reconcile_live_ai_actions(st, plan_res, cfg, now_ts=_NOW_TS)
    assert any(a.kind == "BUILD_SHIP" and a.target_id == 16 and a.executable_now for a in acts)


def test_speedup_factor_drift_triggers_immediate_replan(tmp_path: Path) -> None:
    """Live `speedup_factor` tier change (`20 -> 10` or `1 -> 5`) triggers explicit `speedup_factor_changed` drift."""
    cfg = StrategyConfig(planner_valuation="starbase", payback_window_days=30.0, account_end_utc="")
    cfg_path = tmp_path / "cfg.json"
    save_strategy_config(cfg, cfg_path)
    bridge = GameApiBridge(client_factory=lambda _p: mock.MagicMock(), config_path=cfg_path, db_path=tmp_path / "s.db")
    try:
        st20 = _make_state(speedup=20.0)
        st10 = _make_state(speedup=10.0)
        base_meta = {
            "planner_valuation": "starbase",
            "payback_window_days": 30.0,
            "ai_use_measured_travel_law": True,
            "ai_pig_build_value_enabled": True,
            "ai_slot_saturation_enabled": True,
            "ai_accelerator_payback_enabled": True,
            "transport_dispatch_delay_minutes": 30.0,
            "account_end_utc": "",
            "speedup_factor": 20.0,
        }
        res_20 = {
            "schema_version": 1,
            "meta_parameters": base_meta,
            "attack_telemetry": {"median_loot": {"spice_eq": 0.0}},
            "summary": {"colonies_founded": 2, "speedup_factor": 20.0},
            "steps": [],
        }
        assert extract_plan_speedup_factor(res_20) == 20.0
        assert detect_ai_speedup_drift(st20, res_20) is None
        assert detect_ai_speedup_drift(st10, res_20) == "speedup_factor_changed"
        # Inside 4h age (only 100s old!), tier drop 20x -> 10x triggers immediately without waiting 4h
        assert (
            detect_drift_reason(
                bridge.ctx, bridge.ledgers, st10, {"id": 2, "result": res_20}, res_20, 100.0, 200.0, cfg=cfg
            )
            == "speedup_factor_changed"
        )
        # Same speedup -> no drift
        assert (
            detect_drift_reason(
                bridge.ctx, bridge.ledgers, st20, {"id": 2, "result": res_20}, res_20, 100.0, 200.0, cfg=cfg
            )
            is None
        )
        # Legacy plan without speedup_factor -> no false positive
        legacy = {
            **res_20,
            "meta_parameters": {k: v for k, v in base_meta.items() if k != "speedup_factor"},
            "summary": {"colonies_founded": 2},
        }
        assert detect_ai_speedup_drift(st10, legacy) is None
    finally:
        bridge.close()
