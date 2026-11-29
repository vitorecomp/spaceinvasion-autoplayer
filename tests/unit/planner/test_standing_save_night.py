"""Unit tests for night-lull and operator-quiet standing starbase saves (`night-save`)."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

from backend.core._standing_save_night import (
    choose_standing_save_night_decision,
    effective_night_save_windows,
)
from backend.core._standing_save_sync import choose_standing_save_sync_decision
from backend.core.config import StrategyConfig
from backend.core.model import (
    EnergyBalance,
    FleetAlert,
    GameState,
    PlanetState,
    QueueJob,
    Resources,
)
from backend.core.quiet_hours import (
    is_in_night_save_window,
    is_timestamp_in_utc_windows,
    merged_utc_minute_intervals,
)
from backend.core.save_cargo import parse_save_reserve_note, parse_save_rt_note
from backend.core.standing_save import (
    is_standing_save_action,
    parse_escape_speed_note,
    pick_nearest_own_save_target,
)
from backend.planner._save_cargo import attach_save_cargo_reserves
from backend.planner._standing_save import plan_standing_starbase_save_actions
from backend.planner.heuristics import plan_actions


def _ts(hour: int, minute: int = 0, second: int = 0, *, day: int = 29) -> float:
    return datetime(2026, 11, day, hour, minute, second, tzinfo=timezone.utc).timestamp()


def _hub(*, ships: dict[str, int] | None = None, resources: Resources | None = None) -> PlanetState:
    return PlanetState(
        planet_id=12476,
        name="Hub",
        coords="02:380:12",
        planet_type="normal",
        temperature=20,
        fields_used=160,
        fields_max=300,
        resources=resources or Resources(5_000_000, 15_000_000, 10_000_000, 3_000_000),
        storage=Resources(100_000_000, 100_000_000, 100_000_000, 100_000_000),
        energy=EnergyBalance(produced=25_000, used=15_000),
        buildings={"b1": 28, "b2": 26, "b3": 24, "b4": 22, "b5": 27, "b7": 10, "b8": 12, "b9": 13, "b10": 14},
        ships=dict(ships or {"s16": 90, "s3": 40}),
    )


def _col(pid: int, name: str, coords: str) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        planet_type="normal",
        temperature=25,
        fields_used=110,
        fields_max=300,
        resources=Resources(200_000, 1_500_000, 800_000, 500_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        energy=EnergyBalance(produced=15_000, used=10_000),
        buildings={"b1": 20, "b2": 18, "b3": 16, "b4": 14, "b5": 15, "b9": 10, "b10": 8},
        ships={},
    )


def _state(
    hub: PlanetState,
    *,
    colonies: tuple[PlanetState, ...] | None = None,
    active_queues: tuple[QueueJob, ...] = (),
    fleet_alerts: tuple[FleetAlert, ...] = (),
    now_ts: float,
) -> GameState:
    cols = colonies or (
        _col(12470, "Tier1-TA", "02:380:08"),
        _col(12471, "Tier2-TT", "02:379:04"),
        _col(12472, "Tier3-End", "02:378:08"),
    )
    return GameState(
        universe_id=31,
        user_id=101,
        nickname="Commander",
        active_planet_id=hub.planet_id,
        planets=(hub, *cols),
        researches={"r1": 10, "r2": 10, "r6": 10, "r7": 8, "r14": 6, "r15": 2},
        active_queues=active_queues,
        fleet_alerts=fleet_alerts,
        timestamp=now_ts,
    )


def _cfg(*, rt_hours: float = 8.0, quiet_hours: str = "") -> StrategyConfig:
    return StrategyConfig(
        allow_fleetsave=True,
        allow_multi_planet=True,
        starbase_standing_save_enabled=True,
        starbase_save_round_trip_hours=rt_hours,
        operator_quiet_hours_utc=quiet_hours,
    )


def test_union_window_and_two_hour_lead_boundary() -> None:
    wins = effective_night_save_windows("")
    assert wins == ("23:00-06:00",)
    assert is_in_night_save_window(wins, now_ts=_ts(20, 59, 59)) is False
    assert is_in_night_save_window(wins, now_ts=_ts(21, 0, 0)) is True
    assert is_in_night_save_window(wins, now_ts=_ts(2, 15, 0)) is True
    assert is_in_night_save_window(wins, now_ts=_ts(5, 59, 59)) is True
    assert is_in_night_save_window(wins, now_ts=_ts(6, 0, 0)) is False

    # Operator quiet hours union with 23:00-06:00 merges overlapping/disjoint ranges properly.
    wins_ext = effective_night_save_windows("03:00-13:30")
    assert merged_utc_minute_intervals(wins_ext) == ((1380, 2250),)
    assert is_timestamp_in_utc_windows(wins_ext, ts=_ts(13, 29, 0)) is True
    assert is_timestamp_in_utc_windows(wins_ext, ts=_ts(13, 30, 0)) is False

    wins_day = effective_night_save_windows("14:00-16:00")
    assert merged_utc_minute_intervals(wins_day) == ((840, 960), (1380, 1800))
    assert is_in_night_save_window(wins_day, now_ts=_ts(11, 59, 59)) is False
    assert is_in_night_save_window(wins_day, now_ts=_ts(12, 0, 0)) is True
    assert is_in_night_save_window(wins_day, now_ts=_ts(15, 59, 0)) is True
    assert is_in_night_save_window(wins_day, now_ts=_ts(16, 0, 0)) is False


def test_launch_before_inside_and_near_end_of_night_window() -> None:
    hub = _hub()
    cfg = _cfg(rt_hours=8.0, quiet_hours="")

    # 1) Before lead-in (20:59 UTC): normal selector picks nearest 02:380:08@40% (~8.51h, not night-capped 7.65h).
    t_before = _ts(20, 59, 0)
    acts_before = plan_standing_starbase_save_actions(_state(hub, now_ts=t_before), cfg, now_ts=t_before)
    assert len(acts_before) == 1 and acts_before[0].target_id == 12470
    assert parse_escape_speed_note(acts_before[0].reason) == 40

    # 1b) Early in 2h lead-in (21:05 UTC): no <=8.0h leg clears 06:00Z, so takes max capped leg (7.65h -> 04:44Z) and relaunches at once.
    t_lead_early = _ts(21, 5, 0)
    acts_lead_early = plan_standing_starbase_save_actions(_state(hub, now_ts=t_lead_early), cfg, now_ts=t_lead_early)
    assert len(acts_lead_early) == 1 and acts_lead_early[0].target_id == 12472
    assert parse_escape_speed_note(acts_lead_early[0].reason) == 80
    t_lead_rel = t_lead_early + (parse_save_rt_note(acts_lead_early[0].reason) or 0.0) + 1.0
    acts_lead_rel = plan_standing_starbase_save_actions(_state(hub, now_ts=t_lead_rel), cfg, now_ts=t_lead_rel)
    assert len(acts_lead_rel) == 1 and not is_timestamp_in_utc_windows(
        ("23:00-06:00",), ts=t_lead_rel + (parse_save_rt_note(acts_lead_rel[0].reason) or 0.0)
    )

    # 2) Inside 2h lead-in where 7.65h avoids 23:00-06:00 (22:45 UTC + 7.65h = 06:24 UTC).
    t_lead_avoid = _ts(22, 45, 0)
    acts_lead_avoid = plan_standing_starbase_save_actions(_state(hub, now_ts=t_lead_avoid), cfg, now_ts=t_lead_avoid)
    assert len(acts_lead_avoid) == 1 and acts_lead_avoid[0].target_id == 12472
    assert parse_escape_speed_note(acts_lead_avoid[0].reason) == 80
    rt_lead = parse_save_rt_note(acts_lead_avoid[0].reason) or 0.0
    assert rt_lead <= 8.0 * 3600.0
    assert not is_timestamp_in_utc_windows(("23:00-06:00",), ts=t_lead_avoid + rt_lead)

    # 3) Tonight's replay inside the lull: 23:01 UTC -> 02:378:08 @ 80% (7.65h), returning ~06:40 UTC (not 02:26 UTC!).
    t_night = _ts(23, 1, 0)
    st_night = _state(hub, now_ts=t_night)
    full_night = attach_save_cargo_reserves(st_night, plan_actions(st_night, config=cfg, now_ts=t_night), cfg)
    save_night = next(a for a in full_night if a.kind == "ESCAPE_FLIGHT" and a.planet_id == hub.planet_id)
    assert save_night.target_id == 12472
    assert parse_escape_speed_note(save_night.reason) == 80
    rt_night = parse_save_rt_note(save_night.reason) or 0.0
    assert abs(rt_night - 7.6547 * 3600.0) <= 60.0
    assert not is_timestamp_in_utc_windows(("23:00-06:00",), ts=t_night + rt_night)
    # Normal reserve policy remains intact on night-save legs (surplus packed, not fuel-only).
    assert parse_save_reserve_note(save_night.reason) is not None

    # 4) Near the end of the window (05:30 UTC): takes longest <=8.0h leg clearing 06:00 UTC (7.65h -> 13:09 UTC).
    t_end = _ts(5, 30, 0)
    acts_end = plan_standing_starbase_save_actions(_state(hub, now_ts=t_end), cfg, now_ts=t_end)
    assert len(acts_end) == 1 and acts_end[0].target_id == 12472
    assert parse_escape_speed_note(acts_end[0].reason) == 80
    assert not is_timestamp_in_utc_windows(("23:00-06:00",), ts=t_end + (parse_save_rt_note(acts_end[0].reason) or 0.0))

    # 5) Near end before another quiet window (operator_quiet_hours_utc="12:00-23:00" at 05:30 UTC):
    # avoids 7.65h (13:09Z inside quiet window) and picks the longest leg landing before 12:00 UTC (6.43h -> 11:56Z).
    cfg_dayq = _cfg(rt_hours=8.0, quiet_hours="12:00-23:00")
    acts_dayq = plan_standing_starbase_save_actions(_state(hub, now_ts=t_end), cfg_dayq, now_ts=t_end)
    assert len(acts_dayq) == 1
    rt_dayq = parse_save_rt_note(acts_dayq[0].reason) or 0.0
    assert not is_timestamp_in_utc_windows(("23:00-06:00", "12:00-23:00"), ts=t_end + rt_dayq)
    assert abs(rt_dayq - 6.4261 * 3600.0) <= 60.0

    # 6) Long operator quiet window where no <=8.0h leg reaches end (22:00-14:00 at 23:30 UTC):
    # uses longest <=8.0h leg (7.65h -> 07:09Z) and relaunches immediately on return at 07:09Z (14:48Z > 14:00Z).
    t_long = _ts(23, 30, 0)
    cfg_long = _cfg(rt_hours=8.0, quiet_hours="22:00-14:00")
    acts_long1 = plan_standing_starbase_save_actions(_state(hub, now_ts=t_long), cfg_long, now_ts=t_long)
    assert len(acts_long1) == 1 and parse_escape_speed_note(acts_long1[0].reason) == 80
    assert acts_long1[0].target_id == 12472
    t_relaunch = t_long + (parse_save_rt_note(acts_long1[0].reason) or 0.0) + 1.0
    acts_long2 = plan_standing_starbase_save_actions(_state(hub, now_ts=t_relaunch), cfg_long, now_ts=t_relaunch)
    assert len(acts_long2) == 1 and acts_long2[0].executable_now is True
    rt_long2 = parse_save_rt_note(acts_long2[0].reason) or 0.0
    assert not is_timestamp_in_utc_windows(("23:00-06:00", "22:00-14:00"), ts=t_relaunch + rt_long2)


def test_hostile_alert_on_hub_inside_night_window_preserves_p0_and_watching_safety() -> None:
    hub = _hub(ships={"s16": 90, "s3": 40})
    cfg = _cfg(rt_hours=8.0)
    t_night = _ts(23, 30, 0)

    # 1) Urgent hostile alert inside night window: P0 escape fires on reserved slot (100% + full cargo) and P1 yields.
    urgent_atk = FleetAlert(
        mission="ATTACK",
        hostile=True,
        summary="Enemy Attack -> [02:380:12]",
        target_coords="02:380:12",
        remaining_seconds=600.0,
        arrival_ts=t_night + 600.0,
        row_id=950,
        source="fadata",
    )
    full_urgent = plan_actions(_state(hub, fleet_alerts=(urgent_atk,), now_ts=t_night), config=cfg, now_ts=t_night)
    esc_acts = [a for a in full_urgent if a.kind == "ESCAPE_FLIGHT" and a.planet_id == hub.planet_id]
    assert len(esc_acts) == 1
    assert esc_acts[0].priority == "P0"
    assert esc_acts[0].executable_now is True
    assert not is_standing_save_action(esc_acts[0])

    # 2) Watching hostile alert (>60m out) at night pauses slow multi-colony night-save and keeps emergency slot free.
    watch_atk = replace(urgent_atk, remaining_seconds=7_200.0, arrival_ts=t_night + 7_200.0)
    nearest = pick_nearest_own_save_target(_state(hub, now_ts=t_night), hub)
    assert nearest is not None
    assert (
        choose_standing_save_night_decision(
            _state(hub, fleet_alerts=(watch_atk,), now_ts=t_night),
            hub,
            nearest,
            now_ts=t_night,
        )
        is None
    )
    acts_watch = plan_standing_starbase_save_actions(
        _state(hub, fleet_alerts=(watch_atk,), now_ts=t_night), cfg, now_ts=t_night
    )
    assert len(acts_watch) == 1 and acts_watch[0].target_id == 12470  # stays on nearest, never distant colonies


def test_sync_logic_merges_batches_at_night_and_avoids_check_lull() -> None:
    hub = _hub(ships={"s16": 7})
    cfg = _cfg(rt_hours=8.0)

    # 1) When 90x main launched on night-save 7.65h (23:01Z -> 06:40Z), shipyard batch at 01:49Z (291m left) merges at k=0 onto 06:40Z.
    t_ship = _ts(1, 49, 0, day=30)
    main_night = QueueJob(
        category="fleet",
        name="Escape flight → [02:378:08] Tier3-End",
        remaining_seconds=1_200.0,
        finish_ts=t_ship + 1_200.0,
        return_finish_ts=t_ship + 291.0 * 60.0,
        detail="Outbound · 90x Imperial starbase",
        origin_coords="02:380:12",
    )
    acts_k0 = plan_standing_starbase_save_actions(
        _state(hub, active_queues=(main_night,), now_ts=t_ship), cfg, now_ts=t_ship
    )
    assert len(acts_k0) == 1 and acts_k0[0].executable_now is True
    assert "Sync k=0" in acts_k0[0].reason
    assert abs((parse_save_rt_note(acts_k0[0].reason) or 0.0) - 291.61 * 60.0) <= 60.0

    # 2) At 00:00Z with main returning at 02:25Z (145m left), k=1 picks 02:378:08@100% (returns 06:07Z, outside 23:00-06:00Z!)
    # and when main lands at 02:25Z, main closes k=0 via 02:380:08@90% (06:12Z, ALSO outside window!).
    t_zero = _ts(0, 0, 0, day=30)
    main_145 = QueueJob(
        category="fleet",
        name="Escape flight → [02:380:08] Tier1-TA",
        remaining_seconds=1_200.0,
        finish_ts=t_zero + 1_200.0,
        return_finish_ts=t_zero + 145.0 * 60.0,
        detail="Outbound · 90x Imperial starbase",
        origin_coords="02:380:12",
    )
    acts_k1 = plan_standing_starbase_save_actions(
        _state(hub, active_queues=(main_145,), now_ts=t_zero), cfg, now_ts=t_zero
    )
    assert len(acts_k1) == 1 and acts_k1[0].executable_now is True
    assert acts_k1[0].target_id == 12472 and parse_escape_speed_note(acts_k1[0].reason) == 100
    rt_new = parse_save_rt_note(acts_k1[0].reason) or 0.0
    assert not is_timestamp_in_utc_windows(("23:00-06:00",), ts=t_zero + rt_new)

    t_land = t_zero + 145.0 * 60.0
    rem_other = rt_new - 145.0 * 60.0
    in_flight_new = QueueJob(
        category="fleet",
        name="Escape flight → [02:378:08] Tier3-End",
        remaining_seconds=max(0.0, rt_new / 2.0 - 145.0 * 60.0),
        finish_ts=t_zero + rt_new / 2.0,
        return_finish_ts=t_zero + rt_new,
        detail="Outbound · 7x Imperial starbase",
        origin_coords="02:380:12",
    )
    acts_main = plan_standing_starbase_save_actions(
        _state(_hub(ships={"s16": 90}), active_queues=(in_flight_new,), now_ts=t_land), cfg, now_ts=t_land
    )
    assert len(acts_main) == 1 and acts_main[0].target_id == 12470
    assert parse_escape_speed_note(acts_main[0].reason) == 90
    assert not is_timestamp_in_utc_windows(
        ("23:00-06:00",), ts=t_land + (parse_save_rt_note(acts_main[0].reason) or 0.0)
    )
    assert abs((parse_save_rt_note(acts_main[0].reason) or 0.0) - rem_other) <= 600.0

    # 3) Sweep ALL 194 phases at 23:01Z & 00:00Z under night window: zero unmerged phases, zero legs >8.0h.
    st_base = _state(hub, now_ts=t_zero)
    nearest = pick_nearest_own_save_target(st_base, hub)
    assert nearest is not None
    for night_ts in (_ts(23, 1, 0), t_zero):
        for rem_m in range(11, 205):
            t_main, t_new, sim_now = float(rem_m * 60), 0.0, night_ts
            dec = choose_standing_save_sync_decision(
                st_base,
                hub,
                nearest,
                main_remaining_seconds=t_main,
                docked_s16_count=7,
                in_flight_s16_count=90,
                warp_level=10,
                max_rt_hours=8.0,
                now_ts=sim_now,
            )
            assert dec.est_rt_seconds <= 8.0 * 3600.0
            t_new = dec.est_rt_seconds
            merged = abs(t_new - t_main) <= 600.0
            for _step in range(2, 6):
                if merged:
                    break
                nxt = min(t_main, t_new)
                rem = abs(t_main - t_new)
                if rem <= 600.0:
                    merged = True
                    break
                step_dec = choose_standing_save_sync_decision(
                    st_base,
                    hub,
                    nearest,
                    main_remaining_seconds=rem,
                    docked_s16_count=90 if t_main <= t_new else 7,
                    in_flight_s16_count=7 if t_main <= t_new else 90,
                    warp_level=10,
                    max_rt_hours=8.0,
                    now_ts=night_ts + nxt,
                )
                assert step_dec.est_rt_seconds <= 8.0 * 3600.0
                if t_main <= t_new:
                    t_main += step_dec.est_rt_seconds
                else:
                    t_new += step_dec.est_rt_seconds
                merged = abs(t_main - t_new) <= 600.0
            assert merged, f"night sync did not converge for rem_m={rem_m} at {night_ts}"


def test_unsynced_in_flight_falls_through_to_night_save_while_daytime_keeps_100_fallback() -> None:
    cols_1392 = (
        _col(12472, "#TA Planet", "02:380:08"),
        _col(12452, "#TC Planet", "02:379:04"),
        _col(12436, "Colony", "02:378:04"),
    )
    cfg_live = _cfg(rt_hours=8.0, quiet_hours="03:00-13:30")

    # 1) Snap 1392 replay at 21:05 UTC: outbound 97x leg1 has return_finish_ts=None (live faData).
    # Instead of returning sync fallback 100% (3h24m -> 00:29Z), falls through to night-save (7h39m @ 80%).
    t_2105 = _ts(21, 5, 0)
    outbound_97 = QueueJob(
        category="fleet",
        name="Escape flight → [02:380:08] #TA Planet",
        detail="Outbound · 97 Imperial starbase",
        remaining_seconds=1_800.0,
        finish_ts=t_2105 + 1_800.0,
        return_finish_ts=None,
        origin_coords="02:380:12",
    )
    st_2105 = _state(_hub(ships={"s16": 5}), colonies=cols_1392, active_queues=(outbound_97,), now_ts=t_2105)
    acts_2105 = plan_standing_starbase_save_actions(st_2105, cfg_live, now_ts=t_2105)
    assert len(acts_2105) == 1 and acts_2105[0].executable_now is True
    assert acts_2105[0].target_id == 12436 and parse_escape_speed_note(acts_2105[0].reason) == 80
    assert "night lull hold" in acts_2105[0].reason.lower()
    rt_2105 = parse_save_rt_note(acts_2105[0].reason) or 0.0
    assert abs(rt_2105 - 27_557.0) <= 60.0

    # 2) At 22:48 UTC when 98x s16 dock while 4x s16 returns at 02:19 UTC inside 23:00-06:00:
    # declines lull-unsafe k=0 merge (02:12 UTC) and sends 98x via night-save (06:27 UTC, outside 23:00-06:00).
    t_2248 = _ts(22, 48, 0)
    ret_4_ts = _ts(2, 19, 12, day=30)
    ret_4 = QueueJob(
        category="fleet",
        name="Escape flight ↩ [02:380:08] #TA Planet",
        detail="Returning · 4 Imperial starbase",
        remaining_seconds=ret_4_ts - t_2248,
        finish_ts=ret_4_ts,
        origin_coords="02:380:12",
    )
    st_2248 = _state(_hub(ships={"s16": 98}), colonies=cols_1392, active_queues=(ret_4,), now_ts=t_2248)
    acts_2248 = plan_standing_starbase_save_actions(st_2248, cfg_live, now_ts=t_2248)
    assert len(acts_2248) == 1 and acts_2248[0].executable_now is True
    assert acts_2248[0].target_id == 12436 and parse_escape_speed_note(acts_2248[0].reason) == 80
    rt_2248 = parse_save_rt_note(acts_2248[0].reason) or 0.0
    assert not is_timestamp_in_utc_windows(("23:00-06:00",), ts=t_2248 + rt_2248)

    # When night-save clears quiet_hours="" too (22:48 UTC -> 06:27 UTC), k=0 inside 23:00-06:00 is still declined.
    acts_2248_plain = plan_standing_starbase_save_actions(st_2248, _cfg(rt_hours=8.0), now_ts=t_2248)
    assert acts_2248_plain[0].target_id == 12436
    assert not is_timestamp_in_utc_windows(
        ("23:00-06:00",), ts=t_2248 + (parse_save_rt_note(acts_2248_plain[0].reason) or 0.0)
    )

    # 3) Contrast daytime (14:00 UTC): missing return_finish_ts preserves explicit 100% nearest fallback.
    t_day = _ts(14, 0, 0)
    st_day = _state(
        _hub(ships={"s16": 5}),
        colonies=cols_1392,
        active_queues=(replace(outbound_97, finish_ts=t_day + 1_800.0),),
        now_ts=t_day,
    )
    acts_day = plan_standing_starbase_save_actions(st_day, cfg_live, now_ts=t_day)
    assert len(acts_day) == 1 and acts_day[0].target_id == 12472 and parse_escape_speed_note(acts_day[0].reason) == 100
