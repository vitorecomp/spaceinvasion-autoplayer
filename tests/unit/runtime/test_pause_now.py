"""Tests for immediate `Pause` enforcement across queued batches, in-flight actions, and lock queues."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
import threading
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
import requests

from backend.core.config import StrategyConfig
from backend.core.model import (
    EnergyBalance,
    FleetAlert,
    GameState,
    PlanetState,
    PlannedAction,
    Resources,
)
from backend.runtime.bridge.bridge import ModularGameApiBridge
from backend.runtime.commander import (
    BotControlSnapshot,
    CommanderOptions,
    execute_tick_batch,
    parse_bot_control_snapshot,
    run_commander_loop,
    run_commander_tick,
)
from tests.e2e.harness import E2ETestHarness, FakeClock, FakeSpaceInvasionServer


def _make_planet(
    pid: int,
    name: str,
    coords: str,
    *,
    ships: Mapping[str, int] | None = None,
    buildings: Mapping[str, int] | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        coords=coords,
        name=name,
        planet_type="normal",
        temperature=20,
        fields_used=60,
        fields_max=280,
        resources=Resources(500_000, 500_000, 200_000, 100_000),
        storage=Resources(20_000_000, 20_000_000, 20_000_000, 20_000_000),
        energy=EnergyBalance(produced=600, used=200),
        buildings=dict(buildings or {"b1": 20, "b2": 18, "b3": 16, "b4": 16, "b5": 6, "b8": 4, "b9": 6, "b10": 5}),
        ships=dict(ships or {}),
    )


def _make_state(
    *,
    alerts: tuple[FleetAlert, ...] = (),
    b2_level: int = 18,
    economy_rates: dict[str, int] | None = None,
) -> GameState:
    p1 = _make_planet(
        101,
        "Donor",
        "02:380:12",
        ships={"s3": 40, "s4": 12},
        buildings={"b1": 20, "b2": b2_level, "b3": 16, "b4": 16, "b5": 6, "b8": 4, "b9": 6, "b10": 5},
    )
    if economy_rates is not None:
        p1 = PlanetState(
            planet_id=p1.planet_id,
            coords=p1.coords,
            name=p1.name,
            planet_type=p1.planet_type,
            temperature=p1.temperature,
            fields_used=p1.fields_used,
            fields_max=p1.fields_max,
            resources=p1.resources,
            storage=p1.storage,
            energy=p1.energy,
            buildings=p1.buildings,
            ships=p1.ships,
            economy_rates=dict(economy_rates),
        )
    p2 = _make_planet(102, "StarHub", "02:379:06", ships={"s3": 10})
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="op",
        timestamp=1_750_000_000.0,
        planets=(p1, p2),
        active_planet_id=101,
        fleet_alerts=alerts,
    )


def _transport_action(idx: int) -> PlannedAction:
    return PlannedAction(
        priority="P1",
        kind="TRANSPORT",
        planet_id=101,
        planet_coords="02:380:12",
        target_id=102,
        target_name=f"02:379:06 (#{idx})",
        reason=f"Queued transport #{idx}",
        cost=Resources(metal=10_000),
        executable_now=True,
    )


def _donor_planet_dict(pid: int, name: str, coords: str) -> dict[str, Any]:
    return {
        "planet_id": pid,
        "name": name,
        "coords": coords,
        "planet_type": "normal",
        "temperature": 22,
        "fields_used": 95,
        "fields_max": 310,
        "resources": [500_000, 9_500_000, 500_000, 300_000],
        "storage": [50_000_000, 10_000_000, 50_000_000, 50_000_000],
        "energy": {"produced": 600, "used": 300},
        "buildings": {"b1": 25, "b2": 22, "b3": 20, "b4": 20, "b5": 10, "b8": 12, "b9": 13, "b10": 13},
        "ships": {"s3": 400},
        "defense": {},
    }


def _build_two_planet_server(
    clock: FakeClock, *, extra_donors: bool = False
) -> tuple[FakeSpaceInvasionServer, list[tuple[str, str]]]:
    planets: dict[int, dict[str, Any]] = {
        101: _donor_planet_dict(101, "ColonyA", "02:380:12"),
        102: {
            "planet_id": 102,
            "name": "StarHub",
            "coords": "02:379:06",
            "planet_type": "normal",
            "temperature": 18,
            "fields_used": 60,
            "fields_max": 280,
            "resources": [100_000, 50_000, 100_000, 100_000],
            "storage": [50_000_000, 50_000_000, 50_000_000, 50_000_000],
            "energy": {"produced": 400, "used": 200},
            "buildings": {"b1": 20, "b2": 18, "b3": 16, "b4": 16, "b5": 6, "b8": 4, "b9": 6, "b10": 5},
            "ships": {},
            "defense": {},
            "building_offers": [
                {
                    "building_id": 1,
                    "name": "Pig iron mine",
                    "target_level": 21,
                    "cost": [500_000, 25_000_000, 1_000_000, 100_000],
                    "can_build": False,
                }
            ],
        },
    }
    if extra_donors:
        planets[103] = _donor_planet_dict(103, "ColonyB", "02:381:05")
        planets[104] = _donor_planet_dict(104, "ColonyC", "02:382:08")
    srv = FakeSpaceInvasionServer(
        planets=planets,
        active_planet_id=101,
        researches={"r2": 10, "r3": 10, "r6": 10, "r7": 8, "r13": 10, "r14": 6, "r15": 2},
        clock=clock,
        include_planet_switcher=True,
        deduct_dispatched_ships=True,
        newbie_protection=False,
    )
    srv.fleet_step2_speed_select = True
    srv.render_fleet_actions_table = True

    visited: list[tuple[str, str]] = []
    orig_render = srv.render_frame

    def _tracked_render(frame_id: str, url: str, form_data: dict[str, Any] | None = None) -> tuple[str, str]:
        qs = parse_qs(urlparse(url).query)
        visited.append((frame_id, str(qs.get("action", [""])[0])))
        return orig_render(frame_id, url, form_data=form_data)

    srv.render_frame = _tracked_render  # type: ignore[method-assign]
    return srv, visited


@pytest.mark.usefixtures("pg_dsn")
def test_queued_transport_batch_pauses_at_once_while_in_flight_action_finishes_e2e(tmp_path: Path) -> None:
    """In-flight transport finishes after Pause click; queued transports #2 and #3 never execute."""
    clock = FakeClock(initial=datetime(2026, 11, 28, 1, 7, 0, tzinfo=timezone.utc).timestamp())
    srv, visited = _build_two_planet_server(clock, extra_donors=True)

    first_launch_entered = threading.Event()
    allow_first_launch_finish = threading.Event()
    pause_responses: list[dict[str, Any]] = []
    paused_at_visit_idx: list[int] = []
    orig_render = srv.render_frame

    def _pause_during_first_launch(frame_id: str, url: str, form_data: dict[str, Any] | None = None) -> tuple[str, str]:
        qs = parse_qs(urlparse(url).query)
        if str(qs.get("action", [""])[0]) == "internalSendFleet" and str(qs.get("step", [""])[0]) == "launch":
            if not first_launch_entered.is_set():
                first_launch_entered.set()
                assert allow_first_launch_finish.wait(timeout=5.0)
        return orig_render(frame_id, url, form_data=form_data)

    srv.render_frame = _pause_during_first_launch  # type: ignore[method-assign]
    cfg = StrategyConfig(
        planner_mode="priority",
        allow_transport=True,
        allow_multi_planet=True,
        allow_raids=False,
        allow_shipyard=False,
        allow_research=False,
        allow_galaxy_scan=False,
        allow_alien_attacks=False,
        allow_colonize=False,
        allow_synth_nodes=False,
        allow_transmitter=False,
        allow_free_building_upgrades=False,
    )
    with E2ETestHarness(server=srv, clock=clock, config=cfg) as h:
        h.clock.advance(601.0)
        h.api.get_state(include_buildings=True)
        pre_plan = h.api.send_command({"command": "plan", "refresh": False})
        queued_transports = [a for a in pre_plan["actions"] if a.get("kind") == "TRANSPORT" and a.get("executable_now")]
        assert len(queued_transports) >= 3

        def _click_pause_when_in_flight() -> None:
            if first_launch_entered.wait(timeout=5.0):
                try:
                    resp = requests.post(
                        f"{h.base_url}/command",
                        json={"command": "bot_control", "paused": True},
                        timeout=5.0,
                    )
                    pause_responses.append(resp.json())
                    paused_at_visit_idx.append(len(visited))
                finally:
                    allow_first_launch_finish.set()

        after_sleep_visits: list[int] = []

        def _on_sleep(_sec: float) -> None:
            after_sleep_visits.append(len(visited))

        pauser = threading.Thread(target=_click_pause_when_in_flight, daemon=True)
        pauser.start()
        visited.clear()
        rc = run_commander_loop(
            CommanderOptions(live=True, loop=True, max_ticks=3, max_actions=10, interval=5.0, log_dir=tmp_path),
            api=h.api,
            config_loader=lambda _p: cfg,
            jitter_fn=lambda lo, _hi: lo,
            sleep_fn=_on_sleep,
            monotonic_fn=clock.monotonic,
        )
        pauser.join(timeout=5.0)

        assert rc == 0
        assert pause_responses and pause_responses[0]["bot_control"]["paused"] is True
        # Exactly the 1 in-flight transport completed; queued #2 and #3 never dispatched.
        assert len(srv.launched_fleets) == 1
        assert h.api.get_bot_control()["paused"] is True
        post_pause_actions = [act for _f, act in visited[paused_at_visit_idx[0] :]]
        assert post_pause_actions.count("internalSendFleet") == 1
        assert "internalBuildings" not in post_pause_actions
        assert "internalPlanets" not in post_pause_actions
        assert after_sleep_visits and visited[after_sleep_visits[0] :] == []


