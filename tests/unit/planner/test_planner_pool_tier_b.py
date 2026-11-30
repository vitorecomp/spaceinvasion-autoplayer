"""Hermetic tests for Tier-B multi-core AI-Planner & Config Optimizer worker pools (parity, caps, zero orphans)."""

from __future__ import annotations

from collections.abc import Mapping
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest

from backend.core.model import EnergyBalance, GameState, PlanetState, Resources, game_state_to_dict
from backend.planner.ai import run_ai_planner
from backend.planner.config_optimizer import run_config_optimizer
from backend.planner.parallel import (
    DEFAULT_MAX_PLANNER_WORKERS,
    IN_PLANNER_WORKER_ENV,
    PLANNER_WORKERS_ENV,
    is_monotonic_clock_patched,
    open_planner_pool,
    resolve_planner_workers,
)
from tests.goldens.scenarios import AI_PLANNER_PARAMS, STATES, ai_target_config

REPO_ROOT = Path(__file__).resolve().parents[3]


def _make_empire_state(num_planets: int = 4) -> GameState:
    planets: list[PlanetState] = []
    for idx in range(num_planets):
        planets.append(
            PlanetState(
                planet_id=1000 + idx,
                name=f"Colony-{idx + 1}",
                coords=f"1:{10 + idx * 3}:{4 + (idx % 9)}",
                planet_type="normal",
                temperature=35 - idx * 8,
                fields_used=45,
                fields_max=240,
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
        timestamp=1_796_000_000.0,
        planets=tuple(planets),
        active_planet_id=1000,
        researches={"r1": 10, "r2": 8, "r3": 6},
        speedup_factor=1.0,
    )


def _strip_timing_fields(payload: Mapping[str, object]) -> dict[str, object]:
    out = dict(payload)
    out.pop("elapsed_ms", None)
    out.pop("generated_at", None)
    out.pop("config_generated_at", None)
    raw_summary = out.get("summary")
    if isinstance(raw_summary, Mapping):
        clean_sum = dict(raw_summary)
        clean_sum.pop("elapsed_ms", None)
        out["summary"] = clean_sum
    return out


def _is_pid_alive(pid: int) -> bool:
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def test_resolve_planner_workers_defaults_caps_and_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hermetic pytest defaults to 1; production scales up to 16 on 128 cores; nested workers stay 1."""
    monkeypatch.delenv(PLANNER_WORKERS_ENV, raising=False)
    monkeypatch.delenv(IN_PLANNER_WORKER_ENV, raising=False)
    # Inside pytest with no override -> 1 worker (hermetic safety).
    assert resolve_planner_workers() == 1

    # Explicit env override wins inside pytest, clamped to [1, 32].
    monkeypatch.setenv(PLANNER_WORKERS_ENV, "4")
    assert resolve_planner_workers() == 4
    monkeypatch.setenv(PLANNER_WORKERS_ENV, "99")
    assert resolve_planner_workers() == 32
    monkeypatch.setenv(PLANNER_WORKERS_ENV, "0")
    assert resolve_planner_workers() == 1

    # Inside a worker process, nesting is always prevented even if requested/env > 1.
    monkeypatch.setenv(IN_PLANNER_WORKER_ENV, "1")
    monkeypatch.setenv(PLANNER_WORKERS_ENV, "16")
    assert resolve_planner_workers() == 1
    assert resolve_planner_workers(requested=8) == 1

    # Outside pytest (clean python subprocess), verify production default matches min(16, max(2, cpus // 8)).
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("PYTEST_CURRENT_TEST", PLANNER_WORKERS_ENV, IN_PLANNER_WORKER_ENV)
    }
    clean_env["PYTHONPATH"] = str(REPO_ROOT)
    out = subprocess.check_output(
        [
            sys.executable,
            "-c",
            "from backend.planner.parallel import resolve_planner_workers; print(resolve_planner_workers())",
        ],
        env=clean_env,
        cwd=str(REPO_ROOT),
        text=True,
        timeout=15.0,
    ).strip()
    cpus = os.cpu_count() or 1
    expected = 1 if cpus <= 1 else min(DEFAULT_MAX_PLANNER_WORKERS, max(2, cpus // 8))
    assert int(out) == expected


def test_ai_planner_bit_exact_parity_single_vs_multi_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """AI-Planner baseline + GA tuning produces bit-exact outputs for 1 vs 4 workers with fixed seed."""
    state = _make_empire_state(num_planets=4)
    monkeypatch.setenv(PLANNER_WORKERS_ENV, "1")
    target_cfg = run_config_optimizer(
        state,
        params={
            "horizon_years": None,
            "catalogue_grid_size": 32,
            "catalogue_priority_steps": 1,
            "hill_climb_step_sizes": [1],
            "ga_population_size": 6,
            "ga_generations": 2,
            "random_seed": 17,
        },
    )
    ai_params: dict[str, object] = {
        "reward_weeks": 4,
        "ga_population_size": 8,
        "ga_generations": 3,
        "ga_random_seed": 20261117,
        "search_tolerance": 0.0,
    }
    monkeypatch.setenv(PLANNER_WORKERS_ENV, "1")
    res_1 = run_ai_planner(state, target_cfg, params=ai_params)

    monkeypatch.setenv(PLANNER_WORKERS_ENV, "4")
    res_4 = run_ai_planner(state, target_cfg, params=ai_params)

    assert _strip_timing_fields(res_1) == _strip_timing_fields(res_4)
    search_1 = res_1.get("search")
    assert isinstance(search_1, Mapping)
    assert search_1.get("genetic_algorithm_ran") is True


def test_config_optimizer_steady_and_horizon_bit_exact_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both steady-state catalogue search and Horizon Stage-1+Stage-2 search are bit-exact for 1 vs 4 workers."""
    state = _make_empire_state(num_planets=4)

    steady_params: dict[str, object] = {
        "horizon_years": None,
        "catalogue_grid_size": 256,
        "catalogue_priority_steps": 2,
        "hill_climb_step_sizes": [1, 2],
        "ga_population_size": 12,
        "ga_generations": 4,
        "random_seed": 42,
    }
    monkeypatch.setenv(PLANNER_WORKERS_ENV, "1")
    steady_1 = run_config_optimizer(state, params=steady_params)
    monkeypatch.setenv(PLANNER_WORKERS_ENV, "4")
    steady_4 = run_config_optimizer(state, params=steady_params)
    assert _strip_timing_fields(steady_1) == _strip_timing_fields(steady_4)

    horizon_params: dict[str, object] = {
        "horizon_years": 2,
        "horizon_objective": "net_ships",
    }
    monkeypatch.setenv(PLANNER_WORKERS_ENV, "1")
    hor_1 = run_config_optimizer(state, params=horizon_params)
    monkeypatch.setenv(PLANNER_WORKERS_ENV, "4")
    hor_4 = run_config_optimizer(state, params=horizon_params)
    assert _strip_timing_fields(hor_1) == _strip_timing_fields(hor_4)


def test_sigkill_coordinator_leaves_zero_orphan_pool_workers() -> None:
    """Hard SIGKILL (`kill -9`) on the pool coordinator leaves zero surviving worker processes."""
    child_code = (
        "import json, os, sys, time\n"
        "from backend.planner.parallel import open_planner_pool\n"
        "def main():\n"
        "    with open_planner_pool(4, preload=()) as pool:\n"
        "        assert pool is not None\n"
        "        # Touch all 4 workers with a short sleep so each worker PID is active in the OS\n"
        "        pool.map(time.sleep, [0.05] * 4)\n"
        "        # Collect live child PIDs from /proc/<pid>/task/*/children recursively\n"
        "        def _descendants(root):\n"
        "            seen, stack = set(), [root]\n"
        "            while stack:\n"
        "                cur = stack.pop()\n"
        "                try:\n"
        "                    for tid in os.listdir(f'/proc/{cur}/task'):\n"
        "                        raw = open(f'/proc/{cur}/task/{tid}/children', encoding='utf-8').read().split()\n"
        "                        for tok in raw:\n"
        "                            cp = int(tok)\n"
        "                            if cp not in seen:\n"
        "                                seen.add(cp)\n"
        "                                stack.append(cp)\n"
        "                except OSError:\n"
        "                    pass\n"
        "            return sorted(seen)\n"
        "        desc = _descendants(os.getpid())\n"
        "        sys.stdout.write(json.dumps({'coord': os.getpid(), 'desc': desc}) + '\\n')\n"
        "        sys.stdout.flush()\n"
        "        pool.map(time.sleep, [30.0] * 4)\n"
        "if __name__ == '__main__':\n"
        "    main()\n"
    )
    env = {
        **os.environ,
        "PYTHONPATH": str(REPO_ROOT),
        "OMP_NUM_THREADS": "1",
        "OPENBLAS_NUM_THREADS": "1",
        "MALLOC_ARENA_MAX": "2",
    }
    proc = subprocess.Popen(
        [sys.executable, "-c", child_code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(REPO_ROOT),
        env=env,
        text=True,
    )
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline()
        assert line, f"Coordinator exited prematurely: {proc.stderr.read() if proc.stderr else ''}"
        info = json.loads(line)
        desc_pids = [int(p) for p in info["desc"]]
        assert len(desc_pids) >= 4, f"Expected >=4 forkserver/worker descendants, got {desc_pids}"

        # Hard kill coordinator with SIGKILL; PR_SET_PDEATHSIG + watchdog must reap all descendants!
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5.0)

        deadline = time.monotonic() + 3.0
        alive = [p for p in desc_pids if _is_pid_alive(p)]
        while alive and time.monotonic() < deadline:
            time.sleep(0.05)
            alive = [p for p in desc_pids if _is_pid_alive(p)]
        assert alive == [], f"Orphan worker PIDs survived SIGKILL of coordinator: {alive}"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)


