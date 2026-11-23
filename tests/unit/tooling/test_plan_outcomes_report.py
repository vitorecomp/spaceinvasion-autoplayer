"""Tests for `scripts/plan_outcomes_report.py` and its pure metrics in `scripts/_plan_outcomes_metrics.py`."""

from __future__ import annotations

import json
import math

import psycopg
import pytest

from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.runtime.bridge._db_gateway import RuntimeDatabaseGateway
from scripts._plan_outcomes_metrics import (
    EmpireTimeline,
    GameStatsSample,
    PageSample,
    Period,
    build_periods,
    count_by_key,
    game_stats_delta,
    game_stats_report_lines,
    growth_pct_per_hour,
    mean_in_period,
    overlap_sum,
    page_report_lines,
    pages_by_purpose,
    parse_utc,
    running_stats,
    spend_by_group,
    storage_full_share,
    value_change_per_hour,
)
from scripts.plan_outcomes_report import build_report, format_report, main

HOUR: float = 3600.0
T0: float = parse_utc("2026-11-20T08:00:00Z")


def test_marks_become_consecutive_periods_and_times_default_to_utc() -> None:
    assert (
        parse_utc("2026-11-20T08:00") == parse_utc("2026-11-20T08:00:00+00:00") == parse_utc("2026-11-20T05:00-03:00")
    )
    periods = build_periods([("v4", T0 + 10 * HOUR), ("v3", T0), ("late", T0 + 99 * HOUR)], until=T0 + 24 * HOUR)
    assert [(p.label, p.start, p.end) for p in periods] == [
        ("v3", T0, T0 + 10 * HOUR),
        ("v4", T0 + 10 * HOUR, T0 + 24 * HOUR),
    ]
    assert periods[0].hours == 10.0
    assert periods[0].holds(T0) and not periods[0].holds(T0 + 10 * HOUR)


def test_running_stats_weight_by_time_and_leave_stops_out() -> None:
    series = [
        (T0, 2, 0.0, 100.0, 0.0, 0.0),
        (T0 + 60.0, 4, 0.0, 300.0, 0.0, 0.0),
        (T0 + 180.0, 9, 0.0, 900.0, 0.0, 0.0),  # followed by a 20-minute stop: not counted
        (T0 + 1380.0, 1, 0.0, 0.0, 0.0, 0.0),
    ]
    stats = running_stats(series, Period("p", T0, T0 + HOUR))
    assert stats["running_hours"] == pytest.approx(180.0 / 3600.0)
    assert stats["builders"] == pytest.approx((2 * 60.0 + 4 * 120.0) / 180.0)
    assert stats["metal_per_hour"] == pytest.approx((100.0 * 60.0 + 300.0 * 120.0) / 180.0)
    empty = running_stats(series, Period("later", T0 + 10 * HOUR, T0 + 11 * HOUR))
    assert empty["running_hours"] == 0.0 and math.isnan(empty["builders"])


def test_growth_is_percent_per_hour_between_the_ends_of_the_period() -> None:
    series = [(T0 + 60.0 * i, 0, 0.0, 0.0, 1_000.0 + (i >= 600) * 200.0, 0.0) for i in range(0, 1201, 10)]
    growth = growth_pct_per_hour(series, Period("p", T0, T0 + 20 * HOUR), 4, window_s=600.0)
    assert growth == pytest.approx(20.0 / 20.0)  # +20% over 20 hours
    assert math.isnan(growth_pct_per_hour([], Period("p", T0, T0 + HOUR), 4))


