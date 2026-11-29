"""Unit tests for Stage 1 `furnace-pig`: saturated-Pig JIT furnace control and weighted Hub convoys."""

from __future__ import annotations

from dataclasses import replace

import pytest

from backend.combat.cargo import pack_weighted_resource_budget
from backend.core.config import StrategyConfig, strategy_config_from_dict
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, QueueJob, Resources
from backend.core.settings import SETTING_SPEC_BY_KEY
from backend.planner.heuristics import (
    plan_ai_blast_furnace_throttles,
    plan_hub_convoys,
    summarize_hub_convoy,
)
from backend.runtime.api.payloads.strategy_config import StrategyConfigData
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge._helpers_validation import validate_config_patch

BASE_TS = 1_795_640_000.0
YEAR_S = 365.0 * 86_400.0


def _planet(
    pid: int,
    coords: str,
    *,
    name: str = "Col",
    b1: int = 28,
    b2: int = 27,
    b3: int = 24,
    b4: int = 22,
    b5: int = 27,
    b8: int = 0,
    b9: int = 13,
    b2_pct: int = 0,
    e_prod: int = 20_000,
    e_used: int = 15_000,
    resources: Resources | None = None,
    storage: Resources | None = None,
    ships: dict[str, int] | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        planet_type="normal",
        temperature=25,
        fields_used=160,
        fields_max=300,
        energy=EnergyBalance(produced=e_prod, used=e_used),
        buildings={
            "b1": b1,
            "b2": b2,
            "b3": b3,
            "b4": b4,
            "b5": b5,
            "b7": 10,
            "b8": b8,
            "b9": b9,
            "b10": 10,
        },
        resources=resources or Resources(5_000_000, 500_000, 1_000_000, 1_000_000),
        storage=storage or Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        ships=dict(ships or {}),
        economy_rates={"resource1": 100, "resource2": b2_pct, "resource3": 100, "resource4": 100},
    )


def _state(
    *planets: PlanetState,
    ts: float = BASE_TS,
    queues: tuple[QueueJob, ...] = (),
) -> GameState:
    return GameState(
        universe_id=31,
        user_id=103603,
        nickname="Cmdr",
        timestamp=ts,
        speedup_factor=20.0,
        active_planet_id=planets[0].planet_id,
        planets=tuple(planets),
        researches={"r1": 14, "r2": 10, "r15": 2},
        active_queues=queues,
    )


def _wait_step(
    pid: int,
    coords: str,
    *,
    name: str = "Fusion plant L29",
    cost_pig: int = 0,
    cost_met: int = 0,
    cost_kry: int = 0,
    miss_pig: int = 0,
    miss_met: int = 0,
    miss_kry: int = 0,
    priority: str = "P1",
) -> PlannedAction:
    return PlannedAction(
        priority=priority,
        kind="WAIT_RESOURCES",
        planet_id=pid,
        planet_coords=coords,
        target_id=5,
        target_name=name,
        target_level=29,
        cost=Resources(pig_iron=cost_pig, metal=cost_met, kryptonite=cost_kry, spice=0),
        missing=Resources(pig_iron=miss_pig, metal=miss_met, kryptonite=miss_kry, spice=0),
        reason=f"AI-Planner #1: {name}",
        executable_now=False,
    )


def _cfg(**overrides: object) -> StrategyConfig:
    base: dict[str, object] = {
        "planner_mode": "ai_planner",
        "planner_valuation": "starbase",
        "ai_adaptive_execution": True,
        "allow_multi_planet": True,
        "allow_transport": True,
        "auto_throttle_blast_furnace": True,
        "max_planets": 2,
        "starbase_program_enabled": True,
        "starbase_value_enabled": True,
        "hub_convoy_enabled": True,
        "hub_convoy_spice_floor": 100_000,
        "hub_convoy_min_load": 400_000,
    }
    base.update(overrides)
    return StrategyConfig(**base)  # type: ignore[arg-type]


