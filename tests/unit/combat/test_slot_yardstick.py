"""Unit tests for unified fleet-slot yardstick, cap formula, and history fallback."""

from __future__ import annotations

import pytest

from backend.combat.flight import estimate_fleet_flight_seconds, flight_slot_value_per_hour
from backend.combat.slot_yardstick import (
    classify_queue_mission,
    compute_colony_slot_cap,
    format_slot_yardstick_hold_tag,
    is_low_value_flight,
    summarize_slot_yardstick,
)
from backend.core.config import StrategyConfig
from backend.core.model import (
    EnergyBalance,
    GameState,
    PlanetState,
    QueueJob,
    Resources,
    extract_in_flight_recycle_coords,
)


def _planet(
    pid: int,
    coords: str,
    *,
    b10: int = 8,
    ships: dict[str, int] | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"P-{pid}",
        coords=coords,
        temperature=20,
        fields_used=50,
        fields_max=300,
        energy=EnergyBalance(5_000, 4_000),
        planet_type="normal",
        buildings={"b10": b10},
        resources=Resources(0, 1_000_000, 1_000_000, 1_000_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        ships=dict(ships or {"s10": 5, "s11": 20}),
    )


def test_flight_slot_value_per_hour_symmetry_and_edge_cases() -> None:
    # 500,000 resource value over 2h RT -> 250,000 res/h regardless of mission label.
    assert flight_slot_value_per_hour(500_000, 7200.0) == 250_000.0
    # 48,000 rubble over 20h RT -> 2,400 res/h.
    assert flight_slot_value_per_hour(48_000, 20 * 3600.0) == 2_400.0
    # Edge cases: zero/negative/non-finite inputs clamp cleanly to 0.0.
    assert flight_slot_value_per_hour(0, 3600.0) == 0.0
    assert flight_slot_value_per_hour(100_000, 0.0) == 0.0
    assert flight_slot_value_per_hour(float("nan"), 3600.0) == 0.0

    # Convoy flight time with Transmitters over 1 system vs distant Recycler flight.
    convoy_rt = estimate_fleet_flight_seconds("02:381:04", "02:380:12", {"s3": 2}, round_trip=True)
    rec_rt = estimate_fleet_flight_seconds("02:381:04", "02:300:12", {"s11": 3}, round_trip=True)
    assert flight_slot_value_per_hour(500_000, convoy_rt) > flight_slot_value_per_hour(48_000, rec_rt) * 10


def test_colony_slot_cap_formula_at_l_hi_0_1_and_4() -> None:
    # Quiet colony: L_hi = 0 -> peak_hi = 0, low_cap = max_slots - reserved_spy_slots.
    assert compute_colony_slot_cap(max_slots=9, reserved_spy_slots=1, l_hi=0.0, sigma=2.0) == (0, 8)
    assert compute_colony_slot_cap(max_slots=9, reserved_spy_slots=0, l_hi=0.0, sigma=2.0) == (0, 9)

    # L_hi = 1, sigma = 2.0 -> ceil(1 + 2*1) = 3 -> low_cap = 9 - 1 - 3 = 5.
    assert compute_colony_slot_cap(max_slots=9, reserved_spy_slots=1, l_hi=1.0, sigma=2.0) == (3, 5)

    # L_hi = 4, sigma = 2.0 -> ceil(4 + 2*2) = 8 -> low_cap = max(0, 9 - 1 - 8) = 0 (or 11 - 1 - 8 = 2).
    assert compute_colony_slot_cap(max_slots=9, reserved_spy_slots=1, l_hi=4.0, sigma=2.0) == (8, 0)
    assert compute_colony_slot_cap(max_slots=11, reserved_spy_slots=1, l_hi=4.0, sigma=2.0) == (8, 2)

    # Hold marker formatting matches spec.
    assert (
        format_slot_yardstick_hold_tag(2, 9)
        == "[Hold: slot kept for higher-yield flights — cap 2 low-value of 9 slots]"
    )


def test_is_low_value_flight_classification_and_override() -> None:
    # No history (R_hi is None) -> nothing is low-value.
    assert is_low_value_flight(kind="RECYCLE", priority="P2", rph=1_000.0, r_hi=None) is False
    assert is_low_value_flight(kind="ATTACK", priority="P2", rph=1_000.0, r_hi=None) is False

    # With R_hi = 150,000 res/h:
    assert is_low_value_flight(kind="RECYCLE", priority="P2", rph=5_000.0, r_hi=150_000.0) is True
    # Rich nearby rubble field >= R_hi overrides low-value classification!
    assert is_low_value_flight(kind="RECYCLE", priority="P2", rph=150_000.0, r_hi=150_000.0) is False
    assert is_low_value_flight(kind="RECYCLE", priority="P2", rph=220_000.0, r_hi=150_000.0) is False

    # ATTACK is never low-value regardless of rph vs R_hi.
    assert is_low_value_flight(kind="ATTACK", priority="P2", rph=80_000.0, r_hi=150_000.0) is False
    assert is_low_value_flight(kind="ATTACK", priority="P2", rph=180_000.0, r_hi=150_000.0) is False

    # Own-planet TRANSPORT flights (hub convoy, supply, loan) are never low-value regardless of rph vs R_hi.
    assert is_low_value_flight(kind="TRANSPORT", priority="P2", rph=250_000.0, r_hi=150_000.0) is False
    assert is_low_value_flight(kind="TRANSPORT", priority="P2", rph=40_000.0, r_hi=150_000.0) is False
    assert is_low_value_flight(kind="TRANSPORT", priority="P1", rph=10_000.0, r_hi=150_000.0) is False
    assert is_low_value_flight(kind="ATTACK", priority="P2", rph=10_000.0, r_hi=150_000.0, is_priority=True) is False


def test_summarize_slot_yardstick_history_fallback_and_legacy_switch() -> None:
    active_p = _planet(101, "02:380:12", b10=8)
    quiet_p = _planet(102, "02:381:04", b10=8, ships={"s11": 20})  # no probes
    partial_p = _planet(103, "02:381:08", b10=8)  # 2 launches (<5 -> empire fallback for H_hi/R_hi)

    queues = (
        QueueJob(
            category="fleet",
            name="Attack → [02:382:01]",
            remaining_text="30m",
            remaining_seconds=1800.0,
            detail="Outbound · 5x s3",
            origin_coords="02:380:12",
        ),
        QueueJob(
            category="fleet",
            name="Recycle → [02:385:09]",
            remaining_text="19h",
            remaining_seconds=68400.0,
            detail="Outbound · 3x s11",
            origin_coords="02:380:12",
        ),
        QueueJob(
            category="fleet",
            name="Recycle → [02:386:02]",
            remaining_text="20h",
            remaining_seconds=72000.0,
            detail="Outbound · 3x s11",
            origin_coords="02:381:04",
        ),
    )
    history = {
        "empire": {
            "hi_count_24h": 26,
            "hi_rt_count": 26,
            "hi_mean_rt_h": 2.0,
            "r_hi": 180_000.0,
            "r_hi_count": 26,
            "raid_r_hi": 190_000.0,
            "raid_r_hi_count": 14,
        },
        "by_planet": {
            "101": {
                "hi_count_24h": 24,
                "hi_rt_count": 24,
                "hi_mean_rt_h": 1.0,  # L_hi = 24/24 * 1 = 1.0 -> peak_hi = 3 -> low_cap = 9 - 1 - 3 = 5
                "r_hi": 200_000.0,
                "r_hi_count": 24,
                "raid_r_hi": 210_000.0,
                "raid_r_hi_count": 12,
            },
            "103": {
                "hi_count_24h": 2,
                "hi_rt_count": 2,
                "hi_mean_rt_h": 12.0,  # ignored (<5 -> uses empire H_hi=2.0h) -> L_hi = (2/24)*2 = 0.167
                "r_hi": 50_000.0,
                "r_hi_count": 2,  # ignored (<5 -> uses empire R_hi=180,000)
            },
        },
        "recent_classes": [],
    }
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=1_700_000_000.0,
        active_planet_id=101,
        planets=(active_p, quiet_p, partial_p),
        active_queues=queues,
        raid_stats={"slot_yardstick_history": history},
    )

    # Default colony_escape_reserved_slots=1 reserves 1 P0 escape slot on every 2+-slot colony (max_slots=8).
    snap_def = summarize_slot_yardstick(st, StrategyConfig(slot_yardstick_enabled=True, slot_reserve_sigma=2.0))
    c101_def = snap_def.colony_for(101)
    assert c101_def is not None
    assert c101_def.max_slots == 8
    assert c101_def.low_cap == 4
    assert snap_def.colony_for(102).low_cap == 8
    assert snap_def.colony_for(103).low_cap == 6

    snap = summarize_slot_yardstick(
        st, StrategyConfig(slot_yardstick_enabled=True, slot_reserve_sigma=2.0, colony_escape_reserved_slots=0)
    )
    c101 = snap.colony_for(101)
    c102 = snap.colony_for(102)
    c103 = snap.colony_for(103)
    assert c101 is not None and c102 is not None and c103 is not None

    assert c101.max_slots == 9
    assert c101.in_flight_high == 1
    assert c101.in_flight_low == 1
    assert c101.L_hi == pytest.approx(1.0)
    assert c101.peak_hi == 3
    assert c101.low_cap == 5
    assert c101.R_hi == 200_000.0
    assert c101.cap_active is True

    # Quiet colony keeps all non-escape slots (L_hi = 0, no spy probes -> low_cap = 9 when colony reserve=0).
    assert c102.L_hi == 0.0
    assert c102.peak_hi == 0
    assert c102.low_cap == 9
    assert c102.in_flight_low == 1

    # Partial colony (<5 rows) uses empire H_hi and R_hi fallback cleanly.
    assert c103.R_hi == 180_000.0
    assert c103.H_hi == pytest.approx(2.0)
    assert c103.L_hi == pytest.approx(2.0 / 24.0 * 2.0, rel=1e-3)
    assert c103.peak_hi == 1
    assert c103.low_cap == 7

    # Legacy off-switch disables cap cleanly (respecting default reserve=1 unless overridden).
    off_snap = summarize_slot_yardstick(st, StrategyConfig(slot_yardstick_enabled=False))
    assert off_snap.colony_for(101).cap_active is False
    assert off_snap.colony_for(101).low_cap == 8

    # No history (<5 empire rows) -> no cap applies (respecting default reserve=1).
    no_hist_st = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=1_700_000_000.0,
        active_planet_id=101,
        planets=(active_p,),
        active_queues=queues,
        raid_stats={"slot_yardstick_history": {"empire": {"hi_count_24h": 3, "r_hi": 180_000.0, "r_hi_count": 3}}},
    )
    no_hist_snap = summarize_slot_yardstick(no_hist_st, StrategyConfig())
    assert no_hist_snap.colony_for(101).R_hi is None
    assert no_hist_snap.colony_for(101).cap_active is False
    assert no_hist_snap.colony_for(101).low_cap == 8


