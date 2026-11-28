"""Unit tests for circular debris selection, own-planet split, and RPH-first ranking."""

from __future__ import annotations

from dataclasses import dataclass

from backend.combat.debris_targets import compute_post_recycle_debris, select_ranked_debris_indices
from backend.combat.target_discovery import rank_and_filter_raid_targets


@dataclass(frozen=True)
class _DebrisRow:
    coords: str
    is_own_planet: bool = False
    last_scanned_ts: float = 1000.0


def test_circular_wrap_02_380_vs_02_010_and_02_090() -> None:
    """System wrap around 400 systems must score 02:380 <-> 02:010 (30 sys) ahead of 02:090 (110 sys)."""
    rows = [
        _DebrisRow("02:090:06", last_scanned_ts=5000.0),
        _DebrisRow("02:010:06", last_scanned_ts=1000.0),
    ]
    lookup = {
        "02:090:06": (60_000, 40_000, 0, 0),
        "02:010:06": (60_000, 40_000, 0, 0),
    }
    kept, stats = select_ranked_debris_indices(
        rows,
        lookup,
        origin_coords=("02:380:12",),
        researches={"r1": 10, "r8": 8, "r9": 6},
        limit=10,
        include_own=True,
    )
    assert [c.coords for c in kept] == ["02:010:06", "02:090:06"]
    assert kept[0].circular_sys_dist == 30
    assert kept[1].circular_sys_dist == 110
    assert kept[0].best_rph > kept[1].best_rph
    assert stats.seen == 2 and stats.kept == 2


