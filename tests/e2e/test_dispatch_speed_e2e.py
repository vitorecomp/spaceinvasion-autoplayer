"""End-to-end verification of `dispatch-speed` Commit 1 (compact delta, 1 plan/batch, warm TTL, and P0 preemption)."""

from __future__ import annotations

from dataclasses import asdict
import io
import time
from unittest.mock import patch

import pytest

from backend.core.config import StrategyConfig
from backend.core.model import (
    BuildingOffer,
    EnergyBalance,
    GameState,
    PlanetState,
    PlannedAction,
    QueueJob,
    Resources,
    count_in_flight_fleets_for_planet,
)
from backend.runtime.commander import run_commander_tick
from backend.runtime.commander_client import GameApiClient
from backend.runtime.logs import append_api_log
from tests.e2e.harness import E2ETestHarness, FakeClock, FakeSpaceInvasionServer


def _mixed_empire_planets() -> dict[int, dict[str, object]]:
    ships = {"s1": 200, "s2": 200, "s3": 200, "s4": 200, "s10": 30, "s11": 40, "s16": 20}
    rates = {"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100, "resource5": 80}
    return {
        12476: {
            "planet_id": 12476,
            "name": "Hub",
            "coords": "02:380:12",
            "planet_type": "normal",
            "temperature": 30,
            "fields_max": 260,
            "resources": [400_000, 400_000, 400_000, 200_000],
            "storage": [2_000_000, 2_000_000, 2_000_000, 2_000_000],
            "energy": {"produced": 2_000, "used": 800},
            "buildings": {"b1": 5, "b2": 5, "b3": 5, "b4": 5, "b5": 6, "b7": 6, "b9": 3, "b10": 6},
            "ships": dict(ships),
            "defense": {},
            "economy_rates": dict(rates),
            "building_queue": [],
        },
        12477: {
            "planet_id": 12477,
            "name": "ColA",
            "coords": "02:381:07",
            "planet_type": "normal",
            "temperature": 24,
            "fields_max": 240,
            "resources": [400_000, 400_000, 400_000, 200_000],
            "storage": [2_000_000, 2_000_000, 2_000_000, 2_000_000],
            "energy": {"produced": 2_000, "used": 800},
            "buildings": {"b1": 5, "b2": 5, "b3": 5, "b4": 5, "b5": 6, "b7": 6, "b9": 3, "b10": 6},
            "ships": dict(ships),
            "defense": {},
            "economy_rates": dict(rates),
            "building_queue": [],
        },
        12478: {
            "planet_id": 12478,
            "name": "ColB",
            "coords": "02:382:04",
            "planet_type": "normal",
            "temperature": 20,
            "fields_max": 240,
            "resources": [400_000, 400_000, 400_000, 200_000],
            "storage": [2_000_000, 2_000_000, 2_000_000, 2_000_000],
            "energy": {"produced": 2_000, "used": 800},
            "buildings": {"b1": 5, "b2": 5, "b3": 5, "b4": 5, "b5": 6, "b7": 6, "b9": 3, "b10": 6},
            "ships": dict(ships),
            "defense": {},
            "economy_rates": dict(rates),
            "building_queue": [],
        },
    }


def _spy_reports() -> dict[str, dict[str, object]]:
    return {
        "02:380:04": {
            "owner": "SleepyOne",
            "resources": {"pig_iron": 5_000, "metal": 5_000, "kryptonite": 0, "spice": 0},
            "fleet": {},
            "defense": {},
            "dug_in": False,
            "is_spacia": False,
        },
        "02:381:05": {
            "owner": "IdleTwo",
            "resources": {"pig_iron": 5_000, "metal": 5_000, "kryptonite": 0, "spice": 0},
            "fleet": {},
            "defense": {},
            "dug_in": False,
            "is_spacia": False,
        },
    }


def _ten_mixed_actions() -> list[PlannedAction]:
    return [
        PlannedAction(
            priority="P1",
            kind="STATION",
            planet_id=12478,
            planet_coords="02:382:04",
            target_id=12477,
            target_name="02:381:07 [5x s3]",
            reason="station reserve [5x s3]",
            executable_now=True,
        ),
        PlannedAction(
            priority="P1",
            kind="RECYCLE",
            planet_id=12476,
            planet_coords="02:380:12",
            target_id=11,
            target_level=2,
            target_name="02:380:09",
            reason="recycle debris 1",
            executable_now=True,
        ),
        PlannedAction(
            priority="P1",
            kind="ATTACK",
            planet_id=12476,
            planet_coords="02:380:12",
            target_name="02:380:04",
            reason="Idle raid 1; fleet: 10x Small cargo",
            executable_now=True,
        ),
        PlannedAction(
            priority="P1",
            kind="SPY",
            planet_id=12476,
            planet_coords="02:380:12",
            target_id=10,
            target_level=1,
            target_name="02:380:04",
            reason="spy target 1",
            executable_now=True,
        ),
        PlannedAction(
            priority="P1",
            kind="TRANSPORT",
            planet_id=12476,
            planet_coords="02:380:12",
            target_id=12477,
            target_name="02:381:07",
            cost=Resources(metal=5_000),
            reason="convoy metal",
            executable_now=True,
        ),
        PlannedAction(
            priority="P1",
            kind="THROTTLE_BUILDING",
            planet_id=12477,
            planet_coords="02:381:07",
            target_id=5,
            target_level=100,
            target_name="Fusion plant",
            reason="restore fusion 100%",
            executable_now=True,
        ),
        PlannedAction(
            priority="P1",
            kind="ATTACK",
            planet_id=12477,
            planet_coords="02:381:07",
            target_name="02:381:05",
            reason="Idle raid 2; fleet: 8x Small cargo",
            executable_now=True,
        ),
        PlannedAction(
            priority="P1",
            kind="RECYCLE",
            planet_id=12478,
            planet_coords="02:382:04",
            target_id=11,
            target_level=2,
            target_name="02:382:07",
            reason="recycle debris 2",
            executable_now=True,
        ),
        PlannedAction(
            priority="P1",
            kind="SPY",
            planet_id=12478,
            planet_coords="02:382:04",
            target_id=10,
            target_level=1,
            target_name="02:380:09",
            reason="spy target 2",
            executable_now=True,
        ),
        PlannedAction(
            priority="P2",
            kind="BUILD",
            planet_id=12478,
            planet_coords="02:382:04",
            target_id=1,
            target_level=6,
            target_name="Pig iron mine",
            reason="mine upgrade",
            executable_now=True,
        ),
    ]


@pytest.mark.usefixtures("pg_dsn")
def test_e2e_10_mixed_actions_batch_zero_mid_batch_plans_pages_and_state_parity() -> None:
    clock = FakeClock(1_700_000_000.0)
    srv = FakeSpaceInvasionServer(
        clock=clock,
        planets=_mixed_empire_planets(),
        active_planet_id=12476,
        galaxy_layout="2d_map",
        fleet_form_dialect="standard",
        spy_reports=_spy_reports(),
        deduct_dispatched_ships=True,
    )
    srv.colonize_step2_extra_html = (
        '<label><input type="radio" id="mission_4" name="mission" value="4"/> Station</label>'
    )
    cfg = StrategyConfig(
        planner_mode="ai_planner",
        max_planets=3,
        allow_raids=True,
        allow_transport=True,
        allow_fleetsave=True,
        spy_via_galaxy_bar=True,
        recycle_hit_price_enabled=False,
    )
    actions_10 = _ten_mixed_actions()
    with E2ETestHarness(server=srv, clock=clock, config=cfg) as h:
        assert h.bridge is not None
        h.bridge.ctx.galaxy_debris_amounts.update(
            {
                "02:380:09": {"pig_iron": 5_000, "metal": 0, "kryptonite": 0, "spice": 0},
                "02:382:07": {"pig_iron": 5_000, "metal": 0, "kryptonite": 0, "spice": 0},
            }
        )
        cli = GameApiClient(base_url=h.base_url, timeout=30.0, bot_summary=True, compact_state=True)
        try:
            commands_seen: list[str] = []
            pages_per_action: list[tuple[str, int, int, int]] = []
            plan_calls = 0

            executed_pairs: set[tuple[str, int]] = set()

            class _BatchProxy:
                def automation_scope(self) -> object:
                    return cli.automation_scope()

                def health(self) -> dict[str, object]:
                    return cli.health()

                def get_bot_control(self) -> dict[str, object]:
                    return cli.get_bot_control()

                def get_state(self, *, include_buildings: bool = True) -> GameState:
                    return cli.get_state(include_buildings=include_buildings)

                def send_command(self, payload: dict[str, object]) -> dict[str, object]:
                    nonlocal plan_calls
                    cmd = str(payload.get("command") or "")
                    commands_seen.append(cmd)
                    if cmd == "plan":
                        plan_calls += 1
                        real_plan = cli.send_command({"command": "plan", "refresh": False})
                        rem = [asdict(a) for a in actions_10 if (a.kind, int(a.planet_id)) not in executed_pairs]
                        if not rem:
                            rem = [
                                asdict(
                                    PlannedAction(
                                        priority="P2",
                                        kind="TRANSPORT",
                                        planet_id=12476,
                                        planet_coords="02:380:12",
                                        target_name="Done",
                                        reason="batch complete",
                                        executable_now=False,
                                    )
                                )
                            ]
                        return {**real_plan, "effective_planner_mode": "ai_planner", "actions": rem}
                    # Advance >15s old warm TTL (but <120s) before each dispatch to prove 120s TTL stays warm.
                    clock.advance(20.0)
                    v0 = len(srv.page_view_log)
                    res = cli.send_command(payload)
                    pg_slice = srv.page_view_log[v0:]
                    non_fp = sum(1 for v in pg_slice if v.get("frame") != "F_planets")
                    start_fp = 1 if (pg_slice and pg_slice[0].get("frame") == "F_planets") else 0
                    pages_per_action.append((cmd, len(pg_slice), non_fp, start_fp))
                    assert res["executed"] is True, (cmd, res)
                    assert res["next_action"] is None, cmd
                    assert "state" not in res, cmd
                    assert isinstance(res.get("state_delta"), dict), cmd
                    act_m = res.get("action") or {}
                    executed_pairs.add(
                        (
                            str(act_m.get("kind") or cmd.upper()),
                            int(act_m.get("planet_id") or payload.get("planet_id") or 0),
                        )
                    )
                    return res

                def close(self) -> None:
                    cli.close()

            proxy = _BatchProxy()
            proxy.get_state(include_buildings=True)
            srv.page_view_log.clear()

            with patch.object(
                h.bridge.plan_assembly,
                "plan_with_context",
                wraps=h.bridge.plan_assembly.plan_with_context,
            ) as plan_after_spy:
                tick_res = run_commander_tick(proxy, live=True, max_actions=10, config=cfg, include_buildings=False)

            local_state = tick_res[0]
            outcomes = tick_res[4]
            assert len(outcomes) == 10, (commands_seen, pages_per_action)
            assert commands_seen[0] == "plan", commands_seen
            assert commands_seen[-1] == "plan", commands_seen
            assert set(commands_seen[1:-1]) == {
                "station",
                "recycle",
                "attack",
                "spy",
                "transport",
                "throttle_building",
                "build",
            }
            assert len(commands_seen) == 12
            assert plan_calls == 2
            assert commands_seen.count("plan") == 2
            # Zero `_plan_after` server calls inside any action; only the 2 explicit `plan` RPCs invoke planner.
            assert plan_after_spy.call_count <= 2

            # Warm-state reuse (`start_fp == 0` across 20s steps under 120s TTL) & action page counts.
            for cmd_name, pg_cnt, non_fp, start_fp in pages_per_action:
                if cmd_name in ("station", "transport"):
                    assert start_fp == 0, (cmd_name, pg_cnt, non_fp, start_fp)
                    assert non_fp <= 3 and pg_cnt <= 4, (cmd_name, pg_cnt, non_fp, start_fp)
                elif cmd_name == "attack":
                    # Automated non-Spacia attacks confirm the live galaxy slot via `open_galaxy` (+ planet switch).
                    assert start_fp == 0, (cmd_name, pg_cnt, non_fp, start_fp)
                    assert non_fp <= 5 and pg_cnt <= 6, (cmd_name, pg_cnt, non_fp, start_fp)
                elif cmd_name == "throttle_building":
                    assert start_fp == 0, (cmd_name, pg_cnt, non_fp, start_fp)
                    assert non_fp <= 3 and pg_cnt <= 4, (cmd_name, pg_cnt, non_fp, start_fp)
                elif cmd_name == "spy":
                    assert start_fp == 0, (cmd_name, pg_cnt, non_fp, start_fp)
                    assert pg_cnt <= 2, (cmd_name, pg_cnt, non_fp, start_fp)
                elif cmd_name == "build":
                    assert start_fp == 0, (cmd_name, pg_cnt, non_fp, start_fp)
                    assert non_fp <= 2 and pg_cnt <= 3, (cmd_name, pg_cnt, non_fp, start_fp)

            # End-of-batch state parity against fresh GET /state + plan (same slots, ships, cargo, rates).
            assert isinstance(local_state, GameState)
            fresh_state = cli.get_state(include_buildings=True)
            fresh_plan = cli.send_command({"command": "plan", "refresh": False})
            assert fresh_plan.get("ok") is True
            local_by_pid = {p.planet_id: p for p in local_state.planets}
            fresh_by_pid = {p.planet_id: p for p in fresh_state.planets}
            for pid in (12476, 12477, 12478):
                lp, fp = local_by_pid[pid], fresh_by_pid[pid]
                assert lp.ships == fp.ships, (pid, lp.ships, fp.ships)
                assert lp.resources == fp.resources, (pid, lp.resources, fp.resources)
                assert lp.economy_rates == fp.economy_rates, (pid, lp.economy_rates, fp.economy_rates)
                assert count_in_flight_fleets_for_planet(local_state, lp) == count_in_flight_fleets_for_planet(
                    fresh_state, fp
                )
            print(
                "DISPATCH_SPEED_10_BATCH:",
                f"plans={plan_calls}",
                f"plan_after={plan_after_spy.call_count}",
                f"pages={[(c, t, nfp) for c, t, nfp, _ in pages_per_action]}",
            )
        finally:
            cli.close()


@pytest.mark.usefixtures("pg_dsn")
def test_e2e_home_check_quiet_skips_recompute_logs_home_check_and_alert_preempts_p0() -> None:
    clock = FakeClock(1_700_000_000.0)
    srv = FakeSpaceInvasionServer(
        clock=clock,
        planets=_mixed_empire_planets(),
        active_planet_id=12476,
        fleet_form_dialect="standard",
    )
    srv.enemy_fadata_rows = [
        '{"id": 123, "t": 600, "a": "SPY", "start": "[01:200:01] Raider", "dest": "[02:380:12] Hub"}'
    ]
    cfg = StrategyConfig(planner_mode="ai_planner", max_planets=2, allow_transport=True, allow_fleetsave=True)
    with E2ETestHarness(server=srv, clock=clock, config=cfg) as h:
        cli = GameApiClient(base_url=h.base_url, timeout=30.0, bot_summary=True, compact_state=True)
        try:
            # 1) Unchanged quiet home_check: skipped recompute & formatted as `actual=home_check` (not `none`).
            hc_res = cli.send_command({"command": "home_check"})
            buf = io.StringIO()
            append_api_log(
                None,
                method="POST",
                path="/command",
                status=200,
                payload={"command": "home_check"},
                response=hc_res,
                stream=buf,
            )
            assert "actual=home_check" in buf.getvalue()
            assert "actual=none" not in buf.getvalue()

            # 2) Preemption batch: 3 transports + enemy attack injected after #1 -> P0 escape preempts #2/#3.
            transports = [
                PlannedAction(
                    priority="P2",
                    kind="TRANSPORT",
                    planet_id=12476,
                    planet_coords="02:380:12",
                    target_id=12477,
                    target_name=f"Convoy #{idx} -> 02:381:07",
                    cost=Resources(metal=1_000 * idx),
                    reason=f"convoy {idx}",
                    executable_now=True,
                )
                for idx in (1, 2, 3)
            ]
            cmds: list[str] = []

            class _PreemptProxy:
                def automation_scope(self) -> object:
                    return cli.automation_scope()

                def health(self) -> dict[str, object]:
                    return cli.health()

                def get_bot_control(self) -> dict[str, object]:
                    return cli.get_bot_control()

                def get_state(self, *, include_buildings: bool = True) -> GameState:
                    return cli.get_state(include_buildings=include_buildings)

                def send_command(self, payload: dict[str, object]) -> dict[str, object]:
                    cmd = str(payload.get("command") or "")
                    cmds.append(cmd)
                    if cmd == "plan":
                        real_plan = cli.send_command({"command": "plan", "refresh": False})
                        if srv.hostile_alerts:
                            return real_plan
                        done = cmds.count("transport")
                        return {
                            **real_plan,
                            "effective_planner_mode": "ai_planner",
                            "actions": [asdict(a) for a in transports[done:]],
                        }
                    if cmd == "transport":
                        clock.advance(160.0)
                        res = cli.send_command(payload)
                        srv.hostile_alerts = ["Hostile attack fleet approaching [02:380:12]"]
                        return res
                    return cli.send_command(payload)

                def close(self) -> None:
                    cli.close()

            proxy = _PreemptProxy()
            proxy.get_state(include_buildings=False)
            run_commander_tick(
                proxy, live=True, max_actions=3, config=cfg, include_buildings=False, enemy_spy_watch_active=True
            )
            assert cmds.count("home_check") == 1
            assert cmds.count("transport") == 1
            assert "escape_flight" in cmds
            assert cmds.index("home_check") < cmds.index("escape_flight")
        finally:
            cli.close()


def _run_benchmark_side(*, legacy: bool) -> tuple[float, int, int, int]:
    clock = FakeClock(1_700_000_000.0)
    srv = FakeSpaceInvasionServer(
        clock=clock,
        planets=_mixed_empire_planets(),
        active_planet_id=12476,
        galaxy_layout="2d_map",
        fleet_form_dialect="standard",
        spy_reports=_spy_reports(),
        deduct_dispatched_ships=True,
    )
    srv.colonize_step2_extra_html = (
        '<label><input type="radio" id="mission_4" name="mission" value="4"/> Station</label>'
    )
    cfg = StrategyConfig(
        planner_mode="ai_planner",
        max_planets=3,
        allow_raids=True,
        allow_transport=True,
        spy_via_galaxy_bar=True,
        recycle_hit_price_enabled=False,
    )
    with E2ETestHarness(server=srv, clock=clock, config=cfg) as h:
        assert h.bridge is not None
        h.bridge.ctx.galaxy_debris_amounts.update(
            {
                "02:380:09": {"pig_iron": 5_000, "metal": 0, "kryptonite": 0, "spice": 0},
                "02:382:07": {"pig_iron": 5_000, "metal": 0, "kryptonite": 0, "spice": 0},
            }
        )
        base_st = h.bridge.ctx.last_state
        if base_st is not None:
            offers = tuple(
                BuildingOffer(
                    building_id=b,
                    name=f"B{b}",
                    current_level=5,
                    target_level=6,
                    cost=Resources(10_000, 10_000, 5_000, 1_000),
                    can_build=True,
                    status_text="Build",
                    build_href=f"indexInternal.es?action=internalBuildings&bau={b}",
                )
                for b in range(1, 12)
            )
            extra = [
                PlanetState(
                    planet_id=20_200 + i,
                    name=f"Scale-{i}",
                    coords=f"04:{100 + i}:05",
                    planet_type="normal",
                    temperature=20,
                    fields_used=50,
                    fields_max=250,
                    energy=EnergyBalance(1_000, 400),
                    resources=Resources(100_000, 100_000, 50_000, 20_000),
                    storage=Resources(1_000_000, 1_000_000, 1_000_000, 1_000_000),
                    buildings={"b1": 5, "b5": 6, "b10": 5},
                    ships={"s1": 20, "s3": 20},
                    building_offers=offers,
                )
                for i in range(11)
            ]
            raid_targets = tuple(
                {
                    "coords": f"05:{1 + i // 15:03d}:{(i % 15) + 1:02d}",
                    "target_coords": f"05:{1 + i // 15:03d}:{(i % 15) + 1:02d}",
                    "owner": f"Idle_{i}",
                    "status_color": "yellow",
                    "is_inactive": True,
                    "is_spacia": False,
                    "last_scanned_ts": 1_700_000_000.0,
                    "last_spied_ts": 1_700_000_000.0,
                    "total_res": 200_000,
                    "pig_iron": 80_000,
                    "metal": 60_000,
                    "kryptonite": 40_000,
                    "spice": 20_000,
                    "report_notes": "Clean farm telemetry. " * 40,
                }
                for i in range(150)
            )
            queues = tuple(
                QueueJob(category="fleet", name=f"Save {i}", remaining_seconds=3600.0, finish_ts=1_700_003_600.0)
                for i in range(40)
            )
            h.bridge.ctx.last_state = GameState(
                universe_id=base_st.universe_id,
                user_id=base_st.user_id,
                nickname=base_st.nickname,
                active_planet_id=base_st.active_planet_id,
                planets=(*base_st.planets, *extra),
                raid_targets=raid_targets,
                active_queues=queues,
                researches=base_st.researches,
                timestamp=base_st.timestamp,
            )

        actions_10 = _ten_mixed_actions()[:9] + [
            PlannedAction(
                priority="P2",
                kind="SPY",
                planet_id=12476,
                planet_coords="02:380:12",
                target_id=10,
                target_level=1,
                target_name="02:381:05",
                reason="spy 3",
                executable_now=True,
            )
        ]
        cli = GameApiClient(
            base_url=h.base_url,
            timeout=30.0,
            bot_summary=not legacy,
            compact_state=not legacy,
        )
        try:
            with patch.object(
                h.bridge.plan_assembly,
                "plan_with_context",
                wraps=h.bridge.plan_assembly.plan_with_context,
            ) as planner_spy:
                if legacy:
                    cli.get_state(include_buildings=True)
                    srv.page_view_log.clear()
                    t0 = time.perf_counter()
                    cli.send_command({"command": "plan", "refresh": False})
                    plans = 1
                    for act in actions_10:
                        clock.advance(20.0)
                        res = cli.send_command(
                            {
                                "command": act.kind.lower(),
                                "planet_id": act.planet_id,
                                **({"dest_planet_id": act.target_id} if act.kind in ("STATION", "TRANSPORT") else {}),
                                **(
                                    {"target_coords": act.target_name.split()[0]}
                                    if act.kind in ("STATION", "RECYCLE", "ATTACK", "SPY", "TRANSPORT")
                                    else {}
                                ),
                                **({"ships": {"s3": 5}} if act.kind == "STATION" else {}),
                                **({"resources": {"metal": 5_000}} if act.kind == "TRANSPORT" else {}),
                                **(
                                    {"quantity": 2}
                                    if act.kind == "RECYCLE"
                                    else {"quantity": 1}
                                    if act.kind == "SPY"
                                    else {}
                                ),
                                **(
                                    {"building_id": act.target_id, "percentage": act.target_level}
                                    if act.kind == "THROTTLE_BUILDING"
                                    else {}
                                ),
                                "dry_run": False,
                            }
                        )
                        assert res["executed"] is True, res
                        cli.send_command({"command": "plan", "refresh": False})
                        plans += 1
                    return time.perf_counter() - t0, len(srv.page_view_log), plans, planner_spy.call_count

                cmds: list[str] = []

                class _FastProxy:
                    def automation_scope(self) -> object:
                        return cli.automation_scope()

                    def health(self) -> dict[str, object]:
                        return cli.health()

                    def get_bot_control(self) -> dict[str, object]:
                        return cli.get_bot_control()

                    def get_state(self, *, include_buildings: bool = True) -> GameState:
                        return cli.get_state(include_buildings=include_buildings)

                    def send_command(self, payload: dict[str, object]) -> dict[str, object]:
                        cmd = str(payload.get("command") or "")
                        cmds.append(cmd)
                        if cmd == "plan":
                            real_plan = cli.send_command({"command": "plan", "refresh": False})
                            done = len([c for c in cmds if c != "plan"])
                            return {
                                **real_plan,
                                "effective_planner_mode": "ai_planner",
                                "actions": [asdict(a) for a in actions_10[done:]],
                            }
                        clock.advance(20.0)
                        res = cli.send_command(payload)
                        assert res["executed"] is True, (cmd, res)
                        return res

                    def close(self) -> None:
                        cli.close()

                cli.get_state(include_buildings=True)
                srv.page_view_log.clear()
                t0 = time.perf_counter()
                run_commander_tick(_FastProxy(), live=True, max_actions=10, config=cfg, include_buildings=False)
                return time.perf_counter() - t0, len(srv.page_view_log), cmds.count("plan"), planner_spy.call_count
        finally:
            cli.close()


@pytest.mark.usefixtures("pg_dsn")
def test_e2e_before_vs_after_commit_1_harness_benchmark() -> None:
    b_el, b_pg, b_plans, b_calls = _run_benchmark_side(legacy=True)
    a_el, a_pg, a_plans, a_calls = _run_benchmark_side(legacy=False)
    print(
        f"DISPATCH_SPEED_BENCH: before={b_el / 10:.3f}s/disp ({b_pg / 10:.2f} pg/disp, plans={b_plans}, planner_calls={b_calls}) "
        f"after={a_el / 10:.3f}s/disp ({a_pg / 10:.2f} pg/disp, plans={a_plans}, planner_calls={a_calls})"
    )
    assert b_plans == 11
    assert a_plans == 2
    assert b_calls > a_calls
    assert a_pg <= b_pg
    assert a_el < b_el
