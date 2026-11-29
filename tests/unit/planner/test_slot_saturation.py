"""Tests for per-planet fleet-slot saturation guard, marginal yield, DB query, CO/fill/heuristic parity, and drift."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
from unittest import mock

import pytest

from backend.core.config import StrategyConfig, save_strategy_config, strategy_config_from_dict
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, QueueJob, Resources
from backend.core.settings import SETTING_SPEC_BY_KEY
from backend.db.models import ActionHistory, LatestStateHot, LootRecycleHourly, PlanEvalSample, StrategyConfigStore
from backend.db.queries import query_raid_stats_detailed
from backend.planner import ai as ai_mod
from backend.planner import config_optimizer as co_mod
from backend.planner._slot_saturation import (
    MIN_SLOT_SAT_SAMPLES,
    is_planet_slot_saturated,
    planet_live_high_p01_in_flight,
    planet_slot_saturation_detail,
    resolve_planet_marginal_vec4,
)
from backend.planner.ai._runner_params import detect_ai_config_drift, slot_saturation_settings_effective_key
from backend.planner.heuristics import plan_actions
from backend.runtime.api.payloads.strategy_config import StrategyConfigData
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge._helpers_validation import validate_config_patch
from backend.runtime.bridge._planner_jobs_ai_runner import resolve_ai_job_params
from backend.runtime.bridge.bridge import ModularGameApiBridge as GameApiBridge
from tests.goldens.scenarios import AI_PLANNER_PARAMS


def _planet(
    pid: int,
    coords: str,
    name: str,
    *,
    b10: int = 1,
    b1: int = 10,
    b2: int = 8,
    b3: int = 8,
    b4: int = 6,
    b5: int = 12,
    b7: int = 4,
    b8: int = 0,
    b9: int = 1,
    extra_blds: dict[str, int] | None = None,
    resources: Resources | None = None,
    ships: dict[str, int] | None = None,
    fields_max: int = 280,
) -> PlanetState:
    blds: dict[str, int] = {
        "b1": b1,
        "b2": b2,
        "b3": b3,
        "b4": b4,
        "b5": b5,
        "b7": b7,
        "b8": b8,
        "b9": b9,
        "b10": b10,
        "b11": 8,
        "b12": 8,
        "b13": 8,
        "b14": 8,
    }
    if extra_blds:
        blds.update(extra_blds)
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        planet_type="normal",
        temperature=15,
        fields_used=sum(blds.values()),
        fields_max=fields_max,
        resources=resources or Resources(50_000, 50_000, 50_000, 50_000),
        storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        energy=EnergyBalance(500, 200),
        buildings=blds,
        ships=ships or {},
        defense={},
        economy_rates={},
    )


def _target_doc(
    planets: list[tuple[PlanetState, dict[str, int], dict[str, int] | None]],
    *,
    planned_research: dict[str, int] | None = None,
) -> dict[str, object]:
    entries: list[dict[str, object]] = []
    for idx, (pl, tgt_blds, res_floors) in enumerate(planets, start=1):
        entry: dict[str, object] = {
            "slot_index": idx,
            "planet_id": pl.planet_id,
            "coords": pl.coords,
            "name": pl.name,
            "planet_status": "colonized",
            "temperature_c": pl.temperature,
            "fields_max": pl.fields_max,
            "is_central_planet": idx == 1,
            "pays_for_research": idx == 1,
            "buildings": dict(tgt_blds),
        }
        if res_floors:
            entry["reserved_floors"] = dict(res_floors)
        entries.append(entry)
    return {
        "schema_version": 1,
        "generated_at": "2026-11-25T00:00:00+00:00",
        "planets": entries,
        "planned_research_levels": dict(planned_research or {"r1": 4, "r2": 4}),
    }


def _flight_job(
    kind_label: str, origin: str, dest: str, fin_ts: float, detail: str = "Outbound · 4 Small transport"
) -> QueueJob:
    return QueueJob(
        category="fleet",
        name=f"{kind_label} -> {dest}",
        detail=detail,
        origin_coords=origin,
        remaining_seconds=600.0,
        finish_ts=fin_ts,
    )


def test_fresh_opening_one_planet_saturated_and_low_value_ignored() -> None:
    now_ts = 1_700_000_000.0
    p1 = _planet(
        101,
        "02:380:12",
        "Homeworld",
        b10=1,
        b1=4,
        b2=2,
        b3=3,
        b4=2,
        b5=6,
        b7=2,
        b8=2,
        resources=Resources(200_000, 200_000, 200_000, 100_000),
    )
    # 1) Single-peak live queue (2/2 slots filled) WITHOUT >=60 DB running samples -> NOT saturated, 0 b10 steps.
    st_cold_sat = GameState(
        universe_id=31,
        user_id=1,
        nickname="Fresh",
        timestamp=now_ts,
        planets=(p1,),
        active_planet_id=101,
        researches={"r1": 1, "r2": 1},
        speedup_factor=5.0,
        active_queues=(
            _flight_job("Colonize", p1.coords, "02:381:05", now_ts + 600.0),
            _flight_job("Transport", p1.coords, "02:380:13", now_ts + 600.0),
        ),
    )
    tgt_1 = _target_doc([(p1, {**p1.buildings, "b1": 12, "b3": 10, "b5": 12, "b10": 6}, None)])
    plan_cold = ai_mod.run_ai_planner(
        st_cold_sat,
        tgt_1,
        params={**AI_PLANNER_PARAMS, "reward_weeks": 2, "ga_generations": 0, "pad_generic_colonies": False},
    )
    assert [s for s in plan_cold["steps"] if s.get("entity_key") == "b10"] == []

    # 2) With >=60 DB running samples hitting usable cap + positive measured marginal RPH -> builds strictly +1 (1 -> 2).
    sat_root_p1 = {
        "window_hours": 48.0,
        "marginal_rph": 20_000.0,
        "marginal_basis": "measured_recycle_median",
        "marginal_hourly": {"pig_iron": 5_000.0, "metal": 5_000.0, "kryptonite": 5_000.0, "spice": 5_000.0},
        "by_planet": {
            "101": {
                "samples": 80,
                "min_samples": MIN_SLOT_SAT_SAMPLES,
                "sat_samples": 40,
                "last_limit": 2,
                "last_level": 1,
                "usable_limit": 1,
                "marginal_rph": 20_000.0,
            }
        },
    }
    st_db_sat = replace(st_cold_sat, raid_stats={"slot_saturation": sat_root_p1})
    rich_tel = {
        "sample_count": 5,
        "median_loot": {"pig_iron": 25_000.0, "metal": 15_000.0, "kryptonite": 12_000.0, "spice": 5_000.0},
        "median_round_trip_seconds": 1800.0,
        "slot_saturation": sat_root_p1,
    }
    plan_atk = ai_mod.run_ai_planner(
        st_db_sat,
        tgt_1,
        attack_telemetry=rich_tel,
        params={**AI_PLANNER_PARAMS, "reward_weeks": 2, "ga_generations": 0, "pad_generic_colonies": False},
    )
    b10_atk = [s for s in plan_atk["steps"] if s.get("entity_key") == "b10"]
    assert [int(s["target_level"]) for s in b10_atk] == [2]

    # 3) 2/2 slots filled ONLY by espionage / galaxy scan + 0 sat_samples in DB -> NOT saturated, b10 stays untouched.
    sat_root_spy = {
        "window_hours": 48.0,
        "marginal_rph": 20_000.0,
        "marginal_basis": "measured_recycle_median",
        "marginal_hourly": {"pig_iron": 5_000.0, "metal": 5_000.0, "kryptonite": 5_000.0, "spice": 5_000.0},
        "by_planet": {
            "101": {
                "samples": 100,
                "min_samples": MIN_SLOT_SAT_SAMPLES,
                "sat_samples": 0,
                "last_limit": 2,
                "last_level": 1,
                "usable_limit": 1,
                "marginal_rph": 20_000.0,
            }
        },
    }
    st_low_only = replace(
        st_cold_sat,
        raid_stats={"slot_saturation": sat_root_spy},
        active_queues=(
            _flight_job("Espionage", p1.coords, "02:381:09", now_ts + 600.0, detail="Outbound · 1 Spy probe"),
            _flight_job("Galaxy scan", p1.coords, "02:381:10", now_ts + 600.0, detail="Outbound · 1 Spy probe"),
        ),
    )
    sat_low, _eff, pk_low = is_planet_slot_saturated(st_low_only, p1)
    assert (sat_low, pk_low) == (False, 0)
    plan_low = ai_mod.run_ai_planner(
        st_low_only,
        _target_doc([(p1, {**p1.buildings, "b1": 12, "b10": 6}, None)]),
        attack_telemetry={**rich_tel, "slot_saturation": sat_root_spy},
        params={**AI_PLANNER_PARAMS, "reward_weeks": 2, "ga_generations": 0, "pad_generic_colonies": False},
    )
    assert not any(s.get("entity_key") == "b10" for s in plan_low["steps"])


def test_live_multi_colony_shape_blocks_unsaturated_b10_and_gates_hub_payback() -> None:
    now_ts = 1_700_000_000.0
    hub = _planet(12476, "02:380:12", "Hub", b10=12, b1=25, b2=22, b3=23, b4=20, b5=26, b8=12)
    colonies = [_planet(200 + i, f"02:38{1 + i // 9}:{1 + i % 9:02d}", f"Col-{i}", b10=5) for i in range(13)]
    sat_by_planet: dict[str, object] = {
        str(hub.planet_id): {"peak_hi_p01_48h": 12, "last_limit": 12, "marginal_rph": 3193.1},
        **{str(c.planet_id): {"peak_hi_p01_48h": 2, "last_limit": 6, "marginal_rph": 3193.1} for c in colonies},
    }
    sat_root = {
        "marginal_rph": 3193.1,
        "marginal_basis": "measured_recycle_median",
        "marginal_hourly": {"pig_iron": 533.5, "metal": 497.6, "kryptonite": 1603.3, "spice": 558.7},
        "by_planet": sat_by_planet,
    }
    state = GameState(
        universe_id=31,
        user_id=1,
        nickname="LiveShape",
        timestamp=now_ts,
        planets=(hub, *colonies),
        active_planet_id=hub.planet_id,
        researches={"r1": 12, "r2": 12},
        speedup_factor=5.0,
        raid_stats={"slot_saturation": sat_root},
    )
    # In-progress b10 L13 on Hub pushes effective limit to 13 > peak 12 -> Hub not saturated either.
    state_in_prog = replace(
        state,
        active_queues=(
            QueueJob(
                category="building",
                name="Fleet base (Level 13)",
                building_id=10,
                target_level=13,
                origin_coords=hub.coords,
                remaining_seconds=900.0,
                finish_ts=now_ts + 900.0,
            ),
        ),
    )
    sat_hub_ip, eff_hub, _ = is_planet_slot_saturated(state_in_prog, hub)
    assert (sat_hub_ip, eff_hub) == (False, 13)

    target = _target_doc(
        [
            (pl, {**pl.buildings, "b1": pl.building_level(1) + 2, "b10": 15, "b12": 10, "b14": 10}, None)
            for pl in (hub, *colonies)
        ],
        planned_research={"r1": 12, "r2": 12},
    )
    tel = {
        "income_basis": ai_mod.REALIZED_INCOME_BASIS,
        "sample_count": 40,
        "median_loot": {"pig_iron": 50_000.0, "metal": 40_000.0, "kryptonite": 60_000.0, "spice": 20_000.0},
        "median_round_trip_seconds": 1800.0,
        "income_per_slot_per_hour": {"pig_iron": 1500.0, "metal": 1200.0, "kryptonite": 1800.0, "spice": 600.0},
        "hourly_loot": {"pig_iron": 12_000.0, "metal": 9_600.0, "kryptonite": 14_400.0, "spice": 4_800.0},
        "slot_saturation": sat_root,
    }
    plan_sat = ai_mod.run_ai_planner(
        state,
        target,
        attack_telemetry=tel,
        params={**AI_PLANNER_PARAMS, "reward_weeks": 3, "ga_generations": 0, "pad_generic_colonies": False},
    )
    b10_sat_steps = [s for s in plan_sat["steps"] if s.get("entity_key") == "b10"]
    # Neither 13 unsaturated colonies nor payback-blocked L13 Hub should add b10 steps.
    assert b10_sat_steps == []

    # Legacy switch off restores speculative b10 expansion.
    plan_off = ai_mod.run_ai_planner(
        state,
        target,
        attack_telemetry=tel,
        params={
            **AI_PLANNER_PARAMS,
            "reward_weeks": 12,
            "ga_generations": 0,
            "pad_generic_colonies": False,
            "ai_slot_saturation_enabled": False,
        },
    )
    assert len([s for s in plan_off["steps"] if s.get("entity_key") == "b10"]) > 0


def test_preserved_floors_across_ai_heuristic_live_fill_and_config_optimizer() -> None:
    now_ts = 1_700_000_000.0
    p_zero = _planet(301, "03:100:01", "ZeroB10", b10=0, b7=8, b8=2, b9=1, extra_blds={"b10": 0})
    p_res = _planet(302, "03:100:02", "ReservedB10", b10=6, b9=2)
    p_unsat = _planet(303, "03:100:03", "UnsatB10", b10=3, b9=2, ships={"s1": 10})
    p_sat = _planet(
        304,
        "03:100:04",
        "SatB10",
        b10=1,
        b9=1,
        extra_blds={"b1": 1, "b2": 0, "b3": 1, "b4": 0, "b5": 2, "b7": 1, "b11": 2, "b12": 2, "b13": 2, "b14": 2},
    )
    sat_root = {
        "window_hours": 48.0,
        "marginal_rph": 50_000.0,
        "marginal_basis": "measured_recycle_median",
        "marginal_hourly": {"pig_iron": 12_500.0, "metal": 12_500.0, "kryptonite": 12_500.0, "spice": 12_500.0},
        "by_planet": {
            "301": {
                "samples": 100,
                "min_samples": MIN_SLOT_SAT_SAMPLES,
                "sat_samples": 0,
                "last_limit": 1,
                "last_level": 0,
                "usable_limit": 1,
                "marginal_rph": 50_000.0,
            },
            "302": {
                "samples": 100,
                "min_samples": MIN_SLOT_SAT_SAMPLES,
                "sat_samples": 0,
                "last_limit": 7,
                "last_level": 6,
                "usable_limit": 6,
                "marginal_rph": 50_000.0,
            },
            "303": {
                "samples": 100,
                "min_samples": MIN_SLOT_SAT_SAMPLES,
                "sat_samples": 0,
                "last_limit": 4,
                "last_level": 3,
                "usable_limit": 3,
                "marginal_rph": 50_000.0,
            },
            "304": {
                "samples": 100,
                "min_samples": MIN_SLOT_SAT_SAMPLES,
                "sat_samples": 60,
                "last_limit": 2,
                "last_level": 1,
                "usable_limit": 1,
                "marginal_rph": 50_000.0,
            },
        },
    }
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="Floors",
        timestamp=now_ts,
        planets=(p_zero, p_res, p_unsat, p_sat),
        active_planet_id=301,
        researches={"r1": 4, "r2": 4, "r3": 4, "r4": 4},
        speedup_factor=5.0,
        active_queues=(
            _flight_job("Attack", p_sat.coords, "03:101:09", now_ts + 600.0),
            _flight_job("Transport", p_sat.coords, p_zero.coords, now_ts + 600.0),
        ),
        raid_stats={"slot_saturation": sat_root},
    )

    # 1) Heuristic guard: keeps b10=0->1 floor, skips unsaturated b10=3, bumps saturated b10=1->2.
    acts_on = plan_actions(st, config=StrategyConfig(ai_slot_saturation_enabled=True, allow_raids=True), now_ts=now_ts)
    b10_pids_on = sorted(a.planet_id for a in acts_on if a.kind in ("BUILD", "WAIT_RESOURCES") and a.target_id == 10)
    assert 301 in b10_pids_on
    assert 303 not in b10_pids_on
    assert 304 in b10_pids_on
    acts_off = plan_actions(
        st, config=StrategyConfig(ai_slot_saturation_enabled=False, allow_raids=True), now_ts=now_ts
    )
    assert 303 in [a.planet_id for a in acts_off if a.kind in ("BUILD", "WAIT_RESOURCES") and a.target_id == 10]

    # 2) AI-Planner preserves b10=0->1 AND explicit reserved_floors["b10"]=9, while gating unsaturated excess.
    tgt = _target_doc(
        [
            (p_zero, {**p_zero.buildings, "b10": 5}, None),
            (p_res, {**p_res.buildings, "b10": 12}, {"b10": 9}),
            (p_unsat, {**p_unsat.buildings, "b10": 10}, None),
            (p_sat, {**p_sat.buildings, "b10": 1}, None),
        ]
    )
    ai_plan = ai_mod.run_ai_planner(
        st,
        tgt,
        params={**AI_PLANNER_PARAMS, "reward_weeks": 12, "ga_generations": 0, "pad_generic_colonies": False},
    )
    lvls_by_pid: dict[int, list[int]] = {}
    for step in ai_plan["steps"]:
        if step.get("entity_key") == "b10":
            lvls_by_pid.setdefault(int(step["planet_id"]), []).append(int(step["target_level"]))
    assert lvls_by_pid.get(301) == [1]
    assert lvls_by_pid.get(302) == [7, 8, 9]
    assert 303 not in lvls_by_pid
    assert lvls_by_pid.get(304) == [2]

    # 3) Config Optimizer defaults b10=1, clamps legacy b10=5, keeps >=1 & reserved_floors=9 & sat+1=2.
    assert co_mod.DEFAULT_CONFIG_OPTIMIZER_PARAMS["misc_building_levels"]["b10"] == 1
    co_res = co_mod.run_config_optimizer(
        st,
        universe_research_max={"r1": 4, "r2": 4, "r3": 4, "r4": 4},
        params={
            "misc_building_levels": {**co_mod.DEFAULT_CONFIG_OPTIMIZER_PARAMS["misc_building_levels"], "b10": 5},
            "reserved_floors_by_planet": {"03:100:02": {"b10": 9}},
            "ga_population_size": 10,
            "ga_generations": 2,
            "catalogue_grid_size": 200,
        },
    )
    co_b10 = {
        int(p["planet_id"]): next(int(b["target_level"]) for b in p["buildings"] if b["key"] == "b10")
        for p in co_res["planets"]
    }
    assert co_b10[301] == 1
    assert co_b10[302] == 9
    assert co_b10[303] == 3
    assert co_b10[304] == 2
    co_res_off = co_mod.run_config_optimizer(
        st,
        universe_research_max={"r1": 4, "r2": 4, "r3": 4, "r4": 4},
        params={
            "misc_building_levels": {**co_mod.DEFAULT_CONFIG_OPTIMIZER_PARAMS["misc_building_levels"], "b10": 5},
            "reserved_floors_by_planet": {"03:100:02": {"b10": 9}},
            "ai_slot_saturation_enabled": False,
            "ga_population_size": 10,
            "ga_generations": 2,
            "catalogue_grid_size": 200,
        },
    )
    co_b10_off = {
        int(p["planet_id"]): next(int(b["target_level"]) for b in p["buildings"] if b["key"] == "b10")
        for p in co_res_off["planets"]
    }
    assert co_b10_off[303] == 5

    # 4) live_fill.py rejects unsaturated b10=4 fill, allows b10=1 on b10=0 and b10=2 on saturated planet.
    waiting_actions = [
        PlannedAction(
            priority="P1",
            kind="WAIT_RESOURCES",
            planet_id=pid,
            planet_coords=coords,
            target_id=5,
            target_name="Fusion plant",
            target_level=99,
            cost=Resources(pig_iron=250_000),
            missing=Resources(pig_iron=200_000),
            reason="AI-Planner #10: Fusion plant waiting on Pig iron",
            executable_now=False,
        )
        for pid, coords in ((301, p_zero.coords), (303, p_unsat.coords), (304, p_sat.coords))
    ]
    fake_plan = {
        "meta_parameters": {"patience": 0.75, "ai_slot_saturation_enabled": True},
        "steps": [
            {
                "seq": 1,
                "kind": "BUILD",
                "planet_id": 301,
                "coords": p_zero.coords,
                "entity_key": "b10",
                "target_level": 1,
            },
            {
                "seq": 2,
                "kind": "BUILD",
                "planet_id": 303,
                "coords": p_unsat.coords,
                "entity_key": "b10",
                "target_level": 4,
            },
            {
                "seq": 3,
                "kind": "BUILD",
                "planet_id": 304,
                "coords": p_sat.coords,
                "entity_key": "b10",
                "target_level": 2,
            },
        ],
    }
    fills = ai_mod.plan_live_fill_actions(
        st, fake_plan, StrategyConfig(allow_multi_planet=True, ai_slot_saturation_enabled=True), waiting_actions
    )
    fill_b10_pids = {int(f.planet_id) for f in fills if f.target_id == 10}
    assert 303 not in fill_b10_pids
    assert {301, 304} <= fill_b10_pids

    fills_off = ai_mod.plan_live_fill_actions(
        st,
        {**fake_plan, "meta_parameters": {"patience": 0.75, "ai_slot_saturation_enabled": False}},
        StrategyConfig(allow_multi_planet=True, ai_slot_saturation_enabled=False),
        waiting_actions,
    )
    assert 303 in {int(f.planet_id) for f in fills_off if f.target_id == 10}


def test_db_query_slot_saturation_48h_and_drift_config(tmp_path: Path) -> None:
    assert "ai_slot_saturation_enabled" in SETTING_SPEC_BY_KEY
    assert ai_mod.DEFAULT_AI_PLANNER_PARAMS["ai_slot_saturation_enabled"] is True
    assert getattr(StrategyConfigData(), "ai_slot_saturation_enabled") is True
    assert validate_config_patch({"ai_slot_saturation_enabled": False}) is None
    with pytest.raises(ApiRequestError):
        validate_config_patch({"ai_slot_saturation_enabled": "yes"}, strict_bools=True)
    cfg_off = strategy_config_from_dict({"ai_slot_saturation_enabled": False})
    assert cfg_off.ai_slot_saturation_enabled is False
    assert slot_saturation_settings_effective_key(None) is False

    now_ts = 1_700_000_000.0
    cfg_default = StrategyConfig(planner_mode="ai_planner")
    cfg_path = tmp_path / "cfg.json"
    save_strategy_config(cfg_default, cfg_path)
    bridge = GameApiBridge(
        client_factory=lambda _p: mock.MagicMock(), config_path=cfg_path, db_path=tmp_path / "sat.db"
    )
    try:
        assert bridge.ctx.db is not None
        with bridge.ctx.db._store.session() as session:
            # 1) PlanEvalSample: includes transient lim=0 row on colony + normal samples.
            session.add(
                PlanEvalSample(
                    sample_bucket=1,
                    ts=now_ts - 600.0,
                    colonies_json=json.dumps(
                        [
                            {
                                "planet_id": 101,
                                "coords": "02:380:12",
                                "slots": {
                                    "limit": 12,
                                    "used": 12,
                                    "level": 11,
                                    "missions": {"attack": 8, "transport": 4, "spy": 0},
                                },
                            },
                            {
                                "planet_id": 102,
                                "coords": "02:380:13",
                                "slots": {"limit": 0, "used": 2, "level": 0, "missions": {"attack": 2}},
                            },
                            {
                                "planet_id": 103,
                                "coords": "02:380:14",
                                "slots": {
                                    "limit": 10,
                                    "used": 10,
                                    "level": 9,
                                    "missions": {"attack": 4, "transport": 0, "spy": 6},
                                },
                            },
                        ]
                    ),
                )
            )
            # 2) RECYCLE + ATTACK ActionHistory yield samples + LootRecycleHourly shares.
            for idx, rph in enumerate((2000.0, 3200.0, 4400.0)):
                session.add(
                    ActionHistory(
                        ts=now_ts - 3600.0 + idx,
                        source="commander",
                        command="recycle",
                        priority="P2",
                        kind="RECYCLE",
                        planet_id=101,
                        planet_coords="02:380:12",
                        executed=1,
                        dry_run=0,
                        details_json=json.dumps({"origin_planet_id": 101, "value_per_slot_hour": rph}),
                    )
                )
            session.add(
                LootRecycleHourly(
                    hour_bucket=int((now_ts - 3600.0) // 3600.0),
                    recycled_pig_iron=100.0,
                    recycled_metal=100.0,
                    recycled_kryptonite=500.0,
                    recycled_spice=300.0,
                    recycled_total=1000.0,
                )
            )
            session.flush()
            payload = query_raid_stats_detailed(session, now=now_ts, include_telemetry_summary=False)
            ss = payload["slot_saturation"]
            assert ss["marginal_basis"] == "measured_recycle_median"
            assert ss["marginal_rph"] == pytest.approx(3200.0)
            assert ss["marginal_hourly"]["kryptonite"] == pytest.approx(1600.0)
            by_p = ss["by_planet"]
            assert by_p["101"]["peak_hi_p01_48h"] == 12
            assert by_p["102"]["samples"] == 0
            assert by_p["103"]["peak_hi_p01_48h"] == 4

        # Drift detection fires once on legacy meta_parameters lacking ai_slot_saturation_enabled.
        legacy_meta = {
            "planner_valuation": "starbase",
            "payback_window_days": 14.0,
            "ai_use_measured_travel_law": True,
            "ai_pig_build_value_enabled": True,
            "transport_dispatch_delay_minutes": 30.0,
            "ai_accelerator_payback_enabled": True,
        }
        assert detect_ai_config_drift(cfg_default, legacy_meta) == "slot_saturation_config_changed"
        assert detect_ai_config_drift(cfg_off, legacy_meta) is None
        _, _, run_p, _ = resolve_ai_job_params(
            {"id": 1, "result": {"schema_version": 1, "planets": [], "planned_research_levels": {}}},
            None,
            params={},
            auto_run_config_if_missing=False,
            override_config_run_id=None,
            override_config_result=None,
            cfg=cfg_off,
        )
        assert run_p["ai_slot_saturation_enabled"] is False
    finally:
        bridge.close()


def test_slot_saturation_live_high_counts_transports_and_stations_with_recyclers() -> None:
    now_ts = 1_700_000_000.0
    p1 = _planet(101, "02:380:12", "Hub", b10=10)
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="SatTest",
        timestamp=now_ts,
        planets=(p1,),
        active_planet_id=101,
        active_queues=(
            _flight_job("Transport", p1.coords, "02:381:10", now_ts + 600.0, detail="Outbound · 60 Recycler"),
            _flight_job("Station", p1.coords, "02:381:04", now_ts + 600.0, detail="Outbound · 15 Recycler"),
            _flight_job("Recycle", p1.coords, "02:385:09", now_ts + 600.0, detail="Outbound · 3 Recycler"),
            _flight_job("Attack", p1.coords, "02:357:08", now_ts + 600.0, detail="Outbound · 40 Large transport"),
            _flight_job("Espionage", p1.coords, "02:358:08", now_ts + 600.0, detail="Outbound · 1 Spy probe"),
        ),
    )
    assert planet_live_high_p01_in_flight(st, p1) == 4


def test_db_slot_saturation_usable_cap_non_spy_running_and_current_limit(tmp_path: Path) -> None:
    now_ts = 1_700_000_000.0
    cfg = StrategyConfig(planner_mode="ai_planner", colony_escape_reserved_slots=1)
    cfg_path = tmp_path / "cfg_slots.json"
    save_strategy_config(cfg, cfg_path)
    p1 = _planet(201, "02:378:04", "Colony4", b10=7)
    live_state = GameState(
        universe_id=31,
        user_id=1,
        nickname="SlotTruth",
        timestamp=now_ts,
        planets=(p1,),
        active_planet_id=201,
        speedup_factor=20.0,
    )
    bridge = GameApiBridge(
        client_factory=lambda _p: mock.MagicMock(), config_path=cfg_path, db_path=tmp_path / "slot_truth.db"
    )
    try:
        assert bridge.ctx.db is not None
        with bridge.ctx.db._store.session() as session:
            session.merge(
                StrategyConfigStore(
                    id=1,
                    config_json=json.dumps({"colony_escape_reserved_slots": 1}),
                    updated_ts=now_ts,
                )
            )
            session.merge(
                LatestStateHot(
                    id=1,
                    updated_ts=now_ts,
                    state_json=json.dumps(
                        {
                            "universe_id": 31,
                            "user_id": 1,
                            "nickname": "SlotTruth",
                            "timestamp": now_ts,
                            "active_planet_id": 201,
                            "raid_stats": {"fleet_slot_limits": {"201": 7}},
                            "planets": [
                                {
                                    "planet_id": 201,
                                    "name": "Colony4",
                                    "coords": "02:378:04",
                                    "planet_type": "normal",
                                    "temperature": 15,
                                    "fields_used": 90,
                                    "fields_max": 280,
                                    "buildings": dict(p1.buildings),
                                }
                            ],
                        }
                    ),
                )
            )
            # Paused/captcha samples at usable cap MUST be skipped.
            for idx in range(70):
                session.add(
                    PlanEvalSample(
                        sample_bucket=idx + 1,
                        ts=now_ts - 36000.0 + idx * 60.0,
                        empire_json=json.dumps(
                            {"runtime": {"paused": (idx % 2 == 0), "captcha_blocked": (idx % 2 == 1)}}
                        ),
                        colonies_json=json.dumps(
                            [
                                {
                                    "planet_id": 201,
                                    "coords": "02:378:04",
                                    "slots": {"limit": 7, "level": 7, "used": 7, "missions": {"attack": 7}},
                                }
                            ]
                        ),
                    )
                )
            # Running samples at OLD limit=6 MUST be ignored when current_limit=7.
            for idx in range(70):
                session.add(
                    PlanEvalSample(
                        sample_bucket=100 + idx,
                        ts=now_ts - 30000.0 + idx * 60.0,
                        empire_json=json.dumps({"runtime": {"paused": False, "captcha_blocked": False}}),
                        colonies_json=json.dumps(
                            [
                                {
                                    "planet_id": 201,
                                    "coords": "02:378:04",
                                    "slots": {"limit": 6, "level": 6, "used": 6, "missions": {"attack": 6}},
                                }
                            ]
                        ),
                    )
                )
            # Only 59 running samples at current_limit=7 -> below 60 minimum sample floor -> sat_share == 0.0.
            for idx in range(59):
                session.add(
                    PlanEvalSample(
                        sample_bucket=200 + idx,
                        ts=now_ts - 20000.0 + idx * 60.0,
                        empire_json=json.dumps({"runtime": {"paused": False, "captcha_blocked": False}}),
                        colonies_json=json.dumps(
                            [
                                {
                                    "planet_id": 201,
                                    "coords": "02:378:04",
                                    "slots": {
                                        "limit": 7,
                                        "level": 7,
                                        "used": 7,
                                        "missions": {"attack": 2, "recycle": 2, "transport": 1, "station": 1, "spy": 1},
                                    },
                                }
                            ]
                        ),
                    )
                )
            session.flush()
            low_n = query_raid_stats_detailed(session, now=now_ts, include_telemetry_summary=False)["slot_saturation"]
            entry_low = low_n["by_planet"]["201"]
            assert entry_low["samples"] == 59
            assert entry_low["usable_limit"] == 6
            assert entry_low["sat_samples"] == 59
            assert entry_low["sat_share"] == 0.0
            detail_low = planet_slot_saturation_detail(replace(live_state, raid_stats={"slot_saturation": low_n}), p1)
            assert (detail_low.saturated, detail_low.share) == (False, 0.0)

            # Add 21 running samples below usable_limit (5 non-SPY + 2 SPY) -> total 80 >= 60, share = 59/80.
            for idx in range(21):
                session.add(
                    PlanEvalSample(
                        sample_bucket=300 + idx,
                        ts=now_ts - 10000.0 + idx * 60.0,
                        empire_json=json.dumps({"runtime": {"paused": False, "captcha_blocked": False}}),
                        colonies_json=json.dumps(
                            [
                                {
                                    "planet_id": 201,
                                    "coords": "02:378:04",
                                    "slots": {
                                        "limit": 7,
                                        "level": 7,
                                        "used": 7,
                                        "missions": {"attack": 2, "recycle": 1, "transport": 2, "spy": 2},
                                    },
                                }
                            ]
                        ),
                    )
                )
            session.flush()
            full_n = query_raid_stats_detailed(session, now=now_ts, include_telemetry_summary=False)["slot_saturation"]
            entry = full_n["by_planet"]["201"]
            assert entry["samples"] == 80
            assert entry["usable_limit"] == 6
            assert entry["sat_samples"] == 59
            assert entry["sat_share"] == pytest.approx(59 / 80, abs=1e-6)
            assert entry["mean_flights_48h"] == pytest.approx((59 * 6 + 21 * 5) / 80, abs=0.02)
            assert entry["peak_flights_48h"] == 6
    finally:
        bridge.close()


def test_share_scaled_payback_parity_between_ai_planner_and_config_optimizer() -> None:
    now_ts = 1_700_000_000.0
    col = _planet(401, "02:378:04", "Colony", b10=7, b1=28, b2=26, b3=28, b4=24, b5=24, b7=12, b8=12, b9=6)

    def _run_both(sat_samples: int, window_days: float = 14.0) -> tuple[list[int], int]:
        params = {
            "planner_valuation": "starbase",
            "payback_window_days": window_days,
            "ai_slot_saturation_enabled": True,
            "ga_generations": 0,
            "pad_generic_colonies": False,
            "reward_weeks": 26,
            "weekly_discount": 0.99,
        }
        sb_cfg = StrategyConfig(
            planner_valuation="starbase", payback_window_days=window_days, ai_slot_saturation_enabled=True
        )
        sat_root = {
            "window_hours": 48.0,
            "marginal_rph": 20_000.0,
            "marginal_basis": "measured_recycle_median",
            "marginal_hourly": {"pig_iron": 5_000.0, "metal": 5_000.0, "kryptonite": 5_000.0, "spice": 5_000.0},
            "by_planet": {
                "401": {
                    "samples": 100,
                    "min_samples": MIN_SLOT_SAT_SAMPLES,
                    "sat_samples": sat_samples,
                    "last_limit": 7,
                    "last_level": 7,
                    "usable_limit": 6,
                    "mean_flights_48h": 5.0 if sat_samples else 2.0,
                    "peak_flights_48h": 6 if sat_samples else 4,
                    "marginal_rph": 20_000.0,
                }
            },
        }
        # Deliberately tiny empire slot_income (9.5k/h) proves 20k/h is NOT clamped to emp_rph.
        tel = {
            "income_basis": ai_mod.REALIZED_INCOME_BASIS,
            "sample_count": 40,
            "median_loot": {"pig_iron": 5_000.0, "metal": 5_000.0, "kryptonite": 5_000.0, "spice": 5_000.0},
            "median_round_trip_seconds": 1800.0,
            "income_per_slot_per_hour": {
                "pig_iron": 2_375.0,
                "metal": 2_375.0,
                "kryptonite": 2_375.0,
                "spice": 2_375.0,
            },
            "hourly_loot": {"pig_iron": 5_000.0, "metal": 5_000.0, "kryptonite": 5_000.0, "spice": 5_000.0},
            "slot_saturation": sat_root,
        }
        st = GameState(
            universe_id=31,
            user_id=1,
            nickname="ShareParity",
            timestamp=now_ts,
            planets=(col,),
            active_planet_id=401,
            researches={"r1": 12, "r2": 12},
            speedup_factor=20.0,
            raid_stats={"slot_saturation": sat_root, "fleet_slot_limits": {401: 7}},
        )
        co_res = co_mod.run_config_optimizer(
            st,
            universe_research_max={"r1": 12, "r2": 12},
            params={
                "misc_building_levels": {**co_mod.DEFAULT_CONFIG_OPTIMIZER_PARAMS["misc_building_levels"], "b10": 15},
                "ga_population_size": 10,
                "ga_generations": 2,
                "catalogue_grid_size": 200,
                "payback_window_days": window_days,
                "planner_valuation": "starbase",
            },
        )
        co_target = next(int(b["target_level"]) for b in co_res["planets"][0]["buildings"] if b["key"] == "b10")
        tgt = _target_doc([(col, {**col.buildings, "b1": 29, "b10": 15}, None)], planned_research={"r1": 12, "r2": 12})
        ai_res = ai_mod.run_ai_planner(st, tgt, attack_telemetry=tel, params=params, starbase_config=sb_cfg)
        ai_b10 = [int(s["target_level"]) for s in ai_res["steps"] if s.get("entity_key") == "b10"]
        return ai_b10, co_target

    # 1) Low share (2/100 -> 400/h credit) fails 14d payback -> BOTH AI-Planner and CO hold at L7.
    ai_fail, co_fail = _run_both(2, 14.0)
    assert ai_fail == []
    assert co_fail == 7

    # 2) Borderline share (8/100 -> 1.6k/h credit) fails 14d payback but passes 30d in BOTH planners.
    assert _run_both(8, 14.0) == ([], 7)
    assert _run_both(8, 30.0) == ([8], 8)

    # 3) High share (50/100 -> 10k/h credit) passes 14d payback -> BOTH AI-Planner and CO advance +1 to L8 only.
    ai_pass, co_pass = _run_both(50, 14.0)
    assert ai_pass == [8]
    assert co_pass == 8


def test_reserved_b10_builds_ungated_in_ai_planner_when_non_critical_and_14d_gated() -> None:
    now_ts = 1_700_000_000.0
    hub = _planet(
        501,
        "02:380:12",
        "HubCritical",
        b10=14,
        b1=30,
        b2=28,
        b3=30,
        b4=26,
        b5=25,
        b7=12,
        b8=14,
        resources=Resources(2_000_000, 2_000_000, 2_000_000, 1_000_000),
    )
    col = _planet(
        502,
        "02:380:13",
        "ColReserved",
        b10=4,
        b1=32,
        b2=30,
        b3=32,
        b4=28,
        b5=25,
        b7=12,
        b8=0,
        resources=Resources(500_000, 500_000, 500_000, 200_000),
    )
    sat_root = {
        "window_hours": 48.0,
        "by_planet": {
            "501": {"samples": 100, "min_samples": MIN_SLOT_SAT_SAMPLES, "sat_samples": 0, "last_limit": 14},
            "502": {"samples": 100, "min_samples": MIN_SLOT_SAT_SAMPLES, "sat_samples": 0, "last_limit": 4},
        },
    }
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="ReservedCmd",
        timestamp=now_ts,
        planets=(hub, col),
        active_planet_id=501,
        researches={"r1": 10, "r2": 10},
        speedup_factor=20.0,
        raid_stats={"slot_saturation": sat_root, "fleet_slot_limits": {501: 14, 502: 4}},
    )
    # Colony has non-critical queue (Hub builds labs+mines), mines > 14d payback, 0 slot saturation,
    # YET reserved_floors["b10"]=9 MUST build all levels 5..9 without being refused by payback or urgent<=0!
    tgt = _target_doc(
        [
            (hub, {**hub.buildings, "b1": 31, "b8": 16}, None),
            (col, {**col.buildings, "b1": 34, "b10": 6}, {"b10": 9}),
        ],
        planned_research={"r1": 12, "r2": 12},
    )
    ai_res = ai_mod.run_ai_planner(
        st,
        tgt,
        params={
            "planner_valuation": "starbase",
            "payback_window_days": 14.0,
            "ai_slot_saturation_enabled": True,
            "ga_generations": 0,
            "pad_generic_colonies": False,
            "reward_weeks": 12,
        },
        starbase_config=StrategyConfig(
            planner_valuation="starbase", payback_window_days=14.0, ai_slot_saturation_enabled=True
        ),
    )
    col_b10_lvls = [
        int(s["target_level"]) for s in ai_res["steps"] if s.get("entity_key") == "b10" and s.get("planet_id") == 502
    ]
    assert col_b10_lvls == [5, 6, 7, 8, 9]
    assert [s for s in ai_res["steps"] if s.get("entity_key") == "b10" and s.get("planet_id") == 501] == []


def test_config_optimizer_exposes_b10_goal_detail_when_held_and_validated() -> None:
    from backend.runtime.api.payloads.planners import ConfigOptimizerB10GoalDetail, ConfigOptimizerPlanetRecord

    now_ts = 1_700_000_000.0
    col = _planet(601, "02:381:04", "ColonyHold", b10=7, b1=28, b2=26, b3=28, b4=24, b5=24, b7=12, b8=12, b9=6)
    sat_zero = {
        "window_hours": 48.0,
        "marginal_rph": 20_000.0,
        "marginal_hourly": {"pig_iron": 5_000.0, "metal": 5_000.0, "kryptonite": 5_000.0, "spice": 5_000.0},
        "by_planet": {
            "601": {
                "samples": 80,
                "min_samples": MIN_SLOT_SAT_SAMPLES,
                "sat_samples": 0,
                "last_limit": 7,
                "last_level": 7,
                "usable_limit": 6,
                "mean_flights_48h": 2.0,
                "peak_flights_48h": 4,
                "marginal_rph": 20_000.0,
            }
        },
    }
    st_zero = GameState(
        universe_id=31,
        user_id=1,
        nickname="HoldUI",
        timestamp=now_ts,
        planets=(col,),
        active_planet_id=601,
        researches={"r1": 12, "r2": 12},
        speedup_factor=20.0,
        raid_stats={"slot_saturation": sat_zero, "fleet_slot_limits": {601: 7}},
    )
    co_zero = co_mod.run_config_optimizer(
        st_zero,
        universe_research_max={"r1": 12, "r2": 12},
        params={
            "misc_building_levels": {**co_mod.DEFAULT_CONFIG_OPTIMIZER_PARAMS["misc_building_levels"], "b10": 15},
            "ga_population_size": 10,
            "ga_generations": 2,
            "catalogue_grid_size": 200,
        },
    )
    det_zero = co_zero["planets"][0]["b10_goal_detail"]
    assert det_zero["wanted_level"] == 15
    assert det_zero["target_level"] == 7
    assert det_zero["held_below_wanted"] is True
    assert det_zero["hold_reason"] == "Minimum 15, held at 7: mean 2.0 / peak 4 of 6 usable slots in 48 h"
    rec = ConfigOptimizerPlanetRecord(
        planet_id=601,
        b10_goal_detail=ConfigOptimizerB10GoalDetail(**det_zero),
    )
    assert rec.b10_goal_detail is not None
    assert rec.b10_goal_detail.hold_reason == det_zero["hold_reason"]

    # Payback rejection also records the share and payback verdict in hold_reason.
    sat_pb_fail = {
        **sat_zero,
        "by_planet": {
            "601": {
                **sat_zero["by_planet"]["601"],
                "sat_samples": 2,
                "mean_flights_48h": 3.5,
                "peak_flights_48h": 6,
            }
        },
    }
    st_pb = GameState(
        universe_id=31,
        user_id=1,
        nickname="HoldPB",
        timestamp=now_ts,
        planets=(col,),
        active_planet_id=601,
        researches={"r1": 12, "r2": 12},
        speedup_factor=20.0,
        raid_stats={"slot_saturation": sat_pb_fail, "fleet_slot_limits": {601: 7}},
    )
    co_pb = co_mod.run_config_optimizer(
        st_pb,
        universe_research_max={"r1": 12, "r2": 12},
        params={
            "misc_building_levels": {**co_mod.DEFAULT_CONFIG_OPTIMIZER_PARAMS["misc_building_levels"], "b10": 15},
            "ga_population_size": 10,
            "ga_generations": 2,
            "catalogue_grid_size": 200,
            "payback_window_days": 14.0,
            "planner_valuation": "starbase",
        },
    )
    det_pb = co_pb["planets"][0]["b10_goal_detail"]
    assert det_pb["held_below_wanted"] is True
    assert det_pb["payback_passes"] is False
    assert "2/80" in det_pb["hold_reason"] and "> 14d" in det_pb["hold_reason"]


def test_hub_manual_rubble_outlier_filtered_and_capped_at_empire_median(tmp_path: Path) -> None:
    """Manual queue / event_rubble dumps drop out of both medians, and planet medians require >=20 and min(p, emp)."""
    now_ts = 1_795_991_857.0
    hub = _planet(
        12476,
        "02:380:12",
        "Hub",
        b10=14,
        b1=30,
        b2=28,
        b3=30,
        b4=24,
        b5=25,
        b7=14,
        b8=12,
        b9=8,
        extra_blds={"b17": 12},
    )
    col_new = _planet(12500, "02:382:04", "NewCol", b10=4, b1=22, b2=18, b3=22, b4=18, b5=18, b7=8, b8=8, b9=4)
    col_hi = _planet(12487, "02:381:07", "HighMedCol", b10=11, b1=29, b2=27, b3=29, b4=23, b5=24, b7=12, b8=12, b9=6)
    col_lo = _planet(12436, "02:378:04", "LowMedCol", b10=7, b1=28, b2=26, b3=28, b4=22, b5=23, b7=12, b8=12, b9=6)
    planets = (hub, col_new, col_hi, col_lo)
    base_state = GameState(
        universe_id=31,
        user_id=1,
        nickname="OutlierTest",
        timestamp=now_ts,
        planets=planets,
        active_planet_id=12476,
        researches={"r1": 14, "r2": 14, "r3": 12, "r4": 10},
        speedup_factor=20.0,
    )

    cfg_path = tmp_path / "cfg_hub.json"
    save_strategy_config(StrategyConfig(planner_valuation="starbase", ai_slot_saturation_enabled=True), cfg_path)
    bridge = GameApiBridge(
        client_factory=lambda _p: mock.MagicMock(), config_path=cfg_path, db_path=tmp_path / "hub_outlier.db"
    )
    try:
        assert bridge.ctx.db is not None
        with bridge.ctx.db._store.session() as session:
            session.merge(
                StrategyConfigStore(
                    id=1,
                    config_json=json.dumps(
                        {
                            "planner_valuation": "starbase",
                            "payback_window_days": 14.0,
                            "colony_escape_reserved_slots": 1,
                            "ai_slot_saturation_enabled": True,
                        }
                    ),
                    updated_ts=now_ts,
                )
            )
            session.merge(
                LatestStateHot(
                    id=1,
                    updated_ts=now_ts,
                    state_json=json.dumps(
                        {
                            "universe_id": 31,
                            "user_id": 1,
                            "nickname": "OutlierTest",
                            "timestamp": now_ts,
                            "active_planet_id": 12476,
                            "speedup_factor": 20.0,
                            "researches": {"r1": 14, "r2": 14, "r3": 12, "r4": 10},
                            "raid_stats": {"fleet_slot_limits": {"12476": 14, "12500": 4, "12487": 11, "12436": 7}},
                            "planets": [
                                {
                                    "planet_id": p.planet_id,
                                    "name": p.name,
                                    "coords": p.coords,
                                    "planet_type": "normal",
                                    "temperature": 15,
                                    "fields_used": 90,
                                    "fields_max": 280,
                                    "buildings": dict(p.buildings),
                                }
                                for p in planets
                            ],
                        }
                    ),
                )
            )
            # 100 running samples matching live saturation shares (~37% Hub at 13/14, ~21% 02:382:04 at 3/4).
            for idx in range(100):
                hub_used = 13 if idx < 37 else 9
                new_used = 3 if idx < 21 else 1
                colonies_snap = [
                    {
                        "planet_id": 12476,
                        "coords": "02:380:12",
                        "slots": {"limit": 14, "used": hub_used, "level": 14, "missions": {"attack": hub_used}},
                    },
                    {
                        "planet_id": 12500,
                        "coords": "02:382:04",
                        "slots": {"limit": 4, "used": new_used, "level": 4, "missions": {"recycle": new_used}},
                    },
                    {
                        "planet_id": 12487,
                        "coords": "02:381:07",
                        "slots": {
                            "limit": 11,
                            "used": 10 if idx < 15 else 3,
                            "level": 11,
                            "missions": {"recycle": 10 if idx < 15 else 3},
                        },
                    },
                    {
                        "planet_id": 12436,
                        "coords": "02:378:04",
                        "slots": {
                            "limit": 7,
                            "used": 6 if idx < 12 else 2,
                            "level": 7,
                            "missions": {"recycle": 6 if idx < 12 else 2},
                        },
                    },
                ]
                session.add(
                    PlanEvalSample(
                        sample_bucket=idx + 1,
                        ts=now_ts - 3600.0 + idx * 10.0,
                        colonies_json=json.dumps(colonies_snap),
                    )
                )

            def _add_recycle(
                pid: int, coords: str, rph: float, offset_s: float, *, tag: str = "other", reason: str = ""
            ) -> None:
                session.add(
                    ActionHistory(
                        ts=now_ts - offset_s,
                        source="commander",
                        command="recycle",
                        priority="P2",
                        kind="RECYCLE",
                        planet_id=pid,
                        planet_coords=coords,
                        executed=1,
                        dry_run=0,
                        details_json=json.dumps(
                            {
                                "origin_planet_id": pid,
                                "value_per_slot_hour": rph,
                                "plan": {"tag": tag, "reason": reason or f"Harvest {coords}"},
                            }
                        ),
                    )
                )

            # Hub's 6 Nov-28 manual rubble dumps (median 6,858,917/h): must be excluded from both medians.
            for idx, dump_rph in enumerate(
                (17_498_406.15, 3_716_775.21, 2_555_282.96, 7_274_609.37, 6_443_224.57, 9_012_966.17)
            ):
                _add_recycle(
                    12476,
                    "02:380:12",
                    dump_rph,
                    3600.0 + idx * 60.0,
                    tag="manual_queue",
                    reason=f"User Queue #{37 + idx}",
                )
            # Rubble-event harvests must also be excluded from both empire and planet medians.
            for idx in range(5):
                _add_recycle(
                    12500,
                    "02:382:04",
                    927_512.27,
                    4200.0 + idx * 60.0,
                    tag="event_rubble",
                    reason="Rubblefields event: Harvest",
                )
            # Normal fleet samples: 22 on 12436 @ 110k (<emp), 15 on 12500 @ 253_269.64 (<20), 24 on 12487 @ 400k (>emp).
            for idx in range(22):
                _add_recycle(12436, "02:378:04", 110_000.0, 5000.0 + idx * 10.0)
            for idx in range(15):
                _add_recycle(12500, "02:382:04", 253_269.64, 6000.0 + idx * 10.0)
            for idx in range(24):
                _add_recycle(12487, "02:381:07", 400_000.0, 7000.0 + idx * 10.0)

            session.add(
                LootRecycleHourly(
                    hour_bucket=int((now_ts - 3600.0) // 3600.0),
                    recycled_pig_iron=57_510.72,
                    recycled_metal=74_089.38,
                    recycled_kryptonite=141_565.22,
                    recycled_spice=56_187.78,
                    recycled_total=329_353.10,
                )
            )
            session.flush()
            stats = query_raid_stats_detailed(session, now=now_ts, include_telemetry_summary=False)

        sat = stats["slot_saturation"]
        assert isinstance(sat, dict)
        assert sat["marginal_rph"] == pytest.approx(253_269.64, rel=1e-4)
        by_p = sat["by_planet"]
        assert by_p["12476"]["marginal_rph"] == pytest.approx(253_269.64, rel=1e-4)
        assert by_p["12500"]["marginal_rph"] == pytest.approx(253_269.64, rel=1e-4)
        assert by_p["12487"]["marginal_rph"] == pytest.approx(253_269.64, rel=1e-4)
        assert by_p["12436"]["marginal_rph"] == pytest.approx(110_000.0, rel=1e-4)

        # Direct resolve_planet_marginal_vec4 cap even when by_planet reports a higher per-planet number.
        overridden_sat = {**sat, "by_planet": {**by_p, "12476": {**by_p["12476"], "marginal_rph": 6_858_917.0}}}
        assert sum(
            resolve_planet_marginal_vec4(replace(base_state, raid_stats={"slot_saturation": overridden_sat}), hub)
        ) == pytest.approx(253_269.64, rel=1e-4)

        eval_state = replace(
            base_state,
            raid_stats={
                **stats,
                "fleet_slot_limits": {12476: 14, 12500: 4, 12487: 11, 12436: 7},
                "starbase_effective_weights": {
                    "pig_iron": 0.0,
                    "metal": 0.872509,
                    "kryptonite": 0.059172,
                    "spice": 1.0,
                },
            },
        )
        for win_days in (14.0, 30.0):
            co_res = co_mod.run_config_optimizer(
                eval_state,
                universe_research_max={"r1": 14, "r2": 14, "r3": 12, "r4": 10},
                params={
                    "misc_building_levels": {
                        **co_mod.DEFAULT_CONFIG_OPTIMIZER_PARAMS["misc_building_levels"],
                        "b10": 15,
                    },
                    "payback_window_days": win_days,
                    "planner_valuation": "starbase",
                    "ai_slot_saturation_enabled": True,
                    "ga_population_size": 10,
                    "ga_generations": 2,
                    "catalogue_grid_size": 200,
                },
            )
            by_pid_co = {int(r["planet_id"]): r for r in co_res["planets"]}
            hub_b10_det = by_pid_co[12476]["b10_goal_detail"]
            col_b10_det = by_pid_co[12500]["b10_goal_detail"]
            assert hub_b10_det["target_level"] == 14
            assert hub_b10_det["payback_passes"] is False
            assert float(hub_b10_det["payback_days"]) > 30.0
            assert "held at 14" in hub_b10_det["hold_reason"]
            assert col_b10_det["target_level"] == 5

            ai_res = ai_mod.run_ai_planner(
                eval_state,
                co_res,
                attack_telemetry={"slot_saturation": sat},
                params={
                    "planner_valuation": "starbase",
                    "payback_window_days": win_days,
                    "ai_slot_saturation_enabled": True,
                    "ga_generations": 0,
                },
                starbase_config=StrategyConfig(
                    planner_valuation="starbase",
                    payback_window_days=win_days,
                    ai_slot_saturation_enabled=True,
                ),
            )
            assert [s for s in ai_res["steps"] if s.get("entity_key") == "b10" and s.get("planet_id") == 12476] == []
            assert [
                int(s["target_level"])
                for s in ai_res["steps"]
                if s.get("entity_key") == "b10" and s.get("planet_id") == 12500
            ] == [5]
    finally:
        bridge.close()
