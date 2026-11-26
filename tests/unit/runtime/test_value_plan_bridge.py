"""Real PostgreSQL 16 end-to-end bridge tests for `value-plan` (slow 7-day hub prices, furnace duty, dashboard)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest

from backend.core.config import StrategyConfig, save_strategy_config
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.core.starbase_hub_truth import HUB_TRUTH_META_KEY
from backend.core.starbase_value_plan import VALUE_PLAN_META_KEY, VALUE_PLAN_STATE_META_KEY
from backend.planner.ai._value_plan_prices import VALUE_PLAN_CONTEXT_PARAM_KEY, resolve_runner_starbase_prices
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._value_plan import (
    build_value_plan_context_for_ai,
    get_value_plan_dashboard_payload,
    note_value_plan_result,
)

BASE_TS = 1_795_600_800.0
YEAR_S = 365.0 * 86_400.0
HOUR_S = 3600.0


def _cfg() -> StrategyConfig:
    return StrategyConfig(
        max_planets=2,
        starbase_program_enabled=True,
        starbase_value_enabled=True,
        merchant_mode=False,
        planner_valuation="starbase",
        auto_throttle_blast_furnace=True,
        allow_multi_planet=True,
    )


def _make_bridge(tmp_path: Path) -> GameApiBridge:
    cfg_path = tmp_path / "config.json"
    save_strategy_config(_cfg(), cfg_path)
    return GameApiBridge(
        debug_port=0,
        config_path=cfg_path,
        env_file=tmp_path / ".env",
        log_dir=tmp_path / "logs",
        db_path=tmp_path / "value_plan.db",
    )


def _state(ts: float, *, hub_res: Resources, hub_b2_pct: int, col_b2_pct: int, unlocked: bool = True) -> GameState:
    hub = PlanetState(
        planet_id=12476,
        name="Hub",
        coords="02:380:12",
        planet_type="normal",
        temperature=25,
        fields_used=160,
        fields_max=300,
        energy=EnergyBalance(produced=25_000, used=15_000),
        buildings={"b1": 28, "b2": 26, "b3": 24, "b4": 22, "b5": 27, "b7": 10, "b8": 12, "b9": 13, "b10": 10},
        economy_rates={"resource1": 100, "resource2": hub_b2_pct, "resource3": 100, "resource4": 100},
        resources=hub_res,
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 80_000_000),
    )
    col = PlanetState(
        planet_id=12470,
        name="Colony",
        coords="02:380:06",
        planet_type="normal",
        temperature=25,
        fields_used=120,
        fields_max=300,
        energy=EnergyBalance(produced=20_000, used=15_000),
        buildings={"b1": 26, "b2": 26, "b3": 20, "b4": 18, "b5": 22, "b7": 6, "b8": 5, "b9": 8, "b10": 8},
        economy_rates={"resource1": 100, "resource2": col_b2_pct, "resource3": 100, "resource4": 100},
        resources=Resources(4_000_000, 500_000, 3_000_000, 1_500_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
    )
    return GameState(
        universe_id=31,
        user_id=103603,
        nickname="Cmdr",
        timestamp=ts,
        speedup_factor=20.0,
        active_planet_id=12476,
        planets=(hub, col),
        researches={"r1": 14, "r2": 10, "r15": 2 if unlocked else 0, "r8": 12},
    )


def _seed_pg(bridge: GameApiBridge, t0: float, *, hours: int = 16) -> GameState:
    db = bridge.ctx.db
    assert db is not None
    sb_cost = {"pig_iron": 0, "metal": 3_000_000, "kryptonite": 2_000_000, "spice": 500_000}
    order_hours = [h for h in range(1, hours, 2)]
    for h in order_hours:
        db.record_action(
            source="commander",
            command="build_ship",
            action=PlannedAction(
                priority="P2",
                kind="BUILD_SHIP",
                planet_id=12476,
                planet_coords="02:380:12",
                target_id=16,
                target_name="Imperial starbase",
                target_level=1,
                reason="[Starbase Sink] Ordered 1x Imperial starbase",
            ),
            executed=True,
            dry_run=False,
            message="Ordered 1x Imperial starbase",
            details={"quantity": 1, "cost": dict(sb_cost)},
            ts=t0 + h * HOUR_S + 600.0,
        )
    last_st: GameState | None = None
    for idx in range(hours * 2 + 1):
        ts = t0 + idx * (HOUR_S / 2.0)
        el_h = (ts - t0) / HOUR_S
        done = sum(1 for h in order_hours if t0 + h * HOUR_S + 600.0 <= ts)
        m = int(round(8_000_000 + 5_000_000 * el_h - done * 3_000_000))
        k = int(round(5_000_000 + 2_200_000 * el_h - done * 2_000_000))
        s = int(round(45_000_000 + 2_500_000 * el_h - done * 500_000))
        # Hub b2 OFF (0%), Colony b2 ON (100%), equal b2=26 cap -> realized duty = 50%.
        st = _state(ts, hub_res=Resources(200_000, max(0, m), max(0, k), max(0, s)), hub_b2_pct=0, col_b2_pct=100)
        db.record_state_snapshot(st, planet_min_interval_seconds=0.0, rank_min_interval_seconds=0.0)
        last_st = st
    assert last_st is not None
    db.record_full_state_snapshot(last_st, min_interval_seconds=0.0)
    return last_st


@pytest.mark.parametrize("offset_s", [0.0, -YEAR_S, YEAR_S])
def test_value_plan_bridge_pg_end_to_end_cold_start_furnace_duty_restart_and_dashboard(
    tmp_path: Path, offset_s: float
) -> None:
    """Real PG 16 test: cold start, 7d slow target, 50% realized furnace duty, restart-safe EMA, dashboard."""
    t0 = BASE_TS + offset_s
    bridge = _make_bridge(tmp_path)
    try:
        # 1. Cold start (< 12 active hours): context & dashboard payload are None.
        cold_st = _state(t0, hub_res=Resources(200_000, 8_000_000, 5_000_000, 45_000_000), hub_b2_pct=0, col_b2_pct=100)
        assert build_value_plan_context_for_ai(bridge.ctx, cold_st) is None
        assert get_value_plan_dashboard_payload(bridge.ctx, cold_st) is None

        # Seed 16h of K-short hub ledger + 50% realized b2 duty.
        live_st = _seed_pg(bridge, t0, hours=16)
        pre_unlock = replace(
            live_st, planets=(live_st.planets[0],), researches={"r1": 14, "r2": 10, "r15": 0, "r8": 12}
        )
        assert build_value_plan_context_for_ai(bridge.ctx, pre_unlock) is None

        # 2. First value-plan evaluation resolves K-scarce slow price + ~50% realized furnace duty.
        vp_ctx = build_value_plan_context_for_ai(bridge.ctx, live_st)
        assert vp_ctx is not None
        assert vp_ctx["binding"] == "kryptonite"
        assert vp_ctx["active_hours"] == 16
        assert float(cast(float, vp_ctx["realized_furnace_duty"])) == pytest.approx(0.5, abs=0.03)

        problem: dict[str, object] = {
            "speedup_factor": 20.0,
            "live_snapshot_ts": live_st.timestamp,
            "research_levels": dict(live_st.researches),
            "pig_build_value_enabled": True,
            "planets": [
                {
                    "planet_id": p.planet_id,
                    "founded": True,
                    "temperature_c": p.temperature,
                    "solar_cells": 0,
                    "fields_max": p.fields_max,
                    "levels": dict(p.buildings),
                    "resources": [p.resources.pig_iron, p.resources.metal, p.resources.kryptonite, p.resources.spice],
                }
                for p in live_st.planets
            ],
            "steps": [],
        }
        w1, meta1 = resolve_runner_starbase_prices(
            problem,
            attack_telemetry=None,
            params={VALUE_PLAN_CONTEXT_PARAM_KEY: vp_ctx},
            payback_window_hours=336.0,
            has_end_date=False,
        )
        assert meta1["source"] == "value_plan" and w1[2] == pytest.approx(1.0) and w1[1] < 0.75
        assert float(cast(float, problem["baseline_furnace_duty"])) == pytest.approx(0.5, abs=0.03)

        # Persist result -> dashboard now exposes BOTH fast hub_truth AND slow value_plan side by side (#844(2)).
        note_value_plan_result(bridge.ctx, {"summary": {VALUE_PLAN_META_KEY: meta1[VALUE_PLAN_META_KEY]}})
        bridge.ctx.last_state = live_st
        bridge.publish_snapshot()
        dash = bridge.get_dashboard(refresh=False)
        dash_rs = cast(Mapping[str, object], cast(Mapping[str, object], dash["state"])["raid_stats"])
        assert HUB_TRUTH_META_KEY in dash_rs and VALUE_PLAN_META_KEY in dash_rs
        vp_dash = cast(Mapping[str, object], dash_rs[VALUE_PLAN_META_KEY])
        assert vp_dash["binding"] == "kryptonite"
        assert "raw_target" in vp_dash and "smoothing" in vp_dash and "last_update_ts" in vp_dash
        assert float(cast(float, vp_dash["realized_furnace_duty"])) == pytest.approx(0.5, abs=0.03)
    finally:
        bridge.close()

    # 3. Restart safety: brand-new bridge loads persisted smoothing state from PG meta["value_plan_state"].
    bridge2 = _make_bridge(tmp_path)
    try:
        assert bridge2.ctx.db is not None
        persisted = bridge2.ctx.db.load_meta_json(VALUE_PLAN_STATE_META_KEY)
        assert isinstance(persisted, Mapping)
        later_st = replace(live_st, timestamp=live_st.timestamp + 4.0 * HOUR_S)
        vp_ctx2 = build_value_plan_context_for_ai(bridge2.ctx, later_st)
        assert vp_ctx2 is not None and isinstance(vp_ctx2["prev_smooth_state"], Mapping)
        w2, meta2 = resolve_runner_starbase_prices(
            dict(problem, live_snapshot_ts=later_st.timestamp),
            attack_telemetry=None,
            params={VALUE_PLAN_CONTEXT_PARAM_KEY: vp_ctx2},
            payback_window_hours=336.0,
            has_end_date=False,
        )
        vp2 = cast(Mapping[str, object], meta2[VALUE_PLAN_META_KEY])
        sm2 = cast(Mapping[str, object], vp2["smoothing"])
        assert float(cast(float, sm2["alpha"])) == pytest.approx(1.0 - 2.0 ** (-4.0 / 72.0), rel=1e-3)
        assert abs(w2[1] - w1[1]) < 0.03 and abs(w2[0] - w1[0]) < 0.03
    finally:
        bridge2.close()


def test_value_plan_subprocess_persists_state_and_strips_transient_params(tmp_path: Path, pg_dsn: str) -> None:
    """Spawned `planner-proc` AI job receives `value_plan_context`, strips it from DB params, and persists state."""
    t0 = BASE_TS
    cfg_path = tmp_path / "config.json"
    save_strategy_config(_cfg(), cfg_path)
    bridge = GameApiBridge(
        debug_port=0,
        config_path=cfg_path,
        env_file=tmp_path / ".env",
        log_dir=tmp_path / "logs",
        db_url=pg_dsn,
    )
    try:
        live_st = _seed_pg(bridge, t0, hours=16)
        bridge.ctx.last_state = live_st
        co_target: dict[str, object] = {
            "planets": [
                {
                    "planet_id": p.planet_id,
                    "coords": p.coords,
                    "name": p.name,
                    "is_placeholder": False,
                    "buildings": [
                        {"key": k, "target_level": v + (1 if k == "b3" else 0)} for k, v in p.buildings.items()
                    ],
                }
                for p in live_st.planets
            ],
            "researches": [{"key": k, "target_level": v} for k, v in live_st.researches.items()],
        }
        resp = bridge.handle_command(
            {
                "command": "ai_planner_run",
                "sync": False,
                "refresh": False,
                "override_config_result": co_target,
                "params": {"ga_population_size": 4, "ga_generations": 1, "payback_window_days": 7},
            }
        )
        assert resp["ok"] is True
        while True:
            with bridge.ctx.planner_jobs_lock:
                threads = [t for t in bridge.ctx.planner_threads.values() if t.is_alive()]
            if not threads:
                break
            threads[0].join(timeout=60.0)
            assert not threads[0].is_alive(), "Timed out waiting for AI-Planner subprocess"
        assert bridge.ctx.db is not None
        active_ai = bridge.ctx.db.get_active_ai_planner()
        assert isinstance(active_ai, Mapping)
        saved_params = cast(Mapping[str, object], active_ai.get("params") or {})
        assert VALUE_PLAN_CONTEXT_PARAM_KEY not in saved_params
        persisted = bridge.ctx.db.load_meta_json(VALUE_PLAN_STATE_META_KEY)
        assert isinstance(persisted, Mapping)
        assert persisted.get("binding") == "kryptonite"
        assert float(cast(float, persisted["realized_furnace_duty"])) == pytest.approx(0.5, abs=0.03)
        dash = bridge.get_dashboard(refresh=False)
        dash_rs = cast(Mapping[str, object], cast(Mapping[str, object], dash["state"])["raid_stats"])
        assert VALUE_PLAN_META_KEY in dash_rs
    finally:
        bridge.close()
