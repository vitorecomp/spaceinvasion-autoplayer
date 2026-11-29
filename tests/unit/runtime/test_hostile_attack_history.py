"""Tests for `/dashboard` `hostile_attack_history` assembly and delta propagation."""

from __future__ import annotations

from pathlib import Path
from typing import cast
from unittest.mock import MagicMock

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, FleetAlert, GameState, PlanetState, Resources
from backend.db.config_store import save_strategy_config
from backend.runtime.bridge import GameApiBridge


def _make_bridge(tmp_path: Path) -> GameApiBridge:
    cfg_path = tmp_path / "config.json"
    if not cfg_path.exists():
        save_strategy_config(StrategyConfig(planner_mode="priority", max_planets=2), cfg_path)
    return GameApiBridge(
        client_factory=lambda _p: MagicMock(),
        config_path=cfg_path,
        db_path=tmp_path / "state.db",
        log_dir=None,
    )


def _sample_state(*, ts: float, alerts: tuple[FleetAlert, ...] = ()) -> GameState:
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="cmdr",
        timestamp=ts,
        planets=(
            PlanetState(
                planet_id=12476,
                coords="02:380:12",
                name="Hub",
                planet_type="normal",
                temperature=20,
                fields_used=40,
                fields_max=230,
                resources=Resources(pig_iron=10_000, metal=10_000, kryptonite=10_000, spice=10_000),
                storage=Resources(pig_iron=100_000, metal=100_000, kryptonite=100_000, spice=100_000),
                energy=EnergyBalance(produced=500, used=200),
            ),
        ),
        active_planet_id=12476,
        fleet_alerts=alerts,
    )


def test_dashboard_hostile_attack_history_merges_db_events_and_active_alerts(tmp_path: Path) -> None:
    bridge = _make_bridge(tmp_path)
    try:
        # Empty state + empty DB omits hostile_attack_history so clean goldens stay unchanged
        empty_dash = bridge.dashboard(refresh=False)
        assert "hostile_attack_history" not in empty_dash

        assert bridge.ctx.db is not None
        now_ts = 1_800_000_000.0
        bridge.ctx.db.record_runtime_event(
            kind="hostile_alert_detected",
            source="hostile_lifecycle",
            message="Hostile attack detected -> [02:380:12] by Bodasee",
            details={
                "alert_key": "row:1900380797",
                "mission": "ATTACK",
                "attacker": "Bodasee",
                "attacker_id": 76,
                "origin_coords": "02:321:06",
                "target_coords": "02:380:12",
                "target_pids": [12476],
                "ships_detail": "1.353 Spaceships",
                "first_seen_ts": now_ts - 3600.0,
                "last_seen_ts": now_ts - 3600.0,
                "arrival_ts": now_ts - 2800.0,
            },
            ts=now_ts - 3600.0,
        )
        bridge.ctx.db.record_runtime_event(
            kind="hostile_alert_resolved",
            source="hostile_lifecycle",
            message="Hostile attack recalled -> [02:380:12] by Bodasee",
            details={
                "alert_key": "row:1900380797",
                "mission": "ATTACK",
                "outcome": "recalled",
                "attacker": "Bodasee",
                "attacker_id": 76,
                "origin_coords": "02:321:06",
                "target_coords": "02:380:12",
                "target_pids": [12476],
                "ships_detail": "1.353 Spaceships",
                "first_seen_ts": now_ts - 3600.0,
                "last_seen_ts": now_ts - 3600.0,
                "arrival_ts": now_ts - 2800.0,
                "resolved_ts": now_ts - 3500.0,
            },
            ts=now_ts - 3500.0,
        )
        # Overlay one active attack + one harmless enemy SPY (SPY must be excluded)
        live_attack = FleetAlert(
            mission="ATTACK",
            hostile=True,
            summary="Hostile attack by Bald Eagle",
            attacker="Bald Eagle",
            attacker_id=1078,
            origin_coords="02:071:09",
            target_coords="02:380:12",
            ships_detail="2.390 Spaceships",
            arrival_ts=now_ts + 900.0,
            remaining_seconds=900.0,
            row_id=1900696864,
            source="fadata",
        )
        harmless_spy = FleetAlert(
            mission="SPY",
            hostile=True,
            summary="Enemy spy by Scout",
            attacker="Scout",
            origin_coords="02:100:01",
            target_coords="02:380:12",
            arrival_ts=now_ts + 300.0,
            remaining_seconds=300.0,
            row_id=1900696865,
            source="fadata",
        )
        bridge.ctx.last_state = _sample_state(ts=now_ts, alerts=(live_attack, harmless_spy))
        bridge.publish_snapshot()

        dash = bridge.dashboard(refresh=False)
        rows = cast(list[dict[str, object]], dash.get("hostile_attack_history"))
        assert isinstance(rows, list)
        assert len(rows) == 2

        # Active attack sorted first, resolved history second
        assert rows[0]["alert_key"] == "row:1900696864"
        assert rows[0]["status"] == "active"
        assert rows[0]["attacker"] == "Bald Eagle"
        assert rows[0]["target_pids"] == [12476]
        assert rows[0]["ships_detail"] == "2.390 Spaceships"

        assert rows[1]["alert_key"] == "row:1900380797"
        assert rows[1]["status"] == "recalled"
        assert rows[1]["outcome"] == "recalled"
        assert rows[1]["attacker"] == "Bodasee"
        assert rows[1]["resolved_ts"] == now_ts - 3500.0

        delta = bridge.dashboard_delta()
        assert "hostile_attack_history" in cast(dict[str, object], delta["section_versions"])
    finally:
        bridge.close()
