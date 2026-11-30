"""Tests verifying spawned subprocess execution, isolation, cancellation, crashes, and memory bounds."""

from __future__ import annotations

from collections.abc import Iterator
import json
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
_PLANNER_PROC_DB_DSN_ENV = "SPACEINVASION_PLANNER_PROC_DB_DSN"
_SMALL_CO_PARAMS: dict[str, object] = {
    "horizon_years": None,
    "catalogue_grid_size": 32,
    "catalogue_priority_steps": 1,
    "hill_climb_step_sizes": [1],
    "ga_population_size": 4,
    "ga_generations": 2,
}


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
    stdins: list[bytes] = []
    spawned_q: queue.Queue[subprocess.Popen[bytes]] = queue.Queue()
    progress_q: queue.Queue[str] = queue.Queue()

    def _wrapped_popen(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        raw_cmd = args[0] if args else kwargs.get("args", [])
        cmd_list = [str(x) for x in raw_cmd] if isinstance(raw_cmd, (list, tuple)) else [str(raw_cmd)]
        raw_env = kwargs.get("env")
        env_map = {str(k): str(v) for k, v in raw_env.items()} if isinstance(raw_env, dict) else {}
        raw_stdin = kwargs.get("stdin")
        stdin_bytes = b""
        if raw_stdin is not None:
            try:
                pos = raw_stdin.tell()  # type: ignore[attr-defined]
                raw_stdin.seek(0)  # type: ignore[attr-defined]
                stdin_bytes = bytes(raw_stdin.read())  # type: ignore[attr-defined]
                raw_stdin.seek(pos)  # type: ignore[attr-defined]
            except (AttributeError, OSError):
                stdin_bytes = b""
        proc = real_popen(*args, **kwargs)  # type: ignore[call-overload]
        procs.append(proc)
        cmds.append(cmd_list)
        envs.append(env_map)
        stdins.append(stdin_bytes)
        spawned_q.put(proc)
        return proc

    monkeypatch.setattr(subprocess, "Popen", _wrapped_popen)
    yield {
        "procs": procs,
        "cmds": cmds,
        "envs": envs,
        "stdins": stdins,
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
                "params": dict(_SMALL_CO_PARAMS),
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
    tmp_path: Path, pg_dsn: str, tracked_popen: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    started_file, release_file = _install_child_hold_seam(tmp_path, monkeypatch, mode="cpu")
    bridge = _make_bridge(tmp_path, pg_dsn, num_planets=12)
    try:
        resp = bridge.handle_command(
            {
                "command": "config_optimizer_run",
                "sync": False,
                "refresh": False,
                "auto_replan_ai": False,
                "params": dict(_SMALL_CO_PARAMS),
            }
        )
        assert resp["ok"] is True
        spawned_q: queue.Queue[subprocess.Popen[bytes]] = tracked_popen["spawned_q"]  # type: ignore[assignment]
        proc = spawned_q.get(timeout=15.0)
        assert proc.pid != os.getpid()
        _wait_for_child_started(started_file, expected_pid=proc.pid, timeout_s=15.0)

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
        assert concurrent_checks == 3
        assert max(latencies) < 1.0
        release_file.write_text("release\n", encoding="utf-8")
        _join_active_planner_threads(bridge, timeout_s=15.0)
    finally:
        release_file.write_text("release\n", encoding="utf-8")
        bridge.close()


def test_bridge_close_cancels_terminates_and_reaps_child_before_db_close(
    tmp_path: Path, pg_dsn: str, tracked_popen: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    started_file, _release_file = _install_child_hold_seam(tmp_path, monkeypatch, mode="sleep")
    bridge = _make_bridge(tmp_path, pg_dsn, num_planets=12)
    spawned_q: queue.Queue[subprocess.Popen[bytes]] = tracked_popen["spawned_q"]  # type: ignore[assignment]
    resp = bridge.handle_command(
        {
            "command": "config_optimizer_run",
            "sync": False,
            "refresh": False,
            "auto_replan_ai": False,
            "trigger_source": "auto_handoff",
            "params": dict(_SMALL_CO_PARAMS),
        }
    )
    assert resp["ok"] is True
    proc = spawned_q.get(timeout=15.0)
    assert proc.pid != os.getpid()
    _wait_for_child_started(started_file, expected_pid=proc.pid, timeout_s=15.0)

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
    tmp_path: Path, pg_dsn: str, tracked_popen: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    started_file, _release_file = _install_child_hold_seam(tmp_path, monkeypatch, mode="sleep")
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
                "params": dict(_SMALL_CO_PARAMS),
            }
        )
        assert resp["ok"] is True
        proc = spawned_q.get(timeout=15.0)
        _wait_for_child_started(started_file, expected_pid=proc.pid, timeout_s=15.0)
        os.kill(proc.pid, signal.SIGKILL)
        _join_active_planner_threads(bridge, timeout_s=15.0)

        status = bridge.handle_command({"command": "planner_jobs_status"})
        last_job = status["config_optimizer_job"]
        assert last_job["status"] == "error", last_job
        assert "signal 9" in str(last_job["error"]).lower()
        assert "postgres://" not in str(last_job["error"]).lower()
        assert int(bridge.ctx.auto_handoff_consecutive_failures) == 1

        # Clear hold seam before recovery run so the second child runs to completion cleanly.
        monkeypatch.delenv("SI_TEST_CHILD_STARTED_FILE", raising=False)
        monkeypatch.delenv("SI_TEST_CHILD_RELEASE_FILE", raising=False)
        monkeypatch.delenv("SI_TEST_CHILD_HOLD_MODE", raising=False)

        # Bridge stays healthy after child crash.
        recovery = bridge.handle_command(
            {
                "command": "config_optimizer_run",
                "sync": False,
                "refresh": False,
                "auto_replan_ai": False,
                "trigger_source": "auto_handoff",
                "params": dict(_SMALL_CO_PARAMS),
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
                "params": dict(_SMALL_CO_PARAMS),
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
                "params": dict(_SMALL_CO_PARAMS),
            }
        )
        assert co_resp["ok"] is True
        _join_active_planner_threads(mem_bridge, timeout_s=30.0)
        assert len(tracked_popen["procs"]) == 2  # type: ignore[arg-type]
        assert mem_bridge.handle_command({"command": "config_optimizer_get"})["active"]["run_id"] == 1
    finally:
        mem_bridge.close()


_SEAM_SITECUSTOMIZE_CODE = """\
import json
import os

from backend.core import model as _core_model
from backend.db.store import DatabaseStore

_CAPTURE_PATH = os.environ.get("SI_TEST_DSN_CAPTURE", "")
_TARGET_DSN = os.environ.get("SI_TEST_FAKE_DSN", "")
_REAL_DSN = os.environ.get("SI_TEST_REAL_DSN", "")
_ENV_KEY = os.environ.get("SI_TEST_DSN_ENV_KEY", "")
_STARTED_PATH = os.environ.get("SI_TEST_CHILD_STARTED_FILE", "")
_RELEASE_PATH = os.environ.get("SI_TEST_CHILD_RELEASE_FILE", "")
_HOLD_MODE = os.environ.get("SI_TEST_CHILD_HOLD_MODE", "")


def _record(event):
    if not _CAPTURE_PATH:
        return
    with open(_CAPTURE_PATH, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(event) + "\\n")


_orig_gs_from_dict = _core_model.game_state_from_dict


def _wrapped_gs_from_dict(raw):
    _record({"stage": "job_start", "env_present": _ENV_KEY in os.environ, "pid": os.getpid()})
    return _orig_gs_from_dict(raw)


_core_model.game_state_from_dict = _wrapped_gs_from_dict

_orig_from_dsn_cm = DatabaseStore.__dict__["from_dsn"]


@classmethod
def _wrapped_from_dsn(cls, dsn, *args, **kwargs):
    _record({"stage": "from_dsn", "dsn": dsn, "env_present": _ENV_KEY in os.environ, "pid": os.getpid()})
    if _TARGET_DSN and dsn == _TARGET_DSN and _REAL_DSN:
        return _orig_from_dsn_cm.__func__(cls, _REAL_DSN, *args, **kwargs)
    if os.environ.get("SI_TEST_FAIL_ON_FROM_DSN") == "1":
        raise RuntimeError(f"Simulated PG auth/connect failure for {dsn}")
    return _orig_from_dsn_cm.__func__(cls, dsn, *args, **kwargs)


DatabaseStore.from_dsn = _wrapped_from_dsn

if _STARTED_PATH:
    import importlib as _importlib
    import time as _time

    _importlib.import_module("backend.planner.heuristics")
    import backend.planner.config_optimizer as _co_mod

    _orig_run_co = _co_mod.run_config_optimizer

    def _wrapped_run_co(*args, **kwargs):
        tmp_started = f"{_STARTED_PATH}.tmp.{os.getpid()}"
        with open(tmp_started, "w", encoding="utf-8") as fh:
            fh.write(str(os.getpid()))
        os.replace(tmp_started, _STARTED_PATH)
        if _RELEASE_PATH:
            deadline = _time.monotonic() + 15.0
            if _HOLD_MODE == "cpu":
                acc = 0
                while not os.path.exists(_RELEASE_PATH) and _time.monotonic() < deadline:
                    for _ in range(10_000):
                        acc = (acc + 1) & 0xFFFFFFFF
            else:
                while not os.path.exists(_RELEASE_PATH) and _time.monotonic() < deadline:
                    _time.sleep(0.02)
        return _orig_run_co(*args, **kwargs)

    _co_mod.run_config_optimizer = _wrapped_run_co
"""


def _write_child_seam_sitecustomize(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    seam_dir = tmp_path / "child_seam"
    seam_dir.mkdir(parents=True, exist_ok=True)
    (seam_dir / "sitecustomize.py").write_text(_SEAM_SITECUSTOMIZE_CODE, encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", f"{seam_dir}{os.pathsep}{REPO_ROOT_DIR}")
    return seam_dir


def _install_child_hold_seam(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, mode: str) -> tuple[Path, Path]:
    _write_child_seam_sitecustomize(tmp_path, monkeypatch)
    started_file = tmp_path / "child_started.pid"
    release_file = tmp_path / "child_release.flag"
    monkeypatch.setenv("SI_TEST_CHILD_STARTED_FILE", str(started_file))
    monkeypatch.setenv("SI_TEST_CHILD_RELEASE_FILE", str(release_file))
    monkeypatch.setenv("SI_TEST_CHILD_HOLD_MODE", mode)
    return started_file, release_file


def _wait_for_child_started(started_file: Path, *, expected_pid: int, timeout_s: float = 15.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not started_file.is_file():
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Child PID {expected_pid} did not emit started signal at {started_file}")
        time.sleep(0.01)
    assert started_file.read_text(encoding="utf-8").strip() == str(expected_pid)


def _install_child_dsn_seam(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    fake_dsn: str,
    real_pg_dsn: str = "",
    fail_on_from_dsn: bool = False,
) -> Path:
    _write_child_seam_sitecustomize(tmp_path, monkeypatch)
    capture_path = tmp_path / "dsn_capture.jsonl"
    monkeypatch.setenv("SI_TEST_DSN_CAPTURE", str(capture_path))
    monkeypatch.setenv("SI_TEST_FAKE_DSN", fake_dsn)
    monkeypatch.setenv("SI_TEST_REAL_DSN", real_pg_dsn)
    monkeypatch.setenv("SI_TEST_DSN_ENV_KEY", _PLANNER_PROC_DB_DSN_ENV)
    monkeypatch.setenv("SI_TEST_FAIL_ON_FROM_DSN", "1" if fail_on_from_dsn else "0")
    return capture_path


def _patch_bridge_postgres_url(monkeypatch: pytest.MonkeyPatch, bridge: GameApiBridge, dsn: str) -> None:
    assert bridge.ctx.db is not None
    db_obj = bridge.ctx.db
    orig_prop = type(db_obj).postgres_url
    monkeypatch.setattr(
        type(db_obj),
        "postgres_url",
        property(lambda self: dsn if self is db_obj else (orig_prop.fget(self) if orig_prop.fget else "")),
    )


def _read_seam_events(capture_path: Path) -> list[dict[str, object]]:
    if not capture_path.is_file():
        return []
    return [json.loads(line) for line in capture_path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_escaped_pg_password_reaches_child_persistence_via_env_not_request_file(
    tmp_path: Path, pg_dsn: str, tracked_popen: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    escaped_dsn = "postgresql://spaceinvasion:p%40ss%23word%2F1%3A2%253+x@db.example:5433/si"
    capture_path = _install_child_dsn_seam(tmp_path, monkeypatch, fake_dsn=escaped_dsn, real_pg_dsn=pg_dsn)
    bridge = _make_bridge(tmp_path, pg_dsn, num_planets=4)
    _patch_bridge_postgres_url(monkeypatch, bridge, escaped_dsn)
    # Name-override env vars must never alter the DSN forwarded to child persistence.
    monkeypatch.setenv("SPACEINVASION_DB_NAME", "other_ignored_db")
    try:
        resp = bridge.handle_command(
            {
                "command": "config_optimizer_run",
                "sync": False,
                "refresh": False,
                "auto_replan_ai": True,
                "params": dict(_SMALL_CO_PARAMS),
            }
        )
        assert resp["ok"] is True
        _join_active_planner_threads(bridge, timeout_s=60.0)
        assert _PLANNER_PROC_DB_DSN_ENV not in os.environ

        status = bridge.handle_command({"command": "planner_jobs_status"})
        assert status["config_optimizer_job"]["status"] == "completed", status["config_optimizer_job"]
        assert status["ai_planner_job"]["status"] == "completed", status["ai_planner_job"]

        envs: list[dict[str, str]] = tracked_popen["envs"]  # type: ignore[assignment]
        stdins: list[bytes] = tracked_popen["stdins"]  # type: ignore[assignment]
        assert len(envs) == 2 and len(stdins) == 2
        for env in envs:
            assert env.get(_PLANNER_PROC_DB_DSN_ENV) == escaped_dsn
        for stdin_bytes in stdins:
            stdin_text = stdin_bytes.decode("utf-8")
            stdin_obj = json.loads(stdin_text)
            assert "db_dsn" not in stdin_obj
            for secret_tok in ("p%40ss", "p@ss", "%23word", "%253+x", "db.example"):
                assert secret_tok not in stdin_text

        events = _read_seam_events(capture_path)
        job_starts = [ev for ev in events if ev.get("stage") == "job_start"]
        from_dsn_calls = [ev for ev in events if ev.get("stage") == "from_dsn"]
        assert len(job_starts) >= 2
        assert all(ev.get("env_present") is False for ev in job_starts)
        assert len(from_dsn_calls) == 2
        assert [ev.get("dsn") for ev in from_dsn_calls] == [escaped_dsn, escaped_dsn]
        assert all(ev.get("env_present") is False for ev in from_dsn_calls)
        assert bridge.handle_command({"command": "config_optimizer_get"})["active"]["run_id"] >= 1
        assert bridge.handle_command({"command": "ai_planner_get"})["has_plan"] is True
    finally:
        bridge.close()


def test_planner_proc_child_error_redacts_escaped_dsn_and_empty_dsn_clears_env(
    tmp_path: Path, pg_dsn: str, tracked_popen: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    escaped_dsn = "postgresql://spaceinvasion:p%40ss%23word%2F1%3A2%253+x@db.example:5433/si"
    capture_path = _install_child_dsn_seam(tmp_path, monkeypatch, fake_dsn="", fail_on_from_dsn=True)
    bridge = _make_bridge(tmp_path, pg_dsn, num_planets=4)
    _patch_bridge_postgres_url(monkeypatch, bridge, escaped_dsn)
    try:
        resp = bridge.handle_command(
            {
                "command": "config_optimizer_run",
                "sync": False,
                "refresh": False,
                "auto_replan_ai": False,
                "params": dict(_SMALL_CO_PARAMS),
            }
        )
        assert resp["ok"] is True
        _join_active_planner_threads(bridge, timeout_s=45.0)
        job = bridge.handle_command({"command": "planner_jobs_status"})["config_optimizer_job"]
        assert job["status"] == "error", job
        err = str(job.get("error") or "")
        assert "spaceinvasion:***@db.example:5433/si" in err
        for secret_tok in ("p%40ss", "p@ss", "%23word", "%253+x"):
            assert secret_tok not in err
    finally:
        bridge.close()

    # Empty/absent DSN on parent omits/clears child env var and persists inline in memory.
    mem_dir = tmp_path / "mem_empty_dsn"
    mem_dir.mkdir(parents=True, exist_ok=True)
    mem_bridge = _make_bridge(mem_dir, pg_dsn, num_planets=3)
    if mem_bridge.ctx.db is not None:
        mem_bridge.ctx.db.close()
    mem_bridge.ctx.db = None
    mem_bridge.ctx.resolved_postgres_url = ""
    monkeypatch.setenv(_PLANNER_PROC_DB_DSN_ENV, escaped_dsn)
    try:
        before_calls = len([ev for ev in _read_seam_events(capture_path) if ev.get("stage") == "from_dsn"])
        resp2 = mem_bridge.handle_command(
            {
                "command": "config_optimizer_run",
                "sync": False,
                "refresh": False,
                "auto_replan_ai": False,
                "params": dict(_SMALL_CO_PARAMS),
            }
        )
        assert resp2["ok"] is True
        _join_active_planner_threads(mem_bridge, timeout_s=45.0)
        envs: list[dict[str, str]] = tracked_popen["envs"]  # type: ignore[assignment]
        assert _PLANNER_PROC_DB_DSN_ENV not in envs[-1]
        after_calls = len([ev for ev in _read_seam_events(capture_path) if ev.get("stage") == "from_dsn"])
        assert after_calls == before_calls
        assert mem_bridge.handle_command({"command": "config_optimizer_get"})["active"]["run_id"] == 1
    finally:
        mem_bridge.close()
