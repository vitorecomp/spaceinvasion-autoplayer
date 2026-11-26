"""Hermetic speed-universe (400x/100x, 1x200) fixture & UniverseProfile rule coverage."""

from __future__ import annotations

from pathlib import Path

import pytest

from backend.combat.colonies import (
    colony_system_counts,
    grade_colony_candidate,
    system_has_colony_capacity,
)
from backend.combat.flight import BashTracker, estimate_fleet_flight_seconds
from backend.combat.scanner import (
    build_home_galaxy_sweep_targets,
    build_universe_serpentine_targets,
    resolve_home_galaxy,
    select_smart_galaxy_scan_batch,
    serpentine_coord_at,
    serpentine_index_of,
)
from backend.core.bash_arrivals import ResolvedBashAttack
from backend.core.config import StrategyConfig
from backend.core.coords import (
    circular_system_delta,
    circular_system_distance,
    coords_distance,
    flight_distance,
    flight_time_factor,
    galaxy_sector_distance,
    parse_gal_sys_pair,
)
from backend.core.merchant_status import (
    is_merchant_expired,
    is_merchant_window_closed,
    needs_merchant_end_menu_refresh,
    normalize_merchant_status,
)
from backend.core.model import EnergyBalance, GameState, PlanetState, QueueJob, Resources, ShipOffer
from backend.core.planet_limit import resolve_effective_max_planets
from backend.core.standing_save import estimate_starbase_round_trip_seconds
from backend.core.universe_profile import (
    RETRO_UNIVERSE_PROFILE,
    SPEED_UNIVERSE_PROFILE,
    UniverseProfile,
    resolve_universe_profile,
)
from backend.db.queries.galaxy import query_galaxy_coverage
from backend.db.queries.galaxy_detailed import query_galaxy_sector_intel_detailed
from backend.planner.alien_wave_rules import (
    plan_alien_attack_action,
    plan_alien_probe_action,
    plan_alien_warship_action,
)
from backend.planner.heuristics import plan_actions
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._intel_sectors import (
    max_galaxies_for_ctx,
    observe_galaxy_universe_bounds_for_ctx,
    systems_per_galaxy_for_ctx,
)
from tests.pg_harness import open_test_db


def make_speed_universe_state(*, planets: tuple[PlanetState, ...] | None = None) -> GameState:
    """Build a canonical 400x/100x (1 gal, 200 sys, 16 slots, 10p) `GameState` fixture."""
    default_planets = (
        PlanetState(
            planet_id=101,
            name="Homeworld",
            coords="01:050:08",
            planet_type="normal",
            temperature=30,
            fields_used=20,
            fields_max=400,
            resources=Resources(pig_iron=500_000, metal=250_000, kryptonite=250_000, spice=100_000),
            storage=Resources(pig_iron=2_000_000, metal=2_000_000, kryptonite=2_000_000, spice=2_000_000),
            energy=EnergyBalance(produced=500, used=100),
            buildings={"b1": 10, "b2": 8, "b3": 8, "b4": 6, "b5": 8, "b7": 4, "b8": 4, "b9": 6, "b10": 6},
            ships={"s1": 20, "s2": 10, "s3": 5, "s8": 2, "s10": 25, "s11": 10},
            ship_offers=(
                ShipOffer(unit_type="ship", unit_id=8, name="Colony ship", owned=2, cost=Resources(), can_build=True),
                ShipOffer(unit_type="ship", unit_id=10, name="Spy probe", owned=25, cost=Resources(), can_build=True),
            ),
        ),
        PlanetState(
            planet_id=102,
            name="Colony A",
            coords="01:050:09",
            planet_type="normal",
            temperature=25,
            fields_used=5,
            fields_max=320,
            resources=Resources(pig_iron=100_000, metal=50_000, kryptonite=50_000, spice=20_000),
            storage=Resources(pig_iron=2_000_000, metal=2_000_000, kryptonite=2_000_000, spice=2_000_000),
            energy=EnergyBalance(produced=200, used=50),
        ),
    )
    return GameState(
        universe_id=99,
        user_id=7,
        nickname="SpeedPilot",
        timestamp=1_795_000_000.0,
        planets=planets if planets is not None else default_planets,
        active_planet_id=101,
        researches={"r4": 8, "r5": 8, "r6": 5},
        specs={"fleeter": 2},
        speedup_factor=400.0,
        raid_stats={
            "universe_status": {
                "planet_limit": 10,
                "universe_speed": 400.0,
                "fleet_speed_factor": 100.0,
            },
            "universe_max_galaxies": 1,
            "universe_systems_per_galaxy": 200,
        },
    )


