"""Unit tests for self-tuning `sweep-value` policy (nearest-first, 2.5d backlog cap, Rubble OFF 72h floor)."""

from __future__ import annotations

import datetime as dt

from backend.combat.sweep_value import (
    RUBBLE_OFF_MIN_AGE_MINUTES,
    RUBBLE_ON_MIN_AGE_MINUTES,
    SWEEP_DEBRIS_BACKLOG_MAX_AGE_SECONDS,
    colony_systems_for_galaxy,
    estimate_empire_recycler_daily_capacity,
    evaluate_debris_backlog_coverage,
    evaluate_sweep_age_floor,
    ring_system_distance,
    select_nearest_stale_systems,
)
from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, QueueJob, Resources


def _make_state(
    *,
    planets: tuple[PlanetState, ...],
    active_queues: tuple[QueueJob, ...] = (),
    researches: dict[str, int] | None = None,
    raid_stats: dict[str, object] | None = None,
    raid_targets: list[dict[str, object]] | None = None,
) -> GameState:
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="cmdr",
        timestamp=dt.datetime(2026, 11, 28, 15, 0, tzinfo=dt.timezone.utc).timestamp(),
        planets=planets,
        active_queues=active_queues,
        researches=researches or {"r5": 12},
        raid_stats=raid_stats or {},
        raid_targets=raid_targets or [],
        active_planet_id=planets[0].planet_id if planets else None,
    )


def _planet(pid: int, coords: str, s11: int = 0, ptype: str = "normal") -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"P{pid}",
        coords=coords,
        temperature=20,
        fields_used=100,
        fields_max=300,
        energy=EnergyBalance(produced=500, used=200),
        resources=Resources(100_000, 100_000, 100_000, 100_000),
        storage=Resources(1_000_000, 1_000_000, 1_000_000, 1_000_000),
        ships={"s11": s11} if s11 > 0 else {},
        planet_type=ptype,
    )


def test_nearest_to_colonies_stale_selection_ring_wrap_and_no_zigzag() -> None:
    st = _make_state(
        planets=(
            _planet(1, "02:380:12", s11=50),
            _planet(2, "02:378:04", s11=50),
            _planet(3, "02:382:04", s11=50),
            _planet(4, "02:100:05", s11=10, ptype="raid"),  # temporary raid colony ignored as anchor
        )
    )
    assert colony_systems_for_galaxy(st, 2) == (378, 380, 382)
    assert ring_system_distance(400, 2) == 2

    # All systems stale -> first block picks systems right on/next to colonies (never 1..10)
    stale_all: set[int] = set(range(1, 401))
    b1 = select_nearest_stale_systems(
        galaxy=2,
        max_count=10,
        colony_systems=colony_systems_for_galaxy(st, 2),
        is_eligible_fn=lambda s: s in stale_all,
    )
    assert len(b1) == 10
    assert all(ring_system_distance(s, 380) <= 10 for _, s in b1)
    assert (2, 1) not in b1

    # Mark 378..387 fresh; next block switches smoothly to 377..368 without zigzagging across 378..387
    stale_all -= set(range(378, 388))
    b2 = select_nearest_stale_systems(
        galaxy=2,
        max_count=10,
        colony_systems=colony_systems_for_galaxy(st, 2),
        is_eligible_fn=lambda s: s in stale_all,
    )
    assert b2 == [(2, s) for s in range(377, 367, -1)]

    # Wrap cleanly across 400 -> 1 when anchor is near edge (396..400 fresh; 1..5 stale)
    stale_edge = set(range(1, 15)) | set(range(385, 396))
    b_wrap = select_nearest_stale_systems(
        galaxy=2,
        max_count=10,
        colony_systems=(399,),
        is_eligible_fn=lambda s: s in stale_edge,
    )
    assert b_wrap[0] == (2, 1)
    assert len(b_wrap) == 10


def test_debris_backlog_2_5d_pause_includes_inflight_and_ignores_own_planets() -> None:
    # 80 docked + 20 in flight = 100 s11 -> at r5=12 daily capacity is ~8.28M -> 2.5d is ~20.7M
    q_rec = QueueJob(
        category="fleet",
        name="Recycle [02:370:05]",
        detail="Outbound · 20 Recycler",
        origin_coords="02:380:12",
    )
    st = _make_state(
        planets=(_planet(1, "02:380:12", s11=80),),
        active_queues=(q_rec,),
        researches={"r5": 12},
    )
    total_s11, cap_one, daily_cap = estimate_empire_recycler_daily_capacity(st)
    assert total_s11 == 100 and cap_one == 25_000 and daily_cap > 0

    # Own-planet debris (even 50M) is ignored and never triggers the pause
    res_own_only = evaluate_debris_backlog_coverage(
        st,
        galaxy_debris_amounts={
            "02:380:12": {"pig_iron": 25_000_000, "metal": 25_000_000, "kryptonite": 0, "spice": 0},
        },
    )
    assert res_own_only["known_debris_res"] == 0
    assert res_own_only["paused"] is False

    # < 2.5 days of capacity stays unpaused; >= 2.5 days pauses automatic sweeps
    below = evaluate_debris_backlog_coverage(
        st,
        galaxy_debris_amounts={
            "02:379:01": {"pig_iron": 5_000_000, "metal": 5_000_000, "kryptonite": 0, "spice": 0},
        },
    )
    assert below["paused"] is False and float(below["backlog_days"]) < 2.5  # type: ignore[arg-type]

    above = evaluate_debris_backlog_coverage(
        st,
        galaxy_debris_amounts={
            "02:379:01": {"pig_iron": 15_000_000, "metal": 15_000_000, "kryptonite": 0, "spice": 0},
        },
    )
    assert above["paused"] is True and float(above["backlog_days"]) >= 2.5  # type: ignore[arg-type]

    # 0 owned Recyclers never falsely pauses due to 0 threshold
    st_empty = _make_state(planets=(_planet(1, "02:380:12", s11=0),))
    empty_res = evaluate_debris_backlog_coverage(
        st_empty,
        galaxy_debris_amounts={
            "02:379:01": {"pig_iron": 1_000_000, "metal": 0, "kryptonite": 0, "spice": 0},
        },
    )
    assert empty_res["paused"] is False


