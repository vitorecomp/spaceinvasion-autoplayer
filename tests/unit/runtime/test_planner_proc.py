"""Tests verifying spawned subprocess execution, isolation, cancellation, crashes, and memory bounds."""

from __future__ import annotations

from collections.abc import Iterator
import os
from pathlib import Path
import queue
import signal
import subprocess
import sys
import time

import pytest

from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.db.store import DatabaseStore
from backend.runtime.bridge.bridge import GameApiBridge

REPO_ROOT_DIR = Path(__file__).resolve().parents[3]


def _make_empire_state(num_planets: int = 4) -> GameState:
    planets: list[PlanetState] = []
    for idx in range(num_planets):
        pid = 1000 + idx
        planets.append(
            PlanetState(
                planet_id=pid,
                name=f"Colony-{idx + 1}",
                coords=f"1:{10 + idx}:{4 + (idx % 9)}",
                planet_type="normal",
                temperature=35 - idx * 5,
                fields_used=45,
                fields_max=220,
                resources=Resources(pig_iron=80_000, metal=40_000, kryptonite=50_000, spice=30_000),
                storage=Resources(pig_iron=500_000, metal=500_000, kryptonite=500_000, spice=500_000),
                energy=EnergyBalance(produced=4000, used=1200),
                buildings={
                    "b1": 14,
                    "b2": 8,
                    "b3": 12,
                    "b4": 10,
                    "b5": 8,
                    "b6": 12,
                    "b7": 8,
                    "b8": 9 if idx == 0 else 0,
                    "b9": 6,
                    "b11": 4,
                    "b12": 4,
                    "b13": 4,
                    "b14": 4,
                },
            )
        )
    return GameState(
        universe_id=1,
        user_id=42,
        nickname="tester",
        timestamp=time.time(),
        planets=tuple(planets),
        active_planet_id=1000,
        researches={
            "r1": 10,
            "r2": 8,
            "r3": 6,
        },
        speedup_factor=1.0,
    )


def _make_bridge(tmp_path: Path, pg_dsn: str, *, num_planets: int = 4) -> GameApiBridge:
    bridge = GameApiBridge(
        debug_port=1,
        env_file=tmp_path / ".env",
        config_path=tmp_path / "strategy_config.json",
        log_dir=tmp_path / "logs",
        db_url=pg_dsn,
        client_factory=lambda: None,  # type: ignore[arg-type,return-value]
        ensure_session_fn=lambda: None,
    )
    bridge.state_cache.record_state(_make_empire_state(num_planets=num_planets))
    return bridge


def _join_active_planner_threads(bridge: GameApiBridge, *, timeout_s: float = 45.0) -> None:
    deadline = time.monotonic() + timeout_s
    while True:
        with bridge.ctx.planner_jobs_lock:
            threads = [t for t in bridge.ctx.planner_threads.values() if t.is_alive()]
        if not threads:
            return
        rem = deadline - time.monotonic()
        if rem <= 0.0:
            raise TimeoutError("Timed out waiting for background planner watcher threads.")
        threads[0].join(timeout=rem)


