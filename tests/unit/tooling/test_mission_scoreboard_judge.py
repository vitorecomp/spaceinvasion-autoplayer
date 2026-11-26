"""Hermetic PG-16 tests for `scripts/mission_scoreboard.py --judge` (`_mission_scoreboard_judge.py`)."""

from __future__ import annotations

import datetime as dt
import json

import psycopg
import pytest
from sqlalchemy.orm import Session

from backend.db.models import LatestStateHot, PlanetSnapshot, StateSnapshot
from backend.db.session import create_db_engine
from backend.runtime.bridge._db_gateway import RuntimeDatabaseGateway
from scripts._plan_outcomes_metrics import parse_utc
from scripts.mission_scoreboard import main

HOUR: float = 3_600.0
T_PREV_START: float = parse_utc("2026-11-25T00:00:00Z")
T_START: float = parse_utc("2026-11-26T00:00:00Z")
T_END: float = T_START + 4.0 * HOUR


def _mk_snap(ts: float, pid: int, coords: str, pig: int, met: int, kry: int, spi: int) -> PlanetSnapshot:
    return PlanetSnapshot(
        ts=ts,
        planet_id=pid,
        coords=coords,
        name="P",
        planet_type="normal",
        temperature=0,
        fields_used=50,
        fields_max=200,
        pig_iron=pig,
        metal=met,
        kryptonite=kry,
        spice=spi,
        energy_produced=1000,
        energy_used=500,
        buildings_json="{}",
        ships_json="{}",
        defense_json="{}",
        economy_rates_json="{}",
        researches_json="{}",
    )


