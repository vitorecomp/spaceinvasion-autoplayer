"""End-to-end verification of `page-cut-2`: cross-colony page budgets, 2D quick-spy, and notices."""

from __future__ import annotations

import unittest

from backend.core.config import StrategyConfig
from backend.core.page_purpose import PAGE_LEDGER
from tests.e2e.harness import E2ETestHarness, FakeClock, FakeSpaceInvasionServer


def _multi_colony_planets() -> dict[int, dict[str, object]]:
    base_ships = {"s1": 30, "s2": 30, "s4": 30, "s10": 15, "s11": 30}
    base_rates = {"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100, "resource5": 100}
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
            "buildings": {"b1": 5, "b5": 6, "b9": 3, "b10": 5},
            "ships": dict(base_ships),
            "defense": {},
            "economy_rates": dict(base_rates),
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
            "buildings": {"b1": 4, "b5": 6, "b9": 3, "b10": 5},
            "ships": dict(base_ships),
            "defense": {},
            "economy_rates": dict(base_rates),
            "building_queue": [],
        },
        12478: {
            "planet_id": 12478,
            "name": "ColonyThree",
            "coords": "02:382:04",
            "planet_type": "normal",
            "temperature": 20,
            "fields_max": 200,
            "resources": [120_000, 120_000, 120_000, 120_000],
            "storage": [500_000, 500_000, 500_000, 500_000],
            "energy": {"produced": 400, "used": 100},
            "buildings": {"b1": 4, "b5": 6, "b9": 3, "b10": 5},
            "ships": dict(base_ships),
            "defense": {},
            "economy_rates": dict(base_rates),
            "building_queue": [],
        },
    }


def _spy_reports() -> dict[str, dict[str, object]]:
    return {
        "02:380:04": {
            "owner": "SleepyOne",
            "resources": {"pig_iron": 40_000, "metal": 40_000, "kryptonite": 20_000, "spice": 10_000},
            "fleet": {},
            "defense": {},
            "dug_in": False,
            "is_spacia": False,
        },
        "02:380:09": {
            "owner": "Spacia",
            "resources": {"pig_iron": 60_000, "metal": 60_000, "kryptonite": 30_000, "spice": 15_000},
            "fleet": {},
            "defense": {},
            "dug_in": False,
            "is_spacia": True,
        },
        "02:381:05": {
            "owner": "Idle381",
            "resources": {"pig_iron": 40_000, "metal": 40_000, "kryptonite": 20_000, "spice": 10_000},
            "fleet": {},
            "defense": {},
            "dug_in": False,
            "is_spacia": False,
        },
    }


