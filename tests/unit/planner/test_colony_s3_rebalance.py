"""Tests for non-Hub colony surplus `s3` rebalancing and `_escape_convoy_sizing` Rubblefields key parity."""

from __future__ import annotations

from dataclasses import replace

from backend.combat.flight import parse_station_ships_spec
from backend.core.colony_escape_reserve import (
    COLONY_PEAK_MKS_24H_META_KEY,
    compute_colony_escape_reserves,
    reserved_s3_for_planet,
)
from backend.core.config import StrategyConfig
from backend.core.event_rules import resolve_rubblefields_event_state
from backend.core.hub_drain import HUB_SPARE_RAID_S3_KEEP
from backend.core.model import (
    EnergyBalance,
    FleetAlert,
    GameState,
    PlanetState,
    PlannedAction,
    QueueJob,
    Resources,
)
from backend.planner.heuristics import plan_colony_escape_station_actions
from backend.planner.heuristics._colony_s3_rebalance import (
    CARGO_S3_REBALANCE_TAG,
    DONOR_KEEP_ABOVE_RESERVE,
    HUB_MIN_OPERATIONAL_S3,
    LENDABLE_PIG_POOL_S3,
    PER_COLONY_WAVE_CAP_S3,
)
from backend.planner.heuristics._escape_convoy_sizing import compute_colony_waiting_cargo_needs
from backend.session.executor._missions_helpers import resolve_station_ships

BASE_TS: float = 1_795_680_000.0
RESEARCH: dict[str, int] = {"r4": 8, "r5": 8, "r6": 6, "r8": 6, "r9": 4, "r10": 4, "r15": 2}


def _planet(
    pid: int,
    coords: str,
    name: str,
    *,
    ptype: str = "normal",
    fields_max: int = 350,
    b8: int = 0,
    b9: int = 8,
    b10: int = 6,
    resources: Resources | None = None,
    storage: Resources | None = None,
    ships: dict[str, int] | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        planet_type=ptype,
        temperature=20,
        fields_used=80,
        fields_max=fields_max,
        resources=resources or Resources(0, 0, 0, 50_000),
        storage=storage or Resources(100_000_000, 100_000_000, 100_000_000, 100_000_000),
        energy=EnergyBalance(10_000, 2_000),
        buildings={"b1": 20, "b2": 15, "b3": 20, "b4": 12, "b5": 10, "b8": b8, "b9": b9, "b10": b10},
        ships=dict(ships or {}),
    )


def _state(
    *planets: PlanetState,
    queues: tuple[QueueJob, ...] = (),
    alerts: tuple[FleetAlert, ...] = (),
    raid_stats: dict[str, object] | None = None,
    ts: float = BASE_TS,
) -> GameState:
    return GameState(
        universe_id=31,
        user_id=103603,
        nickname="Hero",
        timestamp=ts,
        planets=tuple(planets),
        active_planet_id=planets[0].planet_id if planets else None,
        researches=dict(RESEARCH),
        specs={},
        active_queues=queues,
        fleet_alerts=alerts,
        raid_stats=dict(raid_stats) if raid_stats is not None else {},
    )


def _cfg(**overrides: object) -> StrategyConfig:
    base: dict[str, object] = {
        "allow_transport": True,
        "allow_multi_planet": True,
        "allow_raids": True,
        "allow_fleetsave": True,
        "hub_convoy_enabled": True,
        "colony_escape_reserve_max_per_planet": 25,
        "max_planets": 4,
    }
    base.update(overrides)
    return StrategyConfig(**base)  # type: ignore[arg-type]