def _seed_judge_fixture(pg_dsn: str) -> None:
    hub_pid, col1_pid, col2_pid = 80001, 80002, 80003
    hub_c, col1_c, col2_c = "04:100:05", "04:101:06", "04:102:07"
    gw = RuntimeDatabaseGateway.from_dsn(pg_dsn, pool_size=2, max_overflow=0, ensure_ready=True)
    try:
        # Running coverage + pages for both windows: prev [T_PREV_START, T_PREV_START+4h) & cur [T_START, T_END)
        for base in (T_PREV_START, T_START):
            for m in range(0, 241, 3):
                gw.record_hourly_production(
                    pig_iron_per_hour=100_000.0,
                    metal_per_hour=100_000.0,
                    kryptonite_per_hour=100_000.0,
                    spice_per_hour=50_000.0,
                    active_builders=2,
                    ts=base + m * 60.0,
                )
            for idx, pg_tot in enumerate((100, 300, 700, 1_100)):
                gw.record_plan_eval_sample(
                    {
                        "totals": {"total_colonies": 2, "active_builders": 1},
                        "empire": {
                            "runtime": {"boot_id": f"b-{int(base)}"},
                            "pages": {"by_purpose": {"attack": pg_tot}},
                            "starbases": {"hub_planet_id": hub_pid},
                        },
                        "colonies": [],
                    },
                    ts=base + idx * HOUR + 300.0,
                )

        # Boundary convoy dispatched at T_START - 600 (RT=2400 -> arrives T_START + 600 inside cur!)
        gw.record_action(
            source="cmd",
            command="transport",
            action={
                "kind": "TRANSPORT",
                "planet_id": col1_pid,
                "planet_coords": col1_c,
                "target_id": hub_pid,
                "target_name": f"[{hub_c}]",
                "reason": "Hub convoy: prior dispatch arriving in cur [10x s11]",
            },
            executed=True,
            message="ok",
            ts=T_START - 600.0,
            details={
                "cost": {"metal": 200_000, "kryptonite": 400_000},
                "flight_seconds_round_trip": 2400.0,
                "plan": {"tag": "hub_convoy"},
            },
        )
        # Current convoy: omits details["ships"], duplicates [10x s11] in reason + plan.reason -> must NOT double-count!
        dup_reason = f"Hub convoy: 240.0k (160.0k Metal, 80.0k Kryptonite) from [{col1_c}], keeps 1.0M for Fusion plant 20 [10x s11]"
        gw.record_action(
            source="cmd",
            command="transport",
            action={
                "kind": "TRANSPORT",
                "planet_id": col1_pid,
                "planet_coords": col1_c,
                "target_id": hub_pid,
                "target_name": f"[{hub_c}]",
                "reason": dup_reason,
            },
            executed=True,
            message="ok",
            ts=T_START + 1800.0,
            details={
                "cost": {"metal": 160_000, "kryptonite": 80_000},
                "flight_seconds_round_trip": 600.0,
                "plan": {"tag": "hub_convoy", "reason": dup_reason},
            },
        )
        # Prior-window convoy dispatched and arriving within prev
        gw.record_action(
            source="cmd",
            command="transport",
            action={
                "kind": "TRANSPORT",
                "planet_id": col2_pid,
                "planet_coords": col2_c,
                "target_id": hub_pid,
                "target_name": f"[{hub_c}]",
                "reason": "Hub convoy: [10x s11]",
            },
            executed=True,
            message="ok",
            ts=T_PREV_START + 600.0,
            details={
                "cost": {"metal": 120_000, "kryptonite": 80_000},
                "ships": {"s11": 10},
                "flight_seconds_round_trip": 600.0,
                "plan": {"tag": "hub_convoy"},
            },
        )

        # Starbases, transmitters, builds, researches, raids
        for offset in (300.0, 900.0):
            gw.record_action(
                source="cmd",
                command="build_ship",
                action={
                    "kind": "BUILD_SHIP",
                    "planet_id": hub_pid,
                    "planet_coords": hub_c,
                    "target_id": 16,
                    "target_level": 4,
                    "target_name": "Imperial starbase",
                },
                executed=True,
                message="ok",
                ts=T_START + offset,
                details={"ship_id": 16, "quantity": 4},
            )
        gw.record_action(
            source="cmd",
            command="build_ship",
            action={
                "kind": "BUILD_SHIP",
                "planet_id": hub_pid,
                "planet_coords": hub_c,
                "target_id": 3,
                "target_level": 25,
                "target_name": "Transmitter",
            },
            executed=True,
            message="ok",
            ts=T_START + 1200.0,
            details={"ship_id": 3, "quantity": 25},
        )
        for idx in range(3):
            gw.record_action(
                source="cmd",
                command="build",
                action={
                    "kind": "BUILD",
                    "planet_id": col1_pid,
                    "planet_coords": col1_c,
                    "target_id": 1,
                    "target_level": 10 + idx,
                },
                executed=True,
                message="ok",
                ts=T_START + 400.0 + idx * 100.0,
            )
        gw.record_action(
            source="cmd",
            command="research",
            action={
                "kind": "RESEARCH",
                "planet_id": hub_pid,
                "planet_coords": hub_c,
                "target_id": 7,
                "target_level": 9,
            },
            executed=True,
            message="ok",
            ts=T_START + 800.0,
        )
        for idx in range(12):
            gw.record_action(
                source="cmd",
                command="attack",
                action={"kind": "ATTACK", "planet_id": hub_pid, "planet_coords": hub_c, "target_id": 0},
                executed=True,
                message="ok",
                ts=T_START + idx * 900.0 + 10.0,
            )
        for idx in range(4):
            gw.record_action(
                source="cmd",
                command="attack",
                action={"kind": "ATTACK", "planet_id": hub_pid, "planet_coords": hub_c, "target_id": 0},
                executed=True,
                message="ok",
                ts=T_PREV_START + idx * 1800.0 + 10.0,
            )

        # Escapes: 2 P0 escapes + 1 standing save in cur
        gw.record_action(
            source="cmd",
            command="escape_flight",
            action={
                "kind": "ESCAPE_FLIGHT",
                "planet_id": hub_pid,
                "planet_coords": hub_c,
                "reason": "P0 escape from hub",
            },
            executed=True,
            message="ok",
            ts=T_START + 1500.0,
            details={
                "escape_cargo": {
                    "cargo": {"metal": 600_000, "kryptonite": 300_000, "spice": 0},
                    "stock_before": {"metal": 600_000, "kryptonite": 400_000, "spice": 200_000},
                }
            },
        )
        gw.record_action(
            source="cmd",
            command="escape_flight",
            action={
                "kind": "ESCAPE_FLIGHT",
                "planet_id": col2_pid,
                "planet_coords": col2_c,
                "reason": "P0 escape from colony",
            },
            executed=True,
            message="ok",
            ts=T_START + 2400.0,
            details={"cost": {"metal": 300_000, "kryptonite": 200_000, "spice": 0}},
        )
        gw.record_action(
            source="cmd",
            command="escape_flight",
            action={
                "kind": "ESCAPE_FLIGHT",
                "planet_id": hub_pid,
                "planet_coords": hub_c,
                "reason": "[Standing SAVE] keep safe",
            },
            executed=True,
            message="ok",
            ts=T_START + 3000.0,
            details={
                "cost": {"metal": 1_000_000},
                "flight_seconds_round_trip": 1800.0,
                "plan": {"tag": "standing_save"},
            },
        )
        gw.record_runtime_event("escape_recalled", ts=T_START + 1900.0)
        gw.record_runtime_event("escape_recalled", ts=T_START + 2800.0)
        gw.record_runtime_event("escape_left_behind", ts=T_START + 1502.0, details={"left_behind_mks": 300_000})
    finally:
        gw.close()

    engine = create_db_engine(pg_dsn, pool_size=1, max_overflow=0)
    try:
        with Session(engine) as s:
            state_cur = {
                "specs": {"miner": 0},
                "planets": [
                    {"planet_id": hub_pid, "coords": hub_c, "ships": {"s3": 10, "s16": 5}, "buildings": {"b9": 12}},
                    {"planet_id": col1_pid, "coords": col1_c, "ships": {"s3": 15}, "buildings": {}},
                ],
                "fleets": [],
                "active_queues": [
                    {"category": "fleet", "hostile": False, "detail": "Outbound · 20 Transmitter"},
                    {"category": "fleet", "hostile": False, "detail": "Returning · 30 Transmitter"},
                    {"category": "fleet", "hostile": True, "detail": "Incoming · 99 Transmitter"},
                    {"category": "fleet", "hostile": False, "detail": "Shipyard · 10 Transmitter"},
                ],
            }
            state_prev = {
                "planets": [
                    {"planet_id": hub_pid, "coords": hub_c, "ships": {"s3": 5}},
                    {"planet_id": col1_pid, "coords": col1_c, "ships": {"s3": 5}},
                ],
                "fleets": [{"is_hostile": False, "ships": {"s3": 10}}],
            }
            s.add(
                LatestStateHot(id=1, source_snapshot_id=1, ts=T_END, planet_count=2, state_json=json.dumps(state_cur))
            )
            s.add(
                StateSnapshot(
                    ts=T_PREV_START + 4.0 * HOUR - 60.0,
                    planet_count=2,
                    state_json=json.dumps(state_prev),
                )
            )
            s.add(StateSnapshot(ts=T_END - 60.0, planet_count=2, state_json=json.dumps(state_cur)))
            # Hub hourly snapshots in cur: +1h/+2h short on kryptonite (M=9M=3u, K=2M=1u, S=2M=4u -> short K, idle M=2u),
            # +3h/+4h short on metal (M=3M=1u, K=6M=3u, S=2M=4u -> short M, idle K=2u). Standing save +1M at +1h adds 0.333u M during h=1!
            s.add_all(
                [
                    _mk_snap(T_START + HOUR, hub_pid, hub_c, 0, 8_000_000, 2_000_000, 2_000_000),
                    _mk_snap(T_START + 2.0 * HOUR, hub_pid, hub_c, 0, 9_000_000, 2_000_000, 2_000_000),
                    _mk_snap(T_START + 3.0 * HOUR, hub_pid, hub_c, 0, 3_000_000, 6_000_000, 2_000_000),
                    _mk_snap(T_START + 4.0 * HOUR, hub_pid, hub_c, 0, 3_000_000, 6_000_000, 2_000_000),
                    # Colony 2 -2.4s post-refresh snapshot around escape at T_START + 2400
                    _mk_snap(T_START + 2400.0 - 90.0, col2_pid, col2_c, 0, 300_000, 500_000, 200_000),
                    _mk_snap(T_START + 2400.0 - 2.4, col2_pid, col2_c, 0, 0, 300_000, 200_000),
                    _mk_snap(T_START + 2400.0 + 45.0, col2_pid, col2_c, 0, 0, 300_000, 200_000),
                ]
            )
            s.commit()
    finally:
        engine.dispose()

    with psycopg.connect(pg_dsn, autocommit=True) as wc:
        wc.execute(
            "INSERT INTO battle_reports (ts, msg_uid, outcome, pig_iron, metal, kryptonite, spice, loot_spice_eq, "
            "attacker_lost_spice, defender_lost_spice, debris_pig_iron, debris_metal, debris_spice_eq, rounds, raw_text) "
            "VALUES (%s, 'cur-1', 'win', 400000, 800000, 1200000, 200000, 1000000, 0, 0, 0, 0, 0, 1, 'ok')",
            (T_START + 1000.0,),
        )
        wc.execute(
            "INSERT INTO battle_reports (ts, msg_uid, outcome, pig_iron, metal, kryptonite, spice, loot_spice_eq, "
            "attacker_lost_spice, defender_lost_spice, debris_pig_iron, debris_metal, debris_spice_eq, rounds, raw_text) "
            "VALUES (%s, 'prev-1', 'win', 200000, 400000, 600000, 100000, 500000, 0, 0, 0, 0, 0, 1, 'ok')",
            (T_PREV_START + 1000.0,),
        )


