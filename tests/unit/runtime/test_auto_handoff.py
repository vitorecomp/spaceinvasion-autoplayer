"""Commit 3 tests: automatic full-size Config Optimizer -> AI-Planner handoff and planet-set updates."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
import threading
import time
from unittest.mock import MagicMock, patch

import backend.planner.ai as ai_mod
import backend.planner.config_optimizer as co_mod
from backend.core.config import StrategyConfig, save_strategy_config
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._ledgers_universe import record_universe_status
from backend.runtime.bridge._planner_jobs_co_runner import _prepare_config_opt_params
from backend.runtime.bridge._planner_jobs_persist import persist_ai_planner_result, persist_config_optimizer_result
from backend.runtime.bridge._planner_jobs_state import (
    get_active_ai_planner,
    get_active_config_optimizer,
    list_ai_planner_runs,
    list_config_optimizer_runs,
)


def _planet(
    pid: int,
    coords: str,
    *,
    fields_used: int = 40,
    fields_max: int = 320,
    buildings: dict[str, int] | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"P{pid}",
        coords=coords,
        planet_type="normal",
        temperature=20,
        fields_used=fields_used,
        fields_max=fields_max,
        resources=Resources(50_000, 50_000, 50_000, 50_000),
        storage=Resources(500_000, 500_000, 500_000, 500_000),
        energy=EnergyBalance(1000, 400),
        buildings=(
            buildings if buildings is not None else {"b1": 10, "b2": 10, "b3": 10, "b4": 8, "b5": 10, "b8": 5, "b9": 6}
        ),
    )


def _empire_state(planets: list[PlanetState], *, timestamp: float = 1_795_400_000.0) -> GameState:
    return GameState(
        universe_id=313,
        user_id=1,
        nickname="cmdr",
        timestamp=timestamp,
        planets=tuple(planets),
        active_planet_id=planets[0].planet_id,
    )


def _seed_co_and_ai(
    bridge: GameApiBridge,
    planets: list[PlanetState],
    *,
    placeholder_count: int = 0,
    trigger_source: str = "test",
    co_params: Mapping[str, object] | None = None,
) -> int:
    co_planets: list[dict[str, object]] = [
        {"planet_id": p.planet_id, "coords": p.coords, "is_placeholder": False, "target_levels": {"b1": 15}}
        for p in planets
    ]
    for idx in range(placeholder_count):
        co_planets.append(
            {
                "planet_id": -(idx + 1),
                "coords": f"02:390:{idx + 1:02d}",
                "is_placeholder": True,
                "target_levels": {"b1": 15},
            }
        )
    co_id = persist_config_optimizer_result(
        bridge.ctx,
        {"generated_at": "2026-11-22T00:00:00+00:00", "planets": co_planets},
        params=dict(co_params or {"max_planets": 14}),
        reserved_floors={},
        trigger_source=trigger_source,
        elapsed_ms=10.0,
    )
    persist_ai_planner_result(
        bridge.ctx,
        {
            "config_generated_at": "2026-11-22T00:00:00+00:00",
            "attack_telemetry": {"income_basis": "realized", "median_loot": {"spice_eq": 0.0}},
            "actions": [
                {
                    "kind": "BUILD",
                    "planet_id": planets[0].planet_id,
                    "planet_coords": planets[0].coords,
                    "item_key": "b1",
                    "target_id": 1,
                    "target_level": 11,
                    "priority": "P1",
                }
            ],
            "summary": {"actions_count": 1, "colonies_founded": len(planets)},
        },
        config_run_id=co_id,
        params={"horizon_seconds": 3600},
        trigger_source=trigger_source,
        elapsed_ms=10.0,
    )
    return co_id


def _make_bridge(tmp_path: Path, *, cfg: StrategyConfig) -> GameApiBridge:
    cfg_path = tmp_path / "config.json"
    db_path = tmp_path / "state" / "backend.db"
    save_strategy_config(cfg, cfg_path)
    return GameApiBridge(
        client_factory=lambda _p: MagicMock(),
        config_path=cfg_path,
        db_path=db_path,
        log_dir=None,
    )


def _wait_jobs_idle(bridge: GameApiBridge, *, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        with bridge.ctx.planner_jobs_lock:
            co_run = bridge.ctx.config_opt_job.get("status") == "running"
            ai_run = bridge.ctx.ai_planner_job.get("status") == "running"
        worker_threads = [
            t for t in threading.enumerate() if t.is_alive() and t.name.startswith(("si-config-opt-", "si-ai-planner-"))
        ]
        if not co_run and not ai_run and not worker_threads:
            return
        time.sleep(0.01)
    raise AssertionError("Background planner jobs did not finish in time")


def test_auto_handoff_nothing_active_at_limit_uses_full_size_and_writes_event(tmp_path: Path) -> None:
    now_t = round(time.time(), 0)
    cfg = StrategyConfig(
        planner_mode="ai_planner",
        max_planets=11,
        planet_limit_from_universe=True,
        ai_adaptive_execution=False,
    )
    bridge = _make_bridge(tmp_path, cfg=cfg)
    try:
        planets = [_planet(1000 + i, f"02:380:{i + 1:02d}") for i in range(14)]
        bridge.ctx.last_state = _empire_state(planets, timestamp=now_t)
        record_universe_status(bridge.ctx, planet_limit=14, shop_extra=3, ts=now_t)

        captured_co_params: list[dict[str, object]] = []

        def _fake_run_co(
            state_arg,
            universe_research_max=None,
            params=None,
            planet_names=None,
            previous_result=None,
            progress_cb=None,
        ):
            captured_co_params.append(dict(params or {}))
            return {
                "generated_at": "2026-11-23T00:00:00+00:00",
                "planets": [
                    {"planet_id": p.planet_id, "coords": p.coords, "is_placeholder": False} for p in state_arg.planets
                ],
            }

        def _fake_run_ai(state_arg, target_cfg, attack_telemetry=None, params=None, progress_cb=None):
            return {
                "schema_version": 1,
                "config_generated_at": str(target_cfg.get("generated_at") or ""),
                "actions": [],
                "summary": {"actions_count": 0, "colonies_founded": 14},
            }

        with (
            patch.object(co_mod, "run_config_optimizer", side_effect=_fake_run_co),
            patch.object(ai_mod, "run_ai_planner", side_effect=_fake_run_ai),
        ):
            reason = bridge.planner_jobs.maybe_trigger_ai_drift_replan(now_ts=now_t + 5.0)
            _wait_jobs_idle(bridge)

        assert reason == "auto_handoff"
        assert len(captured_co_params) == 1
        p = captured_co_params[0]
        assert p["max_planets"] == 14
        assert p["pad_generic_colonies"] is False
        assert p["catalogue_grid_size"] == co_mod.DEFAULT_CONFIG_OPTIMIZER_PARAMS["catalogue_grid_size"]
        assert p["ga_population_size"] == co_mod.DEFAULT_CONFIG_OPTIMIZER_PARAMS["ga_population_size"]
        assert p["ga_generations"] == co_mod.DEFAULT_CONFIG_OPTIMIZER_PARAMS["ga_generations"]

        assert get_active_config_optimizer(bridge.ctx) is not None
        assert get_active_ai_planner(bridge.ctx) is not None
        co_hist = list_config_optimizer_runs(bridge.ctx, limit=1)
        ai_hist = list_ai_planner_runs(bridge.ctx, limit=1)
        assert co_hist and co_hist[0]["trigger_source"] == "auto_handoff"
        assert ai_hist and ai_hist[0]["trigger_source"] == "auto_replan:auto_handoff"

        assert bridge.ctx.db is not None
        events = bridge.ctx.db.get_runtime_events(kinds=["auto_handoff"])
        assert len(events) == 1
        details = events[0]["details"]
        assert details["reason"] == "auto_handoff"
        assert details["settled_planet_ids"] == [pl.planet_id for pl in planets]
        assert details["co_planet_ids"] == []
    finally:
        bridge.close()


def test_prepare_config_opt_params_never_inherits_downscaled_bootstrap(tmp_path: Path) -> None:
    now_t = round(time.time(), 0)
    bridge = _make_bridge(tmp_path, cfg=StrategyConfig(planner_mode="ai_planner", max_planets=11))
    try:
        planets_11 = [_planet(1000 + i, f"02:380:{i + 1:02d}") for i in range(11)]
        planets_12 = [*planets_11, _planet(1011, "02:380:12")]
        record_universe_status(bridge.ctx, planet_limit=14, shop_extra=3, ts=now_t)
        _seed_co_and_ai(
            bridge,
            planets_11,
            trigger_source="auto_for_ai_planner",
            co_params={
                "catalogue_grid_size": 4000,
                "ga_population_size": 32,
                "ga_generations": 24,
                "pad_generic_colonies": True,
                "max_planets": 11,
            },
        )
        bridge.ctx.ai_planner_latched = True
        bridge.ctx.last_state = _empire_state(planets_12, timestamp=now_t)

        # Direct helper test
        prepared, _floors, _prev = _prepare_config_opt_params(
            {
                "trigger_source": "auto_for_ai_planner",
                "params": {"catalogue_grid_size": 4000, "ga_population_size": 32, "ga_generations": 24},
                "result": {"planets": []},
            },
            {},
            {},
            {},
            bridge.ctx.strategy_config,
            {"max_planets": 14, "pad_generic_colonies": False},
            max_planets_cap=14,
        )
        assert prepared["catalogue_grid_size"] == co_mod.DEFAULT_CONFIG_OPTIMIZER_PARAMS["catalogue_grid_size"]
        assert prepared["ga_population_size"] == co_mod.DEFAULT_CONFIG_OPTIMIZER_PARAMS["ga_population_size"]
        assert prepared["ga_generations"] == co_mod.DEFAULT_CONFIG_OPTIMIZER_PARAMS["ga_generations"]

        # End-to-end DB lookup test (singleton active table omits trigger_source -> looked up by run_id!)
        captured: list[dict[str, object]] = []
        with (
            patch.object(
                co_mod,
                "run_config_optimizer",
                side_effect=lambda st, **kw: (
                    captured.append(dict(kw.get("params") or {})),
                    {
                        "generated_at": "2026-11-23T00:00:00+00:00",
                        "planets": [
                            {"planet_id": p.planet_id, "coords": p.coords, "is_placeholder": False} for p in st.planets
                        ],
                    },
                )[1],
            ),
            patch.object(
                ai_mod,
                "run_ai_planner",
                return_value={
                    "schema_version": 1,
                    "config_generated_at": "2026-11-23T00:00:00+00:00",
                    "actions": [],
                    "summary": {"actions_count": 0, "colonies_founded": 12},
                },
            ),
        ):
            reason = bridge.planner_jobs.maybe_trigger_ai_drift_replan(now_ts=now_t + 5.0)
            _wait_jobs_idle(bridge)

        assert reason == "auto_planet_set"
        assert len(captured) == 1
        assert captured[0]["catalogue_grid_size"] == co_mod.DEFAULT_CONFIG_OPTIMIZER_PARAMS["catalogue_grid_size"]
        assert captured[0]["ga_population_size"] == co_mod.DEFAULT_CONFIG_OPTIMIZER_PARAMS["ga_population_size"]
        assert captured[0]["ga_generations"] == co_mod.DEFAULT_CONFIG_OPTIMIZER_PARAMS["ga_generations"]
        assert captured[0]["pad_generic_colonies"] is False
        assert captured[0]["max_planets"] == 14
    finally:
        bridge.close()


def test_12th_settled_planet_triggers_auto_planet_set_and_undersized_fresh_ignored(tmp_path: Path) -> None:
    now_t = round(time.time(), 0)
    cfg = StrategyConfig(
        planner_mode="ai_planner",
        max_planets=11,
        min_colony_fields=170,
        planet_limit_from_universe=True,
        ai_adaptive_execution=True,
    )
    bridge = _make_bridge(tmp_path, cfg=cfg)
    try:
        planets_11 = [_planet(1000 + i, f"02:380:{i + 1:02d}") for i in range(11)]
        bridge.ctx.last_state = _empire_state(planets_11, timestamp=now_t)
        record_universe_status(bridge.ctx, planet_limit=14, shop_extra=3, ts=now_t)
        _seed_co_and_ai(bridge, planets_11, placeholder_count=3)
        bridge.ctx.ai_planner_latched = True

        # Undersized fresh colony added -> settled set still 1..11 -> NO CO start and NO AI drift!
        undersized = _planet(1099, "02:380:99", fields_used=0, fields_max=90, buildings={})
        bridge.ctx.last_state = _empire_state([*planets_11, undersized], timestamp=now_t)
        with (
            patch.object(bridge.planner_jobs, "_start_co_job") as m_co,
            patch.object(bridge.planner_jobs, "start_ai_planner_job") as m_ai,
        ):
            assert bridge.planner_jobs.maybe_trigger_ai_drift_replan(now_ts=now_t + 10.0) is None
            m_co.assert_not_called()
            m_ai.assert_not_called()

        # 12th settled planet added -> CO starts with trigger_source="auto_planet_set"
        p12 = _planet(1011, "02:380:12", fields_max=220)
        bridge.ctx.last_state = _empire_state([*planets_11, p12], timestamp=now_t)
        co_calls: list[dict[str, object]] = []

        def _fake_start_co(**kwargs: object) -> dict[str, object]:
            co_calls.append(dict(kwargs))
            return {"ok": True, "job": {"job_id": "co-job-12"}}

        with (
            patch.object(bridge.planner_jobs, "_start_co_job", side_effect=_fake_start_co),
            patch.object(bridge.planner_jobs, "start_ai_planner_job") as m_ai,
        ):
            reason = bridge.planner_jobs.maybe_trigger_ai_drift_replan(now_ts=now_t + 20.0)
            m_ai.assert_not_called()

        assert reason == "auto_planet_set"
        assert len(co_calls) == 1
        assert co_calls[0]["trigger_source"] == "auto_planet_set"
        assert co_calls[0]["auto_replan_ai"] is True
        assert co_calls[0]["sync"] is False
        assert co_calls[0]["params"] == {"max_planets": 14, "pad_generic_colonies": False}

        assert bridge.ctx.db is not None
        events = bridge.ctx.db.get_runtime_events(kinds=["auto_handoff"])
        assert len(events) == 1
        assert events[0]["details"]["reason"] == "auto_planet_set"
        assert events[0]["details"]["settled_planet_ids"] == [p.planet_id for p in [*planets_11, p12]]
        assert events[0]["details"]["co_planet_ids"] == [p.planet_id for p in planets_11]
    finally:
        bridge.close()


def test_running_job_does_not_lose_trigger_and_starts_after_job_finishes(tmp_path: Path) -> None:
    now_t = round(time.time(), 0)
    cfg = StrategyConfig(planner_mode="ai_planner", max_planets=11, planet_limit_from_universe=True)
    bridge = _make_bridge(tmp_path, cfg=cfg)
    try:
        planets_11 = [_planet(1000 + i, f"02:380:{i + 1:02d}") for i in range(11)]
        p12 = _planet(1011, "02:380:12")
        record_universe_status(bridge.ctx, planet_limit=14, shop_extra=3, ts=now_t)
        _seed_co_and_ai(bridge, planets_11)
        bridge.ctx.ai_planner_latched = True
        bridge.ctx.last_state = _empire_state([*planets_11, p12], timestamp=now_t)

        co_calls: list[dict[str, object]] = []
        with patch.object(
            bridge.planner_jobs,
            "_start_co_job",
            side_effect=lambda **kw: (co_calls.append(dict(kw)), {"ok": True, "job": {"job_id": "co-after"}})[1],
        ):
            bridge.ctx.ai_planner_job["status"] = "running"
            assert bridge.planner_jobs.maybe_trigger_ai_drift_replan(now_ts=now_t + 10.0) is None
            assert bridge.ctx.auto_handoff_last_ts == 0.0
            assert len(co_calls) == 0

            bridge.ctx.ai_planner_job["status"] = "idle"
            bridge.ctx.config_opt_job["status"] = "running"
            assert bridge.planner_jobs.maybe_trigger_ai_drift_replan(now_ts=now_t + 15.0) is None
            assert bridge.ctx.auto_handoff_last_ts == 0.0
            assert len(co_calls) == 0

            # Once running job finishes, trigger fires immediately from state
            bridge.ctx.config_opt_job["status"] = "succeeded"
            reason = bridge.planner_jobs.maybe_trigger_ai_drift_replan(now_ts=now_t + 20.0)
            assert reason == "auto_planet_set"
            assert len(co_calls) == 1
    finally:
        bridge.close()


def test_10min_cooldown_three_failures_notify_1h_backoff_and_restart_persistence(tmp_path: Path) -> None:
    cfg = StrategyConfig(planner_mode="ai_planner", max_planets=11, planet_limit_from_universe=True)
    bridge = _make_bridge(tmp_path, cfg=cfg)
    t0 = round(time.time(), 0)
    planets_14 = [_planet(1000 + i, f"02:380:{i + 1:02d}") for i in range(14)]
    try:
        bridge.ctx.last_state = _empire_state(planets_14, timestamp=t0)
        record_universe_status(bridge.ctx, planet_limit=14, shop_extra=3, ts=t0)

        with patch.object(co_mod, "run_config_optimizer", side_effect=RuntimeError("boom")):
            # Failure 1 at t0
            assert bridge.planner_jobs.maybe_trigger_ai_drift_replan(now_ts=t0) == "auto_handoff"
            _wait_jobs_idle(bridge)
            assert bridge.ctx.auto_handoff_consecutive_failures == 1

            # Within 10 minutes -> suppressed
            assert bridge.planner_jobs.maybe_trigger_ai_drift_replan(now_ts=t0 + 599.0) is None

            # Failure 2 at t0 + 601
            assert bridge.planner_jobs.maybe_trigger_ai_drift_replan(now_ts=t0 + 601.0) == "auto_handoff"
            _wait_jobs_idle(bridge)
            assert bridge.ctx.auto_handoff_consecutive_failures == 2

            assert bridge.ctx.db is not None
            assert len(bridge.ctx.db.get_notifications()) == 0

            # Failure 3 at t0 + 1202 -> raises 1 operator notification + switches to 1h backoff
            assert bridge.planner_jobs.maybe_trigger_ai_drift_replan(now_ts=t0 + 1202.0) == "auto_handoff"
            _wait_jobs_idle(bridge)
            assert bridge.ctx.auto_handoff_consecutive_failures == 3
            notifs = bridge.ctx.db.get_notifications()
            assert len(notifs) == 1
            assert notifs[0]["category"] == "planner_handoff"
    finally:
        bridge.close()

    # Re-open bridge: failure count and last start timestamp must survive restart
    bridge2 = _make_bridge(tmp_path, cfg=cfg)
    try:
        bridge2.ctx.last_state = _empire_state(planets_14, timestamp=t0)
        assert bridge2.ctx.auto_handoff_consecutive_failures == 3
        assert bridge2.ctx.auto_handoff_last_ts == t0 + 1202.0

        # 10 min after 3rd failure is STILL blocked by 1h backoff
        with patch.object(bridge2.planner_jobs, "_start_co_job") as m_co:
            assert bridge2.planner_jobs.maybe_trigger_ai_drift_replan(now_ts=t0 + 1202.0 + 605.0) is None
            m_co.assert_not_called()

        # After 1 hour -> retries; failing in AI auto-replan also keeps backoff/failures incremented cleanly
        with (
            patch.object(
                co_mod,
                "run_config_optimizer",
                return_value={
                    "generated_at": "2026-11-23T01:00:00+00:00",
                    "planets": [
                        {"planet_id": p.planet_id, "coords": p.coords, "is_placeholder": False} for p in planets_14
                    ],
                },
            ),
            patch.object(ai_mod, "run_ai_planner", side_effect=RuntimeError("ai boom")),
        ):
            assert bridge2.planner_jobs.maybe_trigger_ai_drift_replan(now_ts=t0 + 1202.0 + 3601.0) == "auto_handoff"
            _wait_jobs_idle(bridge2)
        assert bridge2.ctx.auto_handoff_consecutive_failures == 4
        assert bridge2.ctx.db is not None
        assert len(bridge2.ctx.db.get_notifications()) == 1

        # Next 1h retry succeeds end-to-end (CO + AI) -> consecutive failure counter resets to 0
        with (
            patch.object(
                co_mod,
                "run_config_optimizer",
                return_value={
                    "generated_at": "2026-11-23T02:00:00+00:00",
                    "planets": [
                        {"planet_id": p.planet_id, "coords": p.coords, "is_placeholder": False} for p in planets_14
                    ],
                },
            ),
            patch.object(
                ai_mod,
                "run_ai_planner",
                return_value={
                    "schema_version": 1,
                    "config_generated_at": "2026-11-23T02:00:00+00:00",
                    "actions": [],
                    "summary": {"actions_count": 0, "colonies_founded": 14},
                },
            ),
        ):
            assert (
                bridge2.planner_jobs.maybe_trigger_ai_drift_replan(now_ts=t0 + 1202.0 + 3601.0 + 3601.0)
                == "auto_handoff"
            )
            _wait_jobs_idle(bridge2)
        assert bridge2.ctx.auto_handoff_consecutive_failures == 0
        rt_saved = bridge2.ctx.db.load_runtime_state()
        assert rt_saved["auto_handoff_consecutive_failures"] == 0
    finally:
        bridge2.close()


def test_priority_mode_never_triggers_auto_handoff(tmp_path: Path) -> None:
    now_t = round(time.time(), 0)
    cfg = StrategyConfig(planner_mode="priority", max_planets=11, planet_limit_from_universe=True)
    bridge = _make_bridge(tmp_path, cfg=cfg)
    try:
        planets_14 = [_planet(1000 + i, f"02:380:{i + 1:02d}") for i in range(14)]
        bridge.ctx.last_state = _empire_state(planets_14, timestamp=now_t)
        record_universe_status(bridge.ctx, planet_limit=14, shop_extra=3, ts=now_t)
        with patch.object(bridge.planner_jobs, "_start_co_job") as m_co:
            assert bridge.planner_jobs.maybe_trigger_ai_drift_replan(now_ts=now_t + 10.0) is None
            m_co.assert_not_called()
    finally:
        bridge.close()


def test_bridge_close_cancels_and_joins_inflight_co_and_ai_workers(tmp_path: Path) -> None:
    now_t = round(time.time(), 0)
    cfg = StrategyConfig(
        planner_mode="ai_planner",
        max_planets=11,
        planet_limit_from_universe=True,
        ai_adaptive_execution=False,
    )
    bridge = _make_bridge(tmp_path / "co_cancel", cfg=cfg)
    co_entered = threading.Event()
    co_cancelled = threading.Event()
    publish_after_close = [0]
    try:
        planets = [_planet(1000 + i, f"02:380:{i + 1:02d}") for i in range(14)]
        bridge.ctx.last_state = _empire_state(planets, timestamp=now_t)
        record_universe_status(bridge.ctx, planet_limit=14, shop_extra=3, ts=now_t)

        def _slow_co(*_args: object, progress_cb=None, **_kwargs: object) -> dict[str, object]:
            co_entered.set()
            try:
                for _ in range(1000):
                    if progress_cb is not None:
                        progress_cb("horizon_seeds", 0.5)
                    time.sleep(0.005)
            except BaseException as exc:
                if type(exc).__name__ == "PlannerJobCancelledError":
                    co_cancelled.set()
                raise
            raise AssertionError("CO worker should have aborted on bridge.close()")

        orig_pub = bridge.planner_jobs._on_publish_snapshot

        def _guarded_pub() -> None:
            if bridge.ctx.planner_closed:
                publish_after_close[0] += 1
            if orig_pub is not None:
                orig_pub()

        bridge.planner_jobs._on_publish_snapshot = _guarded_pub
        with patch.object(co_mod, "run_config_optimizer", side_effect=_slow_co):
            assert bridge.planner_jobs.maybe_trigger_ai_drift_replan(now_ts=now_t) == "auto_handoff"
            assert co_entered.wait(timeout=2.0)
            bridge.close()

        assert co_cancelled.is_set()
        assert publish_after_close[0] == 0
        assert bridge.ctx.planner_closed is True
        assert bridge.ctx.db_closed is True
        assert bridge.ctx.auto_handoff_consecutive_failures == 0
        assert bridge.ctx.config_opt_job["error"] == "Cancelled on bridge shutdown."
        assert not [
            t for t in threading.enumerate() if t.is_alive() and t.name.startswith(("si-config-opt-", "si-ai-planner-"))
        ]
        closed_co = bridge.handle_command({"command": "config_optimizer_run", "sync": False})
        assert closed_co["ok"] is False
        assert closed_co["closed"] is True
    finally:
        bridge.close()

    bridge2 = _make_bridge(tmp_path / "ai_cancel", cfg=cfg)
    ai_entered = threading.Event()
    ai_cancelled = threading.Event()
    try:
        planets2 = [_planet(2000 + i, f"02:381:{i + 1:02d}") for i in range(14)]
        bridge2.ctx.last_state = _empire_state(planets2, timestamp=now_t)
        assert bridge2.ctx.db is not None
        bridge2.ctx.db.record_config_optimizer_run(
            {
                "generated_at": "2026-11-23T00:00:00+00:00",
                "planets": [{"planet_id": p.planet_id, "coords": p.coords, "is_placeholder": False} for p in planets2],
            },
            params={"max_planets": 14},
            trigger_source="test",
            set_active=True,
        )

        def _slow_ai(*_args: object, progress_cb=None, **_kwargs: object) -> dict[str, object]:
            ai_entered.set()
            try:
                for _ in range(1000):
                    if progress_cb is not None:
                        progress_cb("simulating_baselines", 0.25)
                    time.sleep(0.005)
            except BaseException as exc:
                if type(exc).__name__ == "PlannerJobCancelledError":
                    ai_cancelled.set()
                raise
            raise AssertionError("AI worker should have aborted on bridge.close()")

        with patch.object(ai_mod, "run_ai_planner", side_effect=_slow_ai):
            resp = bridge2.handle_command({"command": "ai_planner_run", "sync": False, "refresh": False})
            assert resp["ok"] is True
            assert ai_entered.wait(timeout=2.0)
            bridge2.close()

        assert ai_cancelled.is_set()
        assert bridge2.ctx.planner_closed is True
        assert bridge2.ctx.db_closed is True
        assert bridge2.ctx.ai_planner_job["error"] == "Cancelled on bridge shutdown."
        assert not [
            t for t in threading.enumerate() if t.is_alive() and t.name.startswith(("si-config-opt-", "si-ai-planner-"))
        ]
        closed_ai = bridge2.handle_command({"command": "ai_planner_run", "sync": False, "refresh": False})
        assert closed_ai["ok"] is False
        assert closed_ai["closed"] is True
    finally:
        bridge2.close()