def test_rph_ranking_runs_before_limit_200_cut() -> None:
    """Close low-yield debris past limit=200 must not crowd out higher-RPH wrapped/distant fields."""
    rows: list[_DebrisRow] = []
    lookup: dict[str, tuple[int, int, int, int]] = {}
    for idx in range(205):
        sys_num = 360 + (idx // 10)
        pos_num = (idx % 10) + 1
        c = f"02:{sys_num:03d}:{pos_num:02d}"
        rows.append(_DebrisRow(c, last_scanned_ts=9_000.0))
        lookup[c] = (5_000, 0, 0, 0)
    rows.append(_DebrisRow("02:010:06", last_scanned_ts=100.0))
    lookup["02:010:06"] = (3_000_000, 2_000_000, 0, 0)
    rows.append(_DebrisRow("06:180:13", last_scanned_ts=100.0))
    lookup["06:180:13"] = (10_000, 0, 0, 0)

    kept, stats = select_ranked_debris_indices(
        rows,
        lookup,
        origin_coords=("02:380:12",),
        researches={"r1": 6, "r8": 4},
        limit=200,
        include_own=True,
    )
    kept_coords = [c.coords for c in kept]
    assert kept_coords[0] == "02:010:06"
    assert "06:180:13" not in kept_coords
    assert stats.seen == 207
    assert stats.kept == 200
    assert stats.dropped_distance == 1
    assert stats.dropped_limit == 6


def test_own_planet_split_allows_debris_and_never_allows_raid_spy_or_colony() -> None:
    """Own planets surface ONLY for RECYCLE when has_debris=True, never for raid/spy/colonize."""
    rows = [
        {
            "coords": "02:380:06",
            "owner": "Self",
            "planet_name": "#TB",
            "status_color": "yellow",
            "is_inactive": True,
            "is_own_planet": True,
            "has_debris": True,
            "debris_total": 22_990_000,
            "pig_iron": 9_000_000,
            "metal": 9_000_000,
            "last_spied_ts": 5000.0,
        },
        {
            "coords": "02:380:12",
            "owner": "Self",
            "planet_name": "Hub",
            "status_color": "light_red",
            "is_own_planet": True,
            "has_debris": False,
            "pig_iron": 5_000_000,
            "last_spied_ts": 5000.0,
        },
        {
            "coords": "02:381:05",
            "owner": "Pirate",
            "planet_name": "Target",
            "status_color": "light_red",
            "is_inactive": False,
            "is_own_planet": False,
            "has_debris": False,
            "pig_iron": 2_000_000,
            "last_spied_ts": 5000.0,
        },
    ]
    ranked = rank_and_filter_raid_targets(
        rows,
        origin_coords=("02:380:12", "02:380:06"),
        raid_ships={"s2": 20},
        researches={"r1": 10, "r8": 6},
        allow_pvp_in_az=True,
        include_debris=True,
    )
    by_c = {str(r["coords"]): r for r in ranked}
    assert "02:380:06" in by_c
    assert by_c["02:380:06"]["is_own_planet"] is True
    assert "expected_loot_per_hour" not in by_c["02:380:06"]
    assert "02:380:12" not in by_c
    assert "02:381:05" in by_c
    assert "expected_loot_per_hour" in by_c["02:381:05"]

    raw_recs = [
        _DebrisRow("02:380:06", is_own_planet=True),
        _DebrisRow("02:381:09", is_own_planet=False),
    ]
    kept_non_own, stats_no = select_ranked_debris_indices(
        raw_recs, {"02:380:06": (22_990_000, 0, 0, 0), "02:381:09": (100_000, 0, 0, 0)}, include_own=False
    )
    assert [c.coords for c in kept_non_own] == ["02:381:09"]
    assert stats_no.dropped_own == 1
    kept_with_own, stats_yes = select_ranked_debris_indices(
        raw_recs, {"02:380:06": (22_990_000, 0, 0, 0), "02:381:09": (100_000, 0, 0, 0)}, include_own=True
    )
    assert [c.coords for c in kept_with_own] == ["02:380:06", "02:381:09"]
    assert stats_yes.dropped_own == 0


def test_own_planet_16h_old_scan_not_discounted_and_post_recycle_subtracts_4_resources() -> None:
    """16h-old own-planet fields retain full RPH without age discount, and recycle reports subtract all 4 res."""
    now_ts = 1_700_000_000.0
    rows = [
        _DebrisRow("02:380:06", is_own_planet=True, last_scanned_ts=now_ts - 16 * 3600.0),
        _DebrisRow("02:381:09", is_own_planet=False, last_scanned_ts=now_ts),
    ]
    kept, _ = select_ranked_debris_indices(
        rows,
        {"02:380:06": (6_690_000, 5_010_000, 5_800_000, 5_470_000), "02:381:09": (1_000_000, 0, 0, 0)},
        origin_coords=("02:380:12",),
        limit=10,
        include_own=True,
    )
    assert kept[0].coords == "02:380:06" and kept[0].known_total == 22_970_000

    rem = compute_post_recycle_debris(
        {
            "debris_available": {"pig_iron": 6_690_000, "metal": 5_010_000},
            "harvested": {"pig_iron": 6_690_000, "metal": 3_560_000, "kryptonite": 5_800_000, "spice": 5_470_000},
        },
        {"pig_iron": 6_690_000, "metal": 5_010_000, "kryptonite": 5_800_000, "spice": 5_470_000},
        "Your fleet harvested 6.690.000 Pig iron, 3.560.000 Metal, 5.800.000 Kryptonite, 5.470.000 Spice.",
    )
    assert rem == (0, 1_450_000, 0, 0)
    # Also when parse_recycle_report_data defaults debris_available == harvested, stored prev subtracts harvested.
    rem_defaulted = compute_post_recycle_debris(
        {
            "debris_available": {"pig_iron": 6_690_000, "metal": 3_560_000},
            "harvested": {"pig_iron": 6_690_000, "metal": 3_560_000, "kryptonite": 5_800_000, "spice": 5_470_000},
        },
        {"pig_iron": 6_690_000, "metal": 5_010_000, "kryptonite": 5_800_000, "spice": 5_470_000},
        "Your fleet harvested 6.690.000 Pig iron, 3.560.000 Metal, 5.800.000 Kryptonite, 5.470.000 Spice.",
    )
    assert rem_defaulted == (0, 1_450_000, 0, 0)
