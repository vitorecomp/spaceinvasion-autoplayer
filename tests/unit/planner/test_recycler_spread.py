"""Unit tests for `recycler-spread`: dynamic Hub recycler surplus spread during Rubblefields."""

from __future__ import annotations

from dataclasses import replace

from backend.combat.slot_yardstick import ColonyYardstickMetrics, EmpireYardstickSummary, SlotYardstickSnapshot
from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, FleetAlert, GameState, PlanetState, PlannedAction, Resources
from backend.core.rubble_withhold import p1_rubble_s11_keep_for_trip
from backend.parsing.fleet_page import parse_station_ships_spec
from backend.planner.heuristics import (
    plan_fleet_and_attack_actions,
    plan_interplanet_stationing,
    plan_interplanet_transports,
)
from backend.session.executor.missions import compute_transport_cargo_and_ships

NOW = 1_795_880_000.0


def _planet(
    pid: int,
    coords: str,
    *,
    name: str | None = None,
    b8: int = 0,
    b9: int = 0,
    b10: int = 11,
    res: Resources | None = None,
    ships: dict[str, int] | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=name or f"Colony-{pid}",
        coords=coords,
        planet_type="normal",
        temperature=20,
        fields_used=90,
        fields_max=300,
        energy=EnergyBalance(10_000, 4_000),
        buildings={"b1": 15, "b2": 15, "b3": 15, "b4": 12, "b5": 10, "b8": b8, "b9": b9, "b10": b10},
        resources=res or Resources(0, 0, 0, 50_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        ships={"s3": 5, **(ships or {})},
    )


def _rubble_stats(*, active: bool = True, r_hi: float | None = 220_000.0) -> dict[str, object]:
    slug = "rubblefields" if active else "spacia_raid"
    stats: dict[str, object] = {
        "event_calendar": {
            "active_event": slug,
            "entries": [
                {
                    "slug": slug,
                    "name": "Rubblefields" if active else "Spacia-Raid",
                    "start_date": "2026-11-27",
                    "end_date": "2026-12-03",
                    "active": True,
                }
            ],
        },
        "space_pass_status": {
            "read_ts": NOW - 600.0,
            "tasks": [{"name": "Recycle 100 full rubblefields", "done": 38, "goal": 100, "free_collected": False}],
        },
    }
    if r_hi is not None:
        stats["slot_yardstick"] = {"R_hi": r_hi, "raid_R_hi": r_hi, "H_hi": 2.4, "L_hi": 24.0}
    return stats


def _debris(coords: str, amount: int) -> dict[str, object]:
    quarter = amount // 4
    rem = amount - 3 * quarter
    return {
        "coords": coords,
        "owner": "",
        "planet_name": "",
        "has_debris": True,
        "debris_pig_iron": rem,
        "debris_metal": quarter,
        "debris_kryptonite": quarter,
        "debris_spice": quarter,
    }


def _cfg(**overrides: object) -> StrategyConfig:
    base: dict[str, object] = {
        "planner_mode": "priority",
        "allow_raids": True,
        "allow_galaxy_scan": False,
        "allow_colonize": False,
        "allow_research": False,
        "allow_shipyard": False,
        "allow_transport": True,
        "allow_multi_planet": True,
        "reserved_spy_slots": 0,
        "max_planets": 10,
        "starbase_program_enabled": True,
        "starbase_min_weapons_factory_level": 13,
        "hub_convoy_enabled": True,
        "hub_convoy_min_load": 400_000,
        "hub_convoy_spice_floor": 100_000,
        "slot_yardstick_enabled": True,
    }
    base.update(overrides)
    return StrategyConfig(**base)  # type: ignore[arg-type]


def _col_ys(
    p: PlanetState, *, max_slots: int, l_hi: float, spy: int = 0, r_hi: float | None = 220_000.0
) -> ColonyYardstickMetrics:
    return ColonyYardstickMetrics(
        planet_id=p.planet_id,
        coords=p.coords,
        name=p.name,
        max_slots=max_slots,
        reserved_spy_slots=spy,
        in_flight_high=0,
        in_flight_low=0,
        L_hi=l_hi,
        H_hi=2.0,
        peak_hi=0,
        low_cap=max(0, max_slots - spy),
        R_hi=r_hi,
        raid_R_hi=r_hi,
        hi_launches_24h=10,
        cap_active=False,
    )


def _ys_snapshot(colonies: list[ColonyYardstickMetrics], *, r_hi: float | None = 220_000.0) -> SlotYardstickSnapshot:
    return SlotYardstickSnapshot(
        enabled=True,
        sigma=2.0,
        harvest_floor_raid_share=0.5,
        empire=EmpireYardstickSummary(
            max_slots=sum(c.max_slots for c in colonies),
            in_flight_high=0,
            in_flight_low=0,
            L_hi=sum(c.L_hi for c in colonies),
            H_hi=2.0,
            peak_hi=0,
            low_cap=0,
            R_hi=r_hi,
            raid_R_hi=r_hi,
            hi_launches_24h=50,
        ),
        colonies={c.planet_id: c for c in colonies},
    )


def test_target_wave_calibrates_from_non_mega_gal2_fields_and_falls_back_to_150() -> None:
    hub = _planet(12476, "02:380:12", name="Hub", b8=12, b9=13, b10=14, ships={"s11": 900, "s3": 400})
    col = _planet(12485, "02:381:05", name="#OA", b10=11, ships={"s11": 0})
    ys = _ys_snapshot([_col_ys(hub, max_slots=13, l_hi=9.0), _col_ys(col, max_slots=10, l_hi=1.0)])

    # Non-mega Gal-2 max 3,590,333 ignores 23M own/mega field and Gal-1 5M field -> ceil(3,590,333 / 25,000) = 144 s11.
    st_gal2 = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=NOW,
        active_planet_id=12476,
        planets=(hub, col),
        raid_targets=(
            _debris("01:100:05", 5_000_000),
            _debris("02:380:06", 23_000_000),
            _debris("02:381:05", 20_000_000),
            _debris("02:382:09", 3_590_333),
            _debris("02:383:04", 2_800_000),
        ),
        raid_stats=_rubble_stats(active=True),
    )
    acts_144 = plan_interplanet_stationing(st_gal2, _cfg(), yardstick=ys, now_ts=NOW)
    st_s11 = [a for a in acts_144 if a.kind == "STATION" and "s11" in a.target_name]
    assert len(st_s11) == 1
    assert parse_station_ships_spec(st_s11[0].target_name) == {"s11": 180}

    # With Miner 2 (+10% cargo = 27,500/s11): wave=131 -> 5*131=655 kept -> 245 surplus fills multi-slot colony in 1 flight.
    acts_miner = plan_interplanet_stationing(replace(st_gal2, specs={"miner": 2}), _cfg(), yardstick=ys, now_ts=NOW)
    assert parse_station_ships_spec(acts_miner[0].target_name) == {"s11": 245}

    # Fallback when no non-mega Gal-2 field exists in raid_targets -> 150 wave -> 5*150=750 kept -> 150 s11 sent.
    st_fallback = replace(
        st_gal2,
        raid_targets=(_debris("02:381:05", 20_000_000), _debris("02:384:09", 80_000)),
    )
    acts_150 = plan_interplanet_stationing(st_fallback, _cfg(), yardstick=ys, now_ts=NOW)
    assert parse_station_ships_spec(acts_150[0].target_name) == {"s11": 150}


