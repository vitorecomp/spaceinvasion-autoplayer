"""Unit & E2E tests for `night-pad (1)`: pre-window s16 flush and night pad reserve cap."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

from bs4 import BeautifulSoup

from backend.core.config import StrategyConfig
from backend.core.model import (
    EnergyBalance,
    FleetAlert,
    GameState,
    PlanetState,
    QueueJob,
    Resources,
    UnitOffer,
)
from backend.core.save_cargo import (
    NIGHT_SAVE_MAX_RESERVE_STARBASES,
    compute_save_cargo_reserve,
    expected_starbases_during_flight,
    parse_save_reserve_note,
    parse_save_rt_note,
)
from backend.core.standing_save import parse_escape_speed_note
from backend.planner._save_cargo import (
    attach_save_cargo_reserves,
    forecast_starbases_per_hour,
    summarize_hub_pad_reserve,
)
from backend.planner._starbase_horizon import compute_sink_batch_order, should_flush_starbases_to_horizon
from backend.planner.heuristics import plan_actions
from backend.session.executor._fleet_step2_escape import plan_escape_step2_cargo
from tests.e2e.harness import E2ETestHarness, FakeClock, FakeSpaceInvasionServer


def _ts(hour: int, minute: int = 0, second: int = 0, *, day: int = 28) -> float:
    return datetime(2026, 11, day, hour, minute, second, tzinfo=timezone.utc).timestamp()


def _hub(
    *,
    resources: Resources,
    ships: dict[str, int] | None = None,
    fields_used: int = 300,
) -> PlanetState:
    cur_ships = dict(ships if ships is not None else {"s16": 90, "s3": 20})
    return PlanetState(
        planet_id=12476,
        name="#PP Planet",
        coords="02:380:12",
        planet_type="normal",
        temperature=20,
        fields_used=fields_used,
        fields_max=300,
        resources=resources,
        storage=Resources(250_000_000, 250_000_000, 250_000_000, 250_000_000),
        energy=EnergyBalance(produced=25_000, used=15_000),
        buildings={"b1": 28, "b2": 22, "b3": 24, "b4": 22, "b5": 27, "b7": 10, "b8": 12, "b9": 13, "b10": 14, "b17": 2},
        ships=cur_ships,
        ship_offers=(
            UnitOffer(
                unit_type="ship",
                unit_id=16,
                name="Imperial starbase",
                owned=cur_ships.get("s16", 0),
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
        fields_used=300,
        fields_max=300,
        resources=Resources(200_000, 500_000, 500_000, 300_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        energy=EnergyBalance(produced=15_000, used=10_000),
        buildings={"b1": 20, "b2": 12, "b3": 16, "b4": 14, "b5": 15, "b9": 10, "b10": 8},
        ships={"s3": 10},
    )


_FULL_RESEARCHES: dict[str, int] = {
    "r1": 15,
    "r2": 10,
    "r3": 10,
    "r4": 12,
    "r5": 12,
    "r6": 10,
    "r7": 12,
    "r8": 10,
    "r9": 12,
    "r10": 12,
    "r11": 12,
    "r12": 12,
    "r13": 10,
    "r14": 10,
    "r15": 10,
}


def _state(
    hub: PlanetState,
    *,
    active_queues: tuple[QueueJob, ...] = (),
    fleet_alerts: tuple[FleetAlert, ...] = (),
    now_ts: float,
) -> GameState:
    return GameState(
        universe_id=31,
        user_id=101,
        nickname="Commander",
        active_planet_id=hub.planet_id,
        planets=(
            hub,
            _col(12470, "Tier1-TA", "02:380:08"),
            _col(12471, "Tier2-TT", "02:379:04"),
            _col(12472, "Tier3-End", "02:378:08"),
        ),
        researches=dict(_FULL_RESEARCHES),
        speedup_factor=20.0,
        active_queues=active_queues,
        fleet_alerts=fleet_alerts,
        timestamp=now_ts,
    )


def _cfg(*, allow_research: bool = False) -> StrategyConfig:
    return StrategyConfig(
        max_planets=4,
        allow_fleetsave=True,
        allow_multi_planet=True,
        allow_shipyard=True,
        allow_research=allow_research,
        starbase_program_enabled=True,
        starbase_standing_save_enabled=True,
        starbase_sink_enabled=True,
        starbase_save_round_trip_hours=8.0,
        shipyard_targets={"s13": 0, "s14": 0, "s15": 0},
    )


def test_night_reserve_cap_cuts_28nov_post_launch_pad_from_47_6m_to_12m() -> None:
    rate = 55.0139 / 24.0
    rt_night_s = 7.6547 * 3600.0
    assert expected_starbases_during_flight(rate, rt_night_s) == 22
    assert expected_starbases_during_flight(rate, rt_night_s, max_starbases=NIGHT_SAVE_MAX_RESERVE_STARBASES) == 2
    res_night = compute_save_cargo_reserve(
        s16_per_hour=rate,
        flight_seconds=rt_night_s,
        max_working_starbases=NIGHT_SAVE_MAX_RESERVE_STARBASES,
    )
    assert res_night == Resources(pig_iron=0, metal=6_000_000, kryptonite=4_000_000, spice=1_500_000)

    # Exact 28 Nov 23:01Z pad leftover (47.62M: 494k P, 21.60M M, 20.00M K, 5.50M S) when b9 queue already covers horizon.
    t_night = _ts(23, 1, 0)
    full_q = QueueJob(
        category="shipyard",
        name="Weapons factory",
        detail="28x Imperial starbase",
        remaining_seconds=12.5 * 3600.0,
        origin_coords="02:380:12",
    )
    hub_nov28 = _hub(resources=Resources(494_200, 21_600_000, 20_000_000, 5_500_000))
    st = _state(hub_nov28, active_queues=(full_q,), now_ts=t_night)
    save_act = next(
        a
        for a in attach_save_cargo_reserves(
            st,
            plan_actions(st, config=_cfg(), now_ts=t_night),
            _cfg(),
            now_ts=t_night,
        )
        if a.kind == "ESCAPE_FLIGHT" and a.planet_id == hub_nov28.planet_id
    )
    assert save_act.target_id == 12472 and parse_escape_speed_note(save_act.reason) == 80
    reserve = parse_save_reserve_note(save_act.reason)
    assert reserve == Resources(pig_iron=0, metal=6_000_000, kryptonite=4_000_000, spice=1_500_000)

    # 90x s16 hold = 315M -> packs 35.60M away, leaving ~11.99M (494k P + 6M M + 4M K + 1.5M S) vs 47.62M!
    send_html = (
        '<html><script>SI_TPL.sendFleet = {"fuel": 25000};</script>'
        '<form id="fleet"><input name="capacity" value="315000000"/></form></html>'
    )
    cargo = plan_escape_step2_cargo(
        st,
        save_act,
        ships_to_send={"s16": 90},
        pack_full=False,
        surplus_reserve=reserve,
        send_html=send_html,
        send_soup=BeautifulSoup(send_html, "html.parser"),
        form_css="form#fleet",
    )
    left_pad = hub_nov28.resources.total() - cargo.cargo.total()
    assert cargo.cargo == Resources(pig_iron=0, metal=15_600_000, kryptonite=16_000_000, spice=4_000_000 - 25_000)
    assert left_pad <= 12_050_000


def test_pre_window_flush_orders_horizon_s16_before_night_save_and_yields_under_hostile_alert() -> None:
    cfg = _cfg()
    t_pre = _ts(22, 59, 56)
    # 28 Nov 22:59:56Z snapshot stock: 494.2k P, 21.59M M, 35.02M K, 109.88M S (7x s16 orderable before save).
    hub = _hub(resources=Resources(494_200, 21_590_000, 35_020_000, 109_880_000))
    st = _state(
        hub,
        active_queues=(QueueJob(category="research", name="Laser technology 13", remaining_seconds=3_600.0),),
        now_ts=t_pre,
    )

    # 1) Call 1: Starbase sink emits 6x s16 executable_now=True; Standing save holds behind the pre-window flush.
    acts1 = plan_actions(st, config=cfg, now_ts=t_pre)
    s16_act = next(a for a in acts1 if a.kind == "BUILD_SHIP" and a.target_id == 16 and a.planet_id == hub.planet_id)
    save_act1 = next(a for a in acts1 if a.kind == "ESCAPE_FLIGHT" and a.planet_id == hub.planet_id)
    assert s16_act.executable_now is True and s16_act.target_level == 6
    assert save_act1.executable_now is False and "Flush 6x s16" in save_act1.reason
    assert parse_save_reserve_note(save_act1.reason) == Resources(
        pig_iron=0, metal=6_000_000, kryptonite=4_000_000, spice=1_500_000
    )

    # 2) Even when queue is at 7.0h (>= 6.0h half-horizon, < 12.0h), night pre-flush fills remaining horizon; daytime skips.
    q_half = QueueJob(
        category="shipyard",
        name="Weapons factory",
        detail="16x Imperial starbase",
        remaining_seconds=7.0 * 3600.0,
        origin_coords="02:380:12",
    )
    st_q7 = replace(st, active_queues=(*st.active_queues, q_half))
    assert should_flush_starbases_to_horizon(st_q7, st_q7.planets[0], cfg, now_ts=t_pre) is True
    assert (
        compute_sink_batch_order(
            st_q7,
            st_q7.planets[0],
            cfg,
            payable=6,
            min_wf=13,
            existing_plan=(),
            now_ts=t_pre,
            flush_to_horizon=True,
        )
        is not None
    )
    assert (
        compute_sink_batch_order(
            st_q7,
            st_q7.planets[0],
            cfg,
            payable=6,
            min_wf=13,
            existing_plan=(),
            now_ts=_ts(14, 0, 0),
            flush_to_horizon=False,
        )
        is None
    )

    # 3) After 6x s16 order enters b9 queue & deducts 33.0M, Standing save unholds and packs remaining stock down to ~9.1M!
    st_after_flush = replace(
        st,
        planets=(
            replace(st.planets[0], resources=Resources(494_200, 3_590_000, 23_020_000, 106_880_000)),
            *st.planets[1:],
        ),
        active_queues=(
            *st.active_queues,
            QueueJob(
                category="shipyard",
                name="Weapons factory",
                detail="6x Imperial starbase",
                remaining_seconds=2.62 * 3600.0,
                origin_coords="02:380:12",
            ),
        ),
    )
    acts2 = plan_actions(st_after_flush, config=cfg, now_ts=t_pre)
    assert not any(a.kind == "BUILD_SHIP" and a.target_id == 16 and a.executable_now for a in acts2)
    save_act2 = next(a for a in acts2 if a.kind == "ESCAPE_FLIGHT" and a.planet_id == hub.planet_id)
    assert save_act2.executable_now is True and save_act2.target_id == 12472
    assert parse_escape_speed_note(save_act2.reason) == 80
    assert (parse_save_rt_note(save_act2.reason) or 0.0) >= 7.6 * 3600.0

    # 4) Hostile attack on Hub inside escape window NEVER holds standing save or P0 escape behind s16 orders.
    atk_watch = FleetAlert(
        mission="ATTACK",
        hostile=True,
        summary="Enemy -> [02:380:12]",
        target_coords="02:380:12",
        remaining_seconds=600.0,
        arrival_ts=t_pre + 600.0,
        row_id=981,
        source="fadata",
    )
    acts_atk = plan_actions(replace(st, fleet_alerts=(atk_watch,)), config=cfg, now_ts=t_pre)
    save_atk = next(a for a in acts_atk if a.kind == "ESCAPE_FLIGHT" and a.planet_id == hub.planet_id)
    assert save_atk.executable_now is True and "Flush" not in save_atk.reason


def test_0215z_gate_paused_with_leg_in_air_and_full_e2e_flush_then_save() -> None:
    cfg = _cfg()
    # Gate case: 02:15:41 UTC with 90x s16 airborne on 7.65h leg returning 06:40Z (4.41h remaining).
    t_gate = _ts(2, 15, 41, day=29)
    airborne = QueueJob(
        category="fleet",
        name="Escape flight → [02:378:08] Tier3-End",
        detail="Outbound · 90x Imperial starbase",
        remaining_seconds=3_000.0,
        finish_ts=t_gate + 3_000.0,
        return_finish_ts=_ts(6, 40, 0, day=29),
        origin_coords="02:380:12",
    )
    hub_gate = _hub(resources=Resources(494_200, 6_000_000, 4_000_000, 1_500_000), ships={"s16": 0, "s3": 20})
    st_gate = _state(hub_gate, active_queues=(airborne,), now_ts=t_gate)
    pad_sum = summarize_hub_pad_reserve(st_gate, [], cfg, now_ts=t_gate)
    assert pad_sum is not None and pad_sum["has_standing_save"] is True
    assert pad_sum["working"] == {"pig_iron": 0, "metal": 6_000_000, "kryptonite": 4_000_000, "spice": 1_500_000}
    assert forecast_starbases_per_hour(st_gate, cfg) > 2.0

    # Contrast daytime (14:00Z with 4.41h flight still airborne reports uncapped working reserve).
    t_day = _ts(14, 0, 0, day=29)
    airborne_day = QueueJob(
        category="fleet",
        name="Escape flight → [02:378:08] Tier3-End",
        detail="Outbound · 90x Imperial starbase",
        remaining_seconds=3_000.0,
        finish_ts=t_day + 3_000.0,
        return_finish_ts=_ts(18, 25, 0, day=29),
        origin_coords="02:380:12",
    )
    st_day = replace(st_gate, timestamp=t_day, active_queues=(airborne_day,))
    day_sum = summarize_hub_pad_reserve(st_day, [], cfg, now_ts=t_day)
    assert day_sum is not None and int(day_sum["working"]["metal"]) > 6_000_000

    # End-to-end commander tick at 22:59:56Z orders s16 FIRST, then launches 80% 7.65h night-save in the same tick!
    clock = FakeClock(initial=_ts(22, 59, 56, day=28))
    paused_rates = {"resource1": 100, "resource2": 0, "resource3": 100, "resource4": 100, "resource5": 100}
    planets = {
        12476: {
            "planet_id": 12476,
            "name": "#PP Planet",
            "coords": "02:380:12",
            "planet_type": "normal",
            "temperature": 20,
            "fields_used": 174,
            "fields_max": 174,
            "resources": [494_200, 21_590_000, 35_020_000, 109_880_000],
            "storage": [250_000_000, 250_000_000, 250_000_000, 250_000_000],
            "energy": {"produced": 25_000, "used": 15_000},
            "economy_rates": dict(paused_rates),
            "buildings": {
                "b1": 28,
                "b2": 22,
                "b3": 24,
                "b4": 22,
                "b5": 27,
                "b7": 10,
                "b8": 12,
                "b9": 13,
                "b10": 14,
                "b17": 2,
            },
            "ships": {"s16": 90, "s3": 20},
            "defense": {},
        },
        12470: {
            "planet_id": 12470,
            "name": "Tier1-TA",
            "coords": "02:380:08",
            "planet_type": "normal",
            "temperature": 25,
            "fields_used": 95,
            "fields_max": 95,
            "resources": [100_000, 100_000, 100_000, 100_000],
            "storage": [50_000_000, 50_000_000, 50_000_000, 50_000_000],
            "energy": {"produced": 15_000, "used": 10_000},
            "economy_rates": dict(paused_rates),
            "buildings": {"b1": 20, "b2": 12, "b3": 16, "b4": 14, "b5": 15, "b9": 10, "b10": 8},
            "ships": {"s3": 10},
            "defense": {},
        },
        12471: {
            "planet_id": 12471,
            "name": "Tier2-TT",
            "coords": "02:379:04",
            "planet_type": "normal",
            "temperature": 25,
            "fields_used": 95,
            "fields_max": 95,
            "resources": [100_000, 100_000, 100_000, 100_000],
            "storage": [50_000_000, 50_000_000, 50_000_000, 50_000_000],
            "energy": {"produced": 15_000, "used": 10_000},
            "economy_rates": dict(paused_rates),
            "buildings": {"b1": 20, "b2": 12, "b3": 16, "b4": 14, "b5": 15, "b9": 10, "b10": 8},
            "ships": {"s3": 10},
            "defense": {},
        },
        12472: {
            "planet_id": 12472,
            "name": "Tier3-End",
            "coords": "02:378:08",
            "planet_type": "normal",
            "temperature": 25,
            "fields_used": 95,
            "fields_max": 95,
            "resources": [100_000, 100_000, 100_000, 100_000],
            "storage": [50_000_000, 50_000_000, 50_000_000, 50_000_000],
            "energy": {"produced": 15_000, "used": 10_000},
            "economy_rates": dict(paused_rates),
            "buildings": {"b1": 20, "b2": 12, "b3": 16, "b4": 14, "b5": 15, "b9": 10, "b10": 8},
            "ships": {"s3": 10},
            "defense": {},
        },
    }
    srv = FakeSpaceInvasionServer(
        planets=planets,
        active_planet_id=12476,
        researches=dict(_FULL_RESEARCHES),
        speedup_factor=20.0,
        clock=clock,
        include_planet_switcher=True,
        deduct_dispatched_ships=True,
    )
    srv.fleet_step2_speed_select = True
    with E2ETestHarness(server=srv, config=_cfg()) as h:
        res1 = h.api.send_command({"command": "tick_once", "dry_run": False})
        assert res1["ok"] is True
        if int(srv.planets[12476]["ships"].get("s16", 0)) > 0:
            res2 = h.api.send_command({"command": "tick_once", "dry_run": False})
            assert res2["ok"] is True
        assert srv.action_log and srv.action_log[0] == {
            "action": "build_ship",
            "planet_id": 12476,
            "sid": 16,
            "qty": 6,
        }, f"action_log={srv.action_log} res1={res1}"
        assert len(srv.launched_fleets) == 1
        assert srv.launched_fleets[0]["target_coords"] == "02:378:08"
        assert srv.launched_fleets[0]["speed"] == "80"
        hub_after = srv.planets[12476]
        assert int(hub_after["ships"].get("s16", 0)) == 0
        # 6x s16 ordered (33.0M) + s16 packed surplus above M=6M, K=4M, S=1.5M (~9.1M left on pad)!
        assert sum(hub_after["resources"][1:4]) <= 12_000_000, f"pad left={hub_after['resources']} res1={res1}"
