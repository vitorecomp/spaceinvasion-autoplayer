"""Hermetic unit and disposable-PostgreSQL tests for `scripts/mission_scoreboard.py`."""

from __future__ import annotations

import json
import math

import psycopg
import pytest

from backend.runtime.bridge._db_gateway import RuntimeDatabaseGateway
from scripts._mission_scoreboard_metrics import (
    BattleRow,
    ColonySampleRow,
    ConfigHistoryRow,
    SlotSampleRow,
    StarbaseSampleRow,
    TransportRow,
    build_utc_days,
    builder_waits_for_day,
    default_since_for_days,
    extract_manual_config_changes,
    gate_economics_summary,
    gates_for_period,
    hub_logistics_for_day,
    manual_settings_for_day,
    manual_settings_streak,
    pages_with_galaxy_for_period,
    pair_gate_intervals,
    parse_utc,
    raids_for_day,
    slots_for_day,
    starbases_for_day,
)
from scripts._plan_outcomes_metrics import PageSample, Period
from scripts.mission_scoreboard import build_scoreboard, format_scoreboard, main
from scripts.mission_scoreboard_furnace import format_furnace_duty_line, furnace_duty_for_day

HOUR: float = 3600.0
DAY0: float = parse_utc("2026-11-24T00:00:00Z")
DAY1: float = parse_utc("2026-11-25T00:00:00Z")


def test_build_utc_days_slices_across_midnight_and_validates_days() -> None:
    until = DAY1 + 4.0 * HOUR
    since = default_since_for_days(until, 2)
    assert since == DAY0
    days = build_utc_days(DAY0 + 6.0 * HOUR, until)
    assert [(d.label, d.start, d.end, d.hours) for d in days] == [
        ("2026-11-24", DAY0 + 6.0 * HOUR, DAY1, 18.0),
        ("2026-11-25", DAY1, DAY1 + 4.0 * HOUR, 4.0),
    ]
    assert build_utc_days(DAY1, DAY0) == []
    with pytest.raises(ValueError, match="--days"):
        default_since_for_days(until, 0)


def test_starbases_count_orders_serial_completions_and_funded_idle_hours_without_transit_double_count() -> None:
    day = Period("2026-11-25", DAY1, DAY1 + 24.0 * HOUR)
    orders = [(DAY1 + 600.0, 3), (DAY1 + 7200.0, 2)]
    samples: list[StarbaseSampleRow] = [
        (DAY1 - 300.0, 1, 0, 0, "squadron", False),  # 1 already owned before day start
        (DAY1 + 60.0, 1, 0, 0, "squadron", True),  # idle & funded for 240s
        (DAY1 + 300.0, 1, 0, 3, "sink", False),  # order placed -> no longer idle
        (DAY1 + 1800.0, 2, 0, 2, "sink", False),  # +1 finished (owned 1 -> 2)
        (DAY1 + 3600.0, 1, 1, 2, "sink", False),  # 1 launched on STATION (owned still 2 -> +0)
        (DAY1 + 5400.0, 2, 0, 2, "sink", False),  # STATION landed at hub (owned still 2 -> +0)
        (DAY1 + 7200.0, 4, 0, 0, "sink", True),  # +2 finished (owned 2 -> 4); followed by 20m stop (ignored)
        (DAY1 + 8500.0, 4, 0, 2, "sink", False),
    ]
    res = starbases_for_day(orders, samples, day)
    assert res == {
        "ordered": 5,
        "order_actions": 2,
        "finished": 3,
        "owned_start": 1,
        "owned_end": 4,
        "docked_start": 1,
        "docked_end": 4,
        "in_flight_end": 0,
        "queued_end": 2,
        "phase_end": "sink",
        "idle_funded_hours": pytest.approx(240.0 / 3600.0),
    }