def test_hub_spreads_dynamic_surplus_by_free_slot_hours_and_own_debris_1m_first() -> None:
    # Hub has 13 non-escape slots, L_hi=9.0 -> ceil(4.0)=4 harvest slots * 144 = 576 kept -> 900 - 576 = 324 surplus.
    # Also carries a P1 loan demand (465k K) that hull-order puts on s3, leaving P1 transport s11 reserve at 0.
    hub = _planet(
        12476,
        "02:380:12",
        name="Hub",
        b8=12,
        b9=13,
        b10=14,
        res=Resources(10_000_000, 50_000_000, 50_000_000, 12_000_000),
        ships={"s3": 300, "s11": 900},
    )
    # Colony TB has >= 1M own debris (23M) and fewer free slots (4.0) -> MUST be selected FIRST ahead of 9.0-slot OA!
    col_tb = _planet(12470, "02:380:06", name="#TB", b10=11, ships={"s11": 20})
    col_oa = _planet(12485, "02:381:05", name="#OA", b10=11, ships={"s11": 0})
    col_small = _planet(12500, "02:382:04", name="Small", b10=5, ships={"s11": 0})
    col_part = _planet(12488, "02:381:08", name="#TD", b10=11, ships={"s11": 60})

    ys = _ys_snapshot(
        [
            _col_ys(hub, max_slots=13, l_hi=9.0),
            _col_ys(col_tb, max_slots=10, l_hi=6.0),
            _col_ys(col_oa, max_slots=10, l_hi=1.0),
            _col_ys(col_small, max_slots=5, l_hi=1.0),
            _col_ys(col_part, max_slots=10, l_hi=1.0),
        ]
    )
    p1_wait = PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=col_oa.planet_id,
        planet_coords=col_oa.coords,
        target_id=1,
        target_name="Pig iron mine",
        target_level=31,
        cost=Resources(600_000, 600_000, 551_716, 0),
        missing=Resources(0, 0, 451_716, 0),
        reason="AI-Planner #10: build Pig iron mine L31 (payback 2.1d)",
        executable_now=False,
    )
    stats_spread = _rubble_stats(active=True)
    stats_spread["fleet_slot_limits"] = {
        str(p.planet_id): p.building_level(10) for p in (hub, col_tb, col_oa, col_small, col_part)
    }
    state = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=NOW,
        active_planet_id=12476,
        planets=(hub, col_tb, col_oa, col_small, col_part),
        raid_targets=(
            _debris("02:380:06", 23_000_000),
            _debris("02:382:09", 3_590_333),
        ),
        raid_stats=stats_spread,
    )
    acts = plan_interplanet_stationing(state, _cfg(), existing_plan=[p1_wait], yardstick=ys, now_ts=NOW)
    # TB (>= 1M own debris) has 4 free slots -> 4 * 144 = 576 goal (-20 = 556 need) -> absorbs all 324 surplus in 1 flight.
    assert [a.target_id for a in acts] == [col_tb.planet_id]
    assert [parse_station_ships_spec(a.target_name) for a in acts] == [{"s11": 324}]
    assert sum(parse_station_ships_spec(a.target_name)["s11"] for a in acts) == 324

    # Dynamic Hub keep check: raising Hub L_hi from 9.0 to 10.0 lowers keep from 4*144=576 to 3*144=432 (+144 surplus).
    ys_more_busy = _ys_snapshot(
        [
            _col_ys(hub, max_slots=13, l_hi=10.0),
            _col_ys(col_tb, max_slots=10, l_hi=6.0),
            _col_ys(col_oa, max_slots=10, l_hi=1.0),
            _col_ys(col_small, max_slots=5, l_hi=1.0),
            _col_ys(col_part, max_slots=10, l_hi=1.0),
        ]
    )
    acts_more = plan_interplanet_stationing(state, _cfg(), existing_plan=[p1_wait], yardstick=ys_more_busy, now_ts=NOW)
    assert [parse_station_ships_spec(a.target_name) for a in acts_more] == [{"s11": 468}]

    # End-to-end fleet action check with hull-order + spread together: P1 loan stays s3 while spread launches s11.
    full_acts = plan_fleet_and_attack_actions(state, config=_cfg(), existing_plan=[p1_wait], now_ts=NOW)
    tr_acts = [a for a in full_acts if a.kind == "TRANSPORT" and a.planet_id == hub.planet_id]
    assert tr_acts and "s3" in tr_acts[0].reason and "s11" not in tr_acts[0].reason