def test_planner_proc_worker_cancels_multi_worker_pool_promptly() -> None:
    """Closing `cancel_fd` on `planner_proc_worker.py` aborts active 4-worker AI GA inside 1.5 s."""
    state = _make_empire_state(num_planets=4)
    target_cfg = run_config_optimizer(
        state,
        params={
            "horizon_years": None,
            "catalogue_grid_size": 32,
            "catalogue_priority_steps": 1,
            "hill_climb_step_sizes": [1],
            "ga_population_size": 6,
            "ga_generations": 2,
            "random_seed": 17,
        },
    )
    req = {
        "kind": "ai_planner",
        "state": game_state_to_dict(state),
        "target_config": target_cfg,
        "config_run_id": 1,
        "bootstrap_co_params": None,
        "uni_max": {},
        "reserved_floors": {},
        "cfg": {},
        "base_params": {
            "reward_weeks": 26,
            "ga_population_size": 16,
            "ga_generations": 30,
            "ga_random_seed": 20261117,
            "search_tolerance": 0.0,
        },
        "persisted_params": {},
        "raid_rows": [],
        "message_rows": [],
        "realized_loot": None,
        "trigger_source": "test_cancel",
    }
    res_r, res_w = os.pipe()
    cancel_r, cancel_w = os.pipe()
    env = {
        **os.environ,
        "PYTHONPATH": str(REPO_ROOT),
        PLANNER_WORKERS_ENV: "4",
        "OMP_NUM_THREADS": "1",
        "OPENBLAS_NUM_THREADS": "1",
        "MALLOC_ARENA_MAX": "2",
    }
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "backend.runtime.planner_proc_worker",
            "--result-fd",
            str(res_w),
            "--cancel-fd",
            str(cancel_r),
            "--max-mem-mb",
            "1536",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        cwd=str(REPO_ROOT),
        env=env,
        pass_fds=(res_w, cancel_r),
    )
    os.close(res_w)
    os.close(cancel_r)
    try:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(req, allow_nan=False).encode("utf-8"))
        proc.stdin.close()

        # Read until first progress event confirms worker pool is active, then close cancel_w.
        with os.fdopen(res_r, "r", encoding="utf-8") as res_f:
            first_line = res_f.readline()
            assert first_line, f"Worker produced no events: {proc.stderr.read().decode() if proc.stderr else ''}"
            t_cancel = time.monotonic()
            os.close(cancel_w)
            cancel_w = -1
            events = [json.loads(first_line)]
            for ln in res_f:
                if ln.strip():
                    events.append(json.loads(ln))
        rc = proc.wait(timeout=3.0)
        cancel_elapsed = time.monotonic() - t_cancel
        assert rc == 0, f"Expected clean cancel exit 0, got {rc}"
        assert cancel_elapsed < 1.5, f"Multi-worker cancel exceeded 1.5s budget: {cancel_elapsed:.3f}s"
        assert any(ev.get("type") == "cancelled" for ev in events), f"Missing cancelled event: {events}"
    finally:
        if cancel_w >= 0:
            try:
                os.close(cancel_w)
            except OSError:
                pass
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)