def test_timeline_finds_level_ups_and_weights_furnace_use_by_time() -> None:
    snapshots = [
        (T0 - 100.0, 1, {"b1": 10, "b2": 5, "b12": 3}, 100),
        (T0 - 100.0, 2, {"b1": 10, "b2": 5}, 0),
        (T0 + 600.0, 1, {"b1": 11, "b2": 5, "b12": 5}, 100),  # mine +1, Metal warehouse +2
        (T0 + 1800.0, 1, {"b1": 11, "b2": 5, "b12": 5}, 0),  # furnace switched off at half time
        (T0 + 7200.0, 2, {"b1": 10, "b2": 6}, None),  # after the period
    ]
    timeline = EmpireTimeline(snapshots)
    period = Period("p", T0, T0 + HOUR)
    assert timeline.level_ups(period) == [("b1", 10, 11), ("b12", 3, 5)]
    assert timeline.level_ups(Period("later", T0 + HOUR, T0 + 3 * HOUR)) == [("b2", 5, 6)]

    furnace = timeline.furnace(period, lambda level: 1_000.0 * level)
    assert furnace["capacity"] == pytest.approx(10_000.0)  # two furnaces of level 5
    assert furnace["on"] == pytest.approx(2_500.0)  # colony 1 on for half the hour, colony 2 off
    assert furnace["share_on"] == pytest.approx(0.25)
    assert math.isnan(EmpireTimeline([]).furnace(period, lambda level: 1.0)["capacity"])


def test_spend_prices_every_level_and_groups_the_buildings() -> None:
    spend = spend_by_group(
        [("b1", 10, 11), ("b12", 3, 5), ("b7", 0, 1)],
        lambda key, level: {"pig_iron": 100.0 * level, "metal": 10.0 if key == "b12" else 0.0},
    )
    assert spend["levels"] == 4.0
    assert spend["mines_levels"] == 1.0 and spend["warehouses_levels"] == 2.0 and spend["other_levels"] == 1.0
    assert spend["mines_resources"] == 1_100.0
    assert spend["warehouses_resources"] == (400.0 + 10.0) + (500.0 + 10.0)
    assert spend["metal"] == 20.0
    assert spend["resources"] == 1_100.0 + 920.0 + 100.0


def test_storage_full_share_counts_colony_samples_at_the_cap() -> None:
    caps = {"pig_iron": 1_000.0, "metal": 1_000.0, "kryptonite": 0.0, "spice": 1_000.0}
    rows = [
        (T0, {"pig_iron": 1_000.0, "metal": 10.0, "kryptonite": 5.0, "spice": 995.0}, caps),
        (T0 + 60.0, {"pig_iron": 500.0, "metal": 10.0, "kryptonite": 5.0, "spice": 100.0}, caps),
        (T0 + 9 * HOUR, {"pig_iron": 1_000.0}, caps),
    ]
    share = storage_full_share(rows, Period("p", T0, T0 + HOUR))
    assert share == {"pig_iron": 0.5, "metal": 0.0, "kryptonite": 0.0, "spice": 0.5, "samples": 2.0}
    assert math.isnan(storage_full_share([], Period("p", T0, T0 + HOUR))["pig_iron"])


def test_bucket_sums_running_totals_counts_and_means() -> None:
    period = Period("p", T0 + 0.5 * HOUR, T0 + 2 * HOUR)
    assert overlap_sum([(T0, 100.0), (T0 + HOUR, 60.0), (T0 + 2 * HOUR, 999.0)], period) == pytest.approx(50.0 + 60.0)
    points = [(T0, 1_000.0), (T0 + HOUR, 1_600.0), (T0 + 1.9 * HOUR, 2_500.0)]
    assert value_change_per_hour(points, period) == pytest.approx((2_500.0 - 1_000.0) / 1.5)
    assert math.isnan(value_change_per_hour([], period))
    keyed = [(T0, "BUILD"), (T0 + HOUR, "BUILD"), (T0 + HOUR, "ATTACK"), (T0 + 1.5 * HOUR, "BUILD")]
    assert count_by_key(keyed, period) == {"BUILD": 2, "ATTACK": 1}
    assert (
        mean_in_period([(T0, 99.0), (T0 + HOUR, 2.0), (T0 + 1.5 * HOUR, 4.0), (T0 + 1.6 * HOUR, float("nan"))], period)
        == 3.0
    )