def test_queued_transport_batch_stops_when_in_flight_action_aborts_on_pause() -> None:
    """When Pause is pressed while transport #1 runs and #1 aborts, transports #2 and #3 never run."""
    state = _make_state()
    queued = [_transport_action(1), _transport_action(2), _transport_action(3)]

    class _AbortingBatchApi:
        def __init__(self) -> None:
            self.paused = False
            self.dispatched: list[str] = []
            self.recompute_calls = 0
            self.get_state_calls = 0

        def get_bot_control(self) -> Mapping[str, object]:
            return {"paused": self.paused, "captcha_blocked": False}

        def get_state(self, *, include_buildings: bool = True) -> GameState:
            _ = include_buildings
            self.get_state_calls += 1
            return state

        def send_command(self, payload: dict[str, object]) -> Mapping[str, object]:
            self.dispatched.append(str(payload.get("target_coords") or payload.get("command") or ""))
            # Operator clicks Pause while transport #1 is in flight and browses to 12476 in Chrome.
            self.paused = True
            return {
                "ok": True,
                "executed": False,
                "dry_run": False,
                "command": "transport",
                "message": "Aborted: active planet is 12476, not requested origin 101.",
            }

    api = _AbortingBatchApi()

    def _recompute(_st: GameState, _mq: object) -> list[PlannedAction]:
        api.recompute_calls += 1
        return list(queued)

    stops: list[str] = []
    _st, _acts, actual, actual_res, outcomes, _after = execute_tick_batch(
        api,  # type: ignore[arg-type]
        state,
        list(queued),
        None,
        live=True,
        max_actions=10,
        cfg=StrategyConfig(planner_mode="priority", allow_multi_planet=False),
        is_ai_planner=False,
        active_fsc={},
        recompute=_recompute,
        on_control_stop=stops.append,
    )
    assert actual == queued[0]
    assert actual_res is not None and actual_res["executed"] is False
    assert len(outcomes) == 1
    assert len(api.dispatched) == 1
    assert api.recompute_calls == 0
    assert api.get_state_calls == 0
    assert stops == ["paused"]


