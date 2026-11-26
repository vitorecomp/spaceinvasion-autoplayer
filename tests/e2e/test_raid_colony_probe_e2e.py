"""Fake-game E2E tests for ``raid-colony-probe``: `colonize(..., inspect=True)` Step 2 probe."""

from __future__ import annotations

from datetime import datetime
import json
import os
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

import requests

from backend.core.config import StrategyConfig
from tests.e2e.harness import E2ETestHarness, FakeClock, FakeSpaceInvasionServer

_BERLIN = ZoneInfo("Europe/Berlin")


def _probe_server(clock: FakeClock, *, extra_step2_html: str = "") -> FakeSpaceInvasionServer:
    planets = {
        101: {
            "planet_id": 101,
            "name": "#PP Planet",
            "coords": "02:380:12",
            "planet_type": "normal",
            "temperature": 18,
            "fields_max": 280,
            "resources": [100_000, 80_000, 60_000, 50_000],
            "storage": [500_000, 500_000, 500_000, 500_000],
            "energy": {"produced": 2000, "used": 800},
            "buildings": {"b1": 12, "b5": 15, "b8": 10, "b9": 5},
            "ships": {"s8": 1, "s1": 10, "s10": 5},
            "defense": {},
            "economy_rates": {"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
            "building_queue": [],
        },
        102: {
            "planet_id": 102,
            "name": "#TA Planet",
            "coords": "02:380:08",
            "planet_type": "normal",
            "temperature": 22,
            "fields_max": 260,
            "resources": [20_000, 20_000, 20_000, 20_000],
            "storage": [500_000, 500_000, 500_000, 500_000],
            "energy": {"produced": 1000, "used": 400},
            "buildings": {"b1": 8, "b8": 4},
            "ships": {"s1": 4},
            "defense": {},
            "economy_rates": {"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
            "building_queue": [],
        },
    }
    srv = FakeSpaceInvasionServer(
        clock=clock,
        sid="live_probe_secret_sid_8899",
        planets=planets,
        active_planet_id=101,
        tutorial=None,
        newbie_protection=False,
    )
    srv.colonize_step2_extra_html = extra_step2_html or (
        '<input type="hidden" name="sid" value="hidden_step2_secret_7766"/>'
        '<label><input type="radio" id="mission_4" name="mission" value="4"/> Colonize</label>'
        '<table><tr><td><input type="checkbox" id="rk_check" name="raid_colony" value="1"/></td>'
        "<td>[RK] Raid colony (0/2 used)</td></tr></table>"
        '<label>Mission mode <select id="colony_kind" name="colony_kind">'
        '<option value="normal" selected="selected">Normal colony</option>'
        '<option value="rk">[RK] Raid colony</option>'
        "</select></label>"
    )
    return srv


def _post_cmd(base_url: str, payload: dict[str, object]) -> tuple[int, dict[str, object]]:
    with requests.Session() as sess:
        sess.trust_env = False
        resp = sess.post(f"{base_url}/command", json=payload, timeout=15.0)
        return resp.status_code, dict(resp.json())


class RaidColonyProbeE2ETests(unittest.TestCase):
    def test_colonize_inspect_walks_step1_step2_no_launch_no_galaxy_and_redacts(self) -> None:
        clock = FakeClock(initial=datetime(2026, 11, 25, 16, 30, 0, tzinfo=_BERLIN).timestamp())
        srv = _probe_server(clock)
        cfg = StrategyConfig(allow_colonize=False, allow_galaxy_scan=True)
        env = {"SPACEINVASION_UNIVERSE": "RETRO"}
        with patch.dict(os.environ, env, clear=False), E2ETestHarness(server=srv, config=cfg) as h:
            h.api.get_state(include_buildings=False)
            views_before = len(srv.page_view_log)

            # 1. Plain dry_run=True without inspect=True stays zero-page-load and keeps kind="COLONIZE".
            code_plain, plain_res = _post_cmd(
                h.base_url,
                {"command": "colonize", "target_coords": "02:289:08", "dry_run": True},
            )
            self.assertEqual(code_plain, 200)
            self.assertTrue(plain_res["ok"])
            self.assertFalse(plain_res["executed"])
            self.assertEqual(plain_res["action"]["kind"], "COLONIZE")
            self.assertEqual(len(srv.page_view_log), views_before)
            self.assertEqual(len(srv.launched_fleets), 0)
            self.assertNotIn("form_controls", plain_res)

            # 2. inspect=True (even if caller passes dry_run=False!) walks Step 1 -> Step 2 without Launch.
            code_insp, insp_res = _post_cmd(
                h.base_url,
                {"command": "colonize", "target_coords": "02:289:08", "dry_run": False, "inspect": True},
            )
            self.assertEqual(code_insp, 200)
            self.assertTrue(insp_res["ok"])
            self.assertFalse(insp_res["executed"])
            self.assertTrue(insp_res["dry_run"])
            self.assertTrue(insp_res["validated"])
            self.assertEqual(insp_res["action"]["kind"], "COLONIZE_INSPECT")
            self.assertEqual(len(srv.launched_fleets), 0)

            delta_actions = [pv["action"] for pv in srv.page_view_log[views_before:]]
            self.assertNotIn("internalGalaxy", delta_actions)
            self.assertIn("internalFleet", delta_actions)
            self.assertIn("internalSendFleet", delta_actions)

            raw_dump = json.dumps(insp_res)
            self.assertNotIn("live_probe_secret_sid_8899", raw_dump)
            self.assertNotIn("hidden_step2_secret_7766", raw_dump)
            self.assertIn("sid=REDACTED", str(insp_res.get("html", "")))
            self.assertIn("[RK] Raid colony", str(insp_res.get("html", "")))

            controls = insp_res["form_controls"]
            self.assertIsInstance(controls, list)
            assert isinstance(controls, list)
            self.assertEqual(controls, insp_res["inspection"]["form_controls"])

            m4 = next(c for c in controls if c.get("id") == "mission_4")
            self.assertTrue(m4["checked"])
            self.assertEqual(m4["label"], "Colonize")

            rk_cb = next(c for c in controls if c.get("name") == "raid_colony")
            self.assertEqual(rk_cb["type"], "checkbox")
            self.assertEqual(rk_cb["label"], "[RK] Raid colony (0/2 used)")

            rk_sel = next(c for c in controls if c.get("name") == "colony_kind")
            self.assertEqual(rk_sel["label"], "Mission mode")
            self.assertEqual(
                [o["text"] for o in rk_sel["options"]],
                ["Normal colony", "[RK] Raid colony"],
            )

    def test_colonize_inspect_refused_while_gates_are_open(self) -> None:
        clock = FakeClock(initial=datetime(2026, 11, 25, 16, 35, 0, tzinfo=_BERLIN).timestamp())
        srv = _probe_server(clock)
        with patch.dict(os.environ, {"SPACEINVASION_UNIVERSE": "RETRO"}, clear=False), E2ETestHarness(server=srv) as h:
            assert h.bridge is not None
            h.api.get_state(include_buildings=False)
            views_before = len(srv.page_view_log)

            # CAPTCHA gate open -> refuse with zero browser page loads.
            h.bridge.ctx.bot_control["captcha_blocked"] = True
            h.bridge.ctx.bot_control["captcha_message"] = "Turnstile gate open"
            code_cap, body_cap = _post_cmd(
                h.base_url, {"command": "colonize", "target_coords": "02:289:08", "inspect": True}
            )
            self.assertEqual(code_cap, 503)
            self.assertFalse(body_cap["ok"])
            self.assertTrue(body_cap["captcha_detected"])
            self.assertEqual(len(srv.page_view_log), views_before)
            h.bridge.ctx.bot_control["captcha_blocked"] = False

            # Login gate open -> refuse with zero browser page loads.
            h.bridge.ctx.bot_control["login_blocked"] = True
            h.bridge.ctx.bot_control["login_message"] = "Manual sign-in required"
            code_auth, body_auth = _post_cmd(
                h.base_url, {"command": "colonize", "target_coords": "02:289:08", "inspect": True}
            )
            self.assertNotEqual(code_auth, 200)
            self.assertFalse(body_auth["ok"])
            self.assertEqual(len(srv.page_view_log), views_before)
            h.bridge.ctx.bot_control["login_blocked"] = False

            # Galaxy sweep gate open -> refuse with zero browser page loads.
            h.bridge.ctx.sweep_in_progress = True
            code_sw, body_sw = _post_cmd(
                h.base_url, {"command": "colonize", "target_coords": "02:289:08", "inspect": True}
            )
            self.assertNotEqual(code_sw, 200)
            self.assertFalse(body_sw["ok"])
            self.assertEqual(len(srv.page_view_log), views_before)
            h.bridge.ctx.sweep_in_progress = False

            # Bad inspect flag -> HTTP 400.
            code_bad, body_bad = _post_cmd(
                h.base_url, {"command": "colonize", "target_coords": "02:289:08", "inspect": "yes"}
            )
            self.assertEqual(code_bad, 400)
            self.assertFalse(body_bad["ok"])
            self.assertEqual(len(srv.launched_fleets), 0)

    def test_colonize_inspect_returns_controls_even_when_step2_shows_forbidden_or_unknown_radio(self) -> None:
        clock = FakeClock(initial=datetime(2026, 11, 25, 16, 40, 0, tzinfo=_BERLIN).timestamp())
        extra = (
            '<div class="notice">Colonization mission (forbidden)</div>'
            '<label><input type="checkbox" name="rk_special" value="rk"/> Special [RK] flag</label>'
        )
        srv = _probe_server(clock, extra_step2_html=extra)
        with patch.dict(os.environ, {"SPACEINVASION_UNIVERSE": "RETRO"}, clear=False), E2ETestHarness(server=srv) as h:
            code, res = _post_cmd(h.base_url, {"command": "colonize", "target_coords": "02:289:08", "inspect": True})
            self.assertEqual(code, 200)
            self.assertTrue(res["ok"])
            self.assertFalse(res["executed"])
            self.assertFalse(res["validated"])
            self.assertEqual(len(srv.launched_fleets), 0)
            self.assertIn("Special [RK] flag", str(res.get("html", "")))
            rk_ctrl = next(c for c in res["form_controls"] if c.get("name") == "rk_special")
            self.assertEqual(rk_ctrl["label"], "Special [RK] flag")

    def test_raid_colony_inspect_selects_colonize_rk_with_escort_and_cargo_no_launch(self) -> None:
        clock = FakeClock(initial=datetime(2026, 11, 25, 16, 45, 0, tzinfo=_BERLIN).timestamp())
        srv = _probe_server(clock)
        srv.planets[101]["ships"] = {"s8": 1, "s3": 25, "s1": 10, "s10": 5}
        srv.planets[101]["resources"] = [500_000, 400_000, 300_000, 200_000]
        srv.specialization = {"tiers": {"miner": 0, "fleeter": 2, "researcher": 0, "alien": 0}, "earned_milestones": 2}
        srv.colonize_step2_override_html = (
            "<html><body>"
            '<input type="hidden" id="roheisen" name="roheisen" value="500000"/>'
            '<input type="hidden" id="metall" name="metall" value="400000"/>'
            '<input type="hidden" id="kryptonit" name="kryptonit" value="300000"/>'
            '<input type="hidden" id="spice" name="spice" value="200000"/>'
            '<form id="fleet" name="fleet" action="indexInternal.es?action=internalSendFleetFinish{sq_amp}" method="POST">'
            '<input type="hidden" name="sid" value="hidden_step2_secret_7766"/>'
            "<table>"
            '<tr><td><input name="todo" onclick="javascript:goFleet(this.value)" type="radio" value="SAVE"/></td><td>Escape flight</td></tr>'
            '<tr><td><input name="todo" onclick="javascript:goFleet(this.value)" type="radio" value="COLONIZE"/></td><td>Colonization</td></tr>'
            '<tr><td><input name="todo" onclick="javascript:goFleet(this.value)" type="radio" value="COLONIZE-RK"/></td><td>Raid-Colony</td></tr>'
            "</table>"
            "<table>"
            '<tr><td>Pig iron</td><td><input class="input" id="fleet_roh" name="fleet_roh" type="text" value="0"/></td></tr>'
            '<tr><td>Metal</td><td><input class="input" id="fleet_met" name="fleet_met" type="text" value="0"/></td></tr>'
            '<tr><td>Kryptonite</td><td><input class="input" id="fleet_kry" name="fleet_kry" type="text" value="0"/></td></tr>'
            '<tr><td>Spice</td><td><input class="input" id="fleet_spi" name="fleet_spi" type="text" value="0"/></td></tr>'
            "</table>"
            '<input class="fleet-start-button ecoshadow" id="goButton" onclick="startFleet()" type="button" value="LAUNCH"/>'
            "</form></body></html>"
        )
        cfg = StrategyConfig(allow_colonize=False, allow_galaxy_scan=True)
        with (
            patch.dict(os.environ, {"SPACEINVASION_UNIVERSE": "RETRO"}, clear=False),
            E2ETestHarness(server=srv, config=cfg) as h,
        ):
            h.api.get_state(include_buildings=False)
            code_sp, res_sp = _post_cmd(h.base_url, {"command": "specialization_status", "refresh": True})
            self.assertEqual(code_sp, 200)
            self.assertTrue(res_sp["ok"])

            code_insp, insp_res = _post_cmd(
                h.base_url,
                {
                    "command": "colonize",
                    "target_coords": "02:289:08",
                    "raid_colony": True,
                    "ships": {"s3": 20},
                    "cargo": {"pig_iron": 25_000, "metal": 120_000, "kryptonite": 60_000, "spice": 15_000},
                    "inspect": True,
                },
            )
            self.assertEqual(code_insp, 200)
            self.assertTrue(insp_res["ok"])
            self.assertFalse(insp_res["executed"])
            self.assertTrue(insp_res["dry_run"])
            self.assertTrue(insp_res["validated"])
            self.assertEqual(insp_res["action"]["kind"], "COLONIZE_INSPECT")
            self.assertEqual(len(srv.launched_fleets), 0)

            inspection = insp_res["inspection"]
            self.assertEqual(inspection["mission_kind"], "COLONIZE-RK")
            self.assertEqual(inspection["mission_radio_val"], "COLONIZE-RK")
            self.assertEqual(inspection["mission_radio_name"], "todo")
            self.assertTrue(inspection["mission_radio_selected"])
            self.assertEqual(inspection["ships"], {"s8": 1, "s3": 20})
            self.assertEqual(
                inspection["cargo"],
                {"pig_iron": 25_000, "metal": 120_000, "kryptonite": 60_000, "spice": 15_000},
            )
            self.assertEqual(
                inspection["filled_cargo"],
                {"fleet_roh": "25000", "fleet_met": "120000", "fleet_kry": "60000", "fleet_spi": "15000"},
            )

            controls = insp_res["form_controls"]
            rk_radio = next(c for c in controls if c.get("name") == "todo" and c.get("value") == "COLONIZE-RK")
            col_radio = next(c for c in controls if c.get("name") == "todo" and c.get("value") == "COLONIZE")
            self.assertTrue(rk_radio["checked"])
            self.assertFalse(col_radio["checked"])

            by_name = {c.get("name"): c for c in controls if c.get("name")}
            self.assertEqual(by_name["fleet_roh"]["value"], "25000")
            self.assertEqual(by_name["fleet_met"]["value"], "120000")
            self.assertEqual(by_name["fleet_kry"]["value"], "60000")
            self.assertEqual(by_name["fleet_spi"]["value"], "15000")

            # Ordinary click (native click, NOT JS click) selected COLONIZE-RK.
            assert h.driver is not None
            self.assertIn("javascript:goFleet(this.value)", h.driver.native_click_log)
            self.assertNotIn("javascript:goFleet(this.value)", h.driver.js_click_log)

            # Secret SIDs stay redacted.
            raw_dump = json.dumps(insp_res)
            self.assertNotIn("live_probe_secret_sid_8899", raw_dump)
            self.assertNotIn("hidden_step2_secret_7766", raw_dump)

    def test_raid_colony_live_launch_dispatches_colonize_rk_and_plain_colonize_never_picks_rk(self) -> None:
        clock = FakeClock(initial=datetime(2026, 11, 25, 16, 50, 0, tzinfo=_BERLIN).timestamp())
        srv = _probe_server(clock)
        srv.planets[101]["ships"] = {"s8": 2, "s3": 30, "s1": 10}
        srv.planets[101]["resources"] = [500_000, 400_000, 300_000, 200_000]
        srv.specialization = {"tiers": {"miner": 0, "fleeter": 2, "researcher": 0, "alien": 0}, "earned_milestones": 2}
        # Deliberately put COLONIZE-RK BEFORE COLONIZE to verify plain colonize NEVER picks COLONIZE-RK!
        srv.colonize_step2_override_html = (
            "<html><body>"
            '<form id="fleet" name="fleet" action="indexInternal.es?action=internalSendFleetFinish{sq_amp}" method="POST">'
            "<table>"
            '<tr><td><input name="todo" onclick="javascript:goFleet(this.value)" type="radio" value="COLONIZE-RK"/></td><td>Raid-Colony</td></tr>'
            '<tr><td><input name="todo" onclick="javascript:goFleet(this.value)" type="radio" value="COLONIZE"/></td><td>Colonization</td></tr>'
            '<tr><td><input name="todo" onclick="javascript:goFleet(this.value)" type="radio" value="SAVE"/></td><td>Escape flight</td></tr>'
            "</table>"
            '<input id="fleet_roh" name="fleet_roh" type="text" value="0"/>'
            '<input id="fleet_met" name="fleet_met" type="text" value="0"/>'
            '<input id="fleet_kry" name="fleet_kry" type="text" value="0"/>'
            '<input id="fleet_spi" name="fleet_spi" type="text" value="0"/>'
            '<input class="fleet-start-button" id="goButton" onclick="startFleet()" type="button" value="LAUNCH"/>'
            "</form></body></html>"
        )
        cfg = StrategyConfig(allow_colonize=True)
        with (
            patch.dict(os.environ, {"SPACEINVASION_UNIVERSE": "RETRO"}, clear=False),
            E2ETestHarness(server=srv, config=cfg) as h,
        ):
            h.api.get_state(include_buildings=False)
            _post_cmd(h.base_url, {"command": "specialization_status", "refresh": True})

            # 1. Live Raid-Colony launch with escort ships + starter cargo.
            code_rk, res_rk = _post_cmd(
                h.base_url,
                {
                    "command": "colonize",
                    "target_coords": "02:289:08",
                    "raid_colony": True,
                    "ships": {"s3": 20},
                    "cargo": {"metal": 80_000, "kryptonite": 40_000, "spice": 10_000},
                },
            )
            self.assertEqual(code_rk, 200)
            self.assertTrue(res_rk["ok"])
            self.assertTrue(res_rk["executed"])
            self.assertEqual(len(srv.launched_fleets), 1)
            rk_flt = srv.launched_fleets[0]
            self.assertEqual(rk_flt["mission"], "COLONIZE-RK")
            self.assertEqual(rk_flt["target_coords"], "02:289:08")
            self.assertEqual(rk_flt["ships"], {"s8": 1, "s3": 20})
            self.assertEqual(
                rk_flt["cargo"],
                {"pig_iron": 0, "metal": 80_000, "kryptonite": 40_000, "spice": 10_000},
            )

            # 2. Live plain colonize MUST select COLONIZE even though COLONIZE-RK appeared first in DOM!
            code_pl, res_pl = _post_cmd(
                h.base_url,
                {"command": "colonize", "target_coords": "02:289:09", "raid_colony": False},
            )
            self.assertEqual(code_pl, 200)
            self.assertTrue(res_pl["ok"])
            self.assertTrue(res_pl["executed"])
            self.assertEqual(len(srv.launched_fleets), 2)
            self.assertEqual(srv.launched_fleets[1]["mission"], "COLONIZE")
            self.assertEqual(srv.launched_fleets[1]["ships"], {"s8": 1})

    def test_raid_colony_allowance_guard_refuses_unknown_and_exhausted_without_launching(self) -> None:
        clock = FakeClock(initial=datetime(2026, 11, 25, 16, 55, 0, tzinfo=_BERLIN).timestamp())
        srv = _probe_server(clock)
        srv.planets[101]["ships"] = {"s8": 1, "s3": 20}
        srv.specialization = {"tiers": {"miner": 0, "fleeter": 1, "researcher": 0, "alien": 0}, "earned_milestones": 1}
        cfg = StrategyConfig(allow_colonize=True)
        with (
            patch.dict(os.environ, {"SPACEINVASION_UNIVERSE": "RETRO"}, clear=False),
            E2ETestHarness(server=srv, config=cfg) as h,
        ):
            h.api.get_state(include_buildings=False)
            views_before = len(srv.page_view_log)

            # 1. Before internalSpecs is read -> allowance unknown -> refused with zero browser calls!
            code_unk, res_unk = _post_cmd(
                h.base_url,
                {"command": "colonize", "target_coords": "02:289:08", "raid_colony": True},
            )
            self.assertEqual(code_unk, 200)
            self.assertTrue(res_unk["ok"])
            self.assertFalse(res_unk["executed"])
            self.assertFalse(res_unk["validated"])
            self.assertIn("unknown", str(res_unk["message"]).lower())
            self.assertEqual(len(srv.page_view_log), views_before)
            self.assertEqual(len(srv.launched_fleets), 0)

            # 2. Fleeter T0 (allowance = 0) -> refused (0/0) with zero browser fleet calls!
            srv.specialization = {
                "tiers": {"miner": 0, "fleeter": 0, "researcher": 0, "alien": 0},
                "earned_milestones": 0,
            }
            _post_cmd(h.base_url, {"command": "specialization_status", "refresh": True})
            views_after_t0 = len(srv.page_view_log)
            code_t0, res_t0 = _post_cmd(
                h.base_url,
                {"command": "colonize", "target_coords": "02:289:08", "raid_colony": True},
            )
            self.assertEqual(code_t0, 200)
            self.assertTrue(res_t0["ok"])
            self.assertFalse(res_t0["executed"])
            self.assertFalse(res_t0["validated"])
            self.assertIn("0/0", str(res_t0["message"]))
            self.assertEqual(len(srv.page_view_log), views_after_t0)
            self.assertEqual(len(srv.launched_fleets), 0)

            # 3. Read internalSpecs (Fleeter T1 => allowance = 1) while already owning 1 raid planet -> refused (1/1)!
            srv.specialization = {
                "tiers": {"miner": 0, "fleeter": 1, "researcher": 0, "alien": 0},
                "earned_milestones": 1,
            }
            srv.planets[103] = {
                "planet_id": 103,
                "name": "[RK] Existing",
                "coords": "02:289:05",
                "planet_type": "raid",
                "temperature": 15,
                "fields_max": 20,
                "resources": [0, 0, 0, 0],
                "storage": [500_000, 500_000, 500_000, 500_000],
                "energy": {"produced": 0, "used": 0},
                "buildings": {},
                "ships": {},
                "defense": {},
                "economy_rates": {"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
                "building_queue": [],
            }
            code_sp1, _ = _post_cmd(h.base_url, {"command": "specialization_status", "refresh": True})
            self.assertEqual(code_sp1, 200)
            code_pl1, _ = _post_cmd(h.base_url, {"command": "plan", "refresh": True})
            self.assertEqual(code_pl1, 200)
            views_after_read = len(srv.page_view_log)

            code_used, res_used = _post_cmd(
                h.base_url,
                {"command": "colonize", "target_coords": "02:289:08", "raid_colony": True},
            )
            self.assertEqual(code_used, 200)
            self.assertTrue(res_used["ok"])
            self.assertFalse(res_used["executed"])
            self.assertFalse(res_used["validated"])
            self.assertIn("1/1", str(res_used["message"]))
            self.assertEqual(len(srv.page_view_log), views_after_read)
            self.assertEqual(len(srv.launched_fleets), 0)
