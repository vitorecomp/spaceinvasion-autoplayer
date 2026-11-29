"""Unit and disposable-PostgreSQL tests for `scripts/mission_scoreboard.py --gate-cost`."""

from __future__ import annotations

import json
import math

import psycopg
import pytest

from backend.db.migrations import NO_BACKUP
from backend.db.store import DatabaseStore
from scripts._mission_scoreboard_gate_cost import (
    GateSnapshotRow,
    HostileAlertEvent,
    StandingSaveLaunch,
    evaluate_gate_cost,
    is_night_utc,
    split_interval_day_night,
)
from scripts._mission_scoreboard_gate_cost_fmt import (
    emit_gate_cost_json,
    format_gate_cost_line,
    format_gate_cost_report,
)
from scripts._mission_scoreboard_metrics import parse_utc
from scripts.mission_scoreboard import EXIT_OK, EXIT_USAGE, main

HOUR = 3600.0
DAY0 = parse_utc("2026-11-28T00:00:00Z")
DAY1 = parse_utc("2026-11-29T00:00:00Z")


def test_split_interval_day_night_crosses_boundaries_and_classifies_utc_hours() -> None:
    assert is_night_utc(parse_utc("2026-11-28T22:59:59Z")) is False
    assert is_night_utc(parse_utc("2026-11-28T23:00:00Z")) is True
    assert is_night_utc(parse_utc("2026-11-29T05:59:59Z")) is True
    assert is_night_utc(parse_utc("2026-11-29T06:00:00Z")) is False

    segs = split_interval_day_night(parse_utc("2026-11-28T22:30:00Z"), parse_utc("2026-11-29T06:30:00Z"))
    assert segs == [
        ("2026-11-28", False, 1800.0),
        ("2026-11-28", True, 3600.0),
        ("2026-11-29", True, 21_600.0),
        ("2026-11-29", False, 1800.0),
    ]
    assert split_interval_day_night(DAY1, DAY1) == []


