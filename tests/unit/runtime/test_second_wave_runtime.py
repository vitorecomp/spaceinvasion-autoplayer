"""PostgreSQL & preflight runtime tests for `second-wave` buildings enrichment, raid-risk holds, and 0-hit galaxy cache."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
import time

import pytest

from backend.core.config import StrategyConfig
from backend.core.galaxy_budget import ATTACK_PREFLIGHT_CACHE_SECONDS, SPACIA_FRESH_SPY_SKIP_SECONDS
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.core.page_purpose import PAGE_LEDGER, total_galaxy_views
from backend.db.repos import BattleReportInput
from backend.db.store import DatabaseStore
from backend.parsing.models import GalaxySlot, SpyReport
from backend.planner.heuristics import plan_actions
from backend.runtime.bridge import ModularGameApiBridge
from tests.e2e.harness import E2ETestHarness, FakeClock, FakeSpaceInvasionServer

_RESEARCH = {"r4": 10, "r5": 10, "r6": 12, "r8": 4, "r9": 4, "r10": 4}
_W_STARBASE = {"pig_iron": 0.0, "metal": 1.0, "kryptonite": 0.093, "spice": 0.02}


@pytest.fixture()
def bridge(pg_dsn: str, tmp_path: Path) -> Iterator[ModularGameApiBridge]:
    made = ModularGameApiBridge(db_url=pg_dsn, db_backend="postgres", log_dir=tmp_path / "logs")
    try:
        yield made
    finally:
        made.close()


@pytest.fixture()
def store(pg_dsn: str) -> Iterator[DatabaseStore]:
    with DatabaseStore.from_dsn(pg_dsn, pool_size=2, max_overflow=0) as opened:
        yield opened


def test_bridge_reads_spy_buildings_non_intrusively_and_keeps_raid_risk_blocks(
    bridge: ModularGameApiBridge,
    store: DatabaseStore,
) -> None:
    now = time.time()
    db = bridge.ctx.db
    assert db is not None

    open_coords = "02:381:02"
    hidden_coords = "02:381:05"
    lost_coords = "02:381:08"

    for pos, coords in ((2, open_coords), (5, hidden_coords), (8, lost_coords)):
        db.record_galaxy_slots(
            [
                GalaxySlot(
                    coords=coords, position=pos, name="Spacia", owner="Spacia", status_color="yellow", is_spacia=True
                )
            ],
            ts=now - 120.0,
        )

    db.record_spy_report(
        SpyReport(
            target_coords=open_coords,
            owner="Spacia",
            resources=Resources(4_000_000, 4_000_000, 500_000, 200_000),
            buildings={"1": 28, "2": 18, "3": 22, "4": 18, "12": 12},
            is_spacia=True,
        ),
        is_inactive=True,
        status_color="yellow",
        ts=now - 3600.0,
    )
    hidden_txt = (
        '2026-11-25 18:30:00 System Spacia [02:381:05] spy report Spaceinvasion { "info": { "si": "classic", '
        '"type": "spy-report" }, "planet": { "coords": "02:381:05", "type": "PLANET", '
        '"resources": [ 5000000, 5000000, 500000, 200000 ], "ships": false, "defense": false }, '
        '"chance": 100, "destroyed": 1 }'
    )
    db.record_spy_report(
        SpyReport(
            target_coords=hidden_coords,
            owner="Spacia",
            resources=Resources(5_000_000, 5_000_000, 500_000, 200_000),
            buildings={"1": 28, "2": 18},
            is_spacia=True,
            raw_text=hidden_txt,
        ),
        is_inactive=True,
        status_color="yellow",
        ts=now - 600.0,
    )
    db.record_spy_report(
        SpyReport(
            target_coords=lost_coords,
            owner="Spacia",
            resources=Resources(5_000_000, 5_000_000, 500_000, 200_000),
            buildings={"1": 28, "2": 18},
            is_spacia=True,
        ),
        is_inactive=True,
        status_color="yellow",
        ts=now - 600.0,
    )
    with store.repositories() as repos:
        repos.raids.upsert_battle_reports(
            [
                BattleReportInput(
                    msg_uid="sw-lost-1",
                    target_coords=lost_coords,
                    msg_date_text=datetime.fromtimestamp(now - 120.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                    outcome="loss",
                    attacker_lost_spice=50_000,
                    ts=now - 120.0,
                )
            ],
            ts=now - 120.0,
        )

    assert db.get_latest_target_buildings([open_coords]) == {
        open_coords: {"1": 28, "2": 18, "3": 22, "4": 18, "12": 12}
    }

    rows = bridge.state_cache.refresh_raid_targets_locked(limit=100)
    assert all("buildings" not in r for r in rows)

    p1 = PlanetState(
        planet_id=301,
        name="Hub",
        coords="02:380:12",
        planet_type="normal",
        temperature=25,
        fields_used=60,
        fields_max=320,
        resources=Resources(50_000, 50_000, 30_000, 40_000),
        storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        energy=EnergyBalance(5_000, 2_000),
        buildings={"b1": 12, "b2": 10, "b3": 12, "b4": 10, "b5": 12, "b7": 6, "b9": 6, "b10": 10},
        ships={"s3": 40, "s10": 5},
    )
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="cmdr",
        timestamp=now,
        planets=(p1,),
        active_planet_id=301,
        researches=dict(_RESEARCH),
        specs={"fleeter": 2},
        raid_targets=rows,
    )
    cfg = StrategyConfig(
        planner_mode="priority",
        allow_multi_planet=False,
        allow_raids=True,
        allow_galaxy_scan=False,
        allow_colonize=False,
        allow_transport=False,
        allow_shipyard=False,
        reserved_spy_slots=0,
        flight_page_cost_enabled=False,
        harvest_floor_r_hi_share=0.0,
        harvest_floor_raid_share=0.0,
    )
    # `plan_with_summary` exercises `_with_target_buildings_for_plan` without mutating `raid_targets` rows.
    acts, _ = bridge.plan_assembly.plan_with_summary(st, config=cfg, record_summary=False)
    assert all("buildings" not in r for r in bridge.ctx.raid_targets)
    assert not any(a.kind == "ATTACK" and a.target_level is not None for a in acts)
    # Both live weights and bridge plan leave hidden/lost targets blocked across all waves.
    blds = db.get_latest_target_buildings([open_coords, hidden_coords, lost_coords])
    st_rs = GameState(
        universe_id=31,
        user_id=1,
        nickname="cmdr",
        timestamp=now,
        planets=(p1,),
        active_planet_id=301,
        researches=dict(_RESEARCH),
        specs={"fleeter": 2},
        raid_targets=rows,
        raid_stats={"target_buildings": blds},
    )
    atks = [
        a
        for a in plan_actions(st_rs, config=cfg, now_ts=now, resource_weights=_W_STARBASE)
        if a.kind == "ATTACK" and a.executable_now
    ]
    attacked_coords = {a.target_name.split()[0] for a in atks}
    assert attacked_coords == {open_coords}
    assert any(a.target_level == 2 for a in atks)
    assert not any(a.kind == "SPY" and hidden_coords in a.target_name for a in acts)


def test_wave_2_spacia_preflight_zero_galaxy_views_inside_1800s_and_shares_300s_cache() -> None:
    start_ts = datetime(2026, 11, 25, 14, 0, tzinfo=timezone.utc).timestamp()
    clock = FakeClock(initial=start_ts)
    colonies: dict[int, dict[str, object]] = {
        12476: {
            "planet_id": 12476,
            "name": "Home",
            "coords": "02:380:12",
            "planet_type": "normal",
            "temperature": 25,
            "fields_max": 250,
            "resources": [100_000, 100_000, 100_000, 100_000],
            "storage": [5_000_000, 5_000_000, 5_000_000, 5_000_000],
            "energy": {"produced": 4000, "used": 1000},
            "buildings": {"b1": 10, "b5": 10, "b9": 8, "b10": 10},
            "ships": {"s3": 120, "s10": 10},
            "defense": {},
            "economy_rates": {"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100, "resource5": 100},
            "building_queue": [],
        }
    }
    systems = {
        (2, 381): [
            {
                "position": 11,
                "name": "Spacia",
                "owner": "Spacia",
                "status_color": "yellow",
                "has_debris": False,
                "is_spacia": True,
            },
            {
                "position": 14,
                "name": "Spacia Stale",
                "owner": "Spacia",
                "status_color": "yellow",
                "has_debris": False,
                "is_spacia": True,
            },
        ]
    }
    srv = FakeSpaceInvasionServer(
        clock=clock,
        planets=colonies,
        active_planet_id=12476,
        researches=dict(_RESEARCH),
        galaxy_layout="2d_map",
        fleet_form_dialect="standard",
        galaxy_systems=systems,
        deduct_dispatched_ships=True,
    )
    cfg = StrategyConfig(
        allow_raids=True,
        allow_multi_planet=False,
        allow_galaxy_scan=False,
        allow_research=False,
        allow_shipyard=False,
        allow_colonize=False,
        allow_transport=False,
        reserved_spy_slots=0,
        flight_page_cost_enabled=False,
        harvest_floor_r_hi_share=0.0,
        harvest_floor_raid_share=0.0,
    )
    PAGE_LEDGER.reset()
    try:
        with E2ETestHarness(server=srv, config=cfg) as h:
            assert h.bridge.ctx.db is not None
            h.bridge.ctx.db.record_galaxy_slots(
                [
                    GalaxySlot(
                        coords="02:381:11",
                        position=11,
                        name="Spacia",
                        owner="Spacia",
                        status_color="yellow",
                        is_spacia=True,
                    )
                ],
                ts=clock.time() - 320.0,
            )
            h.bridge.ctx.db.record_spy_report(
                SpyReport(
                    target_coords="02:381:11",
                    owner="Spacia",
                    resources=Resources(8_000_000, 8_000_000, 800_000, 400_000),
                    buildings={"1": 28, "2": 18},
                    is_spacia=True,
                ),
                is_inactive=True,
                status_color="yellow",
                ts=clock.time() - 300.0,  # Well inside SPACIA_FRESH_SPY_SKIP_SECONDS = 1800s.
            )
            rows = h.bridge.state_cache.refresh_raid_targets_locked(limit=100)
            st_base = h.api.get_state(include_buildings=True)
            st = replace(
                h.bridge.ledgers.attach_raid_stats(st_base),
                raid_targets=rows,
                researches=dict(_RESEARCH),
                specs={"fleeter": 2},
                tutorial=None,
            )
            srv.page_view_log.clear()
            PAGE_LEDGER.reset()

            all_w = plan_actions(st, config=cfg, now_ts=clock.time(), resource_weights=_W_STARBASE)
            w_acts = [a for a in all_w if a.kind == "ATTACK" and a.executable_now]
            assert any(a.target_level == 2 for a in w_acts), f"all={all_w}"
            assert not any(
                a.kind == "SPY" for a in plan_actions(st, config=cfg, now_ts=clock.time(), resource_weights=_W_STARBASE)
            )

            # 1) Fresh spy (300s <= 1800s): Wave 1 + Wave 2 spend 0 galaxy views and 0 SPY actions.
            r1 = h.api.send_command(
                {
                    "command": "attack",
                    "target_coords": "02:381:11",
                    "planet_id": 12476,
                    "ships": {"s3": 10},
                    "dry_run": False,
                }
            )
            assert r1["executed"], r1.get("message") or r1
            clock.advance(5.0)
            r2 = h.api.send_command(
                {
                    "command": "attack",
                    "target_coords": "02:381:11",
                    "planet_id": 12476,
                    "ships": {"s3": 10},
                    "dry_run": False,
                }
            )
            assert r2["executed"], r2.get("message") or r2
            assert [v for v in srv.page_view_log if v["action"] == "internalGalaxy"] == []
            assert total_galaxy_views() == 0

            # 2) Stale spy (> 1800s) uses 1 internalGalaxy hit on Wave 1, then Wave 2 shares the 300s preflight cache (0 extra).
            stale_ts = clock.time() - SPACIA_FRESH_SPY_SKIP_SECONDS - 200.0
            h.bridge.ctx.db.record_galaxy_slots(
                [
                    GalaxySlot(
                        coords="02:381:14",
                        position=14,
                        name="Spacia Stale",
                        owner="Spacia",
                        status_color="yellow",
                        is_spacia=True,
                    )
                ],
                ts=stale_ts - 20.0,
            )
            h.bridge.ctx.db.record_spy_report(
                SpyReport(
                    target_coords="02:381:14",
                    owner="Spacia",
                    resources=Resources(8_000_000, 8_000_000, 800_000, 400_000),
                    buildings={"1": 28, "2": 18},
                    is_spacia=True,
                ),
                is_inactive=True,
                status_color="yellow",
                ts=stale_ts,
            )
            h.bridge.state_cache.refresh_raid_targets_locked(limit=100)
            h.bridge.ctx.preflight_galaxy_system_cache.pop((2, 381), None)
            r3 = h.api.send_command(
                {
                    "command": "attack",
                    "target_coords": "02:381:14",
                    "planet_id": 12476,
                    "ships": {"s3": 10},
                    "dry_run": False,
                }
            )
            assert r3["executed"], r3
            assert len([v for v in srv.page_view_log if v["action"] == "internalGalaxy"]) == 1
            clock.advance(min(30.0, ATTACK_PREFLIGHT_CACHE_SECONDS * 0.5))
            r4 = h.api.send_command(
                {
                    "command": "attack",
                    "target_coords": "02:381:14",
                    "planet_id": 12476,
                    "ships": {"s3": 10},
                    "dry_run": False,
                }
            )
            assert r4["executed"], r4.get("message") or r4
            assert len([v for v in srv.page_view_log if v["action"] == "internalGalaxy"]) == 1
            assert total_galaxy_views() == 1
    finally:
        PAGE_LEDGER.reset()
