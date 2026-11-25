"""Hermetic cold-start E2E test: fresh DB boots autonomous behind colonization gate on a 1-planet account."""

from __future__ import annotations

from pathlib import Path
import threading
from unittest.mock import patch

import requests

from backend.runtime.api.http_server import create_api_server
from backend.runtime.bridge import GameApiBridge
from backend.runtime.commander import CommanderOptions, run_commander_loop
from backend.session.client import GameBrowserClient, PageViewLimiter
from tests.e2e.harness import FakeClock, FakeDriver, FakeSpaceInvasionServer


def test_cold_start_fresh_db_autonomous_1_planet_tutorial_account(pg_dsn: str, tmp_path: Path) -> None:
    clock = FakeClock()
    starter_planets = {
        12476: {
            "planet_id": 12476,
            "name": "Homeworld",
            "coords": "02:380:12",
            "planet_type": "normal",
            "temperature": 24,
            "fields_max": 228,
            "resources": [25_000, 20_000, 15_000, 8_000],
            "storage": [200_000, 200_000, 200_000, 200_000],
            "energy": {"produced": 120, "used": 40},
            "buildings": {"b1": 2, "b3": 1, "b5": 2},
            "ships": {},
            "defense": {},
            "economy_rates": {
                "resource1": 100,
                "resource2": 100,
                "resource3": 100,
                "resource4": 100,
                "resource5": 100,
            },
            "building_queue": [],
            "building_offers": None,
            "ship_offers": None,
        }
    }
    server = FakeSpaceInvasionServer(
        clock=clock,
        speedup_factor=5.0,
        newbie_protection=True,
        account_points=42,
        account_rank=1800,
        planets=starter_planets,
        researches={},
        tutorial={
            "step": 1,
            "total_steps": 11,
            "can_complete": True,
            "tasks": [],
            "reward_text": "5000 Pig iron",
        },
        instant_builds=True,
    )
    driver = FakeDriver(server)
    limiter = PageViewLimiter(min_delay_range=(0.0, 0.0), clock=clock.monotonic, sleeper=clock.sleep)

    def _client_factory(_port: int) -> GameBrowserClient:
        return GameBrowserClient(
            driver,
            detach_on_close=True,
            min_nav_delay=(0.0, 0.0),
            timeout=5.0,
            page_limiter=limiter,
            max_limiter_wait=None,
        )

    bridge = GameApiBridge(
        debug_port=0,
        config_path=None,
        db_path=pg_dsn,
        log_dir=tmp_path / "logs",
        page_limiter=limiter,
        executor_max_limiter_wait=None,
        client_factory=_client_factory,
        ensure_session_fn=lambda: None,
    )
    bridge.ctx.live_executor.action_delay_range = (0.0, 0.0)
    bridge.ctx.dry_executor.action_delay_range = (0.0, 0.0)

    http_server = create_api_server(bridge, host="127.0.0.1", port=0)
    port = int(http_server.server_address[1])
    base_url = f"http://127.0.0.1:{port}"
    srv_thread = threading.Thread(target=http_server.serve_forever, kwargs={"poll_interval": 0.002}, daemon=True)
    srv_thread.start()

    try:
        with patch.object(bridge.ctx, "is_browser_port_open", return_value=True):
            # Zero operator update_config / apply_profile commands: commander runs purely from fresh DB state.
            opts = CommanderOptions(
                api_url=base_url,
                live=True,
                loop=True,
                interval=0.0,
                max_ticks=3,
                max_actions=2,
                config=None,
                log_dir=tmp_path / "cmd_logs",
            )
            rc = run_commander_loop(
                opts,
                jitter_fn=lambda _a, _b: 0.0,
                sleep_fn=clock.sleep,
                monotonic_fn=clock.monotonic,
            )
        assert rc == 0

        resp = requests.get(f"{base_url}/dashboard?refresh=0", timeout=10.0)
        resp.raise_for_status()
        dash = resp.json()
        assert dash["ok"] is True
        assert dash["config"]["autonomy_profile"] == "autonomous"
        assert dash["config"]["planner_mode"] == "ai_planner"
        assert dash["effective_planner_mode"] == "priority"
        assert dash["live_ai_unlocked"] is False

        executed_kinds = [entry["action"] for entry in server.action_log]
        assert "claim_tutorial" in executed_kinds, f"Expected tutorial claim in {server.action_log}"
        assert "build" in executed_kinds, f"Expected starter build in {server.action_log}"
    finally:
        http_server.shutdown()
        http_server.server_close()
        srv_thread.join(timeout=2.0)
        bridge.close()


