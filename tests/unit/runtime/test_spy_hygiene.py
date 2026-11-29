"""Tests for Order #2 Commit A (`spy-hygiene`): preflight checks, probe cooldown, quiet hours, and 24h cap."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from typing import cast

import pytest

from backend.core.config import StrategyConfig
from backend.core.model import (
    EnergyBalance,
    GameState,
    PlanetState,
    QueueJob,
    Resources,
)
from backend.core.spy_hygiene import (
    NEWBIE_PROTECTION_POINTS,
    PROTECTED_STATUS_COLORS,
    TOP_ATTACK_ZONE_UNLIMITED,
    attack_zone_for_points,
    check_hostile_target_precheck,
    check_spy_probe_hygiene,
    soft_spy_budget_24h,
)
from backend.db.models.raids import RaidHistory
from backend.db.models.telemetry import ActionHistory
from backend.db.queries import (
    query_raids_24h_count,
    query_recent_spy_launches,
    query_spy_budget_24h,
    query_spy_hygiene_state,
)
from backend.db.session import DatabaseEngine, db_uow
from backend.parsing.models import GalaxySlot, SpyReport
from backend.planner.heuristics import plan_actions
from backend.runtime.commander import run_commander_tick
from tests.e2e.harness import E2ETestHarness, FakeClock, FakeSpaceInvasionServer

T0: float = float(datetime(2026, 11, 25, 14, 0, 0, tzinfo=timezone.utc).timestamp())


def _sample_planner_state(
    *,
    now_ts: float = T0,
    ships: dict[str, int] | None = None,
    buildings: dict[str, int] | None = None,
    active_queues: tuple[QueueJob, ...] = (),
    raid_targets: tuple[dict[str, object], ...] = (),
    raid_stats: dict[str, object] | None = None,
    account_points: int = 120_000,
    newbie_protection: bool = False,
) -> GameState:
    home = PlanetState(
        planet_id=12476,
        name="Homeworld",
        coords="02:380:12",
        planet_type="normal",
        temperature=31,
        fields_used=40,
        fields_max=230,
        energy=EnergyBalance(produced=600, used=200),
        resources=Resources(pig_iron=120_000, metal=120_000, kryptonite=120_000, spice=120_000),
        storage=Resources(pig_iron=500_000, metal=500_000, kryptonite=500_000, spice=500_000),
        buildings=dict(buildings or {"b1": 10, "b2": 9, "b3": 9, "b4": 7, "b5": 8, "b9": 6, "b10": 6}),
        ships=dict(ships or {"s1": 30, "s2": 30, "s4": 30, "s5": 10, "s10": 20}),
        economy_rates={"resource1": 500, "resource2": 500, "resource3": 500, "resource4": 500},
    )
    return GameState(
        timestamp=now_ts,
        universe_id=31,
        user_id=103603,
        nickname="HygieneTester",
        active_planet_id=12476,
        planets=(home,),
        researches={"r1": 8, "r2": 8, "r4": 8, "r5": 8, "r6": 8, "r8": 6},
        active_queues=active_queues,
        raid_targets=raid_targets,
        raid_stats=dict(raid_stats or {}),
        account_points=account_points,
        newbie_protection=newbie_protection,
    )


def _e2e_server(
    clock: FakeClock,
    *,
    account_points: int = 120_000,
    newbie_protection: bool = False,
    ships: dict[str, int] | None = None,
    buildings: dict[str, int] | None = None,
    galaxy_systems: dict[tuple[int, int], list[dict[str, object]]] | None = None,
) -> FakeSpaceInvasionServer:
    planets = {
        12476: {
            "planet_id": 12476,
            "name": "Homeworld",
            "coords": "02:380:12",
            "planet_type": "normal",
            "temperature": 31,
            "fields_max": 230,
            "resources": [120_000, 120_000, 120_000, 120_000],
            "storage": [500_000, 500_000, 500_000, 500_000],
            "energy": {"produced": 600, "used": 200},
            "buildings": dict(buildings or {"b1": 10, "b2": 9, "b3": 9, "b4": 7, "b5": 8, "b9": 6, "b10": 5}),
            "ships": dict(ships if ships is not None else {"s1": 20, "s2": 20, "s4": 25, "s5": 10, "s10": 15}),
            "defense": {},
            "economy_rates": {"resource1": 400, "resource2": 400, "resource3": 400, "resource4": 400},
            "building_queue": [],
        }
    }
    return FakeSpaceInvasionServer(
        clock=clock,
        account_points=account_points,
        newbie_protection=newbie_protection,
        planets=planets,
        active_planet_id=12476,
        researches={"r1": 8, "r2": 8, "r4": 8, "r5": 8, "r6": 8, "r8": 6},
        galaxy_systems=galaxy_systems,
    )


def _fleet_views(srv: FakeSpaceInvasionServer) -> int:
    return sum(1 for item in srv.page_view_log if item.get("action") == "internalFleet")


def test_core_az_newbie_colors_budget_and_probe_hygiene() -> None:
    assert StrategyConfig().spy_via_galaxy_bar is False

    # Attack Zone boundary checks + AZ 18+ unlimited top band.
    assert attack_zone_for_points(999)["zone"] == 1
    assert attack_zone_for_points(120_000)["zone"] == 6
    assert attack_zone_for_points(1_500_000)["zone"] == 9
    assert attack_zone_for_points(250_000_000)["zone"] == TOP_ATTACK_ZONE_UNLIMITED
    assert attack_zone_for_points(6_000_000_000)["zone"] == 20

    for color in PROTECTED_STATUS_COLORS:
        msg = check_hostile_target_precheck(
            kind="SPY",
            target_coords="02:380:04",
            own_newbie_protection=False,
            own_points=120_000,
            target_status_color=color,
            target_is_inactive=False,
            target_is_spacia=False,
            target_points=120_000,
        )
        assert msg is not None and "protected" in msg.lower()

    # Active (light_red) target outside AZ +-2 blocks both SPY and ATTACK; <= +-2 and AZ 18+ allowed.
    for kind in ("SPY", "ATTACK"):
        far_msg = check_hostile_target_precheck(
            kind=kind,
            target_coords="02:380:04",
            own_newbie_protection=False,
            own_points=120_000,  # AZ 6
            target_status_color="light_red",
            target_is_inactive=False,
            target_is_spacia=False,
            target_points=1_500_000,  # AZ 9 (> +2)
        )
        assert far_msg is not None and "Attack Zone" in far_msg

        newbie_tgt = check_hostile_target_precheck(
            kind=kind,
            target_coords="02:380:04",
            own_newbie_protection=False,
            own_points=120_000,
            target_status_color="light_red",
            target_is_inactive=False,
            target_is_spacia=False,
            target_points=NEWBIE_PROTECTION_POINTS - 1,
        )
        assert newbie_tgt is not None and "newbie" in newbie_tgt.lower()

        own_newbie = check_hostile_target_precheck(
            kind=kind,
            target_coords="02:380:04",
            own_newbie_protection=True,
            own_points=5_000,
            target_status_color="light_red",
            target_is_inactive=False,
            target_is_spacia=False,
            target_points=12_000,
        )
        assert own_newbie is not None and "newbie" in own_newbie.lower()

    assert (
        check_hostile_target_precheck(
            kind="ATTACK",
            target_coords="02:380:04",
            own_newbie_protection=False,
            own_points=120_000,  # AZ 6
            target_status_color="light_red",
            target_is_inactive=False,
            target_is_spacia=False,
            target_points=600_000,  # AZ 8 (within +-2)
        )
        is None
    )
    assert (
        check_hostile_target_precheck(
            kind="ATTACK",
            target_coords="02:380:04",
            own_newbie_protection=False,
            own_points=300_000_000,  # AZ 18
            target_status_color="light_red",
            target_is_inactive=False,
            target_is_spacia=False,
            target_points=9_000_000_000,  # AZ 20 (both 18+ unlimited)
        )
        is None
    )
    assert (
        check_hostile_target_precheck(
            kind="ATTACK",
            target_coords="02:380:04",
            own_newbie_protection=True,
            own_points=4_000,
            target_status_color="yellow",
            target_is_inactive=True,
            target_is_spacia=False,
            target_points=2_000_000,
        )
        is None
    )

    assert soft_spy_budget_24h(0) == 24
    assert soft_spy_budget_24h(8) == 24
    assert soft_spy_budget_24h(10) == 25
    assert soft_spy_budget_24h(12) == 30

    assert (
        check_spy_probe_hygiene(
            coords="02:343:09",
            in_flight=True,
            last_spied_ts=0.0,
            last_spy_launch_ts=0.0,
            now_ts=T0,
        )
        is not None
    )
    assert (
        check_spy_probe_hygiene(
            coords="02:343:09",
            in_flight=False,
            last_spied_ts=T0 - 7200.0,
            last_spy_launch_ts=T0 - 120.0,
            now_ts=T0,
        )
        is not None
    )
    assert (
        check_spy_probe_hygiene(
            coords="02:343:09",
            in_flight=False,
            last_spied_ts=T0 - 1800.0,
            last_spy_launch_ts=T0 - 1850.0,
            now_ts=T0,
        )
        is not None
    )
    assert (
        check_spy_probe_hygiene(
            coords="02:343:09",
            in_flight=False,
            last_spied_ts=T0 - 3600.0,
            last_spy_launch_ts=T0 - 3650.0,
            now_ts=T0,
        )
        is None
    )


def test_db_queries_track_raids_24h_and_recent_spy_launches(pg_dsn: str) -> None:
    with DatabaseEngine.from_dsn(pg_dsn, pool_size=2, max_overflow=0) as engine:
        with db_uow(engine) as session:
            # 10 executed non-dry-run ATTACKs in trailing 24h (plus stale/dry/unexecuted noise).
            for idx in range(10):
                session.add(
                    ActionHistory(
                        ts=T0 - 3600.0 + idx * 60.0,
                        source="commander",
                        command="attack",
                        priority="P2",
                        kind="ATTACK",
                        planet_id=12476,
                        target_name=f"02:380:0{(idx % 9) + 1}",
                        reason="raid",
                        executed=1,
                        dry_run=0,
                    )
                )
            session.add(
                ActionHistory(
                    ts=T0 - 120.0,
                    source="commander",
                    command="attack",
                    priority="P2",
                    kind="ATTACK",
                    planet_id=12476,
                    target_name="02:380:04",
                    reason="dry",
                    executed=1,
                    dry_run=1,
                )
            )
            session.add(
                ActionHistory(
                    ts=T0 - 90_000.0,
                    source="commander",
                    command="attack",
                    priority="P2",
                    kind="ATTACK",
                    planet_id=12476,
                    target_name="02:380:04",
                    reason="old",
                    executed=1,
                    dry_run=0,
                )
            )
            session.add(
                RaidHistory(
                    attacked_ts=T0 - 500.0,
                    target_coords="02:380:05",
                    is_exempt=1,
                )
            )
            # SPY launches: executed normal + reason-only coords + dry-run/old ignored.
            session.add(
                ActionHistory(
                    ts=T0 - 1200.0,
                    source="commander",
                    command="spy",
                    priority="P2",
                    kind="SPY",
                    planet_id=12476,
                    target_name="2:343:9",
                    reason="probe",
                    executed=1,
                    dry_run=0,
                )
            )
            session.add(
                ActionHistory(
                    ts=T0 - 300.0,
                    source="commander",
                    command="spy",
                    priority="P2",
                    kind="SPY",
                    planet_id=12476,
                    target_name="Spacia Outpost",
                    reason="Spy 2:343:9 stale",
                    executed=1,
                    dry_run=0,
                )
            )
            session.add(
                ActionHistory(
                    ts=T0 - 100.0,
                    source="commander",
                    command="spy",
                    priority="P2",
                    kind="SPY",
                    planet_id=12476,
                    target_name="02:343:04",
                    reason="dry",
                    executed=1,
                    dry_run=1,
                )
            )

        with db_uow(engine) as session:
            assert query_raids_24h_count(session, now=T0) == 10
            launches = query_recent_spy_launches(session, now=T0)
            assert launches == {"02:343:09": pytest.approx(T0 - 300.0)}
            hyg = query_spy_hygiene_state(session, now=T0)
            assert hyg["raids_24h"] == 10
            assert hyg["recent_spy_launches"] == {"02:343:09": pytest.approx(T0 - 300.0)}
            # Existing query_spy_budget_24h dict shape stays unchanged.
            budget = query_spy_budget_24h(session, now=T0)
            assert set(budget.keys()) == {"unspied", "respy", "discovery_spies_1h"}


def test_planner_blocks_un_ingested_60m_cooldown_protected_az_and_respy_budget_quiet_hours() -> None:
    # 1. Repeat SPY burst shape (`02:343:09`) suppressed for un-ingested launch OR <60m cooldown; allowed >=60m.
    cfg = StrategyConfig(
        allow_raids=True,
        allow_galaxy_scan=True,
        allow_pvp_in_az=True,
        flight_page_cost_enabled=False,
        operator_quiet_hours_utc="",
    )
    un_ingested_state = _sample_planner_state(
        raid_targets=(
            {
                "coords": "02:343:09",
                "owner": "Spacia",
                "planet_name": "Spacia Post",
                "is_spacia": True,
                "status_color": "yellow",
                "is_inactive": True,
                "last_scanned_ts": T0 - 120.0,
                "last_spied_ts": 0.0,
            },
            {
                "coords": "02:343:04",
                "owner": "FarGiant",
                "planet_name": "OutOfAZ",
                "is_spacia": False,
                "status_color": "light_red",
                "is_inactive": False,
                "points": 2_000_000,  # AZ 10 vs own AZ 6
                "last_scanned_ts": T0 - 120.0,
                "last_spied_ts": 0.0,
            },
            {
                "coords": "02:343:05",
                "owner": "ProtectedGuy",
                "planet_name": "Vacation",
                "is_spacia": False,
                "status_color": "purple",
                "is_inactive": False,
                "points": 120_000,
                "last_scanned_ts": T0 - 120.0,
                "last_spied_ts": 0.0,
            },
        ),
        raid_stats={
            "spy_hygiene": {"raids_24h": 0, "recent_spy_launches": {"02:343:09": T0 - 300.0}},
            "spy_budget_24h": {"unspied": 0, "respy": 0, "discovery_spies_1h": 0},
        },
    )
    actions_blocked = plan_actions(un_ingested_state, config=cfg, now_ts=T0)
    assert [a for a in actions_blocked if a.kind == "SPY"] == []

    # Same target `< 3600s` after report ingested (`last_spied_ts` = T0 - 1800) stays blocked.
    cooled_state = replace(
        un_ingested_state,
        raid_targets=(
            {
                "coords": "02:343:09",
                "owner": "Spacia",
                "planet_name": "Spacia Post",
                "is_spacia": True,
                "status_color": "yellow",
                "is_inactive": True,
                "last_scanned_ts": T0 - 120.0,
                "last_spied_ts": T0 - 1800.0,
                "resources": {"pig_iron": 0, "metal": 0, "kryptonite": 0, "spice": 0},
            },
        ),
        raid_stats={
            "spy_hygiene": {"raids_24h": 0, "recent_spy_launches": {"02:343:09": T0 - 1850.0}},
            "spy_budget_24h": {"unspied": 0, "respy": 0, "discovery_spies_1h": 0},
        },
    )
    assert [a for a in plan_actions(cooled_state, config=cfg, now_ts=T0) if a.kind == "SPY"] == []

    # After >= 3600s and stale (>4h) report ingested after last launch, target is eligible again.
    ready_state = replace(
        un_ingested_state,
        raid_targets=(
            {
                "coords": "02:343:09",
                "owner": "Spacia",
                "planet_name": "Spacia Post",
                "is_spacia": True,
                "status_color": "yellow",
                "is_inactive": True,
                "last_scanned_ts": T0 - 120.0,
                "last_spied_ts": T0 - (5.0 * 3600.0),
                "resources": {"pig_iron": 120_000, "metal": 80_000, "kryptonite": 40_000, "spice": 20_000},
                "ships": {},
                "defense": {},
            },
        ),
        raid_stats={
            "spy_hygiene": {"raids_24h": 0, "recent_spy_launches": {"02:343:09": T0 - (5.0 * 3600.0) - 30.0}},
            "spy_budget_24h": {"unspied": 0, "respy": 0, "discovery_spies_1h": 0},
        },
    )
    assert any(
        a.kind == "SPY" and a.executable_now and "02:343:09" in a.target_name
        for a in plan_actions(ready_state, config=cfg, now_ts=T0)
    )

    # In-flight SPY in active_queues also blocks re-SPY immediately.
    in_flight_state = replace(
        ready_state,
        active_queues=(QueueJob(category="fleet", name="SPY → [02:343:09]", origin_coords="02:380:12"),),
    )
    assert [a for a in plan_actions(in_flight_state, config=cfg, now_ts=T0) if a.kind == "SPY"] == []

    # 2. `respy_spies` honours quiet hours (`T0` is 14:00 UTC) and soft 24h cap max(24, round(2.5*max(raids_24h,8))).
    stale_spacia = {
        "coords": "02:381:09",
        "owner": "Spacia",
        "planet_name": "StaleSpacia",
        "is_spacia": True,
        "status_color": "yellow",
        "is_inactive": True,
        "last_scanned_ts": T0 - 100.0,
        "last_spied_ts": T0 - (5.0 * 3600.0),  # > 4h stale_intel threshold
        "resources": {"pig_iron": 120_000, "metal": 80_000, "kryptonite": 40_000, "spice": 20_000},
        "ships": {},
        "defense": {},
    }
    respy_base = _sample_planner_state(
        raid_targets=(stale_spacia,),
        raid_stats={
            "spy_hygiene": {"raids_24h": 8, "recent_spy_launches": {}},
            "spy_budget_24h": {"unspied": 10, "respy": 14, "discovery_spies_1h": 0},  # 24 >= soft cap 24
        },
    )
    # At soft cap (24/24 with raids_24h=8), respy is held (`executable_now=False` with budget hold marker).
    cap_held = [a for a in plan_actions(respy_base, config=cfg, now_ts=T0) if a.kind == "SPY"]
    assert cap_held and all(not a.executable_now and "Soft 24h SPY budget" in a.reason for a in cap_held)

    # With raids_24h=12 -> soft cap=30 (24 < 30), respy IS executable outside quiet hours...
    under_cap_state = replace(
        respy_base,
        raid_stats={
            "spy_hygiene": {"raids_24h": 12, "recent_spy_launches": {}},
            "spy_budget_24h": {"unspied": 10, "respy": 14, "discovery_spies_1h": 0},
        },
    )
    assert any(
        a.kind == "SPY" and a.executable_now and "02:381:09" in a.target_name
        for a in plan_actions(under_cap_state, config=cfg, now_ts=T0)
    )
    # ...and held during operator quiet hours (`13:00-15:00` covers `14:00` UTC).
    quiet_cfg = replace(cfg, operator_quiet_hours_utc="13:00-15:00")
    quiet_held = [a for a in plan_actions(under_cap_state, config=quiet_cfg, now_ts=T0) if a.kind == "SPY"]
    assert quiet_held and all(not a.executable_now and "Quiet hours UTC" in a.reason for a in quiet_held)

    # 3. Colony free-slot probes in _fleet_helper_builds also honour un-ingested / <60m cooldown.
    col_cfg = replace(cfg, allow_colonize=True, max_planets=2)
    free_slot_row = {
        "coords": "02:380:07",
        "owner": "",
        "planet_name": "",
        "status_color": "free",
        "is_spacia": False,
        "last_scanned_ts": T0 - 60.0,
        "last_spied_ts": 0.0,
    }
    col_blocked = _sample_planner_state(
        raid_targets=(free_slot_row,),
        raid_stats={"spy_hygiene": {"raids_24h": 0, "recent_spy_launches": {"02:380:07": T0 - 300.0}}},
    )
    assert [a for a in plan_actions(col_blocked, config=col_cfg, now_ts=T0) if a.kind == "SPY"] == []
    col_ready = replace(col_blocked, raid_stats={"spy_hygiene": {"raids_24h": 0, "recent_spy_launches": {}}})
    assert any(
        a.kind == "SPY" and "02:380:07" in a.target_name for a in plan_actions(col_ready, config=col_cfg, now_ts=T0)
    )


@pytest.mark.usefixtures("pg_dsn")
def test_e2e_automated_preflight_blocks_before_fleet_and_enforces_uningested_and_60m_probe_cooldown() -> None:
    clock = FakeClock(T0)
    srv = _e2e_server(
        clock,
        account_points=120_000,  # AZ 6
        newbie_protection=False,
        galaxy_systems={
            (2, 343): [
                {
                    "position": 9,
                    "name": "Spacia Forward",
                    "owner": "Spacia",
                    "status_color": "yellow",
                    "is_spacia": True,
                },
                {
                    "position": 5,
                    "name": "ProtectedV",
                    "owner": "Shielded",
                    "status_color": "purple",
                    "is_spacia": False,
                },
                {
                    "position": 6,
                    "name": "OutAZ",
                    "owner": "Giant",
                    "status_color": "light_red",
                    "is_spacia": False,
                },
                {
                    "position": 7,
                    "name": "LittleOne",
                    "owner": "Rook",
                    "status_color": "light_red",
                    "is_spacia": False,
                },
                {
                    "position": 8,
                    "name": "ActivePeer",
                    "owner": "Peer",
                    "status_color": "light_red",
                    "is_spacia": False,
                },
            ]
        },
    )
    cfg = StrategyConfig(
        planner_mode="priority",
        max_planets=1,
        allow_raids=True,
        allow_pvp_in_az=True,
        spy_via_galaxy_bar=False,
        colony_escape_reserved_slots=1,
    )
    with E2ETestHarness(server=srv, clock=clock, config=cfg) as h:
        assert h.bridge is not None and h.bridge.ctx.db is not None and h.api is not None
        db = h.bridge.ctx.db
        now = clock.time()
        db.record_galaxy_slots(
            [
                GalaxySlot("02:343:05", 5, "ProtectedV", "Shielded", "purple"),
                GalaxySlot("02:343:06", 6, "OutAZ", "Giant", "light_red"),
                GalaxySlot("02:343:07", 7, "LittleOne", "Rook", "light_red"),
                GalaxySlot("02:343:08", 8, "ActivePeer", "Peer", "light_red"),
                GalaxySlot("02:343:09", 9, "Spacia Forward", "Spacia", "yellow", is_spacia=True),
            ],
            ts=now,
        )
        # Seed points on spy_targets (>60m ago so AZ/newbie/color preflight checks are tested directly, not 60m cooldown).
        for c, own, pts in (
            ("02:343:06", "Giant", 1_500_000),  # AZ 9 vs AZ 6
            ("02:343:07", "Rook", 5_000),  # < 10k newbie
            ("02:343:08", "Peer", 300_000),  # AZ 7 valid
        ):
            db.record_spy_report(
                SpyReport(target_coords=c, owner=own, resources=Resources(50_000, 50_000, 20_000, 10_000)),
                points=pts,
                is_inactive=False,
                status_color="light_red",
                ts=now - 4000.0,
            )
        h.bridge.ctx.raid_targets = tuple(db.get_spy_targets(limit=50))

        with h.api.automation_scope():
            # Initial state load populates ships & buildings before preflight.
            h.api.get_state(include_buildings=True)
            v0 = _fleet_views(srv)

            # 1. Protected color (purple), AZ mismatch, newbie protection: zero internalFleet opens.
            for tgt, marker in (
                ("02:343:05", "protected"),
                ("02:343:06", "attack zone"),
                ("02:343:07", "newbie"),
            ):
                r_spy = h.api.send_command({"command": "spy", "target_coords": tgt, "dry_run": False})
                assert r_spy["executed"] is False
                assert marker in str(r_spy["message"]).lower()
                assert _fleet_views(srv) == v0

                r_atk = h.api.send_command({"command": "attack", "target_coords": tgt, "dry_run": False})
                assert r_atk["executed"] is False
                assert marker in str(r_atk["message"]).lower()
                assert _fleet_views(srv) == v0

            # 2. BashTracker 3/24h on active Peer blocks ATTACK before internalFleet.
            for i in range(3):
                db.record_raid("02:343:08", attacked_ts=now - 300.0 + i, is_exempt=False)
            r_bash = h.api.send_command({"command": "attack", "target_coords": "02:343:08", "dry_run": False})
            assert r_bash["executed"] is False
            assert "BashTracker" in str(r_bash["message"])
            assert _fleet_views(srv) == v0

            # 3. Full fleet slots (b10=5 -> 6 physical slots -> 5 non-reserved with colony_escape_reserved_slots=1).
            srv.own_fadata_rows = [
                '{"id": %d, "t": 7200, "a": "RECYCLE", "start": "[02:380:12] Home", "dest": "[02:381:%02d] Debris", "tt": "2x Recycler"}'
                % (500 + idx, idx + 1)
                for idx in range(5)
            ]
            h.api.send_command({"command": "home_check"})
            r_slots = h.api.send_command({"command": "spy", "target_coords": "02:343:09", "dry_run": False})
            assert r_slots["executed"] is False
            assert "slot" in str(r_slots["message"]).lower()
            assert _fleet_views(srv) == v0
            srv.own_fadata_rows = []
            h.api.send_command({"command": "home_check"})

            # 4. Consecutive automated SPYs on 02:343:09: in-flight -> landed un-ingested -> <60m cooldown -> >=60m succeeds.
            first = h.api.send_command({"command": "spy", "target_coords": "02:343:09", "dry_run": False})
            assert first["executed"] is True
            v_after_first = _fleet_views(srv)
            assert v_after_first > v0

            second_inflight = h.api.send_command({"command": "spy", "target_coords": "02:343:09", "dry_run": False})
            assert second_inflight["executed"] is False
            assert "in flight" in str(second_inflight["message"]).lower()
            assert _fleet_views(srv) == v_after_first

            # After probe flight finishes (+2000s > 1800s) without spio report ingested, launch_ts > last_spied_ts still blocks.
            clock.advance(2000.0)
            h.api.send_command({"command": "home_check"})
            second_un_ingested = h.api.send_command({"command": "spy", "target_coords": "02:343:09", "dry_run": False})
            assert second_un_ingested["executed"] is False
            assert "not yet ingested" in str(second_un_ingested["message"]).lower()
            assert _fleet_views(srv) == v_after_first

            # Simulate spy report ingestion: pending cleared, 60m cooldown from spied/launched ts still blocks!
            db.record_spy_report(
                SpyReport(
                    target_coords="02:343:09",
                    owner="Spacia",
                    resources=Resources(40_000, 30_000, 10_000, 5_000),
                ),
                is_inactive=True,
                ts=clock.time(),
            )
            h.api.get_state(include_buildings=False)
            third = h.api.send_command({"command": "spy", "target_coords": "02:343:09", "dry_run": False})
            assert third["executed"] is False
            assert "cooled down" in str(third["message"]).lower()
            assert _fleet_views(srv) == v_after_first

            # Advance past 60m cooldown -> SPY succeeds again.
            clock.advance(3650.0)
            fourth = h.api.send_command({"command": "spy", "target_coords": "02:343:09", "dry_run": False})
            assert fourth["executed"] is True
            assert _fleet_views(srv) > v_after_first

            # 5. Missing stationed spy probes (s10=0) aborts BEFORE internalFleet.
            db.record_spy_report(
                SpyReport(
                    target_coords="02:343:09",
                    owner="Spacia",
                    resources=Resources(40_000, 30_000, 10_000, 5_000),
                ),
                is_inactive=True,
                ts=clock.time(),
            )
            clock.advance(3650.0)
            srv.planets[12476]["ships"]["s10"] = 0
            srv.sync_planets_snapshot()
            h.get_dashboard(refresh=1)
            v_before_noship = _fleet_views(srv)
            r_no_s10 = h.api.send_command({"command": "spy", "target_coords": "02:343:09", "dry_run": False})
            assert r_no_s10["executed"] is False
            assert "s10" in str(r_no_s10["message"]).lower()
            assert _fleet_views(srv) == v_before_noship


@pytest.mark.usefixtures("pg_dsn")
def test_e2e_commander_two_consecutive_ticks_do_not_double_spy_before_report_ingestion() -> None:
    clock = FakeClock(T0)
    srv = _e2e_server(
        clock,
        galaxy_systems={
            (2, 380): [
                {
                    "position": 9,
                    "name": "Spacia Forward",
                    "owner": "Spacia",
                    "status_color": "yellow",
                    "is_spacia": True,
                },
                {
                    "position": 12,
                    "name": "Homeworld",
                    "owner": "ventkx86",
                    "status_color": "white",
                    "is_spacia": False,
                },
            ]
        },
    )
    srv.planets[12476]["resources"] = [0, 0, 0, 5_000]
    cfg = StrategyConfig(
        planner_mode="priority",
        max_planets=1,
        allow_raids=True,
        allow_galaxy_scan=True,
        allow_research=False,
        allow_fleet_research=False,
        allow_shipyard=False,
        gate_probation_minutes=0,
        spy_via_galaxy_bar=False,
        operator_quiet_hours_utc="",
    )
    with E2ETestHarness(server=srv, clock=clock, config=cfg) as h:
        assert h.bridge is not None and h.bridge.ctx.db is not None and h.api is not None
        clock.advance(700.0)
        h.bridge.ctx.db.record_galaxy_slots(
            [GalaxySlot("02:380:09", 9, "Spacia Forward", "Spacia", "yellow", is_spacia=True)],
            ts=clock.time() - 30.0,
        )
        run_commander_tick(h.api, live=True, max_actions=4, config=cfg)
        v_tick1 = _fleet_views(srv)
        assert v_tick1 >= 1

        # Second immediate tick: un-ingested launch prevents both planner & preflight from re-spying.
        clock.advance(30.0)
        run_commander_tick(h.api, live=True, max_actions=4, config=cfg)
        assert _fleet_views(srv) == v_tick1

        # Even verify Spacia bash cap (tier 0 = 3/24h): 3 raids block 4th ATTACK preflight.
        db = h.bridge.ctx.db
        now = clock.time()
        db.record_spy_report(
            SpyReport(
                target_coords="02:380:09",
                owner="Spacia",
                resources=Resources(50_000, 50_000, 20_000, 10_000),
            ),
            is_inactive=True,
            ts=now - 5.0,
        )
        for i in range(3):
            db.record_raid("02:380:09", attacked_ts=now - 200.0 + i, is_exempt=False)
        with h.api.automation_scope():
            v_before_spacia_bash = _fleet_views(srv)
            atk_res = h.api.send_command({"command": "attack", "target_coords": "02:380:09", "dry_run": False})
            assert atk_res["executed"] is False
            assert "BashTracker 3/24h" in str(atk_res["message"])
            assert _fleet_views(srv) == v_before_spacia_bash


@pytest.mark.usefixtures("pg_dsn")
def test_include_buildings_false_slot_guard_skips_unknown_and_enforces_observed_slots() -> None:
    clock = FakeClock(T0)
    srv = _e2e_server(
        clock,
        buildings={"b1": 5, "b5": 5, "b9": 3, "b10": 1},
        galaxy_systems={
            (2, 343): [
                {
                    "position": 8,
                    "name": "Spacia Neighbor",
                    "owner": "Spacia",
                    "status_color": "yellow",
                    "is_spacia": True,
                },
                {
                    "position": 9,
                    "name": "Spacia Forward",
                    "owner": "Spacia",
                    "status_color": "yellow",
                    "is_spacia": True,
                },
            ]
        },
    )
    cfg = StrategyConfig(
        planner_mode="priority",
        max_planets=1,
        allow_raids=True,
        spy_via_galaxy_bar=False,
        colony_escape_reserved_slots=1,
    )
    with E2ETestHarness(server=srv, clock=clock, config=cfg) as h:
        assert h.api is not None and h.bridge is not None and h.bridge.ctx.db is not None
        h.bridge.ctx.db.record_galaxy_slots(
            [
                GalaxySlot("02:343:08", 8, "Spacia Neighbor", "Spacia", "yellow", is_spacia=True),
                GalaxySlot("02:343:09", 9, "Spacia Forward", "Spacia", "yellow", is_spacia=True),
            ],
            ts=clock.time() - 30.0,
        )
        # Even if `b10` is 1 (max 2 physical slots, 1 free non-escape) with `include_buildings=False` cold state
        # (`buildings={}` initially, no observed slot limit yet), first SPY is NOT false-aborted at 1 slot.
        with h.api.automation_scope():
            h.api.get_state(include_buildings=False)
            r_ok = h.api.send_command({"command": "spy", "target_coords": "02:343:09", "dry_run": False})
            assert r_ok["executed"] is True
            v_after_ok = _fleet_views(srv)

            # Populate observed_fleet_slots_by_pid via fleet dispatch/include_buildings=True or active fleet,
            # and verify 1/2 slots filled blocks 2nd SPY to a fresh target even with `include_buildings=False`.
            h.bridge.ctx.observed_fleet_slots_by_pid[12476] = (1, 2)
            srv.own_fadata_rows = [
                '{"id": 701, "t": 7200, "a": "RECYCLE", "start": "[02:380:12] Home", "dest": "[02:381:02] Debris", "tt": "2x Recycler"}'
            ]
            clock.advance(4000.0)
            h.api.send_command({"command": "home_check"})
            h.api.get_state(include_buildings=False)
            r_full = h.api.send_command({"command": "spy", "target_coords": "02:343:08", "dry_run": False})
            assert r_full["executed"] is False
            assert "slot" in str(r_full["message"]).lower()
            assert _fleet_views(srv) == v_after_ok
            _ = cast(dict[str, object], r_full)
