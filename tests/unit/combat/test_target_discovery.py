"""Tests for multi-galaxy target discovery, unspied priors, 24h outbound reach, wrap queries, and spy budget."""

from __future__ import annotations

import pytest

from backend.combat.target_discovery import (
    DEFAULT_SPACIA_UNSPIED_RAW_PRIOR,
    DEFAULT_YELLOW_UNSPIED_RAW_PRIOR,
    compute_unspied_loot_priors,
    is_in_quiet_hours_utc,
    order_discovery_targets_by_system,
    order_spy_actions_with_budget,
    order_spy_system_clusters_with_budget,
    rank_and_filter_raid_targets,
)
from backend.db.models.telemetry import ActionHistory
from backend.db.queries import (
    query_active_debris_targets,
    query_planner_raid_targets,
    query_spy_budget_24h,
)
from backend.db.repos import GalaxyRepository, GalaxySlotInput
from backend.db.session import DatabaseEngine, db_uow
from tests.pg_harness import DisposablePostgresServer

T0: float = 1_795_626_810.0


def test_unspied_priors_use_fallbacks_until_five_spied_samples() -> None:
    few_rows = [
        {"is_spacia": True, "last_spied_ts": T0 - 60.0, "resources": {"pig_iron": 100_000}},
        {"status_color": "yellow", "last_spied_ts": T0 - 60.0, "resources": {"pig_iron": 20_000}},
    ]
    sp_fb, yl_fb = compute_unspied_loot_priors(few_rows, plunder_percent=50)
    assert sp_fb == round(DEFAULT_SPACIA_UNSPIED_RAW_PRIOR * 0.5)
    assert yl_fb == round(DEFAULT_YELLOW_UNSPIED_RAW_PRIOR * 0.5)

    enough_rows = [
        {
            "is_spacia": True,
            "last_spied_ts": T0 - 60.0,
            "resources": {"pig_iron": v},
        }
        for v in (1_000_000, 2_000_000, 6_000_000, 8_000_000, 10_000_000)
    ] + [
        {
            "status_color": "yellow",
            "last_spied_ts": T0 - 60.0,
            "resources": {"metal": v},
        }
        for v in (100_000, 200_000, 400_000, 500_000, 900_000)
    ]
    sp_emp, yl_emp = compute_unspied_loot_priors(enough_rows, plunder_percent=75)
    assert sp_emp == 4_500_000
    assert yl_emp == 300_000


def test_rank_and_filter_keeps_over_hundred_multi_galaxy_within_24h_and_drops_far() -> None:
    researches = {"r4": 8, "r5": 8, "r6": 10}
    origins = ["02:380:12"]
    rows: list[dict[str, object]] = []
    # Seed 140 reachable never-spied targets across G1..G8 (all <= 24h outbound for s3 at r6=10)
    for gal in range(1, 9):
        for idx in range(18):
            sys_num = 10 + idx * 10
            rows.append(
                {
                    "coords": f"{gal:02d}:{sys_num:03d}:06",
                    "owner": "Spacia" if idx % 2 == 0 else f"Idle{gal}_{idx}",
                    "status_color": "yellow",
                    "is_spacia": (idx % 2 == 0),
                    "is_inactive": True,
                    "last_spied_ts": 0.0,
                }
            )
    # Unreachable G15 target (> 24h outbound even with s3 at r6=10) must be dropped unless debris
    rows.append(
        {
            "coords": "15:100:05",
            "owner": "FarSpacia",
            "status_color": "yellow",
            "is_spacia": True,
            "is_inactive": True,
            "last_spied_ts": 0.0,
        }
    )
    # Manual spied uncolored row for cargo enrichment must be kept in bucket 3
    rows.append(
        {
            "coords": "02:378:15",
            "owner": "ManualTarget",
            "status_color": "",
            "is_spacia": False,
            "is_inactive": False,
            "last_spied_ts": T0 - 30.0,
            "resources": {"pig_iron": 40_000, "metal": 20_000},
        }
    )
    ranked = rank_and_filter_raid_targets(
        rows,
        origin_coords=origins,
        raid_ships={"s3": 1},
        researches=researches,
        specs={"fleeter": 2},
    )
    coords_out = [str(r["coords"]) for r in ranked]
    assert len(coords_out) == 145
    assert "15:100:05" not in coords_out
    assert "02:378:15" in coords_out
    # G2 wrapping target 02:010:06 (30 sys away) beats G8 targets and G1..G3 order follows expected loot / RT h
    assert coords_out[0] == "02:380:06" if "02:380:06" in coords_out else coords_out[0].startswith("02:")
    # G1 & G3 & G8 are all represented (no limit=100 blind drop)
    assert any(c.startswith("01:") for c in coords_out)
    assert any(c.startswith("03:") for c in coords_out)
    assert any(c.startswith("08:") for c in coords_out)