def test_hourly_cooldown_open_alert_guard_and_event_or_yardstick_gate() -> None:
    hub = _planet(12476, "02:380:12", name="Hub", b8=12, b9=13, b10=14, ships={"s11": 900, "s3": 200})
    col_a = _planet(12485, "02:381:05", name="#OA", b10=11, ships={"s11": 0})
    col_b = _planet(12484, "02:381:04", name="#TF", b10=11, ships={"s11": 0})
    ys = _ys_snapshot(
        [
            _col_ys(hub, max_slots=13, l_hi=9.0),
            _col_ys(col_a, max_slots=10, l_hi=1.0),
            _col_ys(col_b, max_slots=10, l_hi=2.0),
        ]
    )

    # 1h cooldown: col_a received 30m ago -> skipped; col_b received 61m ago -> allowed!
    stats_cd = _rubble_stats(active=True)
    stats_cd["station_s11_received_6h"] = {str(col_a.planet_id): NOW - 1800.0, str(col_b.planet_id): NOW - 3660.0}
    st_cd = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=NOW,
        active_planet_id=12476,
        planets=(hub, col_a, col_b),
        raid_targets=(_debris("02:382:09", 3_590_333),),
        raid_stats=stats_cd,
    )
    acts_cd = plan_interplanet_stationing(st_cd, _cfg(), yardstick=ys, now_ts=NOW)
    assert [a.target_id for a in acts_cd] == [col_b.planet_id]

    # Hostile attack alert open on origin OR target blocks STATION deployments completely.
    alert_origin = FleetAlert(
        mission="attack",
        hostile=True,
        summary="Incoming attack",
        origin_coords="01:001:01",
        target_coords=hub.coords,
        remaining_seconds=600,
    )
    assert (
        plan_interplanet_stationing(replace(st_cd, fleet_alerts=(alert_origin,)), _cfg(), yardstick=ys, now_ts=NOW)
        == []
    )
    alert_dest = FleetAlert(
        mission="attack",
        hostile=True,
        summary="Incoming attack",
        origin_coords="01:001:01",
        target_coords=col_b.coords,
        remaining_seconds=600,
    )
    assert (
        plan_interplanet_stationing(replace(st_cd, fleet_alerts=(alert_dest,)), _cfg(), yardstick=ys, now_ts=NOW) == []
    )

    # Outside event week without yardstick R_hi -> legacy STATION_TARGET_S11_CAP=4 and 6h cooldown.
    st_off_no_ys = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=NOW,
        active_planet_id=12476,
        planets=(hub, col_a, col_b),
        raid_targets=(_debris("02:382:09", 3_590_333),),
        raid_stats=_rubble_stats(active=False, r_hi=None),
    )
    acts_legacy = plan_interplanet_stationing(
        st_off_no_ys,
        _cfg(slot_yardstick_enabled=False),
        now_ts=NOW,
    )
    assert all(parse_station_ships_spec(a.target_name) == {"s11": 4} for a in acts_legacy)

    # Outside event week WHEN yardstick sees ready rubble above R_hi -> spread still activates (all 180 surplus in 1 flight).
    st_off_with_ys = replace(st_off_no_ys, raid_stats=_rubble_stats(active=False, r_hi=220_000.0))
    acts_ys = plan_interplanet_stationing(st_off_with_ys, _cfg(), yardstick=ys, now_ts=NOW)
    assert parse_station_ships_spec(acts_ys[0].target_name) == {"s11": 180}