def test_judge_board_cli_side_by_side_json_and_text(pg_dsn: str, capsys: pytest.CaptureFixture[str]) -> None:
    """Validate `--judge` metrics, non-double-counted hulls, `-2.4s` escape recovery, transmitters, and 24h comparison."""
    _seed_judge_fixture(pg_dsn)
    since_iso = dt.datetime.fromtimestamp(T_START, tz=dt.timezone.utc).isoformat()
    until_iso = dt.datetime.fromtimestamp(T_END, tz=dt.timezone.utc).isoformat()

    assert main(["--judge", "--dsn", pg_dsn, "--since", since_iso, "--until", until_iso, "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["hub_planet_id"] == 80001
    assert payload["hub_coords"] == "04:100:05"

    cur = payload["current"]
    prev = payload["prior_24h"]
    # Boundary arrival + in-window arrival: K = (400k + 80k) / 4 = 120k/h; M = (200k + 160k) / 4 = 90k/h
    assert cur["convoys"]["delivered_count"] == 2
    assert cur["convoys"]["delivered_kryptonite_per_hour"] == pytest.approx(120_000.0)
    assert cur["convoys"]["delivered_metal_per_hour"] == pytest.approx(90_000.0)
    assert cur["convoys"]["dispatched_count"] == 1
    assert cur["convoys"]["hulls"] == {"s11": 10}
    assert cur["convoys"]["overall_fill_pct"] == pytest.approx(96.0)
    assert prev["convoys"]["delivered_count"] == 1
    assert prev["convoys"]["delivered_kryptonite_per_hour"] == pytest.approx(20_000.0)

    # Idle SB units: 2h K short (idle M=2u at each, plus 1M standing save -> +0.3333u M during +1h), 2h M short (idle K=2u)
    sb_u = cur["hub_starbase_units"]
    assert sb_u["short_hours"] == {"metal": 2.0, "kryptonite": 2.0, "spice": 0.0}
    assert sb_u["idle_metal_sb_units_mean"] == pytest.approx(1.0)
    assert sb_u["idle_kryptonite_sb_units_mean"] == pytest.approx(1.0)

    assert cur["starbases_ordered"] == 8
    assert cur["builds_started"] == 3
    assert cur["researches_started"] == 1
    assert cur["raids"]["attacks_launched"] == 12
    assert cur["raids"]["raids_per_hour"] == pytest.approx(3.0)
    assert cur["raids"]["loot_per_hour_by_resource"] == {
        "pig_iron": pytest.approx(100_000.0),
        "metal": pytest.approx(200_000.0),
        "kryptonite": pytest.approx(300_000.0),
        "spice": pytest.approx(50_000.0),
    }

    esc = cur["escapes"]
    assert esc["count"] == 2 and esc["matched_stock_count"] == 2 and esc["standing_save_count"] == 1
    assert esc["share_mks_lifted_pct"] == pytest.approx(100.0 * 1_400_000 / 2_200_000, abs=0.05)
    assert esc["escape_recalled_rows"] == 2
    assert esc["escape_left_behind_rows"] == 1
    assert esc["escape_left_behind_mks_total"] == 300_000

    tx_cur = cur["transmitters"]
    assert tx_cur["ordered"] == 25
    assert (tx_cur["sit_hub"], tx_cur["sit_colonies"], tx_cur["sit_in_flight"], tx_cur["sit_total"]) == (10, 15, 50, 75)
    tx_prev = prev["transmitters"]
    assert (tx_prev["sit_hub"], tx_prev["sit_colonies"], tx_prev["sit_in_flight"], tx_prev["sit_total"]) == (
        5,
        5,
        10,
        20,
    )

    assert cur["pages"]["total"] == pytest.approx(1_100.0)
    assert cur["running_hours"] > 3.9
    assert cur["pages"]["per_running_hour"] == pytest.approx(1_100.0 / cur["running_hours"])
    assert all(bool(chk["ok"]) for chk in payload["checks"])

    assert main(["--judge", "--dsn", pg_dsn, "--since", since_iso, "--until", until_iso]) == 0
    rendered = capsys.readouterr().out
    assert "Judge Scoreboard [04:100:05]" in rendered
    assert "Verification Checks:" in rendered
    assert "[PASS] settings_clean" in rendered
    assert main(["--judge", "--hours", "0"]) == 2