def test_frozen_monotonic_clock_falls_back_without_hanging(monkeypatch: pytest.MonkeyPatch) -> None:
    """Patched/frozen `time.monotonic` falls back cleanly instead of spinning in `connection.wait`."""
    real_monotonic = time.monotonic
    monkeypatch.setenv(PLANNER_WORKERS_ENV, "4")
    monkeypatch.setattr(time, "monotonic", lambda: 1_775_000_000.0)
    assert is_monotonic_clock_patched() is True
    assert resolve_planner_workers() == 1
    assert resolve_planner_workers(requested=4) == 1
    with open_planner_pool(4, preload=()) as pool:
        assert pool is None

    state = STATES["lategame_five_colonies"]()
    t0 = real_monotonic()
    plan = run_ai_planner(state, ai_target_config(state), params=AI_PLANNER_PARAMS)
    assert real_monotonic() - t0 < 10.0
    assert isinstance(plan.get("steps"), list) and len(plan["steps"]) > 0


def test_real_multi_worker_pool_runs_child_processes_and_matches_ai_goldens(monkeypatch: pytest.MonkeyPatch) -> None:
    """Explicit multi-worker pool runs real child worker processes (not behind the pytest switch) with exact parity."""
    assert is_monotonic_clock_patched() is False
    with open_planner_pool(2, preload=()) as pool:
        assert pool is not None
        assert pool.worker_count == 2
        assert pool.map(math.isqrt, [4, 9, 16, 25, 36]) == [2, 3, 4, 5, 6]
        descendants: set[int] = set()
        stack = [os.getpid()]
        while stack:
            cur = stack.pop()
            try:
                for tid in os.listdir(f"/proc/{cur}/task"):
                    raw = Path(f"/proc/{cur}/task/{tid}/children").read_text(encoding="utf-8").split()
                    for tok in raw:
                        cp = int(tok)
                        if cp not in descendants:
                            descendants.add(cp)
                            stack.append(cp)
            except OSError:
                pass
        assert len(descendants) >= 2, f"Expected live child pool processes, got {descendants}"

    for state_name in ("midgame_three_colonies", "lategame_five_colonies"):
        state = STATES[state_name]()
        target = ai_target_config(state)
        monkeypatch.setenv(PLANNER_WORKERS_ENV, "1")
        plan_1 = run_ai_planner(state, target, params=AI_PLANNER_PARAMS)
        monkeypatch.setenv(PLANNER_WORKERS_ENV, "2")
        plan_2 = run_ai_planner(state, target, params=AI_PLANNER_PARAMS)
        assert _strip_timing_fields(plan_1) == _strip_timing_fields(plan_2)