def test_rubblefields_off_72h_floor_ignores_legacy_age_knob_and_lowers_during_event() -> None:
    day_ts = dt.datetime(2026, 11, 28, 15, 0, tzinfo=dt.timezone.utc).timestamp()
    # Even if legacy galaxy_block_max_age_minutes=45 / home_galaxy_sweeps_per_day=24, RubbleOFF keeps >= 72h floor.
    cfg_legacy = StrategyConfig(galaxy_block_max_age_minutes=45, home_galaxy_sweeps_per_day=24)

    off_info = evaluate_sweep_age_floor({"event_calendar": {"entries": []}}, cfg_legacy, now_ts=day_ts)
    assert off_info["rubble_event_active"] is False
    assert off_info["floor_minutes"] == RUBBLE_OFF_MIN_AGE_MINUTES == 4320
    assert int(off_info["effective_max_age_minutes"]) >= 4320  # type: ignore[arg-type]

    cal_on = {
        "entries": [
            {
                "slug": "rubblefields",
                "name": "Rubblefields",
                "start_date": "2026-11-27",
                "end_date": "2026-12-03",
                "active": True,
            }
        ]
    }
    on_info = evaluate_sweep_age_floor({"event_calendar": cal_on}, cfg_legacy, now_ts=day_ts)
    assert on_info["rubble_event_active"] is True
    assert on_info["floor_minutes"] == RUBBLE_ON_MIN_AGE_MINUTES == 720
    assert int(on_info["effective_max_age_minutes"]) >= 720  # type: ignore[arg-type]


def test_debris_backlog_filters_stale_ghost_and_out_of_galaxy_debris() -> None:
    """Scoped backlog drops >72h ghost debris & other galaxies while keeping backwards compatibility."""
    t_now = 1_795_900_000.0
    st = _make_state(planets=(_planet(1, "02:380:12", s11=80),), researches={"r5": 12})
    deb_map: dict[str, dict[str, object]] = {
        "02:100:05": {
            "pig_iron": 2_500_000,
            "metal": 2_500_000,
            "kryptonite": 0,
            "spice": 0,
            "updated_ts": t_now - 10.0 * 3600.0,
        },
        "02:200:05": {
            "pig_iron": 15_000_000,
            "metal": 15_000_000,
            "kryptonite": 0,
            "spice": 0,
            "updated_ts": t_now - 100.0 * 3600.0,
        },
        "03:050:05": {
            "pig_iron": 15_000_000,
            "metal": 15_000_000,
            "kryptonite": 0,
            "spice": 0,
            "updated_ts": t_now - 5.0 * 3600.0,
        },
    }
    raids = [
        {
            "coords": "02:210:05",
            "has_debris": True,
            "debris": {"pig_iron": 12_500_000, "metal": 12_500_000},
            "last_scanned_ts": t_now - 96.0 * 3600.0,
        },
        {
            "coords": "01:010:05",
            "has_debris": True,
            "debris": {"pig_iron": 12_500_000, "metal": 12_500_000},
            "last_scanned_ts": t_now - 1.0 * 3600.0,
        },
    ]

    # Unscoped call preserves legacy unfiltered behavior.
    legacy = evaluate_debris_backlog_coverage(st, galaxy_debris_amounts=deb_map, raid_targets=raids)
    assert legacy["field_count"] == 5
    assert legacy["known_debris_res"] == 115_000_000
    assert legacy["paused"] is True

    # Scoped home-galaxy + 72h freshness drops ghost & cross-galaxy debris.
    scoped = evaluate_debris_backlog_coverage(
        st,
        galaxy_debris_amounts=deb_map,
        raid_targets=raids,
        now_ts=t_now,
        max_age_seconds=SWEEP_DEBRIS_BACKLOG_MAX_AGE_SECONDS,
        allowed_galaxies=(2,),
    )
    assert scoped["field_count"] == 1
    assert scoped["known_debris_res"] == 5_000_000
    assert scoped["paused"] is False

    # Synthetic/no-ts entry in home galaxy counts, and >=2.5d fresh home-galaxy debris still pauses.
    deb_with_fresh = {
        **deb_map,
        "02:250:05": {"pig_iron": 15_000_000, "metal": 15_000_000, "kryptonite": 0, "spice": 0},
    }
    paused_fresh = evaluate_debris_backlog_coverage(
        st,
        galaxy_debris_amounts=deb_with_fresh,
        raid_targets=raids,
        now_ts=t_now,
        max_age_seconds=SWEEP_DEBRIS_BACKLOG_MAX_AGE_SECONDS,
        allowed_galaxies=(2,),
    )
    assert paused_fresh["field_count"] == 2
    assert paused_fresh["known_debris_res"] == 35_000_000
    assert paused_fresh["paused"] is True
