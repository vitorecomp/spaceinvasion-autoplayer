"""Unit tests for colony bulk Pig iron lookahead keep (`merchant_pig_keep_hours`, merchant-9)."""

from __future__ import annotations

from pathlib import Path
import time

import pytest

from backend.combat._points_helpers import estimate_planet_hourly_economy
from backend.core.catalog import building_cost
from backend.core.config import StrategyConfig
from backend.core.merchant_status import (
    MERCHANT_DURATION_SECONDS,
    MERCHANT_SWEEP_BEFORE_END_SECONDS,
    normalize_merchant_status,
)
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, QueueJob, Resources
from backend.parsing.trade import DEFAULT_TRADE_RATES
from backend.planner.merchant import plan_merchant_actions
from backend.runtime.bridge import GameApiBridge

BASE_TS = 1_795_500_000.0
# b1=26, b2=25, r1=13 yields 12,481.72 net Pig iron/h at 1x -> exact 250,000.0 Pig iron/h (6,000,000 in 24h) at this speedup.
EXACT_6M_24H_SPEEDUP = 250_000.0 / 12_481.72


def _colony(
    *,
    pig_iron: int = 16_000_000,
    metal: int = 100_000,
    kryptonite: int = 100_000,
    spice: int = 500_000,
    b1: int = 26,
    b2: int = 25,
    economy_rates: dict[str, int] | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=201,
        name="Colony-04",
        coords="02:381:04",
        planet_type="normal",
        temperature=20,
        fields_used=120,
        fields_max=300,
        resources=Resources(pig_iron=pig_iron, metal=metal, kryptonite=kryptonite, spice=spice),
        storage=Resources(pig_iron=100_000_000, metal=100_000_000, kryptonite=100_000_000, spice=100_000_000),
        energy=EnergyBalance(produced=50_000, used=10_000),
        buildings={"b1": b1, "b2": b2, "b3": 20, "b4": 18, "b5": 24, "b9": 8},
        economy_rates=dict(economy_rates or {"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100}),
    )


def _state(
    colony: PlanetState,
    *,
    speedup: float = EXACT_6M_24H_SPEEDUP,
    active_queues: tuple[QueueJob, ...] = (),
) -> GameState:
    return GameState(
        universe_id=1,
        user_id=1,
        nickname="tester",
        timestamp=BASE_TS,
        speedup_factor=speedup,
        active_planet_id=colony.planet_id,
        planets=(colony,),
        researches={"r1": 13},
        active_queues=active_queues,
    )


def _active_merchant(*, started_ts: float = BASE_TS - 3600.0) -> dict[str, object]:
    return normalize_merchant_status(
        {
            "active": True,
            "navi_has_merchant": True,
            "first_seen_ts": started_ts,
            "last_seen_ts": started_ts,
            "started_ts": started_ts,
            "assistant_pack_claim_ts": started_ts,
            "rates": dict(DEFAULT_TRADE_RATES),
        },
        now_ts=BASE_TS,
        assistant_pack_claim_ts=started_ts,
    )


def _current_step(pig_cost: int = 1_000_000) -> PlannedAction:
    return PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=201,
        planet_coords="02:381:04",
        target_id=5,
        target_name="Fusion plant",
        target_level=25,
        cost=Resources(pig_iron=pig_cost, metal=0, kryptonite=0, spice=0),
        missing=Resources(),
        reason="Fusion plant 25",
        executable_now=False,
    )


def _ai_plan_steps(*, include_current: bool = False, created_ts: float | None = None) -> dict[str, object]:
    steps: list[dict[str, object]] = []
    if include_current:
        steps.append(
            {
                "seq": 1,
                "kind": "BUILD",
                "planet_id": 201,
                "planet_coords": "02:381:04",
                "entity_key": "b5",
                "entity_name": "Fusion plant",
                "target_level": 25,
                "start_sec": 0.0,
                "cost": {"pig_iron": 1_000_000, "metal": 0, "kryptonite": 0, "spice": 0},
            }
        )
    steps.extend(
        [
            {
                "seq": 2,
                "kind": "BUILD",
                "planet_id": 201,
                "planet_coords": "02:381:04",
                "entity_key": "b1",
                "entity_name": "Pig iron mine",
                "target_level": 27,
                "start_sec": 4.0 * 3600.0,
                "cost": {"pig_iron": 3_000_000, "metal": 0, "kryptonite": 0, "spice": 0},
            },
            {
                "seq": 3,
                "kind": "BUILD",
                "planet_id": 201,
                "planet_coords": "02:381:04",
                "entity_key": "b3",
                "entity_name": "Kryptonite mine",
                "target_level": 21,
                "start_sec": 12.0 * 3600.0,
                "cost": {"pig_iron": 4_000_000, "metal": 0, "kryptonite": 0, "spice": 0},
            },
            {
                "seq": 4,
                "kind": "BUILD",
                "planet_id": 201,
                "planet_coords": "02:381:04",
                "entity_key": "b5",
                "entity_name": "Fusion plant",
                "target_level": 26,
                "start_sec": 20.0 * 3600.0,
                "cost": {"pig_iron": 5_000_000, "metal": 0, "kryptonite": 0, "spice": 0},
            },
            # Beyond the 24h window -> MUST be ignored!
            {
                "seq": 5,
                "kind": "BUILD",
                "planet_id": 201,
                "planet_coords": "02:381:04",
                "entity_key": "b4",
                "entity_name": "Spice mine",
                "target_level": 19,
                "start_sec": 30.0 * 3600.0,
                "cost": {"pig_iron": 9_000_000, "metal": 0, "kryptonite": 0, "spice": 0},
            },
        ]
    )
    out: dict[str, object] = {"steps": steps}
    if created_ts is not None:
        out["created_ts"] = created_ts
    return out


def test_ai_mode_keeps_24h_net_pig_iron_and_ignores_steps_beyond_window() -> None:
    # Exact #402 numbers: 16M Pig iron, current step 1M, three planned steps 3M+4M+5M=12M inside 24h,
    # 9M step at 30h ignored, net Pig income 6M in 24h (net of b2 smelting) -> keeps 1M + (12M - 6M) = 7M + 500k floor,
    # sells 8.5M; reason text names kept amount.
    col = _colony(pig_iron=16_000_000)
    st = _state(col)
    econ = estimate_planet_hourly_economy(st, col)
    assert round(float(econ["pig_iron_per_hr"]) * 24.0) == 6_000_000

    cfg = StrategyConfig(
        merchant_auto=True,
        merchant_recipe_balance=False,
        merchant_pig_floor=500_000,
        merchant_min_trade=1_000_000,
        merchant_pig_keep_hours=24.0,
    )
    assert StrategyConfig().merchant_pig_keep_hours == 24.0

    for include_current in (False, True):
        acts = plan_merchant_actions(
            st,
            cfg,
            existing_plan=[_current_step(1_000_000)],
            merchant_status=_active_merchant(),
            ai_plan_result=_ai_plan_steps(include_current=include_current),
            now_ts=BASE_TS,
        )
        assert acts
        sold = sum(int(a.target_level or 0) for a in acts)
        assert sold == 16_000_000 - (7_000_000 + 500_000) == 8_500_000
        assert all("kept 7,500,000 Pig iron" in a.reason for a in acts)
        assert all("7,000,000 planned + 500,000 floor" in a.reason for a in acts)


def test_setting_zero_restores_legacy_current_step_plus_floor_only() -> None:
    col = _colony(pig_iron=16_000_000)
    st = _state(col)
    cfg_zero = StrategyConfig(
        merchant_auto=True,
        merchant_recipe_balance=False,
        merchant_pig_floor=500_000,
        merchant_min_trade=1_000_000,
        merchant_pig_keep_hours=0.0,
    )
    acts = plan_merchant_actions(
        st,
        cfg_zero,
        existing_plan=[_current_step(1_000_000)],
        merchant_status=_active_merchant(),
        ai_plan_result=_ai_plan_steps(include_current=True),
        now_ts=BASE_TS,
    )
    sold = sum(int(a.target_level or 0) for a in acts)
    assert sold == 16_000_000 - (1_000_000 + 500_000) == 14_500_000
    assert all("kept 1,500,000 Pig iron" in a.reason for a in acts)


def test_final_sweep_keeps_same_pig_iron_reserve() -> None:
    col = _colony(pig_iron=16_000_000)
    st = _state(col)
    started = BASE_TS - (MERCHANT_DURATION_SECONDS - MERCHANT_SWEEP_BEFORE_END_SECONDS + 600.0)
    ms = _active_merchant(started_ts=started)
    cfg = StrategyConfig(
        merchant_auto=True,
        merchant_recipe_balance=False,
        merchant_pig_floor=500_000,
        merchant_min_trade=3_000_000,
        merchant_pig_keep_hours=24.0,
    )
    acts = plan_merchant_actions(
        st,
        cfg,
        existing_plan=[_current_step(1_000_000)],
        merchant_status=ms,
        ai_plan_result=_ai_plan_steps(include_current=True),
        now_ts=BASE_TS,
    )
    assert acts
    assert all(a.priority == "P1" for a in acts)
    assert all("final sweep" in a.reason for a in acts)
    assert all("kept 7,500,000 Pig iron" in a.reason for a in acts)
    assert sum(int(a.target_level or 0) for a in acts) == 8_500_000


def test_completed_in_flight_and_plan_elapsed_time_are_handled_accurately() -> None:
    # Step seq=2 (b1 L27, 3M) is already under construction in active_queues -> must NOT be reserved again.
    # Plan was created 7h ago, so seq=5 at start_sec=30h has rel_start=23h <= 24h -> IS now inside 24h!
    # Upcoming inside 24h = seq=3 (4M) + seq=4 (5M) + seq=5 (9M) = 18M; net 24h Pig = 6M -> keep 1M + (18M-6M) = 13M + 500k = 13.5M.
    q_b1 = QueueJob(
        category="building",
        name="Pig iron mine (Level 27)",
        detail="02:381:04",
        origin_coords="02:381:04",
        remaining_seconds=1800.0,
        finish_ts=BASE_TS + 1800.0,
    )
    col = _colony(pig_iron=16_000_000)
    st = _state(col, active_queues=(q_b1,))
    cfg = StrategyConfig(
        merchant_auto=True,
        merchant_recipe_balance=False,
        merchant_pig_floor=500_000,
        merchant_min_trade=1_000_000,
        merchant_pig_keep_hours=24.0,
    )
    acts = plan_merchant_actions(
        st,
        cfg,
        existing_plan=[_current_step(1_000_000)],
        merchant_status=_active_merchant(),
        ai_plan_result=_ai_plan_steps(include_current=True, created_ts=BASE_TS - 7.0 * 3600.0),
        now_ts=BASE_TS,
    )
    sold = sum(int(a.target_level or 0) for a in acts)
    assert sold == 16_000_000 - (13_000_000 + 500_000) == 2_500_000
    assert all("kept 13,500,000 Pig iron" in a.reason for a in acts)


def test_heuristic_mode_uses_next_two_listed_steps_and_negative_net_pig_clamps_to_zero() -> None:
    col = _colony(pig_iron=16_000_000)
    st = _state(col)
    p2_steps = [
        PlannedAction(
            priority="P2",
            kind="BUILD",
            planet_id=201,
            planet_coords="02:381:04",
            target_id=1,
            target_name="Pig iron mine",
            target_level=27,
            cost=Resources(pig_iron=3_000_000),
            reason="Mine 1",
            executable_now=True,
        ),
        PlannedAction(
            priority="P2",
            kind="WAIT_RESOURCES",
            planet_id=201,
            planet_coords="02:381:04",
            target_id=3,
            target_name="Kryptonite mine",
            target_level=21,
            cost=Resources(pig_iron=4_000_000),
            reason="Mine 2",
            executable_now=False,
        ),
        # Third listed step -> ignored in heuristic mode (next TWO listed steps only!)
        PlannedAction(
            priority="P2",
            kind="WAIT_RESOURCES",
            planet_id=201,
            planet_coords="02:381:04",
            target_id=4,
            target_name="Spice mine",
            target_level=19,
            cost=Resources(pig_iron=5_000_000),
            reason="Mine 3",
            executable_now=False,
        ),
    ]
    cfg = StrategyConfig(
        merchant_auto=True,
        merchant_recipe_balance=False,
        merchant_pig_floor=500_000,
        merchant_min_trade=1_000_000,
        merchant_pig_keep_hours=24.0,
    )
    # Next 2 listed = 3M + 4M = 7M; net 24h Pig = 6M -> keeps 1M + (7M - 6M) = 2M + 500k floor = 2.5M, sells 13.5M.
    acts = plan_merchant_actions(
        st,
        cfg,
        existing_plan=[_current_step(1_000_000), *p2_steps],
        merchant_status=_active_merchant(),
        ai_plan_result=None,
        now_ts=BASE_TS,
    )
    assert sum(int(a.target_level or 0) for a in acts) == 16_000_000 - 2_500_000 == 13_500_000
    assert all("kept 2,500,000 Pig iron" in a.reason for a in acts)

    # Negative net Pig iron (Blast furnace burning faster than Pig iron mine): net income clamped at 0 -> keeps full 1M + 7M + 500k = 8.5M.
    col_neg = _colony(pig_iron=16_000_000, b1=18, b2=28)
    st_neg = _state(col_neg)
    assert float(estimate_planet_hourly_economy(st_neg, col_neg)["pig_iron_per_hr"]) < 0.0
    acts_neg = plan_merchant_actions(
        st_neg,
        cfg,
        existing_plan=[_current_step(1_000_000), *p2_steps],
        merchant_status=_active_merchant(),
        ai_plan_result=None,
        now_ts=BASE_TS,
    )
    assert sum(int(a.target_level or 0) for a in acts_neg) == 16_000_000 - 8_500_000 == 7_500_000


def test_hybrid_ai_plan_assembly_passes_active_ai_steps_to_merchant_bulk(
    tmp_path: Path,
    pg_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(time, "time", lambda: BASE_TS)
    col = _colony(pig_iron=16_000_000, kryptonite=1_000_000)
    st = _state(col)
    cfg = StrategyConfig(
        planner_mode="ai_planner",
        merchant_auto=True,
        merchant_recipe_balance=False,
        merchant_pig_floor=500_000,
        merchant_min_trade=1_000_000,
        merchant_pig_keep_hours=24.0,
        allow_raids=False,
        allow_galaxy_scan=False,
        allow_transport=False,
        allow_shipyard=False,
        allow_research=False,
        auto_throttle_blast_furnace=False,
        space_pass_auto_claim=False,
    )
    bridge = GameApiBridge(db_url=pg_dsn, log_dir=tmp_path)
    try:
        assert bridge.ctx.db is not None
        from backend.runtime.bridge.merchant_status import record_merchant_navi_observation

        record_merchant_navi_observation(bridge.ctx, navi_has_merchant=True, now_ts=BASE_TS)
        ai_res = _ai_plan_steps(include_current=True)
        actions = bridge.plan_assembly.plan_hybrid_ai_actions_locked(st, ai_res, cfg)
        merch = [a for a in actions if a.kind == "MERCHANT_TRADE"]
        assert merch
        # Live hybrid reconcile uses real catalog cost for seq=1 (b5 L25 = 1,579,563 Pig iron) as P1,
        # deduplicates seq=1 from ai_res["steps"], counts seq=2..4 (3M+4M+5M=12M) inside 24h,
        # subtracts 6M net 24h Pig iron -> keeps p01 + 6,000,000 + 500,000 floor.
        p01_pig = int(building_cost(5, 25)["pig_iron"])
        expected_kept = p01_pig + 6_000_000 + 500_000
        assert sum(int(a.target_level or 0) for a in merch) == 16_000_000 - expected_kept
        assert all(f"kept {expected_kept:,} Pig iron" in a.reason for a in merch)
    finally:
        bridge.close()
