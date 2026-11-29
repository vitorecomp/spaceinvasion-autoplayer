"""End-to-end verification of `galaxy-budget-1`: SPY 0-hit routing, 5m/30m system caches, night hold, and counter parity."""

from __future__ import annotations

from datetime import datetime, timezone
import unittest

from backend.core.config import StrategyConfig
from backend.core.page_purpose import PAGE_LEDGER, galaxy_views_snapshot, total_galaxy_views
from backend.parsing.models import Resources, SpyReport
from backend.session.auth import AntiBotChallengeError
from tests.e2e.harness import E2ETestHarness, FakeClock, FakeSpaceInvasionServer


def _colonies() -> dict[int, dict[str, object]]:
    ships = {"s1": 30, "s2": 30, "s4": 30, "s5": 10, "s10": 15, "s11": 30}
    rates = {"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100, "resource5": 100}
    return {
        12476: {
            "planet_id": 12476,
            "name": "Home",
            "coords": "02:380:12",
            "planet_type": "normal",
            "temperature": 31,
            "fields_max": 230,
            "resources": [120_000, 120_000, 120_000, 120_000],
            "storage": [500_000, 500_000, 500_000, 500_000],
            "energy": {"produced": 400, "used": 100},
            "buildings": {"b1": 5, "b5": 6, "b9": 3, "b10": 8},
            "ships": dict(ships),
            "defense": {},
            "economy_rates": dict(rates),
            "building_queue": [],
        },
        12477: {
            "planet_id": 12477,
            "name": "ColonyTwo",
            "coords": "02:381:07",
            "planet_type": "normal",
            "temperature": 24,
            "fields_max": 210,
            "resources": [120_000, 120_000, 120_000, 120_000],
            "storage": [500_000, 500_000, 500_000, 500_000],
            "energy": {"produced": 400, "used": 100},
            "buildings": {"b1": 4, "b5": 6, "b9": 3, "b10": 8},
            "ships": dict(ships),
            "defense": {},
            "economy_rates": dict(rates),
            "building_queue": [],
        },
    }


def _budget_galaxy_systems() -> dict[tuple[int, int], list[dict[str, object]]]:
    return {
        (2, 380): [
            {
                "position": 4,
                "name": "IdleAlpha",
                "owner": "SleepyOne",
                "status_color": "yellow",
                "has_debris": True,
                "rubble": [25_000, 25_000, 0, 0],  # 50k total >= 4k day, < 150k night
                "is_spacia": False,
            },
            {
                "position": 8,
                "name": "IdleBeta",
                "owner": "SleepyTwo",
                "status_color": "yellow",
                "has_debris": True,
                "rubble": [20_000, 20_000, 0, 0],  # 40k total >= 4k day, < 150k night
                "is_spacia": False,
            },
            {
                "position": 9,
                "name": "Spacia Outpost",
                "owner": "Spacia",
                "status_color": "yellow",
                "has_debris": True,
                "rubble": [20_000, 20_000, 0, 0],  # 40k total
                "is_spacia": True,
            },
            {
                "position": 12,
                "name": "Home",
                "owner": "ventkx86",
                "status_color": "white",
                "has_debris": False,
                "is_spacia": False,
            },
        ],
        (2, 381): [
            {
                "position": 11,
                "name": "Spacia Forward",
                "owner": "Spacia",
                "status_color": "yellow",
                "has_debris": True,
                "rubble": [100_000, 100_000, 0, 0],  # 200k total >= 150k night
                "is_spacia": True,
            },
        ],
        (2, 382): [
            {
                "position": 7,
                "name": "QuietColony",
                "owner": "Idle382",
                "status_color": "yellow",
                "has_debris": True,
                "rubble": [1_500, 1_500, 0, 0],  # 3k total < 4k day!
                "is_spacia": False,
            },
        ],
    }


def _spy_reports() -> dict[str, dict[str, object]]:
    return {
        "02:380:04": {
            "owner": "SleepyOne",
            "resources": {"pig_iron": 90_000, "metal": 90_000, "kryptonite": 40_000, "spice": 20_000},
            "fleet": {},
            "defense": {},
            "dug_in": False,
            "is_spacia": False,
        },
        "02:380:08": {
            "owner": "SleepyTwo",
            "resources": {"pig_iron": 70_000, "metal": 70_000, "kryptonite": 30_000, "spice": 10_000},
            "fleet": {},
            "defense": {},
            "dug_in": False,
            "is_spacia": False,
        },
        "02:380:09": {
            "owner": "Spacia",
            "resources": {"pig_iron": 80_000, "metal": 80_000, "kryptonite": 40_000, "spice": 20_000},
            "fleet": {},
            "defense": {},
            "dug_in": False,
            "is_spacia": True,
        },
        "02:381:11": {
            "owner": "Spacia",
            "resources": {"pig_iron": 80_000, "metal": 80_000, "kryptonite": 40_000, "spice": 20_000},
            "fleet": {},
            "defense": {},
            "dug_in": False,
            "is_spacia": True,
        },
    }


class TestGalaxyBudgetE2E(unittest.TestCase):
    def test_default_spy_has_zero_galaxy_hits_and_preserves_planet_chooser(self) -> None:
        clock = FakeClock(initial=datetime(2026, 11, 25, 14, 0, tzinfo=timezone.utc).timestamp())
        srv = FakeSpaceInvasionServer(
            clock=clock,
            planets=_colonies(),
            active_planet_id=12476,
            galaxy_layout="2d_map",
            fleet_form_dialect="standard",
            galaxy_systems=_budget_galaxy_systems(),
            spy_reports=_spy_reports(),
            deduct_dispatched_ships=True,
        )
        PAGE_LEDGER.reset()
        self.addCleanup(PAGE_LEDGER.reset)
        cfg = StrategyConfig(allow_raids=True, allow_transport=True)
        with E2ETestHarness(server=srv, config=cfg) as h:
            h.api.get_state(include_buildings=True)
            srv.page_view_log.clear()
            PAGE_LEDGER.reset()

            for c in (
                {"command": "spy", "target_coords": "02:380:04", "planet_id": 12476, "dry_run": False},
                {"command": "spy", "target_coords": "02:380:09", "planet_id": 12476, "dry_run": False},
                {"command": "spy", "target_coords": "02:381:11", "planet_id": 12477, "dry_run": False},
            ):
                res = h.api.send_command(c)
                self.assertTrue(res["executed"], res)
                clock.advance(5.0)

            self.assertEqual([v for v in srv.page_view_log if v["action"] == "internalGalaxy"], [])
            self.assertEqual([v for v in srv.page_view_log if v["action"] == "internalBuildings"], [])
            self.assertEqual(total_galaxy_views(), 0)
            self.assertEqual(len(srv.launched_fleets), 3)
            self.assertTrue(any("newPlanet=12477" in c for c in h.driver.native_click_log))

            # Explicit opt-in restores 2D quick-spy and increments galaxy_views under 'spy'.
            h.api.send_command({"command": "update_config", "config": {"spy_via_galaxy_bar": True}})
            res_opt = h.api.send_command(
                {"command": "spy", "target_coords": "02:380:04", "planet_id": 12476, "dry_run": False}
            )
            self.assertTrue(res_opt["executed"], res_opt)
            self.assertGreater(total_galaxy_views(), 0)
            self.assertGreater(galaxy_views_snapshot()["by_purpose"].get("spy", 0), 0)

    def test_two_raids_same_system_share_one_galaxy_view_and_spacia_fresh_spy_skips(self) -> None:
        start_ts = datetime(2026, 11, 25, 14, 0, tzinfo=timezone.utc).timestamp()
        clock = FakeClock(initial=start_ts)
        raid_planets = _colonies()
        for p in raid_planets.values():
            p["resources"] = [0, 0, 0, 0]
            p["ships"] = {"s1": 30, "s2": 30, "s4": 30, "s5": 10, "s10": 15, "s11": 0}
        raid_systems = _budget_galaxy_systems()
        for slot in raid_systems[(2, 380)]:
            slot["has_debris"] = False
        srv = FakeSpaceInvasionServer(
            clock=clock,
            planets=raid_planets,
            active_planet_id=12476,
            galaxy_layout="2d_map",
            fleet_form_dialect="standard",
            galaxy_systems=raid_systems,
            spy_reports=_spy_reports(),
            deduct_dispatched_ships=True,
        )
        cfg = StrategyConfig(
            allow_raids=True,
            allow_research=False,
            allow_shipyard=False,
            allow_colonize=False,
            allow_transport=False,
            allow_multi_planet=True,
            reserved_spy_slots=0,
            flight_page_cost_enabled=False,
            harvest_floor_r_hi_share=0.0,
            harvest_floor_raid_share=0.0,
        )
        PAGE_LEDGER.reset()
        self.addCleanup(PAGE_LEDGER.reset)
        with E2ETestHarness(server=srv, config=cfg) as h:
            assert h.bridge.ctx.db is not None
            clock.advance(601.0)
            # 1) Seed 2 inactive player targets in (2, 380) and run two tick_once raids within 5m.
            for coords, owner in (("02:380:04", "SleepyOne"), ("02:380:08", "SleepyTwo")):
                rep_data = _spy_reports()[coords]
                h.bridge.ctx.db.record_spy_report(
                    SpyReport(
                        target_coords=coords,
                        owner=owner,
                        resources=Resources(
                            int(rep_data["resources"]["pig_iron"]),  # type: ignore[index]
                            int(rep_data["resources"]["metal"]),  # type: ignore[index]
                            int(rep_data["resources"]["kryptonite"]),  # type: ignore[index]
                            int(rep_data["resources"]["spice"]),  # type: ignore[index]
                        ),
                        fleet={},
                        defense={},
                        dug_in=False,
                    ),
                    is_inactive=True,
                    ts=clock.time() - 120.0,
                )
            h.bridge.state_cache.refresh_raid_targets_locked(limit=100)
            h.api.get_state(include_buildings=True)
            srv.page_view_log.clear()
            PAGE_LEDGER.reset()

            r1 = h.api.send_command({"command": "tick_once", "dry_run": False})
            self.assertTrue(r1["executed"], r1)
            self.assertEqual(r1["action"]["kind"], "ATTACK")
            clock.advance(45.0)
            r2 = h.api.send_command({"command": "tick_once", "dry_run": False})
            self.assertTrue(r2["executed"], r2)
            self.assertEqual(r2["action"]["kind"], "ATTACK")
            gal_raids = [v for v in srv.page_view_log if v["action"] == "internalGalaxy"]
            self.assertEqual(len(gal_raids), 1)
            self.assertEqual(total_galaxy_views(), 1)

            # 2) Cache expires after 301s and re-fetches, catching a target that became active.
            clock.advance(301.0)
            srv.galaxy_systems[(2, 380)][0]["status_color"] = "light_red"
            h.bridge.ctx.db.record_spy_report(
                SpyReport(
                    target_coords="02:380:04",
                    owner="SleepyOne",
                    resources=Resources(500_000, 500_000, 200_000, 100_000),
                    fleet={},
                    defense={},
                    dug_in=False,
                ),
                is_inactive=True,
                ts=clock.time() - 60.0,
            )
            srv.launched_fleets.clear()
            r_active = h.api.send_command({"command": "tick_once", "dry_run": False})
            self.assertFalse(r_active["executed"])
            self.assertIn("active", r_active["message"].lower())
            self.assertEqual(len([v for v in srv.page_view_log if v["action"] == "internalGalaxy"]), 2)

            # 3) Spacia ATTACK with fresh (<30m) spy report skips internalGalaxy completely (0 views).
            h.bridge.ctx.db.record_spy_report(
                SpyReport(
                    target_coords="02:381:11",
                    owner="Spacia",
                    resources=Resources(80_000, 80_000, 40_000, 20_000),
                    fleet={},
                    defense={},
                    dug_in=False,
                ),
                is_inactive=True,
                ts=clock.time() - 600.0,
            )
            srv.page_view_log.clear()
            r_spacia_fresh = h.api.send_command(
                {"command": "attack", "target_coords": "02:381:11", "planet_id": 12476, "dry_run": False}
            )
            self.assertTrue(r_spacia_fresh["executed"], r_spacia_fresh)
            self.assertEqual([v for v in srv.page_view_log if v["action"] == "internalGalaxy"], [])

            # 4) Stale (>30m) Spacia spy report runs 1 internalGalaxy check when (2, 381) isn't cached yet.
            h.bridge.ctx.preflight_galaxy_system_cache.pop((2, 381), None)
            clock.advance(2000.0)
            r_spacia_stale = h.api.send_command(
                {"command": "attack", "target_coords": "02:381:11", "planet_id": 12476, "dry_run": False}
            )
            self.assertTrue(r_spacia_stale["executed"], r_spacia_stale)
            self.assertEqual(len([v for v in srv.page_view_log if v["action"] == "internalGalaxy"]), 1)

    def test_recycle_30m_system_cache_and_night_quiet_hours_hold(self) -> None:
        day_ts = datetime(2026, 11, 25, 14, 0, tzinfo=timezone.utc).timestamp()
        clock = FakeClock(initial=day_ts)
        srv = FakeSpaceInvasionServer(
            clock=clock,
            planets=_colonies(),
            active_planet_id=12476,
            galaxy_layout="2d_map",
            fleet_form_dialect="standard",
            galaxy_systems=_budget_galaxy_systems(),
            deduct_dispatched_ships=True,
        )
        cfg = StrategyConfig(allow_raids=True, operator_quiet_hours_utc="01:00-07:00")
        self.addCleanup(PAGE_LEDGER.reset)
        with E2ETestHarness(server=srv, config=cfg) as h:
            h.bridge.ctx.galaxy_debris_amounts.update(
                {
                    "02:380:04": {"pig_iron": 25_000, "metal": 25_000, "kryptonite": 0, "spice": 0},
                    "02:380:08": {"pig_iron": 20_000, "metal": 20_000, "kryptonite": 0, "spice": 0},
                    "02:381:11": {"pig_iron": 100_000, "metal": 100_000, "kryptonite": 0, "spice": 0},
                    "02:382:07": {"pig_iron": 1_500, "metal": 1_500, "kryptonite": 0, "spice": 0},
                }
            )
            h.api.get_state(include_buildings=True)
            srv.page_view_log.clear()

            # 1) Day: 3k debris < 4k is held with 0 galaxy hits.
            res_low = h.api.send_command(
                {
                    "command": "recycle",
                    "target_coords": "02:382:07",
                    "planet_id": 12476,
                    "quantity": 1,
                    "dry_run": False,
                }
            )
            self.assertFalse(res_low["executed"])
            self.assertIn("galaxy-hit price gate", res_low["message"])
            self.assertEqual([v for v in srv.page_view_log if v["action"] == "internalGalaxy"], [])

            # 2) Two RECYCLEs into (2, 380) within 30m -> only 1 internalGalaxy view!
            r1 = h.api.send_command(
                {
                    "command": "recycle",
                    "target_coords": "02:380:04",
                    "planet_id": 12476,
                    "quantity": 2,
                    "dry_run": False,
                }
            )
            self.assertTrue(r1["executed"], r1)
            clock.advance(600.0)
            r2 = h.api.send_command(
                {
                    "command": "recycle",
                    "target_coords": "02:380:08",
                    "planet_id": 12477,
                    "quantity": 2,
                    "dry_run": False,
                }
            )
            self.assertTrue(r2["executed"], r2)
            self.assertEqual(len([v for v in srv.page_view_log if v["action"] == "internalGalaxy"]), 1)

            # 3) Night quiet hours (advance 13h -> 03:10 UTC): <150k & unmeasured held (0 views); >=150k executes.
            clock.advance(13 * 3600.0)
            srv.page_view_log.clear()
            r_night_low = h.api.send_command(
                {
                    "command": "recycle",
                    "target_coords": "02:380:04",
                    "planet_id": 12476,
                    "quantity": 2,
                    "dry_run": False,
                }
            )
            self.assertFalse(r_night_low["executed"])
            self.assertIn("night quiet-hours", r_night_low["message"])

            h.bridge.ctx.galaxy_debris_amounts.pop("02:382:07", None)
            r_night_unk = h.api.send_command(
                {
                    "command": "recycle",
                    "target_coords": "02:382:07",
                    "planet_id": 12476,
                    "quantity": 2,
                    "dry_run": False,
                }
            )
            self.assertFalse(r_night_unk["executed"])
            self.assertIn("unmeasured debris held at night", r_night_unk["message"])
            self.assertEqual([v for v in srv.page_view_log if v["action"] == "internalGalaxy"], [])

            r_night_big = h.api.send_command(
                {
                    "command": "recycle",
                    "target_coords": "02:381:11",
                    "planet_id": 12476,
                    "quantity": 5,
                    "dry_run": False,
                }
            )
            self.assertTrue(r_night_big["executed"], r_night_big)
            self.assertEqual(len([v for v in srv.page_view_log if v["action"] == "internalGalaxy"]), 1)

    def test_gate_blocked_and_alien_galaxy_loads_counted_once_without_double_count(self) -> None:
        clock = FakeClock()
        srv = FakeSpaceInvasionServer(
            clock=clock,
            planets=_colonies(),
            active_planet_id=12476,
            galaxy_layout="2d_map",
            fleet_form_dialect="standard",
            galaxy_systems=_budget_galaxy_systems(),
        )
        PAGE_LEDGER.reset()
        self.addCleanup(PAGE_LEDGER.reset)
        with E2ETestHarness(server=srv, config=StrategyConfig(allow_alien_attacks=True)) as h:
            h.api.get_state(include_buildings=True)
            srv.page_view_log.clear()
            PAGE_LEDGER.reset()

            # Gate-blocked internalGalaxy open still increments total_galaxy_views() once.
            srv.inject_antibot = "Bitte Sicherheitsabfrage"
            srv.inject_antibot_on_action = "internalGalaxy"
            with h.bridge.ctx.client_factory(0) as cli:
                with self.assertRaises(AntiBotChallengeError):
                    cli.open_galaxy(galaxy=2, system=380, priority="interactive")
            self.assertEqual(total_galaxy_views(), 1)

            # Reset anti-bot and probe Black Hole at (2, 380) -> counted under 'alien' once.
            srv.inject_antibot = None
            srv.inject_antibot_on_action = None
            res_probe = h.api.send_command({"command": "alien_attack", "galaxy": 2, "system": 380, "probe": True})
            self.assertTrue(res_probe.get("ok"), res_probe)
            snap = galaxy_views_snapshot()
            self.assertEqual(snap["by_purpose"].get("alien"), 1)
            self.assertEqual(
                total_galaxy_views(),
                len([v for v in srv.page_view_log if v["action"] == "internalGalaxy"]),
            )