def _state(ts: float, *, kryptonite: int, mine_level: int) -> GameState:
    planet = PlanetState(
        planet_id=801,
        name="Prime",
        coords="02:380:01",
        planet_type="normal",
        temperature=25,
        fields_used=70,
        fields_max=300,
        resources=Resources(60_000, 10_000, kryptonite, 10_000),
        storage=Resources(500_000, 500_000, 500_000, 500_000),
        energy=EnergyBalance(produced=4000, used=1500),
        buildings={"b1": mine_level, "b2": 10, "b3": 4, "b4": 4, "b5": 14},
        economy_rates={"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
    )
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="cmdr",
        timestamp=ts,
        planets=(planet,),
        active_planet_id=801,
        speedup_factor=20.0,
    )


def test_report_reads_a_real_database_and_prints_every_period(pg_dsn: str, capsys: pytest.CaptureFixture[str]) -> None:
    gw = RuntimeDatabaseGateway.from_dsn(pg_dsn, pool_size=2, max_overflow=0, ensure_ready=True)
    try:
        for minute in range(0, 121):
            gw.record_hourly_production(
                metal_per_hour=1_000.0,
                kryptonite_per_hour=2_000.0 + 10.0 * minute,
                active_builders=3,
                ts=T0 + 60.0 * minute,
            )
        for ts, kry, level in ((T0 + 60.0, 499_999, 16), (T0 + 30 * 60.0, 100_000, 17)):
            state = _state(ts, kryptonite=kry, mine_level=level)
            gw.record_state_snapshot(state, planet_min_interval_seconds=0.0, rank_min_interval_seconds=0.0)
            gw.record_full_state_snapshot(state, source="bridge")
        sample = {
            "totals": {"total_colonies": 1, "active_builders": 1, "idle_with_affordable": 1, "lost_per_hour": 500.0,
                       "metal_per_hour": 400.0, "furnace_capacity_per_hour": 800.0},
            "empire": {"binding": "metal"},
            "colonies": [{"planet_id": 801, "state": "waiting_metal"}],
        }  # fmt: skip
        gw.record_plan_eval_sample(sample, planner_mode="ai_planner", ts=T0 + 300.0)
        gw.record_runtime_event("api_boot", ts=T0 + 10.0)
        gw.record_action(source="api", command="build", executed=True, message="ok", ts=T0 + 400.0,
                         details={"plan": {"tag": "fill"}})  # fmt: skip
    finally:
        gw.close()

    periods = build_periods([("first", T0), ("second", T0 + HOUR)], until=T0 + 2 * HOUR)
    with psycopg.connect(pg_dsn, autocommit=True) as conn:
        conn.execute("SET default_transaction_read_only = on")
        report = build_report(conn, periods)

    first, second = report
    assert first["label"] == "first" and second["label"] == "second"
    assert first["builders"] == pytest.approx(3.0) and first["metal_per_hour"] == pytest.approx(1_000.0)
    assert first["levels"] == 1.0 and first["levels_per_hour"] == pytest.approx(1.0)  # Pig iron mine 16 -> 17
    assert first["resources_into_buildings_per_hour"] > 0.0
    assert first["warehouse_full"]["kryptonite"] == 0.5  # full in one of two snapshots
    assert first["kryptonite_growth_pct_per_hour"] > 0.0
    assert first["samples"] == 1 and first["lost_per_hour"] == 500.0 and first["furnace_use"] == 0.5
    assert first["idle_with_affordable_share"] == 1.0
    assert (first["binding"], first["idle_states"]) == ({"metal": 1}, {"waiting_metal": 1})
    assert (first["actions_by_kind"], first["actions_by_rule"], first["events"]) == (
        {"BUILD": 1},
        {"fill": 1},
        {"api_boot": 1},
    )
    assert second["samples"] == 0 and second["levels"] == 0.0 and second["actions_by_kind"] == {}

    text = format_report(report)
    assert "first: 2026-11-20 08:00 to 2026-11-20 09:00 UTC, 1.0 h" in text
    assert "next steps short of          metal 100%" in text
    assert "executed actions by rule     fill 1" in text
    assert "lost to full warehouses      -" in text  # the second period has no samples

    assert main(["--dsn", pg_dsn, "--mark", "first=2026-11-20T08:00", "--until", "2026-11-20T09:00", "--json"]) == 0
    printed = json.loads(capsys.readouterr().out)  # strict JSON: a figure that could not be measured is null
    assert printed[0]["label"] == "first" and printed[0]["server_points_per_hour"] is None