def test_pause_before_first_action_blocks_sync_economy_wait_refresh_and_batch_dispatch(tmp_path: Path) -> None:
    """Pausing during initial get_state stops sync_economy, wait refetch, Action #1, and scheduled restart."""
    state = _make_state(b2_level=18, economy_rates=None)
    queued = [_transport_action(1), _transport_action(2)]
    wait_action = PlannedAction(
        priority="P2",
        kind="WAIT_RESOURCES",
        planet_id=101,
        planet_coords="02:380:12",
        target_id=1,
        target_name="Pig iron mine",
        reason="Need build refresh",
        cost=Resources(metal=10_000),
        executable_now=False,
    )

    class _PausedPreActionApi:
        def __init__(self, *, emit_wait: bool) -> None:
            self.emit_wait = emit_wait
            self.paused_now = False
            self.bot_ctrl_polls = 0
            self.get_state_args: list[bool] = []
            self.commands: list[dict[str, object]] = []

        def health(self) -> Mapping[str, object]:
            return {"ok": True}

        def get_bot_control(self) -> Mapping[str, object]:
            self.bot_ctrl_polls += 1
            return {
                "ok": True,
                "paused": self.paused_now,
                "captcha_blocked": False,
                "browser_restart": {"enabled": True, "scheduled_due": True, "scheduled_ready": True},
            }

        def get_state(self, *, include_buildings: bool = True) -> GameState:
            self.get_state_args.append(include_buildings)
            # Pause flips right as initial state read finishes.
            self.paused_now = True
            return state

        def send_command(self, payload: dict[str, object]) -> Mapping[str, object]:
            cmd = str(payload.get("command") or "")
            self.commands.append(dict(payload))
            if cmd == "plan":
                acts = [wait_action] if self.emit_wait else queued
                return {
                    "ok": True,
                    "effective_planner_mode": "ai_planner",
                    "actions": [
                        {
                            "priority": a.priority,
                            "kind": a.kind,
                            "planet_id": a.planet_id,
                            "planet_coords": a.planet_coords,
                            "target_id": a.target_id,
                            "target_name": a.target_name,
                            "reason": a.reason,
                            "executable_now": a.executable_now,
                            "cost": {"pig_iron": 0, "metal": a.cost.metal, "kryptonite": 0, "spice": 0},
                        }
                        for a in acts
                    ],
                }
            return {"ok": True, "executed": True}

        def close(self) -> None:
            return None

    # 1. Queued actions: pauses before sync_economy, Action #1, and scheduled restart.
    api_q = _PausedPreActionApi(emit_wait=False)
    sleeps: list[float] = []
    rc = run_commander_loop(
        CommanderOptions(live=True, loop=True, max_ticks=2, max_actions=5, interval=60.0, log_dir=tmp_path),
        api=api_q,  # type: ignore[arg-type]
        config_loader=lambda _p: StrategyConfig(planner_mode="ai_planner", allow_transport=True),
        jitter_fn=lambda lo, _hi: lo,
        sleep_fn=sleeps.append,
        monotonic_fn=lambda: 1000.0,
    )
    assert rc == 0
    sent_cmds = [str(c.get("command")) for c in api_q.commands]
    assert "sync_economy" not in sent_cmds
    assert "transport" not in sent_cmds
    assert "restart_browser" not in sent_cmds
    assert len(api_q.get_state_args) == 1
    assert sleeps == [8.0]

    # 2. Wait-triggered building refetch also stops cleanly without include_buildings=True refetch.
    api_w = _PausedPreActionApi(emit_wait=True)
    stops: list[str] = []
    _st, _act, actual_res, _nxt, _out = run_commander_tick(
        api_w,  # type: ignore[arg-type]
        live=True,
        max_actions=5,
        config=StrategyConfig(planner_mode="ai_planner"),
        include_buildings=False,
        economy_sync_timestamps={},
        on_control_stop=stops.append,
    )
    assert api_w.get_state_args == [False]
    assert stops == ["paused"]
    assert actual_res is not None and actual_res.get("paused") is True


