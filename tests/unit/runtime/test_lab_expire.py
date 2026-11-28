"""Regression tests for expired research queue jobs (`lab-expire`, #1068)."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from backend.core.config import StrategyConfig
from backend.core.model import (
    EnergyBalance,
    GameState,
    PlanetState,
    QueueJob,
    ResearchOffer,
    Resources,
)
from backend.planner.ai import reconcile_live_ai_actions
from backend.planner.heuristics import plan_actions
from backend.planner.research_program import is_research_running
from backend.planner.research_queue import build_research_queue
from backend.runtime.bridge import GameApiBridge
from backend.runtime.commander.executor import run_commander_tick


def _make_state(
    *,
    now_ts: float,
    finish_ts: float | None,
    active_pid: int = 12476,
    r5_level: int = 13,
    with_offers: bool = True,
    stale_active_offer: bool = False,
) -> GameState:
    researches = {"r1": 13, "r2": 13, "r3": 10, "r4": 10, "r5": r5_level}
    hub = PlanetState(
        planet_id=12476,
        name="Hub",
        coords="02:380:12",
        planet_type="planet",
        temperature=31,
        fields_used=150,
        fields_max=330,
        resources=Resources(5_000_000, 6_000_000, 6_000_000, 4_000_000),
        storage=Resources(20_000_000, 20_000_000, 20_000_000, 20_000_000),
        energy=EnergyBalance(5000, 3000),
        buildings={"b1": 24, "b2": 22, "b3": 23, "b4": 22, "b5": 24, "b7": 12, "b8": 12, "b9": 10, "b10": 6},
        ships={"s3": 200},
        building_offers=(),
    )
    col = PlanetState(
        planet_id=12470,
        name="Colony",
        coords="02:379:04",
        planet_type="planet",
        temperature=31,
        fields_used=120,
        fields_max=310,
        resources=Resources(500_000, 500_000, 500_000, 500_000),
        storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        energy=EnergyBalance(2000, 1000),
        buildings={"b1": 20, "b2": 18, "b3": 19, "b4": 18, "b5": 20, "b7": 8, "b8": 0, "b9": 6},
        ships={"s3": 50},
        building_offers=(),
    )
    offers: tuple[ResearchOffer, ...] = ()
    if with_offers:
        offers = (
            ResearchOffer(
                research_id=5,
                research_key="r5",
                name="Diffusion engine",
                current_level=r5_level,
                target_level=r5_level + 1,
                cost=Resources(0, 2_457_600, 2_457_600, 1_638_400),
                can_research=not stale_active_offer,
                status_text="In research" if stale_active_offer else f"Research level {r5_level + 1}",
                research_href=None
                if stale_active_offer
                else f"indexInternal.es?action=internalBuildItem&researchID=5&lvl={r5_level + 1}",
                active=stale_active_offer,
                duration_seconds=26000.0,
            ),
            ResearchOffer(
                research_id=1,
                research_key="r1",
                name="Mining technology",
                current_level=13,
                target_level=14,
                cost=Resources(1_500_000, 1_500_000, 1_000_000, 500_000),
                can_research=not stale_active_offer,
                status_text="Unavailable" if stale_active_offer else "Research level 14",
                research_href=None if stale_active_offer else "indexInternal.es?action=internalBuildItem&researchID=1",
                active=False,
                duration_seconds=7200.0,
            ),
        )
    queues: tuple[QueueJob, ...] = ()
    if finish_ts is not None:
        queues = (
            QueueJob(
                category="research",
                name="Diffusion engine (Level 13)",
                building_id=5,
                target_level=13,
                origin_coords="02:380:12",
                remaining_text="00:00:01",
                remaining_seconds=1.0,
                finish_ts=finish_ts,
            ),
        )
    return GameState(
        universe_id=31,
        user_id=99,
        nickname="Tester",
        timestamp=now_ts - 60.0,
        planets=(hub, col),
        active_planet_id=active_pid,
        researches=researches,
        research_offers=offers,
        active_queues=queues,
        speedup_factor=1.0,
        newbie_protection=False,
    )


class _FakeBridgeApi:
    """In-process CommanderApiLike adapter backed by GameApiBridge (zero live sockets)."""

    def __init__(self, bridge: GameApiBridge, config: StrategyConfig) -> None:
        self.bridge = bridge
        self.config = config
        self.get_state_calls: list[bool] = []
        self.sent_commands: list[dict[str, object]] = []

    def get_state(self, *, include_buildings: bool = True) -> GameState:
        self.get_state_calls.append(include_buildings)
        self.bridge.state_cache.get_state(include_buildings=include_buildings)
        st = self.bridge.ctx.last_state
        assert st is not None
        return st

    def send_command(self, payload: dict[str, object]) -> dict[str, object]:
        self.sent_commands.append(dict(payload))
        return self.bridge.handle_command(payload)


class TestLabExpire(unittest.TestCase):
    def test_ai_planner_expired_research_job_yields_executable_research_step(self) -> None:
        now_ts = 1_795_850_834.0  # 2026-11-28 07:27:14Z
        expired_fin = 1_795_850_798.596  # 07:26:38.6Z (in the past relative to now_ts)
        cfg = StrategyConfig(planner_mode="ai_planner", allow_research=True, ai_adaptive_execution=True)
        plan_result = {
            "steps": [
                {
                    "seq": 1,
                    "kind": "RESEARCH",
                    "entity_key": "r1",
                    "entity_name": "Mining technology",
                    "target_level": 14,
                    "planet_id": 12476,
                    "planet_coords": "02:380:12",
                }
            ]
        }

        state_idle_offers = _make_state(
            now_ts=now_ts, finish_ts=expired_fin, with_offers=True, stale_active_offer=False
        )
        actions, _ = reconcile_live_ai_actions(state_idle_offers, plan_result, cfg, now_ts=now_ts)
        res_actions = [a for a in actions if a.kind == "RESEARCH"]
        self.assertTrue(res_actions, "Expected RESEARCH step when research queue job finish_ts is in the past")
        self.assertTrue(
            res_actions[0].executable_now,
            f"Expected executable_now=True after research expiry, got reason={res_actions[0].reason!r}",
        )
        self.assertEqual(res_actions[0].target_id, 1)
        self.assertEqual(res_actions[0].target_level, 14)

        # Also verify the queue-head step (Diffusion engine L14) with remote active planet & no offers (snap 1276 shape).
        head_plan = {
            "steps": [
                {
                    "seq": 1,
                    "kind": "RESEARCH",
                    "entity_key": "r5",
                    "entity_name": "Diffusion engine",
                    "target_level": 14,
                    "planet_id": 12476,
                    "planet_coords": "02:380:12",
                }
            ]
        }
        state_no_offers = _make_state(
            now_ts=now_ts,
            finish_ts=expired_fin,
            active_pid=12470,
            r5_level=13,
            with_offers=False,
        )
        actions_no_off, _ = reconcile_live_ai_actions(state_no_offers, head_plan, cfg, now_ts=now_ts)
        res_no_off = [a for a in actions_no_off if a.kind == "RESEARCH"]
        self.assertTrue(res_no_off)
        self.assertTrue(res_no_off[0].executable_now, f"Expected executable_now=True, got {res_no_off[0].reason!r}")

        # Even if stale research_offers still carry active=True and linkless can_research=False from before expiry,
        # the expired finish_ts clears `(research slot busy)` while non-executable dispatch guard stays intact.
        state_stale_active = _make_state(
            now_ts=now_ts,
            finish_ts=expired_fin,
            with_offers=True,
            stale_active_offer=True,
        )
        actions_stale, _ = reconcile_live_ai_actions(state_stale_active, plan_result, cfg, now_ts=now_ts)
        res_stale = [a for a in actions_stale if a.kind == "RESEARCH"]
        self.assertTrue(res_stale)
        self.assertNotIn("research slot busy", res_stale[0].reason)
        self.assertFalse(res_stale[0].executable_now)

    def test_unexpired_research_job_remains_busy(self) -> None:
        now_ts = 1_795_850_773.0
        future_fin = 1_795_850_798.596
        cfg = StrategyConfig(planner_mode="ai_planner", allow_research=True, ai_adaptive_execution=True)
        plan_result = {
            "steps": [
                {
                    "seq": 1,
                    "kind": "RESEARCH",
                    "entity_key": "r1",
                    "entity_name": "Mining technology",
                    "target_level": 14,
                    "planet_id": 12476,
                    "planet_coords": "02:380:12",
                }
            ]
        }
        state = _make_state(now_ts=now_ts, finish_ts=future_fin, with_offers=True, stale_active_offer=False)
        actions, _ = reconcile_live_ai_actions(state, plan_result, cfg, now_ts=now_ts)
        res_actions = [a for a in actions if a.kind == "RESEARCH"]
        self.assertTrue(res_actions)
        self.assertFalse(res_actions[0].executable_now)
        self.assertIn("research slot busy", res_actions[0].reason)
        self.assertTrue(is_research_running(state))

    def test_heuristic_and_research_queue_ignore_expired_research_job(self) -> None:
        now_ts = 1_795_850_834.0
        expired_fin = 1_795_850_798.596
        cfg = StrategyConfig(planner_mode="priority", allow_research=True, allow_shipyard=False)
        state = replace(
            _make_state(now_ts=now_ts, finish_ts=expired_fin, with_offers=True, stale_active_offer=False),
            timestamp=now_ts,
        )

        self.assertFalse(is_research_running(state))
        rq = build_research_queue(state, cfg, now_ts=now_ts)
        self.assertFalse(any(e.state == "running" for e in rq))
        self.assertTrue(any(e.state == "next" and e.can_start_now for e in rq))

        acts = plan_actions(state, config=cfg, now_ts=now_ts)
        ready_res = [a for a in acts if a.kind == "RESEARCH" and a.executable_now]
        self.assertTrue(ready_res, f"Expected ready heuristic RESEARCH after expiry, got {acts}")

    def test_carry_forward_and_get_state_refresh_include_research_on_expiry(self) -> None:
        wall_t = 1_795_850_834.0
        mono_t = 1000.0
        expired_fin = wall_t - 35.0
        prev_state = _make_state(
            now_ts=wall_t,
            finish_ts=expired_fin,
            active_pid=12470,
            with_offers=False,
        )
        partial_home_miss = replace(prev_state, active_queues=(), research_offers=(), timestamp=wall_t)

        client = MagicMock()
        client.__enter__.return_value = client
        client.driver = MagicMock(current_url="https://spaceinvasion.bitmeup.com/indexGame.es?sid=test")
        fresh_state = _make_state(
            now_ts=wall_t + 2.0,
            finish_ts=None,
            active_pid=12476,
            r5_level=13,
            with_offers=True,
            stale_active_offer=False,
        )
        fresh_state = replace(fresh_state, timestamp=wall_t + 2.0)
        client.read_full_snapshot.return_value = fresh_state

        with (
            tempfile.TemporaryDirectory() as td,
            patch("time.time", side_effect=lambda: wall_t),
            patch("time.monotonic", side_effect=lambda: mono_t),
        ):
            bridge = GameApiBridge(
                debug_port=9222,
                log_dir=None,
                db_path=Path(td) / "test.db",
                client_factory=lambda _port: client,
                ensure_session_fn=lambda: None,
            )
            bridge.ctx.strategy_config = StrategyConfig(planner_mode="ai_planner", allow_research=True)
            try:
                # 1. Partial read carry-forward MUST drop the expired research job instead of preserving it.
                merged = bridge.state_cache.record_state(
                    replace(prev_state, timestamp=wall_t - 40.0),
                    fetched_buildings=True,
                    fetched_research=False,
                    fetched_shipyard=False,
                    fetched_home=True,
                    observed_active_planet=True,
                )
                carried = bridge.state_cache.record_state(
                    partial_home_miss,
                    fetched_buildings=False,
                    fetched_research=False,
                    fetched_shipyard=False,
                    fetched_home=False,
                    observed_active_planet=False,
                )
                self.assertEqual(
                    [q for q in carried.active_queues if q.category == "research"],
                    [],
                    "carry_forward_prev_queues_and_metadata must expire past research jobs",
                )

                # 2. Cached state holding an expired research job forces include_research=True on get_state(include_buildings=False).
                bridge.ctx.last_state = merged
                bridge.ctx.last_recorded_state_obj = merged
                bridge.ctx.last_snapshot_at = mono_t - 1.0
                bridge.ctx.last_home_at = mono_t - 1.0
                bridge.ctx.last_home_fetched = True
                bridge.ctx.last_buildings_fetched = True
                bridge.ctx.last_research_sync_at = mono_t - 30.0
                bridge.ctx.research_offers_stale = True

                bridge.state_cache.get_state(include_buildings=False)
                client.read_full_snapshot.assert_called_once()
                call_kw = client.read_full_snapshot.call_args.kwargs
                self.assertFalse(call_kw.get("include_buildings"))
                self.assertTrue(call_kw.get("include_research"))
                self.assertEqual(call_kw.get("research_planet_id"), 12476)
            finally:
                bridge.close()

    def test_commander_tick_expiry_refreshes_research_and_preserves_600s_throttle_and_guard(self) -> None:
        wall_t = 1_795_850_834.0
        mono_t = 2000.0
        expired_fin = wall_t - 35.0
        cfg = StrategyConfig(
            planner_mode="ai_planner",
            allow_research=True,
            allow_shipyard=False,
            space_pass_status_enabled=False,
            space_pass_auto_claim=False,
            ai_adaptive_execution=True,
            max_planets=2,
            planet_limit_from_universe=False,
        )
        expired_cached = _make_state(
            now_ts=wall_t,
            finish_ts=expired_fin,
            active_pid=12470,
            with_offers=False,
        )
        fresh_live = _make_state(
            now_ts=wall_t + 1.0,
            finish_ts=None,
            active_pid=12476,
            r5_level=13,
            with_offers=True,
            stale_active_offer=False,
        )
        fresh_live = replace(fresh_live, timestamp=wall_t + 1.0)

        client = MagicMock()
        client.__enter__.return_value = client
        client.driver = MagicMock(current_url="https://spaceinvasion.bitmeup.com/indexGame.es?sid=test")
        client.read_full_snapshot.return_value = fresh_live

        with (
            tempfile.TemporaryDirectory() as td,
            patch("time.time", side_effect=lambda: wall_t),
            patch("time.monotonic", side_effect=lambda: mono_t),
        ):
            bridge = GameApiBridge(
                debug_port=9222,
                log_dir=None,
                db_path=Path(td) / "cmd.db",
                client_factory=lambda _port: client,
                ensure_session_fn=lambda: None,
            )
            bridge.ctx.strategy_config = cfg
            try:
                assert bridge.ctx.db is not None
                # Seed an active AI plan with Diffusion engine 14 at the head.
                bridge.ctx.db.record_ai_planner_run(
                    {
                        "summary": {"allow_demolition": False, "feasible": True},
                        "meta_parameters": {
                            "planner_mode": "ai_planner",
                            "max_planets": 2,
                            "planet_limit_from_universe": False,
                        },
                        "steps": [
                            {
                                "seq": 1,
                                "kind": "RESEARCH",
                                "entity_key": "r5",
                                "entity_name": "Diffusion engine",
                                "target_level": 14,
                                "planet_id": 12476,
                                "planet_coords": "02:380:12",
                            }
                        ],
                    },
                    set_active=True,
                    ts=wall_t - 300.0,
                )
                # Initial 600s snapshot written once on record_state.
                bridge.state_cache.record_state(
                    replace(expired_cached, timestamp=wall_t - 40.0),
                    fetched_buildings=True,
                    fetched_research=False,
                    fetched_shipyard=False,
                    fetched_home=True,
                    observed_active_planet=True,
                )
                snaps_before = len(bridge.ctx.db.get_state_snapshots(limit=10))
                bridge.ctx.last_snapshot_at = mono_t - 1.0
                bridge.ctx.last_home_at = mono_t - 1.0
                bridge.ctx.last_home_fetched = True
                bridge.ctx.last_buildings_fetched = True
                bridge.ctx.last_research_sync_at = mono_t - 30.0
                bridge.ctx.research_offers_stale = True

                # Mock action execution as dry/live dispatch check without needing real browser DOM on research click.
                client.execute_action_mock = None
                with patch(
                    "backend.session.executor.ActionExecutor.execute_action",
                    side_effect=lambda _c, _s, a, **_kw: MagicMock(
                        executed=True,
                        dry_run=False,
                        action=a,
                        message="ok",
                        updated_state=fresh_live,
                        validated=True,
                        validation_error=None,
                    ),
                ):
                    fake_api = _FakeBridgeApi(bridge, cfg)
                    _st, _act, _res, _nxt, outcomes = run_commander_tick(
                        fake_api,
                        live=True,
                        max_actions=10,
                        config=cfg,
                        include_buildings=False,
                    )
                self.assertEqual(fake_api.get_state_calls, [False])
                self.assertTrue(client.read_full_snapshot.call_args.kwargs.get("include_research"))
                self.assertTrue(any(cmd.get("command") == "research" for cmd in fake_api.sent_commands))
                self.assertTrue(outcomes)
                # 600s snapshot throttle stays intact (second snapshot 40s later does NOT write another DB snapshot row).
                snaps_after = len(bridge.ctx.db.get_state_snapshots(limit=10))
                self.assertEqual(snaps_after, snaps_before)

                # Non-executable guard stays intact when an unexpired research job blocks research.
                busy_live = _make_state(now_ts=wall_t, finish_ts=wall_t + 500.0, with_offers=False)
                client.read_full_snapshot.return_value = busy_live
                bridge.ctx.last_state = busy_live
                guard_resp = bridge.handle_command(
                    {
                        "command": "research",
                        "research_id": 5,
                        "planet_id": 12476,
                        "dry_run": False,
                    }
                )
                self.assertFalse(guard_resp["executed"])
                self.assertIn("not currently executable", str(guard_resp.get("message") or "").lower())
            finally:
                bridge.close()


if __name__ == "__main__":
    unittest.main()
