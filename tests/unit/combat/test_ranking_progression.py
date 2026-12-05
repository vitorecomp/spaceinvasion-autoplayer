"""Tests for PG daily rank history, empire progression rollups, 52-week Speed-Bonus forecast, and AZ 2..20 ladder."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

from backend.combat.points import (
    ATTACK_ZONES,
    NEWBIE_PROTECTION_POINTS,
    build_ranking_evolution,
    build_ranking_progression,
)
from backend.core.model import (
    EnergyBalance,
    GameState,
    PlanetState,
    Resources,
    SpeedBonusStatus,
    SpeedBonusTier,
)
from backend.core.rank_watch import ToplistSample
from backend.db.queries import query_rank_history_daily
from backend.db.repos import RankSnapshotInput
from backend.db.session import count_statements
from backend.db.store import DatabaseStore
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge.rank_watch import load_rank_daily_history_for_ctx

_SUMMARY_KEYS: frozenset[str] = frozenset(
    {
        "first_observed_ts",
        "now_ts",
        "observed_days",
        "observed_weeks",
        "observed_months",
        "forecast_days",
        "forecast_weeks",
        "forecast_months",
        "baseline_points",
        "steady_pts_per_hr",
        "observed_pts_per_hr_7d",
        "speedup_factor",
        "speed_bonus_modeled",
        "w42_steady_points",
        "w42_compound_points",
        "w42_steady_az",
        "w42_compound_az",
        "w52_steady_points",
        "w52_compound_points",
        "w52_steady_az",
        "w52_compound_az",
    }
)
_BUCKET_KEYS: frozenset[str] = frozenset(
    {
        "key",
        "label",
        "short_label",
        "start_day",
        "end_day",
        "offset",
        "kind",
        "actual_points",
        "actual_delta",
        "actual_rank",
        "rank_delta",
        "steady_points",
        "steady_delta",
        "compound_points",
        "compound_delta",
        "az_label",
        "steady_az",
        "speedup_factor",
        "pts_per_day",
        "est_rank",
        "planets",
    }
)
_LONG_HORIZON_KEYS: frozenset[str] = frozenset(
    {
        "key",
        "label",
        "days",
        "date_utc",
        "steady_points",
        "steady_delta",
        "steady_az",
        "compound_points",
        "compound_delta",
        "compound_az",
        "compound_speedup",
    }
)
_AZ_LADDER_KEYS: frozenset[str] = frozenset(
    {
        "zone",
        "label",
        "target_points",
        "missing_points",
        "progress_pct",
        "steady_eta",
        "steady_date",
        "compound_eta",
        "compound_date",
    }
)


def _make_empire_state(
    *,
    now_ts: float,
    account_points: int | None = 500_000,
    account_rank: int | None = 120,
    speedup_factor: float = 20.0,
    speed_bonus: SpeedBonusStatus | None = None,
    mine_level: int = 24,
) -> GameState:
    planet = PlanetState(
        planet_id=101,
        name="Home",
        coords="02:380:12",
        planet_type="normal",
        temperature=30,
        fields_used=120,
        fields_max=250,
        resources=Resources(50_000, 50_000, 50_000, 20_000),
        storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        energy=EnergyBalance(produced=50_000, used=10_000),
        buildings={
            "b1": mine_level,
            "b2": max(0, mine_level - 4),
            "b3": mine_level,
            "b4": max(0, mine_level - 6),
            "b5": mine_level,
        },
    )
    return GameState(
        universe_id=31,
        user_id=103603,
        nickname="cmdr",
        timestamp=now_ts,
        planets=(planet,),
        active_planet_id=101,
        researches={"r1": 10},
        speedup_factor=speedup_factor,
        speed_bonus=speed_bonus,
        account_points=account_points,
        account_rank=account_rank,
    )


def test_query_rank_history_daily_pg_multi_week_dedup_universe_and_limit(pg_dsn: str, tmp_path: Path) -> None:
    """`query_rank_history_daily` runs in 1 SQL query, deduplicates per UTC day, filters universe, and caps days."""
    base_dt = datetime(2026, 11, 10, 8, 0, 0, tzinfo=timezone.utc)
    with DatabaseStore.from_dsn(pg_dsn, pool_size=2, max_overflow=0) as store:
        with store.repositories() as repos:
            # 25 UTC days spanning Nov -> Dec 2026, with multiple intraday rows on day 3 and legacy universe_id=0 on day 0
            for day_idx in range(25):
                dt_morning = base_dt + timedelta(days=day_idx)
                uid = 0 if day_idx == 0 else 31
                repos.snapshots.record_rank_snapshot(
                    RankSnapshotInput(
                        ts=dt_morning.timestamp(),
                        universe_id=uid,
                        nickname="cmdr",
                        server_points=100_000 + day_idx * 5_000,
                        server_rank=200 - day_idx,
                        estimated_points=float(100_000 + day_idx * 5_000),
                        pts_per_hr=200.0 + day_idx,
                        spice_value=500_000.0 + day_idx * 10_000.0,
                        planets=5 + (day_idx // 10),
                    ),
                    min_interval_seconds=0.0,
                )
            # Newer intraday sample on day 3 (must win over morning row)
            day3_late = base_dt + timedelta(days=3, hours=11)
            repos.snapshots.record_rank_snapshot(
                RankSnapshotInput(
                    ts=day3_late.timestamp(),
                    universe_id=31,
                    nickname="cmdr",
                    server_points=118_888,
                    server_rank=190,
                    estimated_points=118_888.0,
                    pts_per_hr=250.0,
                    spice_value=555_000.0,
                    planets=6,
                ),
                min_interval_seconds=0.0,
            )
            # Another universe (99) on day 12 must be excluded when filtering universe_id=31
            day12_other = base_dt + timedelta(days=12, hours=10)
            repos.snapshots.record_rank_snapshot(
                RankSnapshotInput(
                    ts=day12_other.timestamp(),
                    universe_id=99,
                    nickname="other",
                    server_points=9_999_999,
                    server_rank=1,
                    estimated_points=9_999_999.0,
                    pts_per_hr=9999.0,
                    spice_value=9_000_000.0,
                    planets=14,
                ),
                min_interval_seconds=0.0,
            )

        with count_statements(store.db_engine, max_statements=1) as cnt:
            with store.session() as session:
                rows = query_rank_history_daily(session, universe_id=31, limit_days=1095)
        assert cnt.count == 1
        assert len(rows) == 25
        # Oldest-first ordering & exact required keys
        days = [str(r["day_utc"]) for r in rows]
        assert days == sorted(days)
        assert days[0] == "2026-11-10"
        assert days[-1] == "2026-12-04"
        expected_keys = {
            "day_utc",
            "ts",
            "server_points",
            "server_rank",
            "estimated_points",
            "pts_per_hr",
            "spice_value",
            "planets",
        }
        assert set(rows[0].keys()) == expected_keys
        # Day 3 took the later intraday snapshot
        assert rows[3]["server_points"] == 118_888
        assert rows[3]["server_rank"] == 190
        assert rows[3]["planets"] == 6
        # Day 12 excluded universe_id=99
        assert rows[12]["server_points"] == 100_000 + 12 * 5_000
        assert rows[12]["server_rank"] == 200 - 12

        # limit_days returns newest N days, still oldest-first
        with store.session() as session:
            capped = query_rank_history_daily(session, universe_id=31, limit_days=5)
        assert [str(r["day_utc"]) for r in capped] == [
            "2026-11-30",
            "2026-12-01",
            "2026-12-02",
            "2026-12-03",
            "2026-12-04",
        ]

    # Bridge gateway + load_rank_daily_history_for_ctx (DB-backed & DB-less fallback)
    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text('{"planner_mode": "priority"}', encoding="utf-8")
    bridge = GameApiBridge(config_path=cfg_path, db_path=pg_dsn, log_dir=None, ensure_session_fn=lambda: None)
    try:
        loaded_db = load_rank_daily_history_for_ctx(bridge.ctx, universe_id=31)
        assert len(loaded_db) == 25
        assert loaded_db[0]["day_utc"] == "2026-11-10"
        assert loaded_db[3]["server_points"] == 118_888
        now_dash_ts = datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc).timestamp()
        dash_state = _make_empire_state(now_ts=now_dash_ts, account_points=230_000, account_rank=170)
        bridge.ctx.last_state = dash_state
        bridge.ctx.last_recorded_state_obj = dash_state
        bridge.ctx.last_snapshot_at = now_dash_ts
        bridge.ctx.invalidate_dashboard_cache()
        bridge.views.publish_snapshot()
        dash = bridge.dashboard(refresh=False)
        ranking_section = dash.get("ranking")
        assert isinstance(ranking_section, dict)
        prog_section = ranking_section.get("progression")
        assert isinstance(prog_section, dict)
        assert prog_section["summary"]["observed_days"] == 26
        assert prog_section["summary"]["forecast_weeks"] == 52
        json.dumps(dash, allow_nan=False)
    finally:
        bridge.close()

    bridge_mem = GameApiBridge(config_path=cfg_path, db_path=None, log_dir=None, ensure_session_fn=lambda: None)
    try:
        t_a = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc).timestamp()
        t_b = datetime(2026, 12, 1, 18, 0, tzinfo=timezone.utc).timestamp()
        t_c = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc).timestamp()
        bridge_mem.ctx.rank_samples = [
            {"ts": t_a, "universe_id": 31, "server_points": 10_000, "estimated_points": 10_000.0},
            {"ts": t_b, "universe_id": 31, "server_points": 12_000, "estimated_points": 12_000.0},
            {"ts": t_c, "universe_id": 99, "server_points": 99_999, "estimated_points": 99_999.0},
            {"ts": t_c, "universe_id": 31, "server_points": 15_000, "estimated_points": 15_000.0},
        ]
        loaded_mem = load_rank_daily_history_for_ctx(bridge_mem.ctx, universe_id=31)
        assert [(r["day_utc"], r["server_points"]) for r in loaded_mem] == [
            ("2026-12-01", 12_000),
            ("2026-12-02", 15_000),
        ]
    finally:
        bridge_mem.close()


def test_build_ranking_progression_locked_contract_rollups_and_52w_forecast() -> None:
    """`build_ranking_progression` matches the exact locked JSON schema across Day/Week/Month and 52w future."""
    now_dt = datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc)
    now_ts = now_dt.timestamp()
    state = _make_empire_state(now_ts=now_ts, account_points=500_000, account_rank=120, speedup_factor=10.0)

    # 200 past observed UTC days (>180 so daily past-cap is also tested!)
    daily_history = []
    for back in range(200, 0, -1):
        d = now_dt - timedelta(days=back)
        daily_history.append(
            {
                "day_utc": d.date().isoformat(),
                "ts": d.timestamp(),
                "server_points": 100_000 + (200 - back) * 2_000,
                "server_rank": 320 - (200 - back),
                "estimated_points": float(100_000 + (200 - back) * 2_000),
                "planets": 8,
            }
        )
    toplist = [
        ToplistSample(ts=now_ts, day_utc="2026-12-05", rank=1, name="Top1", alliance="A", points=50_000_000),
        ToplistSample(ts=now_ts, day_utc="2026-12-05", rank=10, name="Top10", alliance="A", points=15_000_000),
        ToplistSample(ts=now_ts, day_utc="2026-12-05", rank=50, name="Top50", alliance="B", points=5_000_000),
        ToplistSample(ts=now_ts, day_utc="2026-12-05", rank=100, name="Top100", alliance="B", points=1_000_000),
    ]

    evo = build_ranking_evolution(state, daily_history=daily_history, toplist_rows=toplist, now_ts=now_ts)
    # Preserve exact 5 short horizons invariant (`test_ranking.py:118`)
    assert len(evo["horizons"]) == 5
    # Milestones dynamically iterate ATTACK_ZONES up to 6 upcoming
    assert len(evo["milestones"]) == 6
    assert evo["milestones"][0]["label"] == "AZ 9 Entry"
    assert evo["milestones"][5]["label"] == "AZ 14 Entry"

    prog = evo["progression"]
    assert isinstance(prog, dict)
    assert set(prog.keys()) == {"summary", "daily", "weekly", "monthly", "long_horizons", "az_ladder"}

    summary = prog["summary"]
    assert set(summary.keys()) == _SUMMARY_KEYS
    assert summary["observed_days"] == 201  # 200 past + current
    assert summary["forecast_days"] == 364
    assert summary["forecast_weeks"] == 52
    assert summary["forecast_months"] == 12
    assert summary["speed_bonus_modeled"] is False
    assert summary["observed_pts_per_hr_7d"] is not None
    assert summary["w52_compound_points"] > summary["w42_compound_points"] > summary["baseline_points"]
    assert summary["w52_compound_points"] > summary["w52_steady_points"]

    # Daily: capped to newest 180 past + 1 current + 364 future = 545
    daily = prog["daily"]
    assert len(daily) == 180 + 1 + 364
    for b in (daily[0], daily[180], daily[181], daily[-1]):
        assert set(b.keys()) == _BUCKET_KEYS
    assert daily[0]["kind"] == "past" and daily[0]["offset"] == -180
    assert daily[0]["steady_points"] is None and daily[0]["compound_points"] is None
    assert daily[0]["actual_delta"] == 2_000.0  # anchored against day -181!
    assert daily[180]["kind"] == "current" and daily[180]["offset"] == 0
    assert daily[180]["steady_points"] == 500_000.0 and daily[180]["steady_delta"] == 0.0
    assert daily[180]["compound_points"] == 500_000.0 and daily[180]["compound_delta"] == 0.0
    assert daily[181]["kind"] == "future" and daily[181]["offset"] == 1
    assert daily[181]["actual_points"] is None and daily[181]["planets"] is None
    assert daily[-1]["offset"] == 364 and daily[-1]["compound_points"] == summary["w52_compound_points"]
    assert isinstance(daily[-1]["est_rank"], int) and 1 <= daily[-1]["est_rank"] <= 120

    # Weekly: all past observed ISO weeks + current + 52 future (>= 42 weeks)
    weekly = prog["weekly"]
    cur_wk_idx = next(i for i, row in enumerate(weekly) if row["kind"] == "current")
    assert cur_wk_idx >= 25
    assert len(weekly) - cur_wk_idx - 1 == 52
    assert weekly[cur_wk_idx]["offset"] == 0
    assert weekly[cur_wk_idx]["short_label"].startswith("W")
    assert " · " in str(weekly[cur_wk_idx]["label"])
    assert weekly[cur_wk_idx + 42]["offset"] == 42
    assert weekly[-1]["offset"] == 52

    # Monthly: all past UTC months + current + 12 future
    monthly = prog["monthly"]
    cur_mo_idx = next(i for i, row in enumerate(monthly) if row["kind"] == "current")
    assert cur_mo_idx >= 6
    assert len(monthly) - cur_mo_idx - 1 == 12
    assert monthly[cur_mo_idx]["key"] == "2026-12"
    assert monthly[cur_mo_idx]["short_label"] == "Dec '26"
    assert monthly[-1]["key"] == "2027-12"

    # Long horizons: exact 6 entries
    lh = prog["long_horizons"]
    assert [row["key"] for row in lh] == ["14d", "30d", "90d", "180d", "294d", "365d"]
    for row in lh:
        assert set(row.keys()) == _LONG_HORIZON_KEYS
    w42_lh = next(row for row in lh if row["key"] == "294d")
    assert w42_lh["compound_points"] == summary["w42_compound_points"]
    assert w42_lh["steady_points"] == summary["w42_steady_points"]

    json.dumps(evo, allow_nan=False)


def test_speed_bonus_tier_step_down_x20_to_x10_to_x5_to_x1() -> None:
    """Compound simulation steps down Speed Bonus tiers `20x -> 10x -> 5x -> 1x` as Spice share grows."""
    now_ts = datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    sb = SpeedBonusStatus(
        active=True,
        active_factor=20.0,
        spice_first=10_000_000,
        spice_own=10_000,  # 0.1% at 500k pts -> spice_per_pt = 0.02
        current_factor=20.0,
        tiers=(
            SpeedBonusTier(max_spice_share_pct=0.2, factor=20.0),
            SpeedBonusTier(max_spice_share_pct=1.0, factor=10.0),
            SpeedBonusTier(max_spice_share_pct=5.0, factor=5.0),
        ),
    )
    st_modeled = _make_empire_state(now_ts=now_ts, account_points=500_000, speedup_factor=20.0, speed_bonus=sb)
    st_flat = _make_empire_state(now_ts=now_ts, account_points=500_000, speedup_factor=20.0, speed_bonus=None)

    prog_m = build_ranking_progression(
        st_modeled, baseline_pts=500_000.0, rate_hr=6_000.0, speedup_factor=20.0, now_ts=now_ts
    )
    prog_f = build_ranking_progression(
        st_flat, baseline_pts=500_000.0, rate_hr=6_000.0, speedup_factor=20.0, now_ts=now_ts
    )

    assert prog_m["summary"]["speed_bonus_modeled"] is True
    assert prog_f["summary"]["speed_bonus_modeled"] is False

    seen_factors: list[float] = []
    for bucket in prog_m["daily"]:
        if bucket["kind"] in ("current", "future"):
            f_val = float(bucket["speedup_factor"])
            if not seen_factors or seen_factors[-1] != f_val:
                seen_factors.append(f_val)
    # Must step down monotonically across all modeled tiers
    assert seen_factors == [20.0, 10.0, 5.0, 1.0]
    # Unmodeled constant 20x stays higher than tier-stepped-down curve
    assert prog_f["summary"]["w52_compound_points"] > prog_m["summary"]["w52_compound_points"]


def test_az_ladder_covers_newbie_shield_through_az20_and_progress_pct() -> None:
    """`az_ladder` spans all upcoming Attack Zones up to `AZ 20`, including `Newbie Shield End` when `< 10,000`."""
    now_ts = datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc).timestamp()

    # Low-point account: AZ 2 Entry first, includes Newbie Shield End, ends at AZ 20 Entry
    st_low = _make_empire_state(now_ts=now_ts, account_points=500, speedup_factor=10.0)
    evo_low = build_ranking_evolution(st_low, now_ts=now_ts)
    assert evo_low["milestones"][0]["label"] == "AZ 2 Entry"
    ladder_low = evo_low["progression"]["az_ladder"]
    assert ladder_low[0]["label"] == "AZ 2 Entry" and ladder_low[0]["zone"] == 2
    assert ladder_low[0]["progress_pct"] == 50.0
    assert any(r["label"] == "Newbie Shield End" and r["target_points"] == NEWBIE_PROTECTION_POINTS for r in ladder_low)
    assert ladder_low[-1]["label"] == "AZ 20 Entry" and ladder_low[-1]["zone"] == 20
    assert ladder_low[-1]["target_points"] == ATTACK_ZONES[-1].min_pts
    for row in ladder_low:
        assert set(row.keys()) == _AZ_LADDER_KEYS

    # Mid-point account halfway through AZ 10 (2.5M..5M -> 3.75M = 50% toward AZ 11)
    st_mid = _make_empire_state(now_ts=now_ts, account_points=3_750_000, speedup_factor=10.0)
    prog_mid = build_ranking_progression(
        st_mid, baseline_pts=3_750_000.0, rate_hr=2_000.0, speedup_factor=10.0, now_ts=now_ts
    )
    ladder_mid = prog_mid["az_ladder"]
    assert [r["zone"] for r in ladder_mid] == list(range(11, 21))
    assert ladder_mid[0]["progress_pct"] == 50.0
    assert ladder_mid[1]["progress_pct"] == 0.0
    assert ladder_mid[0]["steady_date"] is not None and len(str(ladder_mid[0]["steady_date"])) == 10
    assert ladder_mid[0]["compound_date"] is not None and len(str(ladder_mid[0]["compound_date"])) == 10

    # Max AZ 20 account has empty ladder
    st_max = _make_empire_state(now_ts=now_ts, account_points=5_000_000_000, speedup_factor=1.0)
    prog_max = build_ranking_progression(
        st_max, baseline_pts=5_000_000_000.0, rate_hr=5_000.0, speedup_factor=1.0, now_ts=now_ts
    )
    assert prog_max["az_ladder"] == []


def test_progression_adversarial_huge_zero_negative_nan_strict_json() -> None:
    """Huge ints, zero/negative rates, corrupt timestamps, and NaN/Inf inputs never raise or emit non-finite JSON."""
    now_ts = datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    bad_sb = SpeedBonusStatus(
        active=True,
        spice_first=10**1_000,
        spice_own=10**999,
        tiers=(
            SpeedBonusTier(max_spice_share_pct=float("nan"), factor=float("inf")),
            SpeedBonusTier(max_spice_share_pct=0.5, factor=1e308),
        ),
    )
    corrupt_hist = [
        {"ts": -1e308, "server_points": -1e308, "estimated_points": float("nan")},
        {"ts": 1e308, "server_points": 10**5000, "server_rank": float("inf")},
        {"ts": float("nan"), "day_utc": "bad-date", "server_points": "oops"},
        {"ts": 100.0, "server_points": 10**5000, "estimated_points": 1e308, "planets": -5},
    ]
    corrupt_toplist = [
        {"ts": 1e308, "rank": 1, "points": 10**5000},
        {"ts": now_ts, "rank": -1, "points": 100},
        {"ts": now_ts, "rank": 1, "points": 10**5000, "day_utc": "2026-12-05"},
    ]

    for pts, spd, rate in (
        (0, 1.0, 0.0),
        (10**1_000_000, 1e308, 1e308),
        (100, float("nan"), -50.0),
        (100, -10.0, float("inf")),
    ):
        st = _make_empire_state(
            now_ts=1e308 if rate == -50.0 else now_ts,
            account_points=pts,
            speedup_factor=spd,
            speed_bonus=bad_sb,
        )
        prog = build_ranking_progression(
            st,
            baseline_pts=float("nan") if rate == -50.0 else (1e200 if pts > 10**100 else float(pts)),
            rate_hr=rate,
            speedup_factor=spd,
            daily_history=corrupt_hist,
            history=corrupt_hist,
            toplist_rows=corrupt_toplist,
            now_ts=float("nan") if rate == float("inf") else now_ts,
        )
        json.dumps(prog, allow_nan=False)
