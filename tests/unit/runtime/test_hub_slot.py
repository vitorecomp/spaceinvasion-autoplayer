"""Regression tests for Package 1 (hub-slot): faData pairing, observed slot floor, P0 cooldown exemption, and alerts."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict
import json
from pathlib import Path
import time
from unittest.mock import MagicMock, patch

from backend.core.config import StrategyConfig
from backend.core.model import (
    EnergyBalance,
    FleetAlert,
    GameState,
    PlannedAction,
    PlanetState,
    QueueJob,
    Resources,
    count_in_flight_fleets_for_planet,
    game_state_to_dict,
)
from backend.db.config_store import save_strategy_config
from backend.parsing.overview import parse_home_fadata_fleets
from backend.runtime.bridge import GameApiBridge
from backend.runtime.commander.executor import run_commander_tick
from backend.runtime.commander.payloads import hold_busy_fleet_slots
from backend.session.executor import ExecutionResult


def _now_ts() -> float:
    return time.time()


def _cfg(*, starbase_standing_save_enabled: bool = True) -> StrategyConfig:
    return StrategyConfig(
        planner_mode="heuristic",
        allow_fleetsave=True,
        starbase_standing_save_enabled=starbase_standing_save_enabled,
        colony_escape_reserved_slots=1,
        ai_slot_saturation_enabled=True,
    )


def _make_bridge(tmp_path: Path, pg_dsn: str, *, cfg: StrategyConfig | None = None) -> GameApiBridge:
    cfg_path = tmp_path / "config.json"
    save_strategy_config(cfg or _cfg(), cfg_path)
    return GameApiBridge(
        debug_port=0,
        config_path=cfg_path,
        db_path=pg_dsn,
        log_dir=tmp_path / "logs",
        ensure_session_fn=lambda: None,
    )


def _hub(
    *,
    ships: dict[str, int] | None = None,
    resources: Resources | None = None,
    b10: int = 14,
) -> PlanetState:
    return PlanetState(
        planet_id=12476,
        name="Hub",
        coords="02:380:12",
        planet_type="normal",
        temperature=20,
        fields_used=160,
        fields_max=300,
        resources=resources or Resources(500_000, 10_000_000, 6_000_000, 2_000_000),
        storage=Resources(100_000_000, 100_000_000, 100_000_000, 100_000_000),
        energy=EnergyBalance(produced=25_000, used=15_000),
        buildings={"b1": 28, "b2": 26, "b3": 24, "b4": 22, "b5": 27, "b7": 10, "b8": 12, "b9": 13, "b10": b10},
        ships=dict(ships or {}),
    )


def _colony(planet_id: int = 12470, coords: str = "02:380:08") -> PlanetState:
    return PlanetState(
        planet_id=planet_id,
        name="Colony",
        coords=coords,
        planet_type="normal",
        temperature=25,
        fields_used=110,
        fields_max=300,
        resources=Resources(200_000, 1_500_000, 800_000, 500_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        energy=EnergyBalance(produced=20_000, used=15_000),
        buildings={"b1": 22, "b2": 20, "b3": 18, "b4": 16, "b7": 8, "b8": 6, "b9": 8, "b10": 6},
        ships={"s3": 20},
    )


def _parsed_queues(
    count: int,
    *,
    standing_saves: int = 2,
    origin: str = "02:380:12",
) -> tuple[QueueJob, ...]:
    jobs: list[QueueJob] = []
    for idx in range(standing_saves):
        cnt = 12 if idx == 0 else 74
        jobs.append(
            QueueJob(
                category="fleet",
                name="Escape flight -> [02:380:08] Colony",
                detail=f"Outbound · {cnt}x Imperial starbase",
                remaining_seconds=10_000.0 + idx * 600.0,
                origin_coords=origin,
            )
        )
    for idx in range(max(0, count - standing_saves)):
        sys_id = 100 + idx
        jobs.append(
            QueueJob(
                category="fleet",
                name=f"Attack -> [02:{sys_id:03d}:11] Target",
                detail="Outbound · 6x Small Transporter",
                remaining_seconds=500.0 + idx * 30.0,
                origin_coords=origin,
            )
        )
    return tuple(jobs)


def _state(
    hub: PlanetState,
    *,
    queues: tuple[QueueJob, ...] = (),
    alerts: tuple[FleetAlert, ...] = (),
    ts: float | None = None,
) -> GameState:
    return GameState(
        universe_id=31,
        user_id=103603,
        nickname="Cmdr",
        timestamp=_now_ts() if ts is None else ts,
        speedup_factor=20.0,
        active_planet_id=hub.planet_id,
        planets=(hub, _colony()),
        researches={"r1": 14, "r2": 10, "r8": 12, "r15": 2},
        active_queues=queues,
        fleet_alerts=alerts,
    )


def _p0_escape(
    planet_id: int = 12476, *, reason: str = "Hostile fleet inbound", executable_now: bool = True
) -> PlannedAction:
    return PlannedAction(
        priority="P0",
        kind="ESCAPE_FLIGHT",
        planet_id=planet_id,
        planet_coords="02:380:12",
        target_id=12470,
        target_name="Escape flight -> [02:380:08] (ALL ships + resources)",
        cost=Resources(spice=2_000),
        missing=Resources(),
        reason=reason,
        executable_now=executable_now,
    )


def _mock_client() -> MagicMock:
    client = MagicMock()
    client.current_url = "https://w1-uni31.spaceinvasion.bitmeup.com/index.php"
    return client


def _fadata_html(rows: list[dict[str, object]]) -> str:
    payload = [{"title": "Own fleets", "data": rows}]
    return f"<html><body><script>var faData = {json.dumps(payload)};</script></body></html>"


def test_fadata_keeps_returning_flights_with_different_outbound_and_reappearing_rows() -> None:
    # Exact #1002 shape: 10 other outbound attacks + 2 earlier returns (#12341, #12402)
    # sharing (mission, origin, dest, ships) with newer outbound raids (#12525, #12546)
    # plus 2 standing starbase saves -> all 14 rows must be kept!
    rows: list[dict[str, object]] = [
        {
            "id": 12341,
            "t": 40,
            "a": "ATTACK",
            "return": True,
            "start": "[02:380:12] Hub",
            "dest": "[02:160:13] Spacia",
            "tt": "6x Small Transporter",
        },
        {
            "id": 12525,
            "t": 520,
            "a": "ATTACK",
            "return": False,
            "start": "[02:380:12] Hub",
            "dest": "[02:160:13] Spacia",
            "tt": "6x Small Transporter",
        },
        {
            "id": 12402,
            "t": 95,
            "a": "ATTACK",
            "return": True,
            "start": "[02:380:12] Hub",
            "dest": "[02:247:14] Spacia",
            "tt": "4x Small Transporter",
        },
        {
            "id": 12546,
            "t": 610,
            "a": "ATTACK",
            "return": False,
            "start": "[02:380:12] Hub",
            "dest": "[02:247:14] Spacia",
            "tt": "4x Small Transporter",
        },
        {
            "id": 12601,
            "t": 11_400,
            "a": "ESCAPE",
            "return": False,
            "start": "[02:380:12] Hub",
            "dest": "[02:380:08] Colony",
            "tt": "12x Imperial starbase",
        },
        {
            "id": 12602,
            "t": 12_100,
            "a": "ESCAPE",
            "return": False,
            "start": "[02:380:12] Hub",
            "dest": "[02:380:08] Colony",
            "tt": "74x Imperial starbase",
        },
    ]
    for i in range(8):
        rows.append(
            {
                "id": 12550 + i,
                "t": 700 + i * 25,
                "a": "ATTACK",
                "return": False,
                "start": "[02:380:12] Hub",
                "dest": f"[02:{170 + i:03d}:09] Spacia",
                "tt": "5x Small Transporter",
            }
        )

    jobs = parse_home_fadata_fleets(_fadata_html(rows), ref_now=_now_ts())
    assert len(jobs) == 14
    details_and_names = [(j.name, j.detail) for j in jobs]
    assert any("02:160:13" in n and "Return" in d for n, d in details_and_names)
    assert any("02:160:13" in n and "Outbound" in d for n, d in details_and_names)
    assert any("02:247:14" in n and "Return" in d for n, d in details_and_names)
    assert any("02:247:14" in n and "Outbound" in d for n, d in details_and_names)
    assert sum(1 for _n, d in details_and_names if "Imperial starbase" in d) == 2

    # 1-to-1 shadow deduplication: an outbound flight (t=520) pairs with its shadow return
    # (t=1040 >= 2*520-2), leaving an unrelated earlier returning flight (t=40) intact -> 2 total.
    mixed_rows: list[dict[str, object]] = [
        rows[0],  # earlier return #12341 (t=40)
        rows[1],  # outbound #12525 (t=520)
        {
            "id": 12525,
            "t": 1040,
            "a": "ATTACK",
            "return": True,
            "start": "[02:380:12] Hub",
            "dest": "[02:160:13] Spacia",
            "tt": "6x Small Transporter",
        },
        # Second pair with two returning flights (t=95 real return + t=1220 shadow for t=610 outbound) -> 2 kept.
        rows[2],  # earlier return #12402 (t=95)
        rows[3],  # outbound #12546 (t=610)
        {
            "id": 99999,
            "t": 1220,
            "a": "ATTACK",
            "return": True,
            "start": "[02:380:12] Hub",
            "dest": "[02:247:14] Spacia",
            "tt": "4x Small Transporter",
        },
    ]
    mixed_jobs = parse_home_fadata_fleets(_fadata_html(mixed_rows), ref_now=_now_ts())
    assert len(mixed_jobs) == 4
    assert sum(1 for j in mixed_jobs if "02:160:13" in j.name) == 2
    assert sum(1 for j in mixed_jobs if "02:247:14" in j.name) == 2


def test_observed_fleet_slots_filled_floor_persists_and_governs_slot_holds(pg_dsn: str, tmp_path: Path) -> None:
    cfg = _cfg()
    hub = _hub(ships={"s3": 40, "s10": 10, "s16": 0}, b10=14)
    st_12_parsed = _state(hub, queues=_parsed_queues(12, standing_saves=2))

    bridge = _make_bridge(tmp_path, pg_dsn, cfg=cfg)
    try:
        # Before observation, parsed count is 12; fleet page observes 14/14 filled.
        bridge.ledgers.record_observed_fleet_slots_locked(hub, 14, filled=14, state=st_12_parsed)
        enriched = bridge.ledgers.attach_raid_stats(st_12_parsed)
        assert int(enriched.raid_stats["fleet_slots_filled"]["12476"]) == 14
        assert count_in_flight_fleets_for_planet(enriched, hub) == 14

        raid = PlannedAction(
            priority="P2",
            kind="ATTACK",
            planet_id=12476,
            planet_coords="02:380:12",
            target_name="Attack [02:381:01] Spacia",
            reason="Raid",
            executable_now=True,
        )
        loan = PlannedAction(
            priority="P1",
            kind="TRANSPORT",
            planet_id=12476,
            planet_coords="02:380:12",
            target_id=12470,
            target_name="Transport -> [02:380:08] Colony",
            reason="[Hub Loan] Convoy",
            executable_now=True,
        )
        spy = PlannedAction(
            priority="P2",
            kind="SPY",
            planet_id=12476,
            planet_coords="02:380:12",
            target_name="Spy [02:381:01]",
            reason="Scan",
            executable_now=True,
        )
        standing_save = PlannedAction(
            priority="P1",
            kind="ESCAPE_FLIGHT",
            planet_id=12476,
            planet_coords="02:380:12",
            target_id=12470,
            target_name="Escape flight -> [02:380:08] Colony",
            reason="Standing starbase save [Standing save]",
            executable_now=True,
        )
        held_14 = bridge.ledgers.apply_fleet_slot_holds(enriched, [raid, loan, spy, standing_save], cfg=cfg)
        assert all(not act.executable_now for act in held_14)

        # Update to 13/14 filled (slot 14 reserved for Hub starbase escape): non-P0 held, P0 allowed.
        bridge.ledgers.record_observed_fleet_slots_locked(hub, 14, filled=13, state=st_12_parsed)
        enriched_13 = bridge.ledgers.attach_raid_stats(st_12_parsed)
        assert count_in_flight_fleets_for_planet(enriched_13, hub) == 13
        p0_esc = _p0_escape()
        res_13 = bridge.ledgers.apply_fleet_slot_holds(enriched_13, [raid, loan, standing_save, p0_esc], cfg=cfg)
        assert [a.executable_now for a in res_13] == [False, False, False, True]

        # Re-seed 14/14 and reopen bridge from PostgreSQL to verify persistence.
        bridge.ledgers.record_observed_fleet_slots_locked(hub, 14, filled=14, state=st_12_parsed)
    finally:
        bridge.close()

    bridge_reopened = _make_bridge(tmp_path, pg_dsn, cfg=cfg)
    try:
        reopened_enriched = bridge_reopened.ledgers.attach_raid_stats(st_12_parsed)
        assert int(reopened_enriched.raid_stats["fleet_slots_filled"]["12476"]) == 14
        assert count_in_flight_fleets_for_planet(reopened_enriched, hub) == 14

        # Once the fleet page observes 12/14 filled, slots open up again.
        bridge_reopened.ledgers.record_observed_fleet_slots_locked(hub, 14, filled=12, state=st_12_parsed)
        opened = bridge_reopened.ledgers.attach_raid_stats(st_12_parsed)
        assert count_in_flight_fleets_for_planet(opened, hub) == 12
    finally:
        bridge_reopened.close()


def test_1714_1720_hub_incident_p0_bypasses_cooldown_and_always_alerts(pg_dsn: str, tmp_path: Path) -> None:
    cfg = _cfg()
    now = _now_ts()
    # 0x s16 docked, 12 parsed fleets (incl. 2 standing saves), 2 dropped returns -> 14/14 real slots filled.
    hub = _hub(ships={"s3": 45, "s11": 10}, b10=14)
    queues_12 = _parsed_queues(12, standing_saves=2)
    transport_act = PlannedAction(
        priority="P2",
        kind="TRANSPORT",
        planet_id=12476,
        planet_coords="02:380:12",
        target_id=12470,
        target_name="Transport -> [02:380:08] Colony",
        reason="Surplus convoy",
        executable_now=True,
    )

    bridge = _make_bridge(tmp_path, pg_dsn, cfg=cfg)
    try:
        st_1714 = _state(hub, queues=queues_12, ts=now)
        busy_res = ExecutionResult(
            executed=False,
            dry_run=False,
            action=transport_act,
            message="Aborted: Fleet bases full (14/14 filled on [02:380:12]) — no ship input fields found on internalFleet.",
            observed_fleet_slots_available=14,
            observed_fleet_slots_filled=14,
            target_block_reason="fleet_slot_busy",
        )
        with patch("backend.session.executor.ActionExecutor.execute_action", return_value=busy_res):
            summary = bridge.execution.execute_and_summarize(
                "transport", _mock_client(), st_1714, transport_act, dry_run=False
            )
        assert summary["executed"] is False

        # Cooldown was armed for Hub 12476 AND observed_fleet_slots_filled=14 persisted.
        cooldowns = bridge.ledgers.get_fleet_slot_cooldowns()
        assert float(cooldowns.get("12476", 0.0) or 0.0) > 0.0

        # Hostile RAIDER wave arrives during the cooldown window.
        hostile_alert = FleetAlert(
            mission="ATTACK",
            hostile=True,
            attacker="Raider",
            summary="Enemy Attack -> [02:380:12]",
            target_coords="02:380:12",
            origin_coords="02:390:04",
            remaining_seconds=360.0,
        )
        st_wave = bridge.ledgers.attach_raid_stats(_state(hub, queues=queues_12, alerts=(hostile_alert,), ts=now + 5.0))
        p0_esc = _p0_escape()

        # Both bridge and commander cooldown filters MUST exempt P0 ESCAPE_FLIGHT.
        cd_after_bridge = bridge.ledgers.apply_fleet_slot_cooldowns([p0_esc, transport_act])
        assert cd_after_bridge[0].executable_now is True
        assert cd_after_bridge[1].executable_now is False
        cd_after_cmd = hold_busy_fleet_slots([p0_esc, transport_act], {12476: 760.0})
        assert cd_after_cmd[0].executable_now is True
        assert cd_after_cmd[1].executable_now is False

        # 1) Plan stage notes 14/14 slot block with 0 s16 docked (emitting runtime_event + error ui_notification)
        #    while keeping P0 ESCAPE_FLIGHT executable_now=True so live preflight still attempts it.
        held_plan = bridge.ledgers.apply_fleet_slot_holds(st_wave, [p0_esc], cfg=cfg)
        assert held_plan[0].executable_now is True
        assert bridge.ctx.db is not None
        evs_hold = [e for e in bridge.ctx.db.get_runtime_events(limit=20) if e.get("kind") == "escape_blocked_no_slot"]
        notifs_hold = [
            n
            for n in bridge.ctx.db.get_notifications(status="unread", limit=20)
            if n.get("category") == "escape_blocked_no_slot" and n.get("severity") == "error"
        ]
        assert len(evs_hold) >= 1
        assert len(notifs_hold) >= 1

        # 2) Live execute attempt bypasses cached slot/cooldown preflight holds and hits live 14/14 on internalFleet
        #    with 0 s16 docked & active cooldown -> ALWAYS emits escape_blocked_no_slot + error ui_notification.
        exec_alert_14 = FleetAlert(
            mission="ATTACK",
            hostile=True,
            attacker="Raider-Exec14",
            summary="Enemy Attack -> [02:380:12]",
            target_coords="02:380:12",
            origin_coords="02:390:05",
            remaining_seconds=365.0,
        )
        st_exec_14 = bridge.ledgers.attach_raid_stats(
            _state(hub, queues=queues_12, alerts=(exec_alert_14,), ts=now + 5.5)
        )
        p0_exec_abort = ExecutionResult(
            executed=False,
            dry_run=False,
            action=p0_esc,
            message="Aborted: Fleet bases full (14/14 filled on [02:380:12]) — no ship input fields found on internalFleet.",
            observed_fleet_slots_available=14,
            observed_fleet_slots_filled=14,
            target_block_reason="fleet_slot_busy",
        )
        with patch("backend.session.executor.ActionExecutor.execute_action", return_value=p0_exec_abort):
            abort_summary = bridge.execution.execute_and_summarize(
                "escape_flight", _mock_client(), st_exec_14, p0_esc, dry_run=False
            )
        assert abort_summary["executed"] is False
        evs_after_exec = [
            e for e in bridge.ctx.db.get_runtime_events(limit=20) if e.get("kind") == "escape_blocked_no_slot"
        ]
        notifs_after_exec = [
            n
            for n in bridge.ctx.db.get_notifications(status="unread", limit=20)
            if n.get("category") == "escape_blocked_no_slot" and n.get("severity") == "error"
        ]
        assert any(dict(e.get("details") or {}).get("stage") == "execute" for e in evs_after_exec)
        assert len(notifs_after_exec) >= 2

        # 3) Live execute-stage abort (when state looked <14 preflight, then internalFleet reported 14/14)
        #    also records escape_blocked_no_slot (stage="execute") AND error ui_notification.
        exec_alert = FleetAlert(
            mission="ATTACK",
            hostile=True,
            attacker="Raider-Exec",
            summary="Enemy Attack -> [02:380:12]",
            target_coords="02:380:12",
            origin_coords="02:390:06",
            remaining_seconds=370.0,
        )
        bridge.ledgers.record_observed_fleet_slots_locked(hub, 14, filled=12, state=st_1714)
        st_12_only = bridge.ledgers.attach_raid_stats(_state(hub, queues=queues_12, alerts=(exec_alert,), ts=now + 6.0))
        with patch("backend.session.executor.ActionExecutor.execute_action", return_value=p0_exec_abort):
            exec_abort_summary = bridge.execution.execute_and_summarize(
                "escape_flight", _mock_client(), st_12_only, p0_esc, dry_run=False
            )
        assert exec_abort_summary["executed"] is False
        evs_stage_exec = [
            e for e in bridge.ctx.db.get_runtime_events(limit=20) if e.get("kind") == "escape_blocked_no_slot"
        ]
        assert sum(1 for e in evs_stage_exec if dict(e.get("details") or {}).get("stage") == "execute") >= 2
        assert (
            len(
                [
                    n
                    for n in bridge.ctx.db.get_notifications(status="unread", limit=20)
                    if n.get("category") == "escape_blocked_no_slot" and n.get("severity") == "error"
                ]
            )
            >= 3
        )
    finally:
        bridge.close()


def test_p0_cooldown_hold_alerts_and_non_slot_negative_controls(pg_dsn: str, tmp_path: Path) -> None:
    cfg = _cfg()
    now = _now_ts()
    hub = _hub(ships={"s3": 45, "s11": 10}, b10=14)
    queues_12 = _parsed_queues(12, standing_saves=2)
    hostile_alert = FleetAlert(
        mission="ATTACK",
        hostile=True,
        attacker="Raider",
        summary="Enemy Attack -> [02:380:12]",
        target_coords="02:380:12",
        origin_coords="02:390:04",
        remaining_seconds=360.0,
    )

    bridge = _make_bridge(tmp_path, pg_dsn, cfg=cfg)
    try:
        # 1) Negative controls on fresh DB: P1 standing save and P0 fuel-wait must NOT emit escape_blocked_no_slot.
        st_neg = _state(hub, queues=queues_12, alerts=(hostile_alert,), ts=now)
        bridge.ledgers.record_observed_fleet_slots_locked(hub, 14, filled=14, state=st_neg)
        st_neg = bridge.ledgers.attach_raid_stats(st_neg)
        standing_p1 = PlannedAction(
            priority="P1",
            kind="ESCAPE_FLIGHT",
            planet_id=12476,
            planet_coords="02:380:12",
            target_id=12470,
            target_name="Escape flight -> [02:380:08] Colony",
            reason="Standing starbase save (~20m window) [Standing save]",
            executable_now=True,
        )
        p0_fuel_wait = PlannedAction(
            priority="P0",
            kind="ESCAPE_FLIGHT",
            planet_id=12476,
            planet_coords="02:380:12",
            target_id=12470,
            target_name="Escape flight -> [02:380:08] Colony",
            missing=Resources(spice=50_000),
            reason="Insufficient Spice for escape (missing 50,000)",
            executable_now=False,
        )
        bridge.ledgers.apply_fleet_slot_holds(st_neg, [standing_p1, p0_fuel_wait], cfg=cfg)
        assert bridge.ctx.db is not None
        assert [
            e for e in bridge.ctx.db.get_runtime_events(limit=20) if e.get("kind") == "escape_blocked_no_slot"
        ] == []
        assert [
            n
            for n in bridge.ctx.db.get_notifications(status="unread", limit=20)
            if n.get("category") == "escape_blocked_no_slot"
        ] == []

        # 2) Cooldown-held P0 ESCAPE_FLIGHT even with <14 parsed queues MUST emit escape_blocked_no_slot + error notif.
        bridge.ledgers.record_observed_fleet_slots_locked(hub, 14, filled=12, state=st_neg)
        st_12 = bridge.ledgers.attach_raid_stats(_state(hub, queues=queues_12, alerts=(hostile_alert,), ts=now + 1.0))
        p0_cd_held = _p0_escape(reason="Fleet slot cooldown (~12m) - held", executable_now=False)
        bridge.ledgers.apply_fleet_slot_holds(st_12, [p0_cd_held], cfg=cfg)
        evs_cd = [e for e in bridge.ctx.db.get_runtime_events(limit=20) if e.get("kind") == "escape_blocked_no_slot"]
        notifs_cd = [
            n
            for n in bridge.ctx.db.get_notifications(status="unread", limit=20)
            if n.get("category") == "escape_blocked_no_slot" and n.get("severity") == "error"
        ]
        assert len(evs_cd) == 1
        assert len(notifs_cd) == 1
    finally:
        bridge.close()


def test_commander_tick_dispatches_p0_escape_through_stale_cooldown_at_13_of_14(pg_dsn: str, tmp_path: Path) -> None:
    cfg = _cfg()
    now = _now_ts()
    hub = _hub(ships={"s3": 45}, b10=14)
    queues_12 = _parsed_queues(12, standing_saves=2)
    hostile_alert = FleetAlert(
        mission="ATTACK",
        hostile=True,
        attacker="Raider",
        summary="Enemy Attack -> [02:380:12]",
        target_coords="02:380:12",
        origin_coords="02:390:04",
        remaining_seconds=300.0,
    )

    bridge = _make_bridge(tmp_path, pg_dsn, cfg=cfg)
    sent_commands: list[dict[str, object]] = []

    class _StubCommanderApi:
        def __init__(self, st: GameState) -> None:
            self._state = st

        def health(self) -> Mapping[str, object]:
            return {"ok": True}

        def get_bot_control(self) -> Mapping[str, object]:
            return {}

        def get_state(self, *, include_buildings: bool = True) -> GameState:
            _ = include_buildings
            return self._state

        def send_command(self, payload: dict[str, object]) -> Mapping[str, object]:
            cmd = str(payload.get("command") or "")
            if cmd == "plan":
                acts, _ = bridge.plan_assembly.plan_with_summary(self._state, config=cfg)
                return {"ok": True, "state": game_state_to_dict(self._state), "actions": [asdict(a) for a in acts]}
            sent_commands.append(dict(payload))
            if cmd == "escape_flight":
                return {
                    "ok": True,
                    "executed": True,
                    "dry_run": bool(payload.get("dry_run", False)),
                    "message": "Dispatched P0 escape in 14th slot",
                }
            return {"ok": False, "executed": False, "message": f"unexpected {cmd}"}

        def close(self) -> None:
            return None

    try:
        st_13 = _state(hub, queues=queues_12, alerts=(hostile_alert,), ts=now)
        bridge.ledgers.record_observed_fleet_slots_locked(hub, 14, filled=13, state=st_13)
        st_enriched = bridge.ledgers.attach_raid_stats(st_13)
        api = _StubCommanderApi(st_enriched)
        active_fsc = {12476: 720.0}
        held_check = hold_busy_fleet_slots(
            [
                _p0_escape(),
                PlannedAction(
                    priority="P2",
                    kind="TRANSPORT",
                    planet_id=12476,
                    planet_coords="02:380:12",
                    target_id=12470,
                    target_name="Transport -> [02:380:08] Colony",
                    reason="Surplus convoy",
                    executable_now=True,
                ),
            ],
            active_fsc,
        )
        assert [a.executable_now for a in held_check] == [True, False]

        _out_st, actual, actual_res, _next_act, outcomes = run_commander_tick(
            api,
            live=True,
            max_actions=1,
            config=cfg,
            fleet_slot_cooldowns=active_fsc,
        )
        assert [c.get("command") for c in sent_commands] == ["escape_flight"]
        assert actual is not None and actual.priority == "P0" and actual.kind == "ESCAPE_FLIGHT"
        assert actual_res is not None and actual_res.get("executed") is True
        assert outcomes and outcomes[0].get("executed") is True
    finally:
        bridge.close()
