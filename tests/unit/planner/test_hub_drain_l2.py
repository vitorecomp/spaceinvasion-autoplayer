"""Landing 2 tests: unified ATTACK/RECYCLE/STATION ranking with Hub slot-hour pricing (e) & harvest sizing/origin gating (c)."""

from __future__ import annotations

from datetime import datetime, timezone

from backend.core.action_priority import ai_tick_rank_key
from backend.core.config import StrategyConfig
from backend.core.hub_drain import harvest_fragment_hold_reason, incoming_s11_within_window
from backend.core.hub_slot_pricing import (
    HUB_DEFAULT_CYCLE_HOURS,
    HUB_DUAL_STANDING_SAVE_PROB,
    HUB_SLOT_CONGESTION_PROB,
    compute_station_slot_rph,
    hub_slot_lock_multiplier,
    is_hub_slot_cost_held,
    p2_value_sort_key,
    priced_action_rph,
)
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, QueueJob, Resources
from backend.core.raid_slots import LARGE_RAID_NOTE, keep_slots_for_large_raids
from backend.planner.heuristics import (
    FLEET_SLOT_LIMITS_KEY,
    plan_fleet_and_attack_actions,
    plan_interplanet_stationing,
)
from backend.planner.heuristics.assembly import fleet_action_sort_key, plan_band_sort_key
from backend.runtime.commander.payloads import hold_busy_fleet_slots

NOW = datetime(2026, 11, 29, 2, 0, tzinfo=timezone.utc).timestamp()
RESEARCH = {"r4": 11, "r5": 10, "r6": 10, "r15": 1}


def _cfg(**overrides: object) -> StrategyConfig:
    base: dict[str, object] = {
        "planner_mode": "priority",
        "allow_research": False,
        "allow_shipyard": False,
        "allow_transport": True,
        "allow_multi_planet": True,
        "allow_colonize": False,
        "allow_raids": True,
        "allow_galaxy_scan": False,
        "hub_convoy_enabled": True,
        "hub_lender_enabled": True,
        "slot_yardstick_enabled": True,
        "reserved_spy_slots": 0,
        "colony_escape_reserved_slots": 1,
        "recycler_transport_reserve": 20,
    }
    base.update(overrides)
    return StrategyConfig(**base)


def _planet(
    pid: int,
    coords: str,
    *,
    name: str = "Planet",
    b10: int = 12,
    b16: int = 1,
    ships: dict[str, int] | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        planet_type="normal",
        temperature=20,
        fields_used=50,
        fields_max=300,
        energy=EnergyBalance(produced=4_000, used=2_000),
        buildings={"b8": 5, "b9": 12, "b10": b10, "b16": b16},
        resources=Resources(500_000, 500_000, 500_000, 500_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        ships=dict(ships or {}),
    )


def _debris(coords: str, amt: int) -> dict[str, object]:
    return {
        "coords": coords,
        "owner": "",
        "planet_name": "",
        "has_debris": True,
        "debris_pig_iron": amt,
        "debris_metal": 0,
        "debris_kryptonite": 0,
        "debris_spice": 0,
    }


def _raid_target(coords: str, *, res_each: int = 1_200_000) -> dict[str, object]:
    return {
        "coords": coords,
        "owner": "SpaciaTarget",
        "planet_name": f"Spacia-{coords}",
        "status_color": "yellow",
        "is_spacia": True,
        "last_spied_ts": NOW - 60.0,
        "pig_iron": res_each,
        "metal": res_each,
        "kryptonite": res_each,
        "spice": res_each,
        "defenses": {},
        "ships": {},
    }


def _hub_state(
    *,
    planets: tuple[PlanetState, ...] | None = None,
    queues: tuple[QueueJob, ...] = (),
    targets: tuple[dict[str, object], ...] = (),
    r_hi: float = 349_110.0,
    h_hi: float = 1.988,
    hub_free_slots: int | None = None,
) -> GameState:
    if planets is None:
        planets = (
            _planet(101, "02:380:12", name="Hub", b10=13, b16=1, ships={"s16": 2, "s11": 80, "s7": 180, "s3": 20}),
            _planet(102, "04:100:05", name="Colony", b10=8, b16=0, ships={"s11": 40, "s7": 180, "s3": 20}),
        )
    rs: dict[str, object] = {
        "slot_yardstick_history": {"empire": {"r_hi": r_hi, "h_hi": h_hi}},
    }
    if hub_free_slots is not None:
        rs[FLEET_SLOT_LIMITS_KEY] = {
            "101": {"max_slots": 14, "used_slots": 14 - hub_free_slots, "free_slots": hub_free_slots},
        }
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=NOW,
        active_planet_id=planets[0].planet_id,
        planets=planets,
        researches=RESEARCH,
        active_queues=queues,
        raid_targets=targets,
        raid_stats=rs,
    )


