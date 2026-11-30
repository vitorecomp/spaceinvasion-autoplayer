"""Hermetic tests verifying `fleet_planner_get` releases `ctx.state_lock` during heavy planner CPU."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import threading
import time
from unittest.mock import patch

from backend.core.model import (
    BuildingOffer,
    EnergyBalance,
    GameState,
    PlanetState,
    Resources,
)
import backend.planner.ai as ai_mod
import backend.planner.graph as graph_mod
import backend.planner.heuristics as heuristics_mod
from backend.runtime.api.http_server import create_api_server
from backend.runtime.bridge import GameApiBridge
from backend.session.client import PageViewLimiter
import requests


def _sample_state() -> GameState:
    ts = time.time()
    planet = PlanetState(
        planet_id=12476,
        name="Hub",
        coords="02:380:12",
        planet_type="normal",
        temperature=-5,
        fields_used=120,
        fields_max=280,
        resources=Resources(250_000, 180_000, 120_000, 60_000),
        storage=Resources(1_000_000, 1_000_000, 1_000_000, 1_000_000),
        energy=EnergyBalance(8000, 4000),
        buildings={"b1": 20, "b2": 18, "b3": 16, "b4": 14, "b5": 18, "b6": 10, "b10": 6},
        ships={"s1": 20, "s3": 40, "s10": 10, "s11": 5},
        building_offers=(
            BuildingOffer(
                building_id=1,
                name="Pig iron mine",
                current_level=20,
                target_level=21,
                cost=Resources(10_000, 5_000, 0, 0),
                can_build=True,
                status_text="Build",
                build_href="indexInternal.es?action=internalBuildings&bau=1",
            ),
        ),
    )
    return GameState(
        universe_id=31,
        user_id=103603,
        nickname="Operator",
        timestamp=ts,
        planets=(planet,),
        active_planet_id=12476,
        researches={"r1": 10, "r2": 10, "r8": 5, "r9": 4},
        research_names={"r1": "Mining", "r2": "Energy"},
    )


def _make_bridge(pg_dsn: str, state: GameState | None) -> GameApiBridge:
    @contextmanager
    def _client_factory(_port: int) -> Iterator[object]:
        yield object()

    bridge = GameApiBridge(
        db_path=pg_dsn,
        log_dir=None,
        client_factory=_client_factory,  # type: ignore[arg-type]
        ensure_session_fn=lambda: None,
        page_limiter=PageViewLimiter(max_views_per_minute=600, min_delay_range=(0.0, 0.0)),
    )
    if state is not None:
        bridge.ctx.last_state = state
        bridge.ctx.last_snapshot_at = time.monotonic()
        bridge.ctx.last_home_fetched = True
        bridge.ctx.last_home_at = time.monotonic()
    return bridge


def _seed_active_ai_run(bridge: GameApiBridge, state: GameState) -> None:
    assert bridge.ctx.db is not None
    p = state.planets[0]
    ai_result: dict[str, object] = {
        "steps": [
            {
                "kind": "BUILD",
                "planet_id": p.planet_id,
                "planet_coords": p.coords,
                "target_id": 1,
                "target_name": "Pig iron mine",
                "target_level": 21,
                "start_h": 0.0,
                "finish_h": 1.0,
                "cost": {"pig_iron": 10_000, "metal": 5_000, "kryptonite": 0, "spice": 0},
            }
        ],
        "meta_parameters": {
            "resource_spare_percent": {"pig_iron": 15.0, "metal": 15.0, "kryptonite": 15.0, "spice": 15.0}
        },
        "transport_demand": {"round_trips_per_hour": 2.5, "required_cargo": 100_000},
        "summary": {"prices": {"pig_iron": 1.0, "metal": 1.5, "kryptonite": 2.0, "spice": 3.0}},
    }
    run_id = bridge.ctx.db.record_ai_planner_run(
        ai_result,
        params={"horizon_hours": 24},
        trigger_source="test",
        set_active=True,
    )
    assert run_id > 0


def test_fleet_planner_get_does_not_hold_state_lock_during_planner_compute(pg_dsn: str) -> None:
    """Concurrent `state_lock` callers (`bot_control` / `update_config`) proceed immediately during fleet compute."""
    state = _sample_state()
    with _make_bridge(pg_dsn, state) as bridge:
        _seed_active_ai_run(bridge, state)
        server = create_api_server(bridge, host="127.0.0.1", port=0)
        port = int(server.server_address[1])
        srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
        srv_thread.start()

        orig_reconcile = ai_mod.reconcile_live_ai_actions
        orig_plan_fleet = heuristics_mod.plan_fleet_and_attack_actions
        orig_build_graph = graph_mod.build_fleet_planner_graph

        stages = [
            ("reconcile_live_ai_actions", "backend.planner.ai.reconcile_live_ai_actions", orig_reconcile),
            (
                "plan_fleet_and_attack_actions",
                "backend.runtime.bridge._planner_jobs_fleet_get.plan_fleet_and_attack_actions",
                orig_plan_fleet,
            ),
            (
                "build_fleet_planner_graph",
                "backend.runtime.bridge._planner_jobs_fleet_get.build_fleet_planner_graph",
                orig_build_graph,
            ),
        ]

        try:
            for stage_name, target_path, orig_fn in stages:
                entered_ev = threading.Event()
                release_ev = threading.Event()

                def _gated(*args: object, _orig=orig_fn, _en=entered_ev, _rel=release_ev, **kwargs: object) -> object:
                    _en.set()
                    assert _rel.wait(timeout=5.0), f"timed out waiting to release stage {stage_name}"
                    return _orig(*args, **kwargs)

                fleet_resp: dict[str, object] = {}

                def _run_fleet_get() -> None:
                    r = requests.post(
                        f"http://127.0.0.1:{port}/command",
                        json={"command": "fleet_planner_get"},
                        timeout=10.0,
                    )
                    fleet_resp["status"] = r.status_code
                    fleet_resp["body"] = r.json()

                with patch(target_path, side_effect=_gated):
                    t_fleet = threading.Thread(target=_run_fleet_get, daemon=True)
                    t_fleet.start()
                    assert entered_ev.wait(timeout=5.0), f"fleet_planner_get never reached {stage_name}"

                    # While thread A is blocked inside heavy planner compute, state_lock MUST be free!
                    acquired_fast = bridge.ctx.state_lock.acquire(blocking=False)
                    assert acquired_fast, f"ctx.state_lock was held during {stage_name}"
                    bridge.ctx.state_lock.release()

                    # A real HTTP state_lock writer (bot_control) must also return promptly without blocking.
                    t0 = time.monotonic()
                    r_ctrl = requests.post(
                        f"http://127.0.0.1:{port}/command",
                        json={"command": "bot_control", "paused": False},
                        timeout=2.0,
                    )
                    ctrl_dt = time.monotonic() - t0
                    assert r_ctrl.status_code == 200
                    assert r_ctrl.json().get("ok") is True
                    assert ctrl_dt < 1.0, f"bot_control blocked {ctrl_dt:.3f}s during {stage_name}"

                    release_ev.set()
                    t_fleet.join(timeout=5.0)

                assert fleet_resp.get("status") == 200
                body = fleet_resp.get("body")
                assert isinstance(body, dict)
                assert body.get("ok") is True
                assert body.get("command") == "fleet_planner_get"
                assert isinstance(body.get("graph"), dict)
                assert isinstance(body.get("spare_budget"), dict)
                assert isinstance(body.get("attack_telemetry"), dict)
        finally:
            server.shutdown()
            server.server_close()
            srv_thread.join(timeout=5.0)


def test_fleet_planner_get_handles_empty_state_and_config_override_without_mutation(pg_dsn: str) -> None:
    """`fleet_planner_get` works when state is None and honors preview config overrides cleanly."""
    with _make_bridge(pg_dsn, None) as b_empty:
        res_empty = b_empty.handle_command({"command": "fleet_planner_get"})
        assert res_empty.get("ok") is True
        assert isinstance(res_empty.get("graph"), dict)
        assert isinstance(res_empty.get("spare_budget"), dict)
        assert isinstance(res_empty.get("attack_telemetry"), dict)

    state = _sample_state()
    with _make_bridge(pg_dsn, state) as b_live:
        _seed_active_ai_run(b_live, state)
        orig_adaptive = b_live.ctx.strategy_config.ai_adaptive_execution
        flipped = not orig_adaptive
        res_ov = b_live.handle_command(
            {"command": "fleet_planner_get", "config": {"ai_adaptive_execution": flipped, "allow_raids": False}}
        )
        assert res_ov.get("ok") is True
        cfg_out = res_ov.get("config")
        assert isinstance(cfg_out, dict)
        assert cfg_out.get("ai_adaptive_execution") is flipped
        assert cfg_out.get("allow_raids") is False
        # Active strategy_config must not be mutated by preview override.
        assert b_live.ctx.strategy_config.ai_adaptive_execution is orig_adaptive
