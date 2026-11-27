"""Hermetic PG-16 and pure unit tests for `backend/db/queries/hub_ledger.py` and `scripts/hub_ledger_report.py`."""

from __future__ import annotations

from collections.abc import Sequence
import datetime as dt
import json

import pytest
from sqlalchemy.orm import Session

from backend.combat.cargo import fleet_cargo_capacity
from backend.core.catalog import BUILDING_BY_ID, building_cost, mine_production_per_hour, resolve_unit
from backend.db.models import (
    ActionHistory,
    BattleReport,
    LatestStateHot,
    PlanetSnapshot,
    RuntimeEvent,
)
from backend.db.queries.hub_ledger import (
    HubCargoFlightEvent,
    HubShipOrderEvent,
    HubStockPoint,
    build_hub_ship_inflow_hours,
    query_hub_ledger,
    query_hub_ship_inflow_hourly,
    resolve_hub_planet,
)
from backend.db.session import create_db_engine
from backend.runtime.bridge._db_gateway import RuntimeDatabaseGateway
from scripts._plan_outcomes_metrics import parse_utc
from scripts.hub_ledger_report import format_report, main

HOUR: float = 3600.0
T0: float = parse_utc("2026-11-26T00:00:00Z")


def _zero() -> dict[str, int]:
    return {"pig_iron": 0, "metal": 0, "kryptonite": 0, "spice": 0}


def test_pure_build_hub_ship_inflow_hours_save_cargo_neutrality_and_completeness() -> None:
    """In-flight save cargo must leave realized net-for-ships inflow invariant across boundary flights."""
    pts_plain = [
        HubStockPoint(
            ts=T0, stocks={"pig_iron": 1000, "metal": 10_000_000, "kryptonite": 8_000_000, "spice": 12_000_000}
        ),
        HubStockPoint(
            ts=T0 + 0.5 * HOUR,
            stocks={"pig_iron": 1200, "metal": 12_000_000, "kryptonite": 9_000_000, "spice": 13_000_000},
        ),
        HubStockPoint(
            ts=T0 + 1.0 * HOUR,
            stocks={"pig_iron": 1400, "metal": 11_000_000, "kryptonite": 8_000_000, "spice": 13_500_000},
        ),
        HubStockPoint(
            ts=T0 + 1.5 * HOUR,
            stocks={"pig_iron": 1600, "metal": 12_500_000, "kryptonite": 9_000_000, "spice": 14_500_000},
        ),
        HubStockPoint(
            ts=T0 + 2.0 * HOUR,
            stocks={"pig_iron": 1800, "metal": 14_000_000, "kryptonite": 10_000_000, "spice": 15_500_000},
        ),
    ]
    orders = [
        HubShipOrderEvent(
            ts=T0 + 0.75 * HOUR,
            spend={"pig_iron": 0, "metal": 3_000_000, "kryptonite": 2_000_000, "spice": 500_000},
            starbase_count=1,
        )
    ]
    baseline = build_hub_ship_inflow_hours(pts_plain, orders, (), since_ts=T0, until_ts=T0 + 2 * HOUR)
    assert len(baseline) == 2
    assert all(h.complete for h in baseline)
    assert baseline[0].realized_net_for_ships["metal"] == 4_000_000
    assert baseline[0].realized_net_for_ships["kryptonite"] == 2_000_000
    assert baseline[0].realized_net_for_ships["spice"] == 2_000_000

    # Same underlying world, except a standing save removes [1M M, 2M K, 5M S] at T0+0.6h and returns at T0+1.4h.
    cargo = {"pig_iron": 0, "metal": 1_000_000, "kryptonite": 2_000_000, "spice": 5_000_000}
    pts_saved = [
        pts_plain[0],
        pts_plain[1],
        HubStockPoint(
            ts=T0 + 1.0 * HOUR,
            stocks={"pig_iron": 1400, "metal": 10_000_000, "kryptonite": 6_000_000, "spice": 8_500_000},
        ),
        pts_plain[3],
        pts_plain[4],
    ]
    flights = [HubCargoFlightEvent(launch_ts=T0 + 0.6 * HOUR, return_ts=T0 + 1.4 * HOUR, cargo=cargo)]
    with_save = build_hub_ship_inflow_hours(pts_saved, orders, flights, since_ts=T0, until_ts=T0 + 2 * HOUR)
    for b_hr, s_hr in zip(baseline, with_save, strict=True):
        assert s_hr.realized_net_for_ships == b_hr.realized_net_for_ships
        assert s_hr.realized_net_for_ships_per_hour == b_hr.realized_net_for_ships_per_hour
        for rk in cargo:
            assert (s_hr.in_flight_cargo_end[rk] - s_hr.in_flight_cargo_start[rk]) == (
                s_hr.save_cargo_out[rk] - s_hr.save_cargo_in[rk]
            )

    # Gap > 1800s across T0 + 1h boundary -> complete=False.
    gapped = build_hub_ship_inflow_hours(
        [pts_plain[0], pts_plain[1], pts_plain[4]],
        orders,
        (),
        since_ts=T0,
        until_ts=T0 + 2 * HOUR,
    )
    assert gapped[0].complete is False
    assert gapped[1].complete is False


