"""Hermetic PostgreSQL and `@command("ship_ledger")` tests for Built & Lost space ships."""

from __future__ import annotations

import html as html_lib
import json
from pathlib import Path
import time

import pytest

from backend.core.model import PlannedAction, Resources, game_state_from_dict
from backend.db.queries import build_empty_ship_ledger
from backend.db.repos import BattleReportInput
from backend.db.store import DatabaseStore
from backend.parsing.models import InboxMessage
from backend.runtime.bridge import ModularGameApiBridge


def _make_battle_html(
    *,
    attacker_name: str,
    defender_name: str,
    att_self: bool,
    def_self: bool,
    att_lost: str,
    att_lost_p: int,
    def_lost: str = "0",
    def_lost_p: int = 0,
    rubble_metal: int = 0,
    rubble_krypt: int = 0,
) -> str:
    payload = {
        "attacker": {"name": attacker_name, "self": att_self, "lost": att_lost, "lostP": att_lost_p},
        "defender": {"name": defender_name, "self": def_self, "lost": def_lost, "lostP": def_lost_p},
        "rubble": [
            {"r": 2, "n": "Metal", "v": f"{rubble_metal:,}"},
            {"r": 3, "n": "Kryptonite", "v": f"{rubble_krypt:,}"},
        ],
    }
    encoded = html_lib.escape(json.dumps(payload), quote=True)
    return f"<div class='battle-card' data-battle-json='{encoded}'></div>"


def test_empty_ship_ledger_helper_preserves_stationed_counts() -> None:
    empty = build_empty_ship_ledger(owned_ships_by_key={"s2": 14, "s10": 6})
    summary = empty["summary"]
    assert isinstance(summary, dict)
    assert summary["total_events"] == 0
    assert summary["total_owned_ships"] == 20
    by_ship = empty["by_ship"]
    assert isinstance(by_ship, list)
    assert len(by_ship) == 15
    s2_row = next(r for r in by_ship if isinstance(r, dict) and r["ship_key"] == "s2")
    assert s2_row["owned_now"] == 14
    assert s2_row["built_count"] == 0
    assert s2_row["lost_count"] == 0


