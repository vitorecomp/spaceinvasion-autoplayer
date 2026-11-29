"""Unit tests for phase-synchronized standing Imperial starbase saves (`standing-save-sync`)."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

from bs4 import BeautifulSoup
import pytest

from backend.core._standing_save_sync import (
    STANDING_SAVE_SYNC_FUEL_ONLY_MARKER,
    choose_standing_save_sync_decision,
    is_standing_save_sync_fuel_only_reason,
)
from backend.core.config import StrategyConfig
from backend.core.model import (
    EnergyBalance,
    FleetAlert,
    GameState,
    PlanetState,
    PlannedAction,
    QueueJob,
    Resources,
    UnitOffer,
    game_state_from_dict,
    game_state_to_dict,
)
from backend.core.save_cargo import parse_save_reserve_note, parse_save_rt_note
from backend.core.standing_save import (
    estimate_starbase_round_trip_seconds,
    parse_escape_ships_note,
    parse_escape_speed_note,
    pick_nearest_own_save_target,
)
from backend.parsing import parse_home_metadata
from backend.planner._save_cargo import attach_save_cargo_reserves
from backend.planner._standing_save import plan_standing_starbase_save_actions
from backend.planner.heuristics import plan_actions
from backend.session.executor._fleet_step2_escape import plan_escape_step2_cargo

_BASE_TS: float = datetime(2026, 11, 29, 14, 0, 0, tzinfo=timezone.utc).timestamp()


def _hub(
    *,
    ships: dict[str, int] | None = None,
    resources: Resources | None = None,
    b9: int = 13,
    b10: int = 14,
) -> PlanetState:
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
        buildings={"b1": 28, "b2": 26, "b3": 24, "b4": 22, "b5": 27, "b7": 10, "b8": 12, "b9": b9, "b10": b10},
        ships=dict(ships or {}),
        ship_offers=(
            UnitOffer(
                unit_type="ship",
                unit_id=16,
                name="Imperial starbase",
                owned=int((ships or {}).get("s16", 0)),
                cost=Resources(pig_iron=0, metal=3_000_000, kryptonite=2_000_000, spice=500_000),
                can_build=True,
                input_name="ship16",
            ),
        ),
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
    now_ts: float = _BASE_TS,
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


def _paired_save_job(
    *,
    ships_qty: int = 90,
    dest_coords: str = "02:380:08",
    out_rem_s: float = 2_000.0,
    ret_rem_s: float = 8_700.0,
    now_ts: float = _BASE_TS,
) -> QueueJob:
    return QueueJob(
        category="fleet",
        name=f"Escape flight → [{dest_coords}] Col",
        remaining_seconds=out_rem_s,
        finish_ts=round(now_ts + out_rem_s, 3),
        return_finish_ts=round(now_ts + ret_rem_s, 3),
        detail=f"Outbound · {ships_qty}x Imperial starbase",
        origin_coords="02:380:12",
    )


def test_fadata_pairing_preserves_exact_return_finish_ts_and_roundtrips_codec() -> None:
    html = (
        "<script>var faData = ["
        '{"title":"Own fleets","fleets":['
        '{"id":801,"a":"SAVE","start":"[02:380:12] Hub","dest":"[02:380:08] TA","return":false,"t":3200,"tt":"90x Imperial starbase"},'
        '{"id":802,"a":"SAVE","start":"[02:380:12] Hub","dest":"[02:380:08] TA","return":true,"t":15447,"tt":"90x Imperial starbase"}'
        "]}"
        "];</script>"
    )
    _pid, _spd, _nb, queues, _alerts = parse_home_metadata(html, origin_coords="02:380:12", now_ts=_BASE_TS)
    assert len(queues) == 1
    assert queues[0].finish_ts == pytest.approx(_BASE_TS + 3200.0)
    assert queues[0].return_finish_ts == pytest.approx(_BASE_TS + 15447.0)

    rt_state = game_state_from_dict(game_state_to_dict(_state(_hub(), active_queues=queues)))
    assert len(rt_state.active_queues) == 1
    assert rt_state.active_queues[0].return_finish_ts == pytest.approx(_BASE_TS + 15447.0)


def test_split_from_shipyard_batch_prefers_k0_then_k1_under_cap_and_converges_all_194_phases() -> None:
    hub = _hub(ships={"s16": 7})
    st_base = _state(hub)
    cfg = _cfg(rt_hours=8.0)
    nearest = pick_nearest_own_save_target(st_base, hub)
    assert nearest is not None

    # 1) When k=0 can reach <=2 min with leg <= rem_main (e.g. main running an 8h solo flight at 342m remaining),
    # new batch adapts directly at k=0 and main stays completely untouched.
    main_long = _paired_save_job(ships_qty=90, out_rem_s=2_000.0, ret_rem_s=342.0 * 60.0)
    acts_k0 = plan_standing_starbase_save_actions(_state(hub, active_queues=(main_long,)), cfg, now_ts=_BASE_TS)
    assert len(acts_k0) == 1 and acts_k0[0].executable_now is True
    assert acts_k0[0].target_id == 12470  # 02:380:08
    assert parse_escape_speed_note(acts_k0[0].reason) == 60  # 340.21m <= 342m (within 2m!)
    assert "Sync k=0" in acts_k0[0].reason

    # 2) Real Hub split (main=90x with 145m left; k=0 cannot reach 145m because nearest 100% is 204.12m).
    # Selector picks a bounded <=8.0h k=1 leg for the 7x batch without disturbing main on 02:380:08@100%.
    main_145 = _paired_save_job(ships_qty=90, out_rem_s=1_200.0, ret_rem_s=145.0 * 60.0)
    acts_k1 = plan_standing_starbase_save_actions(_state(hub, active_queues=(main_145,)), cfg, now_ts=_BASE_TS)
    assert len(acts_k1) == 1 and acts_k1[0].executable_now is True
    rt_new = parse_save_rt_note(acts_k1[0].reason) or 0.0
    assert 0.0 < rt_new <= 8.0 * 3600.0
    assert acts_k1[0].target_id == 12471  # 02:379:04 @ 100% = 347.01m (~145m + 204.12m)
    assert parse_escape_speed_note(acts_k1[0].reason) == 100

    # When main lands 145m later while 7x is in flight, main statelessly closes k=0 onto 02:380:08@100%.
    t_land = _BASE_TS + 145.0 * 60.0
    rem_other = rt_new - 145.0 * 60.0
    in_flight_new = _paired_save_job(
        ships_qty=7,
        dest_coords="02:379:04",
        out_rem_s=max(0.0, rt_new / 2.0 - 145.0 * 60.0),
        ret_rem_s=rem_other,
        now_ts=t_land,
    )
    acts_main = plan_standing_starbase_save_actions(
        _state(_hub(ships={"s16": 90}), active_queues=(in_flight_new,), now_ts=t_land), cfg, now_ts=t_land
    )
    assert len(acts_main) == 1 and acts_main[0].executable_now is True
    assert acts_main[0].target_id == nearest.planet_id and parse_escape_speed_note(acts_main[0].reason) == 100
    assert abs((parse_save_rt_note(acts_main[0].reason) or 0.0) - rem_other) <= 600.0

    # 3) Sweep ALL 194 integer phases (rem = 11..204m) under 8.0h cap: zero legs > 8.0h, 0 unmerged!
    unmerged = 0
    for rem_m in range(11, 205):
        t_main = float(rem_m * 60)
        t_new = 0.0
        merged = False
        sim_now = _BASE_TS
        d_first = choose_standing_save_sync_decision(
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
        assert d_first.est_rt_seconds <= 8.0 * 3600.0
        t_new = d_first.est_rt_seconds
        if abs(t_new - t_main) <= 600.0:
            merged = True
        else:
            for _step in range(2, 6):
                nxt = min(t_main, t_new)
                sim_now += nxt - (sim_now - _BASE_TS)
                rem = abs(t_main - t_new)
                if rem <= 600.0:
                    merged = True
                    break
                dock_qty, fly_qty = (90, 7) if t_main <= t_new else (7, 90)
                dec = choose_standing_save_sync_decision(
                    st_base,
                    hub,
                    nearest,
                    main_remaining_seconds=rem,
                    docked_s16_count=dock_qty,
                    in_flight_s16_count=fly_qty,
                    warp_level=10,
                    max_rt_hours=8.0,
                    now_ts=_BASE_TS,
                )
                assert dec.est_rt_seconds <= 8.0 * 3600.0
                if t_main <= t_new:
                    t_main += dec.est_rt_seconds
                else:
                    t_new += dec.est_rt_seconds
                if abs(t_main - t_new) <= 600.0:
                    merged = True
                    break
        if not merged:
            unmerged += 1
    assert unmerged == 0


def test_longer_sync_leg_carries_fuel_only_and_never_delays_hub_starbase_orders() -> None:
    # Hub after lab-jit lands: has Metal + Krypto + Spice ready to spend on s16 orders as Metal arrives.
    ships_map = {"s13": 8, "s14": 4, "s15": 4, "s16": 7}
    hub_raw = _hub(
        ships=ships_map,
        b9=16,
        resources=Resources(pig_iron=2_000_000, metal=15_000_000, kryptonite=10_000_000, spice=5_000_000),
    )
    hub = replace(hub_raw, buildings={**hub_raw.buildings, "b17": 3})
    main_145 = _paired_save_job(ships_qty=90, out_rem_s=1_200.0, ret_rem_s=145.0 * 60.0)
    st = replace(
        _state(hub, active_queues=(main_145,)),
        researches={"r1": 10, "r2": 10, "r6": 10, "r7": 12, "r14": 6, "r15": 2},
        speedup_factor=4.0,
    )
    cfg = replace(_cfg(rt_hours=8.0), max_planets=4, shipyard_targets={"s13": 0, "s14": 0, "s15": 0})

    # Full heuristic plan: standing save syncs onto 02:379:04 (5.78h > normal 3.40h) AND keeps Hub stock untouched.
    acts = plan_actions(st, config=cfg, now_ts=_BASE_TS)
    save_act = next(a for a in acts if a.kind == "ESCAPE_FLIGHT" and a.planet_id == hub.planet_id)
    assert is_standing_save_sync_fuel_only_reason(save_act.reason)
    assert STANDING_SAVE_SYNC_FUEL_ONLY_MARKER in save_act.reason
    assert parse_save_reserve_note(save_act.reason) is None

    # Re-applying attach_save_cargo_reserves (even with replace_existing=True) NEVER attaches a cargo reserve.
    re_acts = attach_save_cargo_reserves(st, acts, cfg, replace_existing=True)
    re_save = next(a for a in re_acts if a.kind == "ESCAPE_FLIGHT" and a.planet_id == hub.planet_id)
    assert parse_save_reserve_note(re_save.reason) is None

    # Executor Step 2 loads ZERO Metal/Kryptonite/Spice beyond flight fuel -> 100% of Hub stock stays for s16 orders!
    send_html = (
        '<html><script>SI_TPL.sendFleet = {"fuel": 1371};</script>'
        '<form id="fleet"><input name="capacity" value="24500000"/></form></html>'
    )
    cargo_plan = plan_escape_step2_cargo(
        st,
        save_act,
        ships_to_send={"s16": 7},
        pack_full=False,
        surplus_reserve=parse_save_reserve_note(save_act.reason),
        send_html=send_html,
        send_soup=BeautifulSoup(send_html, "html.parser"),
        form_css="form#fleet",
    )
    assert cargo_plan.mode == "fuel_only" and cargo_plan.cargo.is_zero()

    # Starbase BUILD_SHIP s16 orders proceed without cargo-lock delay while the synced flight runs.
    ship_orders = [a for a in acts if a.kind == "BUILD_SHIP" and a.planet_id == hub.planet_id and a.target_id == 16]
    assert any(a.executable_now for a in ship_orders)

    # Contrast: a k=0 sync leg not exceeding today's normal round trip still carries normal hub surplus reserve.
    main_204 = _paired_save_job(ships_qty=90, out_rem_s=600.0, ret_rem_s=204.0 * 60.0)
    acts_normal = plan_actions(replace(st, active_queues=(main_204,)), config=cfg, now_ts=_BASE_TS)
    save_normal = next(a for a in acts_normal if a.kind == "ESCAPE_FLIGHT" and a.planet_id == hub.planet_id)
    assert not is_standing_save_sync_fuel_only_reason(save_normal.reason)
    assert parse_save_reserve_note(save_normal.reason) is not None


def test_three_batches_cap_holds_third_batch_until_merge_window_then_consolidates() -> None:
    hub_batch3 = _hub(ships={"s16": 4})
    # Two synchronized batches already airborne targeting ~250m; 3rd shipyard batch holds docked.
    f1 = _paired_save_job(ships_qty=90, out_rem_s=2_000.0, ret_rem_s=250.0 * 60.0)
    f2 = _paired_save_job(ships_qty=7, dest_coords="02:379:04", out_rem_s=2_100.0, ret_rem_s=251.0 * 60.0)
    acts_cap = plan_standing_starbase_save_actions(_state(hub_batch3, active_queues=(f1, f2)), _cfg(), now_ts=_BASE_TS)
    assert len(acts_cap) == 1 and acts_cap[0].executable_now is False
    assert "2/2 standing save slots" in acts_cap[0].reason.lower()

    # When only 1 save remains and is <=10m out, Batch 3 holds to consolidate on relaunch.
    ret_soon = QueueJob(
        category="fleet",
        name="Escape flight ↩ [02:380:08]",
        detail="Returning · 90x Imperial starbase",
        remaining_seconds=300.0,
        finish_ts=_BASE_TS + 300.0,
        origin_coords="02:380:12",
    )
    acts_wait = plan_standing_starbase_save_actions(
        _state(hub_batch3, active_queues=(ret_soon,)), _cfg(), now_ts=_BASE_TS
    )
    assert len(acts_wait) == 1 and acts_wait[0].executable_now is False
    assert "consolidate" in acts_wait[0].reason.lower()

    # Once all 3 batches land (90 + 7 + 4 = 101 s16), one single flight sweeps all 101 starbases.
    acts_merged = plan_standing_starbase_save_actions(_state(_hub(ships={"s16": 101})), _cfg(), now_ts=_BASE_TS)
    assert len(acts_merged) == 1 and acts_merged[0].executable_now is True
    assert parse_escape_ships_note(acts_merged[0].reason) == {"s16": 101}


def test_hostile_alert_on_origin_mid_sync_pauses_sync_preserves_p0_and_excludes_locked_colony() -> None:
    hub = _hub(ships={"s16": 7})
    main_145 = _paired_save_job(ships_qty=90, out_rem_s=1_200.0, ret_rem_s=145.0 * 60.0)
    cfg = _cfg(rt_hours=8.0)

    # Watching attack alert on origin (>60m out, launch_now=False): falls back to 100% nearest (no slow multi-target sync).
    watch_atk = FleetAlert(
        mission="ATTACK",
        hostile=True,
        summary="Enemy Attack -> [02:380:12]",
        target_coords="02:380:12",
        remaining_seconds=7_200.0,
        arrival_ts=_BASE_TS + 7_200.0,
        row_id=901,
        source="fadata",
    )
    acts_watch = plan_standing_starbase_save_actions(
        _state(hub, active_queues=(main_145,), fleet_alerts=(watch_atk,)), cfg, now_ts=_BASE_TS
    )
    assert len(acts_watch) == 1 and acts_watch[0].executable_now is True
    assert acts_watch[0].target_id == 12470 and parse_escape_speed_note(acts_watch[0].reason) == 100
    assert not is_standing_save_sync_fuel_only_reason(acts_watch[0].reason)

    # Urgent attack on origin (<escape_trigger_minutes, launch_now=True): P0 escape fires & P1 save yields.
    urgent_atk = replace(watch_atk, remaining_seconds=600.0, arrival_ts=_BASE_TS + 600.0)
    full_urgent = plan_actions(
        _state(hub, active_queues=(main_145,), fleet_alerts=(urgent_atk,)), config=cfg, now_ts=_BASE_TS
    )
    esc_acts = [a for a in full_urgent if a.kind == "ESCAPE_FLIGHT" and a.planet_id == hub.planet_id]
    assert len(esc_acts) == 1 and esc_acts[0].priority == "P0" and esc_acts[0].executable_now is True

    # Hostile alert on a colony (02:379:04) excludes it from sync targets.
    col_atk = FleetAlert(
        mission="ATTACK",
        hostile=True,
        summary="Enemy Attack -> [02:379:04]",
        target_coords="02:379:04",
        remaining_seconds=3_600.0,
        arrival_ts=_BASE_TS + 3_600.0,
        row_id=902,
        source="fadata",
    )
    acts_col_atk = plan_standing_starbase_save_actions(
        _state(hub, active_queues=(main_145,), fleet_alerts=(col_atk,)), cfg, now_ts=_BASE_TS
    )
    assert len(acts_col_atk) == 1 and acts_col_atk[0].target_id != 12471


def test_quiet_hours_and_missing_return_eta_fallback() -> None:
    hub = _hub(ships={"s16": 7})
    # Quiet window 22:00-06:00 UTC checked at 01:00 UTC -> 5.0h remaining until 06:00 UTC.
    q_now = datetime(2026, 11, 29, 1, 0, 0, tzinfo=timezone.utc).timestamp()
    cfg_q = _cfg(rt_hours=8.0, quiet_hours="22:00-06:00")

    # Main returning in 120m (inside quiet window) -> k=1 prefers merged landing >= 5.0h (after 06:00 UTC).
    main_quiet = _paired_save_job(ships_qty=90, out_rem_s=1_000.0, ret_rem_s=120.0 * 60.0, now_ts=q_now)
    acts_q = plan_standing_starbase_save_actions(
        _state(hub, active_queues=(main_quiet,), now_ts=q_now), cfg_q, now_ts=q_now
    )
    assert len(acts_q) == 1 and acts_q[0].executable_now is True
    rt_q = parse_save_rt_note(acts_q[0].reason) or 0.0
    assert 5.0 * 3600.0 <= rt_q <= 8.0 * 3600.0

    # Missing return ETA on outbound OR returning SAVE -> clean fallback to 100% + nearest colony (no guessing).
    out_missing_eta = QueueJob(
        category="fleet",
        name="Escape flight → [02:380:08]",
        detail="Outbound · 90x Imperial starbase",
        remaining_seconds=1_800.0,
        finish_ts=_BASE_TS + 1_800.0,
        return_finish_ts=None,
        origin_coords="02:380:12",
    )
    ret_missing_eta = QueueJob(
        category="fleet",
        name="Escape flight ↩ [02:380:08]",
        detail="Returning · 90x Imperial starbase",
        remaining_seconds=None,
        finish_ts=None,
        origin_coords="02:380:12",
    )
    for bad_job in (out_missing_eta, ret_missing_eta):
        acts_fb = plan_standing_starbase_save_actions(
            _state(hub, active_queues=(bad_job,)), _cfg(rt_hours=8.0), now_ts=_BASE_TS
        )
        assert len(acts_fb) == 1 and acts_fb[0].executable_now is True
        assert acts_fb[0].target_id == 12470
        assert parse_escape_speed_note(acts_fb[0].reason) == 100
        assert not is_standing_save_sync_fuel_only_reason(acts_fb[0].reason)

    # Tight Spice stock enough only for nearest (1,190) but below distant colony (1,371) stays on nearest cleanly.
    main_145 = _paired_save_job(ships_qty=90, out_rem_s=1_200.0, ret_rem_s=145.0 * 60.0)
    tight_hub = _hub(ships={"s16": 7}, resources=Resources(1_000_000, 1_000_000, 1_000_000, 1_250))
    acts_spice = plan_standing_starbase_save_actions(
        _state(tight_hub, active_queues=(main_145,)), _cfg(rt_hours=8.0), now_ts=_BASE_TS
    )
    assert len(acts_spice) == 1 and acts_spice[0].executable_now is True and acts_spice[0].target_id == 12470
