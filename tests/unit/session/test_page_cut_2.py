"""Unit tests for `page-cut-2`: direct internalFleet header switching and native 2D Galaxy SPY."""

from __future__ import annotations

import unittest

from selenium.webdriver.common.by import By

from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.session.client import GameBrowserClient
from backend.session.executor import ActionExecutor
from backend.session.limiter import PageViewLimiter
from tests.e2e.harness import FakeDriver, FakeSpaceInvasionServer


def _two_colony_state(active_pid: int = 12476) -> GameState:
    p1 = PlanetState(
        planet_id=12476,
        name="Home",
        coords="02:380:12",
        planet_type="normal",
        temperature=31,
        fields_used=20,
        fields_max=230,
        resources=Resources(50_000, 50_000, 50_000, 50_000),
        storage=Resources(500_000, 500_000, 500_000, 500_000),
        energy=EnergyBalance(400, 120),
        buildings={"b1": 4, "b10": 3},
        ships={"s1": 8, "s4": 10, "s10": 5, "s11": 4},
    )
    p2 = PlanetState(
        planet_id=12477,
        name="Colony",
        coords="02:381:07",
        planet_type="normal",
        temperature=24,
        fields_used=15,
        fields_max=200,
        resources=Resources(50_000, 50_000, 50_000, 50_000),
        storage=Resources(500_000, 500_000, 500_000, 500_000),
        energy=EnergyBalance(300, 100),
        buildings={"b1": 3, "b10": 3},
        ships={"s1": 8, "s4": 10, "s10": 5, "s11": 4},
    )
    return GameState(31, 103603, "ventkx86", 0.0, (p1, p2), active_planet_id=active_pid)


