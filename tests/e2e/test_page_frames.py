"""E2E fake-browser tests for `page_frames` and new `navigate` alien subpages."""

from __future__ import annotations

import json

import requests

from backend.core.page_purpose import PAGE_LEDGER
from tests.e2e.harness import E2ETestHarness, FakeSpaceInvasionServer


def test_e2e_page_frames_lists_redacts_and_preserves_focus() -> None:
    secret_sid = "tok_secret_menu_7742"
    srv = FakeSpaceInvasionServer(sid=secret_sid, sid_mode="prefixed")
    with E2ETestHarness(server=srv) as h:
        views_before = len(srv.page_view_log)

        # 1. List all frames without loading any page; focus starts at default_content.
        listed = h.api.send_command({"command": "page_frames"})
        assert listed["ok"] is True
        assert listed["command"] == "page_frames"
        assert len(srv.page_view_log) == views_before
        assert "html" not in listed

        frames = listed["frames"]
        assert [f["name"] for f in frames] == ["F_Navi", "F_planets", "F_Hauptframe"]
        for frame_info in frames:
            assert "sid=REDACTED" in frame_info["url"]
            assert secret_sid not in frame_info["url"]
            assert frame_info["html_bytes"] == len(h.driver.frame_html(frame_info["name"]))
        assert h.driver._current_frame is None

        # 2. Fetch F_Navi HTML with focus starting inside F_Hauptframe; focus must stay F_Hauptframe.
        h.driver.switch_to.frame("F_Hauptframe")
        dumped = h.api.send_command({"command": "page_frames", "frame": "F_Navi", "include_html": True})
        assert len(srv.page_view_log) == views_before
        assert dumped["ok"] is True
        assert dumped["frame"] == "F_Navi"
        assert dumped["html_bytes"] == len(h.driver.frame_html("F_Navi"))
        assert "internalBuildings" in dumped["html"]
        assert "SI_TPL.menu" in dumped["html"]
        assert "REDACTED" in dumped["html"]
        assert secret_sid not in json.dumps(dumped)
        assert h.driver._current_frame == "F_Hauptframe"
        assert h.driver.page_source == h.driver.frame_html("F_Hauptframe")

        # 3. Fetch frame metadata without include_html.
        meta_only = h.api.send_command({"command": "page_frames", "frame": "F_Navi", "include_html": False})
        assert meta_only["frame"] == "F_Navi"
        assert "html" not in meta_only
        assert h.driver._current_frame == "F_Hauptframe"

        # 4. Unknown frame returns a clear HTTP 400 error and still leaves focus intact.
        bad_resp = requests.post(
            f"{h.base_url}/command",
            json={"command": "page_frames", "frame": "F_DoesNotExist", "include_html": True},
            timeout=5.0,
        )
        assert bad_resp.status_code == 400
        bad_body = bad_resp.json()
        assert bad_body["ok"] is False
        assert "F_DoesNotExist" in bad_body["error"]
        assert "F_Navi" in bad_body["error"]
        assert len(srv.page_view_log) == views_before
        assert h.driver._current_frame == "F_Hauptframe"


def test_e2e_navigate_accepts_alien_subpages_and_refuses_unknown() -> None:
    secret_sid = "tok_alien_nav_9911"
    srv = FakeSpaceInvasionServer(sid=secret_sid, sid_mode="prefixed")
    with E2ETestHarness(server=srv) as h:
        srv.page_view_log.clear()
        for action in ("internalAlienScan", "internalAlienShop", "internalAlienBossRanking"):
            res = h.api.send_command({"command": "navigate", "action": action, "include_html": True})
            assert res["ok"] is True
            assert res["action"] == action
            assert res["html_bytes"] > 0
            assert f"Screen: {action}" in res["html"]
            assert secret_sid not in json.dumps(res)

            frames_now = h.api.send_command({"command": "page_frames"})
            haupt = next(f for f in frames_now["frames"] if f["name"] == "F_Hauptframe")
            assert f"action={action}" in haupt["url"]
            assert "sid=REDACTED" in haupt["url"]
            assert secret_sid not in haupt["url"]

        # Plain page loads only: no forms submitted, no fleets launched.
        assert srv.action_log == []
        assert srv.launched_fleets == []
        assert [v["action"] for v in srv.page_view_log] == [
            "internalAlienScan",
            "internalAlienShop",
            "internalAlienBossRanking",
        ]

        views_before = len(srv.page_view_log)
        bad_resp = requests.post(
            f"{h.base_url}/command",
            json={"command": "navigate", "action": "internalAlienUnknown"},
            timeout=5.0,
        )
        assert bad_resp.status_code == 400
        assert bad_resp.json()["ok"] is False
        assert len(srv.page_view_log) == views_before


