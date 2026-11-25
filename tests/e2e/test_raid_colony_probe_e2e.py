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