def test_starbase_value_enabled_setting_schema_and_validation() -> None:
    assert "starbase_value_enabled" in SETTING_SPEC_BY_KEY
    assert StrategyConfig().starbase_value_enabled is True
    assert StrategyConfigData().starbase_value_enabled is True
    assert validate_config_patch({"starbase_value_enabled": False}) is None
    with pytest.raises(ApiRequestError):
        validate_config_patch({"starbase_value_enabled": "yes"}, strict_bools=True)
    assert strategy_config_from_dict({"starbase_value_enabled": False}).starbase_value_enabled is False


def test_saturated_pig_ignores_ai_pig_unprofitable_lookahead_and_empire_short() -> None:
    """When mines saturate furnaces (`w_pig = 0`), colony smelts despite `ai_pig_build_value`, lookahead, and other colonies."""
    hub = _planet(
        101,
        "02:380:12",
        name="Hub",
        b8=12,
        b1=27,
        b2=26,
        b2_pct=0,
        resources=Resources(850_000, 28_000_000, 45_000_000, 38_000_000),
    )
    # #TG-like colony: 5.69M Pig + 1.50M inbound = 7.19M, build queue has 3.07h left -> +1.09M net Pig = 8.28M >= 8.21M!
    tg = _planet(
        102,
        "02:379:06",
        name="TG",
        b1=28,
        b2=27,
        b2_pct=0,
        resources=Resources(5_690_000, 10_000, 1_000_000, 1_000_000),
    )
    st = _state(hub, tg)
    # Hub has huge 8.21M P0 Pig shortfall (exempt from 1.5x save gate); TG has 8.21M step covered by stock+inbound+queue.
    waiting = [
        _wait_step(101, "02:380:12", name="Fusion plant L29", cost_pig=8_210_000, miss_pig=7_360_000, priority="P0"),
        _wait_step(102, "02:379:06", name="Fusion plant L29", cost_pig=8_210_000, miss_pig=2_520_000),
    ]
    # Even if AI-Planner summary claims 2*w0 >= w1 AND has huge future lookahead steps, leaf w_pig=0 wins.
    ai_plan = {
        "created_ts": BASE_TS,
        "summary": {
            "valuation": "starbase",
            "prices": {"pig_iron": 0.60, "metal": 1.0, "kryptonite": 0.3, "spice": 0.2},
        },
        "steps": [
            {
                "seq": 1,
                "kind": "BUILD",
                "planet_id": 102,
                "planet_coords": "02:379:06",
                "entity_key": "b5",
                "entity_name": "Fusion plant",
                "target_level": 30,
                "start_sec": 7200.0,
                "cost": {"pig_iron": 25_000_000, "metal": 0, "kryptonite": 0, "spice": 0},
            }
        ],
    }
    acts = plan_ai_blast_furnace_throttles(
        st,
        waiting,
        [],
        _cfg(),
        inbound_cargo_by_planet={102: Resources(pig_iron=1_500_000)},
        in_progress_rem_by_planet={101: 0.91 * 3600.0, 102: 3.07 * 3600.0},
        enable_surplus_smelting=True,
        ai_plan_result=ai_plan,
        now_ts=BASE_TS,
    )
    by_pid = {a.planet_id: a for a in acts}
    # TG turns ON to 100% cleanly; Hub stays OFF (0.85M + 0.30M*0.91h << 8.21M) to save Pig for its own step.
    assert 102 in by_pid and by_pid[102].target_level == 100
    assert 101 not in by_pid

    # With starbase_value_enabled=False, legacy ai_pig_build_value / empire_pig_short keeps TG OFF!
    acts_legacy = plan_ai_blast_furnace_throttles(
        st,
        waiting,
        [],
        _cfg(starbase_value_enabled=False),
        inbound_cargo_by_planet={102: Resources(pig_iron=1_500_000)},
        in_progress_rem_by_planet={101: 0.91 * 3600.0, 102: 3.07 * 3600.0},
        enable_surplus_smelting=True,
        ai_plan_result=ai_plan,
        now_ts=BASE_TS,
    )
    assert all(a.planet_id != 102 for a in acts_legacy)