def test_e2e_navigate_accepts_new_menu_pages_via_menu_click() -> None:
    secret_sid = "tok_menu_nav_4488"
    menu_entries = (
        ("internalSpacePass", "Space-Pass"),
        ("internalSpacia", "Spacia Raid"),
        ("internalAchievements", "Achievements"),
    )
    srv = FakeSpaceInvasionServer(sid=secret_sid, sid_mode="prefixed", extra_menu_items=menu_entries)
    with E2ETestHarness(server=srv) as h:
        srv.page_view_log.clear()
        for action, _label in menu_entries:
            res = h.api.send_command({"command": "navigate", "action": action, "include_html": True})
            assert res["ok"] is True
            assert res["action"] == action
            assert res["html_bytes"] > 0
            assert f"Screen: {action}" in res["html"]
            assert secret_sid not in json.dumps(res)

            frames_now = h.api.send_command({"command": "page_frames"})
            haupt = next(f for f in frames_now["frames"] if f["name"] == "F_Hauptframe")
            assert f"action={action}" in haupt["url"]
            assert "sid=REDACTED" in haupt["url"]
            assert secret_sid not in haupt["url"]

        assert srv.action_log == []
        assert srv.launched_fleets == []
        assert [v["action"] for v in srv.page_view_log] == [
            "internalSpacePass",
            "internalSpacia",
            "internalAchievements",
        ]

    # Without the menu link in F_Navi, these actions must NOT use direct-URL fallback.
    srv_no_menu = FakeSpaceInvasionServer(sid=secret_sid, sid_mode="prefixed")
    with E2ETestHarness(server=srv_no_menu) as h_no_menu:
        views_before = len(srv_no_menu.page_view_log)
        no_link_resp = requests.post(
            f"{h_no_menu.base_url}/command",
            json={"command": "navigate", "action": "internalSpacePass"},
            timeout=5.0,
        )
        assert no_link_resp.status_code >= 400
        assert no_link_resp.json()["ok"] is False
        assert len(srv_no_menu.page_view_log) == views_before

        unknown_resp = requests.post(
            f"{h_no_menu.base_url}/command",
            json={"command": "navigate", "action": "internalUnknownMenu"},
            timeout=5.0,
        )
        assert unknown_resp.status_code == 400
        assert unknown_resp.json()["ok"] is False
        assert len(srv_no_menu.page_view_log) == views_before


def test_e2e_navigate_dynamic_navi_menu_denylist_and_allowed_by() -> None:
    secret_sid = "tok_dyn_navi_7733"
    denylisted_menu_entries: list[tuple[str, str]] = [
        ("internalMerchantShop", "Merchant Shop"),
        ("internalShop", "Safe Shopper"),
        ("internalUrplasmaPack", "Bonus"),
        ("internalPremiumPack", "Extra"),
        ("internalVipLounge", "Lounge"),
        ("internalBuyBundle", "Bundle"),
        ("internalPayCenter", "Center"),
        ("internalDeleteAccount", "Account"),
        ("internalLogout", "Leave"),
        ("internalResetRun", "Restart"),
        ("internalOffer01", "Go Shop"),
        ("internalOffer02", "Buy URPLASMA"),
        ("internalOffer03", "Premium Account"),
        ("internalOffer04", "VIP Club"),
        ("internalOffer05", "Buy Now"),
        ("internalOffer06", "Pay Here"),
        ("internalOffer07", "Delete Colony"),
        ("internalOffer08", "Logout"),
        ("internalOffer09", "Reset Stats"),
    ]
    menu_entries = [*denylisted_menu_entries, ("internalMerchant", "Merchant")]
    srv = FakeSpaceInvasionServer(sid=secret_sid, sid_mode="prefixed", extra_menu_items=menu_entries)
    with E2ETestHarness(server=srv) as h:
        srv.page_view_log.clear()

        # 1. Existing allowlist works and reports allowed_by="allowlist" (including internalAlienShop).
        for allow_action in ("internalBuildings", "internalAlienShop"):
            res_allow = h.api.send_command({"command": "navigate", "action": allow_action})
            assert res_allow["ok"] is True
            assert res_allow["action"] == allow_action
            assert res_allow["allowed_by"] == "allowlist"

        # 2. Menu-present dynamic action is accepted with allowed_by="menu" (and skips prefix collision).
        res_menu = h.api.send_command({"command": "navigate", "action": "internalMerchant", "include_html": True})
        assert res_menu["ok"] is True
        assert res_menu["action"] == "internalMerchant"
        assert res_menu["allowed_by"] == "menu"
        assert "Screen: internalMerchant" in res_menu["html"]
        assert secret_sid not in json.dumps(res_menu)
        frames_now = h.api.send_command({"command": "page_frames"})
        haupt = next(f for f in frames_now["frames"] if f["name"] == "F_Hauptframe")
        assert "action=internalMerchant" in haupt["url"]
        assert srv.action_log == []
        assert srv.launched_fleets == []

        # 3. Every denylisted action (by action name or link text) and absent action fail with 0 page loads.
        views_before = len(srv.page_view_log)
        for bad_action, _lbl in [*denylisted_menu_entries, ("internalAbsentMenu", "Absent")]:
            resp = requests.post(
                f"{h.base_url}/command",
                json={"command": "navigate", "action": bad_action},
                timeout=5.0,
            )
            assert resp.status_code == 400, f"Expected 400 for {bad_action!r}: {resp.text}"
            assert resp.json()["ok"] is False
        assert len(srv.page_view_log) == views_before

    # 4. When absent from F_Navi right now, internalMerchant is refused cleanly with 0 page loads.
    srv_plain = FakeSpaceInvasionServer(sid=secret_sid, sid_mode="prefixed")
    with E2ETestHarness(server=srv_plain) as h_plain:
        views_plain = len(srv_plain.page_view_log)
        resp_absent = requests.post(
            f"{h_plain.base_url}/command",
            json={"command": "navigate", "action": "internalMerchant"},
            timeout=5.0,
        )
        assert resp_absent.status_code == 400
        assert resp_absent.json()["ok"] is False
        assert len(srv_plain.page_view_log) == views_plain