def test_planner_proc_worker_default_multi_worker_completes_under_rlimit_as() -> None:
    """Production `planner_proc_worker` (outside pytest, default workers, `RLIMIT_AS=1536MB`) runs fast and clean."""
    state = STATES["lategame_five_colonies"]()
    req = {
        "kind": "ai_planner",
        "state": game_state_to_dict(state),
        "target_config": ai_target_config(state),
        "config_run_id": 1,
        "bootstrap_co_params": None,
        "uni_max": {},
        "reserved_floors": {},
        "cfg": {},
        "base_params": {**AI_PLANNER_PARAMS, "ga_population_size": 8, "ga_generations": 3},
        "persisted_params": {},
        "raid_rows": [],
        "message_rows": [],
        "realized_loot": None,
        "trigger_source": "test_prod_default_pool",
    }
    res_r, res_w = os.pipe()
    cancel_r, cancel_w = os.pipe()
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("PYTEST_CURRENT_TEST", PLANNER_WORKERS_ENV, IN_PLANNER_WORKER_ENV, "OPENBLAS_NUM_THREADS")
    }
    clean_env["PYTHONPATH"] = str(REPO_ROOT)
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "backend.runtime.planner_proc_worker",
            "--result-fd",
            str(res_w),
            "--cancel-fd",
            str(cancel_r),
            "--max-mem-mb",
            "1536",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        cwd=str(REPO_ROOT),
        env=clean_env,
        pass_fds=(res_w, cancel_r),
    )
    os.close(res_w)
    os.close(cancel_r)
    try:
        assert proc.stdin is not None
        t0 = time.monotonic()
        proc.stdin.write(json.dumps(req, allow_nan=False).encode("utf-8"))
        proc.stdin.close()
        with os.fdopen(res_r, "r", encoding="utf-8") as res_f:
            events = [json.loads(ln) for ln in res_f if ln.strip()]
        rc = proc.wait(timeout=20.0)
        wall_s = time.monotonic() - t0
        stderr_txt = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
        assert rc == 0, f"planner_proc_worker exited {rc}: stderr={stderr_txt!r} events={events}"
        assert any(ev.get("type") == "done" for ev in events), f"Missing done event: {events}"
        assert wall_s < 12.0, f"Production default multi-worker job unexpectedly slow: {wall_s:.2f}s"
    finally:
        os.close(cancel_w)
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)