def test_in_flight_attack_never_counts_as_low_class() -> None:
    p1 = _planet(101, "02:380:12", b10=13, ships={"s11": 20})
    queues = (
        QueueJob(
            category="fleet",
            name="Attack → [02:357:08]",
            remaining_text="2h",
            remaining_seconds=7200.0,
            origin_coords="02:380:12",
        ),
        QueueJob(
            category="fleet",
            name="Recycle → [02:360:05]",
            remaining_text="2h",
            remaining_seconds=7200.0,
            origin_coords="02:380:12",
        ),
    )
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=1_700_000_000.0,
        active_planet_id=101,
        planets=(p1,),
        active_queues=queues,
        raid_stats={
            "slot_yardstick_history": {
                "empire": {
                    "hi_count_24h": 10,
                    "hi_rt_count": 10,
                    "hi_mean_rt_h": 2.0,
                    "r_hi": 200_000.0,
                    "r_hi_count": 10,
                },
                "by_planet": {
                    "101": {
                        "hi_count_24h": 10,
                        "hi_rt_count": 10,
                        "hi_mean_rt_h": 2.0,
                        "r_hi": 200_000.0,
                        "r_hi_count": 10,
                    }
                },
                "recent_classes": [
                    {"pid": 101, "kind": "ATTACK", "target_coords": "02:357:08", "slot_class": "low"},
                    {"pid": 101, "kind": "RECYCLE", "target_coords": "02:360:05", "slot_class": "low"},
                ],
            }
        },
    )
    c101 = summarize_slot_yardstick(st, StrategyConfig(slot_yardstick_enabled=True)).colony_for(101)
    assert c101 is not None
    assert c101.in_flight_high == 1
    assert c101.in_flight_low == 1