class _FightClearingServer(FakeSpaceInvasionServer):
    """Fake server that marks Step 6 fight complete as soon as an ATTACK mission launches."""

    def _handle_fleet_launch(self, ap: dict, form_data: dict, sq_amp: str) -> tuple[str, str]:
        out_url, html = super()._handle_fleet_launch(ap, form_data, sq_amp)
        if self.launched_fleets and self.launched_fleets[-1].get("mission") == "1" and self.tutorial:
            self.tutorial["can_complete"] = True
            self.tutorial["tasks"] = [
                {"description": "<table><tr><td>Have a successful fight</td><td>1 / 1</td></tr></table>"}
            ]
        return out_url, html


def test_cold_start_fight_step_clears_and_builds_continue_concurrently(pg_dsn: str, tmp_path: Path) -> None:
    clock = FakeClock()
    starter_planets = {
        12476: {
            "planet_id": 12476,
            "name": "Homeworld",
            "coords": "02:380:12",
            "planet_type": "normal",
            "temperature": 24,
            "fields_max": 228,
            "resources": [120_000, 120_000, 120_000, 60_000],
            "storage": [500_000, 500_000, 500_000, 500_000],
            "energy": {"produced": 1200, "used": 450},
            "buildings": {"b1": 6, "b2": 6, "b3": 5, "b4": 4, "b5": 9, "b7": 3, "b8": 3, "b9": 1},
            "ships": {},
            "defense": {},
            "economy_rates": {"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100, "resource5": 100},
            "building_queue": [],
            "building_offers": None,
            "ship_offers": None,
        }
    }
    server = _FightClearingServer(
        clock=clock,
        speedup_factor=5.0,
        newbie_protection=True,
        account_points=420,
        account_rank=1500,
        planets=starter_planets,
        researches={"r1": 0, "r2": 1, "r3": 2, "r4": 1, "r5": 0, "r7": 0},
        tutorial={
            "step": 6,
            "total_steps": 11,
            "can_complete": False,
            "tasks": [
                {
                    "description": (
                        "<table><tr><td>Build a Small transport</td><td>0 / 2</td></tr>"
                        "<tr><td>Have a successful fight</td><td>0 / 1</td></tr></table>"
                    )
                }
            ],
            "reward_text": "10000 Pig iron",
        },
        instant_builds=True,
    )
    driver = FakeDriver(server)
    limiter = PageViewLimiter(min_delay_range=(0.0, 0.0), clock=clock.monotonic, sleeper=clock.sleep)

    def _client_factory(_port: int) -> GameBrowserClient:
        return GameBrowserClient(
            driver,
            detach_on_close=True,
            min_nav_delay=(0.0, 0.0),
            timeout=5.0,
            page_limiter=limiter,
            max_limiter_wait=None,
        )

    bridge = GameApiBridge(
        debug_port=0,
        config_path=None,
        db_path=pg_dsn,
        log_dir=tmp_path / "logs",
        page_limiter=limiter,
        executor_max_limiter_wait=None,
        client_factory=_client_factory,
        ensure_session_fn=lambda: None,
    )
    bridge.ctx.live_executor.action_delay_range = (0.0, 0.0)
    bridge.ctx.dry_executor.action_delay_range = (0.0, 0.0)

    http_server = create_api_server(bridge, host="127.0.0.1", port=0)
    port = int(http_server.server_address[1])
    base_url = f"http://127.0.0.1:{port}"
    srv_thread = threading.Thread(target=http_server.serve_forever, kwargs={"poll_interval": 0.002}, daemon=True)
    srv_thread.start()

    try:
        with patch.object(bridge.ctx, "is_browser_port_open", return_value=True):
            opts = CommanderOptions(
                api_url=base_url,
                live=True,
                loop=True,
                interval=0.0,
                max_ticks=6,
                max_actions=5,
                config=None,
                log_dir=tmp_path / "cmd_logs",
            )
            rc = run_commander_loop(
                opts,
                jitter_fn=lambda _a, _b: 0.0,
                sleep_fn=clock.sleep,
                monotonic_fn=clock.monotonic,
            )
        assert rc == 0
        actions_seen = [entry["action"] for entry in server.action_log]
        assert "build_ship" in actions_seen, f"Expected first ship built in {server.action_log}"
        assert "build" in actions_seen, f"Expected economy/unlock builds concurrently in {server.action_log}"
        research_rids = [entry["rid"] for entry in server.action_log if entry["action"] == "research"]
        assert 4 in research_rids and all(rid == 4 for rid in research_rids), (
            f"Expected only Rocket engine (r4) researched pre-colony, got {server.action_log}"
        )
        attacks = [f for f in server.launched_fleets if f.get("mission") == "1"]
        assert attacks, f"Expected live tutorial ATTACK dispatch in {server.launched_fleets}"
        assert "claim_tutorial" in actions_seen, f"Expected fight tutorial step cleared in {server.action_log}"
    finally:
        http_server.shutdown()
        http_server.server_close()
        srv_thread.join(timeout=2.0)
        bridge.close()
