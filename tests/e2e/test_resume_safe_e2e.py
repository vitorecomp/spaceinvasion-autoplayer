"""Full-stack E2E tests for `resume-safe`: 11-hour stop after gate/boot, Tick 1 observe-only, and 10m ramp."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import time
import unittest

from backend.core.config import StrategyConfig
from backend.core.model import QueueJob
from backend.runtime.bridge._hostile_watch import record_hostile_watch_and_alerts
from backend.runtime.bridge._resume_safe import is_awaiting_fresh_post_resume_ai_plan
from backend.runtime.bridge.operator_alerts import bind_operator_alert_hooks
from backend.runtime.commander import CommanderOptions, run_commander_loop
from backend.runtime.commander_client import GameApiClient
from tests.e2e.harness import E2ETestHarness, FakeClock, FakeSpaceInvasionServer


def _resume_safe_planets() -> dict[int, dict[str, object]]:
    return {
        101: {
            "planet_id": 101,
            "name": "HomeHub",
            "coords": "02:380:12",
            "planet_type": "normal",
            "temperature": 22,
            "fields_used": 60,
            "fields_max": 280,
            "resources": [1_500_000, 1_500_000, 800_000, 300_000],
            "storage": [20_000_000, 20_000_000, 20_000_000, 20_000_000],
            "energy": {"produced": 600, "used": 250},
            "buildings": {"b1": 14, "b2": 10, "b3": 10, "b4": 10, "b5": 8, "b8": 8, "b9": 8, "b10": 8},
            "ships": {"s4": 25, "s10": 15, "s11": 20},
            "defense": {},
            "economy_rates": {"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100, "resource5": 100},
            "building_queue": [],
        },
        102: {
            "planet_id": 102,
            "name": "SafeColony",
            "coords": "02:381:06",
            "planet_type": "normal",
            "temperature": 18,
            "fields_used": 40,
            "fields_max": 240,
            "resources": [400_000, 400_000, 200_000, 100_000],
            "storage": [20_000_000, 20_000_000, 20_000_000, 20_000_000],
            "energy": {"produced": 400, "used": 150},
            "buildings": {"b1": 10, "b2": 8, "b3": 8, "b4": 8, "b5": 5, "b9": 4, "b10": 5},
            "ships": {"s10": 5},
            "defense": {},
            "economy_rates": {"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100, "resource5": 100},
            "building_queue": [],
        },
    }


def _seed_old_ai_plan(h: E2ETestHarness, *, plan_ts: float, target_b1: int = 15) -> int:
    assert h.bridge is not None and h.bridge.ctx.db is not None
    db = h.bridge.ctx.db
    co_run_id = db.record_config_optimizer_run(
        {
            "generated_at": "2026-11-28T12:00:00Z",
            "planet_configs": {"101": {"buildings": {"b1": target_b1}}},
            "summary": {"ships_per_month": 1.0},
        },
        params={"target_ship_key": "s16"},
        trigger_source="e2e",
        set_active=True,
        ts=plan_ts,
    )
    return int(
        db.record_ai_planner_run(
            {
                "generated_at": "2026-11-28T12:00:00Z",
                "summary": {"net_gain": 1000},
                "steps": [
                    {
                        "step": 1,
                        "planet_id": 101,
                        "kind": "BUILD",
                        "target_id": 1,
                        "target_level": target_b1,
                        "target_name": "Pig iron mine",
                        "priority": "P1",
                        "cost": {"pig_iron": 10_000, "metal": 5_000, "kryptonite": 0, "spice": 0},
                    }
                ],
                "plan": [],
            },
            config_run_id=int(co_run_id),
            params={"ai_replan_horizon_hours": 24},
            trigger_source="e2e",
            set_active=True,
            ts=plan_ts,
        )
    )


class ResumeSafeE2ETests(unittest.TestCase):
    """End-to-end 11-hour-stop scenarios verifying observe-first Tick 1, P0 escape, fresh plan, and page counts."""

    def test_11h_stop_attack_matured_fleets_and_5h_old_plan_within_page_budget(self) -> None:
        clock = FakeClock(initial=datetime(2026, 11, 29, 3, 0, 0, tzinfo=timezone.utc).timestamp())
        srv = FakeSpaceInvasionServer(
            planets=_resume_safe_planets(),
            active_planet_id=101,
            researches={"r2": 8, "r3": 8, "r6": 8, "r7": 8, "r13": 8, "r14": 5, "r15": 2},
            clock=clock,
            include_planet_switcher=True,
            deduct_dispatched_ships=True,
            instant_builds=False,
        )
        srv.fleet_step2_speed_select = True
        srv.render_fleet_actions_table = True
        cfg = StrategyConfig(
            planner_mode="ai_planner",
            max_planets=1,
            allow_fleetsave=True,
            allow_multi_planet=True,
            allow_research=False,
            allow_raids=True,
            action_batch_interval_seconds=120,
            ai_adaptive_execution=True,
            browser_restart_interval_hours=0,
        )
        with E2ETestHarness(server=srv, config=cfg) as h:
            assert h.bridge is not None
            bind_operator_alert_hooks(h.bridge.ctx, clock=clock.time)
            # 1. Prime initial live state 11h ago with fleet queues that mature during the 11h stop
            st_pre = h.api.get_state(include_buildings=True)
            t_gate = clock.time()
            matured_fleet = QueueJob(
                category="fleet",
                name="Raid -> [02:380:04]",
                origin_coords="02:380:12",
                finish_ts=t_gate + 600.0,
                remaining_seconds=600,
            )
            assert h.bridge.ctx.last_state is not None
            h.bridge.ctx.last_state = st_pre.__class__(
                **{
                    **st_pre.__dict__,
                    "timestamp": t_gate,
                    "active_queues": (matured_fleet,),
                }
            )
            record_hostile_watch_and_alerts(h.bridge.ctx, h.bridge.ctx.last_state, fetched_home=True, now_ts=t_gate)

            # Enter anti-bot gate, sleep 11 hours while an enemy attack launches and a 5h-old AI plan sits in DB
            h.bridge.record_antibot_pause(Exception("CAPTCHA challenge active"))
            clock.advance(6.0 * 3600.0)
            _seed_old_ai_plan(h, plan_ts=clock.time(), target_b1=15)
            clock.advance(5.0 * 3600.0)

            # Attack started during the stop (inbound to 101 in 900s, only visible on internalHome)
            srv.enemy_fadata_rows = [
                json.dumps(
                    {
                        "id": 9911,
                        "t": 900,
                        "a": "ATTACK",
                        "start": "[02:378:01] Raider",
                        "dest": "[02:380:12] HomeHub",
                        "user": [9001, "EnemyRaider"],
                        "tt": "50x Battleship",
                    }
                )
            ]

            srv.page_view_log.clear()
            t_resume_mono = clock.monotonic()
            h.api.send_command({"command": "bot_control", "paused": False, "captcha_solved": True})

            # Stale-resume must NOT trigger phantom fleets in Tick 1 plan, MUST NOT BUILD before fresh plan
            bot_ctrl = h.api.get_bot_control()
            self.assertTrue(bot_ctrl["stale_resume_observe_only"])
            self.assertTrue(bot_ctrl["resume_ramp_active"])

            # Clear enemy after first escape lands / test loop over 3 ticks (~0m, ~2m, ~4m)
            # Clear attack on Tick 2 so Tick 2+ proceeds to fresh AI plan & BUILD under slow ramp
            orig_build_requests: list[tuple[float, dict[str, object]]] = []
            real_send = h.api.send_command

            class _ObsApi(GameApiClient):
                pass

            obs_api = _ObsApi(h.base_url, timeout=30.0)
            tick_seen = [0]
            orig_get_bot = obs_api.get_bot_control

            def _tracked_get_bot() -> dict[str, object]:
                tick_seen[0] += 1
                if tick_seen[0] == 2:
                    # Simulate attack passed/faded before Tick 2 so Tick 2+ exercises normal fresh plan builds
                    srv.enemy_fadata_rows = []
                return orig_get_bot()

            def _tracked_send(payload: dict[str, object]) -> dict[str, object]:
                cmd_t = str(payload.get("command") or "")
                res = real_send(payload)
                if cmd_t == "build":
                    orig_build_requests.append((clock.monotonic() - t_resume_mono, dict(payload)))
                return res

            obs_api.get_bot_control = _tracked_get_bot  # type: ignore[method-assign]
            obs_api.send_command = _tracked_send  # type: ignore[method-assign]

            def _sleep(sec: float) -> None:
                clock.advance(max(0.0, float(sec)))

            log_dir = Path(h.tmp_dir or ".") / "cmd_logs"
            rc = run_commander_loop(
                CommanderOptions(
                    api_url=h.base_url, live=True, loop=True, max_ticks=3, interval=120.0, log_dir=log_dir
                ),
                api=obs_api,
                config_loader=lambda _p: cfg,
                jitter_fn=lambda a, _b: a,
                sleep_fn=_sleep,
                monotonic_fn=clock.monotonic,
            )
            obs_api.close()
            self.assertEqual(rc, 0)

            # 1) First browser action after internalHome MUST be ESCAPE_FLIGHT (no phantom fleets, no BUILD on Tick 1)
            hist = h.bridge.ctx.db.get_recent_actions(limit=20)
            live_execs = [r for r in reversed(hist) if bool(r.get("executed")) and not bool(r.get("dry_run"))]
            self.assertGreaterEqual(len(live_execs), 1)
            self.assertEqual(live_execs[0]["kind"], "ESCAPE_FLIGHT")

            home_idx = next(i for i, v in enumerate(srv.page_view_log) if v["action"] == "internalHome")
            fleet_idx = next(i for i, v in enumerate(srv.page_view_log) if v["action"] == "internalFleet")
            self.assertLess(home_idx, fleet_idx)

            # 2) Matured fleet queues from 11h ago were pruned (never appeared in Tick 1's active queues)
            self.assertNotIn("Raid -> [02:380:04]", [q.name for q in (h.bridge.ctx.last_state.active_queues or ())])

            # 3) No BUILD happened during Tick 1 (< 60s) before fresh plan / Tick 2
            self.assertTrue(all(dt >= 60.0 for dt, _ in orig_build_requests), orig_build_requests)

            # 4) Page counts: non-P0 observation in minute 1 <= 4 (P0 escape pages are exempt), total first 5 minutes <= 30
            views_1m = [v for v in srv.page_view_log if (float(v["ts"]) - t_resume_mono) <= 60.0]
            views_5m = [v for v in srv.page_view_log if (float(v["ts"]) - t_resume_mono) <= 300.0]
            pre_escape_views = views_1m[:fleet_idx]
            logging.getLogger(__name__).info(
                "E2E ATTACK PAGE COUNTS: pre_escape_1m=%d total_1m=%d total_5m=%d actions_5m=%s",
                len(pre_escape_views),
                len(views_1m),
                len(views_5m),
                [v["action"] for v in views_5m],
            )
            self.assertLessEqual(len(pre_escape_views), 4, pre_escape_views)
            self.assertLessEqual(len(views_5m), 30, views_5m)

    def test_11h_calm_stop_replan_at_resume_no_build_tick1_and_page_counts(self) -> None:
        clock = FakeClock(initial=time.time() - 11.0 * 3600.0)
        srv = FakeSpaceInvasionServer(
            planets=_resume_safe_planets(),
            active_planet_id=101,
            researches={"r2": 8, "r3": 8, "r6": 8, "r7": 8, "r13": 8, "r14": 5, "r15": 2},
            clock=clock,
            include_planet_switcher=True,
            instant_builds=False,
        )
        cfg = StrategyConfig(
            planner_mode="ai_planner",
            max_planets=1,
            allow_fleetsave=True,
            allow_multi_planet=True,
            allow_research=False,
            action_batch_interval_seconds=120,
            ai_adaptive_execution=True,
            browser_restart_interval_hours=0,
        )
        with E2ETestHarness(server=srv, config=cfg) as h:
            assert h.bridge is not None
            bind_operator_alert_hooks(h.bridge.ctx, clock=clock.time)
            h.api.get_state(include_buildings=True)
            # Let any initial boot/bootstrap planner job finish before entering the 11h stop
            boot_dl = time.monotonic() + 15.0
            while (
                h.bridge.ctx.config_opt_job.get("status") == "running"
                or h.bridge.ctx.ai_planner_job.get("status") == "running"
            ) and time.monotonic() < boot_dl:
                time.sleep(0.05)
            h.bridge.record_antibot_pause(Exception("Turnstile"))

            # 11h gap with 5h-old AI plan
            clock.advance(6.0 * 3600.0)
            old_run_id = _seed_old_ai_plan(h, plan_ts=clock.time(), target_b1=15)
            clock.advance(5.0 * 3600.0)

            srv.page_view_log.clear()
            t_resume = clock.monotonic()
            h.api.send_command({"command": "bot_control", "paused": False, "captcha_solved": True})

            def _sleep(sec: float) -> None:
                # While background stale-resume AI replan is still solving in another thread, allow it to finish cleanly before Tick 2
                deadline = time.monotonic() + 15.0
                while h.bridge is not None and h.bridge.ctx.ai_planner_job.get("status") == "running":
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.05)
                clock.advance(max(0.0, float(sec)))

            log_dir = Path(h.tmp_dir or ".") / "cmd_calm_logs"
            rc = run_commander_loop(
                CommanderOptions(
                    api_url=h.base_url, live=True, loop=True, max_ticks=3, interval=120.0, log_dir=log_dir
                ),
                api=h.api,
                config_loader=lambda _p: cfg,
                jitter_fn=lambda a, _b: a,
                sleep_fn=_sleep,
                monotonic_fn=clock.monotonic,
            )
            self.assertEqual(rc, 0)

            deadline_end = time.monotonic() + 15.0
            while h.bridge.ctx.ai_planner_job.get("status") == "running" and time.monotonic() < deadline_end:
                time.sleep(0.05)

            # Replan started at bot_resumed produced a fresh AI run > old_run_id
            assert h.bridge.ctx.db is not None
            latest_ai = h.bridge.ctx.db.get_active_ai_planner()
            self.assertIsNotNone(latest_ai)
            assert latest_ai is not None
            self.assertGreater(
                int(latest_ai.get("run_id") or 0),
                old_run_id,
                (h.bridge.ctx.ai_planner_job, h.bridge.ctx.last_auto_ai_replan_reason, latest_ai),
            )

            # Minute 1: F_planets + internalHome only (= 2 pages <= 4), builds start on Tick 2 (~120s), 5m <= 30
            views_1m = [v for v in srv.page_view_log if (float(v["ts"]) - t_resume) <= 60.0]
            views_5m = [v for v in srv.page_view_log if (float(v["ts"]) - t_resume) <= 300.0]
            logging.getLogger(__name__).info(
                "E2E CALM PAGE COUNTS: total_1m=%d total_5m=%d actions_5m=%s",
                len(views_1m),
                len(views_5m),
                [v["action"] for v in views_5m],
            )
            self.assertLessEqual(len(views_1m), 4, views_1m)
            self.assertLessEqual(len(views_5m), 30, views_5m)
            self.assertEqual([v["action"] for v in views_1m], ["internalPlanetsOverview", "internalHome"])
            self.assertFalse(is_awaiting_fresh_post_resume_ai_plan(h.bridge.ctx))
            build_views = [v for v in srv.page_view_log if v["action"] == "internalBuildItem"]
            self.assertTrue(build_views and (float(build_views[0]["ts"]) - t_resume) >= 60.0)