def test_pages_are_the_difference_of_the_running_counters_of_one_process() -> None:
    period = Period("p", T0, T0 + HOUR)
    samples: list[PageSample] = [
        (T0 - 300.0, "boot-a", {"attack": 40.0, "state": 10.0}),  # before the period: only the base
        (T0 + 300.0, "boot-a", {"attack": 47.0, "state": 10.0, "recycle": 5.0}),
        (T0 + 600.0, "boot-a", {"attack": 47.0, "state": 16.0, "recycle": 5.0}),
        (T0 + 900.0, "boot-b", {"state": 4.0, "untagged": 1.0}),  # a restart: its counters began at zero
        (T0 + 1200.0, "boot-b", {"state": 9.0, "untagged": 1.0}),
        (T0 + HOUR + 60.0, "boot-b", {"state": 99.0}),  # after the period
    ]
    assert pages_by_purpose(samples, period) == {"state": 15.0, "attack": 7.0, "recycle": 5.0, "untagged": 1.0}
    # Without a sample before it the first one is only a base: nothing says when its process started.
    assert pages_by_purpose(samples[1:3], period) == {"state": 6.0}
    assert pages_by_purpose([], period) == {} and pages_by_purpose(samples[:1], period) == {}


def test_the_page_lines_show_pages_by_purpose_per_action_and_what_a_page_brought_in() -> None:
    rec: dict[str, object] = {
        "hours": 10.0,
        "running_hours": 8.0,
        "pages": {"recycle": 400.0, "attack": 200.0, "build": 100.0, "state": 96.0, "untagged": 4.0},
        "actions_by_kind": {"RECYCLE": 50, "BUILD": 40, "ATTACK": 25, "SPY": 3},
        "loot_per_hour": 600_000.0,
        "recycled_per_hour": 300_000.0,
        "resources_into_buildings_per_hour": 4_000_000.0,
    }
    assert page_report_lines(rec) == [
        "  pages loaded                   800 (100 per running hour), 0.5% without a purpose",
        "    by purpose                   recycle 400, attack 200, build 100, state 96, untagged 4",
        "    per executed action          recycle 8.0, build 2.5, attack 8.0",
        "    brought in per page          attack 30,000 loot, recycle 7,500 recycled, build 400,000 into buildings",
    ]
    # A period from before the ledger, or one that could not be measured, prints a dash.
    assert page_report_lines({"pages": {}, "hours": 1.0}) == ["  pages loaded                   -"]
    assert page_report_lines({"hours": float("nan")}) == ["  pages loaded                   -"]
    lone = page_report_lines({"pages": {"state": 3.0}, "hours": float("nan"), "running_hours": 0.0})
    assert lone[0] == "  pages loaded                   3, 0.0% without a purpose"
    assert lone[2:] == ["    per executed action          -", "    brought in per page          -"]


def test_the_report_reads_the_page_ledger_from_the_samples(pg_dsn: str) -> None:
    gw = RuntimeDatabaseGateway.from_dsn(pg_dsn, pool_size=2, max_overflow=0, ensure_ready=True)
    try:
        for offset, attack in ((-600.0, 10), (300.0, 16), (900.0, 30)):
            sample = {
                "totals": {"total_colonies": 1},
                "empire": {
                    "runtime": {"boot_id": "boot-a"},
                    "pages": {"total": attack, "by_purpose": {"attack": attack}},
                },
                "colonies": [],
            }
            gw.record_plan_eval_sample(sample, planner_mode="ai_planner", ts=T0 + offset)
        gw.record_plan_eval_sample({"totals": {}, "empire": {}, "colonies": []}, ts=T0 + 1500.0)  # no ledger yet
    finally:
        gw.close()
    with psycopg.connect(pg_dsn, autocommit=True) as conn:
        conn.execute("SET default_transaction_read_only = on")
        report = build_report(conn, build_periods([("first", T0)], until=T0 + HOUR))
    assert report[0]["pages"] == {"attack": 20.0}  # 30 at the last sample, 10 at the one before the period
    assert "  pages loaded                   20" in format_report(report)