class TestPageCut2E2E(unittest.TestCase):
    def test_e2e_mission_matrix_pages_per_flight_and_zero_failures(self) -> None:
        self.addCleanup(PAGE_LEDGER.reset)
        clock = FakeClock()
        srv = FakeSpaceInvasionServer(
            clock=clock,
            planets=_multi_colony_planets(),
            active_planet_id=12476,
            galaxy_layout="2d_map",
            fleet_form_dialect="standard",
            spy_reports=_spy_reports(),
            deduct_dispatched_ships=True,
        )
        cfg = StrategyConfig(
            allow_raids=True,
            allow_transport=True,
            spy_via_galaxy_bar=True,
            recycle_hit_price_enabled=False,
        )
        with E2ETestHarness(server=srv, config=cfg) as h:
            h.api.get_state(include_buildings=True)
            srv.page_view_log.clear()

            # 1) 4 SPY flights across occupied, Spacia (preflighted), same-colony & cross-colony
            spy_cmds = [
                {"command": "spy", "target_coords": "02:380:04", "planet_id": 12476, "dry_run": False},
                {"command": "spy", "target_coords": "02:380:09", "planet_id": 12476, "dry_run": False},
                {"command": "spy", "target_coords": "02:381:05", "planet_id": 12476, "dry_run": False},
                {"command": "spy", "target_coords": "02:381:11", "planet_id": 12477, "dry_run": False},
            ]
            spy_views = 0
            for c in spy_cmds:
                v0 = len(srv.page_view_log)
                r = h.api.send_command(c)
                self.assertTrue(r["executed"], r)
                spy_views += len(srv.page_view_log) - v0
                clock.advance(5.0)
            self.assertLessEqual(spy_views / len(spy_cmds), 2.5)
            self.assertEqual([v for v in srv.page_view_log if v["action"] == "internalFleet"], [])

            # 2) Sequential cross-colony ATTACK flights across 3 colonies (first switches 12477->12478->12476)
            atk_cmds = [
                {"command": "attack", "target_coords": "02:380:04", "planet_id": 12478, "dry_run": False},
                {"command": "attack", "target_coords": "02:380:04", "planet_id": 12476, "dry_run": False},
                {"command": "attack", "target_coords": "02:381:05", "planet_id": 12477, "dry_run": False},
            ]
            atk_views = 0
            for c in atk_cmds:
                v0 = len(srv.page_view_log)
                r = h.api.send_command(c)
                self.assertTrue(r["executed"], r)
                atk_views += len(srv.page_view_log) - v0
                clock.advance(5.0)
            self.assertLessEqual(atk_views / len(atk_cmds), 5.5)

            # 3) Cross-colony TRANSPORT sequence
            tr_cmds = [
                {
                    "command": "transport",
                    "planet_id": 12476,
                    "dest_planet_id": 12477,
                    "resources": {"metal": 5000},
                    "dry_run": False,
                },
                {
                    "command": "transport",
                    "planet_id": 12478,
                    "dest_planet_id": 12476,
                    "resources": {"metal": 5000},
                    "dry_run": False,
                },
            ]
            tr_views = 0
            for c in tr_cmds:
                v0 = len(srv.page_view_log)
                r = h.api.send_command(c)
                self.assertTrue(r["executed"], r)
                tr_views += len(srv.page_view_log) - v0
                clock.advance(5.0)
            self.assertLessEqual(tr_views / len(tr_cmds), 4.6)

            # 4) Cross-colony RECYCLE sequence (with live galaxy debris preflight; post-launch F_planets owned by page-cut-1)
            h.bridge.ctx.galaxy_debris_amounts.update(
                {
                    "02:380:09": {"pig_iron": 5_000, "metal": 0, "kryptonite": 0, "spice": 0},
                    "02:382:07": {"pig_iron": 5_000, "metal": 0, "kryptonite": 0, "spice": 0},
                }
            )
            rec_cmds = [
                {
                    "command": "recycle",
                    "target_coords": "02:380:09",
                    "planet_id": 12477,
                    "quantity": 2,
                    "dry_run": False,
                },
                {
                    "command": "recycle",
                    "target_coords": "02:382:07",
                    "planet_id": 12478,
                    "quantity": 2,
                    "dry_run": False,
                },
            ]
            rec_non_fplanets = 0
            for c in rec_cmds:
                v0 = len(srv.page_view_log)
                r = h.api.send_command(c)
                self.assertTrue(r["executed"], r)
                rec_non_fplanets += sum(1 for v in srv.page_view_log[v0:] if v["frame"] != "F_planets")
                clock.advance(5.0)
            self.assertLessEqual(rec_non_fplanets / len(rec_cmds), 5.5)
            self.assertEqual([v for v in srv.page_view_log if v["action"] == "internalBuildings"], [])
            self.assertGreaterEqual(len(h.driver.native_hover_log), 1)
            self.assertEqual(h.driver.js_click_log, [])
            print(
                f"E2E_MATRIX_PAGES: SPY={spy_views}/{len(spy_cmds)}={spy_views / len(spy_cmds):.2f} "
                f"ATTACK={atk_views}/{len(atk_cmds)}={atk_views / len(atk_cmds):.2f} "
                f"TRANSPORT={tr_views}/{len(tr_cmds)}={tr_views / len(tr_cmds):.2f} "
                f"RECYCLE(excl_F_planets)={rec_non_fplanets}/{len(rec_cmds)}={rec_non_fplanets / len(rec_cmds):.2f}"
            )

    def test_e2e_unconfirmed_2d_spy_persists_notice_without_resend(self) -> None:
        self.addCleanup(PAGE_LEDGER.reset)
        srv = FakeSpaceInvasionServer(
            planets=_multi_colony_planets(),
            active_planet_id=12476,
            galaxy_layout="2d_map",
            fleet_form_dialect="standard",
        )
        srv.galaxy_spy_unconfirmed = True
        with E2ETestHarness(server=srv, config=StrategyConfig(spy_via_galaxy_bar=True)) as h:
            h.api.get_state(include_buildings=True)
            res = h.api.send_command(
                {"command": "spy", "target_coords": "02:380:04", "planet_id": 12476, "dry_run": False}
            )
            self.assertFalse(res["executed"])
            self.assertEqual(len(srv.launched_fleets), 0)
            assert h.bridge.ctx.db is not None
            notifs = h.bridge.ctx.db.get_notifications(limit=20)
            self.assertTrue(any(n.get("category") == "execution_fallback" for n in notifs))