def test_saturated_pig_jit_pause_energy_guard_metal_full_and_toggles_24h_cap() -> None:
    """JIT pauses only when queue runway runs out; tiny delays stay ON; energy/metal-full emergencies and 24h cap hold."""
    hub = _planet(
        101,
        "02:380:12",
        name="Hub",
        b8=12,
        b2_pct=100,
        resources=Resources(10_000_000, 28_000_000, 45_000_000, 38_000_000),
    )
    # Colony 102: b1=28 (~848k/h gross), b2=27 (~494k/h burn -> +354k/h net).
    # Next step needs 2.50M Pig, colony holds 1.50M Pig -> gap = 1.00M -> t_off = 1.18h, t_on = 2.82h.
    col_on = _planet(
        102,
        "02:379:06",
        name="Col",
        b1=28,
        b2=27,
        b2_pct=100,
        resources=Resources(1_500_000, 500_000, 1_000_000, 1_000_000),
    )
    wait_big_p1 = [_wait_step(102, "02:379:06", name="Fusion plant L29", cost_pig=2_500_000, miss_pig=1_000_000)]
    wait_big = [replace(wait_big_p1[0], priority="P0")]
    st = _state(hub, col_on)

    # 0. P1 step with no payback figure fails the 1.5x save test -> furnace stays ON and annotates the waiting step!
    assert (
        plan_ai_blast_furnace_throttles(
            st,
            wait_big_p1,
            [],
            _cfg(),
            in_progress_rem_by_planet={102: 0.5 * 3600.0},
            enable_surplus_smelting=True,
            now_ts=BASE_TS,
        )
        == []
    )
    assert "[Furnace stays on:" in wait_big_p1[0].reason

    # 1. Queue has 2.0h left (> t_off 1.18h + 0.25h JIT margin) -> keep smelting ON even for P0!
    assert (
        plan_ai_blast_furnace_throttles(
            st,
            wait_big,
            [],
            _cfg(),
            in_progress_rem_by_planet={102: 2.0 * 3600.0},
            enable_surplus_smelting=True,
            now_ts=BASE_TS,
        )
        == []
    )

    # 2. Queue has 0.5h left (<= t_off 1.18h + 0.25h, extra_delay ~98m > 15m) -> pause OFF cleanly!
    pause_acts = plan_ai_blast_furnace_throttles(
        st,
        wait_big,
        [],
        _cfg(),
        in_progress_rem_by_planet={102: 0.5 * 3600.0},
        enable_surplus_smelting=True,
        now_ts=BASE_TS,
    )
    assert len(pause_acts) == 1 and pause_acts[0].planet_id == 102 and pause_acts[0].target_level == 0

    # 3. With toggles_24h >= 2 and last non-emergency toggle 3h ago (< 8h OFF spacing), non-emergency mid-build OFF is held!
    held_acts = plan_ai_blast_furnace_throttles(
        st,
        wait_big,
        [],
        _cfg(),
        in_progress_rem_by_planet={102: 0.5 * 3600.0},
        throttle_cooldowns={102: BASE_TS - 3.0 * 3600.0},
        throttle_events={102: {"ts": BASE_TS - 3.0 * 3600.0, "target_pct": 100, "emergency": False}},
        throttle_toggles_24h={102: 2},
        enable_surplus_smelting=True,
        now_ts=BASE_TS,
    )
    assert held_acts == []

    # 4. Negative energy emergency bypasses BOTH 60m cooldown AND toggles_24h widening immediately!
    col_neg_e = replace(col_on, energy=EnergyBalance(produced=10_000, used=10_500))
    emg_e = plan_ai_blast_furnace_throttles(
        _state(hub, col_neg_e),
        [],
        [],
        _cfg(),
        throttle_cooldowns={102: BASE_TS - 300.0},
        throttle_events={102: {"ts": BASE_TS - 300.0, "target_pct": 100, "emergency": False}},
        throttle_toggles_24h={102: 3},
        enable_surplus_smelting=True,
        now_ts=BASE_TS,
    )
    assert len(emg_e) == 1 and emg_e[0].planet_id == 102 and emg_e[0].target_level == 0

    # 5. Metal-full emergency also bypasses cooldown & toggles_24h immediately!
    col_mfull = replace(col_on, resources=Resources(1_500_000, 50_000_000, 1_000_000, 1_000_000))
    emg_m = plan_ai_blast_furnace_throttles(
        _state(hub, col_mfull),
        [],
        [],
        _cfg(),
        throttle_cooldowns={102: BASE_TS - 300.0},
        throttle_events={102: {"ts": BASE_TS - 300.0, "target_pct": 100, "emergency": False}},
        throttle_toggles_24h={102: 3},
        enable_surplus_smelting=True,
        now_ts=BASE_TS,
    )
    assert len(emg_m) == 1 and emg_m[0].planet_id == 102 and emg_m[0].target_level == 0

    # 6. Tiny Pig shortfall (delay <= 15m) stays ON even with idle queue!
    wait_tiny = [_wait_step(102, "02:379:06", name="Mine", cost_pig=1_550_000, miss_pig=50_000)]
    assert (
        plan_ai_blast_furnace_throttles(
            st,
            wait_tiny,
            [],
            _cfg(),
            in_progress_rem_by_planet={102: 0.0},
            enable_surplus_smelting=True,
            now_ts=BASE_TS,
        )
        == []
    )