def test_live_like_hub_zero_s3_rebalances_capped_colony_hub_and_waiting_cargo() -> None:
    """When Hub has 0 `s3`, surplus colony `#TT` (250 `s3`) feeds capped colony first, Hub second, waiting cargo third."""
    hub = _planet(
        1,
        "02:380:12",
        "#PP",
        b8=12,
        b9=13,
        b10=10,
        resources=Resources(24_500_000, 2_000_000, 29_800_000, 5_000_000),
        ships={"s3": 0, "s16": 2},
    )
    donor_tt = _planet(
        2,
        "02:379:05",
        "#TT",
        resources=Resources(100_000, 200_000, 100_000, 200_000),
        ships={"s3": 250},
    )
    col_capped = _planet(
        3,
        "02:378:04",
        "#C1",
        resources=Resources(0, 25_900_000, 500_000, 150_000),
        storage=Resources(51_200_000, 25_600_000, 25_600_000, 25_600_000),
        ships={"s3": 25},
    )
    col_waiting = _planet(
        4,
        "02:380:08",
        "#C2",
        resources=Resources(0, 49_900_000, 500_000, 150_000),
        storage=Resources(100_000_000, 100_000_000, 100_000_000, 100_000_000),
        ships={"s3": 25},
    )
    st = _state(
        hub,
        donor_tt,
        col_capped,
        col_waiting,
        raid_stats={COLONY_PEAK_MKS_24H_META_KEY: {"2": 6_250_000}},
    )
    cfg = _cfg(max_planets=4)

    acts = plan_colony_escape_station_actions(st, cfg, now_ts=BASE_TS)
    assert [(a.priority, a.kind, a.planet_id, a.target_id) for a in acts] == [
        ("P2", "STATION", 2, 3),  # 1. Capped 101% storage colony first!
        ("P2", "STATION", 2, 1),  # 2. Hub operational pool second!
        ("P2", "STATION", 2, 4),  # 3. Waiting cargo colony third!
    ]
    assert all(CARGO_S3_REBALANCE_TAG in a.reason and a.executable_now for a in acts)
    assert "capped 101%" in acts[0].reason
    assert acts[0].target_level == PER_COLONY_WAVE_CAP_S3
    assert acts[1].target_level == HUB_MIN_OPERATIONAL_S3
    assert acts[2].target_level == PER_COLONY_WAVE_CAP_S3

    # Donor keeps >= reserve (25) + DONOR_KEEP_ABOVE_RESERVE (50) = 75 docked s3
    total_sent = sum(parse_station_ships_spec(a.target_name).get("s3", 0) for a in acts)
    donor_resv = reserved_s3_for_planet(st, cfg, donor_tt.planet_id, now_ts=BASE_TS)
    assert donor_resv == 25
    assert 250 - total_sent >= donor_resv + DONOR_KEEP_ABOVE_RESERVE

    # Every emitted action passes executor `resolve_station_ships` with zero reserve clipping or abort
    by_pid = {p.planet_id: p for p in st.planets}
    for act in acts:
        dest = by_pid[int(act.target_id or 0)]
        ships, err = resolve_station_ships(donor_tt, dest, act, reserved_s3=donor_resv)
        assert err is None
        assert ships == {"s3": act.target_level}