def test_ship_ledger_command_correlates_builds_overlapping_dispatches_debris_and_colonizations(
    pg_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t0 = 1_795_000_000.0
    monkeypatch.setattr(time, "time", lambda: t0)
    bridge = ModularGameApiBridge(
        db_url=pg_dsn,
        db_backend="postgres",
        log_dir=tmp_path / "logs",
    )
    try:
        bridge.ctx.last_state = game_state_from_dict(
            {
                "universe_id": 31,
                "user_id": 103603,
                "nickname": "CommanderV",
                "active_planet_id": 101,
                "planets": [
                    {
                        "planet_id": 101,
                        "name": "Prime",
                        "coords": "02:380:12",
                        "ships": {"s2": 18, "s4": 12, "s8": 0, "s10": 10**50},
                    },
                    {
                        "planet_id": 102,
                        "name": "Forge",
                        "coords": "02:381:05",
                        "ships": {"s2": 6},
                    },
                ],
            }
        )
        db = bridge.ctx.db
        assert db is not None

        # 1) Executed BUILD_SHIP rows (plus a dry_run row that MUST be ignored)
        db.record_action(
            source="commander",
            command="tick_once",
            action=PlannedAction(
                priority="P2",
                kind="BUILD_SHIP",
                planet_id=101,
                planet_coords="02:380:12",
                target_id=2,
                target_name="Large transport",
                target_level=5,
                cost=Resources(pig_iron=0, metal=40_000, kryptonite=30_000, spice=0),
                reason="Cargo fleet expansion",
                executable_now=True,
            ),
            executed=True,
            dry_run=False,
            message="Ordered 5x Large transport",
            details={"cost": {"pig_iron": 0, "metal": 40_000, "kryptonite": 30_000, "spice": 0}},
            ts=t0 - 7200.0,
        )
        db.record_action(
            source="api",
            command="build_ship",
            action=PlannedAction(
                priority="P1",
                kind="BUILD_SHIP",
                planet_id=102,
                planet_coords="02:381:05",
                target_id=8,
                target_name="Colony ship",
                target_level=1,
                reason="Manual colony hull",
                executable_now=True,
            ),
            executed=True,
            dry_run=False,
            message="Ordered 1x Colony ship",
            ts=t0 - 5400.0,
        )
        db.record_action(
            source="api",
            command="build_ship",
            action=PlannedAction(
                priority="P2",
                kind="BUILD_SHIP",
                planet_id=101,
                planet_coords="02:380:12",
                target_id=4,
                target_name="Small fighter",
                target_level=99,
                reason="Dry-run preview",
                executable_now=True,
            ),
            executed=True,
            dry_run=True,
            message="Dry-run ship order",
            ts=t0 - 5000.0,
        )

        # 2) Two overlapping ATTACK dispatches to [02:266:08]:
        #    - Earlier dispatch (from 101, 2x s2 = 10,400 SpEq, ~2h RT -> 1h one-way) impacts at t0 - 600.
        #    - Newer dispatch (from 102, 4x s2 = 20,800 SpEq, ~2h RT) launched at t0 - 900 (BEFORE impact of #1!).
        #    The matcher MUST pick the 2x s2 dispatch from planet 101, NOT the newer 4x s2 dispatch!
        db.record_action(
            source="commander",
            command="tick_once",
            action=PlannedAction(
                priority="P2",
                kind="ATTACK",
                planet_id=101,
                planet_coords="02:380:12",
                target_name="02:266:08",
                reason="Raid (~2h 0m RT)",
                executable_now=True,
            ),
            executed=True,
            dry_run=False,
            message="Dispatched ATTACK to 02:266:08 with 2x s2",
            details={"plan": {"reason": "Raid (~2h 0m RT)"}},
            ts=t0 - 4200.0,
        )
        db.record_action(
            source="commander",
            command="tick_once",
            action=PlannedAction(
                priority="P2",
                kind="ATTACK",
                planet_id=102,
                planet_coords="02:381:05",
                target_name="02:266:08",
                reason="Raid (~2h 0m RT)",
                executable_now=True,
            ),
            executed=True,
            dry_run=False,
            message="Dispatched ATTACK to 02:266:08 with 4x s2",
            details={"plan": {"reason": "Raid (~2h 0m RT)"}},
            ts=t0 - 900.0,
        )

        # Battle #1: impacts at t0 - 600 with 10,400 SpEq loss (2x Large transport)
        msg_loss_1 = InboxMessage(
            msg_uid="br-overlap-1",
            server_msg_id=9001,
            folder_type="battle",
            category="battle_report",
            msg_date_text="2026-11-22 19:00:00",
            sender="System",
            subject="Battle report [02:266:08]",
            coords="02:266:08",
            body_text="Battle at [02:266:08]",
            raw_html=_make_battle_html(
                attacker_name="CommanderV",
                defender_name="hunter_z",
                att_self=True,
                def_self=False,
                att_lost="10,400",
                att_lost_p=100,
                rubble_metal=6400,
                rubble_krypt=4800,
            ),
            parsed_data={
                "battle_id": "5501",
                "target_coords": "02:266:08",
                "attacker": "CommanderV",
                "defender": "hunter_z",
                "outcome": "loss",
                "attacker_lost_spice": 10_400,
                "defender_lost_spice": 0,
                "debris_metal": 6400,
            },
        )
        # Battle #2: unlogged manual SPY probe loss (3x s10 = 9000 krypt + 600 spice => 3600 SpEq, rubble 0m / 3600k)
        msg_loss_2 = InboxMessage(
            msg_uid="br-debris-fallback",
            server_msg_id=9002,
            folder_type="battle",
            category="battle_report",
            msg_date_text="2026-11-22 19:30:00",
            sender="System",
            subject="Battle report [02:300:04]",
            coords="02:300:04",
            body_text="Battle at [02:300:04]",
            raw_html=_make_battle_html(
                attacker_name="CommanderV",
                defender_name="Sentinel",
                att_self=True,
                def_self=False,
                att_lost="3,600",
                att_lost_p=100,
                rubble_metal=0,
                rubble_krypt=3600,
            ),
            parsed_data={
                "battle_id": "5502",
                "target_coords": "02:300:04",
                "attacker": "CommanderV",
                "defender": "Sentinel",
                "outcome": "loss",
                "attacker_lost_spice": 3600,
                "defender_lost_spice": 0,
                "debris_metal": 0,
            },
        )
        # Colonization settlement report (1x Colony ship s8 dismantled)
        msg_col = InboxMessage(
            msg_uid="col-settle-1",
            server_msg_id=9003,
            folder_type="fleet",
            category="colonize_report",
            msg_date_text="2026-11-22 18:45:00",
            sender="Fleet Command",
            subject="Colonization report [02:382:09]",
            coords="02:382:09",
            body_text="A fleet from planet Forge [02:381:05] reached [02:382:09] and has successfully colonized the planet.",
            raw_html="",
            parsed_data={},
        )
        db.record_game_messages([msg_loss_1, msg_loss_2, msg_col], ts=t0 - 500.0)
        store = DatabaseStore.from_dsn(pg_dsn)
        try:
            with store.repositories() as repos:
                repos.raids.upsert_battle_reports(
                    [
                        BattleReportInput(
                            msg_uid="br-overlap-1",
                            battle_id="5501",
                            msg_date_text="2026-11-22 19:00:00",
                            target_coords="02:266:08",
                            attacker="CommanderV",
                            defender="hunter_z",
                            outcome="loss",
                            attacker_lost_spice=10_400,
                            defender_lost_spice=0,
                            debris_metal=6400,
                            ts=t0 - 600.0,
                        ),
                        BattleReportInput(
                            msg_uid="br-debris-fallback",
                            battle_id="5502",
                            msg_date_text="2026-11-22 19:30:00",
                            target_coords="02:300:04",
                            attacker="CommanderV",
                            defender="Sentinel",
                            outcome="loss",
                            attacker_lost_spice=3600,
                            defender_lost_spice=0,
                            debris_metal=0,
                            ts=t0 - 300.0,
                        ),
                    ]
                )
        finally:
            store.close()

        res = bridge.handle_command({"command": "ship_ledger", "limit": 50})
        assert res["ok"] is True
        assert res["command"] == "ship_ledger"

        summary = res["summary"]
        assert isinstance(summary, dict)
        assert summary["built_events"] == 2
        assert summary["lost_events"] == 2
        assert summary["colonized_events"] == 1
        assert summary["total_built_ships"] == 6  # 5x s2 + 1x s8 (dry_run 99x s4 ignored)
        assert summary["total_lost_ships"] == 5  # 2x s2 + 3x s10 inferred from 3600 SpEq / 3600 krypt rubble
        assert summary["total_colonized_ships"] == 1

        events = res["events"]
        assert isinstance(events, list)
        overlap_loss = next(e for e in events if isinstance(e, dict) and e.get("battle_id") == "5501")
        assert overlap_loss["planet_id"] == 101
        assert overlap_loss["planet_coords"] == "02:380:12"
        assert overlap_loss["total_ships"] == 2
        assert "2x Large transport" in str(overlap_loss["hull_summary"])

        inferred_loss = next(e for e in events if isinstance(e, dict) and e.get("battle_id") == "5502")
        assert inferred_loss["total_ships"] == 3
        assert "3x Spy probe" in str(inferred_loss["hull_summary"])

        by_ship = {
            r["ship_key"]: r
            for r in res["by_ship"]
            if isinstance(r, dict)  # type: ignore[misc]
        }
        assert by_ship["s2"]["built_count"] == 5
        assert by_ship["s2"]["lost_count"] == 2
        assert by_ship["s2"]["net_logged"] == 3
        assert by_ship["s2"]["owned_now"] == 24
        assert by_ship["s8"]["built_count"] == 1
        assert by_ship["s8"]["colonized_count"] == 1
        assert by_ship["s8"]["net_logged"] == 0
    finally:
        bridge.close()