def test_live_queue_shapes_with_recyclers_classify_high_and_event_separately_from_low() -> None:
    p1 = _planet(101, "02:380:12", b10=14, ships={"s11": 50, "s3": 20})
    queues = (
        QueueJob(
            category="fleet",
            name="Transport → [02:381:10] #TE Planet",
            remaining_text="45m",
            remaining_seconds=2700.0,
            detail="Outbound · 60 Recycler, 10 Large transport",
            origin_coords="02:380:12",
        ),
        QueueJob(
            category="fleet",
            name="Station → [02:381:04] Colony",
            remaining_text="50m",
            remaining_seconds=3000.0,
            detail="Outbound · 15 Recycler",
            origin_coords="02:380:12",
        ),
        QueueJob(
            category="fleet",
            name="Recycle → [02:385:09] Debris",
            remaining_text="12h",
            remaining_seconds=43_200.0,
            detail="Outbound · 3 Recycler",
            origin_coords="02:380:12",
        ),
        QueueJob(
            category="fleet",
            name="Recycle → [02:386:02] Debris",
            remaining_text="1h",
            remaining_seconds=3600.0,
            detail="Outbound · 2 Recycler",
            origin_coords="02:380:12",
        ),
        QueueJob(
            category="fleet",
            name="Attack → [02:357:08] Spacia Planet",
            remaining_text="30m",
            remaining_seconds=1800.0,
            detail="Outbound · 40 Large transport, 10 Transmitter",
            origin_coords="02:380:12",
        ),
        QueueJob(
            category="fleet",
            name="Attack → [02:358:02] Recycle Hub",
            remaining_text="35m",
            remaining_seconds=2100.0,
            detail="Outbound · 20 Large transport",
            origin_coords="02:380:12",
        ),
    )
    assert [classify_queue_mission(q) for q in queues] == [
        "TRANSPORT",
        "STATION",
        "RECYCLE",
        "RECYCLE",
        "ATTACK",
        "ATTACK",
    ]
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=1_700_000_000.0,
        active_planet_id=101,
        planets=(p1,),
        active_queues=queues,
        raid_stats={
            "slot_yardstick_history": {
                "empire": {
                    "hi_count_24h": 10,
                    "hi_rt_count": 10,
                    "hi_mean_rt_h": 2.0,
                    "r_hi": 200_000.0,
                    "r_hi_count": 10,
                },
                "by_planet": {
                    "101": {
                        "hi_count_24h": 10,
                        "hi_rt_count": 10,
                        "hi_mean_rt_h": 2.0,
                        "r_hi": 200_000.0,
                        "r_hi_count": 10,
                    }
                },
                "recent_classes": [
                    {"pid": 101, "kind": "RECYCLE", "target_coords": "02:385:09", "slot_class": "low"},
                    {"pid": 101, "kind": "RECYCLE", "target_coords": "02:386:02", "slot_class": "event"},
                ],
            }
        },
    )
    assert extract_in_flight_recycle_coords(st) == {"02:385:09", "02:386:02"}
    snap = summarize_slot_yardstick(st, StrategyConfig(slot_yardstick_enabled=True))
    c101 = snap.colony_for(101)
    assert c101 is not None
    assert (c101.in_flight_high, c101.in_flight_low, c101.in_flight_event) == (4, 1, 1)
    assert (snap.empire.in_flight_high, snap.empire.in_flight_low, snap.empire.in_flight_event) == (4, 1, 1)
