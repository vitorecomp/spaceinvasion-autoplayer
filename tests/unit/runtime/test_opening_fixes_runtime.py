"""Runtime unit tests for Stage A (`opening-fixes`) Rule 3 fixes & tutorial wide-sweep hold."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock

from backend.core.model import (
    EnergyBalance,
    GameState,
    PlanetState,
    PlannedAction,
    QueueJob,
    Resources,
    TutorialStatus,
    TutorialTask,
)
from backend.planner.heuristics import plan_actions
from backend.runtime.bridge import GameApiBridge
from backend.session.executor import ActionExecutor


def _planet(
    pid: int, coords: str, *, b10: int = 6, fields_max: int = 230, ships: dict[str, int] | None = None
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"P{pid}",
        coords=coords,
        planet_type="normal",
        temperature=24,
        fields_used=0 if fields_max < 300 else 10,
        fields_max=fields_max,
        resources=Resources(50_000, 30_000, 50_000, 20_000),
        storage=Resources(500_000, 500_000, 500_000, 500_000),
        energy=EnergyBalance(1000, 400),
        buildings={"b1": 0 if fields_max < 300 else 6, "b10": b10},
        ships=ships or {},
    )


def test_colonize_and_transport_preflight_block_exhausted_slots_before_browser(pg_dsn: str, tmp_path: Path) -> None:
    p = _planet(101, "02:380:12", b10=6, ships={"s8": 1, "s1": 4})
    flights = tuple(
        QueueJob(
            "fleet", f"Recycle -> [02:380:0{i}]", remaining_seconds=120.0, detail="Outbound", origin_coords="02:380:12"
        )
        for i in range(1, 7)
    )
    st = GameState(31, 1, "pilot", 1000.0, (p,), active_planet_id=101, active_queues=flights)
    bridge = GameApiBridge(
        debug_port=0,
        config_path=tmp_path / "cfg.json",
        db_path=pg_dsn,
        log_dir=tmp_path / "logs",
        ensure_session_fn=lambda: None,
    )
    try:
        cfg_res = bridge.handle_command(
            {"command": "update_config", "config": {"allow_colonize": True, "allow_transport": True}}
        )
        assert cfg_res.get("ok") is True
        # Learn 6 slots at b10=6 via persisted metadata across bridge reload.
        bridge.ctx.observed_fleet_slot_base_offset = 0
        bridge.ctx.observed_fleet_slots_by_pid[101] = (6, 6)
        bridge.lifecycle.persist_runtime_state()

        mock_client = MagicMock()
        col_act = PlannedAction(
            priority="P1",
            kind="COLONIZE",
            planet_id=101,
            planet_coords="02:380:12",
            target_id=8,
            target_level=1,
            target_name="Colonize -> 02:380:08 (315 fields)",
            reason="Colonize test",
            executable_now=True,
        )
        res_col = bridge.execution.execute_and_summarize("colonize", mock_client, st, col_act, dry_run=False)
        assert res_col["executed"] is False
        assert "no free fleet slot" in str(res_col["message"]).lower()
        assert mock_client.navigate_menu.call_count == 0

        tr_act = replace(col_act, kind="TRANSPORT", target_id=1, target_name="Transport -> 02:380:09")
        res_tr = bridge.execution.execute_and_summarize("transport", mock_client, st, tr_act, dry_run=False)
        assert res_tr["executed"] is False
        assert "no free fleet slot" in str(res_tr["message"]).lower()
        assert mock_client.navigate_menu.call_count == 0
    finally:
        bridge.close()


def test_failed_fleet_slot_abort_persists_observed_offset_across_restart(pg_dsn: str, tmp_path: Path) -> None:
    p = _planet(101, "02:380:12", b10=6, ships={"s8": 1})
    st = GameState(31, 1, "pilot", 1000.0, (p,), active_planet_id=101)
    bridge1 = GameApiBridge(
        debug_port=0,
        config_path=tmp_path / "cfg.json",
        db_path=pg_dsn,
        log_dir=tmp_path / "logs",
        ensure_session_fn=lambda: None,
    )
    try:
        mock_executor = MagicMock()
        mock_executor.execute_action.return_value = MagicMock(
            executed=False,
            dry_run=False,
            action=PlannedAction(
                priority="P1",
                kind="COLONIZE",
                planet_id=101,
                planet_coords="02:380:12",
                target_id=8,
                target_level=1,
                target_name="Colonize -> 02:380:08 (310 fields)",
                reason="Test colonize abort",
                executable_now=True,
            ),
            message="Aborted: Fleet bases full (6/6 filled on [02:380:12]) — no ship input fields found on internalFleet.",
            updated_state=None,
            validated=False,
            validation_error=None,
            details=None,
            observed_fleet_slots_available=6,
            observed_fleet_slots_filled=6,
            target_cooldown_seconds=None,
            target_block_reason=None,
            target_is_bash_block=False,
            clear_target_debris=False,
            observed_active_planet_id=None,
            observed_active_planet_confirmed=None,
        )
        bridge1.ctx.live_executor = mock_executor
        assert (
            bridge1.handle_command({"command": "update_config", "config": {"allow_colonize": True}}).get("ok") is True
        )
        bridge1.execution.execute_and_summarize(
            "colonize",
            MagicMock(),
            st,
            mock_executor.execute_action.return_value.action,
            dry_run=False,
        )
        assert bridge1.ctx.observed_fleet_slot_base_offset == 0
    finally:
        bridge1.close()

    bridge2 = GameApiBridge(
        debug_port=0,
        config_path=tmp_path / "cfg.json",
        db_path=pg_dsn,
        log_dir=tmp_path / "logs",
        ensure_session_fn=lambda: None,
    )
    try:
        assert bridge2.ctx.observed_fleet_slot_base_offset == 0
        assert bridge2.ctx.observed_fleet_slots_by_pid.get(101) == (6, 6)
    finally:
        bridge2.close()


def test_abandon_colony_resets_active_planet_confirmation_on_multi_planet() -> None:
    hw = _planet(12476, "02:380:12", b10=6, fields_max=320)
    col_other = _planet(12453, "02:380:13", b10=2, fields_max=310)
    col_bad = _planet(12999, "02:380:08", b10=0, fields_max=215)
    st = GameState(31, 1, "pilot", 2000.0, (hw, col_other, col_bad), active_planet_id=12999)

    settings_before = (
        "<html><body><form method='POST'><table>"
        "<tr><td><b>Pos. 3</b></td><td><input name='planet_12999'/></td><td>02:380:08</td><td>0 / 215 Fields</td>"
        "<td><a onclick=\"confirmPlanetDeletion('02:380:08', 12999)\">Del</a></td></tr>"
        "</table></form><div id='delete-confirm' style='display:block'>"
        "<div onclick='executeDeletePlanet();'>confirm</div></div></body></html>"
    )
    settings_after = "<html><body><form method='POST'><table></table></form></body></html>"

    class _El:
        def __init__(self, oc: str) -> None:
            self._oc = oc

        def get_attribute(self, name: str) -> str:
            return self._oc if name == "onclick" else ""

        def click(self) -> None:
            return None

    client = MagicMock()
    client.navigate_menu.return_value = settings_before
    client._wait_frame_ready.return_value = settings_after
    client.read_planets_overview.return_value = replace(st, planets=(hw, col_other), active_planet_id=12999)
    client.driver.find_elements.side_effect = lambda _by, sel: (
        [_El("confirmPlanetDeletion('02:380:08', 12999)")]
        if "confirmPlanetDeletion" in sel
        else ([_El("executeDeletePlanet();")] if "executeDeletePlanet" in sel else [])
    )

    ex = ActionExecutor(dry_run=False, allow_colonize=True, action_delay_range=(0.0, 0.0))
    ab = PlannedAction(
        priority="P1",
        kind="ABANDON_COLONY",
        planet_id=12999,
        planet_coords="02:380:08",
        target_id=12999,
        target_level=300,
        target_name="02:380:08",
        reason="Abandon small colony",
        executable_now=True,
    )
    res = ex.execute_action(client, st, ab, active_planet_confirmed=True)
    assert res.executed is True
    assert res.updated_state is not None and res.updated_state.active_planet_id == 12476
    assert res.observed_active_planet_confirmed is False


def test_tutorial_wide_sweep_held_while_fight_milestone_pending(pg_dsn: str, tmp_path: Path) -> None:
    tut_open = TutorialStatus(
        step=6,
        total_steps=11,
        can_complete=False,
        tasks=(TutorialTask("Have a successful fight 0 / 1", "Have a successful fight", None, 0, 1, "milestone"),),
    )
    p = _planet(101, "02:380:12", ships={"s4": 1})
    st = GameState(31, 1, "pilot", 1000.0, (p,), active_planet_id=101, tutorial=tut_open)
    bridge = GameApiBridge(
        debug_port=0,
        config_path=tmp_path / "cfg.json",
        db_path=pg_dsn,
        log_dir=tmp_path / "logs",
        ensure_session_fn=lambda: None,
    )
    try:
        bridge.ctx.last_state = st
        assert bridge.ctx.last_state.tutorial is not None and not bridge.ctx.last_state.tutorial.can_complete
        # Ensure live plan routes tutorial fight through single-system P1 scan, not wide multi-page sweep.
        plan = plan_actions(st, config=bridge.strategy_config)
        scans = [a for a in plan if a.kind == "SCAN_GALAXY"]
        assert scans and scans[0].priority == "P1" and "02:380" in scans[0].target_name
    finally:
        bridge.close()