def test_raids_and_builder_waits_compute_colony_shares_and_missing_resources() -> None:
    day = Period("2026-11-24", DAY0, DAY1)
    battles: list[BattleRow] = [
        (DAY0 + 100.0, "win", 100_000.0, 200_000.0, 300_000.0, 400_000.0, 0.0),
        (DAY0 + 500.0, "loss", 0.0, 0.0, 0.0, 0.0, 25_000.0),
    ]
    raids = raids_for_day([DAY0 + 50.0, DAY0 + 400.0, DAY1 + 10.0], battles, day)
    assert raids["attacks_launched"] == 2
    assert (raids["battles_won"], raids["battles_lost"]) == (1, 1)
    assert raids["loot_total"] == 1_000_000 and raids["loot_per_win"] == pytest.approx(1_000_000.0)
    assert raids["attacker_lost_spice"] == 25_000

    colonies: list[ColonySampleRow] = [
        (DAY0 + 60.0, 101, "02:380:12", "building", {}),
        (DAY0 + 120.0, 101, "02:380:12", "building", {}),
        (DAY0 + 60.0, 102, "02:381:07", "waiting_pig_iron", {"pig_iron": 500_000.0}),
        (DAY0 + 120.0, 102, "02:381:07", "transport_inbound", {"pig_iron": 500_000.0, "kryptonite": 100_000.0}),
    ]
    waits = builder_waits_for_day(colonies, [(DAY0 + 60.0, "pig_iron"), (DAY0 + 120.0, "kryptonite")], day)
    assert waits["colony_samples"] == 4
    assert waits["wait_share"] == pytest.approx(0.25)
    assert waits["inbound_wait_share"] == pytest.approx(0.25)
    assert waits["worst_colony"] == "02:381:07" and waits["max_colony_wait_share"] == pytest.approx(0.5)
    assert waits["colonies_over_10pct"] == 1
    assert waits["waiting_by_resource"] == {"pig_iron": 1}
    assert waits["shortfall_by_resource"] == {"pig_iron": 2, "kryptonite": 1}
    assert waits["empire_binding"] == {"kryptonite": 1, "pig_iron": 1}


def test_pages_fold_uncounted_galaxy_stepper_loads_without_double_counting_once_tracked() -> None:
    day = Period("2026-11-24", DAY0, DAY1)
    samples: list[PageSample] = [
        (DAY0 - 60.0, "b1", {"messages": 10.0, "galaxy": 1.0}),
        (DAY0 + 600.0, "b1", {"messages": 30.0, "galaxy": 2.0}),  # +20 messages, +1 open_galaxy
    ]
    gscans = [DAY0 + 100.0 + i for i in range(50)]  # 50 system loads (1 open + 49 arrow steps)
    before_fix = pages_with_galaxy_for_period(samples, gscans, day, running_hours=2.0)
    assert before_fix["ledger_total"] == pytest.approx(21.0)
    assert before_fix["galaxy_stepper_added"] == pytest.approx(49.0)
    assert before_fix["total"] == pytest.approx(70.0)
    assert before_fix["per_running_hour"] == pytest.approx(35.0)
    assert before_fix["by_purpose"] == {"galaxy": 50.0, "messages": 20.0}

    # Once `page-cut-1` counts every system load in PAGE_LEDGER['galaxy'], zero extra pages are added.
    samples_after: list[PageSample] = [
        (DAY0 - 60.0, "b1", {"messages": 10.0, "galaxy": 1.0}),
        (DAY0 + 600.0, "b1", {"messages": 30.0, "galaxy": 51.0}),
    ]
    after_fix = pages_with_galaxy_for_period(samples_after, gscans, day, running_hours=2.0)
    assert after_fix["galaxy_stepper_added"] == 0.0 and after_fix["total"] == pytest.approx(70.0)

    pre_ledger = pages_with_galaxy_for_period([], gscans, day, running_hours=2.0)
    assert pre_ledger["has_page_ledger"] is False and math.isnan(float(pre_ledger["total"]))  # type: ignore[arg-type]

    # Post-page-cut-1 (>= 2026-11-25T06:46:47Z): every stepper click is already counted in PAGE_LEDGER
    # (under `spy`, `galaxy_sweep`, or `galaxy`), so legacy `gscan_rows - ledger_galaxy` must add 0.
    post_start = parse_utc("2026-11-25T07:00:00Z")
    post_end = parse_utc("2026-11-25T10:00:00Z")
    post_win = Period("post_pc1", post_start, post_end)
    post_samples: list[PageSample] = [
        (post_start - 60.0, "b2", {"messages": 10.0, "spy": 5.0, "galaxy_sweep": 2.0}),
        (post_start + 3600.0, "b2", {"messages": 25.0, "spy": 85.0, "galaxy_sweep": 42.0}),
    ]
    post_gscans = [post_start + 60.0 + i for i in range(120)]
    post_res = pages_with_galaxy_for_period(post_samples, post_gscans, post_win, running_hours=1.0)
    assert post_res["galaxy_stepper_added"] == 0.0
    assert post_res["total"] == pytest.approx(135.0)
    assert post_res["ledger_total"] == pytest.approx(135.0)