@pytest.fixture()
def speed_universe_env(monkeypatch: pytest.MonkeyPatch) -> UniverseProfile:
    monkeypatch.setenv("SPACEINVASION_UNIVERSE_PROFILE", "speed")
    return resolve_universe_profile()


def test_profile_defaults_match_retro_and_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SPACEINVASION_UNIVERSE_PROFILE", raising=False)
    prof = resolve_universe_profile()
    assert prof == RETRO_UNIVERSE_PROFILE
    assert prof.max_galaxies == 14
    assert prof.systems_per_galaxy == 400
    assert prof.fleet_speed_factor == 1.0
    assert prof.min_flight_seconds == 0.0
    assert prof.min_attack_flight_seconds == 0.0
    assert prof.max_planets_default == 11
    assert prof.max_colonies_per_system == 0
    assert prof.bash_rule_mode == "standard"
    assert prof.merchant_permanent is False
    assert prof.alien_mode == "waves"
    assert prof.build_batch_depth == 1

    # HTML / state bounds override env when parsed
    resolved = resolve_universe_profile(
        env={"SPACEINVASION_UNIVERSE_PROFILE": "speed", "SPACEINVASION_SYSTEMS_PER_GALAXY": "300"},
        state=make_speed_universe_state(),
    )
    assert resolved.max_galaxies == 1
    assert resolved.systems_per_galaxy == 200
    assert resolved.universe_speed == 400.0
    assert resolved.max_planets_default == 10
    assert resolved.fleet_speed_factor == 100.0
    assert resolved == SPEED_UNIVERSE_PROFILE


def test_geometry_wraps_at_200_and_caps_1_galaxy(speed_universe_env: UniverseProfile) -> None:
    assert speed_universe_env.systems_per_galaxy == 200
    assert circular_system_distance(1, 200) == 1
    assert circular_system_distance(1, 100) == 99
    assert circular_system_distance(1, 101) == 100
    assert circular_system_distance(1, 102) == 99
    assert circular_system_delta(199, 2) == (3, 1)
    assert circular_system_delta(2, 199) == (3, -1)
    assert parse_gal_sys_pair("01:200") == (1, 200)
    assert parse_gal_sys_pair("01:201") is None
    assert parse_gal_sys_pair("02:010") is None
    assert flight_time_factor("01:001:05", "01:200:05") == pytest.approx(240.0 + 15.0 * 1)
    assert flight_distance("01:001:05", "01:200:05") == pytest.approx(1000.0 + 175.0 * 1)
    assert coords_distance("01:001:05", "01:200:05") == pytest.approx(2700.0 + 95.0 * 1)
    assert galaxy_sector_distance(1, 199, [(1, 2)]) == 3

    home_targets = build_home_galaxy_sweep_targets(1, start_system=198)
    assert len(home_targets) == 200
    assert home_targets[:5] == [(1, 198), (1, 199), (1, 200), (1, 1), (1, 2)]
    assert serpentine_index_of(1, 200) == 199
    assert serpentine_coord_at(199) == (1, 200)
    assert len(build_universe_serpentine_targets()) == 200
    assert resolve_home_galaxy(make_speed_universe_state()) == 1

    batch = select_smart_galaxy_scan_batch(
        own_coords=["01:050:08"],
        scanned_systems={"01:050": 1_795_000_000.0},
        batch_size=25,
        now_ts=1_795_000_010.0,
    )
    assert batch["total_systems"] == 200
    assert batch["explored_systems"] == 1
    assert batch["unscanned_systems"] == 199