def test_hub_slot_lock_multiplier_discounts_long_hub_raids_below_recycle_station_and_colony() -> None:
    st = _hub_state(r_hi=349_110.0, h_hi=1.988)
    # 13.12h Hub ATTACK @ 426,488 gross res/h pays the #1293 * #1297 lock multiplier.
    expected_mult = (
        1.0
        + HUB_SLOT_CONGESTION_PROB
        * HUB_DUAL_STANDING_SAVE_PROB
        * (13.12 - HUB_DEFAULT_CYCLE_HOURS)
        / HUB_DEFAULT_CYCLE_HOURS
    )
    assert abs(hub_slot_lock_multiplier(st, 101, 13.12) - expected_mult) < 1e-9
    # Non-Hub colony (no permanent starbase escape reserve) and <= 1 cycle (1.9h) flights pay 1.0x.
    assert hub_slot_lock_multiplier(st, 102, 13.12) == 1.0
    assert hub_slot_lock_multiplier(st, 101, 1.9) == 1.0

    hub_long_raid = PlannedAction(
        priority="P2",
        kind="ATTACK",
        planet_id=101,
        planet_coords="02:380:12",
        target_name="Raid [06:100:05]",
        reason=f"Raid Spacia [06:100:05] (~5.6M, 13h 7m RT · 426,488 res/h) {LARGE_RAID_NOTE}",
        executable_now=True,
    )
    hub_short_raid = PlannedAction(
        priority="P2",
        kind="ATTACK",
        planet_id=101,
        planet_coords="02:380:12",
        target_name="Raid [02:381:05]",
        reason="Raid Spacia [02:381:05] (~900k, 1h 45m RT · 514,285 res/h)",
        executable_now=True,
    )
    colony_long_raid = PlannedAction(
        priority="P2",
        kind="ATTACK",
        planet_id=102,
        planet_coords="04:100:05",
        target_name="Raid [06:100:06]",
        reason=f"Raid Spacia [06:100:06] (~5.6M, 13h 7m RT · 426,488 res/h) {LARGE_RAID_NOTE}",
        executable_now=True,
    )
    hub_recycle = PlannedAction(
        priority="P2",
        kind="RECYCLE",
        planet_id=101,
        planet_coords="02:380:12",
        target_id=11,
        target_level=60,
        target_name="Rubble -> 02:380:09",
        reason="Harvest ~1,800,000 rubble at 02:380:09 with 60 Recycler(s) (1h 50m RT · 981,818 res/h)",
        executable_now=True,
    )
    hub_station = PlannedAction(
        priority="P2",
        kind="STATION",
        planet_id=101,
        planet_coords="02:380:12",
        target_id=102,
        target_name="Colony -> 50x s11",
        reason="Lend 50x s11 to Colony (1h 20m one-way · 1,125,000 res/h)",
        executable_now=True,
    )

    assert priced_action_rph(hub_long_raid, state=st) < 110_000.0
    assert priced_action_rph(hub_short_raid, state=st) == 514_285.0
    assert priced_action_rph(colony_long_raid, state=st) == 426_488.0

    # Because Hub long raid is discounted < R_hi, p2_value_sort_key keeps it out of Tier 2 while RECYCLE, STATION,
    # short Hub raid, and non-Hub colony raid share ONE priced res/slot-h order.
    assert p2_value_sort_key(hub_long_raid, state=st) is None
    items = [hub_long_raid, colony_long_raid, hub_short_raid, hub_recycle, hub_station]
    expected_order = [hub_station, hub_recycle, hub_short_raid, colony_long_raid, hub_long_raid]
    assert sorted(items, key=lambda a: ai_tick_rank_key(a, set(), state=st)) == expected_order
    assert sorted(items, key=lambda a: plan_band_sort_key(a, state=st)) == expected_order
    assert sorted(items, key=lambda a: fleet_action_sort_key(a, state=st)) == expected_order
    busy_dummy = PlannedAction(
        priority="P3",
        kind="SPY",
        planet_id=103,
        planet_coords="05:100:05",
        target_name="Probe [05:100:06]",
        reason="Dummy",
        executable_now=True,
    )
    resorted = hold_busy_fleet_slots([*items, busy_dummy], {103: 30.0}, re_sort_priority=True, state=st)
    assert [a for a in resorted if a.planet_id != 103] == expected_order


