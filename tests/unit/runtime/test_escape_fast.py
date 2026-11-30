"""Hermetic + E2E tests for `escape-fast`: hostile short-circuit, tick lock budget, no return-home, and mid-plan escape override."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import json
from typing import Any
from urllib.parse import parse_qs, urlparse

from backend.core.config import StrategyConfig
from backend.core.hostile_fast import (
    has_active_hostile_attack,
    has_docked_hostile_escape_target,
    is_urgent_hostile_escape_command,
    planet_has_non_satellite_ships,
)
from backend.core.model import (
    BuildingOffer,
    EnergyBalance,
    FleetAlert,
    GameState,
    PlanetState,
    PlannedAction,
    Resources,
    game_state_to_dict,
)
from backend.runtime.commander.executor import execute_tick_batch, run_commander_tick
from tests.e2e.harness import E2ETestHarness, FakeClock, FakeSpaceInvasionServer


def _make_planet(
    pid: int,
    name: str,
    coords: str,
    *,
    ships: Mapping[str, int] | None = None,
    buildings: Mapping[str, int] | None = None,
    offers: tuple[BuildingOffer, ...] = (),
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
        building_offers=offers,
    )


def _hostile_alert(target_coords: str, target_name: str, *, now_ts: float, rem_s: float = 600.0) -> FleetAlert:
    return FleetAlert(
        mission="ATTACK",
        hostile=True,
        summary=f"Enemy Attack -> [{target_coords}]",
        target_coords=target_coords,
        target_name=target_name,
        origin_coords="02:378:01",
        attacker="EnemyOne",
        attacker_id=9001,
        remaining_seconds=rem_s,
        arrival_ts=now_ts + rem_s,
        ships_detail="100x Battleship",
        row_id=9901,
        source="fadata",
    )


def _build_two_planet_server(
    clock: FakeClock,
    *,
    hub_ships: Mapping[str, int] | None = None,
    colony_ships: Mapping[str, int] | None = None,
    with_aux_panels: bool = True,
    advance_per_render_s: float = 0.0,
) -> tuple[FakeSpaceInvasionServer, list[tuple[str, str]]]:
    planets: dict[int, dict[str, Any]] = {
        101: {
            "planet_id": 101,
            "name": "StarHub",
            "coords": "02:380:12",
            "planet_type": "normal",
            "temperature": 22,
            "fields_used": 95,
            "fields_max": 310,
            "resources": [1_000_000, 1_000_000, 1_000_000, 300_000],
            "storage": [50_000_000, 50_000_000, 50_000_000, 50_000_000],
            "energy": {"produced": 600, "used": 300},
            "buildings": {"b1": 25, "b2": 22, "b3": 20, "b4": 20, "b5": 10, "b8": 12, "b9": 13, "b10": 13},
            "ships": dict(hub_ships if hub_ships is not None else {"s9": 50}),
            "defense": {},
        },
        102: {
            "planet_id": 102,
            "name": "#TG",
            "coords": "02:379:06",
            "planet_type": "normal",
            "temperature": 18,
            "fields_used": 60,
            "fields_max": 280,
            "resources": [500_000, 500_000, 200_000, 100_000],
            "storage": [20_000_000, 20_000_000, 20_000_000, 20_000_000],
            "energy": {"produced": 400, "used": 200},
            "buildings": {"b1": 20, "b2": 18, "b3": 16, "b4": 16, "b5": 6, "b8": 4, "b9": 6, "b10": 5},
            "ships": dict(colony_ships if colony_ships is not None else {"s4": 18, "s11": 20}),
            "defense": {},
        },
    }
    sp_cfg = (
        {
            "runtime_text": "10:15:42:58",
            "runtime_seconds": 920578,
            "tasks": [
                {
                    "stage": 4,
                    "period": "All Time",
                    "name": "Spacia-Raid",
                    "description": "Attack 100 times Spacia",
                    "done": 10,
                    "goal": 100,
                    "booster_urplasma_price": 35,
                    "free_rewards": ["200x Transmitter free-spins"],
                    "vip_rewards": [],
                }
            ],
        }
        if with_aux_panels
        else None
    )
    spec_cfg = (
        {
            "tiers": {"miner": 0, "fleeter": 2, "researcher": 0, "alien": 0},
            "earned_milestones": 2,
            "reset_countdown": "12:21:33:15",
        }
        if with_aux_panels
        else None
    )
    merch_cfg = (
        {
            "rates": {"pig_iron": 6.0, "metal": 2.5, "kryptonite": 3.0, "spice": 1.0},
            "key": "trade-key",
            "submit_text": "trade",
            "production_per_sec": [12.0, 8.0, 6.0, 2.0],
        }
        if with_aux_panels
        else None
    )
    srv = FakeSpaceInvasionServer(
        planets=planets,
        active_planet_id=101,
        researches={"r2": 10, "r3": 10, "r6": 10, "r7": 8, "r13": 10, "r14": 6, "r15": 2},
        clock=clock,
        include_planet_switcher=True,
        deduct_dispatched_ships=True,
        newbie_protection=False,
        space_pass=sp_cfg,
        specialization=spec_cfg,
        merchant=merch_cfg,
    )
    srv.fleet_step2_speed_select = True
    srv.render_fleet_actions_table = True

    visited: list[tuple[str, str]] = []
    orig_render = srv.render_frame

    def _tracked_render(frame_id: str, url: str, form_data: dict[str, Any] | None = None) -> tuple[str, str]:
        if advance_per_render_s > 0.0:
            clock.advance(advance_per_render_s)
        action = str(parse_qs(urlparse(url).query).get("action", [""])[0])
        visited.append((frame_id, action))
        return orig_render(frame_id, url, form_data=form_data)

    srv.render_frame = _tracked_render  # type: ignore[method-assign]
    return srv, visited


def _enemy_row(target_coords: str, target_name: str, *, rem_s: int = 600) -> str:
    return json.dumps(
        {
            "id": 9901,
            "t": rem_s,
            "a": "ATTACK",
            "start": "[02:378:01] EnemyBase",
            "dest": f"[{target_coords}] {target_name}",
            "user": [9001, "EnemyOne"],
            "tt": "100x Battleship",
        }
    )


def test_hostile_fast_predicates_and_satellite_only_distinction() -> None:
    """`s9`-only planets must not trigger docked-ship snapshot bypass, while real fleets do."""
    now_ts = 1_800_000_000.0
    sat_only = _make_planet(101, "StarHub", "02:380:12", ships={"s9": 50})
    armed = _make_planet(102, "#TG", "02:379:06", ships={"s4": 10, "s11": 12})
    empty_p = _make_planet(103, "#TE", "02:381:02", ships={})

    assert planet_has_non_satellite_ships(sat_only) is False
    assert planet_has_non_satellite_ships(empty_p) is False
    assert planet_has_non_satellite_ships(armed) is True

    sat_atk = _hostile_alert("02:380:12", "StarHub", now_ts=now_ts, rem_s=600.0)
    st_sat = GameState(
        universe_id=31,
        user_id=1,
        nickname="cmdr",
        timestamp=now_ts,
        planets=(sat_only, armed),
        active_planet_id=101,
        fleet_alerts=(sat_atk,),
    )
    assert has_active_hostile_attack(st_sat, now_ts=now_ts) is True
    assert has_docked_hostile_escape_target(st_sat, now_ts=now_ts) is False
    assert is_urgent_hostile_escape_command(st_sat, 101, now_ts=now_ts) is False

    armed_atk = _hostile_alert("02:379:06", "#TG", now_ts=now_ts, rem_s=600.0)
    st_armed = GameState(
        universe_id=31,
        user_id=1,
        nickname="cmdr",
        timestamp=now_ts,
        planets=(sat_only, armed),
        active_planet_id=101,
        fleet_alerts=(armed_atk,),
    )
    assert has_docked_hostile_escape_target(st_armed, now_ts=now_ts) is True
    assert has_docked_hostile_escape_target(st_armed, now_ts=now_ts + 700.0) is False
    assert is_urgent_hostile_escape_command(st_armed, 102, now_ts=now_ts) is True
    assert is_urgent_hostile_escape_command(st_armed, 102, reason="Tutorial 7/11: Escape", now_ts=now_ts) is False


def test_hostile_snapshot_short_circuit_and_aux_sync_skip_e2e() -> None:
    """Open hostile attack skips panels/spio/aux syncs and keeps cached buildings/research intact."""
    clock = FakeClock(initial=datetime(2026, 11, 26, 14, 0, 0, tzinfo=timezone.utc).timestamp())
    srv, visited = _build_two_planet_server(clock, hub_ships={"s9": 50}, colony_ships={"s4": 18, "s11": 20})
    cfg = StrategyConfig(
        allow_fleetsave=True,
        allow_multi_planet=True,
        planet_limit_from_universe=True,
        operator_quiet_hours_utc="03:30-13:30",
    )
    with E2ETestHarness(server=srv, clock=clock, config=cfg) as h:
        assert h.bridge is not None
        # Initial warm peaceful snapshot caches buildings and researches on both planets.
        st0 = h.api.get_state(include_buildings=True)
        p102_b = dict(next(p for p in st0.planets if p.planet_id == 102).buildings)
        assert p102_b.get("b1") == 20
        assert st0.researches.get("r6") == 10

        # Peaceful tick enforces at most 1 background aux panel per tick across all due panels.
        visited.clear()
        clock.advance(400.0)
        h.api.get_state(include_buildings=True)
        peaceful_aux = [
            act
            for _f, act in visited
            if act in {"internalUniverse", "internalAlien", "internalSpacePass", "internalTrade", "internalTeleporter"}
        ]
        assert len(peaceful_aux) <= 1

        # Case 1: Hostile alert hits StarHub (only s9 docked) -> active attack skips messages & aux panels,
        # while buildings remain allowed since StarHub has no non-satellite fleet to escape.
        srv.enemy_fadata_rows = [_enemy_row("02:380:12", "StarHub", rem_s=600)]
        srv.unread_messages = {"total": 3, "spio": 3}
        clock.advance(700.0)
        visited.clear()
        h.api.send_command({"command": "plan", "refresh": True})
        sat_actions = [act for _f, act in visited]
        assert "internalHome" in sat_actions
        assert "internalMessages" not in sat_actions
        assert not any(
            act in {"internalUniverse", "internalAlien", "internalSpacePass", "internalTrade", "internalTeleporter"}
            for act in sat_actions
        )

        # Case 2: Hostile alert targets #TG with docked ships -> plan & get_state skip buildings/research/shipyard,
        # messages, and all aux panels, while preserving cached buildings & researches!
        srv.enemy_fadata_rows = [_enemy_row("02:379:06", "#TG", rem_s=3000)]
        srv.unread_messages = {"total": 4, "spio": 4}
        clock.advance(700.0)
        visited.clear()
        plan_res = h.api.send_command({"command": "plan", "refresh": True})
        assert any(
            a["kind"] == "ESCAPE_FLIGHT" and a["priority"] == "P0" and a["executable_now"] for a in plan_res["actions"]
        )
        plan_actions = [act for _f, act in visited]
        assert "internalHome" in plan_actions
        for forbidden in (
            "internalBuildings",
            "internalResearch",
            "internalShipyard",
            "internalMessages",
            "internalUniverse",
            "internalAlien",
            "internalSpacePass",
            "internalTrade",
            "internalTeleporter",
        ):
            assert forbidden not in plan_actions, f"unexpected {forbidden} under hostile attack: {plan_actions}"

        # Even explicit get_state(include_buildings=True) preserves cached buildings & skips panels.
        clock.advance(700.0)
        visited.clear()
        st_hostile = h.api.get_state(include_buildings=True)
        p102_after = next(p for p in st_hostile.planets if p.planet_id == 102)
        assert p102_after.buildings == p102_b
        assert st_hostile.researches.get("r6") == 10
        assert "internalBuildings" not in [act for _f, act in visited]
        assert "internalMessages" not in [act for _f, act in visited]

        # Urgent P0 tick_once dispatch runs with return_home=False (zero trailing internalHome read).
        visited.clear()
        tick_res = h.api.send_command({"command": "tick_once", "dry_run": False})
        assert tick_res["ok"] and tick_res["executed"]
        assert tick_res["action"]["kind"] == "ESCAPE_FLIGHT"
        assert "internalSendFleet" in [act for _f, act in visited]
        assert "internalHome" not in [act for _f, act in visited]
        assert len(srv.launched_fleets) == 1


def test_urgent_escape_uses_warm_cache_past_15s_and_tutorial_keeps_return_home() -> None:
    """Urgent hostile `escape_flight` uses cached state past 15s and skips `return_home`, while Tutorial returns home."""
    clock = FakeClock(initial=datetime(2026, 11, 26, 15, 0, 0, tzinfo=timezone.utc).timestamp())
    srv, visited = _build_two_planet_server(
        clock, hub_ships={"s4": 4, "s11": 4}, colony_ships={"s4": 18, "s11": 20}, with_aux_panels=False
    )
    cfg = StrategyConfig(allow_fleetsave=True, allow_multi_planet=True)
    with E2ETestHarness(server=srv, clock=clock, config=cfg) as h:
        # Move F_Hauptframe off initial internalHome onto internalBuildings before injecting faData.
        h.api.get_state(include_buildings=True)
        srv.enemy_fadata_rows = [_enemy_row("02:380:12", "StarHub", rem_s=600)]
        clock.advance(610.0)
        st_w = h.api.get_state(include_buildings=False)
        assert any(fa.target_coords == "02:380:12" for fa in st_w.fleet_alerts)

        # Advance +22s (past normal 15.0s warm threshold): urgent escape_flight uses cached state & skips return_home.
        clock.advance(22.0)
        visited.clear()
        esc_home = h.api.send_command(
            {
                "command": "escape_flight",
                "planet_id": 101,
                "target_coords": "02:379:06",
                "reason": "Hostile attack incoming",
                "dry_run": False,
            }
        )
        assert esc_home["ok"] and esc_home["executed"]
        assert "internalBuildings" not in [act for _f, act in visited]
        assert "internalHome" not in [act for _f, act in visited]
        assert len(srv.launched_fleets) == 1

        # Cross-planet escape (#TG 102 under attack): never reloads internalHome AFTER internalSendFleet.
        srv.enemy_fadata_rows = [_enemy_row("02:379:06", "#TG", rem_s=600)]
        clock.advance(610.0)
        st_col = h.api.get_state(include_buildings=False)
        assert any(fa.target_coords == "02:379:06" for fa in st_col.fleet_alerts)
        clock.advance(22.0)
        visited.clear()
        esc_col = h.api.send_command(
            {
                "command": "escape_flight",
                "planet_id": 102,
                "target_coords": "02:380:12",
                "ships": {"s4": 4},
                "reason": "Hostile attack incoming",
                "dry_run": False,
            }
        )
        assert esc_col["ok"] and esc_col["executed"]
        launch_idx = max(i for i, (_f, a) in enumerate(visited) if a == "internalSendFleet")
        after_launch = [act for _f, act in visited[launch_idx + 1 :]]
        assert "internalHome" not in after_launch
        assert "internalBuildings" not in [act for _f, act in visited]

        # Tutorial escape still resolves normally and navigates return_home=True after dispatch.
        clock.advance(22.0)
        visited.clear()
        tut_esc = h.api.send_command(
            {
                "command": "escape_flight",
                "planet_id": 102,
                "target_coords": "02:380:12",
                "reason": "Tutorial 7/11: Make an escape flight",
                "dry_run": False,
            }
        )
        assert tut_esc["ok"] and tut_esc["executed"]
        tut_idx = max(i for i, (_f, a) in enumerate(visited) if a == "internalSendFleet")
        assert "internalHome" in [act for _f, act in visited[tut_idx + 1 :]]


def test_mid_plan_hostile_detection_in_commander_ai_planner_and_batch() -> None:
    """Mid-plan hostile detection dispatches `escape_flight` without a `plan` RPC, even past `acted >= max_actions`."""
    now_ts = 1_800_000_000.0
    offer = BuildingOffer(
        building_id=1,
        name="Pig iron mine",
        current_level=20,
        target_level=21,
        cost=Resources(10_000, 5_000, 0, 0),
        can_build=False,
        status_text="Needs overview",
        build_href="indexInternal.es?action=internalBuildItem&bid=1",
    )
    hub = _make_planet(101, "StarHub", "02:380:12", ships={}, offers=(offer,))
    colony = _make_planet(102, "#TG", "02:379:06", ships={"s4": 18, "s11": 20})
    peaceful_state = GameState(
        universe_id=31,
        user_id=1,
        nickname="cmdr",
        timestamp=now_ts,
        planets=(hub, colony),
        active_planet_id=101,
        researches={"r2": 10, "r6": 10},
    )
    hostile_state = GameState(
        universe_id=31,
        user_id=1,
        nickname="cmdr",
        timestamp=now_ts + 2.0,
        planets=(hub, colony),
        active_planet_id=101,
        researches={"r2": 10, "r6": 10},
        fleet_alerts=(_hostile_alert("02:379:06", "#TG", now_ts=now_ts, rem_s=500.0),),
    )

    # Part A1: `run_commander_tick` (ai_planner) discovers hostile alert on wait-triggered building refetch -> 0 plan RPC after!
    wait_action_dict = {
        "priority": "P1",
        "kind": "WAIT_RESOURCES",
        "planet_id": 101,
        "planet_coords": "02:380:12",
        "target_id": 1,
        "target_level": 21,
        "target_name": "Pig iron mine",
        "reason": "Need build refresh",
        "executable_now": False,
        "cost": {"pig_iron": 10_000, "metal": 5_000, "kryptonite": 0, "spice": 0},
    }

    class _MidRefetchApi:
        def __init__(self, *, refetch_requires_buildings: bool = True, first_plan_executable: bool = False) -> None:
            self.calls = 0
            self.escaped = False
            self.commands: list[dict[str, Any]] = []
            self.refetch_requires_buildings = refetch_requires_buildings
            self.first_plan_executable = first_plan_executable

        def get_state(self, *, include_buildings: bool = True) -> GameState:
            self.calls += 1
            if self.calls == 1:
                assert include_buildings is (not self.refetch_requires_buildings)
                return peaceful_state
            if self.calls == 2 and self.refetch_requires_buildings:
                assert include_buildings is True
            return hostile_state

        def send_command(self, payload: Mapping[str, object]) -> dict[str, object]:
            self.commands.append(dict(payload))
            if payload.get("command") == "plan":
                if self.calls >= 2 and not self.escaped:
                    raise AssertionError("ai_planner should not call remote `plan` RPC before escaping hostile alert")
                act_d = dict(wait_action_dict)
                if self.first_plan_executable:
                    act_d["kind"] = "BUILD"
                    act_d["executable_now"] = True
                return {
                    "ok": True,
                    "effective_planner_mode": "ai_planner",
                    "actions": [act_d],
                }
            if payload.get("command") == "escape_flight":
                self.escaped = True
                return {"ok": True, "executed": True, "message": "Escape dispatched"}
            return {"ok": True, "executed": True}

    api_a = _MidRefetchApi(refetch_requires_buildings=True)
    _st, actual_a, res_a, _next, _outcomes = run_commander_tick(
        api_a,  # type: ignore[arg-type]
        live=True,
        max_actions=2,
        config=StrategyConfig(
            planner_mode="ai_planner",
            allow_fleetsave=True,
            allow_multi_planet=True,
            allow_research=False,
            allow_shipyard=False,
            allow_galaxy_scan=False,
            allow_raids=False,
            allow_transport=False,
            allow_alien_attacks=False,
            allow_colonize=False,
            allow_synth_nodes=False,
            allow_transmitter=False,
            allow_free_building_upgrades=False,
        ),
        include_buildings=False,
    )
    assert actual_a is not None and actual_a.kind == "ESCAPE_FLIGHT"
    assert res_a is not None and res_a["executed"] is True
    assert [c["command"] for c in api_a.commands[:2]] == ["plan", "escape_flight"]

    # Part A2: Mid-batch `get_state` after Action #1 (BUILD) receives hostile alert -> escapes with 0 `plan` RPC before!
    api_a2 = _MidRefetchApi(refetch_requires_buildings=False, first_plan_executable=True)
    _st2, _act2, _res2, _next2, _out2 = run_commander_tick(
        api_a2,  # type: ignore[arg-type]
        live=True,
        max_actions=2,
        config=StrategyConfig(planner_mode="ai_planner", allow_fleetsave=True, allow_multi_planet=True),
        include_buildings=True,
    )
    assert [c["command"] for c in api_a2.commands[:3]] == ["plan", "build", "escape_flight"]

    # Part B: `execute_tick_batch` receives hostile alert inside Action #2's `state` when `acted == max_actions == 2`:
    # even with `allow_multi_planet=False`, urgent P0 escape overrides stop condition and runs as Action #3!
    build_actions = [
        PlannedAction(
            priority="P1",
            kind="BUILD",
            planet_id=101,
            planet_coords="02:380:12",
            target_id=1,
            target_level=21,
            target_name="Pig iron mine",
            reason="Mine 1",
            executable_now=True,
        ),
        PlannedAction(
            priority="P1",
            kind="BUILD",
            planet_id=101,
            planet_coords="02:380:12",
            target_id=2,
            target_level=19,
            target_name="Metal works",
            reason="Mine 2",
            executable_now=True,
        ),
    ]

    class _BatchMidHostileApi:
        def __init__(self) -> None:
            self.commands: list[str] = []

        def get_state(self, *, include_buildings: bool = True) -> GameState:
            _ = include_buildings
            return peaceful_state

        def send_command(self, payload: Mapping[str, object]) -> dict[str, object]:
            cmd = str(payload.get("command") or "")
            self.commands.append(cmd)
            if cmd == "build" and len(self.commands) == 2:
                return {"ok": True, "executed": True, "state": game_state_to_dict(hostile_state)}
            return {"ok": True, "executed": True}

    api_b = _BatchMidHostileApi()
    _s_out, _acts, _act, _res, outcomes, _after = execute_tick_batch(
        api_b,  # type: ignore[arg-type]
        peaceful_state,
        list(build_actions),
        None,
        live=True,
        max_actions=2,
        cfg=StrategyConfig(planner_mode="priority", allow_fleetsave=True, allow_multi_planet=False),
        is_ai_planner=False,
        active_fsc={},
        recompute=lambda _s, _m: list(build_actions),
    )
    assert api_b.commands == ["build", "build", "escape_flight"]
    assert len(outcomes) == 3


def test_mid_plan_hostile_detection_e2e_completes_escape_under_30s() -> None:
    """Full-stack E2E: hostile attack arriving mid-tick escapes in < 30s with zero aux/message stalls."""
    clock = FakeClock(initial=datetime(2026, 11, 26, 16, 0, 0, tzinfo=timezone.utc).timestamp())
    srv, visited = _build_two_planet_server(
        clock,
        hub_ships={},
        colony_ships={"s4": 18, "s11": 20},
        advance_per_render_s=1.5,
    )
    srv.unread_messages = {"total": 2, "spio": 2}
    attack_injected_at: list[float] = []
    attack_detected_at: list[float] = []
    escape_launched_at: list[float] = []

    orig_render = srv.render_frame

    def _inject_mid_tick(frame_id: str, url: str, form_data: dict[str, Any] | None = None) -> tuple[str, str]:
        qs = parse_qs(urlparse(url).query)
        action = str(qs.get("action", [""])[0])
        step = str(qs.get("step", [""])[0])
        res = orig_render(frame_id, url, form_data=form_data)
        if action == "internalBuildItem" and not attack_injected_at:
            srv.enemy_fadata_rows = [_enemy_row("02:379:06", "#TG", rem_s=900)]
            srv.unread_messages = {"total": 2, "spio": 2}
            attack_injected_at.append(clock.time())
        elif action == "internalHome" and attack_injected_at and not attack_detected_at:
            attack_detected_at.append(clock.time())
        elif action == "internalSendFleet" and step == "launch" and form_data is not None and not escape_launched_at:
            escape_launched_at.append(clock.time())
        return res

    srv.render_frame = _inject_mid_tick  # type: ignore[method-assign]
    cfg = StrategyConfig(
        allow_fleetsave=True,
        allow_multi_planet=True,
        planner_mode="priority",
        operator_quiet_hours_utc="03:30-13:30",
    )
    with E2ETestHarness(server=srv, clock=clock, config=cfg) as h:
        h.api.get_state(include_buildings=True)
        visited.clear()
        run_commander_tick(h.api, live=True, max_actions=2, config=cfg, include_buildings=True)
        assert attack_injected_at, "Expected first live build to execute and inject mid-tick attack"

        # Advance past 600s peaceful home-freshness interval so buildings, research, home, and spio are all stale;
        # the next commander tick reads internalHome (faData) and escapes in < 30s without touching buildings/messages!
        clock.advance(605.0)
        visited_before_escape = len(visited)
        run_commander_tick(h.api, live=True, max_actions=2, config=cfg, include_buildings=True)
        after_actions = [act for _f, act in visited[visited_before_escape:]]
        assert attack_detected_at, "Expected reactive tick to read internalHome (faData)"
        assert escape_launched_at, f"Expected ESCAPE_FLIGHT launch, saw fleets={srv.launched_fleets}"
        assert (escape_launched_at[0] - attack_detected_at[0]) < 30.0
        launch_idx = max(i for i, a in enumerate(after_actions) if a == "internalSendFleet")
        before_launch = after_actions[: launch_idx + 1]
        assert "internalMessages" not in after_actions
        assert "internalBuildings" not in before_launch
        assert srv.unread_messages["spio"] == 2
        assert "internalHome" not in after_actions[launch_idx + 1 :]
        assert len(srv.launched_fleets) == 1
        assert srv.launched_fleets[0]["origin_planet_id"] == 102


def test_tick_sync_budget_throttles_slow_and_20s_locked_ticks() -> None:
    """Peaceful cold-boot slow ticks keep at most 1 background panel on a single pass (`max_panels=1`)."""
    clock = FakeClock(initial=datetime(2026, 11, 26, 17, 0, 0, tzinfo=timezone.utc).timestamp())
    srv, visited = _build_two_planet_server(
        clock,
        hub_ships={},
        colony_ships={"s4": 18, "s11": 20},
        advance_per_render_s=4.5,
    )
    srv.extra_menu_items = (("internalAlien", "Alien"),)
    srv.unread_messages = {"total": 2, "spio": 2}
    cfg = StrategyConfig(
        allow_fleetsave=True,
        allow_multi_planet=True,
        planet_limit_from_universe=True,
        operator_quiet_hours_utc="03:30-13:30",
    )
    with E2ETestHarness(server=srv, clock=clock, config=cfg) as h:
        visited.clear()
        h.api.get_state(include_buildings=True)
        # Mutual exclusion enforces max 1 background panel OR 1 message folder in Phase-2 budget.
        aux_ran = [
            act
            for _f, act in visited
            if act in {"internalUniverse", "internalAlien", "internalSpacePass", "internalTrade", "internalMessages"}
        ]
        assert len(aux_ran) <= 1


def test_slow_25s_snapshot_still_syncs_unread_spio_then_battle_in_fresh_phase2_budget() -> None:
    """Slow >=25s `read_full_snapshot` still gets a fresh 35s Phase-2 budget (`spio > battle > panels`)."""
    clock = FakeClock(initial=datetime(2026, 11, 26, 17, 0, 0, tzinfo=timezone.utc).timestamp())
    srv, visited = _build_two_planet_server(
        clock,
        hub_ships={},
        colony_ships={"s4": 18, "s11": 20},
        advance_per_render_s=5.0,
    )
    srv.extra_menu_items = (("internalAlien", "Alien"),)
    srv.unread_messages = {"total": 2, "spio": 1, "battle": 1}
    cfg = StrategyConfig(
        allow_fleetsave=True,
        allow_multi_planet=True,
        planet_limit_from_universe=True,
        gate_probation_minutes=0.0,
        operator_quiet_hours_utc="03:30-13:30",
    )
    with E2ETestHarness(server=srv, clock=clock, config=cfg) as h:
        clock.advance(650.0)
        h.bridge.ctx.last_spio_sync_at = 0.0
        h.bridge.ctx.last_snapshot_at = 0.0
        h.bridge.ctx.last_home_at = 0.0
        visited.clear()

        h.api.get_state(include_buildings=True)
        aux_tick1 = [
            act
            for _f, act in visited
            if act in {"internalUniverse", "internalAlien", "internalSpacePass", "internalTrade", "internalMessages"}
        ]
        assert srv.unread_messages["spio"] == 0
        assert srv.unread_messages["battle"] == 1
        assert "internalMessages" in aux_tick1
        assert not (set(aux_tick1) & {"internalUniverse", "internalAlien", "internalSpacePass", "internalTrade"})

        clock.advance(30.0)
        h.bridge.ctx.last_snapshot_at = 0.0
        h.bridge.ctx.last_home_at = 0.0
        visited.clear()

        h.api.get_state(include_buildings=True)
        aux_tick2 = [
            act
            for _f, act in visited
            if act in {"internalUniverse", "internalAlien", "internalSpacePass", "internalTrade", "internalMessages"}
        ]
        assert srv.unread_messages["battle"] == 0, (
            visited,
            None if h.bridge.ctx.last_state is None else h.bridge.ctx.last_state.unread_messages,
        )
        assert "internalMessages" in aux_tick2
        assert not (set(aux_tick2) & {"internalUniverse", "internalAlien", "internalSpacePass", "internalTrade"})