@pytest.mark.usefixtures("pg_dsn")
def test_server_automation_guard_blocks_queued_lock_waiter_but_allows_manual_and_dry_run() -> None:
    """In-transit Commander `/command` waiting behind browser_lock aborts after Pause; manual/dry-run keep working."""
    clock = FakeClock(initial=datetime(2026, 11, 28, 1, 7, 30, tzinfo=timezone.utc).timestamp())
    srv, visited = _build_two_planet_server(clock)
    cfg = StrategyConfig(planner_mode="priority", allow_transport=True)

    with E2ETestHarness(server=srv, clock=clock, config=cfg) as h:
        h.api.get_state(include_buildings=True)
        bridge = h.bridge
        assert isinstance(bridge, ModularGameApiBridge)

        results: list[dict[str, Any]] = []
        entered_wait = threading.Event()

        def _send_commander_transport() -> None:
            entered_wait.set()
            with h.api.automation_scope():
                res = h.api.send_command(
                    {
                        "command": "transport",
                        "planet_id": 101,
                        "dest_planet_id": 102,
                        "target_coords": "02:379:06",
                        "resources": {"metal": 10_000},
                        "dry_run": False,
                    }
                )
                results.append(res)

        assert bridge.ctx.lock.acquire(timeout=5.0)
        try:
            visited_before = len(visited)
            worker = threading.Thread(target=_send_commander_transport, daemon=True)
            worker.start()
            assert entered_wait.wait(timeout=5.0)
            pause_res = requests.post(
                f"{h.base_url}/command",
                json={"command": "bot_control", "paused": True},
                timeout=5.0,
            ).json()
            assert pause_res["bot_control"]["paused"] is True
        finally:
            bridge.ctx.lock.release()
        worker.join(timeout=5.0)

        assert len(results) == 1
        assert results[0]["ok"] is True
        assert results[0]["executed"] is False
        assert results[0]["paused"] is True
        assert len(srv.launched_fleets) == 0
        assert len(visited) == visited_before

        # Preserved: dry-run tick_once and explicit manual operator command still work while paused.
        dry_tick = h.api.send_command({"command": "tick_once", "dry_run": True})
        assert dry_tick["ok"] is True and dry_tick["dry_run"] is True
        assert "paused" not in dry_tick

        manual_tr = h.api.send_command(
            {
                "command": "transport",
                "planet_id": 101,
                "dest_planet_id": 102,
                "target_coords": "02:379:06",
                "resources": {"metal": 10_000},
                "dry_run": False,
            }
        )
        assert manual_tr["executed"] is True
        assert len(srv.launched_fleets) == 1