def test_urgent_p1_stays_ahead_of_unified_p2_and_slot_hold_respects_symmetrical_pricing() -> None:
    st = _hub_state(r_hi=349_110.0)
    p1_tr = PlannedAction(
        priority="P1",
        kind="TRANSPORT",
        planet_id=102,
        planet_coords="04:100:05",
        target_id=101,
        target_name="Hub",
        reason="Supply urgent P1 mine",
        executable_now=True,
    )
    p1_build = PlannedAction(
        priority="P1",
        kind="BUILD",
        planet_id=102,
        planet_coords="04:100:05",
        target_id=1,
        target_level=20,
        target_name="Pig iron mine Lv20",
        reason="P1 mine deficit",
        executable_now=True,
    )
    p2_rec = PlannedAction(
        priority="P2",
        kind="RECYCLE",
        planet_id=101,
        planet_coords="02:380:12",
        target_id=11,
        target_level=40,
        target_name="Rubble -> 02:380:07",
        reason="Harvest ~1.2M rubble (1h 20m RT · 900,000 res/h)",
        executable_now=True,
    )
    p2_station = PlannedAction(
        priority="P2",
        kind="STATION",
        planet_id=101,
        planet_coords="02:380:12",
        target_id=102,
        target_name="Colony -> 40x s11",
        reason="Lend 40x s11 (1h 00m one-way · 1,200,000 res/h)",
        executable_now=True,
    )
    ranked = sorted([p2_rec, p2_station, p1_tr, p1_build], key=lambda a: plan_band_sort_key(a, state=st))
    assert ranked == [p1_tr, p1_build, p2_station, p2_rec]
    assert [a.priority for a in ranked[:2]] == ["P1", "P1"]

    # Single free Hub slot: higher-priced STATION beats RECYCLE and long Hub raid symmetrically in keep_slots_for_large_raids.
    hub_long_raid = PlannedAction(
        priority="P2",
        kind="ATTACK",
        planet_id=101,
        planet_coords="02:380:12",
        target_name="Raid [06:100:05]",
        reason=f"Raid [06:100:05] (13h 7m RT · 426,488 res/h) {LARGE_RAID_NOTE}",
        executable_now=True,
    )
    # 1 free Hub slot (3 - 2 = 1): highest-priced STATION wins slot 1; RECYCLE and long Hub raid wait.
    kept_1 = keep_slots_for_large_raids([hub_long_raid, p2_rec, p2_station], {101: 2}, {101: 3}, state=st)
    assert {a.kind: a.executable_now for a in kept_1} == {"STATION": True, "RECYCLE": False, "ATTACK": False}
    # 2 free Hub slots (3 - 1 = 2): STATION and RECYCLE win the 2 slots, holding long Hub raid.
    kept_2 = keep_slots_for_large_raids([hub_long_raid, p2_rec, p2_station], {101: 1}, {101: 3}, state=st)
    assert {a.kind: a.executable_now for a in kept_2} == {"STATION": True, "RECYCLE": True, "ATTACK": False}