def test_e2e_menu_refresh_reloads_navi_once_tracks_diff_ledger_and_antibot() -> None:
    secret_sid = "tok_menu_refresh_9922"
    srv = FakeSpaceInvasionServer(
        sid=secret_sid,
        sid_mode="prefixed",
        extra_menu_items=[("internalEventOld", "Old Event")],
    )
    with E2ETestHarness(server=srv) as h:
        # Before reload, internalMerchant is absent from cached F_Navi HTML.
        pre_absent = requests.post(
            f"{h.base_url}/command",
            json={"command": "navigate", "action": "internalMerchant"},
            timeout=5.0,
        )
        assert pre_absent.status_code == 400

        # Server activates Merchant and removes Old Event while browser still holds old F_Navi.
        srv.extra_menu_items = (("internalMerchant", "Merchant"),)
        views_before = list(srv.page_view_log)
        ledger_before = int(PAGE_LEDGER.snapshot()["by_purpose"].get("menu", 0))
        haupt_html_before = h.driver.frame_html("F_Hauptframe")
        planets_html_before = h.driver.frame_html("F_planets")
        h.driver.switch_to.frame("F_Hauptframe")

        refreshed = h.api.send_command({"command": "menu_refresh"})
        assert refreshed["ok"] is True
        assert refreshed["command"] == "menu_refresh"
        assert refreshed["html_bytes"] == len(h.driver.frame_html("F_Navi"))
        assert {"action": "internalMerchant", "text": "Merchant"} in refreshed["links"]
        assert {"action": "internalEventOld", "text": "Old Event"} not in refreshed["links"]
        assert refreshed["added"] == [{"action": "internalMerchant", "text": "Merchant"}]
        assert refreshed["removed"] == [{"action": "internalEventOld", "text": "Old Event"}]
        assert secret_sid not in json.dumps(refreshed)

        # Reload happened ONCE inside F_Navi only; F_Hauptframe, F_planets, and focus stayed intact.
        new_views = srv.page_view_log[len(views_before) :]
        assert len(new_views) == 1
        assert new_views[0]["frame"] == "F_Navi"
        assert new_views[0]["action"] == "internalMenu"
        assert h.driver.frame_html("F_Hauptframe") == haupt_html_before
        assert h.driver.frame_html("F_planets") == planets_html_before
        assert h.driver._current_frame == "F_Hauptframe"
        assert int(PAGE_LEDGER.snapshot()["by_purpose"].get("menu", 0)) == ledger_before + 1

        # navigate now finds internalMerchant in the refreshed Navi frame.
        nav_merchant = h.api.send_command({"command": "navigate", "action": "internalMerchant", "include_html": True})
        assert nav_merchant["ok"] is True
        assert nav_merchant["allowed_by"] == "menu"
        assert "Screen: internalMerchant" in nav_merchant["html"]

        # Turnstile / CAPTCHA returned on Navi reload triggers the anti-bot gate and pauses automation.
        srv.inject_antibot = "turnstile"
        srv.inject_antibot_on_action = "internalMenu"
        ab_resp = requests.post(f"{h.base_url}/command", json={"command": "menu_refresh"}, timeout=5.0)
        assert ab_resp.status_code == 503
        ab_body = ab_resp.json()
        assert ab_body["ok"] is False
        assert ab_body["captcha_detected"] is True
        assert ab_body["paused"] is True
        bot_status = requests.get(f"{h.base_url}/bot_status", timeout=5.0).json()
        assert bot_status["captcha_blocked"] is True
        assert bot_status["paused"] is True
        assert int(PAGE_LEDGER.snapshot()["by_purpose"].get("menu", 0)) == ledger_before + 2
        srv.inject_antibot = None
        srv.inject_antibot_on_action = None
        h.api.send_command({"command": "bot_control", "action": "resume"})