def test_p0_escape_while_paused_follows_current_stop_all_rule(tmp_path: Path) -> None:
    """Today's rule: UI `paused=True` stops all Commander execution, including P0 escape alerts."""
    alert = FleetAlert(
        mission="ATTACK",
        hostile=True,
        summary="Enemy Attack -> [02:380:12]",
        target_coords="02:380:12",
        target_name="Donor",
        origin_coords="02:378:01",
        attacker="EnemyOne",
        attacker_id=9001,
        remaining_seconds=300.0,
        arrival_ts=1_750_000_300.0,
        ships_detail="100x Battleship",
        row_id=9901,
        source="fadata",
    )
    state = _make_state(alerts=(alert,))
    p0_escape = PlannedAction(
        priority="P0",
        kind="ESCAPE_FLIGHT",
        planet_id=101,
        planet_coords="02:380:12",
        target_name="02:379:06 (StarHub)",
        reason="Hostile incoming attack in 5m",
        executable_now=True,
    )

    class _PausedHostileApi:
        def __init__(self) -> None:
            self.state_calls = 0
            self.sent: list[dict[str, object]] = []

        def health(self) -> Mapping[str, object]:
            return {"ok": True}

        def get_bot_control(self) -> Mapping[str, object]:
            return {"paused": True, "captcha_blocked": False, "p0_escape_flight_ready": True}

        def get_state(self, *, include_buildings: bool = True) -> GameState:
            _ = include_buildings
            self.state_calls += 1
            return state

        def send_command(self, payload: dict[str, object]) -> Mapping[str, object]:
            self.sent.append(dict(payload))
            return {"ok": True, "executed": True}

        def close(self) -> None:
            return None

    cfg = StrategyConfig(planner_mode="priority", allow_fleetsave=True)
    snap: BotControlSnapshot = parse_bot_control_snapshot(
        {"paused": True, "captcha_blocked": False, "p0_escape_flight_ready": True},
        cfg,
        run_loop=True,
        effective_live=True,
    )
    assert snap.paused is True

    api = _PausedHostileApi()
    sleeps: list[float] = []
    rc = run_commander_loop(
        CommanderOptions(live=True, loop=True, max_ticks=2, interval=10.0, log_dir=tmp_path),
        api=api,  # type: ignore[arg-type]
        config_loader=lambda _p: cfg,
        jitter_fn=lambda lo, _hi: lo,
        sleep_fn=sleeps.append,
        monotonic_fn=lambda: 1000.0,
    )
    assert rc == 0
    assert api.state_calls == 0
    assert api.sent == []

    # Direct queued batch also stops before P0 escape when paused=True.
    stops: list[str] = []
    _s, _a, _act, res_b, outcomes_b, _al = execute_tick_batch(
        api,  # type: ignore[arg-type]
        state,
        [p0_escape],
        None,
        live=True,
        max_actions=5,
        cfg=cfg,
        is_ai_planner=False,
        active_fsc={},
        recompute=lambda _st, _mq: [p0_escape],
        on_control_stop=stops.append,
    )
    assert res_b is None and outcomes_b == [] and api.sent == [] and stops == ["paused"]