def test_flight_100x_and_3m_5m_minimums(speed_universe_env: UniverseProfile) -> None:
    engines = {"r4": 8, "r5": 8, "r6": 5}
    # Normal missions clamp at 180s one-way (360s RT), ATTACK clamps at 300s one-way (600s RT).
    t_spy_ow = estimate_fleet_flight_seconds("01:050:08", "01:051:08", {"s10": 1}, researches=engines, round_trip=False)
    t_tr_rt = estimate_fleet_flight_seconds(
        "01:050:08", "01:051:08", {"s2": 5}, researches=engines, round_trip=True, mission="TRANSPORT"
    )
    t_atk_ow = estimate_fleet_flight_seconds(
        "01:050:08", "01:051:08", {"s3": 5}, researches=engines, round_trip=False, mission="ATTACK"
    )
    t_atk_rt = estimate_fleet_flight_seconds(
        "01:050:08", "01:051:08", {"s3": 5}, researches=engines, round_trip=True, mission="ATTACK"
    )
    assert t_spy_ow == pytest.approx(180.0)
    assert t_tr_rt == pytest.approx(360.0)
    assert t_atk_ow == pytest.approx(300.0)
    assert t_atk_rt == pytest.approx(600.0)

    # Long cross-200 distance (100 systems -> factor 240 + 1500 = 1740): 100x gives ~0.18s..~2.1s, still clamped to min
    # Unless slow ship/low factor exceeds min; verify explicit lower min shows 100x scaling directly!
    low_floor = resolve_universe_profile(
        profile=UniverseProfile(
            max_galaxies=1,
            systems_per_galaxy=200,
            fleet_speed_factor=100.0,
            min_flight_seconds=0.0,
            min_attack_flight_seconds=0.0,
        )
    )
    retro_ow = estimate_fleet_flight_seconds(
        "01:001:01",
        "01:101:01",
        {"s1": 1},
        researches={"r4": 0},
        round_trip=False,
        universe_profile=RETRO_UNIVERSE_PROFILE,
    )
    speed_unclamped_ow = estimate_fleet_flight_seconds(
        "01:001:01", "01:101:01", {"s1": 1}, researches={"r4": 0}, round_trip=False, universe_profile=low_floor
    )
    assert speed_unclamped_ow == pytest.approx(retro_ow / 100.0, rel=1e-3)

    # Starbase standing save also respects 180s one-way -> 360s minimum RT
    sb_rt = estimate_starbase_round_trip_seconds("01:050:08", "01:050:09", warp_level=5, speed_pct=100)
    assert sb_rt >= 360.0


def test_colonize_3_per_system_and_10_planet_limit(speed_universe_env: UniverseProfile) -> None:
    st = make_speed_universe_state()
    assert resolve_effective_max_planets(StrategyConfig(), universe_status=st.raid_stats["universe_status"]) == 10
    assert resolve_effective_max_planets(StrategyConfig()) == 10

    # Grade distance uses 200-sys wrap
    g = grade_colony_candidate("01:199:08", origin_coords="01:001:08")
    assert g["system_distance"] == 2

    # 2 planets already in 01:050 + 1 colony ship in flight to 01:050:10 -> system 01:050 is full (3/3)
    in_flight_col = QueueJob(
        category="fleet",
        name="Colonization -> [01:050:10]",
        origin_coords="01:050:08",
        remaining_seconds=120.0,
    )
    st_full_sys = GameState(
        universe_id=st.universe_id,
        user_id=st.user_id,
        nickname=st.nickname,
        timestamp=st.timestamp,
        planets=st.planets,
        active_planet_id=st.active_planet_id,
        researches=st.researches,
        specs=st.specs,
        speedup_factor=400.0,
        active_queues=(in_flight_col,),
        raid_targets=(
            {
                "coords": "01:050:11",
                "status_color": "free",
                "uninhabited_fields": 340,
                "last_spied_ts": 1_794_999_900.0,
            },
            {
                "coords": "01:051:08",
                "status_color": "free",
                "uninhabited_fields": 320,
                "last_spied_ts": 1_794_999_900.0,
            },
        ),
        raid_stats=st.raid_stats,
    )
    counts = colony_system_counts([p.coords for p in st_full_sys.planets], in_flight_targets=["01:050:10"])
    assert counts[(1, 50)] == 3
    assert system_has_colony_capacity("01:050:11", counts) is False
    assert system_has_colony_capacity("01:051:08", counts) is True

    cfg = StrategyConfig(allow_colonize=True, allow_galaxy_scan=True, min_colony_fields=250)
    actions = plan_actions(st_full_sys, config=cfg)
    col_targets = [a.target_name for a in actions if a.kind == "COLONIZE"]
    assert not any("01:050:11" in t for t in col_targets)
    assert any("01:051:08" in t for t in col_targets)


def test_attack_zone_only_bash_allows_unbounded_until_server_block(speed_universe_env: UniverseProfile) -> None:
    t0 = 1_795_000_000.0
    raids = [
        ResolvedBashAttack(
            target_coords="01:060:04", launch_ts=t0 - 1000 + i * 60, arrival_ts=t0 - 500 + i * 60, is_exempt=False
        )
        for i in range(10)
    ]
    tracker = BashTracker.from_reconciled(raids, [], ref_now=t0, spacia_max_24h=3)
    assert tracker.can_attack("01:060:04", is_inactive=False, is_spacia=False, timestamp=t0) is True
    assert tracker.can_attack("01:060:04", is_inactive=False, is_spacia=True, timestamp=t0) is True

    # Explicit server attack-zone / bash block banner still blocks
    tracker.record_block("01:060:04", t0 + 3600.0, reason="can't be attacked")
    assert tracker.can_attack("01:060:04", is_inactive=False, is_spacia=False, timestamp=t0) is False