def test_rebalance_tier4_lendable_pig_hub_p1_cap_and_multi_donor_spread() -> None:
    """Tier-4 lendable Pig iron gets loan pool, Hub respects `HUB_SPARE_RAID_S3_KEEP`, and multi-donors spread."""
    hub = _planet(
        1,
        "02:380:12",
        "#PP",
        b8=12,
        b9=13,
        resources=Resources(20_000_000, 1_000_000, 10_000_000, 1_000_000),
        ships={"s3": 0, "s16": 2},
    )
    donor_tt = _planet(2, "02:379:05", "#TT", resources=Resources(0, 100_000, 0, 50_000), ships={"s3": 250})
    donor_gg = _planet(3, "02:381:07", "#GG", resources=Resources(0, 100_000, 0, 50_000), ships={"s3": 286})
    col_pig_lender = _planet(
        4,
        "02:380:06",
        "#PIG",
        resources=Resources(8_000_000, 0, 0, 150_000),
        ships={"s3": 25},
    )
    col_wait_build = _planet(
        5,
        "02:380:09",
        "#BLD",
        resources=Resources(100_000, 30_000_000, 0, 150_000),
        ships={"s3": 25},
    )
    p1_wait_pig = PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=5,
        planet_coords="02:380:09",
        target_id=1,
        target_name="Pig iron mine",
        target_level=30,
        missing=Resources(4_000_000, 0, 0, 0),
        reason="Wait Pig iron",
        executable_now=False,
    )
    p1_hub_big = PlannedAction(
        priority="P1",
        kind="TRANSPORT",
        planet_id=1,
        planet_coords="02:380:12",
        target_id=5,
        target_name="Transport -> 02:380:09",
        reason="Hub loan: 30M Pig [150x s3]",
        executable_now=True,
    )
    st = _state(
        hub,
        donor_tt,
        donor_gg,
        col_pig_lender,
        col_wait_build,
        raid_stats={COLONY_PEAK_MKS_24H_META_KEY: {"2": 6_250_000, "3": 6_250_000, "4": 6_250_000}},
    )
    acts = plan_colony_escape_station_actions(
        st,
        _cfg(max_planets=5),
        existing_plan=[p1_wait_pig],
        p1_transports=[p1_hub_big],
        now_ts=BASE_TS,
    )
    by_tgt = {a.target_id: a for a in acts}
    assert set(by_tgt) == {1, 4, 5}
    # Hub requested 150x s3 in p1_transports, capped at HUB_SPARE_RAID_S3_KEEP (100)
    assert by_tgt[1].target_level == HUB_SPARE_RAID_S3_KEEP
    # Waiting cargo colony capped at PER_COLONY_WAVE_CAP_S3 (60)
    assert by_tgt[5].target_level == PER_COLONY_WAVE_CAP_S3
    # Lendable Pig iron colony with 0 unreserved s3 receives LENDABLE_PIG_POOL_S3 (25)
    assert by_tgt[4].target_level == LENDABLE_PIG_POOL_S3
    assert "Pig iron loan pool" in by_tgt[4].reason


def test_rebalance_anti_pingpong_hostile_guard_and_donor_reserve_protection() -> None:
    """Anti-pingpong (6h cooldown & inbound STATION), hostile alerts, and donor reserve/keep floor are strictly enforced."""
    hub = _planet(1, "02:380:12", "#PP", b8=12, b9=13, resources=Resources(10_000_000, 0, 0, 500_000), ships={"s3": 0})
    donor_tt = _planet(2, "02:379:05", "#TT", resources=Resources(0, 100_000, 0, 200_000), ships={"s3": 250})
    col_capped = _planet(
        3,
        "02:378:04",
        "#C1",
        resources=Resources(0, 25_900_000, 0, 150_000),
        storage=Resources(51_200_000, 25_600_000, 25_600_000, 25_600_000),
        ships={"s3": 25},
    )
    cfg = _cfg(max_planets=3)

    # 1. Donor with station_received_within_6h is skipped (no ping-pong)
    st_donor_cd = _state(
        hub,
        donor_tt,
        col_capped,
        raid_stats={"station_s11_received_6h": {"2": BASE_TS - 3600.0}},
    )
    assert plan_colony_escape_station_actions(st_donor_cd, cfg, now_ts=BASE_TS) == []

    # 2. Recipient with station_received_within_6h or inbound STATION is skipped
    q_inbound_hub = QueueJob(
        "fleet",
        "Station -> [02:380:12] #PP",
        detail="Outbound · 20 Transmitter",
        origin_coords="02:379:05",
        remaining_seconds=600.0,
    )
    st_dest_blocked = _state(
        hub,
        donor_tt,
        col_capped,
        queues=(q_inbound_hub,),
        raid_stats={"station_s11_received_6h": {"3": BASE_TS - 1800.0}},
    )
    assert plan_colony_escape_station_actions(st_dest_blocked, cfg, now_ts=BASE_TS) == []

    # 3. Open hostile attack alert blocks all rebalancing
    alert = FleetAlert(
        mission="ATTACK",
        hostile=True,
        summary="Enemy Attack -> [02:380:12]",
        target_coords="02:380:12",
        target_name="#PP",
        remaining_seconds=120.0,
        arrival_ts=BASE_TS + 120.0,
        source="fadata",
    )
    st_hostile = _state(hub, donor_tt, col_capped, alerts=(alert,))
    assert plan_colony_escape_station_actions(st_hostile, cfg, now_ts=BASE_TS) == []

    # 4. Donor at 60 s3 (25 reserve + 50 keep = 75 > 60) donates 0 and never touches reserve
    donor_low = replace(donor_tt, ships={"s3": 60})
    st_low = _state(
        hub,
        donor_low,
        col_capped,
        raid_stats={COLONY_PEAK_MKS_24H_META_KEY: {"2": 6_250_000}},
    )
    assert reserved_s3_for_planet(st_low, cfg, 2, now_ts=BASE_TS) == 25
    assert plan_colony_escape_station_actions(st_low, cfg, now_ts=BASE_TS) == []

    # 5. Donor with < 200 Spice fuel is skipped
    donor_dry = replace(donor_tt, resources=Resources(0, 100_000, 0, 100))
    assert plan_colony_escape_station_actions(_state(hub, donor_dry, col_capped), cfg, now_ts=BASE_TS) == []

    # 6. Small surplus (3 s3 above reserve + keep) still relieves capped >=85% colony, but skips Hub (min 5)
    donor_tiny_surp = replace(donor_tt, ships={"s3": 25 + DONOR_KEEP_ABOVE_RESERVE + 3})
    st_tiny = _state(
        hub,
        donor_tiny_surp,
        col_capped,
        raid_stats={COLONY_PEAK_MKS_24H_META_KEY: {"2": 6_250_000}},
    )
    acts_tiny = plan_colony_escape_station_actions(st_tiny, cfg, now_ts=BASE_TS)
    assert [(a.planet_id, a.target_id, a.target_level) for a in acts_tiny] == [(2, 3, 3)]


