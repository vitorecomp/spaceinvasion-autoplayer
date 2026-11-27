"""End-to-end tests for remote-planet research starts, research wakeups, and lab-upgrade deferral (`lab-start`)."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import unittest

from backend.core.config import StrategyConfig
from backend.runtime.commander import CommanderOptions, run_commander_loop
from tests.e2e.harness import E2ETestHarness, FakeClock, FakeSpaceInvasionServer


def _lab_start_planets(*, hub_id: int = 12476, colony_id: int = 12487) -> dict[int, dict[str, object]]:
    return {
        hub_id: {
            "planet_id": hub_id,
            "name": "#PP Planet",
            "coords": "02:380:12",
            "planet_type": "normal",
            "temperature": 31,
            "fields_used": 227,
            "fields_max": 254,
            "resources": [20_000_000, 20_000_000, 20_000_000, 20_000_000],
            "storage": [112_640_000, 51_200_000, 102_400_000, 25_600_000],
            "energy": {"produced": 22643, "used": 19383},
            "buildings": {
                "b1": 30,
                "b2": 26,
                "b3": 28,
                "b4": 21,
                "b5": 30,
                "b8": 13,
                "b9": 13,
                "b10": 14,
            },
            "ships": {"s16": 4, "s11": 20},
            "defense": {},
        },
        colony_id: {
            "planet_id": colony_id,
            "name": "#GG Planet",
            "coords": "02:381:07",
            "planet_type": "normal",
            "temperature": 20,
            "fields_used": 120,
            "fields_max": 240,
            "resources": [2_000_000, 500_000, 4_000_000, 1_000_000],
            "storage": [50_000_000, 50_000_000, 50_000_000, 50_000_000],
            "energy": {"produced": 5000, "used": 4000},
            "buildings": {"b1": 24, "b2": 24, "b3": 20, "b4": 20, "b5": 18, "b8": 1, "b10": 10},
            "ships": {"s11": 5},
            "defense": {},
        },
    }


def _default_researches() -> dict[str, int]:
    return {
        "r1": 13,
        "r2": 12,
        "r3": 8,
        "r4": 11,
        "r5": 11,
        "r6": 10,
        "r7": 12,
        "r8": 0,
        "r9": 4,
        "r10": 5,
        "r13": 10,
        "r14": 6,
        "r15": 2,
    }


class _DynamicApiProxy:
    """Delegate Commander API calls to ``harness.api`` across ephemeral-port bridge restarts."""

    def __init__(self, harness: E2ETestHarness) -> None:
        self._h = harness

    def __getattr__(self, name: str) -> object:
        assert self._h.api is not None
        return getattr(self._h.api, name)

    def close(self) -> None:
        if self._h.api is not None:
            self._h.api.close()


class LabStartE2ETest(unittest.TestCase):
    """Hermetic fake-game E2E verification for `#987` live shape and consecutive remote starts."""

    def test_e2e_987_live_shape_plan_and_executor_start_diffusion_12(self) -> None:
        clock = FakeClock(initial=datetime(2026, 11, 27, 17, 15, 0, tzinfo=timezone.utc).timestamp())
        srv = FakeSpaceInvasionServer(
            clock=clock,
            speedup_factor=16.0,
            newbie_protection=False,
            planets=_lab_start_planets(),
            active_planet_id=12487,
            researches=_default_researches(),
            instant_builds=True,
        )
        srv.research_requires_lab = True
        cfg = StrategyConfig(
            allow_research=True,
            allow_fleet_research=True,
            allow_multi_planet=True,
            research_urplasma_lab_share=0.30,
            research_lab_upgrade_defer_hours=24.0,
        )
        with E2ETestHarness(server=srv, clock=clock, config=cfg) as h:
            assert h.bridge is not None and h.api is not None
            # Seed cached state matching #987: active_planet=colony 12487, empty research_offers, empty research queue.
            h.api.get_state(include_buildings=False)
            assert h.bridge.ctx.last_state is not None
            self.assertEqual(h.bridge.ctx.last_state.active_planet_id, 12487)
            self.assertEqual(h.bridge.ctx.last_state.research_offers, ())

            plan_resp = h.api.send_command({"command": "plan"})
            self.assertTrue(plan_resp["ok"])
            res_acts = [a for a in plan_resp["actions"] if a["kind"] == "RESEARCH"]
            self.assertEqual(len(res_acts), 1)
            self.assertEqual(res_acts[0]["planet_id"], 12476)
            self.assertEqual(res_acts[0]["target_id"], 5)
            self.assertEqual(res_acts[0]["target_level"], 12)
            self.assertTrue(res_acts[0]["executable_now"])

            # Executor path from colony 12487 opens internalResearch on 12476, verifies live offer, and starts Diffusion 12.
            res_cmd = h.api.send_command(
                {
                    "command": "research",
                    "research_id": int(res_acts[0]["target_id"]),
                    "planet_id": int(res_acts[0]["planet_id"]),
                    "dry_run": False,
                }
            )
            self.assertTrue(res_cmd["ok"])
            self.assertTrue(res_cmd["executed"], res_cmd)
            res_logs = [a for a in srv.action_log if a.get("action") == "research"]
            self.assertEqual(len(res_logs), 1)
            self.assertEqual(res_logs[0]["rid"], 5)
            self.assertEqual(res_logs[0]["level"], 12)
            self.assertEqual(srv.researches["r5"], 12)

    def test_e2e_three_timed_researches_parked_on_colony_idle_under_120s_with_api_restart(self) -> None:
        clock = FakeClock(initial=datetime(2026, 11, 27, 17, 30, 0, tzinfo=timezone.utc).timestamp())
        srv = FakeSpaceInvasionServer(
            clock=clock,
            speedup_factor=16.0,
            newbie_protection=False,
            planets=_lab_start_planets(hub_id=101, colony_id=102),
            active_planet_id=102,
            researches=_default_researches(),
            instant_builds=False,
            timed_research_seconds=180.0,
        )
        srv.research_requires_lab = True
        cfg = StrategyConfig(
            allow_research=True,
            allow_fleet_research=True,
            allow_multi_planet=True,
            research_urplasma_lab_share=0.0,
            action_batch_interval_seconds=120,
        )
        restarted_during_second = False

        with E2ETestHarness(server=srv, clock=clock, config=cfg) as h:
            assert h.api is not None
            h.api.get_state(include_buildings=False)

            def _sleep_and_park_colony(sleep_s: float) -> None:
                nonlocal restarted_during_second
                res_started_cnt = sum(1 for a in srv.action_log if a.get("action") == "research")
                if res_started_cnt == 2 and not restarted_during_second:
                    restarted_during_second = True
                    # Simulate API restart halfway through Research #2 before waking near finish_ts.
                    clock.advance(min(60.0, max(1.0, sleep_s / 2.0)))
                    h.restart_bridge()
                    clock.advance(max(0.0, sleep_s - min(60.0, max(1.0, sleep_s / 2.0))))
                else:
                    clock.advance(sleep_s)
                # Always park the browser back on colony 102 and clear cached research offers before next wake!
                srv.active_planet_id = 102
                if h.bridge is not None and h.bridge.ctx.last_state is not None:
                    h.bridge.ctx.last_state = replace(
                        h.bridge.ctx.last_state,
                        active_planet_id=102,
                        research_offers=(),
                    )

            rc = run_commander_loop(
                CommanderOptions(
                    api_url=h.base_url,
                    live=True,
                    loop=True,
                    max_ticks=8,
                    max_actions=10,
                    log_dir=h.log_dir,
                ),
                api=_DynamicApiProxy(h),
                config_loader=lambda _p: cfg,
                jitter_fn=lambda lo, _hi: float(lo),
                sleep_fn=_sleep_and_park_colony,
                monotonic_fn=clock.monotonic,
            )
            self.assertEqual(rc, 0)
            self.assertTrue(restarted_during_second)

            started = [a for a in srv.action_log if a.get("action") == "research"]
            completed = list(srv.completed_research_history)
            self.assertGreaterEqual(len(started), 3, f"expected >=3 researches started, got {started}")
            self.assertGreaterEqual(len(completed), 2, f"expected >=2 completions before 3rd start, got {completed}")
            self.assertEqual([(s["rid"], s["level"]) for s in started[:3]], [(5, 12), (5, 13), (5, 14)])

            idle_1_to_2 = float(started[1]["ts"]) - float(completed[0]["finish_ts"])
            idle_2_to_3 = float(started[2]["ts"]) - float(completed[1]["finish_ts"])
            self.assertGreaterEqual(idle_1_to_2, 0.0)
            self.assertLess(idle_1_to_2, 120.0)
            self.assertGreaterEqual(idle_2_to_3, 0.0)
            self.assertLess(idle_2_to_3, 120.0)


if __name__ == "__main__":
    unittest.main()