def test_pack_weighted_resource_budget_orders_by_weight_and_falls_back_when_none() -> None:
    avail = {"pig_iron": 0, "metal": 600_000, "kryptonite": 500_000, "spice": 400_000}
    # Metal binds -> M first (600k), then K (200k), 0 S.
    w_m = {"pig_iron": 0.0, "metal": 1.0, "kryptonite": 0.07, "spice": 0.02}
    assert pack_weighted_resource_budget(avail, 800_000, w_m) == {
        "pig_iron": 0,
        "metal": 600_000,
        "kryptonite": 200_000,
        "spice": 0,
    }
    # Kryptonite binds -> K first (500k), then M (300k), 0 S.
    w_k = {"pig_iron": 0.0, "metal": 1.0, "kryptonite": 3.0, "spice": 0.02}
    assert pack_weighted_resource_budget(avail, 800_000, w_k) == {
        "pig_iron": 0,
        "metal": 300_000,
        "kryptonite": 500_000,
        "spice": 0,
    }
    # None -> exact legacy proportional budget (600k:500k:400k of 1.5M across 800k cap = 320k, 266666, 213334).
    prop = pack_weighted_resource_budget(avail, 800_000, None)
    assert sum(prop.values()) == 800_000
    assert prop["metal"] == 320_000 and prop["kryptonite"] == 266_666 and prop["spice"] == 213_334


