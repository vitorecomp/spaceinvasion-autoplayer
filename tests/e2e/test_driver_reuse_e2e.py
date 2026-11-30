"""End-to-end HTTP + bridge + managed-driver tests for persistent ChromeDriver reuse and zero-orphan cleanup."""

from __future__ import annotations

import contextlib
import os
from pathlib import Path
import signal
import sys
import threading
import time
from unittest.mock import patch

import requests
from selenium.webdriver.chrome.service import Service as ChromeService

from backend.core.config import StrategyConfig
from backend.runtime.api.http_server import create_api_server
from backend.runtime.bridge import GameApiBridge
from backend.session.browser import (
    build_chrome_service_managed,
    reap_tracked_driver_procs,
    tracked_driver_proc_count,
)
from backend.session.client import GameBrowserClient
from tests.e2e.harness import FakeClock, FakeDriver, FakeSpaceInvasionServer


class _E2EDriver(FakeDriver):
    """FakeDriver bound to a real managed `ChromeService` child process."""

    def __init__(self, srv: FakeSpaceInvasionServer, svc: object) -> None:
        super().__init__(srv)
        self.service: object = svc
        self.window_handles: list[str] = ["tab-main"]
        self.quit_calls = 0

    def quit(self) -> None:
        self.quit_calls += 1


def _write_exec_shim(path: Path, ready_flag: Path) -> Path:
    path.write_text(
        "\n".join(
            [
                f"#!{sys.executable}",
                "import signal, time",
                "from pathlib import Path",
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)",
                f"Path({str(ready_flag)!r}).write_text('1', encoding='utf-8')",
                "time.sleep(60)",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def test_e2e_http_bridge_reuses_single_managed_driver_auto_reattaches_and_cleans_up_zero_orphans(
    pg_dsn: str,
    tmp_path: Path,
) -> None:
    reap_tracked_driver_procs()
    baseline_procs = tracked_driver_proc_count()

    srv = FakeSpaceInvasionServer(clock=FakeClock())
    spawned_pids: list[int] = []
    drivers: list[_E2EDriver] = []

    def _attach_e2e(**kwargs: object) -> GameBrowserClient:
        idx = len(drivers) + 1
        flag = tmp_path / f"drv_{idx}.flag"
        shim = _write_exec_shim(tmp_path / f"drv_{idx}.py", flag)
        svc = build_chrome_service_managed(str(shim), service_cls=ChromeService)
        svc.port = 19980 + idx
        svc._start_process(str(shim))
        deadline = time.monotonic() + 5.0
        while not flag.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert svc.process is not None
        spawned_pids.append(int(svc.process.pid))
        drv = _E2EDriver(srv, svc)
        drivers.append(drv)
        return GameBrowserClient(
            drv,
            detach_on_close=True,
            min_nav_delay=(0.0, 0.0),
            page_limiter=kwargs.get("page_limiter"),  # type: ignore[arg-type]
        )

    env_file = tmp_path / ".env"
    env_file.write_text("SI_USER=u\nSI_PASS=p\n", encoding="utf-8")
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text("{}\n", encoding="utf-8")
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    bridge = GameApiBridge(
        debug_port=19225,
        env_file=env_file,
        account="e2e-reuse",
        config_path=cfg_path,
        log_dir=None,
        db_path=pg_dsn,
        db_backend="postgres",
        sessions_dir=sessions_dir,
        ensure_session_fn=lambda: None,
        max_limiter_wait=1.0,
        executor_max_limiter_wait=1.0,
    )
    bridge.ctx.strategy_config = StrategyConfig(browser_fresh_login_on_restart=True)
    http_server = create_api_server(bridge, host="127.0.0.1", port=0)
    base_url = f"http://127.0.0.1:{int(http_server.server_port)}"
    server_thread = threading.Thread(target=http_server.serve_forever, daemon=True)
    server_thread.start()
    try:
        pool = bridge.ctx.client_pool
        assert pool is not None
        with (
            patch("backend.session.browser.is_debug_port_open", return_value=True),
            patch.object(GameBrowserClient, "attach", side_effect=_attach_e2e),
        ):
            r_health = requests.get(f"{base_url}/health", timeout=5.0)
            assert r_health.status_code == 200
            assert r_health.json()["in_game"] is True

            r_state = requests.get(f"{base_url}/state?refresh=1&buildings=0", timeout=5.0)
            assert r_state.status_code == 200
            assert r_state.json()["active_planet_id"] == 12476

            r_cmd1 = requests.post(f"{base_url}/command", json={"command": "page_frames"}, timeout=5.0)
            assert r_cmd1.status_code == 200
            assert r_cmd1.json()["ok"] is True

            r_cmd2 = requests.post(f"{base_url}/command", json={"command": "home_check"}, timeout=5.0)
            assert r_cmd2.status_code == 200
            assert r_cmd2.json()["ok"] is True

            assert len(spawned_pids) == 1
            assert pool.attach_count == 1
            assert pool.reuse_count >= 3
            assert tracked_driver_proc_count() == baseline_procs + 1
            # Child survived across short-lived HTTP request worker threads exiting!
            os.kill(spawned_pids[0], 0)

            # Kill the first driver process externally -> next HTTP call auto-reattaches cleanly.
            os.kill(spawned_pids[0], signal.SIGKILL)
            drivers[0].service.process.wait(timeout=5.0)  # type: ignore[attr-defined]

            r_health2 = requests.get(f"{base_url}/health", timeout=5.0)
            assert r_health2.status_code == 200
            assert r_health2.json()["in_game"] is True
            assert len(spawned_pids) == 2
            assert pool.attach_count == 2
            assert pool.reattach_count == 1
            assert tracked_driver_proc_count() == baseline_procs + 1

        http_server.shutdown()
        http_server.server_close()
        server_thread.join(timeout=5.0)
        bridge.close()

        assert tracked_driver_proc_count() == baseline_procs
        for drv in drivers:
            assert drv.quit_calls == 0
        for pid in spawned_pids:
            dead = False
            deadline = time.monotonic() + 2.5
            while time.monotonic() < deadline:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    dead = True
                    break
                time.sleep(0.02)
            assert dead is True, f"Orphan fake chromedriver pid={pid} still alive after close()"
    finally:
        http_server.shutdown()
        http_server.server_close()
        bridge.close()
        for pid in spawned_pids:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        reap_tracked_driver_procs()