def test_resolve_hub_planet_cold_start_and_custom_non_12476_hub(pg_dsn: str) -> None:
    """Empty DB and cold-start account return None; custom non-12476 hub is discovered dynamically."""
    gw = RuntimeDatabaseGateway.from_dsn(pg_dsn, pool_size=2, max_overflow=0, ensure_ready=True)
    gw.close()
    engine = create_db_engine(pg_dsn, pool_size=1, max_overflow=0)
    try:
        with Session(engine) as s:
            assert resolve_hub_planet(s) == (None, "")
            empty_series = query_hub_ship_inflow_hourly(s, since_ts=T0, until_ts=T0 + HOUR)
            assert empty_series.hub_planet_id is None
            assert empty_series.hours == ()

            cold_state = {
                "timestamp": T0,
                "planets": [
                    {
                        "planet_id": 50001,
                        "coords": "04:010:02",
                        "name": "Start",
                        "planet_type": "normal",
                        "buildings": {"b8": 0},
                    }
                ],
            }
            s.add(LatestStateHot(id=1, source_snapshot_id=1, ts=T0, planet_count=1, state_json=json.dumps(cold_state)))
            s.commit()
            assert resolve_hub_planet(s) == (None, "")

            hot_row = s.get(LatestStateHot, 1)
            assert hot_row is not None
            live_state = {
                "timestamp": T0,
                "active_planet_id": 99999,
                "planets": [
                    {
                        "planet_id": 88888,
                        "coords": "03:112:04",
                        "name": "Col",
                        "planet_type": "normal",
                        "buildings": {"b8": 4},
                    },
                    {
                        "planet_id": 99999,
                        "coords": "03:111:05",
                        "name": "CustomHub",
                        "planet_type": "normal",
                        "buildings": {"b8": 12},
                    },
                ],
            }
            hot_row.state_json = json.dumps(live_state)
            s.commit()
            assert resolve_hub_planet(s) == (99999, "03:111:05")
    finally:
        engine.dispose()