def test_stationing_emits_priced_slot_rph_and_congested_hub_holds_long_raids() -> None:
    hub = _planet(101, "02:380:12", name="Hub", b10=3, b16=1, ships={"s16": 1, "s11": 80, "s7": 180, "s3": 20})
    colony = _planet(102, "02:382:05", name="Colony", b10=8, b16=0, ships={"s11": 0})
    active_save = QueueJob(
        category="fleet",
        name="Save → [02:380:12]",
        remaining_text="2h",
        remaining_seconds=7200.0,
        queue_slot=1,
        detail="1x s16",
        origin_coords="02:380:12",
    )
    st = _hub_state(
        planets=(hub, colony),
        queues=(active_save,),
        targets=(_debris("02:382:09", 4_500_000), _raid_target("03:100:05", res_each=1_800_000)),
        r_hi=349_110.0,
    )
    cfg = _cfg()
    station_acts = plan_interplanet_stationing(st, cfg)
    s11_st = [a for a in station_acts if a.kind == "STATION" and "s11" in a.reason]
    assert s11_st and "res/h" in s11_st[0].reason
    assert (
        compute_station_slot_rph(deployed_s11=40, one_way_seconds=3_600.0, per_rec_cap=30_000, state=st) == 1_200_000.0
    )

    # Negative-net-value Hub raid under congestion (<= 3 free slots): priced_rph < p_cong * R_hi holds it.
    held, priced, shadow = is_hub_slot_cost_held(
        st, 101, gross_rph=426_488.0, duration_h=13.12, free_usable_slots=2, rph_floor=349_110.0
    )
    assert held is True and priced < shadow

    planned = plan_fleet_and_attack_actions(st, config=cfg)
    long_hub_attacks = [
        a for a in planned if a.kind == "ATTACK" and a.planet_id == 101 and "03:100:05" in a.target_name
    ]
    assert long_hub_attacks
    assert long_hub_attacks[0].executable_now is False
    assert "Hub slot-hour priced" in long_hub_attacks[0].reason
    assert LARGE_RAID_NOTE not in long_hub_attacks[0].reason


def test_harvest_holds_small_fragment_when_returning_s11_or_long_large_field() -> None:
    # 128x s11 returning within 1h stops launching a tiny 2x/20x fragment for a >= 2h trip.
    ret_job = QueueJob(
        category="fleet",
        name="Recycle ↩ 02:380:12",
        remaining_text="4m 35s",
        remaining_seconds=275.0,
        queue_slot=1,
        detail="128x s11",
        origin_coords="02:380:12",
    )
    hub = _planet(101, "02:380:12", name="Hub", b10=12, b16=1, ships={"s16": 1, "s11": 22})
    st = _hub_state(planets=(hub,), queues=(ret_job,), targets=(_debris("02:200:05", 3_000_000),))
    assert incoming_s11_within_window(st, hub, window_s=3600.0) == 128
    assert (
        harvest_fragment_hold_reason(qty=20, need_s11=100, flight_s=9_000.0, rem_debris=3_000_000, incoming_1h=128)
        == "Waiting for 128 returning Recycler(s) within 1h"
    )
    assert (
        harvest_fragment_hold_reason(qty=20, need_s11=100, flight_s=15_000.0, rem_debris=3_000_000, incoming_1h=0)
        == "Fragment (20x s11) too small for >=4h large-field harvest"
    )

    acts = plan_fleet_and_attack_actions(st, config=_cfg())
    recs = [a for a in acts if a.kind == "RECYCLE" and a.planet_id == 101]
    assert recs and all(a.executable_now is False for a in recs)
    assert any("returning Recycler(s) within 1h" in a.reason or "Fragment" in a.reason for a in recs)


def test_no_phantom_recycle_rows_for_empty_origin_and_balanced_across_hull_origins() -> None:
    empty_origin = _planet(201, "02:380:12", name="EmptyTC", b10=12, b16=0, ships={"s11": 0, "s7": 50})
    col_a = _planet(202, "03:100:05", name="ColTD", b10=12, b16=0, ships={"s11": 60})
    col_b = _planet(203, "04:200:05", name="ColTA", b10=12, b16=0, ships={"s11": 60})
    col_c = _planet(204, "05:300:05", name="ColTT", b10=12, b16=0, ships={"s11": 60})
    debris_fields = tuple(_debris(f"0{g}:10{i}:05", 2_000_000) for g in (3, 4, 5) for i in range(1, 5))
    st = _hub_state(planets=(empty_origin, col_a, col_b, col_c), targets=debris_fields, r_hi=100_000.0)
    # Give every colony high free slots so all 3 hull-holding colonies execute harvests simultaneously.
    st.raid_stats[FLEET_SLOT_LIMITS_KEY] = {
        str(p.planet_id): {"max_slots": 12, "used_slots": 0, "free_slots": 12} for p in st.planets
    }

    acts = plan_fleet_and_attack_actions(st, config=_cfg())
    recs = [a for a in acts if a.kind == "RECYCLE"]
    assert all(a.planet_id != 201 for a in recs)
    ready_pids = {a.planet_id for a in recs if a.executable_now}
    assert ready_pids == {202, 203, 204}