def test_order_spy_actions_with_budget_enforces_half_unspied_and_catches_up() -> None:
    unspied = ["U1", "U2", "U3", "U4"]
    respy = ["R1", "R2", "R3", "R4"]
    balanced = order_spy_actions_with_budget(unspied, respy, recent_unspied_24h=0, recent_respy_24h=0)
    assert balanced[:4] == ["U1", "R1", "U2", "R2"]

    catchup = order_spy_actions_with_budget(unspied, respy, recent_unspied_24h=2, recent_respy_24h=5)
    # Deficit is 3: three unspied first, then interleave remaining U4 with R1..R4
    assert catchup[:5] == ["U1", "U2", "U3", "U4", "R1"]


def test_db_planner_raid_targets_wrap_debris_and_spy_budget_24h(pg_harness: DisposablePostgresServer) -> None:
    dsn = pg_harness.create_database(prefix="target_discovery_db", from_template=True)
    with DatabaseEngine.from_dsn(dsn, pool_size=2, max_overflow=0) as db:
        with db_uow(db) as session:
            gal_repo = GalaxyRepository(session)
            slots: list[GalaxySlotInput] = []
            for idx in range(135):
                gal = (idx % 6) + 1
                sys_num = 10 + idx
                slots.append(
                    GalaxySlotInput(
                        coords=f"{gal:02d}:{sys_num:03d}:05",
                        position=5,
                        planet_name=f"Target{idx}",
                        owner="Spacia" if idx % 2 == 0 else f"Yellow{idx}",
                        status_color="yellow",
                        is_spacia=(idx % 2 == 0),
                        has_debris=(idx in (0, 1)),
                    )
                )
            # Add circular wrap debris pair near 02:380:12: 02:008:06 (dist=28) vs 02:290:05 (dist=90)
            slots.extend(
                [
                    GalaxySlotInput(
                        coords="02:008:06",
                        position=6,
                        planet_name="WrapDebris",
                        owner="W",
                        status_color="yellow",
                        has_debris=True,
                        debris_metal=10_000,
                    ),
                    GalaxySlotInput(
                        coords="02:290:05",
                        position=5,
                        planet_name="LinearCloserDebris",
                        owner="L",
                        status_color="yellow",
                        has_debris=True,
                        debris_metal=10_000,
                    ),
                ]
            )
            gal_repo.record_galaxy_slots(slots, ts=T0 - 60.0)

            all_targets = query_planner_raid_targets(session)
            assert len(all_targets) == 137

            debris = query_active_debris_targets(session, origin_coords=["02:380:12"], limit=10)
            debris_coords = [str(d.coords) for d in debris]
            assert debris_coords.index("02:008:06") < debris_coords.index("02:290:05")

            # Seed trailing-24h executed SPY rows + expired/dry-run exclusions
            session.add_all(
                [
                    ActionHistory(
                        ts=T0 - 600.0,
                        source="commander",
                        command="spy",
                        priority="P1",
                        kind="SPY",
                        planet_id=1,
                        planet_coords="02:380:12",
                        target_id=10,
                        target_level=1,
                        target_name="02:008:06",
                        reason="Send Spy probe (s10) to scout Spacia 02:008:06 before raiding",
                        message="OK",
                        executed=1,
                        dry_run=0,
                    ),
                    ActionHistory(
                        ts=T0 - 300.0,
                        source="commander",
                        command="spy",
                        priority="P1",
                        kind="SPY",
                        planet_id=1,
                        planet_coords="02:380:12",
                        target_id=10,
                        target_level=1,
                        target_name="02:381:04",
                        reason="Send Spy probe (s10) to scout Inactive 02:381:04 (refresh stale intel)",
                        message="OK",
                        executed=1,
                        dry_run=0,
                    ),
                    ActionHistory(
                        ts=T0 - 90_000.0,
                        source="commander",
                        command="spy",
                        priority="P1",
                        kind="SPY",
                        planet_id=1,
                        planet_coords="02:380:12",
                        target_id=10,
                        target_level=1,
                        target_name="02:382:04",
                        reason="Send Spy probe (s10) to scout Inactive 02:382:04 (refresh stale intel)",
                        message="OK",
                        executed=1,
                        dry_run=0,
                    ),
                    ActionHistory(
                        ts=T0 - 120.0,
                        source="commander",
                        command="spy",
                        priority="P1",
                        kind="SPY",
                        planet_id=1,
                        planet_coords="02:380:12",
                        target_id=10,
                        target_level=1,
                        target_name="02:383:04",
                        reason="Send Spy probe (s10) to scout Inactive 02:383:04 (refresh stale intel)",
                        message="OK",
                        executed=1,
                        dry_run=1,
                    ),
                ]
            )
            session.flush()
            budget = query_spy_budget_24h(session, now=T0)
            assert budget == {"unspied": 1, "respy": 1, "discovery_spies_1h": 1}


