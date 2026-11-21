"""Bridge-level tests for plan evaluation telemetry: boot and control events, samples, action provenance."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.db.config_store import save_strategy_config
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._exec_postprocess import ExecutionHooks, record_action_and_manual_queue
from backend.runtime.bridge._helpers import SERVER_BOOT_ID
from backend.runtime.bridge._ledgers_plan_eval import (
    PLAN_EVAL_SAMPLE_SECONDS,
    build_action_details,
    compute_code_digest,
    note_live_plan,
    record_plan_eval_sample,
    record_runtime_event,
    safe_action_details,
)
from backend.session.executor import ExecutionResult

AI_PLAN: dict[str, object] = {
    "schema_version": 1,
    "generated_at": "2026-11-21T00:00:00+00:00",
    "config_generated_at": "2026-11-21T00:00:00+00:00",
    "summary": {"colonies_founded": 2, "colonies_target": 2},
    "search": {"best_strategy": "tuned", "tuned_genes": {"patience": 0.42}},
    "steps": [],
}


def _bridge(tmp_path: Path, *, planner_mode: str = "priority", adaptive: bool = True) -> GameApiBridge:
    cfg_path = tmp_path / "config.json"
    if not cfg_path.exists():
        save_strategy_config(
            StrategyConfig(planner_mode=planner_mode, max_planets=2, ai_adaptive_execution=adaptive), cfg_path
        )
    return GameApiBridge(
        client_factory=lambda _p: MagicMock(),
        config_path=cfg_path,
        db_path=tmp_path / "state.db",
        log_dir=None,
    )


def _planet(pid: int, coords: str, *, kryptonite: int = 50_000) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"Colony{pid}",
        coords=coords,
        planet_type="normal",
        temperature=25,
        fields_used=70,
        fields_max=300,
        resources=Resources(60_000, 10_000, kryptonite, 10_000),
        storage=Resources(500_000, 500_000, 500_000, 500_000),
        energy=EnergyBalance(produced=4000, used=1500),
        buildings={"b1": 16, "b2": 10, "b3": 4, "b4": 4, "b5": 14},
        economy_rates={"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
    )


def _state() -> GameState:
    planets = (_planet(801, "02:380:01", kryptonite=500_000), _planet(802, "02:380:02"))
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="cmdr",
        timestamp=5000.0,
        planets=planets,
        active_planet_id=801,
        researches={"r1": 8},
        speedup_factor=20.0,
    )


def _build(reason: str, *, ready: bool = True, building_id: int = 12, level: int = 6) -> PlannedAction:
    return PlannedAction(
        priority="P2",
        kind="BUILD",
        planet_id=801,
        planet_coords="02:380:01",
        target_name="Metal warehouse",
        reason=reason,
        target_id=building_id,
        target_level=level,
        cost=Resources(64_000, 25_600, 0, 0),
        executable_now=ready,
    )


def _event_kinds(bridge: GameApiBridge) -> list[str]:
    assert bridge.ctx.db is not None
    return [str(e["kind"]) for e in bridge.ctx.db.get_runtime_events()]


def test_boot_pause_resume_and_gate_are_logged_as_runtime_events(tmp_path: Path) -> None:
    bridge = _bridge(tmp_path)
    try:
        assert bridge.ctx.db is not None
        boot = bridge.ctx.db.get_runtime_events()
        assert [(e["kind"], e["source"]) for e in boot] == [("api_boot", "bridge")]
        details = boot[0]["details"]
        assert isinstance(details, dict)
        assert details["boot_id"] == SERVER_BOOT_ID
        assert details["code_digest"] == compute_code_digest() and len(str(details["code_digest"])) == 12
        assert (details["adaptive"], details["planner_mode"], details["paused"]) == (True, "priority", False)

        bridge.handle_command({"command": "bot_control", "paused": True})
        bridge.handle_command({"command": "bot_control", "paused": True})  # no change, no second event
        bridge.lifecycle.record_antibot_pause(RuntimeError("CAPTCHA challenge on indexGame.es"))
        bridge.lifecycle.record_antibot_pause(RuntimeError("CAPTCHA challenge on indexGame.es"))  # already gated
        bridge.handle_command({"command": "bot_control", "action": "resume"})
        assert _event_kinds(bridge) == ["api_boot", "bot_paused", "gate_detected", "bot_resumed", "gate_cleared"]
        gate = next(e for e in bridge.ctx.db.get_runtime_events() if e["kind"] == "gate_detected")
        assert "CAPTCHA" in str(gate["message"])
    finally:
        bridge.close()


def test_every_boot_is_logged_and_provenance_faults_do_not_reach_the_caller(tmp_path: Path) -> None:
    first = _bridge(tmp_path)
    first.close()
    second = _bridge(tmp_path)
    try:
        assert second.ctx.db is not None
        assert _event_kinds(second) == ["api_boot", "api_boot"]

        class _Broken:
            kind = "BUILD"

            @property
            def cost(self) -> Resources:
                raise ValueError("unreadable cost")

        assert safe_action_details(second.ctx, _Broken()) is None  # type: ignore[arg-type]
        assert safe_action_details(second.ctx, _build("API build command")) == {
            "adaptive": True,
            "cost": {"pig_iron": 64_000, "metal": 25_600, "kryptonite": 0, "spice": 0},
        }
    finally:
        second.close()


def test_live_plan_stores_one_sample_per_bucket_and_keeps_the_plan_for_provenance(tmp_path: Path) -> None:
    bridge = _bridge(tmp_path)
    try:
        assert bridge.ctx.db is not None
        state = _state()
        actions = bridge.plan_assembly.plan_with_context(state)
        assert len(bridge.ctx.plan_eval.plan_history) == 1
        assert bridge.ctx.plan_eval.plan_history[-1][1] == tuple(actions)

        samples = bridge.ctx.db.get_plan_eval_samples()
        assert len(samples) == 1
        sample = samples[0]
        assert (sample["planner_mode"], sample["adaptive_execution"], sample["plan_run_id"]) == ("priority", True, None)
        assert (sample["total_colonies"], sample["furnaces_on"]) == (2, 2)
        assert float(sample["lost_per_hour"]) > 0.0  # colony 801 holds a full Kryptonite warehouse
        empire, colonies = sample["empire"], sample["colonies"]
        assert isinstance(empire, dict) and isinstance(colonies, list)
        assert empire["runtime"] == {
            "boot_id": SERVER_BOOT_ID,
            "paused": False,
            "captcha_blocked": False,
            "transport_utilization": empire["runtime"]["transport_utilization"],
        }
        assert empire["actions"]["n"] == len(actions)
        assert [c["planet_id"] for c in colonies] == [801, 802]
        assert colonies[0]["full"] == ["kryptonite"]

        # The same bucket takes no second sample; a what-if plan with its own config records nothing.
        bridge.plan_assembly.plan_with_context(state)
        bridge.plan_assembly.plan_with_summary(state, config=StrategyConfig(planner_mode="priority", max_planets=2))
        assert len(bridge.ctx.db.get_plan_eval_samples()) == 1
        assert len(bridge.ctx.plan_eval.plan_history) == 2
    finally:
        bridge.close()


def test_ai_planner_sample_carries_the_plan_run_and_the_idle_diagnosis(tmp_path: Path) -> None:
    bridge = _bridge(tmp_path, planner_mode="ai_planner")
    try:
        assert bridge.ctx.db is not None
        run_id = int(
            bridge.ctx.db.record_ai_planner_run(
                AI_PLAN,
                config_run_id=None,
                params={},
                trigger_source="auto_drift:test",
                elapsed_ms=1.0,
                set_active=True,
            )
        )
        bridge.plan_assembly.plan_with_context(_state())
        sample = bridge.ctx.db.get_plan_eval_samples()[-1]
        assert (sample["planner_mode"], sample["plan_run_id"]) == ("ai_planner", run_id)
        empire = sample["empire"]
        assert isinstance(empire, dict)
        assert sum(empire["idle"]["counts"].values()) == 2  # both colonies are classified
        # The trigger of the run stays in `ai_planner_runs`; the sample links to it by run id.
        plan_block = empire["runtime"]["plan"]
        assert (plan_block["run_id"], plan_block["steps"]) == (run_id, 0)
        assert plan_block["age_s"] >= 0.0
        colonies = sample["colonies"]
        assert isinstance(colonies, list) and all(c["state"] for c in colonies)
    finally:
        bridge.close()


def test_sample_is_skipped_without_a_database_and_taken_once_per_bucket(tmp_path: Path) -> None:
    bridge = _bridge(tmp_path)
    try:
        cfg = bridge.ctx.strategy_config
        state = _state()
        t0 = 1_795_000_000.0
        kwargs = {"active_plan_result": None, "active_rec": None, "cfg": cfg, "planner_mode": "priority"}
        assert record_plan_eval_sample(bridge.ctx, state, [], now_ts=t0, **kwargs) is True
        assert record_plan_eval_sample(bridge.ctx, state, [], now_ts=t0 + 10.0, **kwargs) is False
        assert record_plan_eval_sample(bridge.ctx, state, [], now_ts=t0 + PLAN_EVAL_SAMPLE_SECONDS, **kwargs) is True
        assert record_plan_eval_sample(bridge.ctx, None, [], now_ts=t0 + 9_000.0, **kwargs) is False

        db = bridge.ctx.db
        bridge.ctx.db = None
        try:
            assert record_plan_eval_sample(bridge.ctx, state, [], now_ts=t0 + 18_000.0, **kwargs) is False
            assert record_runtime_event(bridge.ctx, "bot_paused") is False
        finally:
            bridge.ctx.db = db
    finally:
        bridge.close()


def test_executed_api_command_is_traced_to_the_plan_rule_that_asked_for_it(tmp_path: Path) -> None:
    bridge = _bridge(tmp_path)
    try:
        assert bridge.ctx.db is not None
        fill = _build("AI-Planner fill #212: build Metal warehouse L6 while Development center L11 waits")
        note_live_plan(bridge.ctx, [fill], now_ts=1_000.0)
        note_live_plan(bridge.ctx, [], now_ts=1_030.0)  # the plan recomputed after the previous command

        executed = _build("API build command (cross-planet check)")
        details = build_action_details(bridge.ctx, executed, now_ts=1_060.0)
        assert details == {
            "adaptive": True,
            "cost": {"pig_iron": 64_000, "metal": 25_600, "kryptonite": 0, "spice": 0},
            "plan": {
                "tag": "fill",
                "seq": 212,
                "kind": "BUILD",
                "priority": "P2",
                "ready": True,
                "reason": fill.reason,
                "age_s": 60.0,
                "cost": {"pig_iron": 64_000, "metal": 25_600, "kryptonite": 0, "spice": 0},
            },
        }
        by_hand = _build("API build command", building_id=3, level=9)
        assert "plan" not in build_action_details(bridge.ctx, by_hand, now_ts=1_060.0)

        result = ExecutionResult(
            action=executed, dry_run=False, executed=True, message="Built/queued Metal warehouse -> L6"
        )
        record_action_and_manual_queue(
            bridge.ctx,
            bridge.lifecycle,
            ExecutionHooks(),
            "build",
            result,
            dry_run=False,
            manual_queue_id=None,
            source="api",
        )
        with bridge.ctx.db._store.session() as session:  # noqa: SLF001 - read the stored row back
            from sqlalchemy import text

            row = session.execute(
                text("SELECT reason, details_json->'plan'->>'tag', details_json->'plan'->>'seq' FROM action_history")
            ).one()
        assert tuple(row) == ("API build command (cross-planet check)", "fill", "212")
    finally:
        bridge.close()