def test_gates_clip_across_midnight_and_compute_page_resource_cost() -> None:
    events = [
        (DAY0 + 10.0 * HOUR, "gate_detected"),
        (DAY0 + 11.0 * HOUR, "gate_cleared"),  # 1h gate on day 0
        (DAY1 - 0.5 * HOUR, "gate_detected"),  # straddles midnight: 0.5h on day 0, 1.5h on day 1
        (DAY1 + 1.5 * HOUR, "gate_cleared"),
    ]
    intervals = pair_gate_intervals(events, until=DAY1 + 4.0 * HOUR)
    d0 = Period("2026-11-24", DAY0, DAY1)
    d1 = Period("2026-11-25", DAY1, DAY1 + 4.0 * HOUR)
    actions = [DAY0 + 11.0 * HOUR + 25.0, DAY1 + 1.5 * HOUR + 42.0]

    g0 = gates_for_period(
        intervals,
        actions,
        d0,
        pages_total=3000.0,
        fleet_income_per_run_h=6_000_000.0,
        total_income_per_run_h=12_000_000.0,
    )
    g1 = gates_for_period(
        intervals,
        actions,
        d1,
        pages_total=1000.0,
        fleet_income_per_run_h=6_000_000.0,
        total_income_per_run_h=12_000_000.0,
    )
    assert (g0["detected"], g0["cleared"], g0["hours_stopped"]) == (2, 1, pytest.approx(1.5))
    assert g0["resume_to_first_action_max_s"] == pytest.approx(25.0)
    assert g0["cost_per_page_fleet"] == pytest.approx(6_000_000.0 * 1.5 / 3000.0)
    assert (g1["detected"], g1["cleared"], g1["hours_stopped"]) == (0, 1, pytest.approx(1.5))
    assert g1["resume_to_first_action_max_s"] == pytest.approx(42.0)

    series = [(DAY0 + 60.0 * m, 10, 2_000_000.0, 1_000_000.0, 2_000_000.0, 1_000_000.0) for m in range(0, 1600, 2)]
    loot = [(DAY0 + HOUR * h, 3_000_000.0, 1_000_000.0) for h in range(28)]
    page_samples: list[PageSample] = [
        (DAY0 + 60.0, "b1", {"messages": 0.0}),
        (DAY0 + 9.9 * HOUR, "b1", {"messages": 1000.0}),
        (DAY1 - 0.5 * HOUR - 60.0, "b1", {"messages": 3500.0}),  # 2500 pages in complete span G1->G2
        (DAY1 + 3.0 * HOUR, "b1", {"messages": 4000.0}),
    ]
    econ = gate_economics_summary(
        page_samples, [], intervals, actions, series, loot, since=DAY0 - 24.0 * HOUR, until=DAY1 + 4.0 * HOUR
    )
    assert econ["has_page_ledger"] is True
    assert econ["gates_detected"] == 2
    assert econ["pages_total"] == pytest.approx(4000.0)
    assert econ["pages_per_gate"] == pytest.approx(2000.0)
    assert econ["complete_inter_gate_spans"] == 1
    assert econ["complete_span_pages_per_gate"] == pytest.approx(2500.0)
    assert econ["hours_stopped_per_gate"] == pytest.approx(1.5)
    assert econ["median_hours_stopped_per_gate"] == pytest.approx(1.5)
    assert float(econ["cost_per_page_fleet"]) > 0.0  # type: ignore[arg-type]


