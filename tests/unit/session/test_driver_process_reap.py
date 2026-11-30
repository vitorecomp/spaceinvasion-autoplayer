"""Hermetic subprocess tests for `si-driver-owner` `PR_SET_PDEATHSIG(SIGKILL)` and bounded reaping."""

from __future__ import annotations

import contextlib
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest
from selenium.webdriver.chrome.service import Service as ChromeService

from backend.session.browser import (
    build_chrome_service_managed,
    close_or_detach_driver,
    reap_tracked_driver_procs,
    tracked_driver_proc_count,
)


def _write_exec_shim(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def test_zero_orphan_pdeathsig_survives_worker_thread_exit_and_dies_on_sigkill(tmp_path: Path) -> None:
    if not sys.platform.startswith("linux"):
        pytest.skip("PR_SET_PDEATHSIG is Linux-specific")
    repo_root = Path(__file__).resolve().parents[3]
    pid_file = tmp_path / "child.pid"
    worker_alive_flag = tmp_path / "worker_done_child_alive.flag"
    shim = _write_exec_shim(
        tmp_path / "fake_driver.py",
        "import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\ntime.sleep(60)\n",
    )
    parent_script = tmp_path / "parent_proc.py"
    parent_script.write_text(
        "\n".join(
            [
                "import threading, time",
                "from pathlib import Path",
                "from selenium.webdriver.chrome.service import Service as ChromeService",
                "from backend.session.browser import build_chrome_service_managed",
                f"shim = {str(shim)!r}",
                "svc = build_chrome_service_managed(shim, service_cls=ChromeService)",
                "def _spawn():",
                "    svc._start_process(shim)",
                "th = threading.Thread(target=_spawn)",
                "th.start()",
                "th.join(timeout=5.0)",
                "time.sleep(0.15)",
                "proc = svc.process",
                "assert proc is not None and proc.poll() is None",
                f"Path({str(pid_file)!r}).write_text(str(proc.pid), encoding='utf-8')",
                f"Path({str(worker_alive_flag)!r}).write_text('alive', encoding='utf-8')",
                "time.sleep(60)",
            ]
        ),
        encoding="utf-8",
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(repo_root) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    parent = subprocess.Popen(
        [sys.executable, str(parent_script)],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    child_pid: int | None = None
    try:
        deadline = time.monotonic() + 5.0
        while not worker_alive_flag.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert worker_alive_flag.exists()
        child_pid = int(pid_file.read_text(encoding="utf-8").strip())
        os.kill(child_pid, 0)

        os.kill(parent.pid, signal.SIGKILL)
        parent.wait(timeout=5.0)

        reap_deadline = time.monotonic() + 2.0
        alive = True
        while time.monotonic() < reap_deadline:
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                alive = False
                break
            time.sleep(0.02)
        assert alive is False, f"Child {child_pid} survived SIGKILL of parent!"
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait(timeout=5.0)
        if child_pid is not None:
            with contextlib.suppress(ProcessLookupError):
                os.kill(child_pid, signal.SIGKILL)


def test_managed_chrome_service_reaps_sigign_child_within_2_5s_and_untracks(tmp_path: Path) -> None:
    reap_tracked_driver_procs()
    before = tracked_driver_proc_count()
    flag = tmp_path / "sigign_ready.flag"
    shim = _write_exec_shim(
        tmp_path / "sigign_driver.py",
        "\n".join(
            [
                "import signal, time",
                "from pathlib import Path",
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)",
                f"Path({str(flag)!r}).write_text('ready', encoding='utf-8')",
                "time.sleep(60)",
            ]
        ),
    )
    svc = build_chrome_service_managed(str(shim), service_cls=ChromeService)
    svc.port = 19991
    svc._start_process(str(shim))
    proc = svc.process
    assert proc is not None
    try:
        deadline = time.monotonic() + 5.0
        while not flag.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert flag.exists()
        assert tracked_driver_proc_count() == before + 1

        fake_drv = SimpleNamespace(service=svc)
        t0 = time.monotonic()
        close_or_detach_driver(fake_drv, keep_running=True)
        elapsed = time.monotonic() - t0
        assert elapsed < 2.5
        assert proc.poll() is not None
        assert tracked_driver_proc_count() == before
        assert reap_tracked_driver_procs() == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)
        reap_tracked_driver_procs()


def test_driver_owner_thread_survives_exceptions_preserving_live_drivers(tmp_path: Path) -> None:
    class CustomOwnerBoom(Exception):
        pass

    class _BoomService(ChromeService):
        def _start_process(self, path: str) -> None:
            _ = path
            raise CustomOwnerBoom("simulated start failure")

    reap_tracked_driver_procs()
    baseline = tracked_driver_proc_count()
    shim = _write_exec_shim(tmp_path / "live_driver.py", "import time\ntime.sleep(60)\n")
    svc1 = build_chrome_service_managed(str(shim), service_cls=ChromeService)
    svc1._start_process(str(shim))
    p_live = svc1.process
    assert p_live is not None and p_live.poll() is None

    svc3_proc = None
    try:
        # Both stdlib/driver exceptions and arbitrary custom Exception subclasses inside
        # si-driver-owner must propagate to the caller without killing the owner thread.
        failing_svc = build_chrome_service_managed(str(shim), service_cls=_BoomService)
        with pytest.raises(CustomOwnerBoom, match="simulated start failure"):
            failing_svc._start_process(str(shim))

        missing_svc = build_chrome_service_managed("/nonexistent_chromedriver_xyz", service_cls=ChromeService)
        with pytest.raises(OSError):
            missing_svc._start_process("/nonexistent_chromedriver_xyz")

        time.sleep(0.15)
        assert p_live.poll() is None, "si-driver-owner died after exception and PR_SET_PDEATHSIG killed live driver!"

        # Subsequent calls on si-driver-owner succeed cleanly without hanging.
        svc3 = build_chrome_service_managed(str(shim), service_cls=ChromeService)
        svc3._start_process(str(shim))
        svc3_proc = svc3.process
        assert svc3_proc is not None and svc3_proc.poll() is None
        assert tracked_driver_proc_count() == baseline + 2
    finally:
        for s in (svc1,):
            s.port = 19992
            close_or_detach_driver(SimpleNamespace(service=s), keep_running=True)
        if svc3_proc is not None and svc3_proc.poll() is None:
            svc3_proc.kill()
            svc3_proc.wait(timeout=5.0)
        reap_tracked_driver_procs()