def _server_planets() -> dict[int, dict[str, object]]:
    return {
        12476: {
            "planet_id": 12476,
            "name": "Home",
            "coords": "02:380:12",
            "planet_type": "normal",
            "temperature": 31,
            "fields_max": 230,
            "resources": [50_000, 50_000, 50_000, 50_000],
            "storage": [500_000, 500_000, 500_000, 500_000],
            "energy": {"produced": 400, "used": 120},
            "buildings": {"b1": 4, "b10": 3},
            "ships": {"s1": 8, "s4": 10, "s10": 5, "s11": 4},
            "defense": {},
            "economy_rates": {"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100, "resource5": 100},
            "building_queue": [],
        },
        12477: {
            "planet_id": 12477,
            "name": "Colony",
            "coords": "02:381:07",
            "planet_type": "normal",
            "temperature": 24,
            "fields_max": 200,
            "resources": [50_000, 50_000, 50_000, 50_000],
            "storage": [500_000, 500_000, 500_000, 500_000],
            "energy": {"produced": 300, "used": 100},
            "buildings": {"b1": 3, "b10": 3},
            "ships": {"s1": 8, "s4": 10, "s10": 5, "s11": 4},
            "defense": {},
            "economy_rates": {"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100, "resource5": 100},
            "building_queue": [],
        },
    }


def _make_client_and_exec(
    *, srv: FakeSpaceInvasionServer, spy_via_galaxy_bar: bool = False
) -> tuple[FakeDriver, GameBrowserClient, ActionExecutor]:
    drv = FakeDriver(srv)
    lim = PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=120, reserved_interactive_views=12)
    client = GameBrowserClient(drv, page_limiter=lim, min_nav_delay=(0.0, 0.0), timeout=1.0)
    ex = ActionExecutor(
        dry_run=False,
        action_delay_range=(0.0, 0.0),
        allow_raids=True,
        allow_transport=True,
        spy_via_galaxy_bar=spy_via_galaxy_bar,
    )
    return drv, client, ex


class TestPageCut2Behavior(unittest.TestCase):
    def test_cross_colony_fleet_switch_uses_planet_chooser_and_reuses_fleet_frame(self) -> None:
        srv = FakeSpaceInvasionServer(planets=_server_planets(), active_planet_id=12476, fleet_form_dialect="standard")
        drv, client, ex = _make_client_and_exec(srv=srv)
        st = _two_colony_state(active_pid=12476)

        act_b = PlannedAction(
            priority="P2",
            kind="ATTACK",
            planet_id=12477,
            planet_coords="02:381:07",
            target_name="02:380:04 (SleepyOne)",
            reason="Inactive raid",
            executable_now=True,
        )
        views_before = len(srv.page_view_log)
        res_b = ex.execute_action(client, st, act_b, active_planet_confirmed=True)
        self.assertTrue(res_b.executed, res_b.message)
        self.assertEqual(srv.launched_fleets[-1]["origin_planet_id"], 12477)
        delta_b = [v for v in srv.page_view_log[views_before:] if v["frame"] == "F_Hauptframe"]
        self.assertEqual([v["action"] for v in delta_b], ["internalFleet", "internalSendFleet", "internalSendFleet"])
        self.assertTrue(any("newPlanet=12477" in v["url"] for v in delta_b if v["action"] == "internalFleet"))
        self.assertEqual(drv.js_click_log, [])
        bld_views = [v for v in srv.page_view_log[views_before:] if v["action"] == "internalBuildings"]
        self.assertEqual(bld_views, [])
        self.assertEqual(ex.drain_fallback_notices(), [])

        # Second cross-colony flight back to 12476: F_Hauptframe is already sitting on internalFleet!
        # Reuses F_Hauptframe directly via #planet-chooser (no internalBuildings, no extra internalFleet menu click).
        act_a = PlannedAction(
            priority="P2",
            kind="ATTACK",
            planet_id=12476,
            planet_coords="02:380:12",
            target_name="02:380:04 (SleepyOne)",
            reason="Inactive raid",
            executable_now=True,
        )
        views_mid = len(srv.page_view_log)
        res_a = ex.execute_action(client, res_b.updated_state or st, act_a, active_planet_confirmed=True)
        self.assertTrue(res_a.executed, res_a.message)
        self.assertEqual(srv.launched_fleets[-1]["origin_planet_id"], 12476)
        self.assertTrue(any("planet-chooser" in h or "chat_background" in h for h in drv.native_hover_log))
        self.assertTrue(any("newPlanet=12476" in c for c in drv.native_click_log))
        self.assertEqual(drv.js_click_log, [])
        delta_actions = [v["action"] for v in srv.page_view_log[views_mid:] if v["frame"] == "F_Hauptframe"]
        self.assertEqual(delta_actions, ["internalFleet", "internalSendFleet", "internalSendFleet"])

    def test_missing_fleet_header_switcher_falls_back_once_with_notice(self) -> None:
        srv = FakeSpaceInvasionServer(
            planets=_server_planets(), active_planet_id=12476, fleet_form_dialect="named_fleet"
        )
        orig_render = srv._render_frame_inner

        def _with_buildings_switcher(fid: str, url: str, form_data=None):
            if fid == "F_Hauptframe" and "internalBuildings" in url:
                srv.include_planet_switcher = True
                try:
                    return orig_render(fid, url, form_data=form_data)
                finally:
                    srv.include_planet_switcher = False
            return orig_render(fid, url, form_data=form_data)

        srv.include_planet_switcher = False
        srv._render_frame_inner = _with_buildings_switcher
        _, client, ex = _make_client_and_exec(srv=srv)
        st = _two_colony_state(active_pid=12476)
        act_b = PlannedAction(
            priority="P2",
            kind="ATTACK",
            planet_id=12477,
            planet_coords="02:381:07",
            target_name="02:380:04 (SleepyOne)",
            reason="Inactive raid",
            executable_now=True,
        )
        res = ex.execute_action(client, st, act_b, active_planet_confirmed=True)
        self.assertTrue(res.executed, res.message)
        self.assertEqual(srv.launched_fleets[-1]["origin_planet_id"], 12477)
        notices = ex.drain_fallback_notices()
        self.assertEqual(len(notices), 1)
        self.assertIn("internalBuildings", notices[0])

    def test_2d_galaxy_quick_spy_native_controls_asteroid_and_state_deduction(self) -> None:
        srv = FakeSpaceInvasionServer(
            planets=_server_planets(), active_planet_id=12476, galaxy_layout="2d_map", fleet_form_dialect="standard"
        )
        drv, client, ex = _make_client_and_exec(srv=srv, spy_via_galaxy_bar=True)
        st = _two_colony_state(active_pid=12476)

        # Same-colony Asteroid SPY with custom probe count=3 -> no F_planets reload, local s10 deducted
        act = PlannedAction(
            priority="P1",
            kind="SPY",
            planet_id=12476,
            planet_coords="02:380:12",
            target_id=10,
            target_level=3,
            target_name="02:380:04 [A] (SleepyOne)",
            reason="Asteroid quick spy",
            executable_now=True,
        )
        views_before = len(srv.page_view_log)
        res = ex.execute_action(client, st, act, active_planet_confirmed=True)
        self.assertTrue(res.executed, res.message)
        self.assertIn("via 2D Galaxy", res.message)
        self.assertEqual(drv.js_click_log, [])
        self.assertTrue(any("clickPlanet" in c for c in drv.native_click_log))
        self.assertTrue(any("startFlight('spy'" in c for c in drv.native_click_log))
        self.assertTrue(any("flight-spy" in h for h in drv.native_hover_log))
        self.assertTrue(srv.launched_fleets[-1].get("is_asteroid"))
        self.assertEqual(srv.launched_fleets[-1]["ships"], {"s10": 3})
        # Verify no F_planets reload & <= 2 views total (1 open_galaxy + 1 quick-spy click)
        delta_views = srv.page_view_log[views_before:]
        self.assertEqual([v for v in delta_views if v["frame"] == "F_planets"], [])
        self.assertLessEqual(len(delta_views), 2)
        self.assertEqual([v["action"] for v in delta_views if v["action"] == "internalFleet"], [])
        assert res.updated_state is not None
        p_after = next(p for p in res.updated_state.planets if p.planet_id == 12476)
        self.assertEqual(p_after.ships.get("s10"), 2)

        # Already sitting on 2D Galaxy (2, 380) of colony 12476: second SPY in same system costs only 1 AJAX click!
        act_2 = PlannedAction(
            priority="P1",
            kind="SPY",
            planet_id=12476,
            planet_coords="02:380:12",
            target_id=10,
            target_level=1,
            target_name="02:380:09 (Spacia Outpost)",
            reason="Spacia quick spy",
            executable_now=True,
        )
        views_mid = len(srv.page_view_log)
        res2 = ex.execute_action(client, res.updated_state, act_2, active_planet_confirmed=True)
        self.assertTrue(res2.executed, res2.message)
        self.assertEqual(len(srv.page_view_log[views_mid:]), 1)

    def test_2d_galaxy_unconfirmed_click_never_resends_via_fleet(self) -> None:
        srv = FakeSpaceInvasionServer(
            planets=_server_planets(), active_planet_id=12476, galaxy_layout="2d_map", fleet_form_dialect="standard"
        )
        srv.galaxy_spy_unconfirmed = True
        _, client, ex = _make_client_and_exec(srv=srv, spy_via_galaxy_bar=True)
        st = _two_colony_state(active_pid=12476)
        act = PlannedAction(
            priority="P1",
            kind="SPY",
            planet_id=12476,
            planet_coords="02:380:12",
            target_id=10,
            target_level=1,
            target_name="02:380:04 (SleepyOne)",
            reason="Spy timeout test",
            executable_now=True,
        )
        res = ex.execute_action(client, st, act, active_planet_confirmed=True)
        self.assertFalse(res.executed)
        self.assertEqual(len(srv.launched_fleets), 0)
        self.assertEqual([v for v in srv.page_view_log if v["action"] == "internalFleet"], [])
        self.assertEqual(len(ex.drain_fallback_notices()), 1)

    def test_2d_galaxy_preclick_failure_falls_back_once_to_fleet_with_notice(self) -> None:
        srv = FakeSpaceInvasionServer(
            planets=_server_planets(), active_planet_id=12476, galaxy_layout="2d_map", fleet_form_dialect="standard"
        )
        drv, client, ex = _make_client_and_exec(srv=srv, spy_via_galaxy_bar=True)
        st = _two_colony_state(active_pid=12476)
        # Force click on span.fa-search to fail on pre-click lookup by making dot click return missing #fa-pla
        orig_find = drv.find_elements

        def _hide_spy_bar(by: str, val: str):
            els = orig_find(by, val)
            if "#flight-spy" in val and by == By.CSS_SELECTOR:
                return []
            return els

        drv.find_elements = _hide_spy_bar  # type: ignore[method-assign]
        act = PlannedAction(
            priority="P1",
            kind="SPY",
            planet_id=12476,
            planet_coords="02:380:12",
            target_id=10,
            target_level=2,
            target_name="02:380:04 (SleepyOne)",
            reason="Preclick fallback spy",
            executable_now=True,
        )
        res = ex.execute_action(client, st, act, active_planet_confirmed=True)
        self.assertTrue(res.executed, res.message)
        self.assertEqual(srv.launched_fleets[-1]["mission"], "6")
        self.assertEqual(srv.launched_fleets[-1]["ships"], {"s10": 2})
        notices = ex.drain_fallback_notices()
        self.assertEqual(len(notices), 1)
        self.assertIn("internalFleet", notices[0])

    def test_default_spy_routes_via_internal_fleet_with_zero_galaxy_views_and_planet_chooser(self) -> None:
        srv = FakeSpaceInvasionServer(
            planets=_server_planets(), active_planet_id=12476, galaxy_layout="2d_map", fleet_form_dialect="standard"
        )
        drv, client, ex = _make_client_and_exec(srv=srv, spy_via_galaxy_bar=False)
        st = _two_colony_state(active_pid=12476)
        act = PlannedAction(
            priority="P1",
            kind="SPY",
            planet_id=12477,
            planet_coords="02:381:07",
            target_id=10,
            target_level=2,
            target_name="02:380:04 (SleepyOne)",
            reason="Default SPY without internalGalaxy",
            executable_now=True,
        )
        views_before = len(srv.page_view_log)
        res = ex.execute_action(client, st, act, active_planet_confirmed=True)
        self.assertTrue(res.executed, res.message)
        self.assertEqual(srv.launched_fleets[-1]["origin_planet_id"], 12477)
        self.assertEqual(srv.launched_fleets[-1]["mission"], "6")
        self.assertEqual(srv.launched_fleets[-1]["ships"], {"s10": 2})
        delta = srv.page_view_log[views_before:]
        self.assertEqual([v for v in delta if v["action"] == "internalGalaxy"], [])
        self.assertEqual([v for v in delta if v["action"] == "internalBuildings"], [])
        fleet_opens = [v for v in delta if v["action"] == "internalFleet"]
        self.assertEqual(len(fleet_opens), 1)
        self.assertIn("newPlanet=12477", fleet_opens[0]["url"])
        self.assertEqual(drv.js_click_log, [])