def test_evaluate_gate_cost_standing_save_outbound_and_returning_waves_and_one_line_format() -> None:
    t1_det = parse_utc("2026-11-28T22:30:00Z")
    t1_end = parse_utc("2026-11-28T23:30:00Z")  # 30m day + 30m night = 60m
    t2_det = parse_utc("2026-11-29T02:00:00Z")
    t2_end = parse_utc("2026-11-29T04:00:00Z")  # 120m night, cleared

    snap1 = GateSnapshotRow(
        ts=t1_det - 60.0,
        planets=(
            {
                "planet_id": 101,
                "coords": "02:380:12",
                "name": "#PP Planet",
                "resources": {"pig_iron": 500_000, "metal": 10_000_000, "kryptonite": 8_000_000, "spice": 2_000_000},
                "ships": {"s16": 4, "s11": 0, "s3": 360},
            },
            {
                "planet_id": 102,
                "coords": "02:380:06",
                "name": "Colony",
                "resources": {"pig_iron": 0, "metal": 0, "kryptonite": 0, "spice": 0},
                "ships": {"s16": 0, "s11": 500, "s3": 0},
            },
            {
                "planet_id": 103,
                "coords": "02:378:04",
                "name": "Colony",
                "resources": {"pig_iron": 0, "metal": 0, "kryptonite": 0, "spice": 0},
                "ships": {"s16": 0, "s11": 20, "s3": 19},
            },
        ),
        active_queues=(
            {
                "category": "fleet",
                "name": "Escape flight → [02:380:08]",
                "detail": "Outbound · 50 Imperial starbase",
                "origin_coords": "02:380:12",
                "finish_ts": t1_det - 10.0,
            },
            {
                "category": "fleet",
                "name": "Recycle ↩ [02:380:06]",
                "detail": "Returning · 40 Recycler, 5 Transmitter",
                "origin_coords": "02:380:06",
                "finish_ts": t1_det + 900.0,
                "cargo": {"pig_iron": 100_000, "metal": 200_000, "kryptonite": 300_000, "spice": 400_000},
            },
            {
                "category": "fleet",
                "name": "Station → [02:380:12]",
                "detail": "Outbound · 10 Transmitter, 2 Imperial starbase",
                "origin_coords": "02:380:08",
                "finish_ts": t1_det + 1200.0,
            },
        ),
    )
    snap2 = GateSnapshotRow(
        ts=t2_det - 120.0,
        planets=snap1.planets,
        active_queues=(
            {
                "category": "fleet",
                "name": "Escape flight ↩ [02:380:08]",
                "detail": "Returning · 90 Imperial starbase",
                "origin_coords": "02:380:12",
                "finish_ts": t2_det + 480.0,
            },
            {
                "category": "fleet",
                "name": "Escape flight ↩ [02:380:08]",
                "detail": "Returning · 7 Imperial starbase",
                "origin_coords": "02:380:12",
                "finish_ts": t2_end + 10.0,  # lands after t2_end -> excluded!
            },
        ),
    )
    launches = [
        StandingSaveLaunch(
            ts=t1_det - 1800.0,
            origin_coords="02:380:12",
            dest_coords="02:380:08",
            s16=50,
            round_trip_s=3600.0,  # returns at t1_det + 1800s inside [t1_det, t1_end]!
        )
    ]
    alerts = [
        HostileAlertEvent(
            ts=t1_end + 600.0, kind="hostile_alert_detected", attacker="Noxar", mission="Attack", alert_key="k1"
        ),
        HostileAlertEvent(
            ts=t1_end + 1500.0, kind="hostile_alert_resolved", attacker="Noxar", mission="Attack", alert_key="k1"
        ),
        HostileAlertEvent(
            ts=t2_end + 2400.0, kind="hostile_alert_detected", attacker="Late", mission="Attack", alert_key="k2"
        ),
    ]
    series = [(DAY0 - 1800.0 + 60.0 * m, 10, 0.0, 0.0, 0.0, 0.0) for m in range(0, 1740, 2)]
    loot = [(DAY0 + h * HOUR, 3_000_000.0, 1_000_000.0) for h in range(29)]

    rep = evaluate_gate_cost(
        intervals=[(t1_det, t1_end, True), (t2_det, t2_end, True)],
        snapshots=[snap1, snap2],
        standing_launches=launches,
        alerts=alerts,
        hub_hint_by_ts=[(DAY0, 101)],
        series=series,
        loot=loot,
        since=DAY0,
        until=DAY1 + 5.0 * HOUR,
    )
    gates = rep["gates"]
    assert isinstance(gates, list) and len(gates) == 2

    g1, g2 = gates[0], gates[1]
    assert g1["local_hour_utc_minus_3"] == 19
    assert g1["starbases_docked"] == 4
    assert g1["starbases_returning_standing_save"] == 50
    assert g1["starbases_exposed"] == 54
    assert g1["docked_s11_total"] == 520 and g1["docked_s3_total"] == 379
    assert g1["landed_during_stop"] == {
        "standing_save_s16": 50,
        "other_s16": 2,
        "recyclers_s11": 40,
        "transmitters_s3": 15,
        "cargo": {"pig_iron": 100_000, "metal": 200_000, "kryptonite": 300_000, "spice": 400_000},
        "cargo_total": 1_000_000,
    }
    assert g1["wave_after_clear_detected"] is True
    assert g1["wave_after_clear_delay_minutes"] == pytest.approx(10.0)
    assert g1["wave_after_clear_attacker"] == "Noxar"

    assert g2["starbases_returning_standing_save"] == 90
    assert g2["wave_after_clear_detected"] is False  # 40m > 30m window

    # Strict single line per check & disambiguated Colony coords
    l1 = format_gate_cost_line(g1)
    l2 = format_gate_cost_line(g2)
    assert "\n" not in l1 and "\n" not in l2
    assert "Colony(02:380:06):500/0" in l1
    assert "Colony(02:378:04):20/19" in l1
    assert "s16=4+50=54[50@23:00:00Z]" in l1
    assert "wave=YES(+10.0m Noxar)" in l1
    assert "wave=no" in l2

    txt = format_gate_cost_report(rep)
    gate_lines = [line for line in txt.splitlines() if line.startswith("#")]
    assert len(gate_lines) == 2
    assert "Alert->clear (min from 1st phone alert to clear):" in txt
    assert math.isfinite(float(rep["fleet_income_per_running_hour"]))  # type: ignore[arg-type]
    parsed_json = json.loads(emit_gate_cost_json(rep))
    assert parsed_json["totals"]["day"]["minutes_stopped"] == pytest.approx(30.0)
    assert parsed_json["totals"]["night"]["minutes_stopped"] == pytest.approx(150.0)
    assert parsed_json["reaction_times"]["day"]["cleared_count"] == 1
    assert parsed_json["reaction_times"]["day"]["median_minutes"] == pytest.approx(60.0)
    assert parsed_json["reaction_times"]["night"]["cleared_count"] == 1
    assert parsed_json["reaction_times"]["night"]["median_minutes"] == pytest.approx(120.0)