def test_hub_convoy_weight_ordered_loading_and_95pct_hub_spice_guard() -> None:
    """Convoys load M -> K -> S when Metal binds, skip Spice when hub Spice >= 95%, and revert cleanly when disabled."""
    # Hub Spice at 148% (38M / 25.6M) and Metal binding (28M M vs 45M K).
    hub_full_s = _planet(
        101,
        "02:380:12",
        name="Hub",
        b8=12,
        resources=Resources(2_000_000, 28_000_000, 45_000_000, 38_000_000),
        storage=Resources(50_000_000, 51_200_000, 51_200_000, 25_600_000),
    )
    # Colony 102 has 600k M, 600k K, 900k S surplus, capacity 2x s3 = 500k (485k usable).
    col_mix = _planet(
        102,
        "02:379:06",
        name="Mix",
        resources=Resources(1_000_000, 600_000, 600_000, 1_000_000),
        ships={"s3": 2},
    )
    # Colony 103 has ONLY Spice surplus (1.5M above 100k floor) -> must NOT ship while hub Spice >= 95%.
    col_spice_only = _planet(
        103,
        "02:379:07",
        name="SpiceOnly",
        resources=Resources(1_000_000, 50_000, 50_000, 1_600_000),
        ships={"s3": 10},
    )
    st = _state(hub_full_s, col_mix, col_spice_only)
    cfg = replace(_cfg(max_planets=3), colony_escape_reserve_max_per_planet=0)

    convoys = plan_hub_convoys(st, cfg, now_ts=BASE_TS)
    assert len(convoys) == 1
    hc = convoys[0]
    assert hc.planet_id == 102
    # 100% of usable capacity (485,000) goes to Metal first; 0 Kryptonite, 0 Spice!
    assert hc.cost == Resources(pig_iron=0, metal=485_000, kryptonite=0, spice=0)
    # summarize_hub_convoy agrees: col_spice_only is NOT counted as waiting, only col_mix still has >= 400k K left.
    summ = summarize_hub_convoy(st, cfg, actions=convoys, now_ts=BASE_TS)
    assert summ["waiting_colonies"] == 1

    # Exact 95% boundary still blocks Spice; 94% allows Spice again.
    hub_95 = replace(
        hub_full_s,
        resources=Resources(2_000_000, 28_000_000, 45_000_000, 9_500_000),
        storage=Resources(50_000_000, 51_200_000, 51_200_000, 10_000_000),
    )
    cfg_2 = replace(_cfg(max_planets=2), colony_escape_reserve_max_per_planet=0)
    assert len(plan_hub_convoys(_state(hub_95, col_spice_only), cfg_2, now_ts=BASE_TS)) == 0
    assert (
        summarize_hub_convoy(_state(hub_95, col_spice_only), cfg_2, actions=(), now_ts=BASE_TS)["waiting_colonies"] == 0
    )

    hub_94 = replace(hub_95, resources=Resources(2_000_000, 28_000_000, 45_000_000, 9_400_000))
    convoys_94 = plan_hub_convoys(_state(hub_94, col_spice_only), cfg_2, now_ts=BASE_TS)
    assert len(convoys_94) == 1 and convoys_94[0].cost.spice == 1_500_000

    # starbase_value_enabled=False restores legacy proportional split & ships Spice even at 148% hub Spice!
    convoys_legacy = plan_hub_convoys(st, replace(cfg, starbase_value_enabled=False), now_ts=BASE_TS)
    by_pid_leg = {a.planet_id: a for a in convoys_legacy}
    assert set(by_pid_leg.keys()) == {102, 103}
    assert (
        by_pid_leg[102].cost.metal < 485_000 and by_pid_leg[102].cost.kryptonite > 0 and by_pid_leg[102].cost.spice > 0
    )
    assert by_pid_leg[103].cost.spice == 1_500_000


def test_stage1_furnace_and_convoy_clock_invariance_365d() -> None:
    """Furnace throttles and hub convoys produce identical actions across ±365d clock shifts."""
    hub = _planet(
        101,
        "02:380:12",
        name="Hub",
        b8=12,
        b2_pct=100,
        resources=Resources(10_000_000, 28_000_000, 45_000_000, 38_000_000),
        storage=Resources(50_000_000, 51_200_000, 51_200_000, 25_600_000),
    )
    col = _planet(
        102,
        "02:379:06",
        name="Col",
        b1=28,
        b2=27,
        b2_pct=0,
        resources=Resources(5_000_000, 800_000, 600_000, 900_000),
        ships={"s3": 2},
    )
    cfg = replace(_cfg(max_planets=2), colony_escape_reserve_max_per_planet=0)
    base_th = plan_ai_blast_furnace_throttles(
        _state(hub, col, ts=BASE_TS), [], [], cfg, enable_surplus_smelting=True, now_ts=BASE_TS
    )
    base_hc = plan_hub_convoys(_state(hub, col, ts=BASE_TS), cfg, now_ts=BASE_TS)
    for delta in (-YEAR_S, YEAR_S):
        st_s = _state(hub, col, ts=BASE_TS + delta)
        th_s = plan_ai_blast_furnace_throttles(st_s, [], [], cfg, enable_surplus_smelting=True, now_ts=BASE_TS + delta)
        hc_s = plan_hub_convoys(st_s, cfg, now_ts=BASE_TS + delta)
        assert [(a.planet_id, a.target_level, a.reason) for a in th_s] == [
            (a.planet_id, a.target_level, a.reason) for a in base_th
        ]
        assert [(a.planet_id, a.cost, a.reason) for a in hc_s] == [(a.planet_id, a.cost, a.reason) for a in base_hc]