@pytest.fixture()
def tracked_popen(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, object]]:
    real_popen = subprocess.Popen
    procs: list[subprocess.Popen[bytes]] = []
    cmds: list[list[str]] = []
    envs: list[dict[str, str]] = []
    spawned_q: queue.Queue[subprocess.Popen[bytes]] = queue.Queue()
    progress_q: queue.Queue[str] = queue.Queue()

    def _wrapped_popen(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        raw_cmd = args[0] if args else kwargs.get("args", [])
        cmd_list = [str(x) for x in raw_cmd] if isinstance(raw_cmd, (list, tuple)) else [str(raw_cmd)]
        raw_env = kwargs.get("env")
        env_map = {str(k): str(v) for k, v in raw_env.items()} if isinstance(raw_env, dict) else {}
        proc = real_popen(*args, **kwargs)  # type: ignore[call-overload]
        procs.append(proc)
        cmds.append(cmd_list)
        envs.append(env_map)
        spawned_q.put(proc)
        return proc

    monkeypatch.setattr(subprocess, "Popen", _wrapped_popen)
    yield {
        "procs": procs,
        "cmds": cmds,
        "envs": envs,
        "spawned_q": spawned_q,
        "progress_q": progress_q,
    }


def test_co_and_ai_run_in_spawned_children_and_persist_via_postgres(
    tmp_path: Path, pg_dsn: str, tracked_popen: dict[str, object]
) -> None:
    bridge = _make_bridge(tmp_path, pg_dsn, num_planets=4)
    try:
        resp = bridge.handle_command(
            {
                "command": "config_optimizer_run",
                "sync": False,
                "refresh": False,
                "auto_replan_ai": True,
                "params": {"catalogue_grid_size": 250, "ga_population_size": 8, "ga_generations": 5},
            }
        )
        assert resp["ok"] is True
        assert resp["job"]["status"] in ("queued", "running")
        _join_active_planner_threads(bridge, timeout_s=60.0)

        procs: list[subprocess.Popen[bytes]] = tracked_popen["procs"]  # type: ignore[assignment]
        cmds: list[list[str]] = tracked_popen["cmds"]  # type: ignore[assignment]
        envs: list[dict[str, str]] = tracked_popen["envs"]  # type: ignore[assignment]
        assert len(procs) == 2
        assert all(p.pid != os.getpid() for p in procs)
        assert all(p.poll() == 0 for p in procs)
        assert all("backend.runtime.planner_proc_worker" in cmd for cmd in cmds)
        for env in envs:
            assert env.get("OMP_NUM_THREADS") == "1"
            assert env.get("OPENBLAS_NUM_THREADS") == "1"
            assert env.get("MKL_NUM_THREADS") == "1"
            assert env.get("NUMEXPR_NUM_THREADS") == "1"
            assert env.get("MALLOC_ARENA_MAX") == "2"

        status = bridge.handle_command({"command": "planner_jobs_status"})
        assert status["config_optimizer_job"]["status"] == "completed", status["config_optimizer_job"]
        assert status["ai_planner_job"]["status"] == "completed", status["ai_planner_job"]

        # Verify persistence happened through PostgreSQL and parent caches refreshed cleanly.
        verify_store = DatabaseStore.from_dsn(pg_dsn, pool_size=1, max_overflow=0, pool_pre_ping=False)
        try:
            with verify_store.repositories() as repos:
                active_co = repos.planner_runs.get_active_config_optimizer()
                active_ai = repos.planner_runs.get_active_ai_planner()
            assert active_co is not None and active_co.run_id is not None
            assert active_ai is not None and active_ai.run_id is not None
            assert active_ai.config_run_id == active_co.run_id
        finally:
            verify_store.close()

        co_get = bridge.handle_command({"command": "config_optimizer_get"})
        ai_get = bridge.handle_command({"command": "ai_planner_get"})
        assert co_get["active"]["run_id"] >= 1
        assert ai_get["has_plan"] is True
        assert ai_get["runs"][0]["id"] >= 1
        assert ai_get["runs"][0]["config_run_id"] == co_get["active"]["run_id"]
        plan_resp = bridge.handle_command({"command": "plan", "refresh": False})
        assert plan_resp["ok"] is True
    finally:
        bridge.close()


def test_plan_responds_quickly_while_child_runs_cpu_bound_planner(
    tmp_path: Path, pg_dsn: str, tracked_popen: dict[str, object]
) -> None:
    bridge = _make_bridge(tmp_path, pg_dsn, num_planets=12)
    try:
        resp = bridge.handle_command(
            {
                "command": "config_optimizer_run",
                "sync": False,
                "refresh": False,
                "auto_replan_ai": False,
                "params": {"catalogue_grid_size": 6000, "ga_population_size": 60, "ga_generations": 35},
            }
        )
        assert resp["ok"] is True
        spawned_q: queue.Queue[subprocess.Popen[bytes]] = tracked_popen["spawned_q"]  # type: ignore[assignment]
        proc = spawned_q.get(timeout=15.0)
        assert proc.pid != os.getpid()

        # Verify concurrent `plan` calls answer quickly while the child holds 100% CPU in its own GIL.
        latencies: list[float] = []
        concurrent_checks = 0
        for _ in range(3):
            t0 = time.monotonic()
            plan_resp = bridge.handle_command({"command": "plan", "refresh": False})
            dt = time.monotonic() - t0
            assert plan_resp["ok"] is True
            latencies.append(dt)
            if proc.poll() is None:
                concurrent_checks += 1
        assert concurrent_checks >= 1
        assert max(latencies) < 1.0
    finally:
        bridge.close()


def test_bridge_close_cancels_terminates_and_reaps_child_before_db_close(
    tmp_path: Path, pg_dsn: str, tracked_popen: dict[str, object]
) -> None:
    bridge = _make_bridge(tmp_path, pg_dsn, num_planets=12)
    spawned_q: queue.Queue[subprocess.Popen[bytes]] = tracked_popen["spawned_q"]  # type: ignore[assignment]
    resp = bridge.handle_command(
        {
            "command": "config_optimizer_run",
            "sync": False,
            "refresh": False,
            "auto_replan_ai": False,
            "trigger_source": "auto_handoff",
            "params": {"catalogue_grid_size": 10000, "ga_population_size": 80, "ga_generations": 40},
        }
    )
    assert resp["ok"] is True
    proc = spawned_q.get(timeout=15.0)
    assert proc.pid != os.getpid()

    t0 = time.monotonic()
    bridge.close()
    elapsed = time.monotonic() - t0
    assert elapsed < 8.0
    assert bridge.ctx.planner_closed is True
    assert proc.poll() is not None
    with pytest.raises(ChildProcessError):
        os.waitpid(proc.pid, os.WNOHANG)
    assert all(not t.is_alive() for t in bridge.ctx.planner_threads.values())
    assert int(bridge.ctx.auto_handoff_consecutive_failures) == 0

    verify_store = DatabaseStore.from_dsn(pg_dsn, pool_size=1, max_overflow=0, pool_pre_ping=False)
    try:
        with verify_store.repositories() as repos:
            assert repos.planner_runs.get_active_config_optimizer() is None
    finally:
        verify_store.close()


def test_crashed_child_process_reports_clean_failure_and_backoff(
    tmp_path: Path, pg_dsn: str, tracked_popen: dict[str, object]
) -> None:
    bridge = _make_bridge(tmp_path, pg_dsn, num_planets=10)
    try:
        spawned_q: queue.Queue[subprocess.Popen[bytes]] = tracked_popen["spawned_q"]  # type: ignore[assignment]
        resp = bridge.handle_command(
            {
                "command": "config_optimizer_run",
                "sync": False,
                "refresh": False,
                "auto_replan_ai": False,
                "trigger_source": "auto_handoff",
                "params": {"catalogue_grid_size": 8000, "ga_population_size": 60, "ga_generations": 30},
            }
        )
        assert resp["ok"] is True
        proc = spawned_q.get(timeout=15.0)
        os.kill(proc.pid, signal.SIGKILL)
        _join_active_planner_threads(bridge, timeout_s=15.0)

        status = bridge.handle_command({"command": "planner_jobs_status"})
        last_job = status["config_optimizer_job"]
        assert last_job["status"] == "error", last_job
        assert "signal 9" in str(last_job["error"]).lower()
        assert "postgres://" not in str(last_job["error"]).lower()
        assert int(bridge.ctx.auto_handoff_consecutive_failures) == 1

        # Bridge stays healthy after child crash.
        recovery = bridge.handle_command(
            {
                "command": "config_optimizer_run",
                "sync": False,
                "refresh": False,
                "auto_replan_ai": False,
                "trigger_source": "auto_handoff",
                "params": {"catalogue_grid_size": 150, "ga_population_size": 6, "ga_generations": 3},
            }
        )
        assert recovery["ok"] is True
        _join_active_planner_threads(bridge, timeout_s=30.0)
        rec_job = bridge.handle_command({"command": "planner_jobs_status"})["config_optimizer_job"]
        assert rec_job["status"] == "completed", rec_job
        assert int(bridge.ctx.auto_handoff_consecutive_failures) == 0
    finally:
        bridge.close()


def test_child_memory_bound_is_applied_and_tight_limit_fails_cleanly(
    tmp_path: Path, pg_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Verify RLIMIT_AS is capped inside a subprocess running the real worker helper.
    probe_cmd = [
        sys.executable,
        "-c",
        (
            "import resource; "
            "from backend.runtime.planner_proc_worker import apply_child_memory_limit; "
            "apply_child_memory_limit(1536); "
            "soft, hard = resource.getrlimit(resource.RLIMIT_AS); "
            "assert soft <= 1536 * 1024 * 1024 and hard <= 1536 * 1024 * 1024"
        ),
    ]
    probe = subprocess.run(probe_cmd, cwd=str(REPO_ROOT_DIR), capture_output=True, text=True, check=False)
    assert probe.returncode == 0, probe.stderr

    # Verify a tight child limit aborts cleanly inside the subprocess without crashing the parent bridge.
    monkeypatch.setenv("SPACEINVASION_PLANNER_MAX_MEM_MB", "16")
    bridge = _make_bridge(tmp_path, pg_dsn, num_planets=4)
    try:
        resp = bridge.handle_command(
            {
                "command": "config_optimizer_run",
                "sync": False,
                "refresh": False,
                "auto_replan_ai": False,
                "params": {"catalogue_grid_size": 150, "ga_population_size": 6, "ga_generations": 3},
            }
        )
        assert resp["ok"] is True
        _join_active_planner_threads(bridge, timeout_s=20.0)
        last_job = bridge.handle_command({"command": "planner_jobs_status"})["config_optimizer_job"]
        assert last_job["status"] == "error", last_job
        assert str(last_job["error"]).strip() != ""
    finally:
        bridge.close()


def test_ai_bootstrap_and_memory_fallback_run_in_spawned_child(
    tmp_path: Path, pg_dsn: str, tracked_popen: dict[str, object]
) -> None:
    # PG-backed standalone `ai_planner_run` with CO auto-bootstrap in child.
    bridge = _make_bridge(tmp_path, pg_dsn, num_planets=3)
    try:
        resp = bridge.handle_command(
            {
                "command": "ai_planner_run",
                "sync": False,
                "refresh": False,
                "auto_run_config_if_missing": True,
                "params": {"ga_generations": 2, "ga_population_size": 4, "max_weeks": 2},
            }
        )
        assert resp["ok"] is True
        _join_active_planner_threads(bridge, timeout_s=45.0)
        procs: list[subprocess.Popen[bytes]] = tracked_popen["procs"]  # type: ignore[assignment]
        assert len(procs) == 1
        assert procs[0].pid != os.getpid()
        ai_job = bridge.handle_command({"command": "planner_jobs_status"})["ai_planner_job"]
        assert ai_job["status"] == "completed", ai_job
        co_get = bridge.handle_command({"command": "config_optimizer_get"})
        assert co_get["active"]["run_id"] >= 1
        ai_get = bridge.handle_command({"command": "ai_planner_get"})
        assert ai_get["has_plan"] is True
        assert ai_get["runs"][0]["id"] >= 1
        assert ai_get["runs"][0]["config_run_id"] == co_get["active"]["run_id"]
    finally:
        bridge.close()

    # Memory-only fallback (`ctx.db is None`) still runs in child and persists in parent memory.
    mem_dir = tmp_path / "mem"
    mem_dir.mkdir(parents=True, exist_ok=True)
    mem_bridge = _make_bridge(mem_dir, pg_dsn, num_planets=3)
    if mem_bridge.ctx.db is not None:
        mem_bridge.ctx.db.close()
    mem_bridge.ctx.db = None
    mem_bridge.ctx.resolved_postgres_url = ""
    try:
        co_resp = mem_bridge.handle_command(
            {
                "command": "config_optimizer_run",
                "sync": False,
                "refresh": False,
                "auto_replan_ai": False,
                "params": {"catalogue_grid_size": 120, "ga_population_size": 6, "ga_generations": 3},
            }
        )
        assert co_resp["ok"] is True
        _join_active_planner_threads(mem_bridge, timeout_s=30.0)
        assert len(tracked_popen["procs"]) == 2  # type: ignore[arg-type]
        assert mem_bridge.handle_command({"command": "config_optimizer_get"})["active"]["run_id"] == 1
    finally:
        mem_bridge.close()