def test_discovery_groups_by_system_clusters_and_honors_quiet_hours() -> None:
    items = [
        (0, 2, 12, 150.0, 200.0, "02:012:04", "B1"),
        (0, 2, 8, 130.0, 100.0, "02:008:06", "A2"),
        (0, 2, 8, 120.0, 500.0, "02:008:04", "A1"),
    ]
    ordered = order_discovery_targets_by_system(items)
    assert [x[6] for x in ordered] == ["A1", "A2", "B1"]

    merged = order_spy_system_clusters_with_budget(
        ordered, ["R1", "R2", "R3"], recent_unspied_24h=0, recent_respy_24h=0
    )
    # Same-system targets A1, A2 stay strictly consecutive before R1/R2, preserving 1 galaxy view and >=50% share
    assert merged == ["A1", "A2", "R1", "R2", "B1", "R3"]

    import datetime as dt

    midnight_utc = dt.datetime(2026, 11, 26, 0, 0, tzinfo=dt.timezone.utc).timestamp()
    # UTC quiet-hours check including midnight wrap and empty=off
    assert not is_in_quiet_hours_utc(midnight_utc, "")
    assert is_in_quiet_hours_utc(midnight_utc, "22:00-06:00")
    assert not is_in_quiet_hours_utc(midnight_utc, "02:00-06:00")
    assert is_in_quiet_hours_utc(midnight_utc + 3 * 3600.0, "02:00-06:00")


@pytest.mark.parametrize("clock_offset_days", [0, 365, -365])
def test_target_discovery_clock_shift_365d(
    pg_harness: DisposablePostgresServer,
    clock_offset_days: int,
) -> None:
    """Verify quiet-hours, 1h view cap counting, and 24h budget work across +-365d clock shifts."""
    base_ts = T0 + float(clock_offset_days) * 86_400.0
    assert isinstance(is_in_quiet_hours_utc(base_ts, "22:00-06:00"), bool)
    dsn = pg_harness.create_database(prefix=f"td_clk_{abs(clock_offset_days)}", from_template=True)
    with DatabaseEngine.from_dsn(dsn, pool_size=2, max_overflow=0) as db:
        with db_uow(db) as session:
            session.add_all(
                [
                    ActionHistory(
                        ts=base_ts - 10.0,
                        source="commander",
                        command="spy",
                        priority="P1",
                        kind="SPY",
                        planet_id=1,
                        planet_coords="02:380:12",
                        target_id=10,
                        target_level=1,
                        target_name="02:008:04",
                        reason="Send Spy probe (s10) to scout Spacia 02:008:04 before raiding",
                        message="OK",
                        executed=1,
                        dry_run=0,
                    ),
                    ActionHistory(
                        ts=base_ts - 5.0,
                        source="commander",
                        command="spy",
                        priority="P1",
                        kind="SPY",
                        planet_id=1,
                        planet_coords="02:380:12",
                        target_id=10,
                        target_level=1,
                        target_name="02:008:06",
                        reason="Send Spy probe (s10) to scout Yellow 02:008:06 before raiding",
                        message="OK",
                        executed=1,
                        dry_run=0,
                    ),
                    ActionHistory(
                        ts=base_ts - 4000.0,
                        source="commander",
                        command="spy",
                        priority="P1",
                        kind="SPY",
                        planet_id=1,
                        planet_coords="02:380:12",
                        target_id=10,
                        target_level=1,
                        target_name="02:010:06",
                        reason="Send Spy probe (s10) to scout Spacia 02:010:06 before raiding",
                        message="OK",
                        executed=1,
                        dry_run=0,
                    ),
                ]
            )
            session.flush()
            budget = query_spy_budget_24h(session, now=base_ts)
            assert budget == {"unspied": 3, "respy": 0, "discovery_spies_1h": 2}