def test_escape_convoy_sizing_reads_rubblefields_event_active_key() -> None:
    """`_escape_convoy_sizing` checks `event_active` (matching `_hub_convoy.py`) even after Space Pass claim."""
    hub = _planet(1, "02:380:12", "#PP", b8=12, b9=13, resources=Resources(0, 1_000_000, 1_000_000, 500_000))
    # Colony with 0 docked s3 (no primary hulls) + 20 s11 recyclers (20 * 25k = 500k cap = 2x s3) + 7.0M waiting Metal.
    # Outside Rubblefields week, all 20 s11 assist (reducing extra_cargo_s3 by 2); during Rubblefields
    # week (`event_active=True`, even when Space Pass `active=False`), all 20 s11 stay reserved for rubble!
    col = _planet(
        2,
        "02:380:06",
        "#C1",
        resources=Resources(0, 7_000_000, 0, 200_000),
        ships={"s11": 20},
    )
    cfg = _cfg(max_planets=2, full_events_mode=False, event_calendar_enabled=True, rubble_event_enabled=True)

    # Active Rubblefields week whose Space Pass task is ALREADY claimed -> event_active=True, active=False!
    rs_rubble_claimed: dict[str, object] = {
        "event_calendar": {
            "entries": [
                {
                    "slug": "rubblefields",
                    "name": "Rubblefields",
                    "active": True,
                }
            ]
        },
        "space_pass_status": {
            "read_ts": BASE_TS - 60.0,
            "tasks": [{"name": "Recycle rubblefields", "done": 100, "goal": 100, "free_collected": True}],
        },
    }
    st_rubble = _state(hub, col, raid_stats=rs_rubble_claimed)
    ev = resolve_rubblefields_event_state(st_rubble, cfg, now_ts=BASE_TS)
    assert ev["event_active"] is True and ev["active"] is False

    plan_rub = compute_colony_escape_reserves(st_rubble, cfg, now_ts=BASE_TS)
    _wait_rub, extra_rub, _ = compute_colony_waiting_cargo_needs(st_rubble, cfg, plan_rub, now_ts=BASE_TS)

    st_plain = _state(hub, col, raid_stats={})
    plan_plain = compute_colony_escape_reserves(st_plain, cfg, now_ts=BASE_TS)
    _wait_plain, extra_plain, _ = compute_colony_waiting_cargo_needs(st_plain, cfg, plan_plain, now_ts=BASE_TS)

    assert extra_rub.get(2, 0) > extra_plain.get(2, 0)
    assert extra_rub[2] - extra_plain.get(2, 0) == 2