def test_p1_transport_withholds_recyclers_when_own_slot_rubble_earns_more_per_s11_hour() -> None:
    # Live 15:29:34 #GG lesson (#1195): 272 s11 on #GG [02:381:07] with 20.6M own-slot rubble (~41.6k/200k per s11*h)
    # must NEVER be taken by a P1 transport to #TA [02:380:08] (~12.2k per s11*h) — in planner or executor.
    hub = _planet(12476, "02:380:12", name="Hub", b8=12, b9=13, b10=14, res=Resources(0, 0, 0, 50_000), ships={"s3": 0})
    gg = _planet(
        12487,
        "02:381:07",
        name="#GG",
        b10=11,
        res=Resources(500_000, 10_000_000, 500_000, 500_000),
        ships={"s11": 272, "s3": 0},
    )
    ta = _planet(12472, "02:380:08", name="#TA", b10=11, res=Resources(0, 0, 0, 100_000), ships={"s3": 0})
    p1_ta = PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=ta.planet_id,
        planet_coords=ta.coords,
        target_id=2,
        target_name="Metal mine",
        target_level=31,
        cost=Resources(6_800_000, 6_800_000, 0, 0),
        missing=Resources(0, 6_800_000, 0, 0),
        reason="Need Metal",
        executable_now=False,
    )
    st_own = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=NOW,
        active_planet_id=gg.planet_id,
        planets=(hub, gg, ta),
        researches={"r4": 11, "r5": 4, "r6": 10},
        raid_targets=(_debris(gg.coords, 20_600_000),),
        raid_stats=_rubble_stats(active=True),
    )
    assert p1_rubble_s11_keep_for_trip(st_own, gg, ta.coords, transport_cargo_tot=6_800_000) == 272
    cfg_tr = _cfg(hub_lender_enabled=False, hub_convoy_enabled=False)
    assert plan_interplanet_transports(st_own, cfg_tr, existing_plan=[p1_ta], now_ts=NOW) == []

    # Same protection at execution time if a stale P1 TRANSPORT tries to spend #GG's 272 s11 (explicit or fallback).
    stale_act = PlannedAction(
        priority="P1",
        kind="TRANSPORT",
        planet_id=gg.planet_id,
        planet_coords=gg.coords,
        target_id=ta.planet_id,
        target_name=f"Transport -> {ta.coords} (#TA)",
        cost=Resources(0, 6_800_000, 0, 0),
        reason=f"Supply #TA [{ta.coords}] (6.80M M via 272x s11)",
        executable_now=True,
    )
    _cargo, exec_ships, exec_err = compute_transport_cargo_and_ships(st_own, gg, stale_act, cfg=cfg_tr)
    assert exec_err is not None and not exec_ships

    # If #GG also holds non-s11 hulls (s2), only s2 flies while all 272 s11 stay home for #GG's 20.6M rubble!
    gg_with_s2 = replace(gg, ships={"s2": 10, "s11": 272})
    tr_s2 = plan_interplanet_transports(
        replace(st_own, planets=(hub, gg_with_s2, ta)), cfg_tr, existing_plan=[p1_ta], now_ts=NOW
    )
    assert len(tr_s2) == 1 and "s2" in tr_s2[0].reason and "s11" not in tr_s2[0].reason

    # Partial field (500k): under hub-drain (b), non-Hub colonies keep ALL s11 while ready harvest exists,
    # releasing excess s11 once local/reachable harvest debris clears.
    st_small_own = replace(st_own, raid_targets=(_debris(gg.coords, 500_000),))
    assert p1_rubble_s11_keep_for_trip(st_small_own, gg, ta.coords, transport_cargo_tot=6_800_000) == 20
    assert plan_interplanet_transports(st_small_own, cfg_tr, existing_plan=[p1_ta], now_ts=NOW) == []
    st_cleared = replace(st_own, raid_targets=())
    tr_excess = plan_interplanet_transports(st_cleared, cfg_tr, existing_plan=[p1_ta], now_ts=NOW)
    assert len(tr_excess) == 1
    assert parse_station_ships_spec(tr_excess[0].reason)["s11"] <= 272