def test_permanent_merchant_and_real_clock_365d(speed_universe_env: UniverseProfile) -> None:
    t0 = 1_795_000_000.0
    st = normalize_merchant_status(
        {"navi_has_merchant": True, "first_seen_ts": t0, "started_ts": t0},
        now_ts=t0,
    )
    assert st["active"] is True
    assert st["permanent"] is True
    assert st["duration_s"] is None
    assert st["ends_ts_estimate"] is None
    assert st["sweep_from_ts"] is None
    assert st["source"] == "universe_permanent"

    far_future = t0 + 365.0 * 86400.0
    st_fut = normalize_merchant_status(st, now_ts=far_future)
    assert st_fut["active"] is True
    assert is_merchant_expired(st_fut, now_ts=far_future) is False
    assert is_merchant_window_closed(st_fut, now_ts=far_future) is False
    assert needs_merchant_end_menu_refresh(st_fut, now_ts=far_future) is False


def test_alien_boss_off_suppresses_all_wave_actions(speed_universe_env: UniverseProfile) -> None:
    st = make_speed_universe_state()
    alien_status = {
        "active": True,
        "window_ends_ts": st.timestamp + 3600.0,
        "fleet_assembled": True,
        "attacks_used": 0,
        "attacks_max": 3,
        "holes": [
            {"hole_id": 1, "level_class": 1, "galaxy": 1, "system": 55, "required_power": 1000, "reward_emblems": 5}
        ],
        "class_verdicts": {"1": {"verdict": "ok"}},
    }
    cfg = StrategyConfig(allow_alien_attacks=True, alien_warship_auto=True, allow_shipyard=True)
    assert plan_alien_attack_action(st, cfg, alien_status=alien_status, now_ts=st.timestamp) is None
    assert plan_alien_probe_action(st, cfg, alien_status=alien_status, now_ts=st.timestamp) is None
    assert plan_alien_warship_action(st, cfg, alien_status=alien_status, now_ts=st.timestamp) is None
    acts = plan_actions(st, config=cfg, alien_status=alien_status, now_ts=st.timestamp)
    assert not any(a.kind.startswith("ALIEN_") for a in acts)


def test_db_bounds_and_galaxy_coverage_1x200_pg(speed_universe_env: UniverseProfile, tmp_path: Path) -> None:
    html = """
    <script>
    SI_TPL = window.SI_TPL || {};
    SI_TPL.galaxy = { maxGalaxies: 1, maxSystem: 200 };
    </script>
    """
    db_file = tmp_path / "speed.db"
    db = open_test_db(db_file)
    bridge = GameApiBridge(db_path=db_file)
    ctx = bridge.ctx
    obs_g = observe_galaxy_universe_bounds_for_ctx(ctx, html=html)
    assert obs_g == 1
    assert max_galaxies_for_ctx(ctx) == 1
    assert systems_per_galaxy_for_ctx(ctx) == 200
    assert ctx.db is not None
    assert ctx.db.load_meta_json("universe_max_galaxies") == 1
    assert ctx.db.load_meta_json("universe_systems_per_galaxy") == 200

    ctx.db.record_galaxy_scan(1, 200, (), ts=1_795_000_000.0)
    with ctx.db._store.session() as session:
        cov = query_galaxy_coverage(session)
        assert len(cov) == 1
        assert cov[0].total_systems == 200
        assert cov[0].scanned_systems == 1
        det = query_galaxy_sector_intel_detailed(session, now_ts=1_795_000_010.0)
        assert det["total_systems"] == 200
        assert det["universe_total_systems"] == 200
    db.close()


def test_retro_default_behavior_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SPACEINVASION_UNIVERSE_PROFILE", raising=False)
    assert circular_system_distance(1, 400) == 1
    assert estimate_fleet_flight_seconds(
        "02:380:12", "02:381:08", {"s3": 3}, researches={"r4": 8, "r5": 8, "r6": 5}, round_trip=False
    ) / 60.0 == pytest.approx(37.8, abs=0.15)
    bt = BashTracker()
    assert bt.bash_rule_mode == "standard"
    for i in range(3):
        bt.record_attack("02:100:04", timestamp=1000.0 + i, arrival_ts=2000.0 + i)
    assert bt.can_attack("02:100:04", is_inactive=False, is_spacia=False, timestamp=2500.0) is False
