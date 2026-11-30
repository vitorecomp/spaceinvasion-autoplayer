"""Unit tests for finite-horizon event-class income capping across all payback inputs."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json
from zoneinfo import ZoneInfo

import pytest

from backend.core.config import StrategyConfig
from backend.core.event_income_horizon import (
    cap_income_streams_for_horizon,
    classify_loot_recycle_buckets,
    event_income_horizon_factor,
    extract_event_income_windows,
    parse_transmitter_prize_multiplier,
)
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.core.starbase_value_plan import compute_slow_hub_target_w123
from backend.db.models import ActionHistory, BattleReport, PlanetSnapshot, RecycleReport
from backend.db.queries import query_hub_event_inflows_hourly, query_raid_stats_detailed
from backend.db.store import DatabaseStore
from backend.planner.ai import compute_attack_telemetry, run_ai_planner
from backend.planner.heuristics import summarize_raid_cargo
from backend.planner.starbase_program import evaluate_starbase_capacity

_BERLIN = ZoneInfo("Europe/Berlin")


def _berlin_ts(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> float:
    return datetime(year, month, day, hour, minute, 0, tzinfo=_BERLIN).astimezone(timezone.utc).timestamp()


def _utc_ts(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> float:
    return datetime(year, month, day, hour, minute, 0, tzinfo=timezone.utc).timestamp()


@dataclass(frozen=True)
class _StubHubHour:
    bucket_end: float
    complete: bool
    effective_stock_end: dict[str, float]
    realized_net_for_ships_per_hour: dict[str, float]


def _rubblefields_calendar() -> dict[str, object]:
    return {
        "active_event": "rubblefields",
        "active_name": "Rubblefields",
        "active_start": "2026-11-27",
        "active_end": "2026-12-03",
        "entries": [
            {
                "slug": "spacia_raid",
                "name": "Spacia-Raid",
                "start_date": "2026-11-20",
                "end_date": "2026-11-26",
                "active": False,
                "boost": False,
            },
            {
                "slug": "rubblefields",
                "name": "Rubblefields",
                "start_date": "2026-11-27",
                "end_date": "2026-12-03",
                "active": True,
                "boost": False,
            },
        ],
    }


def test_extract_event_income_windows_rubblefields_spacia_transmitter_and_special() -> None:
    now = _utc_ts(2026, 11, 29, 2, 15)  # 2026-11-29 03:15 CET (Sunday)
    cal = {
        **_rubblefields_calendar(),
        "special_events": [
            {
                "key": "winter-2x-loot|2026-11-28|2026-11-30",
                "name": "Winter 2x Loot Event",
                "start_date": "2026-11-28",
                "end_date": "2026-11-30",
                "active": True,
                "boost": True,
            },
            {
                "key": "shop-sale|2026-11-28|2026-11-30",
                "name": "Shop Discount Sale",
                "start_date": "2026-11-28",
                "end_date": "2026-11-30",
                "active": True,
                "boost": False,
            },
        ],
    }
    tx_state = {
        "yield_multiplier": 3,
        "yield_multiplier_day": "2026-11-29",
        "streak_multiplier_history": [
            {"day": "2026-11-20", "multiplier": 3},
            {"day": "2026-11-21", "multiplier": 3},
            {"day": "2026-11-22", "multiplier": 3},
            {"day": "2026-11-27", "multiplier": 3},
            {"day": "2026-11-28", "multiplier": 3},
            {"day": "2026-11-29", "multiplier": 3},
        ],
    }
    wins = extract_event_income_windows(cal, transmitter_state=tx_state, now_ts=now, lookback_hours=168.0)
    by_slug = {(w.slug, w.remaining_hours(now) > 0.0): w for w in wins}

    rub = by_slug[("rubblefields", True)]
    assert rub.income_class == "recycle"
    assert rub.remaining_hours(now) == pytest.approx(116.75, abs=1e-3)
    assert rub.event_share == pytest.approx(1.0)

    spacia = by_slug[("spacia_raid", False)]
    assert spacia.income_class == "raid"
    assert spacia.remaining_hours(now) == 0.0

    tx_active = by_slug[("transmitter_multiplier", True)]
    assert tx_active.income_class == "transmitter"
    assert tx_active.multiplier == 3.0
    assert tx_active.event_share == pytest.approx(2.0 / 3.0)
    assert tx_active.remaining_hours(now) == pytest.approx(20.75, abs=1e-3)

    special = by_slug[("special:winter-2x-loot|2026-11-28|2026-11-30", True)]
    assert special.income_class == "raid"
    assert special.multiplier == 2.0
    assert special.event_share == pytest.approx(0.5)
    assert not any("shop-sale" in w.slug for w in wins)

    # On Friday of an x3 weekend, end_ts still caps cleanly at Sunday 23:59:59 CET.
    fri_noon = _berlin_ts(2026, 11, 27, 12, 0)
    fri_wins = extract_event_income_windows(
        {},
        transmitter_state={"yield_multiplier": 3, "yield_multiplier_day": "2026-11-27"},
        now_ts=fri_noon,
    )
    assert len(fri_wins) == 1
    assert fri_wins[0].remaining_hours(fri_noon) == pytest.approx(60.0, abs=1e-3)

    assert extract_event_income_windows({}, transmitter_state={}, now_ts=now) == ()
    assert parse_transmitter_prize_multiplier("Won: you obtain: 1004220 Kryptonite (x3).") == 3
    assert parse_transmitter_prize_multiplier("Won: you obtain: 1407140 Kryptonite.") == 1


def test_event_income_horizon_factor_and_partial_post_event_buckets() -> None:
    assert event_income_horizon_factor(
        remaining_hours=116.75, horizon_hours=2160.0, build_delay_hours=6.0
    ) == pytest.approx(110.75 / 2154.0, rel=1e-6)
    assert event_income_horizon_factor(remaining_hours=0.0, horizon_hours=2160.0) == 0.0
    assert event_income_horizon_factor(remaining_hours=100.0, horizon_hours=2160.0, clock_hours=120.0) == 0.0
    assert event_income_horizon_factor(remaining_hours=10.0, horizon_hours=0.0) == 1.0
    assert event_income_horizon_factor(remaining_hours=500.0, horizon_hours=336.0) == 1.0

    # 4 Dec 12:00 UTC: Rubblefields ended 13h ago (3 Dec 23:00 UTC).
    # First 11 buckets inside event had 7.45M/h recycle; last 13 buckets outside have 200k/h normal recycle + 2.6M/h raids.
    now_dec4 = _utc_ts(2026, 12, 4, 12, 0)
    wins = extract_event_income_windows(_rubblefields_calendar(), now_ts=now_dec4, lookback_hours=48.0)
    start_b = int(now_dec4 // 3600) * 3600 - 23 * 3600
    ev_end = _berlin_ts(2026, 12, 4, 0, 0)  # 2026-12-03 23:00 UTC
    buckets = []
    for i in range(24):
        hb = start_b + i * 3600
        in_ev = (hb + 1800) < ev_end
        buckets.append(
            {
                "hour_bucket": hb,
                "stolen_pig_iron": 0.0,
                "stolen_metal": 2_600_000.0,
                "stolen_kryptonite": 0.0,
                "stolen_spice": 0.0,
                "recycled_pig_iron": 0.0,
                "recycled_metal": 7_450_000.0 if in_ev else 200_000.0,
                "recycled_kryptonite": 0.0,
                "recycled_spice": 0.0,
            }
        )
    classified = classify_loot_recycle_buckets(buckets, wins, now_ts=now_dec4, window_hours=24.0)
    base = classified["baseline_hourly_loot"]
    streams = classified["event_streams"]
    assert isinstance(base, dict) and isinstance(streams, list)
    assert len(streams) == 1
    assert streams[0]["remaining_hours"] == 0.0
    # Capped over 90d: dead Rubblefields buckets contribute 0.0; non-event raids + post-event normal recycle remain!
    capped = cap_income_streams_for_horizon(
        (base["pig_iron"], base["metal"], base["kryptonite"], base["spice"]), streams, horizon_hours=2160.0
    )
    assert capped[1] == pytest.approx(base["metal"], rel=1e-4)
    # 10 buckets [13:00..22:00 UTC] inside event, 14 buckets [23:00..12:00 UTC] after event ended at 23:00 UTC!
    assert base["metal"] == pytest.approx(2_600_000.0 + (14.0 / 24.0) * 200_000.0, rel=1e-3)


def _make_stage2_hub_state(
    *, now_ts: float, with_event_calendar: bool
) -> tuple[GameState, dict[str, object], dict[str, object]]:
    hub = PlanetState(
        planet_id=12476,
        name="Homeworld",
        coords="02:380:12",
        planet_type="normal",
        temperature=20,
        fields_used=200,
        fields_max=300,
        resources=Resources(pig_iron=80_000_000, metal=80_000_000, kryptonite=80_000_000, spice=40_000_000),
        storage=Resources(pig_iron=500_000_000, metal=500_000_000, kryptonite=500_000_000, spice=500_000_000),
        energy=EnergyBalance(produced=50_000, used=30_000),
        buildings={
            "b1": 34,
            "b2": 32,
            "b3": 36,
            "b4": 30,
            "b5": 24,
            "b7": 14,
            "b8": 15,
            "b9": 15,
            "b10": 14,
            "b11": 14,
            "b12": 14,
            "b13": 14,
            "b14": 14,
            "b17": 3,
        },
        ships={"s3": 300, "s11": 500},
    )
    col = PlanetState(
        planet_id=12477,
        name="Colony",
        coords="02:380:11",
        planet_type="normal",
        temperature=20,
        fields_used=180,
        fields_max=300,
        resources=Resources(pig_iron=20_000_000, metal=20_000_000, kryptonite=20_000_000, spice=10_000_000),
        storage=Resources(pig_iron=500_000_000, metal=500_000_000, kryptonite=500_000_000, spice=500_000_000),
        energy=EnergyBalance(produced=50_000, used=30_000),
        buildings={
            "b1": 34,
            "b2": 32,
            "b3": 36,
            "b4": 30,
            "b5": 24,
            "b7": 12,
            "b10": 12,
            "b11": 14,
            "b12": 14,
            "b13": 14,
            "b14": 14,
        },
        ships={"s3": 100},
    )
    sat_payload: dict[str, object] = {
        "window_hours": 48.0,
        "marginal_rph": 221_108.0,
        "marginal_basis": "measured_recycle_median",
        "marginal_hourly": {"pig_iron": 55_277.0, "metal": 55_277.0, "kryptonite": 55_277.0, "spice": 55_277.0},
        "attack_marginal_rph": 14_000.0,
        "attack_marginal_hourly": {"pig_iron": 1_400.0, "metal": 4_900.0, "kryptonite": 5_600.0, "spice": 2_100.0},
        "by_planet": {
            "12476": {
                "peak_hi_p01_48h": 15,
                "samples": 100,
                "sat_samples": 40,
                "last_limit": 15,
                "usable_limit": 14,
                "marginal_rph": 221_108.0,
            },
            "12477": {
                "peak_hi_p01_48h": 4,
                "samples": 100,
                "sat_samples": 0,
                "last_limit": 13,
                "usable_limit": 12,
                "marginal_rph": 100_000.0,
            },
        },
    }
    rs: dict[str, object] = {"slot_saturation": sat_payload}
    if with_event_calendar:
        rs["event_calendar"] = _rubblefields_calendar()
    state = GameState(
        timestamp=now_ts,
        universe_id=31,
        user_id=1,
        nickname="Test",
        speedup_factor=20.0,
        active_planet_id=12476,
        planets=(hub, col),
        researches={"r1": 13, "r2": 12},
        raid_stats=rs,
    )
    target_cfg: dict[str, object] = {
        "schema_version": 1,
        "generated_at": "2026-11-29T00:00:00Z",
        "inputs": {"universe_speedup_factor": 20.0},
        "planned_research_levels": {"r1": 13, "r2": 12},
        "planets": [
            {
                "planet_id": 12476,
                "coords": "02:380:12",
                "name": "Homeworld",
                "temperature_c": 20,
                "fields_max": 300,
                "target_levels": {
                    "b1": 34,
                    "b2": 32,
                    "b3": 37,
                    "b4": 30,
                    "b5": 25,
                    "b7": 14,
                    "b8": 15,
                    "b9": 15,
                    "b10": 15,
                    "b11": 14,
                    "b12": 14,
                    "b13": 14,
                    "b14": 14,
                    "b17": 3,
                },
            },
            {
                "planet_id": 12477,
                "coords": "02:380:11",
                "name": "Colony",
                "temperature_c": 20,
                "fields_max": 300,
                "target_levels": {
                    "b1": 34,
                    "b2": 32,
                    "b3": 37,
                    "b4": 30,
                    "b5": 25,
                    "b7": 12,
                    "b10": 12,
                    "b11": 14,
                    "b12": 14,
                    "b13": 14,
                    "b14": 14,
                },
            },
        ],
    }
    # Simulate 155-slot empire ratios: baseline raids = 2.63M/h (17.0k/slot) + Rubblefields = 7.45M/h (48.1k/slot).
    # Scale to our 2-planet 28-slot fixture so per-slot rate is identical (17.0k/slot base + 48.1k/slot rubble = 65.1k/slot)!
    scale = 28.0 / 155.0
    raid_hl = {
        "pig_iron": 248_284.0 * scale,
        "metal": 888_962.0 * scale,
        "kryptonite": 989_214.0 * scale,
        "spice": 507_641.0 * scale,
    }
    rec_hl = {rk: 1_862_500.0 * scale for rk in ("pig_iron", "metal", "kryptonite", "spice")}
    tot_hl = {rk: raid_hl[rk] + rec_hl[rk] for rk in raid_hl}
    telemetry = compute_attack_telemetry(
        [],
        None,
        state=state,
        realized_hourly_loot=tot_hl,
        realized_raid_hourly_loot=raid_hl,
        realized_recycle_hourly_loot=rec_hl,
        realized_missions_per_hour=10.0,
        now_ts=now_ts,
    )
    return state, target_cfg, telemetry


def test_ai_planner_stage2_90d_rejects_hub_b10_l15_under_rubblefields_but_accepts_permanent() -> None:
    now_nov29 = _utc_ts(2026, 11, 29, 2, 15)
    params = {
        "planner_valuation": "starbase",
        "payback_window_days": 90.0,
        "ai_slot_saturation_enabled": True,
        "ga_generations": 0,
        "pad_generic_colonies": False,
        "reward_weeks": 26,
        "weekly_discount": 0.99,
    }
    cfg = StrategyConfig(planner_valuation="starbase", payback_window_days=90.0, ai_slot_saturation_enabled=True)

    # 1) Uncapped permanent control (no event_calendar): 65.1k/h/slot buys Hub b10 L15 within 90d!
    st_perm, tgt_perm, tel_perm = _make_stage2_hub_state(now_ts=now_nov29, with_event_calendar=False)
    assert "event_income_horizon" not in tel_perm
    res_perm = run_ai_planner(st_perm, tgt_perm, attack_telemetry=tel_perm, params=params, starbase_config=cfg)
    perm_b10 = [s for s in res_perm["steps"] if s["entity_key"] == "b10" and s["planet_id"] == 12476]
    assert len(perm_b10) == 1 and perm_b10[0]["target_level"] == 15

    # 2) Rubblefields week ending 3 Dec (116.75h left): Hub b10 L15 is REJECTED while permanent mines still pass!
    st_ev, tgt_ev, tel_ev = _make_stage2_hub_state(now_ts=now_nov29, with_event_calendar=True)
    assert "event_income_horizon" in tel_ev
    res_ev = run_ai_planner(st_ev, tgt_ev, attack_telemetry=tel_ev, params=params, starbase_config=cfg)
    ev_b10 = [s for s in res_ev["steps"] if s["entity_key"] == "b10" and s["planet_id"] == 12476]
    ev_mines = [s for s in res_ev["steps"] if s["entity_key"] in ("b1", "b2", "b3", "b4")]
    assert ev_b10 == []
    assert len(ev_mines) >= 2

    # 3) Day AFTER Rubblefields ends (4 Dec 06:00 UTC) with stale 7.45M/h telemetry: Hub b10 L15 STILL rejected!
    now_dec4 = _utc_ts(2026, 12, 4, 6, 0)
    st_dec4, tgt_dec4, tel_dec4 = _make_stage2_hub_state(now_ts=now_dec4, with_event_calendar=True)
    res_dec4 = run_ai_planner(st_dec4, tgt_dec4, attack_telemetry=tel_dec4, params=params, starbase_config=cfg)
    assert [s for s in res_dec4["steps"] if s["entity_key"] == "b10" and s["planet_id"] == 12476] == []


def test_value_plan_caps_weekend_x3_transmitter_and_ended_spacia_raid() -> None:
    sun_ts = _utc_ts(2026, 11, 29, 2, 15)  # Sunday 03:15 CET -> 20.75h left in x3 weekend
    sun_end = _berlin_ts(2026, 11, 30, 0, 0)
    spacia_end = _berlin_ts(2026, 11, 27, 0, 0)  # Already ended!
    hours: list[_StubHubHour] = []
    ev_by_bucket: dict[int, list[dict[str, object]]] = {}
    for h_back in range(72, 0, -1):
        b_end = sun_ts - h_back * 3600.0
        fl = {"metal": 1_500_000.0, "kryptonite": 1_000_000.0, "spice": 1_000_000.0}
        b_events: list[dict[str, object]] = []
        if h_back <= 12:
            # Weekend x3 Transmitter Kryptonite burst (+3M/h total, 2M/h is x3 excess)
            fl["kryptonite"] += 3_000_000.0
            b_events.append(
                {
                    "slug": "transmitter_multiplier",
                    "income_class": "transmitter",
                    "end_ts": sun_end,
                    "per_hour": {"kryptonite": 2_000_000.0},
                }
            )
        elif h_back >= 50:
            # Ended Spacia-Raid Metal burst (+3M/h)
            fl["metal"] += 3_000_000.0
            b_events.append(
                {
                    "slug": "spacia_raid",
                    "income_class": "raid",
                    "end_ts": spacia_end,
                    "per_hour": {"metal": 3_000_000.0},
                }
            )
        if b_events:
            ev_by_bucket[int(round(b_end))] = b_events
        hours.append(
            _StubHubHour(
                bucket_end=b_end,
                complete=True,
                effective_stock_end={"metal": 15_000_000.0, "kryptonite": 10_000_000.0, "spice": 10_000_000.0},
                realized_net_for_ships_per_hour=fl,
            )
        )

    uncapped = compute_slow_hub_target_w123(hours, now_ts=sun_ts)
    cap_sun = compute_slow_hub_target_w123(
        hours, now_ts=sun_ts, event_inflows_by_bucket=ev_by_bucket, event_horizon_hours=336.0
    )
    mon_ts = _berlin_ts(2026, 11, 30, 8, 0)
    cap_mon = compute_slow_hub_target_w123(
        hours, now_ts=mon_ts, event_inflows_by_bucket=ev_by_bucket, event_horizon_hours=336.0
    )
    assert uncapped is not None and cap_sun is not None and cap_mon is not None
    # Uncapped carries full x3 K burst -> higher K supply units than Sunday capped, which is higher than Monday (0h left).
    assert cap_sun.supply_units["kryptonite"] < uncapped.supply_units["kryptonite"]
    assert cap_mon.supply_units["kryptonite"] < cap_sun.supply_units["kryptonite"]
    # Ended Spacia-Raid Metal burst contributes 0 forward carry on Sunday.
    assert cap_sun.supply_units["metal"] < uncapped.supply_units["metal"]


def test_db_query_hub_event_inflows_and_slot_saturation_attack_marginal(pg_dsn: str) -> None:
    sun_ts = _utc_ts(2026, 11, 29, 2, 0)
    since_ts = sun_ts - 72.0 * 3600.0
    spacia_t = _berlin_ts(2026, 11, 26, 12, 0)  # Inside Spacia-Raid (ends 26 Nov 23:59 CET)
    rubble_t = _berlin_ts(2026, 11, 28, 12, 0)  # Inside Rubblefields + x3 weekend
    tx_1x_t = _berlin_ts(2026, 11, 26, 14, 0)  # Thursday 1x spin (NOT event excess)

    store = DatabaseStore.from_dsn(pg_dsn)
    try:
        with store.session() as session:
            session.add_all(
                [
                    PlanetSnapshot(
                        ts=since_ts,
                        planet_id=1,
                        coords="02:380:12",
                        name="Hub",
                        planet_type="normal",
                        temperature=20,
                        fields_used=100,
                        fields_max=300,
                        pig_iron=1_000_000,
                        metal=1_000_000,
                        kryptonite=1_000_000,
                        spice=1_000_000,
                        energy_produced=1000,
                        energy_used=500,
                        buildings_json="{}",
                        ships_json="{}",
                        defense_json="{}",
                        economy_rates_json="{}",
                        researches_json="{}",
                    ),
                    PlanetSnapshot(
                        ts=since_ts,
                        planet_id=2,
                        coords="02:380:11",
                        name="Col",
                        planet_type="normal",
                        temperature=20,
                        fields_used=100,
                        fields_max=300,
                        pig_iron=1_000_000,
                        metal=1_000_000,
                        kryptonite=1_000_000,
                        spice=1_000_000,
                        energy_produced=1000,
                        energy_used=500,
                        buildings_json="{}",
                        ships_json="{}",
                        defense_json="{}",
                        economy_rates_json="{}",
                        researches_json="{}",
                    ),
                    # x3 Transmitter win on Hub (3M K -> 2M K event excess)
                    ActionHistory(
                        ts=rubble_t + 600.0,
                        source="commander",
                        command="execute",
                        kind="ACTIVATE_TRANSMITTER",
                        priority="P2",
                        executed=1,
                        dry_run=0,
                        planet_id=1,
                        planet_coords="02:380:12",
                        message="Activated free daily spin — Won: you obtain: 3000000 Kryptonite (x3).",
                        details_json="{}",
                    ),
                    # 1x Transmitter win on Thursday (NOT event excess)
                    ActionHistory(
                        ts=tx_1x_t,
                        source="commander",
                        command="execute",
                        kind="ACTIVATE_TRANSMITTER",
                        priority="P2",
                        executed=1,
                        dry_run=0,
                        planet_id=1,
                        planet_coords="02:380:12",
                        message="Activated free daily spin — Won: you obtain: 1500000 Metal.",
                        details_json="{}",
                    ),
                    # Hub ATTACK during Spacia-Raid + BattleReport returning inside Spacia-Raid
                    ActionHistory(
                        ts=spacia_t,
                        source="commander",
                        command="execute",
                        kind="ATTACK",
                        priority="P1",
                        executed=1,
                        dry_run=0,
                        planet_id=1,
                        planet_coords="02:380:12",
                        target_name="Spacia [02:381:01]",
                        details_json=json.dumps(
                            {
                                "origin_planet_id": 1,
                                "target_coords": "02:381:01",
                                "flight_seconds_round_trip": 1200.0,
                                "value_per_slot_hour": 150_000.0,
                            }
                        ),
                    ),
                    BattleReport(
                        ts=spacia_t + 600.0,
                        msg_uid="br-spacia-1",
                        target_coords="02:381:01",
                        outcome="win",
                        pig_iron=0,
                        metal=2_000_000,
                        kryptonite=0,
                        spice=0,
                    ),
                    # Colony RECYCLE during Rubblefields + TRANSPORT convoy to Hub 30m later
                    ActionHistory(
                        ts=rubble_t,
                        source="commander",
                        command="execute",
                        kind="RECYCLE",
                        priority="P2",
                        executed=1,
                        dry_run=0,
                        planet_id=2,
                        planet_coords="02:380:11",
                        target_name="Debris [02:380:15]",
                        details_json=json.dumps(
                            {
                                "origin_planet_id": 2,
                                "target_coords": "02:380:15",
                                "flight_seconds_round_trip": 600.0,
                                "value_per_slot_hour": 5_000_000.0,
                            }
                        ),
                    ),
                    RecycleReport(
                        ts=rubble_t + 300.0,
                        msg_uid="rr-rubble-1",
                        coords="02:380:15",
                        harvested_pig_iron=0,
                        harvested_metal=4_000_000,
                        harvested_kryptonite=0,
                        harvested_spice=0,
                    ),
                    ActionHistory(
                        ts=rubble_t + 1200.0,
                        source="commander",
                        command="execute",
                        kind="TRANSPORT",
                        priority="P2",
                        executed=1,
                        dry_run=0,
                        planet_id=2,
                        planet_coords="02:380:11",
                        target_id=1,
                        target_name="Hub [02:380:12]",
                        details_json=json.dumps(
                            {
                                "target_planet_id": 1,
                                "target_coords": "02:380:12",
                                "flight_seconds_one_way": 300.0,
                                "cost": {"metal": 2_500_000},
                            }
                        ),
                    ),
                    # Recent ATTACK inside 48h for slot_saturation attack_marginal_rph
                    ActionHistory(
                        ts=rubble_t + 1800.0,
                        source="commander",
                        command="execute",
                        kind="ATTACK",
                        priority="P1",
                        executed=1,
                        dry_run=0,
                        planet_id=1,
                        planet_coords="02:380:12",
                        target_name="Target [02:382:01]",
                        details_json=json.dumps(
                            {
                                "origin_planet_id": 1,
                                "flight_seconds_round_trip": 1800.0,
                                "value_per_slot_hour": 80_000.0,
                            }
                        ),
                    ),
                ]
            )
            session.flush()

            wins = extract_event_income_windows(
                _rubblefields_calendar(),
                transmitter_state={"yield_multiplier": 3, "yield_multiplier_day": "2026-11-28"},
                now_ts=sun_ts,
                lookback_hours=168.0,
            )
            ev_map = query_hub_event_inflows_hourly(
                session, hub_planet_id=1, since_ts=since_ts, until_ts=sun_ts, windows=wins
            )
            flat = [it for items in ev_map.values() for it in items]
            tx_items = [it for it in flat if it["income_class"] == "transmitter"]
            raid_items = [it for it in flat if it["income_class"] == "raid"]
            rec_items = [it for it in flat if it["income_class"] == "recycle"]

            assert len(tx_items) == 1
            assert tx_items[0]["per_hour"]["kryptonite"] == pytest.approx(2_000_000.0, rel=1e-3)
            assert tx_items[0]["per_hour"]["metal"] == 0.0  # Thursday 1x spin excluded!
            assert len(raid_items) == 1
            assert raid_items[0]["per_hour"]["metal"] == pytest.approx(2_000_000.0, rel=1e-3)
            assert len(rec_items) == 1
            # Bounded by actual convoy arrival (2.5M) out of 4.0M colony debris!
            assert rec_items[0]["per_hour"]["metal"] == pytest.approx(2_500_000.0, rel=1e-3)

            stats = query_raid_stats_detailed(session, now=sun_ts, include_telemetry_summary=False)
            sat = stats["slot_saturation"]
            assert isinstance(sat, dict)
            assert sat["attack_marginal_rph"] == pytest.approx(80_000.0, rel=1e-3)
    finally:
        store.close()


def test_starbase_capacity_and_s3_cargo_payback_cap_raid_event_window() -> None:
    # 27 Nov 06:00 UTC: Spacia-Raid ended 7h ago (26 Nov 23:00 UTC), but 24h battle_reports & shortfalls still hold huge Spacia spikes!
    now_nov27 = _utc_ts(2026, 11, 27, 6, 0)
    spacia_ts = _berlin_ts(2026, 11, 26, 18, 0)
    hub = PlanetState(
        planet_id=1,
        name="Hub",
        coords="02:380:12",
        planet_type="normal",
        temperature=20,
        fields_used=100,
        fields_max=300,
        resources=Resources(pig_iron=1_000_000, metal=1_000_000, kryptonite=1_000_000, spice=1_000_000),
        storage=Resources(pig_iron=50_000_000, metal=50_000_000, kryptonite=50_000_000, spice=50_000_000),
        energy=EnergyBalance(produced=50_000, used=30_000),
        buildings={"b1": 20, "b2": 18, "b3": 20, "b4": 15, "b5": 15, "b7": 12, "b9": 13, "b10": 5},
        ships={"s3": 10},
    )
    battles = [
        {
            "ts": spacia_ts,
            "won": True,
            "loot": {"pig_iron": 0, "metal": 120_000_000, "kryptonite": 120_000_000, "spice": 60_000_000},
        },
    ]
    shortfalls = [
        {"ts": spacia_ts, "rt_hours": 1.0, "shortfall": 5_000_000, "cargo_sent": 500_000, "won_total": 500_000},
    ]
    cfg = StrategyConfig(planner_valuation="starbase", payback_window_days=14.0)
    st_no_ev = GameState(
        timestamp=now_nov27,
        universe_id=31,
        user_id=1,
        nickname="Test",
        speedup_factor=20.0,
        active_planet_id=1,
        planets=(hub,),
        researches={"r1": 10, "r2": 10},
        raid_stats={"battle_reports": battles, "raid_shortfalls": shortfalls},
    )
    st_spacia_ended = replace(
        st_no_ev,
        raid_stats={**st_no_ev.raid_stats, "event_calendar": _rubblefields_calendar()},
    )

    cap_uncapped = evaluate_starbase_capacity(st_no_ev, cfg, now_ts=now_nov27)
    cap_capped = evaluate_starbase_capacity(st_spacia_ended, cfg, now_ts=now_nov27)
    assert cap_capped.potential_s16_per_day < cap_uncapped.potential_s16_per_day

    s3_uncapped = summarize_raid_cargo(st_no_ev, cfg, now_ts=now_nov27)
    s3_capped = summarize_raid_cargo(st_spacia_ended, cfg, now_ts=now_nov27)
    assert int(s3_uncapped["want"]) > int(s3_uncapped["cargo_have"])
    assert int(s3_capped["want"]) <= int(s3_capped["cargo_have"])


def test_generic_special_boost_event_window_caps_ai_payback_without_account_end_utc() -> None:
    now_nov29 = _utc_ts(2026, 11, 29, 2, 15)
    st_base, tgt, _tel = _make_stage2_hub_state(now_ts=now_nov29, with_event_calendar=False)
    special_cal = {
        "entries": [],
        "special_events": [
            {
                "key": "holiday-boost|2026-11-28|2026-11-30",
                "name": "Holiday Boost Weekend",
                "start_date": "2026-11-28",
                "end_date": "2026-11-30",
                "active": True,
                "boost": True,
            }
        ],
    }
    st_sp = replace(st_base, raid_stats={**(st_base.raid_stats or {}), "event_calendar": special_cal})
    scale = 28.0 / 155.0
    tot_hl = {rk: 2_500_000.0 * scale for rk in ("pig_iron", "metal", "kryptonite", "spice")}
    tel_sp = compute_attack_telemetry(
        [],
        None,
        state=st_sp,
        realized_hourly_loot=tot_hl,
        realized_raid_hourly_loot=tot_hl,
        realized_recycle_hourly_loot={rk: 0.0 for rk in tot_hl},
        realized_missions_per_hour=10.0,
        now_ts=now_nov29,
    )
    params = {
        "planner_valuation": "starbase",
        "payback_window_days": 90.0,
        "ai_slot_saturation_enabled": True,
        "ga_generations": 0,
        "pad_generic_colonies": False,
        "reward_weeks": 26,
        "weekly_discount": 0.99,
    }
    cfg = StrategyConfig(planner_valuation="starbase", payback_window_days=90.0, ai_slot_saturation_enabled=True)
    res = run_ai_planner(st_sp, tgt, attack_telemetry=tel_sp, params=params, starbase_config=cfg)
    assert res["meta_parameters"]["account_end_utc"] == ""
    assert [s for s in res["steps"] if s["entity_key"] == "b10" and s["planet_id"] == 12476] == []
    assert sum(1 for s in res["steps"] if s["entity_key"] in ("b1", "b2", "b3", "b4")) >= 2
