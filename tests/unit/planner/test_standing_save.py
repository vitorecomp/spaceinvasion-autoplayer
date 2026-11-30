"""Unit tests for standing Imperial starbase (`s16`) SAVE rule and Spy (`r7`) safety research."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
import tempfile

import pytest

from backend.core.config import StrategyConfig
from backend.core.hostile_alerts import (
    effective_non_escape_slots,
    empire_has_starbases,
    escape_reserved_slots_for_planet,
)
from backend.core.model import (
    EnergyBalance,
    FleetAlert,
    GameState,
    PlanetState,
    PlannedAction,
    QueueJob,
    ResearchOffer,
    Resources,
)
from backend.core.quiet_hours import seconds_until_quiet_window_ends
from backend.core.standing_save import (
    STANDING_SAVE_MARKER,
    choose_standing_save_speed_pct,
    estimate_starbase_round_trip_seconds,
    is_standing_save_action,
    parse_escape_ships_note,
    parse_escape_speed_note,
    pick_nearest_own_save_target,
)
from backend.core.standing_save_slots import (
    STANDING_SAVE_RELAUNCH_HOLD_MARKER,
    standing_save_relaunch_reserved_slots,
)
from backend.parsing import parse_home_metadata
from backend.planner._spy_safety_research import (
    max_spy_level_under_100d_cap,
    owned_starbases_count,
    plan_spy_safety_research_action,
    spy_safety_research_needed,
)
from backend.planner._standing_save import plan_standing_starbase_save_actions
from backend.planner._starbase_gather import plan_starbase_gather_actions
from backend.planner.ai.live_reconcile import reconcile_live_ai_actions
from backend.planner.heuristics import plan_actions
from backend.planner.heuristics._end_date import is_action_blocked_by_end_date
from backend.planner.plan_eval import build_plan_eval_sample
from backend.planner.starbase_program import summarize_starbases
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._exec_postprocess import ExecutionHooks, apply_fleet_and_target_block_effects
from backend.runtime.bridge._exec_preflight import check_fleet_origin_slots_preflight
from backend.runtime.bridge._ledgers_fleet import apply_fleet_slot_holds
from backend.runtime.bridge._state_freshness import (
    PLANET_REFRESH_COOLDOWN_SECONDS,
    home_refresh_cooldown_seconds,
    should_fetch_safety_research,
)
from backend.runtime.commander._executor_hostile import filter_hostile_locked_candidates
from backend.runtime.commander.payloads import action_to_command_payload
from backend.session.executor import ExecutionResult
from tests.pg_harness import get_shared_pg_harness

_BASE_TS: float = datetime(2026, 11, 25, 16, 0, 0, tzinfo=timezone.utc).timestamp()
_YEAR_SECONDS: float = 365.0 * 86400.0


def _planet(
    pid: int,
    name: str,
    coords: str,
    *,
    b8: int = 0,
    b9: int = 13,
    b10: int = 13,
    ships: dict[str, int] | None = None,
    spice: int = 200_000,
    resources: Resources | None = None,
    planet_type: str = "normal",
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        planet_type=planet_type,
        temperature=20,
        fields_used=60,
        fields_max=280,
        resources=resources or Resources(5_000_000, 5_000_000, 5_000_000, spice),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        energy=EnergyBalance(500, 200),
        buildings={"b1": 10, "b2": 10, "b5": 5, "b8": b8, "b9": b9, "b10": b10},
        ships=dict(ships or {}),
        defense={},
    )


def _state(
    planets: tuple[PlanetState, ...],
    *,
    active_planet_id: int | None = None,
    researches: dict[str, int] | None = None,
    active_queues: tuple[QueueJob, ...] = (),
    fleet_alerts: tuple[FleetAlert, ...] = (),
    research_offers: tuple[ResearchOffer, ...] = (),
    timestamp: float = _BASE_TS,
) -> GameState:
    return GameState(
        universe_id=31,
        user_id=101,
        nickname="Commander",
        active_planet_id=active_planet_id if active_planet_id is not None else planets[0].planet_id,
        planets=planets,
        researches=dict(researches or {"r6": 10, "r7": 8, "r14": 6, "r15": 2}),
        active_queues=active_queues,
        fleet_alerts=fleet_alerts,
        research_offers=research_offers,
        timestamp=timestamp,
    )


def _spy_offer(target_level: int = 9, *, can_research: bool = True, active: bool = False) -> ResearchOffer:
    return ResearchOffer(
        research_id=7,
        research_key="r7",
        name="Spy technology",
        current_level=target_level - 1,
        target_level=target_level,
        cost=Resources(0, 100_000, 200_000, 50_000),
        can_research=can_research,
        active=active,
        status_text="Research" if can_research else "Not enough resources",
        research_href=f"indexInternal.es?action=internalBuildItem&researchID=7" if can_research else None,
    )


def test_speed_selection_normal_quiet_hours_midnight_wrap_and_10pct_cap() -> None:
    # Live geometry: [02:380:12] -> [02:380:08], Warp r6=10 => ~3.24h at 100%.
    rt_100 = estimate_starbase_round_trip_seconds("02:380:12", "02:380:08", warp_level=10, speed_pct=100)
    assert 3.0 * 3600.0 < rt_100 < 3.6 * 3600.0

    # Normal daytime (outside quiet hours): closest step to 8.0h is 40% (~8.11h).
    pct_day, rt_day = choose_standing_save_speed_pct(
        "02:380:12",
        "02:380:08",
        warp_level=10,
        target_rt_hours=8.0,
        quiet_hours_utc="03:30-13:30",
        now_ts=_BASE_TS,  # 16:00 UTC
    )
    assert pct_day == 40
    assert 7.5 * 3600.0 < rt_day < 8.6 * 3600.0

    # Shorter configured target (4.0h) picks the step closest to 4.0h (~3.85h at 90% vs ~4.33h at 80%).
    pct_4h, rt_4h = choose_standing_save_speed_pct(
        "02:380:12", "02:380:08", warp_level=10, target_rt_hours=4.0, now_ts=_BASE_TS
    )
    assert pct_4h == 90
    assert abs(rt_4h - 4.0 * 3600.0) < abs(
        estimate_starbase_round_trip_seconds("02:380:12", "02:380:08", warp_level=10, speed_pct=80) - 4.0 * 3600.0
    )

    # Inside quiet hours 03:30-13:30 at 03:35 UTC (9h55m left): must return AFTER 13:30 -> 30% (~10.81h).
    quiet_ts = datetime(2026, 11, 25, 3, 35, 0, tzinfo=timezone.utc).timestamp()
    rem_q = seconds_until_quiet_window_ends("03:30-13:30", now_ts=quiet_ts)
    assert rem_q == pytest.approx((9 * 60 + 55) * 60.0)
    pct_q, rt_q = choose_standing_save_speed_pct(
        "02:380:12",
        "02:380:08",
        warp_level=10,
        target_rt_hours=8.0,
        quiet_hours_utc="03:30-13:30",
        now_ts=quiet_ts,
    )
    assert pct_q == 30
    assert rt_q >= rem_q

    # Midnight-wrapping quiet hours 22:00-06:00 at 22:30 UTC (7.5h left) -> 40% (~8.11h).
    mid_ts = datetime(2026, 11, 25, 22, 30, 0, tzinfo=timezone.utc).timestamp()
    rem_mid = seconds_until_quiet_window_ends("22:00-06:00", now_ts=mid_ts)
    assert rem_mid == pytest.approx(7.5 * 3600.0)
    pct_mid, rt_mid = choose_standing_save_speed_pct(
        "02:380:12",
        "02:380:08",
        warp_level=10,
        target_rt_hours=4.0,
        quiet_hours_utc="22:00-06:00",
        now_ts=mid_ts,
    )
    assert pct_mid == 40
    assert rt_mid >= rem_mid

    # When even 10% cannot outlast an extreme quiet window (same-system pos 12->13, 18h window), cap at 10%.
    cap_ts = datetime(2026, 11, 25, 0, 5, 0, tzinfo=timezone.utc).timestamp()
    pct_cap, _ = choose_standing_save_speed_pct(
        "02:380:12",
        "02:380:13",
        warp_level=10,
        target_rt_hours=8.0,
        quiet_hours_utc="00:00-23:55",
        now_ts=cap_ts,
    )
    assert pct_cap == 10


def test_standing_save_only_s16_zero_cargo_nearest_target_min_docked_and_payload() -> None:
    hub = _planet(101, "Hub", "02:380:12", b8=12, ships={"s16": 6, "s3": 25, "s1": 15})
    near = _planet(102, "Near", "02:380:08", b8=0, ships={})
    far = _planet(103, "Far", "02:395:05", b8=0, ships={})
    st = _state((hub, near, far))
    assert pick_nearest_own_save_target(st, hub) == near

    cfg = StrategyConfig(allow_fleetsave=True, starbase_save_round_trip_hours=8.0)
    acts = plan_standing_starbase_save_actions(st, cfg, now_ts=_BASE_TS)
    assert len(acts) == 1
    act = acts[0]
    assert act.priority == "P1"
    assert act.kind == "ESCAPE_FLIGHT"
    assert act.executable_now is True
    assert is_standing_save_action(act) is True
    assert act.target_id == near.planet_id
    assert "02:380:08" in act.target_name
    assert parse_escape_ships_note(act.reason) == {"s16": 6}
    assert parse_escape_speed_note(act.reason) == 40
    assert act.cost.is_zero()

    # Commander payload forwards ONLY s16, chosen speed_pct, and pack_cargo=False (fuel only).
    payload = action_to_command_payload(act, dry_run=False)
    assert payload["command"] == "escape_flight"
    assert payload["ships"] == {"s16": 6}
    assert payload["speed_pct"] == 40
    assert payload["pack_cargo"] is False

    # Threshold, toggle, and fuel/config holds.
    assert plan_standing_starbase_save_actions(st, replace(cfg, starbase_save_min_docked=7), now_ts=_BASE_TS) == []
    assert (
        plan_standing_starbase_save_actions(st, replace(cfg, starbase_standing_save_enabled=False), now_ts=_BASE_TS)
        == []
    )

    no_save_acts = plan_standing_starbase_save_actions(st, replace(cfg, allow_fleetsave=False), now_ts=_BASE_TS)
    assert len(no_save_acts) == 1 and no_save_acts[0].executable_now is False

    dry_hub = replace(hub, resources=Resources(5_000_000, 5_000_000, 5_000_000, 10))
    dry_acts = plan_standing_starbase_save_actions(_state((dry_hub, near, far)), cfg, now_ts=_BASE_TS)
    assert len(dry_acts) == 1 and dry_acts[0].executable_now is False
    assert "spice fuel" in dry_acts[0].reason.lower()


def test_standing_save_uses_normal_slot_preserves_reserved_escape_slot_and_p0_overrides() -> None:
    hub = _planet(101, "Hub", "02:380:12", b8=12, b10=13, ships={"s16": 6, "s3": 20})  # phys=14, normal=13
    col = _planet(102, "Col", "02:380:08", b8=0, b10=5, ships={})
    cfg = StrategyConfig(allow_fleetsave=True)

    # 12/14 in flight -> 13th slot is a normal slot -> standing save is executable.
    flights_12 = tuple(
        QueueJob(category="fleet", name=f"Attack -> 02:381:{i:02d}", remaining_seconds=600.0, origin_coords="02:380:12")
        for i in range(1, 13)
    )
    acts_12 = plan_standing_starbase_save_actions(_state((hub, col), active_queues=flights_12), cfg, now_ts=_BASE_TS)
    assert len(acts_12) == 1 and acts_12[0].executable_now is True

    # 13/14 in flight with NO active attack alert -> standing save ALSO respects the reserved escape slot (holds at 13/14)!
    flights_13 = (
        *flights_12,
        QueueJob(category="fleet", name="Attack -> 02:381:13", remaining_seconds=600.0, origin_coords="02:380:12"),
    )
    st_13 = _state((hub, col), active_queues=flights_13)
    acts_13 = plan_standing_starbase_save_actions(st_13, cfg, now_ts=_BASE_TS)
    assert len(acts_13) == 1 and acts_13[0].executable_now is False
    assert "reserved for starbase escape" in acts_13[0].reason.lower()

    # 14/14 in flight -> physically full -> standing save holds cleanly.
    flights_14 = (
        *flights_13,
        QueueJob(category="fleet", name="Attack -> 02:381:14", remaining_seconds=600.0, origin_coords="02:380:12"),
    )
    acts_14 = plan_standing_starbase_save_actions(_state((hub, col), active_queues=flights_14), cfg, now_ts=_BASE_TS)
    assert len(acts_14) == 1 and acts_14[0].executable_now is False
    assert "fleet slots full" in acts_14[0].reason.lower()

    # 13/14 in flight WITH an active watching attack alert (>60m out) -> standing save MUST NOT take slot 14!
    atk_far = FleetAlert(
        mission="ATTACK",
        hostile=True,
        summary="Enemy Attack -> [02:380:12]",
        target_coords="02:380:12",
        remaining_seconds=7200.0,
        arrival_ts=_BASE_TS + 7200.0,
        row_id=500,
        source="fadata",
    )
    acts_13_watch = plan_standing_starbase_save_actions(replace(st_13, fleet_alerts=(atk_far,)), cfg, now_ts=_BASE_TS)
    assert len(acts_13_watch) == 1 and acts_13_watch[0].executable_now is False
    assert "reserved for starbase escape" in acts_13_watch[0].reason.lower()

    # Meanwhile, a real hostile ATTACK alert fires P0 emergency escape on that 14th reserved slot AND suppresses P1 SAVE.
    atk = FleetAlert(
        mission="ATTACK",
        hostile=True,
        summary="Enemy Attack -> [02:380:12]",
        target_coords="02:380:12",
        remaining_seconds=600.0,
        arrival_ts=_BASE_TS + 600.0,
        row_id=501,
        source="fadata",
    )
    st_atk = replace(st_13, fleet_alerts=(atk,))
    full_plan = plan_actions(st_atk, config=cfg, now_ts=_BASE_TS)
    esc_acts = [a for a in full_plan if a.kind == "ESCAPE_FLIGHT" and a.planet_id == 101]
    assert len(esc_acts) == 1
    assert esc_acts[0].priority == "P0"
    assert esc_acts[0].executable_now is True
    assert not is_standing_save_action(esc_acts[0])

    # Newly delivered s16 while 1 earlier SAVE is in flight launches Slot 2 at 100% fast-sweep (also in quiet hours, #735),
    # holds when a returning SAVE is <=10m away, and caps at 2 SAVE slots!
    in_flight_save = (
        QueueJob(
            category="fleet",
            name="Escape flight → [02:380:08]",
            detail="Outbound · 6x Imperial starbase",
            remaining_seconds=12_000.0,
            origin_coords="02:380:12",
        ),
    )
    hub_new = replace(hub, ships={"s16": 2, "s3": 20})
    st_new = _state((hub_new, col), active_queues=in_flight_save)
    acts_new = plan_standing_starbase_save_actions(st_new, cfg, now_ts=_BASE_TS)
    assert len(acts_new) == 1 and acts_new[0].executable_now is True
    assert parse_escape_ships_note(acts_new[0].reason) == {"s16": 2}
    assert parse_escape_speed_note(acts_new[0].reason) == 100

    # Inside quiet hours 03:00-13:30 UTC (night-save caps at <=8.0h: 50% = 6.80h on single colony), unsynced Slot 2
    # ALSO falls through to night-save (while daytime missing-ETA Slot 2 above stays 100%).
    quiet_ts = datetime(2026, 11, 26, 3, 22, 0, tzinfo=timezone.utc).timestamp()
    cfg_quiet = replace(cfg, operator_quiet_hours_utc="03:00-13:30")
    acts_quiet_slot1 = plan_standing_starbase_save_actions(_state((hub, col)), cfg_quiet, now_ts=quiet_ts)
    assert len(acts_quiet_slot1) == 1 and parse_escape_speed_note(acts_quiet_slot1[0].reason) == 50
    acts_quiet_slot2 = plan_standing_starbase_save_actions(st_new, cfg_quiet, now_ts=quiet_ts)
    assert len(acts_quiet_slot2) == 1 and acts_quiet_slot2[0].executable_now is True
    assert parse_escape_speed_note(acts_quiet_slot2[0].reason) == 50

    # Returning SAVE landing within <=10 min holds newly docked s16 to consolidate on relaunch.
    returning_soon = (
        QueueJob(
            category="fleet",
            name="Escape flight ↩ [02:380:08]",
            detail="Returning · 6x Imperial starbase",
            remaining_seconds=300.0,
            origin_coords="02:380:12",
        ),
    )
    acts_merge = plan_standing_starbase_save_actions(
        _state((hub_new, col), active_queues=returning_soon), cfg, now_ts=_BASE_TS
    )
    assert len(acts_merge) == 1 and acts_merge[0].executable_now is False
    assert "consolidate" in acts_merge[0].reason.lower()

    # Cap at 2 concurrent standing SAVE slots per planet so fast shipyard deliveries never starve Hub's 14 slots.
    two_saves = (
        *in_flight_save,
        QueueJob(
            category="fleet",
            name="Escape flight → [02:380:08]",
            detail="Outbound · 2x Imperial starbase",
            remaining_seconds=5_000.0,
            origin_coords="02:380:12",
        ),
    )
    acts_cap = plan_standing_starbase_save_actions(
        _state((hub_new, col), active_queues=two_saves), cfg, now_ts=_BASE_TS
    )
    assert len(acts_cap) == 1 and acts_cap[0].executable_now is False
    assert "2/2 standing save slots" in acts_cap[0].reason.lower()


def test_colony_saves_in_place_paired_fadata_counts_owned_and_home_cadence_relaxes() -> None:
    hub = _planet(101, "Hub", "02:380:12", b8=12, b9=13, ships={})
    col = _planet(102, "Col", "02:380:08", b8=0, b9=13, ships={"s16": 3})
    st_col = _state((hub, col))
    cfg = StrategyConfig(
        allow_fleetsave=True,
        allow_transport=True,
        starbase_program_enabled=True,
        starbase_station_to_hub_enabled=True,
        starbase_standing_save_enabled=True,
        max_planets=2,
    )
    # Colony-built starbases save in place: gather suppressed, standing save emitted from colony 102.
    assert plan_starbase_gather_actions(st_col, cfg, now_ts=_BASE_TS) == []
    col_saves = plan_standing_starbase_save_actions(st_col, cfg, now_ts=_BASE_TS)
    assert len(col_saves) == 1 and col_saves[0].planet_id == 102 and col_saves[0].target_id == 101

    # Paired outbound + return SAVE faData rows (real SpaceInvasion format: same start/dest, return:true) must NOT double-count s16.
    paired_html = (
        "<script>var faData = ["
        '{"title":"Own fleet","type":"own","rows":['
        '{"id":701,"t":14400,"a":"SAVE","start":"[02:380:12] Hub","dest":"[02:380:08] Col","tt":"6x Imperial starbase"},'
        '{"id":702,"t":28800,"a":"SAVE","return":true,"start":"[02:380:12] Hub","dest":"[02:380:08] Col","tt":"6x Imperial starbase"}'
        "]}"
        "];</script>"
    )
    _pid, _spd, _nb, queues, _alerts = parse_home_metadata(paired_html, origin_coords="02:380:12", now_ts=_BASE_TS)
    st_in_flight = _state((hub, replace(col, ships={})), active_queues=tuple(queues))
    summary = summarize_starbases(st_in_flight, cfg)
    assert summary["docked"] == 0
    assert summary["in_flight"] == 6
    assert summary["owned"] == 6
    assert owned_starbases_count(st_in_flight) == 6

    # With 0 docked starbases (all 6 safely in flight on SAVE), home cadence relaxes 5m -> 10m.
    assert empire_has_starbases(st_in_flight) is False
    assert home_refresh_cooldown_seconds(st_in_flight) == 600.0
    assert empire_has_starbases(st_col) is True
    assert home_refresh_cooldown_seconds(st_col) == 300.0


def test_spy_safety_research_rule_threshold_100d_cap_live_reconcile_and_630_fetch_throttle() -> None:
    assert max_spy_level_under_100d_cap() == 12

    hub = _planet(101, "Hub", "02:380:12", b8=12, ships={})
    col = _planet(102, "LablessCol", "02:380:08", b8=0, ships={})
    cfg = StrategyConfig(allow_research=True, allow_multi_planet=True)

    # 9 starbases owned (5 docked + 4 in flight) -> below 10 threshold -> no Spy safety research.
    st_9 = _state(
        (replace(hub, ships={"s16": 5}), col),
        active_planet_id=102,
        researches={"r6": 10, "r7": 8, "r14": 6, "r15": 2},
        active_queues=(
            QueueJob(
                category="fleet",
                name="Save -> [02:380:08]",
                detail="Outbound · 4x Imperial starbase",
                origin_coords="02:380:12",
            ),
        ),
        research_offers=(_spy_offer(9),),
    )
    assert spy_safety_research_needed(st_9) is False
    assert plan_spy_safety_research_action(st_9, cfg) is None

    # 10 starbases owned purely in flight (0 docked + 10 in flight) on a lab-less active colony -> emits r7 L9 on Hub!
    st_10 = _state(
        (hub, col),
        active_planet_id=102,
        researches={"r6": 10, "r7": 8, "r14": 6, "r15": 2},
        active_queues=(
            QueueJob(
                category="fleet",
                name="Save -> [02:380:08]",
                detail="Outbound · 10x Imperial starbase",
                origin_coords="02:380:12",
            ),
        ),
        research_offers=(_spy_offer(9),),
    )
    assert spy_safety_research_needed(st_10) is True
    act = plan_spy_safety_research_action(st_10, cfg)
    assert act is not None
    assert act.kind == "RESEARCH" and act.target_id == 7 and act.target_level == 9
    assert act.planet_id == 101
    assert act.executable_now is True
    assert act.action_href is not None

    # Empty research_offers -> advisory only (executable_now=False, action_href=None).
    st_no_offers = replace(st_10, research_offers=())
    adv = plan_spy_safety_research_action(st_no_offers, cfg)
    assert adv is not None and adv.executable_now is False and adv.action_href is None

    # Already at cap L12 -> stops cleanly.
    st_at_cap = replace(st_10, researches={"r6": 10, "r7": 12, "r14": 6, "r15": 2})
    assert spy_safety_research_needed(st_at_cap) is False
    assert plan_spy_safety_research_action(st_at_cap, cfg) is None

    # Busy research queue -> emits nothing.
    st_busy = replace(
        st_10,
        active_queues=(
            *st_10.active_queues,
            QueueJob(category="research", name="Mine technology", target_level=13, remaining_seconds=3600.0),
        ),
    )
    assert plan_spy_safety_research_action(st_busy, cfg) is None

    # Works in AI-Planner live_reconcile even when steps == ()!
    rec_acts, _conflicts = reconcile_live_ai_actions(st_10, {"steps": []}, cfg)
    assert any(a.kind == "RESEARCH" and a.target_id == 7 and a.target_level == 9 and a.executable_now for a in rec_acts)

    # #630 throttle: triggers lab planet read once per 10 min when offers are empty, silent during cooldown.
    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix="sb_spy_630", from_template=True)
    with tempfile.TemporaryDirectory(prefix="si_spy_630_") as td:
        bridge = GameApiBridge(debug_port=0, db_path=dsn, log_dir=Path(td))
        bridge.ctx.strategy_config = cfg
        try:
            bridge.ctx.last_state = st_no_offers
            bridge.ctx.last_research_sync_at = 0.0
            assert should_fetch_safety_research(bridge.ctx, now_mono=1000.0) == 101
            bridge.ctx.last_research_sync_at = 1000.0
            assert (
                should_fetch_safety_research(bridge.ctx, now_mono=1000.0 + PLANET_REFRESH_COOLDOWN_SECONDS - 1.0)
                is None
            )
            assert should_fetch_safety_research(bridge.ctx, now_mono=1000.0 + PLANET_REFRESH_COOLDOWN_SECONDS) == 101
            bridge.ctx.last_state = st_10
            assert should_fetch_safety_research(bridge.ctx, now_mono=2000.0) is None
        finally:
            bridge.close()


@pytest.mark.parametrize("shift_seconds", [0.0, _YEAR_SECONDS, -_YEAR_SECONDS])
def test_standing_save_and_spy_safety_clock_invariance_plus_minus_365d(shift_seconds: float) -> None:
    now_ts = _BASE_TS + shift_seconds
    hub = _planet(101, "Hub", "02:380:12", b8=12, ships={"s16": 10, "s3": 15})
    col = _planet(102, "Col", "02:380:08", b8=0, ships={})
    st = _state((hub, col), research_offers=(_spy_offer(9),), timestamp=now_ts)
    cfg = StrategyConfig(
        allow_fleetsave=True,
        allow_research=True,
        operator_quiet_hours_utc="03:30-13:30",
        starbase_save_round_trip_hours=8.0,
    )
    saves = plan_standing_starbase_save_actions(st, cfg, now_ts=now_ts)
    assert len(saves) == 1
    assert saves[0].executable_now is True
    assert parse_escape_ships_note(saves[0].reason) == {"s16": 10}
    assert parse_escape_speed_note(saves[0].reason) == 40

    spy_act = plan_spy_safety_research_action(st, cfg)
    assert spy_act is not None and spy_act.target_id == 7 and spy_act.target_level == 9 and spy_act.executable_now


def test_spy_safety_research_and_standing_save_under_account_end_utc() -> None:
    hub = _planet(101, "Hub", "02:380:12", b8=12, b9=13, ships={})
    col = _planet(102, "Col", "02:380:08", b8=0, b9=1, ships={})
    in_flight_12 = (
        QueueJob(
            category="fleet",
            name="Escape flight → [02:380:08] Col",
            detail="Outbound · 12x Imperial starbase",
            remaining_seconds=12_000.0,
            origin_coords="02:380:12",
        ),
    )
    st_fly = _state(
        (hub, col),
        active_planet_id=101,
        researches={"r2": 10, "r6": 10, "r7": 8, "r13": 10, "r14": 6, "r15": 2},
        active_queues=in_flight_12,
        research_offers=(_spy_offer(9),),
        timestamp=_BASE_TS,
    )
    # Only 6 hours left before account_end_utc (shorter than r7 L9 duration!): r7 safety research stays exempt like r14.
    end_6h = datetime.fromtimestamp(_BASE_TS + 6.0 * 3600.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    cfg_end = StrategyConfig(
        allow_fleetsave=True,
        allow_research=True,
        allow_multi_planet=True,
        account_end_utc=end_6h,
        max_planets=2,
    )
    plan_end = plan_actions(st_fly, config=cfg_end, now_ts=_BASE_TS)
    spy_acts = [a for a in plan_end if a.kind == "RESEARCH" and a.target_id == 7]
    assert len(spy_acts) == 1
    assert spy_acts[0].target_level == 9 and spy_acts[0].executable_now is True
    assert is_action_blocked_by_end_date(spy_acts[0], rem_end_h=6.0) is False

    rec_end, _ = reconcile_live_ai_actions(st_fly, {"steps": []}, cfg_end)
    assert any(a.kind == "RESEARCH" and a.target_id == 7 and a.target_level == 9 and a.executable_now for a in rec_end)

    # expected_starbases_at_end never drops below owned (docked + in_flight) even when docked == 0!
    sb = summarize_starbases(
        st_fly,
        cfg_end,
        now_ts=_BASE_TS,
        ai_planner_summary={"account_end_utc": end_6h, "expected_starbases_at_end": 0},
    )
    assert sb["docked"] == 0 and sb["in_flight"] == 12 and sb["owned"] == 12
    assert int(sb["expected_starbases_at_end"] or 0) >= 12

    # Standing SAVE still protects docked starbases even AFTER account_end_utc passes (rem_end_h == 0).
    st_past = _state((replace(hub, ships={"s16": 6}), col), timestamp=_BASE_TS + 8.0 * 3600.0)
    past_saves = plan_standing_starbase_save_actions(st_past, cfg_end, now_ts=_BASE_TS + 8.0 * 3600.0)
    assert len(past_saves) == 1 and past_saves[0].executable_now is True


def test_standing_save_coexists_with_escape_miss_hostile_locks() -> None:
    hub = _planet(101, "Hub", "02:380:12", ships={"s16": 6, "s3": 20})
    near_attacked = _planet(102, "NearUnderAttack", "02:380:11", ships={})
    safe_col = _planet(103, "SafeColony", "02:380:04", ships={})
    attack_near = FleetAlert(
        mission="Attack",
        summary="Enemy Attack -> [02:380:11] NearUnderAttack",
        hostile=True,
        remaining_seconds=900.0,
        arrival_ts=_BASE_TS + 900.0,
    )
    st = _state((hub, near_attacked, safe_col), fleet_alerts=(attack_near,), timestamp=_BASE_TS)
    cfg = StrategyConfig(allow_fleetsave=True, allow_multi_planet=True)
    saves = plan_standing_starbase_save_actions(st, cfg, now_ts=_BASE_TS)
    assert len(saves) == 1
    assert saves[0].planet_id == 101
    # Skips attacked nearest colony 102 and picks safe colony 103 instead.
    assert saves[0].target_id == 103
    assert "[02:380:04]" in saves[0].reason

    # Commander hostile-lock filter must NOT lock Hub non-escape fleets just because a P1 standing save is pending.
    hub_transport = PlannedAction(
        priority="P2",
        kind="TRANSPORT",
        planet_id=101,
        planet_coords="02:380:12",
        target_id=103,
        target_level=0,
        target_name="Transport -> [02:380:04]",
        cost=Resources(),
        missing=Resources(),
        reason="Hub convoy",
        executable_now=True,
    )
    kept = filter_hostile_locked_candidates(
        [saves[0], hub_transport],
        [saves[0], hub_transport],
        locked_pids=frozenset(),
        locked_coords=frozenset(),
    )
    assert any(a.kind == "TRANSPORT" and a.planet_id == 101 for a in kept)

    # By contrast, a P0 emergency ESCAPE_FLIGHT on Hub still locks Hub non-escape fleets in the same tick.
    p0_escape = PlannedAction(
        priority="P0",
        kind="ESCAPE_FLIGHT",
        planet_id=101,
        planet_coords="02:380:12",
        target_id=103,
        target_level=0,
        target_name="Escape -> [02:380:04]",
        cost=Resources(),
        missing=Resources(),
        reason="Hostile attack inbound",
        executable_now=True,
    )
    blocked = filter_hostile_locked_candidates(
        [p0_escape, hub_transport],
        [p0_escape, hub_transport],
        locked_pids=frozenset(),
        locked_coords=frozenset(),
    )
    assert not any(a.kind == "TRANSPORT" and a.planet_id == 101 for a in blocked)


@pytest.mark.parametrize("shift_seconds", [0.0, _YEAR_SECONDS, -_YEAR_SECONDS])
def test_save_slot_tonight_replay_permanent_hub_reserve_p0_slot_and_blocked_counter(shift_seconds: float) -> None:
    now_ts = datetime(2026, 11, 26, 3, 17, 40, tzinfo=timezone.utc).timestamp() + shift_seconds
    hub_docked = _planet(12476, "Hub", "02:380:12", b8=12, b9=13, b10=14, ships={"s16": 51, "s3": 57, "s11": 28})
    col = _planet(12472, "Col", "02:380:08", b8=0, b9=1, b10=11, ships={"s3": 20})
    flights_13 = tuple(
        QueueJob(category="fleet", name=f"Attack -> 02:381:{i:02d}", remaining_seconds=900.0, origin_coords="02:380:12")
        for i in range(1, 14)
    )
    cfg = StrategyConfig(
        allow_fleetsave=True,
        allow_transport=True,
        allow_multi_planet=True,
        operator_quiet_hours_utc="03:00-13:30",
        starbase_save_round_trip_hours=8.0,
    )
    st_first = _state(
        (hub_docked, col),
        active_planet_id=12476,
        active_queues=flights_13,
        timestamp=now_ts,
    )
    st_first = replace(st_first, raid_stats={"fleet_slot_limits": {"12476": 14, "12472": 11}})

    # 1. At 13/14 busy with 51 docked: standing save respects the 14th slot (`escape-slot`) and holds!
    saves_13 = plan_standing_starbase_save_actions(
        st_first, cfg, now_ts=now_ts, fleet_slot_limits={12476: 14, 12472: 11}
    )
    assert len(saves_13) == 1
    assert saves_13[0].executable_now is False
    assert "reserved for starbase escape" in saves_13[0].reason.lower()
    assert parse_escape_ships_note(saves_13[0].reason) == {"s16": 51}
    assert parse_escape_speed_note(saves_13[0].reason) == 50

    # At 12/14 busy: 13th slot is normal -> standing save IS immediately executable.
    st_12 = replace(st_first, active_queues=flights_13[:12])
    saves = plan_standing_starbase_save_actions(st_12, cfg, now_ts=now_ts, fleet_slot_limits={12476: 14, 12472: 11})
    assert len(saves) == 1 and saves[0].executable_now is True

    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix="sb_save_slot", from_template=True)
    with tempfile.TemporaryDirectory(prefix="si_save_slot_") as td:
        bridge = GameApiBridge(debug_port=0, db_path=dsn, log_dir=Path(td))
        try:
            bridge.ctx.strategy_config = cfg
            bridge.ctx.observed_fleet_slot_base_offset = 0
            bridge.ctx.observed_fleet_slots_by_pid = {12476: (14, 14), 12472: (11, 11)}
            bridge.ctx.last_state = st_12

            # Bridge slot holds & execution preflight allow the 51x s16 standing save at 12/14,
            # while at 13/14 BOTH hold and abort so slot 14 stays strictly reserved for P0 escape!
            held_first = apply_fleet_slot_holds(bridge.ctx, st_12, list(saves), cfg=cfg)
            assert held_first[0].executable_now is True
            assert (
                check_fleet_origin_slots_preflight(
                    bridge.ctx, "escape_flight", st_12, held_first[0], serialize_action_fn=lambda a, _s=None: {}
                )
                is None
            )
            held_13 = apply_fleet_slot_holds(bridge.ctx, st_first, [replace(saves[0], executable_now=True)], cfg=cfg)
            assert held_13[0].executable_now is False
            assert "reserved for starbase escape" in held_13[0].reason.lower()
            pref_13_save = check_fleet_origin_slots_preflight(
                bridge.ctx,
                "escape_flight",
                st_first,
                replace(saves[0], executable_now=True),
                serialize_action_fn=lambda a, _s=None: {},
            )
            assert (
                pref_13_save is not None
                and "reserved for starbase escape" in str(pref_13_save.get("message") or "").lower()
            )
            bridge.ctx.last_state = st_first

            # 2. Once all 51 starbases are away in flight (docked=0, in_flight=51):
            #    Hub STILL keeps 1 slot permanently reserved (13/14 cap for raids/transports), colony keeps 0 reserve (11/11).
            hub_away = replace(hub_docked, ships={"s3": 57, "s11": 28})
            flights_13_with_save = (
                *flights_13[:12],
                QueueJob(
                    category="fleet",
                    name="Escape flight → [02:380:08] Col",
                    detail="Outbound · 51x Imperial starbase",
                    remaining_seconds=20_000.0,
                    origin_coords="02:380:12",
                ),
            )
            st_away = replace(
                _state((hub_away, col), active_planet_id=12476, active_queues=flights_13_with_save, timestamp=now_ts),
                raid_stats={"fleet_slot_limits": {"12476": 14, "12472": 11}},
            )
            assert escape_reserved_slots_for_planet(hub_away, state=st_away, physical_slots=14) == 1
            assert effective_non_escape_slots(14, hub_away, state=st_away) == 13
            assert escape_reserved_slots_for_planet(col, state=st_away, physical_slots=11) == 1
            assert effective_non_escape_slots(11, col, state=st_away) == 10
            assert escape_reserved_slots_for_planet(col, state=st_away, physical_slots=11, colony_reserved=0) == 0
            assert effective_non_escape_slots(11, col, state=st_away, colony_reserved=0) == 11

            hub_attack = PlannedAction(
                priority="P2",
                kind="ATTACK",
                planet_id=12476,
                planet_coords="02:380:12",
                target_id=None,
                target_level=0,
                target_name="Attack [02:381:01] Spacia",
                cost=Resources(),
                missing=Resources(),
                reason="Raid",
                executable_now=True,
            )
            held_away = apply_fleet_slot_holds(bridge.ctx, st_away, [hub_attack], cfg=cfg)
            assert held_away[0].executable_now is False
            assert "reserved for starbase escape" in held_away[0].reason.lower()
            pref_abort = check_fleet_origin_slots_preflight(
                bridge.ctx, "attack", st_away, hub_attack, serialize_action_fn=lambda a, _s=None: {}
            )
            assert (
                pref_abort is not None
                and "reserved for starbase escape" in str(pref_abort.get("message") or "").lower()
            )

            # 3. Hostile attack hits Hub at 13/14 while all 51 starbases are away -> P0 escape STILL finds slot 14!
            atk_hub = FleetAlert(
                mission="ATTACK",
                hostile=True,
                attacker="Noxar",
                summary="Enemy Attack -> [02:380:12]",
                target_coords="02:380:12",
                remaining_seconds=600.0,
                arrival_ts=now_ts + 600.0,
                row_id=801,
                source="fadata",
            )
            st_hub_atk = replace(st_away, fleet_alerts=(atk_hub,))
            hub_plan = plan_actions(st_hub_atk, config=cfg, now_ts=now_ts)
            p0_hub = [a for a in hub_plan if a.kind == "ESCAPE_FLIGHT" and a.priority == "P0" and a.planet_id == 12476]
            assert len(p0_hub) == 1 and p0_hub[0].executable_now is True
            held_p0_hub = apply_fleet_slot_holds(bridge.ctx, st_hub_atk, p0_hub, cfg=cfg)
            assert held_p0_hub[0].executable_now is True
            assert (
                check_fleet_origin_slots_preflight(
                    bridge.ctx, "escape_flight", st_hub_atk, held_p0_hub[0], serialize_action_fn=lambda a, _s=None: {}
                )
                is None
            )
            assert bridge.ctx.db is not None
            ev_before = [
                e for e in bridge.ctx.db.get_runtime_events(limit=20) if e.get("kind") == "escape_blocked_no_slot"
            ]
            assert ev_before == []

            # 4. Colony at 11/11 full slots under attack -> logs deduped `escape_blocked_no_slot` runtime_event!
            col_flights_11 = tuple(
                QueueJob(
                    category="fleet",
                    name=f"Transport -> 02:380:{i:02d}",
                    remaining_seconds=900.0,
                    origin_coords="02:380:08",
                )
                for i in range(1, 12)
            )
            atk_col = FleetAlert(
                mission="ATTACK",
                hostile=True,
                attacker="HenryM",
                summary="Enemy Attack -> [02:380:08]",
                target_coords="02:380:08",
                remaining_seconds=720.0,
                arrival_ts=now_ts + 720.0,
                row_id=802,
                source="fadata",
            )
            st_col_full = replace(
                _state(
                    (hub_away, col),
                    active_planet_id=12472,
                    active_queues=col_flights_11,
                    fleet_alerts=(atk_col,),
                    timestamp=now_ts,
                ),
                raid_stats={"fleet_slot_limits": {"12476": 14, "12472": 11}},
            )
            col_plan = plan_actions(st_col_full, config=cfg, now_ts=now_ts)
            p0_col = [a for a in col_plan if a.kind == "ESCAPE_FLIGHT" and a.priority == "P0" and a.planet_id == 12472]
            assert len(p0_col) == 1 and p0_col[0].executable_now is True
            apply_fleet_slot_holds(bridge.ctx, st_col_full, p0_col, cfg=cfg)
            # Repeat call for same alert dedupes to 1 row.
            apply_fleet_slot_holds(bridge.ctx, st_col_full, p0_col, cfg=cfg)
            evs = [e for e in bridge.ctx.db.get_runtime_events(limit=20) if e.get("kind") == "escape_blocked_no_slot"]
            assert len(evs) == 1
            det = evs[0].get("details")
            assert isinstance(det, dict)
            assert det["planet_id"] == 12472
            assert det["planet_coords"] == "02:380:08"
            assert det["slots_used"] == 11 and det["slots_max"] == 11
            assert det["seconds_to_impact"] == 720.0
            assert det["stage"] == "plan"

            # Distinct second alert failing at execute stage ALSO emits `escape_blocked_no_slot` (`stage="execute"`).
            atk_col2 = replace(atk_col, row_id=803, remaining_seconds=480.0, arrival_ts=now_ts + 480.0)
            st_col_full2 = replace(st_col_full, fleet_alerts=(atk_col2,))
            fail_res = ExecutionResult(
                executed=False,
                dry_run=False,
                action=p0_col[0],
                message="Aborted: no free fleet slot on [02:380:08] (11/11 in flight).",
            )
            apply_fleet_and_target_block_effects(
                bridge.ctx, bridge.state_cache, ExecutionHooks(), st_col_full2, fail_res
            )
            evs2 = [e for e in bridge.ctx.db.get_runtime_events(limit=20) if e.get("kind") == "escape_blocked_no_slot"]
            assert len(evs2) == 2
            stages = {e["details"]["stage"] for e in evs2 if isinstance(e.get("details"), dict)}
            assert stages == {"plan", "execute"}
        finally:
            bridge.close()


def test_colony_escape_slot_reserve_holds_all_missions_allows_p0_and_zero_fallback() -> None:
    from backend.runtime.bridge._exec_preflight import check_fleet_origin_slots_preflight
    from backend.runtime.bridge._ledgers_fleet import apply_fleet_slot_holds

    now_ts = _BASE_TS + 5_000.0
    hub = _planet(101, "Hub", "02:380:12", b8=12, b10=13, ships={"s16": 5})  # phys=14
    col = _planet(102, "Col", "02:380:08", b8=0, b10=10, ships={"s1": 10, "s8": 1, "s10": 5, "s11": 5, "s16": 2})
    tiny = _planet(103, "Tiny", "02:380:09", b8=0, b10=0, ships={"s10": 2})  # phys=1 (<2 -> never reduced to 0)
    assert effective_non_escape_slots(1, tiny) == 1

    col_flights_10 = tuple(
        QueueJob(
            category="fleet", name=f"Recycle -> 02:381:{i:02d}", remaining_seconds=600.0, origin_coords="02:380:08"
        )
        for i in range(1, 11)
    )
    st_base = replace(
        _state((hub, col, tiny), active_planet_id=102, active_queues=col_flights_10, timestamp=now_ts),
        raid_stats={"fleet_slot_limits": {"101": 14, "102": 11, "103": 1}},
    )
    cfg = StrategyConfig(allow_fleetsave=True, allow_transport=True, allow_colonize=True, allow_raids=True)

    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix="esc_slot", from_template=True)
    with tempfile.TemporaryDirectory(prefix="si_esc_slot_") as td:
        bridge = GameApiBridge(debug_port=0, db_path=dsn, log_dir=Path(td))
        try:
            bridge.ctx.strategy_config = cfg
            bridge.ctx.observed_fleet_slot_base_offset = 0
            bridge.ctx.observed_fleet_slots_by_pid = {101: (14, 14), 102: (10, 11), 103: (0, 1)}
            bridge.ctx.last_state = st_base

            mission_samples = [
                PlannedAction(
                    "P2",
                    "ATTACK",
                    102,
                    "02:380:08",
                    target_name="Attack [02:381:01] Spacia",
                    reason="Raid",
                    executable_now=True,
                ),
                PlannedAction(
                    "P2",
                    "RECYCLE",
                    102,
                    "02:380:08",
                    target_name="Recycle [02:381:02]",
                    reason="Harvest",
                    executable_now=True,
                ),
                PlannedAction(
                    "P1",
                    "SPY",
                    102,
                    "02:380:08",
                    target_name="Spy [02:381:03]",
                    reason="Probe",
                    executable_now=True,
                ),
                PlannedAction(
                    "P2",
                    "TRANSPORT",
                    102,
                    "02:380:08",
                    target_name="Transport [02:380:12]",
                    reason="Convoy",
                    executable_now=True,
                ),
                PlannedAction(
                    "P1",
                    "STATION",
                    102,
                    "02:380:08",
                    target_name="Station [02:380:12]",
                    reason="Relocate",
                    executable_now=True,
                ),
                PlannedAction(
                    "P1",
                    "COLONIZE",
                    102,
                    "02:380:08",
                    target_name="Colonize [02:381:04]",
                    reason="Expand",
                    executable_now=True,
                ),
                PlannedAction(
                    "P1",
                    "ALIEN_ATTACK",
                    102,
                    "02:380:08",
                    target_name="g=2,s=381",
                    reason="Alien wave",
                    executable_now=True,
                ),
                PlannedAction(
                    "P1",
                    "ESCAPE_FLIGHT",
                    102,
                    "02:380:08",
                    target_name="Escape -> [02:380:12]",
                    reason=f"Save starbases {STANDING_SAVE_MARKER} [Fleet: 2x s16]",
                    executable_now=True,
                ),
            ]
            held = apply_fleet_slot_holds(bridge.ctx, st_base, mission_samples, cfg=cfg)
            for act_held in held:
                assert act_held.executable_now is False
                assert (
                    "reserved for p0 escape" in act_held.reason.lower()
                    or "reserved for starbase escape" in act_held.reason.lower()
                )
            for raw_act in mission_samples:
                cmd = "escape_flight" if raw_act.kind == "ESCAPE_FLIGHT" else raw_act.kind.lower()
                abort = check_fleet_origin_slots_preflight(
                    bridge.ctx, cmd, st_base, raw_act, serialize_action_fn=lambda a, _s=None: {}
                )
                assert abort is not None and "reserved for" in str(abort.get("message") or "").lower()

            # P0 hostile escape DOES take the reserved 11th slot!
            atk_col = FleetAlert(
                mission="ATTACK",
                hostile=True,
                attacker="Raider",
                summary="Enemy Attack -> [02:380:08]",
                target_coords="02:380:08",
                remaining_seconds=600.0,
                arrival_ts=now_ts + 600.0,
                row_id=901,
                source="fadata",
            )
            st_atk = replace(st_base, fleet_alerts=(atk_col,))
            p0_esc = next(
                a
                for a in plan_actions(st_atk, config=cfg, now_ts=now_ts)
                if a.kind == "ESCAPE_FLIGHT" and a.priority == "P0"
            )
            assert p0_esc.executable_now is True
            assert apply_fleet_slot_holds(bridge.ctx, st_atk, [p0_esc], cfg=cfg)[0].executable_now is True
            assert (
                check_fleet_origin_slots_preflight(
                    bridge.ctx, "escape_flight", st_atk, p0_esc, serialize_action_fn=lambda a, _s=None: {}
                )
                is None
            )

            # Setting colony_escape_reserved_slots=0 restores 11/11 on non-starbase colony while Hub retains 1.
            col_no_sb = replace(col, ships={"s1": 10, "s10": 5, "s11": 5})
            st_no_sb = replace(st_base, planets=(hub, col_no_sb, tiny))
            cfg_zero = replace(cfg, colony_escape_reserved_slots=0, reserved_spy_slots=0)
            bridge.ctx.strategy_config = cfg_zero
            raid_col = PlannedAction(
                "P2",
                "ATTACK",
                102,
                "02:380:08",
                target_name="Attack [02:381:01] Spacia",
                reason="Raid",
                executable_now=True,
            )
            assert apply_fleet_slot_holds(bridge.ctx, st_no_sb, [raid_col], cfg=cfg_zero)[0].executable_now is True
            assert (
                check_fleet_origin_slots_preflight(
                    bridge.ctx, "attack", st_no_sb, raid_col, serialize_action_fn=lambda a, _s=None: {}
                )
                is None
            )
            assert effective_non_escape_slots(14, hub, state=st_no_sb, colony_reserved=0) == 13
        finally:
            bridge.close()


@pytest.mark.parametrize("shift_seconds", [0.0, _YEAR_SECONDS, -_YEAR_SECONDS])
def test_standing_save_relaunch_holds_non_escape_slot_across_planner_bridge_and_preflight(
    shift_seconds: float,
) -> None:
    now_ts = datetime(2026, 11, 29, 18, 25, 0, tzinfo=timezone.utc).timestamp() + shift_seconds
    hub_away = _planet(
        12476, "Hub", "02:380:12", b8=12, b9=13, b10=14, ships={"s3": 60, "s10": 10, "s11": 25}, spice=500_000
    )
    hub_docked = replace(hub_away, ships={"s16": 6, "s3": 60, "s10": 10, "s11": 25})
    col = _planet(12472, "Col", "02:380:08", b8=0, b9=1, b10=6, ships={"s3": 10})
    other_11 = tuple(
        QueueJob(category="fleet", name=f"Attack -> 02:381:{i:02d}", remaining_seconds=900.0, origin_coords="02:380:12")
        for i in range(1, 12)
    )
    cfg = StrategyConfig(
        allow_fleetsave=True,
        allow_multi_planet=True,
        allow_raids=True,
        allow_transport=True,
        allow_galaxy_scan=True,
        starbase_standing_save_enabled=True,
        starbase_save_round_trip_hours=8.0,
    )

    # 1. >15m out with 0 docked s16: relaunch slot is NOT held (12/14 permits raid/transport/recycle/spy in slot 13).
    ret_20m = QueueJob(
        category="fleet",
        name="Save -> [02:380:08]",
        detail="Returning · 6x Imperial starbase",
        origin_coords="02:380:12",
        finish_ts=now_ts + 1_200.0,
        remaining_seconds=1_200.0,
    )
    st_20m = replace(
        _state((hub_away, col), active_planet_id=12476, active_queues=(*other_11, ret_20m), timestamp=now_ts),
        raid_stats={"fleet_slot_limits": {"12476": 14, "12472": 6}},
    )
    assert standing_save_relaunch_reserved_slots(st_20m, hub_away, cfg, now_ts=now_ts, physical_slots=14) == 0

    # 2. <=15m (840s) before return: slot 13 held across bridge & preflight while 20m was free.
    ret_14m = QueueJob(
        category="fleet",
        name="Escape flight ↩ [02:380:08]",
        detail="Returning · 6x Imperial starbase",
        origin_coords="02:380:12",
        finish_ts=now_ts + 840.0,
        remaining_seconds=840.0,
    )
    st_14m = replace(st_20m, active_queues=(*other_11, ret_14m))
    assert standing_save_relaunch_reserved_slots(st_14m, hub_away, cfg, now_ts=now_ts, physical_slots=14) == 1

    # 3. 2/2 standing saves already out (>15m) + newly built s16 docked: slot 13 NOT held yet until <=15m out!
    two_far_saves = (
        QueueJob(
            category="fleet",
            name="Save -> [02:380:08]",
            detail="Outbound · 6x Imperial starbase",
            origin_coords="02:380:12",
            finish_ts=now_ts - 5_000.0,
            return_finish_ts=now_ts + 15_000.0,
        ),
        QueueJob(
            category="fleet",
            name="Save -> [02:380:08]",
            detail="Outbound · 90x Imperial starbase",
            origin_coords="02:380:12",
            finish_ts=now_ts - 4_000.0,
            return_finish_ts=now_ts + 16_000.0,
        ),
    )
    st_2of2_far = replace(
        _state(
            (hub_docked, col), active_planet_id=12476, active_queues=(*other_11[:10], *two_far_saves), timestamp=now_ts
        ),
        raid_stats={"fleet_slot_limits": {"12476": 14, "12472": 6}},
    )
    assert standing_save_relaunch_reserved_slots(st_2of2_far, hub_docked, cfg, now_ts=now_ts, physical_slots=14) == 0

    # 4. Docked 6x s16 waiting on save (NTF-0197 shape, 12/14 busy): non-save missions hold, standing save & P0 pass!
    flights_12 = (
        *other_11,
        QueueJob(category="fleet", name="Attack -> 02:381:12", remaining_seconds=900.0, origin_coords="02:380:12"),
    )
    st_docked_12 = replace(
        _state((hub_docked, col), active_planet_id=12476, active_queues=flights_12, timestamp=now_ts),
        raid_stats={"fleet_slot_limits": {"12476": 14, "12472": 6}},
    )
    assert standing_save_relaunch_reserved_slots(st_docked_12, hub_docked, cfg, now_ts=now_ts, physical_slots=14) == 1

    # 5. Once relaunch departs (docked=0, save returning >15m), slot 13 opens again.
    st_relaunched_12 = replace(
        _state((hub_away, col), active_planet_id=12476, active_queues=(*other_11, two_far_saves[0]), timestamp=now_ts),
        raid_stats={"fleet_slot_limits": {"12476": 14, "12472": 6}},
    )
    assert standing_save_relaunch_reserved_slots(st_relaunched_12, hub_away, cfg, now_ts=now_ts, physical_slots=14) == 0

    samples = [
        PlannedAction("P2", "ATTACK", 12476, "02:380:12", target_name="02:381:30", reason="Raid", executable_now=True),
        PlannedAction(
            "P2",
            "ATTACK",
            12476,
            "02:380:12",
            target_name="02:381:31",
            reason="[Large raid] 20x s3 (500,000 res/h)",
            executable_now=True,
        ),
        PlannedAction(
            "P2",
            "RECYCLE",
            12476,
            "02:380:12",
            target_name="Rubble -> 02:381:32",
            reason="Harvest",
            executable_now=True,
        ),
        PlannedAction(
            "P1",
            "TRANSPORT",
            12476,
            "02:380:12",
            target_id=12472,
            target_name="Transport -> 02:380:08",
            reason="Loan",
            executable_now=True,
        ),
        PlannedAction(
            "P2",
            "STATION",
            12476,
            "02:380:12",
            target_id=12472,
            target_name="Station -> 02:380:08",
            reason="Redeploy",
            executable_now=True,
        ),
        PlannedAction("P1", "SPY", 12476, "02:380:12", target_name="Spy 02:381:33", reason="Scan", executable_now=True),
        PlannedAction(
            "P1",
            "ESCAPE_FLIGHT",
            12476,
            "02:380:12",
            target_id=12472,
            target_name="Save -> 02:380:08 [6x s16 @ 100%]",
            reason=f"Standing starbase save: 6x Imperial starbase {STANDING_SAVE_MARKER} [Ships: 6x s16]",
            executable_now=True,
        ),
    ]

    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix="sb_relaunch_hold", from_template=True)
    with tempfile.TemporaryDirectory(prefix="si_relaunch_") as td:
        bridge = GameApiBridge(debug_port=0, db_path=dsn, log_dir=Path(td))
        try:
            bridge.ctx.strategy_config = cfg
            bridge.ctx.observed_fleet_slot_base_offset = 0
            bridge.ctx.observed_fleet_slots_by_pid = {12476: (14, 14), 12472: (6, 6)}

            # At 20m out (0 docked): non-save missions are permitted in slot 13.
            held_20m = apply_fleet_slot_holds(bridge.ctx, st_20m, samples[:-1], cfg=cfg)
            assert any(a.executable_now for a in held_20m if a.kind != "ESCAPE_FLIGHT")

            # At 14m before return (0 docked, EVEN WITHOUT standing_save action emitted yet!): ALL non-save held!
            held_14m = apply_fleet_slot_holds(bridge.ctx, st_14m, samples[:-1], cfg=cfg)
            for act in held_14m:
                assert act.executable_now is False
                assert STANDING_SAVE_RELAUNCH_HOLD_MARKER in act.reason.lower()
                cmd = act.kind.lower()
                abort = check_fleet_origin_slots_preflight(
                    bridge.ctx,
                    cmd,
                    st_14m,
                    replace(act, executable_now=True),
                    serialize_action_fn=lambda a, _s=None: {},
                )
                assert (
                    abort is not None and STANDING_SAVE_RELAUNCH_HOLD_MARKER in str(abort.get("message") or "").lower()
                )

            # While 6x s16 sit docked at 12/14: all non-save held (both bridge & preflight), standing save PASSES!
            held_docked = apply_fleet_slot_holds(bridge.ctx, st_docked_12, samples, cfg=cfg)
            assert [a.executable_now for a in held_docked] == [False, False, False, False, False, False, True]
            eval_sample = build_plan_eval_sample(
                st_docked_12, held_docked, fleet_slot_limits={12476: 14, 12472: 6}, config=cfg, now_ts=now_ts
            )
            by_kind = eval_sample["empire"]["fleet_actions"]["by_kind"]
            for kind_k in ("ATTACK", "RECYCLE", "TRANSPORT", "STATION", "SPY"):
                assert STANDING_SAVE_RELAUNCH_HOLD_MARKER in (by_kind[kind_k].get("holds") or {})

            # Full planner verification at 12/14 with rich targets + transport/harvest/spy demand:
            st_plan_14m = replace(
                st_14m,
                planets=(replace(hub_away, resources=Resources(40_000_000, 40_000_000, 40_000_000, 500_000)), col),
                raid_targets=(
                    {
                        "coords": "02:381:50",
                        "owner": "InactiveA",
                        "planet_name": "ScoutA",
                        "status_color": "yellow",
                        "last_scanned_ts": now_ts - 60.0,
                    },
                    {
                        "coords": "02:381:51",
                        "owner": "InactiveB",
                        "planet_name": "LootB",
                        "status_color": "yellow",
                        "last_scanned_ts": now_ts - 60.0,
                        "last_spied_ts": now_ts - 60.0,
                        "has_spy_intel": True,
                        "resources": {"pig_iron": 500_000, "metal": 500_000, "kryptonite": 500_000, "spice": 100_000},
                        "fleet": {},
                        "defense": {},
                    },
                    {
                        "coords": "02:381:52",
                        "has_debris": True,
                        "debris": {"pig_iron": 500_000, "metal": 500_000, "kryptonite": 500_000, "spice": 0},
                    },
                ),
            )
            planned_14m = plan_actions(st_plan_14m, config=cfg, now_ts=now_ts)
            hub_ready_14m = [
                a
                for a in planned_14m
                if a.planet_id == 12476
                and a.kind in ("ATTACK", "RECYCLE", "TRANSPORT", "STATION", "COLONIZE", "SPY")
                and a.executable_now
            ]
            assert hub_ready_14m == []
            held_14m_plan = [
                a
                for a in planned_14m
                if a.planet_id == 12476
                and not a.executable_now
                and STANDING_SAVE_RELAUNCH_HOLD_MARKER in a.reason.lower()
            ]
            assert any(a.kind == "ATTACK" for a in held_14m_plan)
            assert any(a.kind == "RECYCLE" for a in held_14m_plan)
            assert any(a.kind == "SPY" for a in held_14m_plan)
            assert (
                check_fleet_origin_slots_preflight(
                    bridge.ctx, "escape_flight", st_docked_12, samples[-1], serialize_action_fn=lambda a, _s=None: {}
                )
                is None
            )

            # Once relaunched into slot 13 (>15m, docked=0): at 12/14 slot 13 is free again!
            held_rel = apply_fleet_slot_holds(bridge.ctx, st_relaunched_12, samples[:-1], cfg=cfg)
            assert any(a.executable_now for a in held_rel)

            # Permanent P0 escape slot invariant at 13/14: standing save STILL blocked, P0 escape STILL runs!
            st_docked_13 = replace(
                st_docked_12,
                active_queues=(
                    *flights_12,
                    samples_q := QueueJob(
                        category="fleet", name="Attack -> 02:381:13", remaining_seconds=900.0, origin_coords="02:380:12"
                    ),
                ),
            )
            del samples_q
            p0_esc = PlannedAction(
                "P0",
                "ESCAPE_FLIGHT",
                12476,
                "02:380:12",
                target_id=12472,
                target_name="Save -> 02:380:08",
                reason="Attack",
                executable_now=True,
            )
            held_13 = apply_fleet_slot_holds(bridge.ctx, st_docked_13, [samples[-1], p0_esc], cfg=cfg)
            assert [a.executable_now for a in held_13] == [False, True]
            assert "reserved for starbase escape" in held_13[0].reason.lower()
            abort_save_13 = check_fleet_origin_slots_preflight(
                bridge.ctx, "escape_flight", st_docked_13, samples[-1], serialize_action_fn=lambda a, _s=None: {}
            )
            assert (
                abort_save_13 is not None
                and "reserved for starbase escape" in str(abort_save_13.get("message") or "").lower()
            )
            assert (
                check_fleet_origin_slots_preflight(
                    bridge.ctx, "escape_flight", st_docked_13, p0_esc, serialize_action_fn=lambda a, _s=None: {}
                )
                is None
            )
        finally:
            bridge.close()
