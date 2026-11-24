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