def _seed_full_ledger_fixture(pg_dsn: str) -> tuple[float, float]:
    gw = RuntimeDatabaseGateway.from_dsn(pg_dsn, pool_size=2, max_overflow=0, ensure_ready=True)
    gw.close()
    hub_pid, col1_pid, col2_pid = 99999, 88888, 77777
    hub_c, col1_c, col2_c = "03:111:05", "03:112:04", "03:113:06"
    t_end = T0 + 2.0 * HOUR

    # Catalog base hourly mine rates (r1=0, speedup=1, temp=0, b1=10, b2=0 off, b3=8, b4=6).
    hub_bld = {"b1": 10, "b2": 0, "b3": 8, "b4": 6, "b8": 12}
    col_bld = {"b1": 10, "b2": 0, "b3": 8, "b4": 6, "b8": 2}
    hub_rate_h = {
        "pig_iron": round(mine_production_per_hour(1, 10, temperature=0, mining_tech_level=0)),
        "metal": 0,
        "kryptonite": round(mine_production_per_hour(3, 8, temperature=0, mining_tech_level=0)),
        "spice": round(mine_production_per_hour(4, 6, temperature=0, mining_tech_level=0)),
    }

    hub_start = {"pig_iron": 2_000_000, "metal": 12_000_000, "kryptonite": 10_000_000, "spice": 8_000_000}
    col1_start = {"pig_iron": 500_000, "metal": 800_000, "kryptonite": 650_000, "spice": 200_000}
    col2_start = {"pig_iron": 900_000, "metal": 200_000, "kryptonite": 200_000, "spice": 100_000}

    # Window flow summary for Hub:
    # - Builds (200k K) at T0+10m, Research (400k K) at T0+20m
    # - 2x s16 unit cost {M: 3M, K: 2M, S: 500k} -> {M: 6M, K: 4M, S: 1M} at T0+30m
    # - 10x s3 unit cost {M: 25k, K: 25k} -> {M: 250k, K: 250k} at T0+40m
    # - Convoy leaves col1 at T0+15m (RT=600s -> lands Hub T0+20m): {M: 200k, K: 150k, S: 50k} (1x s2 + 10x s11, cap 550k)
    # - hub_lender Hub -> col2 at T0+70m (RT=600s -> lands col2 T0+75m): {K: 500k}
    # - loan returned col2 -> Hub at T0+72m (RT=600s -> lands Hub T0+77m): {P: 400k}
    # - IDT spin on Hub at T0+80m: win {K: 500k}
    # - 2 waves -> same blank-tc target [03:15:09] (ow~1800s):
    #     wave 1 ATK at T0-2400 -> imp T0-600 -> ret T0+1200 (loot {M: 1M, K: 1M})
    #     wave 2 ATK at T0-900  -> imp T0+900 -> ret T0+2700 (loot {M: 500k, K: 500k})
    # - ESCAPE_FLIGHT standing save cargo [M: 1M, K: 500k, S: 2M] + fuel 1500 at T0+90m, recalled at T0+100m -> lands T0+110m (< T0+2h).
    hub_net_non_mine_2h = {
        "pig_iron": 400_000,
        "metal": 200_000 + 1_500_000 - 6_250_000,
        "kryptonite": 150_000 + 500_000 + 1_500_000 - (200_000 + 400_000 + 4_000_000 + 250_000 + 500_000),
        "spice": 50_000 - 1_000_000 - 1_500,
    }
    hub_end = {rk: hub_start[rk] + 2 * hub_rate_h[rk] + hub_net_non_mine_2h[rk] for rk in hub_start}

    # Colony 1 loses convoy {M:200k, K:150k, S:50k}, builds {P: 100k, K: 100k}; Colony 2 sends loan 400k Pig and receives 500k K.
    col1_end = {
        "pig_iron": col1_start["pig_iron"] + 2 * hub_rate_h["pig_iron"] - 100_000,
        "metal": col1_start["metal"] - 200_000,
        "kryptonite": col1_start["kryptonite"] + 2 * hub_rate_h["kryptonite"] - 150_000 - 100_000,
        "spice": col1_start["spice"] + 2 * hub_rate_h["spice"] - 50_000,
    }
    col2_end = {
        "pig_iron": col2_start["pig_iron"] + 2 * hub_rate_h["pig_iron"] - 400_000,
        "metal": col2_start["metal"],
        "kryptonite": col2_start["kryptonite"] + 2 * hub_rate_h["kryptonite"] + 500_000,
        "spice": col2_start["spice"] + 2 * hub_rate_h["spice"],
    }

    state_json = {
        "timestamp": t_end,
        "speedup_factor": 1.0,
        "researches": {"r1": 0},
        "specs": {"miner": 0},
        "planets": [
            {"planet_id": hub_pid, "coords": hub_c, "name": "CustomHub", "planet_type": "normal", "buildings": hub_bld},
            {
                "planet_id": col1_pid,
                "coords": col1_c,
                "name": "ColAlpha",
                "planet_type": "normal",
                "buildings": col_bld,
            },
            {"planet_id": col2_pid, "coords": col2_c, "name": "ColBeta", "planet_type": "normal", "buildings": col_bld},
        ],
    }

    def _snap(ts: float, pid: int, c: str, nm: str, st: dict[str, int], bld: dict[str, int]) -> PlanetSnapshot:
        return PlanetSnapshot(
            ts=ts,
            planet_id=pid,
            coords=c,
            name=nm,
            planet_type="normal",
            temperature=0,
            fields_used=50,
            fields_max=200,
            pig_iron=st["pig_iron"],
            metal=st["metal"],
            kryptonite=st["kryptonite"],
            spice=st["spice"],
            energy_produced=1000,
            energy_used=500,
            buildings_json=json.dumps(bld),
            ships_json="{}",
            defense_json="{}",
            economy_rates_json=json.dumps({"resource1": 100, "resource2": 0, "resource3": 100, "resource4": 100}),
            researches_json=json.dumps({"r1": 0}),
        )

    hub_mid = {rk: (hub_start[rk] + hub_end[rk]) // 2 for rk in hub_start}
    engine = create_db_engine(pg_dsn, pool_size=1, max_overflow=0)
    try:
        with Session(engine) as s:
            s.add(
                LatestStateHot(id=1, source_snapshot_id=1, ts=t_end, planet_count=3, state_json=json.dumps(state_json))
            )
            s.add_all(
                [
                    _snap(T0, hub_pid, hub_c, "CustomHub", hub_start, hub_bld),
                    _snap(T0 + HOUR, hub_pid, hub_c, "CustomHub", hub_mid, hub_bld),
                    _snap(t_end, hub_pid, hub_c, "CustomHub", hub_end, hub_bld),
                    _snap(T0, col1_pid, col1_c, "ColAlpha", col1_start, col_bld),
                    _snap(T0 + 840.0, col1_pid, col1_c, "ColAlpha", col1_start, col_bld),
                    _snap(t_end, col1_pid, col1_c, "ColAlpha", col1_end, col_bld),
                    _snap(T0, col2_pid, col2_c, "ColBeta", col2_start, col_bld),
                    _snap(t_end, col2_pid, col2_c, "ColBeta", col2_end, col_bld),
                ]
            )
            s.add_all(
                [
                    ActionHistory(
                        ts=T0 + 600,
                        source="cmd",
                        command="build",
                        kind="BUILD",
                        planet_id=hub_pid,
                        planet_coords=hub_c,
                        target_id=3,
                        target_name="Kryptonite mine",
                        target_level=28,
                        executed=1,
                        dry_run=0,
                        details_json=json.dumps({"cost": {"kryptonite": 200_000}}),
                    ),
                    ActionHistory(
                        ts=T0 + 1200,
                        source="cmd",
                        command="research",
                        kind="RESEARCH",
                        planet_id=hub_pid,
                        planet_coords=hub_c,
                        target_id=7,
                        target_name="Spy tech",
                        target_level=9,
                        executed=1,
                        dry_run=0,
                        details_json=json.dumps({"cost": {"kryptonite": 400_000}}),
                    ),
                    ActionHistory(
                        ts=T0 + 1800,
                        source="cmd",
                        command="build_ship",
                        kind="BUILD_SHIP",
                        planet_id=hub_pid,
                        planet_coords=hub_c,
                        target_id=16,
                        target_name="Imperial starbase",
                        target_level=2,
                        executed=1,
                        dry_run=0,
                        message="Ordered 2x Imperial starbase on [03:111:05].",
                        details_json=json.dumps(
                            {"cost": {"metal": 3_000_000, "kryptonite": 2_000_000, "spice": 500_000}}
                        ),
                    ),
                    ActionHistory(
                        ts=T0 + 2400,
                        source="cmd",
                        command="build_ship",
                        kind="BUILD_SHIP",
                        planet_id=hub_pid,
                        planet_coords=hub_c,
                        target_id=3,
                        target_name="Transmitter",
                        target_level=10,
                        executed=1,
                        dry_run=0,
                        message="Ordered 10x Transmitter on [03:111:05].",
                        details_json=json.dumps({"cost": {"metal": 25_000, "kryptonite": 25_000}}),
                    ),
                    ActionHistory(
                        ts=T0 + 900,
                        source="cmd",
                        command="transport",
                        kind="TRANSPORT",
                        planet_id=col1_pid,
                        planet_coords=col1_c,
                        target_id=hub_pid,
                        target_name="CustomHub",
                        executed=1,
                        dry_run=0,
                        message="Transport -> [03:111:05] ok",
                        reason="Hub convoy: 400.0k (200.0k Metal, 150.0k Kryptonite, 50.0k Spice) from [03:112:04], keeps 1.0M for Metal mine 20 [10x s2, 10x s11]",
                        details_json=json.dumps(
                            {
                                "cost": {"metal": 200_000, "kryptonite": 150_000, "spice": 50_000},
                                "ships": {"s2": 10, "s11": 10},
                                "flight_seconds_round_trip": 600.0,
                                "plan": {
                                    "tag": "hub_convoy",
                                    "reason": "Hub convoy: 400.0k (200.0k Metal, 150.0k Kryptonite, 50.0k Spice) from [03:112:04], keeps 1.0M for Metal mine 20 [10x s2, 10x s11]",
                                },
                            }
                        ),
                    ),
                    ActionHistory(
                        ts=T0 + 4200,
                        source="cmd",
                        command="transport",
                        kind="TRANSPORT",
                        planet_id=hub_pid,
                        planet_coords=hub_c,
                        target_id=col2_pid,
                        target_name="ColBeta",
                        executed=1,
                        dry_run=0,
                        message="Transport -> [03:113:06] ok",
                        details_json=json.dumps(
                            {
                                "cost": {"kryptonite": 500_000},
                                "flight_seconds_round_trip": 600.0,
                                "plan": {"tag": "hub_lender"},
                            }
                        ),
                    ),
                    ActionHistory(
                        ts=T0 + 4320,
                        source="cmd",
                        command="transport",
                        kind="TRANSPORT",
                        planet_id=col2_pid,
                        planet_coords=col2_c,
                        target_id=hub_pid,
                        target_name="CustomHub",
                        executed=1,
                        dry_run=0,
                        message="Transport -> [03:111:05] ok",
                        details_json=json.dumps(
                            {"cost": {"pig_iron": 400_000}, "flight_seconds_round_trip": 600.0, "plan": {"tag": "loan"}}
                        ),
                    ),
                    ActionHistory(
                        ts=T0 + 4800,
                        source="cmd",
                        command="activate_transmitter",
                        kind="ACTIVATE_TRANSMITTER",
                        planet_id=hub_pid,
                        planet_coords=hub_c,
                        executed=1,
                        dry_run=0,
                        message="Activated free spin — Won: you obtain: 500,000 Kryptonite.",
                        details_json="{}",
                    ),
                    ActionHistory(
                        ts=T0 + 1000,
                        source="cmd",
                        command="build",
                        kind="BUILD",
                        planet_id=col1_pid,
                        planet_coords=col1_c,
                        target_id=1,
                        target_name="Pig iron mine",
                        target_level=11,
                        executed=1,
                        dry_run=0,
                        details_json=json.dumps({"cost": {"pig_iron": 100_000, "kryptonite": 100_000}}),
                    ),
                    ActionHistory(
                        ts=T0 - 2400,
                        source="cmd",
                        command="attack",
                        kind="ATTACK",
                        planet_id=hub_pid,
                        planet_coords=hub_c,
                        target_name="Spacia [03:15:09]",
                        executed=1,
                        dry_run=0,
                        details_json=json.dumps({"flight_seconds_round_trip": 4000.0}),
                    ),
                    ActionHistory(
                        ts=T0 - 900,
                        source="cmd",
                        command="attack",
                        kind="ATTACK",
                        planet_id=hub_pid,
                        planet_coords=hub_c,
                        target_name="Spacia [03:15:09]",
                        executed=1,
                        dry_run=0,
                        details_json=json.dumps({"flight_seconds_round_trip": 4000.0}),
                    ),
                    ActionHistory(
                        ts=T0 + 5400,
                        source="cmd",
                        command="escape",
                        kind="ESCAPE_FLIGHT",
                        planet_id=hub_pid,
                        planet_coords=hub_c,
                        target_name="Save -> [03:112:04]",
                        executed=1,
                        dry_run=0,
                        reason="Standing save -> [03:112:04] at 30% (~4h 0m RT, surplus cargo)",
                        details_json=json.dumps(
                            {
                                "target_coords": col1_c,
                                "flight_seconds_round_trip": 14_400.0,
                                "escape_cargo": {
                                    "mode": "surplus",
                                    "cargo": {"metal": 1_000_000, "kryptonite": 500_000, "spice": 2_000_000},
                                    "fuel": 1500,
                                },
                            }
                        ),
                    ),
                ]
            )
            s.add_all(
                [
                    BattleReport(
                        ts=T0 - 500,
                        msg_uid="b1",
                        msg_date_text="2026-11-25 20:50:00",
                        target_coords="",
                        outcome="win",
                        metal=1_000_000,
                        kryptonite=1_000_000,
                        raw_text="Combat report [03:15:09]",
                    ),
                    BattleReport(
                        ts=T0 + 1000,
                        msg_uid="b2",
                        msg_date_text="2026-11-25 21:15:00",
                        target_coords="",
                        outcome="win",
                        metal=500_000,
                        kryptonite=500_000,
                        raw_text="Combat report [03:15:09]",
                    ),
                    RuntimeEvent(
                        ts=T0 + 6000,
                        kind="escape_recalled",
                        source="escape_recall",
                        details_json=json.dumps({"planet_id": hub_pid, "origin_coords": hub_c, "dest_coords": col1_c}),
                    ),
                ]
            )
            s.commit()
    finally:
        engine.dispose()
    return T0, t_end


def test_hub_ledger_full_pg_report_cli_and_conservation(pg_dsn: str, capsys: pytest.CaptureFixture[str]) -> None:
    """Seeded PG-16 ledger must close <1% unexplained and match all 5 sections + CLI JSON/text."""
    t_lo, t_hi = _seed_full_ledger_fixture(pg_dsn)
    since_iso = dt.datetime.fromtimestamp(t_lo, tz=dt.timezone.utc).isoformat()
    until_iso = dt.datetime.fromtimestamp(t_hi, tz=dt.timezone.utc).isoformat()

    assert main(["--dsn", pg_dsn, "--since", since_iso, "--until", until_iso, "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["hub_planet_id"] == 99999
    assert payload["hub_coords"] == "03:111:05"

    hub_tot = payload["hub"]["totals"]
    assert hub_tot["out_flow"]["starbases"] == {
        "pig_iron": 0,
        "metal": 6_000_000,
        "kryptonite": 4_000_000,
        "spice": 1_000_000,
    }
    assert hub_tot["out_flow"]["starbases_ordered"] == 2
    assert hub_tot["out_flow"]["transmitters"] == {"pig_iron": 0, "metal": 250_000, "kryptonite": 250_000, "spice": 0}
    assert hub_tot["in_flow"]["raid_loot"]["metal"] == 1_500_000
    assert hub_tot["in_flow"]["transmitter_wins"]["kryptonite"] == 500_000
    assert hub_tot["in_flow"]["loans_returned"]["pig_iron"] == 400_000
    assert hub_tot["out_flow"]["standing_save_cargo"]["spice"] == 2_000_000
    assert hub_tot["in_flow"]["save_cargo_in"]["spice"] == 2_000_000
    assert hub_tot["out_flow"]["fuel"]["spice"] >= 1_500
    for rk in _zero():
        assert abs(float(hub_tot["unexplained_pct"][rk])) < 1.0

    # Colonies residual production & convoy lane check (residual closes exact mines_est + estimated dispatch fuel)
    col_tot = payload["colonies"]["totals"]
    assert col_tot["sent_to_hub"]["kryptonite"] == 150_000
    assert col_tot["received_from_hub"]["kryptonite"] == 500_000
    for rk in ("pig_iron", "metal", "kryptonite"):
        assert col_tot["residual_production"][rk] == col_tot["mines_est"][rk]
    assert col_tot["residual_production"]["spice"] - col_tot["fuel"]["spice"] == col_tot["mines_est"]["spice"]

    conv = payload["convoy_lane"]
    expected_cap = fleet_cargo_capacity({"s2": 10, "s11": 10}, miner_spec_level=0)
    assert conv["convoy_count"] == 1
    assert conv["hull_totals"] == {"s2": 10, "s11": 10}
    assert conv["total_cargo_capacity"] == expected_cap
    assert conv["overall_fill_pct"] == pytest.approx(400_000 / expected_cap * 100.0, abs=0.05)
    assert conv["total_left_above_reserve"] == 250_000
    assert conv["post_convoy_left_totals"] == {
        "pig_iron": 500_000,
        "metal": 600_000,
        "kryptonite": 500_000,
        "spice": 150_000,
    }

    # Shares sum to ~100% across categories
    shares = payload["spend_shares"]
    assert sum(shares["shares_pct"]["kryptonite"].values()) == pytest.approx(100.0, abs=0.1)
    assert shares["builds_split"]["hub"]["kryptonite"] == 200_000
    assert shares["builds_split"]["colonies"]["kryptonite"] == 100_000

    # Text report runs cleanly too
    assert main(["--dsn", pg_dsn, "--since", since_iso, "--until", until_iso]) == 0
    txt = capsys.readouterr().out
    assert "1. HUB RESOURCE LEDGER" in txt
    assert "2. COLONIES" in txt
    assert "3. HUB IN STARBASE UNITS PER HOUR" in txt
    assert "4. EMPIRE SPEND SHARES" in txt
    assert "5. CONVOY LANE" in txt

    # Direct query entrypoint smoke check
    engine = create_db_engine(pg_dsn, pool_size=1, max_overflow=0)
    try:
        with Session(engine) as s:
            direct = query_hub_ledger(s, since_ts=t_lo, until_ts=t_hi)
            assert direct["hub_planet_id"] == 99999
            series = query_hub_ship_inflow_hourly(s, since_ts=t_lo, until_ts=t_hi, hub_planet_id=99999)
            assert len(series.hours) == 2
            # Empty report formats safely
            assert "no hub planet" in format_report(
                {"hub_planet_id": None, "hub": {}, "colonies": {}, "convoy_lane": {}}
            )
    finally:
        engine.dispose()


def test_bad_arguments_exit_with_usage_code() -> None:
    """Invalid flags return EXIT_USAGE (2)."""
    assert main(["--hours", "0"]) == 2
    assert main(["--hours", "-5"]) == 2
    assert main(["--since", "not-a-date"]) == 2
    assert main(["--since", "2026-11-26T12:00:00Z", "--until", "2026-11-26T10:00:00Z"]) == 2


def test_convoy_lane_no_hull_double_count_and_post_convoy_reserve(pg_dsn: str) -> None:
    """Duplicate [20x s11] in reason + plan.reason must not double hulls, and -2.4s post snapshots must not double-subtract cargo."""
    gw = RuntimeDatabaseGateway.from_dsn(pg_dsn, pool_size=2, max_overflow=0, ensure_ready=True)
    gw.close()
    hub_pid, col_pid = 90001, 90002
    hub_c, col_c = "03:200:05", "03:201:07"
    t_end = T0 + HOUR
    tx_ts = T0 + 1800.0

    bld = {"b1": 10, "b2": 0, "b3": 8, "b4": 6, "b8": 10}
    state_json = {
        "timestamp": t_end,
        "speedup_factor": 1.0,
        "researches": {"r1": 0},
        "specs": {"miner": 0},
        "planets": [
            {"planet_id": hub_pid, "coords": hub_c, "name": "Hub", "planet_type": "normal", "buildings": bld},
            {"planet_id": col_pid, "coords": col_c, "name": "Col", "planet_type": "normal", "buildings": bld},
        ],
    }

    def _mk_snap(ts: float, pid: int, c: str, st: dict[str, int]) -> PlanetSnapshot:
        return PlanetSnapshot(
            ts=ts,
            planet_id=pid,
            coords=c,
            name="P",
            planet_type="normal",
            temperature=0,
            fields_used=50,
            fields_max=200,
            pig_iron=st["pig_iron"],
            metal=st["metal"],
            kryptonite=st["kryptonite"],
            spice=st["spice"],
            energy_produced=1000,
            energy_used=500,
            buildings_json=json.dumps(bld),
            ships_json="{}",
            defense_json="{}",
            economy_rates_json=json.dumps({"resource1": 0, "resource2": 0, "resource3": 0, "resource4": 0}),
            researches_json=json.dumps({"r1": 0}),
        )

    pre_dispatch = {"pig_iron": 5_000_000, "metal": 886_500, "kryptonite": 2_600_000, "spice": 800_000}
    post_dispatch = {"pig_iron": 5_000_000, "metal": 400_000, "kryptonite": 2_600_000, "spice": 800_000}
    hub_st = {"pig_iron": 1_000_000, "metal": 1_000_000, "kryptonite": 1_000_000, "spice": 1_000_000}
    reason_txt = f"Hub convoy: 486.5k (486.5k Metal) from [{col_c}], keeps 2.5M for Fusion plant 28 [20x s11]"

    engine = create_db_engine(pg_dsn, pool_size=1, max_overflow=0)
    try:
        with Session(engine) as s:
            s.add(
                LatestStateHot(id=1, source_snapshot_id=1, ts=t_end, planet_count=2, state_json=json.dumps(state_json))
            )
            s.add_all(
                [
                    _mk_snap(T0, hub_pid, hub_c, hub_st),
                    _mk_snap(t_end, hub_pid, hub_c, hub_st),
                    _mk_snap(tx_ts - 90.0, col_pid, col_c, pre_dispatch),
                    # Executor refreshes colony snapshot ~2.4s before ActionHistory row commits:
                    _mk_snap(tx_ts - 2.4, col_pid, col_c, post_dispatch),
                    _mk_snap(tx_ts + 45.0, col_pid, col_c, post_dispatch),
                ]
            )
            s.add(
                ActionHistory(
                    ts=tx_ts,
                    source="cmd",
                    command="transport",
                    kind="TRANSPORT",
                    planet_id=col_pid,
                    planet_coords=col_c,
                    target_id=hub_pid,
                    target_name="Hub",
                    executed=1,
                    dry_run=0,
                    message=f"Transport -> [{hub_c}] ok",
                    reason=reason_txt,
                    details_json=json.dumps(
                        {
                            "cost": {"metal": 486_500},
                            "flight_seconds_round_trip": 600.0,
                            "plan": {"tag": "hub_convoy", "reason": reason_txt},
                        }
                    ),
                )
            )
            s.commit()
        with Session(engine) as s:
            report = query_hub_ledger(s, since_ts=T0, until_ts=t_end)
    finally:
        engine.dispose()

    conv = report["convoy_lane"]
    assert conv["convoy_count"] == 1
    assert conv["hull_totals"] == {"s11": 20}
    assert conv["total_cargo_capacity"] == 500_000
    assert conv["total_cargo_loaded"] == 486_500
    assert conv["overall_fill_pct"] == pytest.approx(97.3, abs=0.01)
    assert conv["post_convoy_left_totals"] == post_dispatch
    assert conv["total_left_above_reserve"] == (400_000 + 2_600_000 + 800_000) - 2_500_000

    fp_unit = resolve_unit("buildings", "Fusion plant")
    assert isinstance(fp_unit, dict)
    fp_key = next(k for k, v in BUILDING_BY_ID.items() if v.get("slug") == fp_unit.get("slug"))
    step = building_cost(fp_key, 28)
    expected_step_ex = {
        "pig_iron": max(0, post_dispatch["pig_iron"] - int(step.get("pig_iron", 0))),
        "metal": max(0, post_dispatch["metal"] - int(step.get("metal", 0))),
        "kryptonite": max(0, post_dispatch["kryptonite"] - int(step.get("kryptonite", 0))),
        "spice": max(0, post_dispatch["spice"] - int(step.get("spice", 0))),
    }
    assert conv["left_above_step_totals"] == expected_step_ex
    assert conv["left_above_step_mk"] == expected_step_ex["metal"] + expected_step_ex["kryptonite"]


def _seed_hub_escape_fixture(
    pg_dsn: str,
    *,
    t0: float,
    t_end: float,
    snap_points: Sequence[tuple[float, dict[str, int]]],
    actions: Sequence[ActionHistory],
    events: Sequence[RuntimeEvent] = (),
) -> None:
    hub_pid, hub_c, dest_c = 12476, "02:380:12", "02:380:08"
    bld = {"b1": 1, "b2": 1, "b5": 1, "b8": 12}
    state_json = {
        "universe_id": 31,
        "user_id": 1,
        "nickname": "cmdr",
        "timestamp": t_end,
        "speedup_factor": 20.0,
        "researches": {"r1": 0},
        "specs": {"miner": 0},
        "planets": [
            {"planet_id": hub_pid, "coords": hub_c, "name": "Hub", "planet_type": "normal", "buildings": bld},
            {"planet_id": 12478, "coords": dest_c, "name": "Moon", "planet_type": "normal", "buildings": bld},
        ],
    }
    engine = create_db_engine(pg_dsn, pool_size=1, max_overflow=0)
    try:
        with Session(engine) as s:
            s.add(
                LatestStateHot(id=1, source_snapshot_id=1, ts=t_end, planet_count=2, state_json=json.dumps(state_json))
            )
            for ts_p, res_p in snap_points:
                s.add(
                    PlanetSnapshot(
                        ts=ts_p,
                        planet_id=hub_pid,
                        coords=hub_c,
                        name="Hub",
                        planet_type="normal",
                        temperature=0,
                        fields_used=50,
                        fields_max=200,
                        pig_iron=res_p["pig_iron"],
                        metal=res_p["metal"],
                        kryptonite=res_p["kryptonite"],
                        spice=res_p["spice"],
                        energy_produced=1000,
                        energy_used=500,
                        buildings_json=json.dumps(bld),
                        ships_json="{}",
                        defense_json="{}",
                        economy_rates_json=json.dumps({"resource1": 0, "resource2": 0, "resource3": 0, "resource4": 0}),
                        researches_json=json.dumps({"r1": 0}),
                    )
                )
            s.add_all(list(actions))
            s.add_all(list(events))
            s.commit()
    finally:
        engine.dispose()


def test_hub_ledger_reads_live_standing_save_surplus_row(pg_dsn: str, capsys: pytest.CaptureFixture[str]) -> None:
    """Seed an exact live standing-save row (`mode: surplus` under `inspection.escape_cargo`, row 12009 shape)."""
    t0 = 1_795_744_800.0
    launch_ts = t0 + 2483.841
    t_end = t0 + 21_600.0
    hub_c, dest_c = "02:380:12", "02:380:08"
    live_details = {
        "plan": {
            "seq": None,
            "tag": "other",
            "kind": "ESCAPE_FLIGHT",
            "age_s": 48.8,
            "ready": True,
            "reason": (
                "Standing starbase save: 72x Imperial starbase -> [02:380:08] at 100% "
                "(~3h 24m RT, hub surplus above reserve) [Standing save] [Ships: 72x s16] "
                "[Speed: 100%] [RT: 12247s] [Reserve: M=30094000 K=20060000 S=5506800]"
            ),
            "priority": "P1",
        },
        "adaptive": True,
        "inspection": {
            "ships": {"s16": 72},
            "speed_pct": 100,
            "dest_coords": dest_c,
            "escape_cargo": {
                "fuel": 12_240,
                "mode": "surplus",
                "cargo": {"metal": 0, "spice": 60_469_812, "pig_iron": 0, "kryptonite": 0},
                "reserve": {"metal": 30_094_000, "spice": 5_506_800, "pig_iron": 0, "kryptonite": 20_060_000},
                "capacity": 252_000_000,
                "stock_before": {"metal": 9_076_851, "spice": 65_988_852, "pig_iron": 325_474, "kryptonite": 2_422_158},
            },
            "origin_coords": hub_c,
        },
        "plan_run_id": 81,
    }
    base_res = {"pig_iron": 325_474, "metal": 9_076_851, "kryptonite": 2_422_158}
    _seed_hub_escape_fixture(
        pg_dsn,
        t0=t0,
        t_end=t_end,
        snap_points=[
            (t0, {**base_res, "spice": 65_988_852}),
            (launch_ts + 120.0, {**base_res, "spice": 5_506_800}),
            (t_end, {**base_res, "spice": 65_976_612}),
        ],
        actions=[
            ActionHistory(
                ts=launch_ts,
                source="cmd",
                command="escape",
                kind="ESCAPE_FLIGHT",
                planet_id=12476,
                planet_coords=hub_c,
                target_name=f"Save -> {dest_c}",
                executed=1,
                dry_run=0,
                reason=str(live_details["plan"]["reason"]),  # type: ignore[index]
                details_json=json.dumps(live_details),
            ),
            # Unrelated colony recall (`planet_id=12478`, row 11481 shape) MUST NOT clip the hub save flight:
            ActionHistory(
                ts=launch_ts + 80.0,
                source="cmd",
                command="recall_fleet",
                kind="RECALL_FLEET",
                planet_id=12478,
                planet_coords=dest_c,
                target_name=f"Recall Escape flight -> {hub_c}",
                executed=1,
                dry_run=0,
                reason=f"Auto-recall P0 escape [Origin: {dest_c}] [Dest: {hub_c}]",
                details_json=json.dumps({"inspection": {"origin_coords": dest_c, "dest_coords": hub_c}}),
            ),
        ],
        events=[
            RuntimeEvent(
                ts=launch_ts + 80.0,
                kind="escape_recalled",
                source="escape_recall",
                details_json=json.dumps({"planet_id": 12478, "origin_coords": dest_c, "dest_coords": hub_c}),
            )
        ],
    )
    since_iso = dt.datetime.fromtimestamp(t0, tz=dt.timezone.utc).isoformat()
    until_iso = dt.datetime.fromtimestamp(t_end, tz=dt.timezone.utc).isoformat()
    assert main(["--dsn", pg_dsn, "--since", since_iso, "--until", until_iso, "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    hub_tot = payload["hub"]["totals"]
    assert hub_tot["out_flow"]["standing_save_cargo"]["spice"] == 60_469_812
    assert hub_tot["in_flow"]["save_cargo_in"]["spice"] == 60_469_812
    # Still airborne at launch + 1800s (colony recall at +80s did NOT clip RT=12247s):
    eng = create_db_engine(pg_dsn, pool_size=1, max_overflow=0)
    try:
        with Session(eng) as s:
            mid_hub = query_hub_ledger(s, since_ts=t0, until_ts=launch_ts + 1800.0)["hub"]["totals"]
            assert mid_hub["in_flight_save_cargo_end"]["spice"] == 60_469_812
            assert mid_hub["in_flow"]["save_cargo_in"]["spice"] == 0
    finally:
        eng.dispose()
    assert hub_tot["out_flow"]["standing_save_cargo"]["spice"] == 60_469_812
    assert hub_tot["in_flow"]["save_cargo_in"]["spice"] == 60_469_812
    assert hub_tot["out_flow"]["fuel"]["spice"] == 12_240
    assert hub_tot["unexplained"]["spice"] == 0

    assert main(["--dsn", pg_dsn, "--since", since_iso, "--until", until_iso]) == 0
    txt_out = capsys.readouterr().out
    assert "IN: save cargo returned" in txt_out and "OUT: standing-save cargo" in txt_out and "60.47M" in txt_out


def test_hub_ledger_reads_live_p0_escape_full_and_recalled_landing_timing(pg_dsn: str) -> None:
    """P0 escape (`mode: full` under `inspection.escape_cargo`) returns only when recalled fleet lands (`2*rec - lts`)."""
    t0 = 1_795_755_000.0
    launch_ts = t0 + 466.623  # ~04:57:46Z (row 12133 shape)
    recall_ts = launch_ts + 473.629  # ~05:05:40Z (row 12139 / event 196)
    land_ts = 2.0 * recall_ts - launch_ts  # +947.258s after launch (~05:13:34Z)
    hub_c, dest_c = "02:380:12", "02:379:05"
    p0_cargo = {"pig_iron": 3_792_603, "metal": 12_384_029, "kryptonite": 7_146_945, "spice": 7_943_761}
    p0_details = {
        "plan": {
            "seq": None,
            "tag": "other",
            "cost": p0_cargo,
            "kind": "ESCAPE_FLIGHT",
            "age_s": 59.2,
            "ready": True,
            "reason": "Packed PigIron=3,792,946, Metal=12,384,029, Krypt=7,146,945, Spice=7,943,761 into 401 ships",
            "priority": "P0",
        },
        "adaptive": True,
        "inspection": {
            "ships": {"s1": 6, "s3": 329, "s10": 10, "s11": 33, "s14": 2},
            "dest_coords": dest_c,
            "escape_cargo": {
                "fuel": 1_358,
                "mode": "full",
                "cargo": p0_cargo,
                "capacity": 83_126_580,
                "stock_before": {**p0_cargo, "spice": p0_cargo["spice"] + 1_358},
            },
            "origin_coords": hub_c,
        },
        "plan_run_id": 82,
    }
    recall_details = {
        "inspection": {
            "flight_id": "119398686",
            "dest_coords": dest_c,
            "origin_coords": hub_c,
            "remaining_outbound_s": 4184.0,
        }
    }
    empty_res = {"pig_iron": 0, "metal": 0, "kryptonite": 0, "spice": 0}
    start_res = {**p0_cargo, "spice": p0_cargo["spice"] + 1_358}
    _seed_hub_escape_fixture(
        pg_dsn,
        t0=t0,
        t_end=land_ts + 300.0,
        snap_points=[(t0, start_res), (recall_ts + 30.0, empty_res), (land_ts + 120.0, p0_cargo)],
        actions=[
            ActionHistory(
                ts=launch_ts,
                source="cmd",
                command="escape",
                kind="ESCAPE_FLIGHT",
                planet_id=12476,
                planet_coords=hub_c,
                target_name=f"Save -> {dest_c}",
                executed=1,
                dry_run=0,
                reason=str(p0_details["plan"]["reason"]),  # type: ignore[index]
                details_json=json.dumps(p0_details),
            ),
            ActionHistory(
                ts=recall_ts,
                source="cmd",
                command="recall_fleet",
                kind="RECALL_FLEET",
                planet_id=12476,
                planet_coords=hub_c,
                target_name=f"Recall Escape flight -> {dest_c}",
                executed=1,
                dry_run=0,
                reason=f"Auto-recall P0 escape [Origin: {hub_c}] [Dest: {dest_c}]",
                details_json=json.dumps(recall_details),
            ),
        ],
        events=[
            RuntimeEvent(
                ts=recall_ts - 0.008,
                kind="escape_recalled",
                source="escape_recall",
                details_json=json.dumps({"planet_id": 12476, "origin_coords": hub_c, "dest_coords": dest_c}),
            )
        ],
    )
    eng = create_db_engine(pg_dsn, pool_size=1, max_overflow=0)
    try:
        with Session(eng) as s:
            # 1) After recall_ts but BEFORE mirrored return landing (recall_ts + 60s): still OUT, NOT returned yet
            mid_rep = query_hub_ledger(s, since_ts=t0, until_ts=recall_ts + 60.0)
            mid_tot = mid_rep["hub"]["totals"]
            assert mid_tot["out_flow"]["standing_save_cargo"] == p0_cargo
            assert mid_tot["in_flow"]["save_cargo_in"] == empty_res
            assert mid_tot["in_flight_save_cargo_end"] == p0_cargo
            assert mid_tot["out_flow"]["fuel"]["spice"] == 1_358

            # 2) After mirrored landing (land_ts + 120s): returned cleanly, 0 unexplained across all 4 resources
            end_rep = query_hub_ledger(s, since_ts=t0, until_ts=land_ts + 120.0)
            end_tot = end_rep["hub"]["totals"]
            assert end_tot["in_flow"]["save_cargo_in"] == p0_cargo
            assert end_tot["in_flight_save_cargo_end"] == empty_res
            assert end_tot["unexplained"] == empty_res
    finally:
        eng.dispose()