def test_slots_hub_logistics_and_manual_settings_separation() -> None:
    day = Period("2026-11-24", DAY0, DAY1)
    slot_rows: list[SlotSampleRow] = [
        (
            DAY0 + 60.0,
            {
                "max_slots": 130.0,
                "in_flight_high": 12.0,
                "in_flight_low": 50.0,
                "in_flight_event": 2.0,
                "low_cap": 70.0,
            },
            {"recycle": 45.0, "attack": 10.0},
        ),
        (
            DAY0 + 120.0,
            {
                "max_slots": 130.0,
                "in_flight_high": 20.0,
                "in_flight_low": 60.0,
                "in_flight_event": 4.0,
                "low_cap": 70.0,
            },
            {"recycle": 55.0, "attack": 14.0},
        ),
    ]
    slots = slots_for_day(slot_rows, day)
    assert slots["in_flight_high_mean"] == pytest.approx(16.0) and slots["in_flight_high_peak"] == 20
    assert slots["in_flight_low_mean"] == pytest.approx(55.0) and slots["in_flight_low_peak"] == 60
    assert slots["in_flight_event_mean"] == pytest.approx(3.0) and slots["in_flight_event_peak"] == 4
    assert slots["missions_mean"] == {"recycle": 50.0, "attack": 12.0}
    rendered_ev = format_scoreboard(
        {
            "days": [
                {
                    "date": "2026-11-24",
                    "start_ts": DAY0,
                    "end_ts": DAY1,
                    "hours": 24.0,
                    "running_hours": 24.0,
                    "slots": slots,
                }
            ]
        }
    )
    assert "event 3.0 (peak 4)" in rendered_ev

    transports: list[TransportRow] = [
        (DAY0 + 600.0, 1, "02:380:12", 2, "02:381:07", "loan", {"pig_iron": 500_000.0}, 1200.0),
        (DAY0 + 3600.0, 2, "02:381:07", 1, "02:380:12", "convoy", {"metal": 800_000.0}, 1200.0),  # returned <=6h!
        (DAY0 + 7200.0, 3, "02:382:04", 4, "02:379:06", "other", {"kryptonite": 100_000.0}, 600.0),
    ]
    hub = hub_logistics_for_day(transports, day)
    assert hub["loans"] == 1 and hub["loans_cargo_total"] == 500_000 and hub["loans_returned_within_6h"] == 1
    assert hub["convoys"] == 1 and hub["convoys_cargo_total"] == 800_000 and hub["other_transports"] == 1

    cfg_rows: list[ConfigHistoryRow] = [
        (1, DAY0 - 3600.0, {"merchant_auto": False}),  # initial bootstrap
        (2, DAY0 + 60.0, {"merchant_auto": False, "autonomy_profile": "custom"}),  # boot schema hydration
        (3, DAY0 + 600.0, {"merchant_auto": True, "autonomy_profile": "custom"}),  # manual edit!
        (
            4,
            DAY0 + 1200.0,
            {"merchant_auto": True, "autonomy_profile": "custom", "new_flag": True},
        ),  # hot-reload default
    ]
    manual, hydrations = extract_manual_config_changes(cfg_rows)
    assert hydrations == 2
    assert len(manual) == 1 and manual[0][1] == {"merchant_auto": (False, True)}
    day_ms = manual_settings_for_day(manual, day)
    assert day_ms["count"] == 1 and day_ms["keys_changed"] == ["merchant_auto"]
    streak = manual_settings_streak(manual, until=DAY0 + 600.0 + 86_400.0 * 2.5, baseline_ts=DAY0)
    assert streak["clean_days"] == pytest.approx(2.5)


