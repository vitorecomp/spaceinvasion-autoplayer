"""Commit 2 tests: sticky AI-Planner latch, commander deferral, hybrid abandon/transport."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
import time
from unittest.mock import MagicMock

import pytest

from backend.core.config import StrategyConfig, save_strategy_config
from backend.core.model import (
    EnergyBalance,
    GameState,
    PlanetState,
    Resources,
)
from backend.planner.heuristics import plan_actions, plan_interplanet_transports
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._ledgers_universe import record_universe_status
from backend.runtime.bridge._planner_jobs_persist import persist_ai_planner_result, persist_config_optimizer_result
from backend.runtime.bridge._planner_jobs_telemetry import evaluate_ai_planner_gate
from backend.runtime.bridge._views_health import default_evaluate_ai_gate
from backend.runtime.commander._executor_plan import pick_next_ready_action
from backend.runtime.commander.executor import run_commander_tick


def _planet(
    pid: int,
    coords: str,
    *,
    fields_used: int = 40,
    fields_max: int = 320,
    buildings: dict[str, int] | None = None,
    resources: Resources | None = None,
    ships: dict[str, int] | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"P{pid}",
        coords=coords,
        planet_type="normal",
        temperature=20,
        fields_used=fields_used,
        fields_max=fields_max,
        resources=resources or Resources(50_000, 50_000, 50_000, 50_000),
        storage=Resources(500_000, 500_000, 500_000, 500_000),
        energy=EnergyBalance(1000, 400),
        buildings=(
            buildings if buildings is not None else {"b1": 10, "b2": 10, "b3": 10, "b4": 8, "b5": 10, "b8": 5, "b9": 6}
        ),
        ships=ships or {},
    )


def _empire_state(normal_count: int, *, timestamp: float = 1_795_000_000.0) -> GameState:
    planets = [_planet(1000 + i, f"02:380:{i + 1:02d}") for i in range(normal_count)]
    return GameState(
        universe_id=313,
        user_id=1,
        nickname="cmdr",
        timestamp=timestamp,
        planets=tuple(planets),
        active_planet_id=planets[0].planet_id,
    )


def _seed_active_ai_plan(bridge: GameApiBridge, *, target_pid: int = 1000, target_coords: str = "02:380:01") -> None:
    co_id = persist_config_optimizer_result(
        bridge.ctx,
        {
            "planets": [
                {
                    "planet_id": target_pid,
                    "coords": target_coords,
                    "is_placeholder": False,
                    "target_levels": {"b1": 15},
                }
            ]
        },
        params={"max_planets": 11},
        reserved_floors={},
        trigger_source="test",
        elapsed_ms=10.0,
    )
    persist_ai_planner_result(
        bridge.ctx,
        {
            "actions": [
                {
                    "kind": "BUILD",
                    "planet_id": target_pid,
                    "planet_coords": target_coords,
                    "item_key": "b1",
                    "target_id": 1,
                    "target_level": 11,
                    "priority": "P1",
                }
            ],
            "summary": {"actions_count": 1},
        },
        config_run_id=co_id,
        params={"horizon_seconds": 3600},
        trigger_source="test",
        elapsed_ms=10.0,
    )


def test_ai_planner_latch_set_at_11_and_kept_when_limit_rises_to_14(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(time, "time", lambda: 1_795_000_100.0)
    cfg_path = tmp_path / "config.json"
    db_path = tmp_path / "state" / "backend.db"
    save_strategy_config(
        StrategyConfig(max_planets=11, planet_limit_from_universe=True, planner_mode="ai_planner"),
        cfg_path,
    )
    st_11 = _empire_state(11)
    bridge = GameApiBridge(
        client_factory=lambda _p: MagicMock(),
        config_path=cfg_path,
        db_path=db_path,
        log_dir=None,
    )
    try:
        # Unlatched & < limit -> exact legacy fallback wording
        gate_locked = evaluate_ai_planner_gate(bridge.ctx, _empire_state(10))
        assert gate_locked["effective_planner_mode"] == "priority"
        assert gate_locked["live_ai_unlocked"] is False
        assert gate_locked["ai_planner_latched"] is False
        assert gate_locked["fallback_reason"] == "Colonies 10/11 — live AI-Planner unlocks at 11/11"

        # Reach 11/11 with an active AI plan -> latch sets to True and unlocks ai_planner
        _seed_active_ai_plan(bridge)
        gate_unlocked = evaluate_ai_planner_gate(bridge.ctx, st_11)
        assert gate_unlocked["ai_planner_latched"] is True
        assert gate_unlocked["live_ai_unlocked"] is True
        assert gate_unlocked["effective_planner_mode"] == "ai_planner"

        # Now universe page reports 14 planets while still owning 11 -> stays unlocked & ai_planner!
        record_universe_status(bridge.ctx, planet_limit=14, shop_extra=3, ts=1_795_000_100.0)
        gate_after = evaluate_ai_planner_gate(bridge.ctx, st_11)
        assert gate_after["max_planets"] == 14
        assert gate_after["ai_planner_latched"] is True
        assert gate_after["live_ai_unlocked"] is True
        assert gate_after["effective_planner_mode"] == "ai_planner"
        assert default_evaluate_ai_gate(bridge.ctx, st_11, bridge.ctx.strategy_config)["live_ai_unlocked"] is True
    finally:
        bridge.close()

    # Re-open bridge: persisted latch stays True across restarts
    bridge2 = GameApiBridge(
        client_factory=lambda _p: MagicMock(),
        config_path=cfg_path,
        db_path=db_path,
        log_dir=None,
    )
    try:
        gate_restarted = evaluate_ai_planner_gate(bridge2.ctx, st_11)
        assert bridge2.ctx.ai_planner_latched is True
        assert gate_restarted["live_ai_unlocked"] is True
        assert gate_restarted["effective_planner_mode"] == "ai_planner"
    finally:
        bridge2.close()


def test_ai_planner_latch_initial_value_when_absent_on_first_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(time, "time", lambda: 1_795_000_000.0)
    # Case A: active AI plan + owned >= setting max_planets (11) -> initial latch True even if universe says 14
    cfg_a = tmp_path / "cfg_a.json"
    save_strategy_config(
        StrategyConfig(max_planets=11, planet_limit_from_universe=True, planner_mode="ai_planner"),
        cfg_a,
    )
    b_a = GameApiBridge(
        client_factory=lambda _p: MagicMock(),
        config_path=cfg_a,
        db_path=tmp_path / "a.db",
        log_dir=None,
    )
    try:
        _seed_active_ai_plan(b_a)
        record_universe_status(b_a.ctx, planet_limit=14, shop_extra=3, ts=1_795_000_000.0)
        assert b_a.ctx.ai_planner_latched is None
        gate_a = evaluate_ai_planner_gate(b_a.ctx, _empire_state(11))
        assert gate_a["ai_planner_latched"] is True
        assert gate_a["live_ai_unlocked"] is True
        assert gate_a["effective_planner_mode"] == "ai_planner"
    finally:
        b_a.close()

    # Case B: active AI plan exists, owned = 10 < setting 11 -> initial latch False
    cfg_b = tmp_path / "cfg_b.json"
    save_strategy_config(
        StrategyConfig(max_planets=11, planet_limit_from_universe=True, planner_mode="ai_planner"),
        cfg_b,
    )
    b_b = GameApiBridge(
        client_factory=lambda _p: MagicMock(),
        config_path=cfg_b,
        db_path=tmp_path / "b.db",
        log_dir=None,
    )
    try:
        _seed_active_ai_plan(b_b)
        gate_b = evaluate_ai_planner_gate(b_b.ctx, _empire_state(10))
        assert gate_b["ai_planner_latched"] is False
        assert gate_b["live_ai_unlocked"] is False
        assert gate_b["effective_planner_mode"] == "priority"
    finally:
        b_b.close()


def test_commander_asks_api_without_counting_and_respects_effective_planner_mode() -> None:
    st_one_planet = _empire_state(1)

    class _FakeCommanderApi:
        def __init__(self, plan_response: dict[str, object]) -> None:
            self.plan_response = plan_response
            self.commands: list[dict[str, object]] = []

        def get_state(self, *, include_buildings: bool = True) -> GameState:
            _ = include_buildings
            return st_one_planet

        def list_manual_queue(self) -> list[dict[str, object]]:
            return []

        def send_command(self, payload: Mapping[str, object]) -> dict[str, object]:
            self.commands.append(dict(payload))
            if payload.get("command") == "plan":
                return dict(self.plan_response)
            return {"ok": True, "executed": False, "dry_run": True, "command": payload.get("command"), "message": "dry"}

    # Even with 1 planet and max_planets=11, commander asks API plan; accepts AI when effective_planner_mode=='ai_planner'
    api_ai = _FakeCommanderApi(
        {
            "ok": True,
            "effective_planner_mode": "ai_planner",
            "actions": [
                {
                    "priority": "P1",
                    "kind": "BUILD",
                    "planet_id": 1000,
                    "planet_coords": "02:380:01",
                    "target_name": "Special AI Test Mine",
                    "reason": "remote ai step",
                    "target_id": 1,
                    "target_level": 11,
                    "executable_now": True,
                }
            ],
        }
    )
    _, actual_ai, _, _, _ = run_commander_tick(
        api_ai,
        live=False,
        max_actions=1,
        config=StrategyConfig(planner_mode="ai_planner", max_planets=11),
    )
    assert any(c.get("command") == "plan" for c in api_ai.commands)
    assert actual_ai is not None and actual_ai.target_name == "Special AI Test Mine"

    # When API responds with priority fallback, commander discards API's actions and plans locally
    api_prio = _FakeCommanderApi(
        {
            "ok": True,
            "effective_planner_mode": "priority",
            "actions": [
                {
                    "priority": "P1",
                    "kind": "BUILD",
                    "planet_id": 1000,
                    "planet_coords": "02:380:01",
                    "target_name": "Should Not Be Used",
                    "reason": "stale",
                    "target_id": 1,
                    "target_level": 99,
                    "executable_now": True,
                }
            ],
        }
    )
    _, actual_prio, _, _, _ = run_commander_tick(
        api_prio,
        live=False,
        max_actions=1,
        config=StrategyConfig(planner_mode="ai_planner", max_planets=11),
    )
    assert any(c.get("command") == "plan" for c in api_prio.commands)
    assert actual_prio is None or actual_prio.target_name != "Should Not Be Used"


def test_hybrid_plans_abandon_before_transports_and_skips_bootstrap_transport(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(time, "time", lambda: 1_795_000_000.0)
    cfg = StrategyConfig(
        planner_mode="ai_planner",
        max_planets=2,
        min_colony_fields=300,
        allow_colonize=True,
        allow_transport=True,
        allow_multi_planet=True,
    )
    hw = _planet(
        1000,
        "02:380:01",
        fields_used=120,
        fields_max=350,
        buildings={"b1": 10, "b2": 10, "b3": 10, "b4": 8, "b5": 10, "b6": 5, "b8": 5, "b9": 6},
        resources=Resources(500_000, 500_000, 500_000, 200_000),
        ships={"s1": 50, "s2": 20},
    )
    fresh_small = _planet(
        1001,
        "02:380:02",
        fields_used=0,
        fields_max=180,
        buildings={},
        resources=Resources(500, 500, 0, 0),
        ships={},
    )
    good_col = _planet(
        1002,
        "02:380:03",
        fields_used=2,
        fields_max=340,
        buildings={"b1": 1},
        resources=Resources(100, 100, 0, 0),
        ships={},
    )
    state = GameState(
        universe_id=313,
        user_id=1,
        nickname="cmdr",
        timestamp=1_795_000_000.0,
        planets=(hw, fresh_small, good_col),
        active_planet_id=1000,
    )

    # plan_interplanet_transports must NEVER send a bootstrap/resource transport to fresh_small (1001)
    transports = plan_interplanet_transports(state, cfg, [])
    assert not any(t.planet_coords and "02:380:02" in t.target_name for t in transports)
    assert any("02:380:03" in t.target_name for t in transports)

    # Same via full rule-based plan_actions
    prio_acts = plan_actions(
        state,
        config=StrategyConfig(
            planner_mode="priority", max_planets=2, min_colony_fields=300, allow_colonize=True, allow_transport=True
        ),
        now_ts=1_795_000_000.0,
    )
    assert any(a.kind == "ABANDON_COLONY" and a.planet_id == 1001 for a in prio_acts)
    assert not any(a.kind == "TRANSPORT" and "02:380:02" in a.target_name for a in prio_acts)

    # Hybrid AI-Planner mode: ABANDON_COLONY for 1001 planned AND ordered BEFORE TRANSPORT
    cfg_path = tmp_path / "hybrid.json"
    save_strategy_config(cfg, cfg_path)
    t_clock = [1_795_000_000.0 - 601.0]
    monkeypatch.setattr(time, "time", lambda: t_clock[0])
    bridge = GameApiBridge(
        client_factory=lambda _p: MagicMock(),
        config_path=cfg_path,
        db_path=tmp_path / "hybrid.db",
        log_dir=None,
    )
    t_clock[0] = 1_795_000_000.0
    try:
        _seed_active_ai_plan(bridge, target_pid=1000, target_coords="02:380:01")
        hybrid_acts, _ = bridge.plan_assembly.plan_with_summary(state)
        idx_ab = next(
            (i for i, a in enumerate(hybrid_acts) if a.kind == "ABANDON_COLONY" and a.planet_id == 1001), None
        )
        idx_tr = next((i for i, a in enumerate(hybrid_acts) if a.kind == "TRANSPORT"), None)
        assert idx_ab is not None, f"Missing ABANDON_COLONY in hybrid_acts={hybrid_acts}"
        if idx_tr is not None:
            assert idx_ab < idx_tr
        assert not any(a.kind == "TRANSPORT" and "02:380:02" in a.target_name for a in hybrid_acts)

        # Commander's AI picker also picks ABANDON_COLONY ahead of TRANSPORT
        chosen = pick_next_ready_action(hybrid_acts, set(), set(), is_ai_planner=True)
        assert chosen is not None and chosen.kind == "ABANDON_COLONY" and chosen.planet_id == 1001
    finally:
        bridge.close()