def test_gate_cost_cli_disposable_pg_tonights_open_case_and_mutual_exclusion(
    pg_dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    t0_det = parse_utc("2026-11-28T01:00:00Z")
    t0_end = parse_utc("2026-11-28T01:40:00Z")  # pre-alert check (no_alert)
    t_alert_cfg = parse_utc("2026-11-28T10:00:00Z")
    t1_det = parse_utc("2026-11-28T18:37:16Z")
    t1_end = parse_utc("2026-11-28T19:08:03Z")
    t2_det = parse_utc("2026-11-29T02:15:41Z")

    store = DatabaseStore.from_dsn(pg_dsn, pool_size=2, max_overflow=0)
    try:
        store.ensure_ready(backup_fn=NO_BACKUP)
        with store.repositories() as repos:
            for step in range(0, 60):
                repos.telemetry.record_hourly_production(
                    pig_iron_per_hour=0.0,
                    metal_per_hour=0.0,
                    kryptonite_per_hour=0.0,
                    spice_per_hour=0.0,
                    active_builders=10,
                    ts=DAY0 + 1800.0 * step,
                )
        store.try_record_plan_eval_sample(
            planner_mode="ai_planner",
            adaptive_execution=False,
            plan_run_id=None,
            totals={"total_colonies": 3},
            empire={"starbases": {"hub_planet_id": 12476}},
            colonies=[],
            ts=t1_det - 120.0,
        )
        for ev_kind, ev_ts, det in (
            ("gate_detected", t0_det, None),
            ("gate_cleared", t0_end, None),
            ("gate_detected", t1_det, None),
            ("gate_cleared", t1_end, None),
            ("hostile_alert_detected", t1_end + 1140.0, {"attacker": "__Knucklehead__", "alert_key": "a1"}),
            ("gate_detected", t2_det, None),
        ):
            store.try_record_runtime_event(ev_kind, details=det, ts=ev_ts)
    finally:
        store.close()

    snap1_state = {
        "planets": [
            {
                "planet_id": 12476,
                "coords": "02:380:12",
                "name": "#PP Planet",
                "resources": {"pig_iron": 6_810_000, "metal": 3_020_000, "kryptonite": 9_590_000, "spice": 6_240_000},
                "ships": {"s16": 5, "s11": 0, "s3": 339},
            }
        ],
        "active_queues": [],
    }
    snap2_state = {
        "planets": [
            {
                "planet_id": 12476,
                "coords": "02:380:12",
                "name": "#PP Planet",
                "resources": {"pig_iron": 637_497, "metal": 34_817_951, "kryptonite": 23_975_174, "spice": 7_494_176},
                "ships": {"s16": 0, "s11": 0, "s3": 363},
            },
            {
                "planet_id": 12470,
                "coords": "02:380:06",
                "name": "#TB Planet",
                "resources": {"pig_iron": 0, "metal": 0, "kryptonite": 0, "spice": 0},
                "ships": {"s16": 0, "s11": 920, "s3": 0},
            },
            {
                "planet_id": 12436,
                "coords": "02:378:04",
                "name": "Colony",
                "resources": {"pig_iron": 0, "metal": 0, "kryptonite": 0, "spice": 0},
                "ships": {"s16": 0, "s11": 20, "s3": 19},
            },
        ],
        "active_queues": [
            {
                "category": "fleet",
                "name": "Escape flight ↩ [02:380:08] #TA Planet",
                "detail": "Returning · 90 Imperial starbase",
                "origin_coords": "02:380:12",
                "finish_ts": parse_utc("2026-11-29T02:23:36Z"),
            },
            {
                "category": "fleet",
                "name": "Escape flight ↩ [02:380:08] #TA Planet",
                "detail": "Returning · 7 Imperial starbase",
                "origin_coords": "02:380:12",
                "finish_ts": parse_utc("2026-11-29T03:22:25Z"),
            },
            {
                "category": "fleet",
                "name": "Recycle ↩ [02:380:08] #TA Planet",
                "detail": "Returning · 51 Recycler, 25 Transmitter",
                "origin_coords": "02:380:08",
                "finish_ts": parse_utc("2026-11-29T02:45:00Z"),
                "cargo": {"pig_iron": 1_000_000, "metal": 2_000_000, "kryptonite": 1_500_000, "spice": 500_000},
            },
        ],
    }

    with psycopg.connect(pg_dsn, autocommit=True) as wconn:
        wconn.execute(
            "INSERT INTO config_history (ts, config_json) VALUES (%s, %s::jsonb)",
            (t0_det - 600.0, json.dumps({})),
        )
        wconn.execute(
            "INSERT INTO config_history (ts, config_json) VALUES (%s, %s::jsonb)",
            (t_alert_cfg, json.dumps({"operator_alert_repeat_minutes": 30})),
        )
        wconn.execute(
            "INSERT INTO meta (key, value, updated_ts) VALUES (%s, %s, %s) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_ts = EXCLUDED.updated_ts",
            (
                "operator_alerts_state",
                json.dumps({"active_block": {"kind": "captcha_gate", "announced": True, "started_ts": t2_det + 0.03}}),
                t2_det + 1.0,
            ),
        )
        for h_idx in range(28):
            wconn.execute(
                "INSERT INTO loot_recycle_hourly (hour_bucket, stolen_pig_iron, stolen_metal, stolen_kryptonite, "
                "stolen_spice, stolen_total, recycled_pig_iron, recycled_metal, recycled_kryptonite, recycled_spice, "
                "recycled_total, attack_count, recycle_count, updated_at) "
                "VALUES (%s, 0, 0, 0, 0, 3000000, 0, 0, 0, 0, 1000000, 2, 1, %s)",
                (DAY0 + h_idx * HOUR, DAY0 + h_idx * HOUR + 60.0),
            )
        wconn.execute(
            "INSERT INTO state_snapshots (ts, state_json) VALUES (%s, %s::jsonb)",
            (t1_det - 314.0, json.dumps(snap1_state)),
        )
        wconn.execute(
            "INSERT INTO state_snapshots (ts, state_json) VALUES (%s, %s::jsonb)",
            (t2_det - 223.4, json.dumps(snap2_state)),
        )

    assert main(["--dsn", pg_dsn, "--judge", "--gate-cost"]) == EXIT_USAGE
    assert main(["--dsn", pg_dsn, "--gate-cost", "--hours", "0"]) == EXIT_USAGE
    capsys.readouterr()

    rc_txt = main(
        [
            "--dsn",
            pg_dsn,
            "--gate-cost",
            "--since",
            "2026-11-28T00:00:00Z",
            "--until",
            "2026-11-29T04:15:41Z",
        ]
    )
    assert rc_txt == EXIT_OK
    txt_out = capsys.readouterr().out
    gate_lines = [line for line in txt_out.splitlines() if line.startswith("#")]
    assert len(gate_lines) == 3
    assert "alert_clear=no_alert" in gate_lines[0]
    assert "alert_clear=30.8m" in gate_lines[1]
    assert "wave=YES(+19.0m __Knucklehead__)" in gate_lines[1]
    assert "alert_clear=OPEN(120.0m+)" in gate_lines[2]
    assert "loc=23:15-03(h=23,night)" in gate_lines[2]
    assert "s16=0+97=97[90@02:23:36Z,7@03:22:25Z]" in gate_lines[2]
    assert "pad(02:380:12)=66.92M(M=34.82M K=23.98M S=7.49M P=637.5k)" in gate_lines[2]
    assert "#PP Planet:0/363" in gate_lines[2] and "#TB Planet:920/0" in gate_lines[2]
    assert "landed(s11=51,s3=25,cargo=5.00M)" in gate_lines[2]
    assert "wave=OPEN" in gate_lines[2]
    react_lines = [line for line in txt_out.splitlines() if line.startswith("Alert->clear")]
    assert len(react_lines) == 1
    assert "day[n=1 (#02=30.8m)" in react_lines[0]
    assert "night[n=0; +1 OPEN (#03=120.0m+); +1 no_alert]" in react_lines[0]

    rc_json = main(
        [
            "--dsn",
            pg_dsn,
            "--gate-cost",
            "--since",
            "2026-11-28T00:00:00Z",
            "--until",
            "2026-11-29T04:15:41Z",
            "--json",
        ]
    )
    assert rc_json == EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert len(payload["gates"]) == 3
    assert payload["gates"][0]["first_phone_alert_ts"] is None
    assert payload["gates"][2]["is_cleared"] is False
    assert payload["gates"][2]["first_phone_alert_source"] == "recorded_active_block"
    assert payload["gates"][2]["starbases_exposed"] == 97
    assert payload["reaction_times"]["day"]["median_minutes"] == pytest.approx(30.78)
    assert payload["reaction_times"]["night"]["open_count"] == 1
    assert payload["reaction_times"]["night"]["unalerted_count"] == 1
    assert payload["totals"]["day"]["gates_opened"] == 1
    assert payload["totals"]["night"]["gates_opened"] == 2
    assert payload["totals"]["night"]["minutes_stopped"] == pytest.approx(160.0)