def test_scoreboard_cli_reads_disposable_postgres_and_prints_text_and_strict_json(
    pg_dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    gw = RuntimeDatabaseGateway.from_dsn(pg_dsn, pool_size=2, max_overflow=0, ensure_ready=True)
    try:
        for minute in range(0, 61):
            gw.record_hourly_production(
                pig_iron_per_hour=2_000_000.0,
                metal_per_hour=1_000_000.0,
                kryptonite_per_hour=1_500_000.0,
                spice_per_hour=500_000.0,
                active_builders=12,
                ts=DAY0 + 60.0 * minute,
            )
        gw.save_strategy_config_snapshot({"starbase_first_squadron": 0}, ts=DAY0 - 600.0)
        gw.save_strategy_config_snapshot({"starbase_first_squadron": 3}, ts=DAY0 + 300.0)
        gw.save_strategy_config_snapshot({"starbase_first_squadron": 3, "new_boot_key": True}, ts=DAY0 + 600.0)

        for idx, (offset, pages_m, docked_sb) in enumerate(((-300.0, 10, 0), (300.0, 25, 0), (1800.0, 55, 1))):
            gw.record_plan_eval_sample(
                {
                    "totals": {"total_colonies": 1, "active_builders": 0},
                    "empire": {
                        "binding": "pig_iron",
                        "runtime": {"boot_id": "boot-1"},
                        "pages": {"total": pages_m, "by_purpose": {"messages": pages_m, "galaxy": 1}},
                        "starbases": {
                            "docked": docked_sb,
                            "in_flight": 0,
                            "queued": 1 if idx == 1 else 0,
                            "phase": "squadron",
                            "shipyards": [{"planet_id": 801, "is_hub": True, "queued_s16": 0 if idx == 0 else 1}],
                        },
                        "starbase_shipyards": {"stock_starbases": 3.0},
                        "slot_yardstick": {"max_slots": 120, "in_flight_high": 14, "in_flight_low": 40, "low_cap": 65},
                        "fleet": {"missions": {"recycle": {"fleets": 35}, "attack": {"fleets": 10}}},
                    },
                    "colonies": [
                        {
                            "planet_id": 801,
                            "coords": "02:380:12",
                            "state": "waiting_pig_iron",
                            "stock": {
                                "pig_iron": 5_000_000,
                                "metal": 9_000_000,
                                "kryptonite": 9_000_000,
                                "spice": 3_000_000,
                            },
                            "next": {"missing": {"pig_iron": 1_200_000}},
                            "ships": {"s16": docked_sb},
                        }
                    ],
                },
                planner_mode="ai_planner",
                ts=DAY0 + offset,
            )
        gw.record_runtime_event("gate_detected", ts=DAY0 + 900.0)
        gw.record_runtime_event("gate_cleared", ts=DAY0 + 1500.0)
        gw.record_action(
            source="api",
            command="build_ship",
            action={
                "kind": "BUILD_SHIP",
                "planet_id": 801,
                "planet_coords": "02:380:12",
                "target_id": 16,
                "target_level": 3,
                "target_name": "Imperial starbase",
            },
            executed=True,
            message="ok",
            ts=DAY0 + 1520.0,
            details={"ship_id": 16, "quantity": 3},
        )
        gw.record_action(
            source="api",
            command="transport",
            action={
                "kind": "TRANSPORT",
                "planet_id": 801,
                "planet_coords": "02:380:12",
                "target_id": 802,
                "target_name": "[02:381:07]",
            },
            executed=True,
            message="ok",
            ts=DAY0 + 1600.0,
            details={"cost": {"pig_iron": 400_000}, "plan": {"tag": "hub_lender"}, "flight_seconds_round_trip": 600.0},
        )
    finally:
        gw.close()

    with psycopg.connect(pg_dsn, autocommit=True) as wconn:
        wconn.execute(
            "INSERT INTO battle_reports (ts, msg_uid, outcome, pig_iron, metal, kryptonite, spice, loot_spice_eq, "
            "attacker_lost_spice, defender_lost_spice, debris_pig_iron, debris_metal, debris_spice_eq, rounds, raw_text) "
            "VALUES (%s, 'b1', 'win', 500000, 500000, 500000, 500000, 1000000, 0, 0, 0, 0, 0, 1, 'ok')",
            (DAY0 + 1200.0,),
        )
        wconn.execute(
            "INSERT INTO loot_recycle_hourly (hour_bucket, stolen_pig_iron, stolen_metal, stolen_kryptonite, "
            "stolen_spice, stolen_total, recycled_pig_iron, recycled_metal, recycled_kryptonite, recycled_spice, "
            "recycled_total, attack_count, recycle_count, updated_at) "
            "VALUES (%s, 500000, 500000, 500000, 500000, 2000000, 0, 0, 0, 0, 0, 1, 0, %s)",
            (DAY0, DAY0 + 1200.0),
        )
        for step_i in range(10):
            wconn.execute(
                "INSERT INTO galaxy_scan_history (ts, galaxy, system) VALUES (%s, 2, %s)",
                (DAY0 + 400.0 + step_i, 380 + step_i),
            )

    days = build_utc_days(DAY0, DAY0 + HOUR)
    with psycopg.connect(pg_dsn, autocommit=True) as conn:
        conn.execute("SET default_transaction_read_only = on")
        sb = build_scoreboard(conn, days, until=DAY0 + HOUR)

    d_rec = sb["days"][0]  # type: ignore[index]
    assert (
        d_rec["starbases"]["ordered"] == 3
        and d_rec["starbases"]["finished"] == 1
        and d_rec["starbases"]["docked_end"] == 1
    )
    assert d_rec["raids"]["battles_won"] == 1 and d_rec["raids"]["loot_total"] == 2_000_000
    assert d_rec["builders"]["wait_share"] == pytest.approx(1.0)
    assert d_rec["pages"]["total"] == pytest.approx(55.0)  # 45 messages + 10 galaxy stepper loads
    assert d_rec["galaxy_views"]["has_galaxy_views_ledger"] is False
    assert d_rec["gates"]["detected"] == 1 and d_rec["gates"]["resume_to_first_action_max_s"] == pytest.approx(20.0)
    assert d_rec["slots"]["in_flight_high_mean"] == pytest.approx(14.0)
    assert d_rec["hub_logistics"]["loans"] == 1 and d_rec["hub_logistics"]["loans_cargo_total"] == 400_000
    assert d_rec["manual_settings"]["count"] == 1 and d_rec["manual_settings"]["keys_changed"] == [
        "starbase_first_squadron"
    ]

    rendered = format_scoreboard(sb)
    assert "ordered 3, finished 1, owned 1 (docked 1, in flight 0" in rendered
    assert "furnace duty" in rendered
    assert "galaxy hits by kind" in rendered
    assert "02:380:12 100% [pig_iron]" in rendered
    assert "cost of 1 page" in rendered

    assert main(["--dsn", pg_dsn, "--since", "2026-11-24T00:00Z", "--until", "2026-11-24T01:00Z", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["days"][0]["date"] == "2026-11-24"
    assert payload["gate_economics"]["gates_detected"] == 1


def test_per_day_gate_loss_uses_window_income_instead_of_partial_day_loot_spike() -> None:
    class _FakeCursor:
        def __init__(self, rows: list[tuple[object, ...]]) -> None:
            self._rows = rows

        def fetchall(self) -> list[tuple[object, ...]]:
            return self._rows

    class _FakeConn:
        def execute(self, query: str, _params: object = None) -> _FakeCursor:
            if "FROM hourly_production_history" in query:
                # 24 running hours on DAY0 + 1 running hour on DAY1 = 25 running hours total at 4M mines/h.
                rows: list[tuple[object, ...]] = [
                    (DAY0 + 180.0 * i, 10, 1_000_000.0, 1_000_000.0, 1_000_000.0, 1_000_000.0) for i in range(481)
                ] + [(DAY1 + 180.0 * i, 10, 1_000_000.0, 1_000_000.0, 1_000_000.0, 1_000_000.0) for i in range(21)]
                return _FakeCursor(rows)
            if "FROM loot_recycle_hourly" in query:
                # 50M loot lands in the first hour of DAY1 from raids launched before midnight (2M/run h over 25h).
                return _FakeCursor([(DAY1, 50_000_000.0, 0.0)])
            if "FROM runtime_events" in query:
                return _FakeCursor([(DAY1 + HOUR, "gate_detected"), (DAY1 + 3.0 * HOUR, "gate_cleared")])
            return _FakeCursor([])

    until = DAY1 + 3.0 * HOUR
    days = build_utc_days(DAY0, until)
    sb = build_scoreboard(_FakeConn(), days, until=until)
    day1_gates = sb["days"][1]["gates"]  # type: ignore[index]
    assert day1_gates["hours_stopped"] == pytest.approx(2.0)
    # Window fleet income = 50M / 25 running h = 2M/h -> 2.0h stop loses 4M (NOT 50M/1h * 2h = 100M).
    assert day1_gates["resources_lost_fleet"] == pytest.approx(4_000_000.0)
    assert day1_gates["resources_lost_total"] == pytest.approx(12_000_000.0)


def test_cli_rejects_bad_arguments_with_usage_exit_code() -> None:
    assert main(["--days", "0"]) == 2
    assert main(["--since", "not-a-timestamp"]) == 2
    assert main(["--since", "2026-11-25T00:00Z", "--until", "2026-11-24T00:00Z"]) == 2


def test_furnace_duty_for_day_and_format_line_measure_duty_metal_rate_and_jit_off_hours() -> None:
    day = Period("2026-11-28", DAY1, DAY1 + 24.0 * HOUR)
    samples = [
        (DAY1 + 600.0, 6.0, 2_400_000.0, 1_200_000.0),
        (DAY1 + 1200.0, 8.0, 2_400_000.0, 1_200_000.0),
    ]
    b2_actions = [
        # Started JIT save 1h before midnight, resumed 3h after midnight -> 3.0h inside day.
        (DAY1 - 1.0 * HOUR, 101, 0, "AI-Planner: Fusion plant needs 5M more Pig iron (JIT save) — disable"),
        (DAY1 + 3.0 * HOUR, 101, 100, "AI-Planner surplus: resume smelting Metal"),
        # Energy stop for 2h -> counted in total_off_hours, NOT jit_off_hours.
        (DAY1 + 4.0 * HOUR, 102, 0, "AI-Planner: insufficient free energy — disable"),
        (DAY1 + 6.0 * HOUR, 102, 100, "AI-Planner surplus: resume"),
    ]
    res = furnace_duty_for_day(samples, b2_actions, day)
    assert res["samples"] == 2
    assert res["duty_pct"] == pytest.approx(50.0)
    assert res["furnaces_on_mean"] == pytest.approx(7.0)
    assert res["metal_per_hour"] == pytest.approx(1_200_000.0)
    assert res["installed_metal_per_hour"] == pytest.approx(2_400_000.0)
    assert res["jit_off_hours"] == pytest.approx(3.0)
    assert res["total_off_hours"] == pytest.approx(5.0)
    line = format_furnace_duty_line(res)
    assert "50.0% (7.0 ON)" in line
    assert "Metal 1.20M/h real vs 2.40M/h installed" in line
    assert "JIT off 3.0 h" in line


def test_fleet_views_daily_loads_and_checks_per_1k_loads_on_scoreboard() -> None:
    from scripts._mission_scoreboard_fleet import (
        fleet_views_for_period,
        fleet_views_window_summary,
        format_fleet_views_day_line,
        format_fleet_views_header_line,
    )

    samples: list[PageSample] = [
        (DAY0 + 60.0, "b1", {"transport": 10.0, "attack": 5.0}),
        (DAY0 + 18.0 * HOUR, "b1", {"transport": 210.0, "attack": 105.0}),
        (DAY1 + 60.0, "b1", {"transport": 230.0, "attack": 115.0}),
        (DAY1 + 20.0 * HOUR, "b1", {"transport": 330.0, "attack": 165.0}),
    ]
    intervals = [(DAY0 + 12.0 * HOUR, DAY0 + 12.5 * HOUR, True)]
    day0_fv = fleet_views_for_period(samples, Period("d0", DAY0, DAY1), gates_detected=1, running_hours=20.0)
    assert day0_fv["has_fleet_views_ledger"] is True
    assert day0_fv["total"] == pytest.approx(300.0)
    assert day0_fv["per_running_hour"] == pytest.approx(15.0)
    assert day0_fv["checks_per_1k_loads"] == pytest.approx(1000.0 / 300.0)
    day_line = format_fleet_views_day_line({"fleet_views": day0_fv})
    assert (
        "  fleet-page loads             300/d (15.0/run h, 3.33 checks/1k loads): transport 200, attack 100" == day_line
    )

    win_fv = fleet_views_window_summary(samples, intervals, until=DAY1 + 24.0 * HOUR)
    assert win_fv["has_fleet_views_ledger"] is True
    assert win_fv["total"] == pytest.approx(480.0)
    assert win_fv["gates_detected"] == 1
    assert win_fv["checks_per_1k_loads"] == pytest.approx(1000.0 / 480.0)
    hdr_line = format_fleet_views_header_line({"fleet_views": win_fv})
    assert (
        "fleet-page loads           " in hdr_line and "480 loads" in hdr_line and "checks = 2.08/1k loads" in hdr_line
    )