def test_game_stats_delta_and_report_lines_compute_period_differences(pg_dsn: str) -> None:
    period = Period("p", T0, T0 + HOUR)
    samples: list[GameStatsSample] = [
        (T0 - 300.0, {"battles_won": 100.0, "battles_lost": 2.0}),  # outside period: ignored
        (
            T0 + 300.0,
            {
                "read_ts": T0 + 250.0,
                "battles_won": 150.0,
                "battles_lost": 10.0,
                "units_lost_attack": 40.0,
                "captured_resources": 30_000_000.0,
                "captured_resources_spice": 14_000_000.0,
                "recycled_resources": 20_000_000.0,
                "recycled_resources_spice": 8_000_000.0,
            },
        ),
        (
            T0 + 1800.0,
            {
                "read_ts": T0 + 1700.0,
                "battles_won": 163.0,
                "battles_lost": 12.0,
                "units_lost_attack": 64.0,
                "captured_resources": 32_534_477.0,
                "captured_resources_spice": 15_039_985.0,
                "recycled_resources": 33_543_901.0,
                "recycled_resources_spice": 13_859_130.0,
            },
        ),
        (T0 + HOUR + 60.0, {"battles_won": 999.0, "battles_lost": 99.0}),  # after period: ignored
    ]
    delta = game_stats_delta(samples, period)
    assert delta == {
        "battles_lost": 2.0,
        "battles_won": 13.0,
        "captured_resources": 2_534_477.0,
        "captured_resources_spice": 1_039_985.0,
        "recycled_resources": 13_543_901.0,
        "recycled_resources_spice": 5_859_130.0,
        "units_lost_attack": 24.0,
    }
    assert game_stats_delta(samples[:2], period) == {}
    assert game_stats_report_lines({"game_stats": {}}) == ["  game statistics                -"]
    assert game_stats_report_lines({"game_stats": delta}) == [
        "  game statistics                battles won 13, lost 2; units lost 24",
        "    captured / recycled          captured 2,534,477 (1,039,985 Spice); recycled 13,543,901 (5,859,130 Spice)",
    ]

    gw = RuntimeDatabaseGateway.from_dsn(pg_dsn, pool_size=2, max_overflow=0, ensure_ready=True)
    try:
        gw.record_plan_eval_sample({"totals": {}, "empire": {}, "colonies": []}, ts=T0 + 60.0)
        for offset, stats_map in ((300.0, samples[1][1]), (900.0, samples[1][1]), (1800.0, samples[2][1])):
            gw.record_plan_eval_sample(
                {"totals": {"total_colonies": 1}, "empire": {"game_stats": dict(stats_map)}, "colonies": []},
                planner_mode="ai_planner",
                ts=T0 + offset,
            )
    finally:
        gw.close()

    with psycopg.connect(pg_dsn, autocommit=True) as conn:
        conn.execute("SET default_transaction_read_only = on")
        report = build_report(conn, build_periods([("first", T0), ("second", T0 + HOUR)], until=T0 + 2 * HOUR))
    assert report[0]["game_stats"] == delta
    assert report[1]["game_stats"] == {}
    rendered = format_report(report)
    assert "  game statistics                battles won 13, lost 2; units lost 24" in rendered
    assert (
        "    captured / recycled          captured 2,534,477 (1,039,985 Spice); recycled 13,543,901 (5,859,130 Spice)"
        in rendered
    )
    assert "  game statistics                -" in rendered


def test_bad_arguments_exit_with_the_usage_code() -> None:
    assert main([]) == 2
    assert main(["--mark", "no-time"]) == 2
    assert main(["--mark", "x=not-a-date"]) == 2
    assert main(["--mark", "late=2026-11-21T00:00", "--until", "2026-11-20T00:00"]) == 2
