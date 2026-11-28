"""Tests for optional `account_end_utc` horizon, clock payback, spenders, Teleporter exemption, and dashboard."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import logging
from pathlib import Path
from unittest import mock

import pytest

from backend.core.account_end import (
    effective_horizon_hours,
    normalize_account_end_utc,
    parse_account_end_utc_ts,
    resolve_remaining_end_hours,
)
from backend.core.config import StrategyConfig, save_strategy_config, strategy_config_from_dict
from backend.core.env_seeds import (
    CONFIG_HAND_SET_KEYS_META_KEY,
    clear_env_seed_warning_cache,
    merge_hand_set_seed_keys,
    parse_hand_set_seed_keys,
    resolve_env_config_seeds,
)
from backend.db.config_store import (
    load_strategy_config as load_db_strategy_config,
)
from backend.db.config_store import (
    save_strategy_config as save_db_strategy_config,
)
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, QueueJob, Resources, UnitOffer
from backend.core.settings import SETTING_SPEC_BY_KEY
from backend.core.ship_timing import clamp_ship_quantity_for_end_date, max_ship_order_quantity_before_end
from backend.planner import ai as ai_mod
from backend.planner import alien_wave_rules, research_program, starbase_program
from backend.planner._merchant_pig_reserve import compute_empire_pig_lookahead_map, compute_planet_pig_keep
from backend.planner._starbase_counts import eligible_sink_shipyard_planets
from backend.planner._starbase_gather import idle_colony_shipyard_pids
from backend.planner._starbase_horizon import compute_sink_batch_order
from backend.planner.ai._end_date import (
    build_capped_horizon_suffix,
    effective_payback_window_hours,
    filter_steps_for_end_date,
)
from backend.planner.heuristics import (
    plan_actions,
    plan_fleet_research_actions,
    plan_planet_shipyard_targets,
    plan_unlock_and_advisory_actions,
)
from backend.planner.heuristics._end_date import resolve_end_date_shipyard_targets
from backend.planner.heuristics._hub_convoy import plan_hub_convoys
from backend.planner.heuristics._hub_lender_reserve import compute_hub_horizon_reserve_details
from backend.planner.heuristics._raid_cargo import compute_raid_cargo_target
from backend.planner.heuristics.blast_furnace import plan_ai_blast_furnace_throttles
from backend.planner.heuristics.transport_station import plan_interplanet_transports
from backend.runtime.api.payloads.strategy_config import StrategyConfigData
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge._helpers_validation import validate_config_patch
from backend.runtime.bridge._planner_jobs_telemetry import detect_ai_config_drift
from backend.runtime.bridge.bridge import ModularGameApiBridge as GameApiBridge

END_ISO = "2026-12-01T00:00Z"
END_TS = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc).timestamp()


def _planet(
    pid: int,
    coords: str,
    name: str,
    *,
    b1: int = 20,
    b2: int = 20,
    b3: int = 20,
    b4: int = 16,
    b5: int = 22,
    b7: int = 10,
    b8: int = 10,
    b9: int = 14,
    b10: int = 6,
    b11: int = 18,
    b12: int = 18,
    b13: int = 18,
    b14: int = 18,
    b17: int = 2,
    b18: int = 0,
    temp: int = 10,
    pig: int = 1_000_000,
    metal: int = 5_000_000,
    kry: int = 4_000_000,
    spice: int = 2_000_000,
    ships: dict[str, int] | None = None,
    ship_offers: tuple[UnitOffer, ...] = (),
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        planet_type="normal",
        temperature=temp,
        fields_used=160,
        fields_max=320,
        resources=Resources(pig, metal, kry, spice),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        energy=EnergyBalance(50_000, 10_000),
        buildings={
            "b1": b1,
            "b2": b2,
            "b3": b3,
            "b4": b4,
            "b5": b5,
            "b7": b7,
            "b8": b8,
            "b9": b9,
            "b10": b10,
            "b11": b11,
            "b12": b12,
            "b13": b13,
            "b14": b14,
            "b17": b17,
            "b18": b18,
        },
        economy_rates={"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
        ships=ships if ships is not None else {"s1": 50, "s2": 300, "s16": 2},
        ship_offers=ship_offers,
    )


def test_account_end_parsing_validation_clock_shift_and_drift() -> None:
    assert "account_end_utc" in SETTING_SPEC_BY_KEY
    assert StrategyConfig().account_end_utc == ""
    assert getattr(StrategyConfigData(), "account_end_utc") == ""
    assert normalize_account_end_utc("2026-12-01") == "2026-12-01T00:00Z"
    assert normalize_account_end_utc("2026-12-01T02:00:00+02:00") == "2026-12-01T00:00Z"
    assert normalize_account_end_utc("bad", strict=False) == ""
    assert parse_account_end_utc_ts("") is None
    with pytest.raises(ValueError):
        normalize_account_end_utc("not-a-date", strict=True)
    with pytest.raises(ApiRequestError):
        validate_config_patch({"account_end_utc": "2026-12-01T00:00"})
    assert validate_config_patch({"account_end_utc": "2026-12-01"}) is None
    assert strategy_config_from_dict({"account_end_utc": "2026-12-01"}).account_end_utc == "2026-12-01T00:00Z"

    cfg_end = StrategyConfig(account_end_utc=END_ISO, planner_mode="ai_planner")
    cfg_off = StrategyConfig(account_end_utc="", planner_mode="ai_planner")
    meta_off = {
        "planner_valuation": "starbase",
        "payback_window_days": 14.0,
        "ai_use_measured_travel_law": True,
        "ai_pig_build_value_enabled": True,
        "ai_slot_saturation_enabled": True,
        "ai_accelerator_payback_enabled": True,
        "transport_dispatch_delay_minutes": 30.0,
        "account_end_utc": "",
    }
    assert detect_ai_config_drift(cfg_end, meta_off) == "end_date_config_changed"
    assert detect_ai_config_drift(cfg_off, meta_off) is None

    # ±365d clock checks: past (-365d), today (0h & 12h left), and +365d future.
    past_state = GameState(universe_id=31, user_id=1, nickname="T", planets=(), timestamp=END_TS + 365 * 86_400.0)
    exact_state = GameState(universe_id=31, user_id=1, nickname="T", planets=(), timestamp=END_TS)
    today_12h_state = GameState(universe_id=31, user_id=1, nickname="T", planets=(), timestamp=END_TS - 12 * 3600.0)
    future_state = GameState(universe_id=31, user_id=1, nickname="T", planets=(), timestamp=END_TS - 365 * 86_400.0)

    assert resolve_remaining_end_hours(past_state, cfg_end) == 0.0
    assert effective_horizon_hours(4368.0, past_state, cfg_end) == 0.0
    assert resolve_remaining_end_hours(exact_state, cfg_end) == 0.0
    assert resolve_remaining_end_hours(today_12h_state, cfg_end) == pytest.approx(12.0, abs=1e-6)
    assert effective_horizon_hours(4368.0, today_12h_state, cfg_end) == pytest.approx(12.0, abs=1e-6)
    assert resolve_remaining_end_hours(future_state, cfg_end) == pytest.approx(8760.0, abs=1e-6)
    assert effective_horizon_hours(26 * 168.0, future_state, cfg_end) == pytest.approx(26 * 168.0, abs=1e-6)
    assert resolve_remaining_end_hours(today_12h_state, cfg_off) is None


def test_ai_horizon_clock_payback_and_teleporter_exemption_across_clocks() -> None:
    assert effective_payback_window_hours(336.0, horizon_hours=120.0, clock=0.0, has_end_date=True) == 120.0
    assert effective_payback_window_hours(336.0, horizon_hours=120.0, clock=90.0, has_end_date=True) == 30.0
    assert effective_payback_window_hours(336.0, horizon_hours=120.0, clock=130.0, has_end_date=True) == 0.0

    _w, _suf_full, _mr, h_full = build_capped_horizon_suffix(
        2,
        0.90,
        168.0,
        {"pig_iron": 6.0, "metal": 2.5, "kryptonite": 3.0, "spice": 1.0},
        ("pig_iron", "metal", "kryptonite", "spice"),
        None,
    )
    _w2, suf_cap, _mr2, h_cap = build_capped_horizon_suffix(
        2,
        0.90,
        168.0,
        {"pig_iron": 6.0, "metal": 2.5, "kryptonite": 3.0, "spice": 1.0},
        ("pig_iron", "metal", "kryptonite", "spice"),
        100.0,
    )
    assert h_full == pytest.approx(336.0)
    assert h_cap == pytest.approx(100.0)
    assert suf_cap[0] == pytest.approx(100.0)
    assert suf_cap[1] == 0.0

    hub = _planet(101, "02:380:01", "Hub", b1=22, b2=22, b3=24, b4=18, b7=12, b8=12, b9=15, b17=0, b18=0)
    col = _planet(102, "02:380:02", "Col", b1=22, b2=22, b3=24, b4=18, b7=12, b8=8, b9=8, b17=0, b18=0)
    # 48h left: expensive high mine steps fail clock-shrinking payback, while Teleporter b17<=2 prereq stays exempt!
    state_48h = GameState(
        universe_id=31,
        user_id=1,
        nickname="T",
        timestamp=END_TS - 48.0 * 3600.0,
        speedup_factor=1.0,
        planets=(hub, col),
        active_planet_id=101,
        researches={"r1": 10, "r2": 10, "r6": 10, "r13": 10, "r15": 2, "r14": 2},
    )
    tcfg = {
        "schema_version": 1,
        "planets": [
            {"planet_id": 101, "buildings": {"b1": 24, "b3": 26, "b17": 2, "b18": 1}},
            {"planet_id": 102, "buildings": {"b1": 24, "b17": 2, "b18": 1}},
        ],
        "planned_research_levels": {"r14": 6},
    }
    cfg_end = StrategyConfig(planner_mode="ai_planner", account_end_utc=END_ISO, teleporter_pair_auto=True)
    plan_end = ai_mod.run_ai_planner(state_48h, tcfg, params={"payback_window_days": 14.0}, starbase_config=cfg_end)
    assert plan_end["meta_parameters"]["account_end_utc"] == END_ISO
    assert plan_end["summary"]["account_end_utc"] == END_ISO
    assert plan_end["summary"]["end_hours_left"] == pytest.approx(48.0, abs=0.05)
    assert isinstance(plan_end["summary"]["expected_starbases_at_end"], int)
    assert plan_end["summary"]["horizon_hours"] == pytest.approx(48.0, abs=1e-4)

    kept_keys = {(st.get("entity_key"), st.get("target_level")) for st in plan_end["steps"]}
    assert ("b17", 1) in kept_keys
    assert ("r14", 3) in kept_keys
    assert all(
        not (st.get("entity_key") in ("b1", "b3") and (st.get("payback_days") or 0) * 24.0 > 48.0)
        for st in plan_end["steps"]
    )
    state_b18_ready = replace(
        state_48h,
        planets=(
            replace(hub, buildings={**hub.buildings, "b17": 2}),
            replace(col, buildings={**col.buildings, "b17": 2}),
        ),
        researches={**state_48h.researches, "r14": 6},
    )
    plan_b18 = ai_mod.run_ai_planner(
        state_b18_ready, tcfg, params={"payback_window_days": 14.0}, starbase_config=cfg_end
    )
    assert ("b18", 1) in {(st.get("entity_key"), st.get("target_level")) for st in plan_b18["steps"]}

    # Past end date (-365d): non-exempt builds drop from live reconciliation while Teleporter b18/b17<=2/r14 stay exempt.
    state_past = replace(state_48h, timestamp=END_TS + 365 * 86_400.0)
    plan_with_mixed = {
        "schema_version": 1,
        "meta_parameters": {"account_end_utc": END_ISO},
        "steps": [
            {"seq": 1, "kind": "BUILD", "planet_id": 101, "entity_key": "b3", "target_level": 25, "payback_days": 5.0},
            {
                "seq": 2,
                "kind": "BUILD",
                "planet_id": 101,
                "entity_key": "b17",
                "target_level": 1,
                "is_teleporter_prereq": True,
                "payback_days": 500.0,
            },
            {
                "seq": 3,
                "kind": "BUILD",
                "planet_id": 101,
                "entity_key": "b18",
                "target_level": 1,
                "payback_days": 999.0,
            },
            {"seq": 4, "kind": "RESEARCH", "entity_key": "r14", "target_level": 3, "duration_sec": 999999.0},
        ],
    }
    filtered = filter_steps_for_end_date(state_past, plan_with_mixed["steps"], cfg_end)
    assert [st["entity_key"] for st in filtered] == ["b17", "b18", "r14"]


def test_starbase_shipyard_finishes_before_end_and_colonies_join_on_hub_overflow() -> None:
    now = END_TS - 20.0 * 3600.0
    # Hub already has ~16h of shipyard work queued; only small remaining batch fits before 20h T_end!
    hub = _planet(
        101,
        "02:380:01",
        "Hub",
        b8=12,
        b9=15,
        b17=5,
        pig=0,
        metal=90_000_000,
        kry=60_000_000,
        spice=20_000_000,
        ships={"s1": 10, "s2": 10, "s16": 5},
    )
    col = _planet(
        102,
        "02:380:02",
        "ColYard",
        b8=0,
        b9=14,
        b17=4,
        pig=0,
        metal=90_000_000,
        kry=60_000_000,
        spice=20_000_000,
        ships={"s1": 10, "s2": 10, "s16": 0},
    )
    # Colony 103 has queued job running past T_end -> must NOT be eligible for new orders or reserve!
    col_full = _planet(
        103,
        "02:380:03",
        "FullYard",
        b8=0,
        b9=14,
        b17=0,
        metal=5_000_000,
        kry=5_000_000,
        spice=5_000_000,
    )
    q_hub = QueueJob(
        category="shipyard",
        name="10x Imperial Starbase",
        building_id=16,
        target_level=10,
        remaining_seconds=18.5 * 3600.0,
        finish_ts=now + 18.5 * 3600.0,
        origin_coords="02:380:01",
    )
    q_full = QueueJob(
        category="shipyard",
        name="4x Imperial Starbase",
        building_id=16,
        target_level=4,
        remaining_seconds=19.9 * 3600.0,
        finish_ts=now + 19.9 * 3600.0,
        origin_coords="02:380:03",
    )
    state = GameState(
        universe_id=31,
        user_id=1,
        nickname="T",
        timestamp=now,
        speedup_factor=1.0,
        planets=(hub, col, col_full),
        active_planet_id=101,
        researches={"r6": 10, "r13": 10, "r15": 2},
        active_queues=(q_hub, q_full),
    )
    cfg = StrategyConfig(
        account_end_utc=END_ISO, starbase_queue_horizon_hours=48.0, allow_shipyard=True, allow_multi_planet=True
    )

    # Hub runs past 20h T_end (18.5h queued + 1x s16 > 20h if unit > 1.5h) -> qualified colony joins!
    eligible = eligible_sink_shipyard_planets(state, hub, cfg, 13, now_ts=now)
    elig_pids = [p.planet_id for p in eligible]
    assert 102 in elig_pids
    assert 103 not in elig_pids

    # Check compute_sink_batch_order on colony never exceeds T_end (rem_end_h=20h), and keeps ordering smaller fit batches!
    batch_col = compute_sink_batch_order(state, col, cfg, payable=100, min_wf=13, existing_plan=(), now_ts=now)
    assert batch_col is not None
    qty_col, rate_hr, qh_col, after_h_col, _ = batch_col
    assert 1 <= qty_col <= 100
    assert after_h_col <= 20.0 + 1e-6

    # Check past T_end: nothing fits
    assert (
        max_ship_order_quantity_before_end(
            16, wf_level=15, micro_level=5, speedup=1.0, queued_hours=0.0, rem_end_hours=0.0
        )
        == 0
    )
    assert (
        compute_sink_batch_order(
            state,
            col,
            StrategyConfig(account_end_utc="2026-11-30T00:00Z"),
            payable=10,
            min_wf=13,
            existing_plan=(),
            now_ts=now,
        )
        is None
    )
    assert 103 not in idle_colony_shipyard_pids(state, cfg, hub_pid=101, now_ts=now)

    # Dashboard starbase forecast includes account_end_utc, end_hours_left, expected_starbases_at_end.
    sb_sum = starbase_program.summarize_starbases(state, cfg, now_ts=now)
    assert sb_sum["account_end_utc"] == END_ISO
    assert sb_sum["end_hours_left"] == pytest.approx(20.0, abs=0.01)
    assert isinstance(sb_sum["expected_starbases_at_end"], int) and sb_sum["expected_starbases_at_end"] >= 5


def test_static_shipyard_targets_stop_while_raid_cargo_event_recyclers_and_infra_keep_within_end() -> None:
    now = END_TS - 36.0 * 3600.0
    yard_offers = {
        6: UnitOffer(
            unit_type="ship",
            unit_id=6,
            name="Phoenix",
            owned=0,
            cost=Resources(0, 60_000, 15_000, 15_000),
            can_build=True,
        ),
        11: UnitOffer(
            unit_type="ship",
            unit_id=11,
            name="Recycler",
            owned=0,
            cost=Resources(6_000, 24_000, 12_000, 12_000),
            can_build=True,
        ),
        3: UnitOffer(
            unit_type="ship",
            unit_id=3,
            name="Transmitter",
            owned=10,
            cost=Resources(0, 20_000, 20_000, 5_000),
            can_build=True,
        ),
        2: UnitOffer(
            unit_type="ship",
            unit_id=2,
            name="Large transport",
            owned=0,
            cost=Resources(0, 20_000, 10_000, 10_000),
            can_build=True,
        ),
    }
    hub = _planet(
        101,
        "02:380:01",
        "Hub",
        b8=12,
        b9=12,
        b17=4,
        ships={"s1": 0, "s2": 0, "s3": 10, "s6": 0, "s11": 0},
        ship_offers=tuple(yard_offers.values()),
    )
    state_no_ev = GameState(
        universe_id=31,
        user_id=1,
        nickname="T",
        timestamp=now,
        speedup_factor=1.0,
        planets=(hub,),
        active_planet_id=101,
        researches={"r1": 10, "r2": 10, "r3": 10, "r5": 10, "r6": 10, "r8": 10, "r9": 10, "r14": 2},
        raid_targets=[],
    )
    cfg_end = StrategyConfig(
        planner_mode="ai_planner",
        ai_adaptive_execution=True,
        account_end_utc=END_ISO,
        shipyard_targets={"phoenix": 10, "small-fighter": 10, "recycler": 5},
        fleet_research_targets={"r8": 15, "r14": 6},
        allow_shipyard=True,
        allow_research=True,
    )
    # Static ship quotas stopped when end date set & Rubblefields event inactive.
    assert resolve_end_date_shipyard_targets(state_no_ev, cfg_end, now_ts=now) == {}
    ships_out = plan_planet_shipyard_targets(
        state_no_ev,
        hub,
        yard_offers,
        cfg_end,
        infra_transport_targets={101: {"large-transport": 3}},
        now_ts=now,
    )
    assert all(a.target_id == 2 for a in ships_out)
    assert len(ships_out) == 1

    # Goal-ship P3 advisories and long mining/unlock research stop under account_end_utc.
    _unlocks, adv_short = plan_unlock_and_advisory_actions(
        replace(state_no_ev, timestamp=END_TS - 0.5 * 3600.0),
        hub,
        hub.buildings,
        {},
        {},
        yard_offers,
        False,
        False,
        True,
        cfg_end,
        now_ts=END_TS - 0.5 * 3600.0,
    )
    assert not any(a.kind in ("SHIP", "BUILD_SHIP") for a in adv_short)
    assert not any(a.kind == "RESEARCH" and a.target_id == 1 for a in adv_short)

    # Active Rubblefields event with remaining clears keeps event-task recycler (s11) when payback fits before T_end!
    state_rubble = replace(
        state_no_ev,
        raid_stats={
            "event_calendar": {"entries": [{"slug": "rubblefields", "name": "Rubblefields", "active": True}]},
            "space_pass_status": {
                "read_ts": now,
                "tasks": [{"name": "Collect rubblefields", "done": 2, "goal": 10, "free_collected": False}],
            },
        },
    )
    assert resolve_end_date_shipyard_targets(state_rubble, cfg_end, now_ts=now) == {"recycler": 5}
    # If only 1h left, s11 payback (~1.93h) exceeds 1h -> stopped!
    assert resolve_end_date_shipyard_targets(state_rubble, cfg_end, now_ts=END_TS - 1.0 * 3600.0) == {}

    # Raid cargo s3 uses eff_max_pb = min(12h, rem_end_h) and clamps batch to finish before T_end.
    state_raid = replace(
        state_no_ev,
        raid_stats={
            "raid_shortfalls": [
                {
                    "ts": now - 3600.0,
                    "rt_hours": 2.0,
                    "cargo_sent": 300_000,
                    "won_total": 300_000,
                    "lootable_share": 1_800_000,
                }
            ]
        },
    )
    rc_ok = compute_raid_cargo_target(state_raid, replace(cfg_end, raid_cargo_auto=True, allow_raids=True), now_ts=now)
    assert rc_ok.order_qty >= 1
    rc_short = compute_raid_cargo_target(
        state_raid,
        replace(cfg_end, raid_cargo_auto=True, allow_raids=True),
        now_ts=END_TS - 0.1 * 3600.0,
    )
    assert rc_short.order_qty == 0

    # Alien warship rule respects end date too.
    assert (
        alien_wave_rules.plan_alien_warship_action(state_raid, cfg_end, existing_plan=(), now_ts=END_TS + 10.0) is None
    )

    # Generic clamp utility never lets an order overrun T_end.
    assert (
        clamp_ship_quantity_for_end_date(
            100, 9, wf_level=12, micro_level=4, speedup=1.0, queued_hours=0.0, rem_end_hours=0.0
        )
        == 0
    )


def test_lender_research_program_convoy_furnace_and_teleporter_r14_exempt(tmp_path: Path) -> None:
    now = END_TS - 12.0 * 3600.0
    hub = _planet(101, "02:380:01", "Hub", b8=12, b9=14, b17=2, metal=20_000_000, kry=15_000_000, spice=10_000_000)
    col = _planet(
        102,
        "02:380:02",
        "Colony",
        b8=0,
        b9=1,
        b17=0,
        pig=4_000_000,
        metal=2_000_000,
        kry=1_500_000,
        spice=1_000_000,
        ships={"s1": 0, "s2": 200},
    )
    state = GameState(
        universe_id=31,
        user_id=1,
        nickname="T",
        timestamp=now,
        speedup_factor=1.0,
        planets=(hub, col),
        active_planet_id=101,
        researches={"r1": 10, "r2": 10, "r6": 10, "r8": 10, "r13": 10, "r15": 1, "r14": 2},
    )
    cfg = StrategyConfig(
        account_end_utc=END_ISO,
        allow_research=True,
        allow_transport=True,
        allow_multi_planet=True,
        hub_lender_enabled=True,
        hub_convoy_enabled=True,
        teleporter_pair_auto=True,
        fleet_research_targets={"r14": 6, "r8": 15},
    )

    # 1) Research program: r15 L2/2 cannot unlock starbases + complete within short 0.5h left, whereas r14 stays EXEMPT!
    step_exempt = research_program.select_next_program_step(state, hub, config=cfg, now_ts=END_TS - 0.1 * 3600.0)
    assert step_exempt is not None and step_exempt.key == "r14"

    # Fleet research also keeps r14 exempt while dropping slow r8.
    fleet_res = plan_fleet_research_actions(
        replace(state, timestamp=END_TS - 0.1 * 3600.0, researches={**state.researches, "r15": 2}),
        cfg,
    )
    assert [a.target_id for a in fleet_res] == [14]

    # 2) Hub lender: slow step rejected when past/exceeding rem_end_h, but exempt Teleporter b18 still eligible if flight fits!
    state_lender = replace(state, researches={**state.researches, "r15": 2})
    slow_step = PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=102,
        planet_coords="02:380:02",
        target_id=1,
        target_level=28,
        target_name="Pig iron mine",
        cost=Resources(0, 100_000, 100_000, 50_000),
        missing=Resources(0, 50_000, 50_000, 20_000),
        reason="AI-Planner #1: Pig iron mine (2.0d payback)",
        executable_now=False,
    )
    assert plan_interplanet_transports(state_lender, cfg, [slow_step], now_ts=now) == []

    tele_step = PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=102,
        planet_coords="02:380:02",
        target_id=18,
        target_level=1,
        target_name="Teleporter",
        cost=Resources(0, 100_000, 100_000, 50_000),
        missing=Resources(0, 80_000, 60_000, 20_000),
        reason="AI-Planner #2: Teleporter (90.0d payback)",
        executable_now=False,
    )
    loans = plan_interplanet_transports(state_lender, cfg, [tele_step], now_ts=now)
    assert len(loans) == 1 and loans[0].target_id == 102

    # 3) Hub lender reserve & convoy: hub reserve caps at rem_end_h (0 past T_end); colony excess convoys up to hub.
    cap_past, resv_past, _basis = compute_hub_horizon_reserve_details(state, hub, cfg, now_ts=END_TS + 100.0)
    assert cap_past == 0 and resv_past.is_zero()
    convoys = plan_hub_convoys(
        replace(state, researches={**state.researches, "r15": 2}),
        replace(cfg, max_planets=2),
        existing_plan=[replace(slow_step, cost=Resources(0, 1_900_000, 1_400_000, 900_000))],
        now_ts=now,
    )
    assert len(convoys) == 1 and convoys[0].planet_id == 102 and convoys[0].target_id == 101

    # 4) Blast furnaces: lookahead ignores dropped late AI steps -> zero Pig held for dropped steps, so b2 smelts!
    late_ai_plan = {
        "steps": [
            {
                "seq": 1,
                "kind": "BUILD",
                "planet_id": 102,
                "entity_key": "b1",
                "target_level": 28,
                "start_hours": 1.0,
                "payback_days": 5.0,
                "cost": {"pig_iron": 3_900_000},
            }
        ]
    }
    look = compute_empire_pig_lookahead_map(
        state, (col,), cfg, waiting_ai=(), ready_ai=(), ai_plan_result=late_ai_plan, now_ts=now
    )
    assert look[102].window_pig == 0
    keep = compute_planet_pig_keep(state, col, cfg, p01_pig=0, ai_plan_result=late_ai_plan, now_ts=now)
    assert keep.upcoming_keep == 0
    paused_col = replace(col, economy_rates={"resource1": 100, "resource2": 0, "resource3": 100, "resource4": 100})
    throttles = plan_ai_blast_furnace_throttles(
        replace(state, planets=(hub, paused_col)),
        (),
        (),
        replace(
            cfg,
            planner_mode="ai_planner",
            ai_adaptive_execution=True,
            auto_throttle_blast_furnace=True,
            merchant_mode=False,
        ),
        now_ts=now,
        enable_surplus_smelting=True,
        ai_plan_result=late_ai_plan,
    )
    assert any(a.planet_id == 102 and "100%" in a.reason for a in throttles)

    # Full heuristic plan_actions respects end-date: stops static fighter/phoenix quotas & sets starbase end summary.
    full_plan = plan_actions(
        replace(state, researches={**state.researches, "r15": 2}),
        config=replace(cfg, shipyard_targets={"phoenix": 10, "small-fighter": 10}, allow_shipyard=True),
    )
    assert not any(a.kind == "BUILD_SHIP" and a.target_id in (1, 6) for a in full_plan)

    # Smoke check GameApiBridge config reload/drift & /bot_status starbases end-date readout.
    with pytest.raises(ApiRequestError):
        validate_config_patch({"account_end_utc": "2026-99-99"})
    cfg_path = tmp_path / "cfg.json"
    save_strategy_config(cfg, cfg_path)
    bridge = GameApiBridge(client_factory=lambda _p: mock.MagicMock(), config_path=cfg_path, db_path=tmp_path / "s.db")
    try:
        assert bridge.ctx.strategy_config.account_end_utc == END_ISO
        bridge.ctx.last_state = state
        bot_ctrl = bridge.get_bot_control()
        sb = bot_ctrl.get("starbases")
        assert isinstance(sb, dict) and sb["account_end_utc"] == END_ISO
        assert sb["end_hours_left"] == pytest.approx(12.0, abs=0.05)
        assert isinstance(sb["expected_starbases_at_end"], int)
        bridge.publish_snapshot()
        dash = bridge.get_dashboard()
        dash_sb = dash.get("starbases")
        assert isinstance(dash_sb, dict) and dash_sb["account_end_utc"] == END_ISO
        assert dash_sb["end_hours_left"] == pytest.approx(12.0, abs=0.05)
    finally:
        bridge.close()


def test_env_seed_account_end_utc_fresh_existing_console_win_and_single_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    clear_env_seed_warning_cache()

    # 1) Pure helper + hand-set ledger semantics
    res_valid = resolve_env_config_seeds({"account_end_utc": ""}, env={"SPACEINVASION_ACCOUNT_END_UTC": "2026-12-01"})
    assert res_valid.seeded_keys == ("account_end_utc",)
    assert res_valid.values["account_end_utc"] == "2026-12-01T00:00Z"
    assert res_valid.warnings == ()

    res_console_wins = resolve_env_config_seeds(
        {"account_end_utc": "2026-12-10T00:00Z"},
        env={"SPACEINVASION_ACCOUNT_END_UTC": "2026-12-01"},
    )
    assert res_console_wins.seeded_keys == ()
    assert res_console_wins.values["account_end_utc"] == "2026-12-10T00:00Z"

    merged = merge_hand_set_seed_keys(None, ["account_end_utc", "allow_raids"])
    assert merged == ["account_end_utc"]
    assert parse_hand_set_seed_keys(merged) == {"account_end_utc"}
    res_cleared = resolve_env_config_seeds(
        {"account_end_utc": ""},
        hand_set_keys={"account_end_utc"},
        env={"SPACEINVASION_ACCOUNT_END_UTC": "2026-12-01"},
    )
    assert res_cleared.seeded_keys == () and res_cleared.values["account_end_utc"] == ""

    # 2) Invalid value ignored with a single warning across repeated boots & notification recorded once
    monkeypatch.setenv("SPACEINVASION_ACCOUNT_END_UTC", "not-a-valid-utc-date")
    db_bad = tmp_path / "bad_env.db"
    with caplog.at_level(logging.WARNING):
        b_bad1 = GameApiBridge(client_factory=lambda _p: mock.MagicMock(), db_path=db_bad)
        b_bad1.close()
        b_bad2 = GameApiBridge(client_factory=lambda _p: mock.MagicMock(), db_path=db_bad)
        try:
            assert b_bad2.ctx.strategy_config.account_end_utc == ""
            warn_recs = [r for r in caplog.records if "SPACEINVASION_ACCOUNT_END_UTC" in r.getMessage()]
            assert len(warn_recs) == 1
        finally:
            b_bad2.close()

    # 3) Fresh DB seeded from .env, Console update (custom & explicit clear) wins across restarts
    monkeypatch.setenv("SPACEINVASION_ACCOUNT_END_UTC", "2026-12-01")
    db_fresh = tmp_path / "fresh_seed.db"
    b1 = GameApiBridge(client_factory=lambda _p: mock.MagicMock(), db_path=db_fresh)
    try:
        assert b1.ctx.strategy_config.account_end_utc == "2026-12-01T00:00Z"
        b1.handle_command({"command": "update_config", "config": {"account_end_utc": "2026-12-15T12:00Z"}})
        assert b1.ctx.strategy_config.account_end_utc == "2026-12-15T12:00Z"
    finally:
        b1.close()

    b2 = GameApiBridge(client_factory=lambda _p: mock.MagicMock(), db_path=db_fresh)
    try:
        assert b2.ctx.strategy_config.account_end_utc == "2026-12-15T12:00Z"
        assert b2.ctx.db is not None
        assert b2.ctx.db.load_meta_json(CONFIG_HAND_SET_KEYS_META_KEY) == ["account_end_utc"]
        b2.handle_command({"command": "update_config", "config": {"account_end_utc": ""}})
        assert b2.ctx.strategy_config.account_end_utc == ""
    finally:
        b2.close()

    b3 = GameApiBridge(client_factory=lambda _p: mock.MagicMock(), db_path=db_fresh)
    try:
        assert b3.ctx.strategy_config.account_end_utc == ""
    finally:
        b3.close()

    # 4) Existing DB with no hand-set value gets seeded once SPACEINVASION_ACCOUNT_END_UTC is configured
    monkeypatch.delenv("SPACEINVASION_ACCOUNT_END_UTC", raising=False)
    db_existing = tmp_path / "existing_no_hand_set.db"
    b_ex1 = GameApiBridge(client_factory=lambda _p: mock.MagicMock(), db_path=db_existing)
    try:
        assert b_ex1.ctx.strategy_config.account_end_utc == ""
    finally:
        b_ex1.close()

    monkeypatch.setenv("SPACEINVASION_ACCOUNT_END_UTC", "2026-12-02")
    b_ex2 = GameApiBridge(client_factory=lambda _p: mock.MagicMock(), db_path=db_existing)
    try:
        assert b_ex2.ctx.strategy_config.account_end_utc == "2026-12-02T00:00Z"
        assert b_ex2.ctx.db is not None and b_ex2.ctx.db.postgres_url
        loaded_pg = load_db_strategy_config(
            b_ex2.ctx.db.postgres_url,
            env={"SPACEINVASION_ACCOUNT_END_UTC": "2026-12-02"},
        )
        assert loaded_pg.account_end_utc == "2026-12-02T00:00Z"
        save_db_strategy_config(replace(loaded_pg, account_end_utc=""), b_ex2.ctx.db.postgres_url)
        reloaded_pg = load_db_strategy_config(
            b_ex2.ctx.db.postgres_url,
            env={"SPACEINVASION_ACCOUNT_END_UTC": "2026-12-03"},
        )
        assert reloaded_pg.account_end_utc == "2026-12-03T00:00Z"
    finally:
        b_ex2.close()
