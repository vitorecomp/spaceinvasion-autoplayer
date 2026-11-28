"""Runtime integration tests for Part 2 Alien Wave automation (periodic scan, exposure, error blocks, Commander)."""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import replace
import json

from bs4 import BeautifulSoup
import pytest
import requests

from backend.core.alien_status import alien_status_from_scan_result
from backend.core.config import StrategyConfig
from backend.core.page_purpose import PAGE_LEDGER
from backend.runtime.bridge._views_health import build_bot_control_busy_fallback
from backend.runtime.commander import parse_bot_control_snapshot, run_commander_tick
from backend.runtime.commander_client import GameApiClient
from tests.e2e.harness import E2ETestHarness, FakeSpaceInvasionServer
from tests.goldens.api_scenario import FrozenClock, build_config, build_server


def _boot_rule_harness(
    stack: ExitStack,
    *,
    extra_menu_items: list[tuple[str, str]] | None = None,
    config: StrategyConfig | None = None,
    server: FakeSpaceInvasionServer | None = None,
    clock: FrozenClock | None = None,
) -> tuple[E2ETestHarness, FakeSpaceInvasionServer, requests.Session, FrozenClock]:
    clk = clock or FrozenClock(1_700_000_000.0)
    srv = server or build_server(clk)
    if extra_menu_items is not None:
        srv.extra_menu_items = tuple(extra_menu_items)
    srv.alien_fleet_assembled = True
    http = requests.Session()
    http.trust_env = False
    stack.callback(http.close)
    cfg = config or replace(build_config(), action_batch_interval_seconds=0.0)
    harness = E2ETestHarness(server=srv, clock=clk, config=cfg, min_nav_delay=(0.0, 0.0))
    h = stack.enter_context(harness)
    return h, srv, http, clk


@pytest.mark.usefixtures("pg_dsn")
def test_periodic_alien_scan_navi_guard_6h_throttle_and_surface_exposure() -> None:
    with ExitStack() as stack:
        h, server, http, clock = _boot_rule_harness(stack, extra_menu_items=[])
        alien_before = float(PAGE_LEDGER.snapshot()["by_purpose"].get("alien", 0.0))

        # 1) F_Navi lacks internalAlien -> periodic refresh skips alien_scan with ZERO alien page views.
        r_no_navi = http.post(f"{h.base_url}/command", json={"command": "plan", "refresh": True}, timeout=15.0)
        assert r_no_navi.status_code == 200
        assert float(PAGE_LEDGER.snapshot()["by_purpose"].get("alien", 0.0)) == alien_before

        http.get(f"{h.base_url}/dashboard", timeout=10.0)
        h.bridge.wait_for_snapshot_rebuild()
        dash0 = http.get(f"{h.base_url}/dashboard", timeout=10.0).json()
        bs0 = http.get(f"{h.base_url}/bot_status", timeout=10.0).json()
        assert dash0["alien_status"]["navi_has_alien"] is False
        assert dash0["alien_status"]["wave_active"] is False
        assert bs0["alien_status"]["navi_has_alien"] is False
        assert build_bot_control_busy_fallback(h.bridge.ctx)["alien_status"]["navi_has_alien"] is False

        # 2) Add internalAlien to F_Navi -> next normal snapshot runs ONE alien_scan under purpose="alien".
        server.extra_menu_items = [("internalAlien", "Alien")]
        navi_frame = h.driver._frames["F_Navi"]
        navi_frame.html = navi_frame.html.replace(
            "</body>",
            '<a href="indexInternal.es?action=internalAlien&sid=S1">Alien</a></body>',
        )
        navi_frame.soup = BeautifulSoup(navi_frame.html, "html.parser")
        h.bridge.ctx.last_snapshot_at = 0.0
        r_with_navi = http.post(f"{h.base_url}/command", json={"command": "plan", "refresh": True}, timeout=15.0)
        assert r_with_navi.status_code == 200
        alien_after_first = float(PAGE_LEDGER.snapshot()["by_purpose"].get("alien", 0.0))
        assert alien_after_first == alien_before + 2.0

        http.get(f"{h.base_url}/dashboard", timeout=10.0)
        h.bridge.wait_for_snapshot_rebuild()
        dash1 = http.get(f"{h.base_url}/dashboard", timeout=10.0).json()
        bs1 = http.get(f"{h.base_url}/bot_status", timeout=10.0).json()
        busy1 = build_bot_control_busy_fallback(h.bridge.ctx)
        for surface in (dash1["alien_status"], bs1["alien_status"], busy1["alien_status"]):
            assert isinstance(surface, dict)
            assert surface["navi_has_alien"] is True
            assert surface["wave_active"] is True
            assert surface["fleet_assembled"] is True
            assert surface["strength_start"] == 4800
            assert surface["strength_current"] == 4800
            assert len(surface["holes"]) == 2
        first_scan_ts = float(dash1["alien_status"]["last_scan_ts"])
        assert first_scan_ts > 0.0

        # 3) Less than 6h later -> normal snapshot throttles and skips extra alien_scan.
        clock.advance(3_600.0)
        h.bridge.ctx.last_snapshot_at = 0.0
        assert (
            http.post(f"{h.base_url}/command", json={"command": "plan", "refresh": True}, timeout=15.0).status_code
            == 200
        )
        assert float(PAGE_LEDGER.snapshot()["by_purpose"].get("alien", 0.0)) == alien_after_first

        # 4) >= 6h later -> normal snapshot triggers fresh alien_scan.
        clock.advance(21_605.0)
        h.bridge.ctx.last_snapshot_at = 0.0
        assert (
            http.post(f"{h.base_url}/command", json={"command": "plan", "refresh": True}, timeout=15.0).status_code
            == 200
        )
        assert float(PAGE_LEDGER.snapshot()["by_purpose"].get("alien", 0.0)) == alien_after_first + 2.0
        h.bridge.publish_snapshot()
        dash2 = http.get(f"{h.base_url}/dashboard", timeout=10.0).json()
        assert float(dash2["alien_status"]["last_scan_ts"]) > first_scan_ts


@pytest.mark.usefixtures("pg_dsn")
def test_alien_flight_error_blocks_hole_6h_and_dedupes_notification_and_commander_launches_live() -> None:
    clock = FrozenClock(1_700_000_000.0)
    server = build_server(clock)
    server.alien_holes[(3, 125)] = {
        "id": 9002,
        "g": 3,
        "s": 125,
        "l": 0,
        "att": False,
        "al": 2,
        "t": {"p": 400, "s": {}},
        "r": {"s": 2_500_000, "e": 20, "o": {}},
    }
    orig_alien_html = server._render_alien_html

    def _patched_alien_html(action: str, sq_amp: str, *, qs: dict[str, list[str]], form_data: object) -> str:
        html = orig_alien_html(action, sq_amp, qs=qs, form_data=form_data)
        if action == "internalAlienScan":
            html = html.replace(
                '<div class="bh-container-normal"><div class="header">Attack:</div> 25.000</div>',
                '<div class="bh-container-normal"><div class="header">Attack:</div> 400</div>',
            )
        return html

    server._render_alien_html = _patched_alien_html  # type: ignore[method-assign]
    for ap in server.planets.values():
        ap["resources"] = [0, 0, 0, 0]
        ap["buildings"]["b8"] = 0

    cfg = replace(
        build_config(),
        allow_alien_attacks=True,
        allow_raids=False,
        allow_galaxy_scan=False,
        action_batch_interval_seconds=0.0,
    )
    with ExitStack() as stack:
        h, srv, http, _ = _boot_rule_harness(
            stack,
            extra_menu_items=[("internalAlien", "Alien")],
            config=cfg,
            server=server,
            clock=clock,
        )
        assert (
            http.post(f"{h.base_url}/command", json={"command": "plan", "refresh": True}, timeout=15.0).status_code
            == 200
        )

        # 1) Two live lastAlienFlightError failures block 2:380 for 6h and raise ONE deduped alert.
        srv.alien_flight_error = "Not enough fuel for flight"
        for _ in range(2):
            r_err = http.post(
                f"{h.base_url}/command",
                json={"command": "alien_attack", "galaxy": 2, "system": 380, "dry_run": False},
                timeout=15.0,
            )
            assert r_err.status_code == 200
            err_body = r_err.json()
            assert err_body["executed"] is False
            assert "Not enough fuel for flight" in err_body["message"]

        http.get(f"{h.base_url}/dashboard", timeout=10.0)
        h.bridge.wait_for_snapshot_rebuild()
        dash_err = http.get(f"{h.base_url}/dashboard", timeout=10.0).json()
        block_until = float(dash_err["alien_status"]["hole_blocks"]["2:380"])
        assert abs(block_until - (clock.time() + 21_600.0)) < 10.0

        r_notifs = http.post(
            f"{h.base_url}/command", json={"command": "notifications_list", "status": "unread"}, timeout=10.0
        )
        assert r_notifs.status_code == 200
        alien_notifs = [n for n in r_notifs.json()["items"] if n.get("dedupe_key") == "alien_attack_error:2:380"]
        assert len(alien_notifs) == 1
        assert int(alien_notifs[0]["occurrence_count"]) == 2
        assert alien_notifs[0]["category"] == "alien_attack"
        assert "02:380" in json.dumps(alien_notifs[0])

        # 2) Clear flight error and let Commander run live: probes nearest l1 (3, 125), then launches (3, 125).
        srv.alien_flight_error = None
        h.bridge.ctx.fleet_slot_cooldown_until.clear()
        with GameApiClient(base_url=h.base_url, timeout=15.0) as api:
            bot_ctrl = parse_bot_control_snapshot(api.get_bot_control(), cfg, run_loop=True, effective_live=True)
            assert bot_ctrl.alien_status is not None
            _, act_probe0, res_probe0, _, outcomes_probe0 = run_commander_tick(
                api, live=True, max_actions=1, config=cfg, alien_status=bot_ctrl.alien_status
            )
            assert act_probe0 is not None and act_probe0.kind == "ALIEN_PROBE" and act_probe0.target_name == "g=3,s=125"
            assert res_probe0 is not None and res_probe0["validated"] is True and res_probe0["executed"] is False
            assert len(outcomes_probe0) == 1
            bc_after_p0 = parse_bot_control_snapshot(api.get_bot_control(), cfg, run_loop=True, effective_live=True)
            assert bc_after_p0.alien_status is not None
            assert bc_after_p0.alien_status["class_verdicts"]["1"]["verdict"] == "ok"
            _, actual, actual_res, _, outcomes = run_commander_tick(
                api, live=True, max_actions=1, config=cfg, alien_status=bc_after_p0.alien_status
            )
        assert actual is not None
        assert actual.kind == "ALIEN_ATTACK"
        assert actual.target_name == "g=3,s=125"
        assert actual_res is not None and actual_res["executed"] is True
        assert any(o.get("executed") is True for o in outcomes)
        assert any(
            f.get("mission") == "alien_attack" and f.get("target_coords") == "03:125:00" for f in srv.launched_fleets
        )

        h.bridge.publish_snapshot()
        dash_post = http.get(f"{h.base_url}/dashboard", timeout=10.0).json()
        assert int(dash_post["alien_status"]["attacks_used"]) == 1
        hole_3_125 = [
            row for row in dash_post["alien_status"]["holes"] if row.get("galaxy") == 3 and row.get("system") == 125
        ][0]
        assert hole_3_125["attacked"] is True


@pytest.mark.usefixtures("pg_dsn")
def test_alien_attack_zone_issue_blocks_entire_scanner_class_with_single_notification() -> None:
    clock = FrozenClock(1_700_000_000.0)
    server = build_server(clock)
    server.alien_holes[(3, 125)] = {
        "id": 9002,
        "g": 3,
        "s": 125,
        "l": 1,
        "att": False,
        "al": 2,
        "t": {"p": 400, "s": {}},
        "r": {"s": 2_500_000, "e": 20, "o": {}},
    }
    server.alien_holes[(3, 126)] = {
        "id": 9003,
        "g": 3,
        "s": 126,
        "l": 1,
        "att": False,
        "al": 2,
        "t": {"p": 400, "s": {}},
        "r": {"s": 1_800_000, "e": 15, "o": {}},
    }
    orig_alien_html = server._render_alien_html
    orig_snapshot = server._galaxy_blackhole_snapshot

    def _patched_alien_html(action: str, sq_amp: str, *, qs: dict[str, list[str]], form_data: object) -> str:
        html = orig_alien_html(action, sq_amp, qs=qs, form_data=form_data)
        if action == "internalAlienScan":
            second_card = (
                '<div class="bg-box-grey mt10"><div class="head">03:126</div><div class="bh-container">'
                '<div class="bh-container-small-box"><div class="bh-container-image">'
                '<img src="/images/galaxy/blackholes/l1/bh.png"/></div></div>'
                '<div class="bh-container-normal"><div class="header">Attack:</div> 400</div>'
                '<div class="bh-container-normal"><div class="header">Reward:</div> '
                "<span>1.800.000 Spice</span> <span>15 Emblems</span></div></div></div>"
            )
            html = html.replace(
                '<div class="bh-container-normal"><div class="header">Attack:</div> 25.000</div>',
                '<div class="bh-container-normal"><div class="header">Attack:</div> 400</div>',
            ).replace("</body>", f"{second_card}</body>")
        return html

    def _patched_snapshot(gal: int, sys_num: int) -> dict[str, object]:
        snap = orig_snapshot(gal, sys_num)
        if (gal, sys_num) in ((3, 125), (3, 126)) and snap.get("issue") == "Attack zone mismatch":
            snap["issue"] = "incorrect attack zone!"
        return snap

    server._render_alien_html = _patched_alien_html  # type: ignore[method-assign]
    server._galaxy_blackhole_snapshot = _patched_snapshot  # type: ignore[method-assign]
    for ap in server.planets.values():
        ap["resources"] = [0, 0, 0, 0]
        ap["buildings"]["b8"] = 0

    cfg = replace(
        build_config(),
        allow_alien_attacks=True,
        allow_raids=False,
        allow_galaxy_scan=False,
        action_batch_interval_seconds=0.0,
    )
    with ExitStack() as stack:
        h, srv, http, _ = _boot_rule_harness(
            stack,
            extra_menu_items=[("internalAlien", "Alien")],
            config=cfg,
            server=server,
            clock=clock,
        )
        assert (
            http.post(f"{h.base_url}/command", json={"command": "plan", "refresh": True}, timeout=15.0).status_code
            == 200
        )

        # Seed 'ok' verdict for l1 so live ALIEN_ATTACK reaches galaxy & tests live AZ mismatch class block.
        from backend.core.alien_probe import apply_alien_class_verdict_to_status
        from backend.runtime.bridge._alien_status import get_alien_status, save_alien_status

        seeded_l1 = apply_alien_class_verdict_to_status(
            get_alien_status(h.bridge.ctx, now_ts=clock.time()), level_class=1, verdict="ok", now_ts=clock.time()
        )
        save_alien_status(h.bridge.ctx, seeded_l1, now_ts=clock.time())

        # Tick 1: tries highest-emblem l1 hole (3, 125) -> hits "incorrect attack zone!", blocks entire class 1, 1 notif.
        with GameApiClient(base_url=h.base_url, timeout=15.0) as api:
            bc1 = parse_bot_control_snapshot(api.get_bot_control(), cfg, run_loop=True, effective_live=True)
            assert bc1.alien_status is not None
            _, act1, res1, _, _ = run_commander_tick(
                api, live=True, max_actions=1, config=cfg, alien_status=bc1.alien_status
            )
        assert act1 is not None and act1.target_name == "g=3,s=125"
        assert res1 is not None and res1["executed"] is False

        http.get(f"{h.base_url}/dashboard", timeout=10.0)
        h.bridge.wait_for_snapshot_rebuild()
        dash1 = http.get(f"{h.base_url}/dashboard", timeout=10.0).json()
        assert "1" in dash1["alien_status"]["blocked_classes"]
        assert dash1["alien_status"]["class_verdicts"]["1"]["verdict"] == "blocked_zone"
        unread = http.post(
            f"{h.base_url}/command", json={"command": "notifications_list", "status": "unread"}, timeout=10.0
        ).json()["items"]
        alien_notifs = [n for n in unread if n.get("category") == "alien_attack"]
        assert len(alien_notifs) == 1
        assert "alien_attack_az_class:" in str(alien_notifs[0]["dedupe_key"])
        assert "incorrect attack zone!" in str(alien_notifs[0]["message"])

        # Tick 2: skips BOTH l1 holes ((3, 126) gets ZERO page loads!), probes l0 (2, 380), and launches on (2, 380).
        views_before_t2 = len(srv.page_view_log)
        h.bridge.ctx.fleet_slot_cooldown_until.clear()
        with GameApiClient(base_url=h.base_url, timeout=15.0) as api:
            bc2 = parse_bot_control_snapshot(api.get_bot_control(), cfg, run_loop=True, effective_live=True)
            assert bc2.alien_status is not None
            _, act2, res2, _, outcomes2 = run_commander_tick(
                api, live=True, max_actions=2, config=cfg, alien_status=bc2.alien_status
            )
        assert outcomes2[0]["probe"] is True
        assert act2 is not None and act2.target_name == "g=2,s=380" and act2.kind == "ALIEN_ATTACK"
        assert res2 is not None and res2["executed"] is True
        t2_galaxy_views = [v for v in srv.page_view_log[views_before_t2:] if v.get("action") == "internalGalaxy"]
        assert not any(
            int(v.get("galaxy", 0) or 0) == 3 and int(v.get("system", 0) or 0) == 126 for v in t2_galaxy_views
        )
        assert (
            len(
                alien_status_from_scan_result(
                    {"alien": {"wave_window": "2026-11-27 => 2026-12-03", "time_left_seconds": 3600}, "holes": []},
                    prev_status=dash1["alien_status"],
                )["blocked_classes"]
            )
            == 0
        )


@pytest.mark.usefixtures("pg_dsn")
def test_alien_probe_unassembled_all_blocked_single_notification_and_partial_scan_preservation() -> None:
    clock = FrozenClock(1_700_000_000.0)
    server = build_server(clock)
    server.account_points = 252_727

    def _patched_snapshot(gal: int, sys_num: int) -> dict[str, object]:
        hole = dict(server.alien_holes.get((gal, sys_num)) or {"id": 9100, "g": gal, "s": sys_num, "l": 1})
        return {
            "ready": True,
            "hasResult": True,
            "hasPosition": True,
            "hasStartTime": True,
            "resultType": "object",
            "resultKeys": ["position", "my", "hole"],
            "holeType": "object",
            "holeKeys": ["al", "att", "g", "id", "l", "r", "s", "t"],
            "siHoleJson": json.dumps(hole),
            "resultHoleJson": json.dumps(hole),
            "siGalaxy": gal,
            "siSun": sys_num,
            "resultGalaxy": gal,
            "resultSun": sys_num,
            "holeContainerDisplayed": True,
            "hasHole": True,
            "hole": hole,
            "my": {"points": 252_727, "ships": {"plan": {}}},
            "issue": "incorrect attack zone!",
        }

    server._galaxy_blackhole_snapshot = _patched_snapshot  # type: ignore[method-assign]
    for ap in server.planets.values():
        ap["resources"] = [0, 0, 0, 0]
        ap["buildings"]["b8"] = 0

    cfg = replace(
        build_config(),
        allow_alien_attacks=False,
        allow_raids=False,
        allow_galaxy_scan=False,
        action_batch_interval_seconds=0.0,
    )
    with ExitStack() as stack:
        h, srv, http, _ = _boot_rule_harness(
            stack,
            extra_menu_items=[("internalAlien", "Alien")],
            config=cfg,
            server=server,
            clock=clock,
        )
        srv.alien_fleet_assembled = False
        assert (
            http.post(f"{h.base_url}/command", json={"command": "plan", "refresh": True}, timeout=15.0).status_code
            == 200
        )

        # Tick 1: unassembled fleet + allow_alien_attacks=False STILL probes nearest l1 (3:125) -> 0 alerts yet!
        with GameApiClient(base_url=h.base_url, timeout=15.0) as api:
            bc1 = parse_bot_control_snapshot(api.get_bot_control(), cfg, run_loop=True, effective_live=True)
            assert bc1.alien_status is not None and bc1.alien_status["fleet_assembled"] is False
            _, act1, res1, _, _ = run_commander_tick(
                api, live=True, max_actions=1, config=cfg, alien_status=bc1.alien_status
            )
        assert act1 is not None and act1.kind == "ALIEN_PROBE" and act1.target_name == "g=3,s=125"
        assert res1 is not None and res1["validated"] is True and res1["executed"] is False
        notifs1 = http.post(
            f"{h.base_url}/command", json={"command": "notifications_list", "status": "unread"}, timeout=10.0
        ).json()["items"]
        assert [n for n in notifs1 if n.get("category") == "alien_attack"] == []

        # Tick 2: probes remaining l0 (2:380) -> ALL classes blocked -> fires ONE summary notification for the wave!
        with GameApiClient(base_url=h.base_url, timeout=15.0) as api:
            bc2 = parse_bot_control_snapshot(api.get_bot_control(), cfg, run_loop=True, effective_live=True)
            assert bc2.alien_status is not None
            _, act2, _, _, _ = run_commander_tick(
                api, live=True, max_actions=1, config=cfg, alien_status=bc2.alien_status
            )
        assert act2 is not None and act2.kind == "ALIEN_PROBE" and act2.target_name == "g=2,s=380"

        http.get(f"{h.base_url}/dashboard", timeout=10.0)
        h.bridge.wait_for_snapshot_rebuild()
        dash = http.get(f"{h.base_url}/dashboard", timeout=10.0).json()
        assert dash["alien_status"]["class_verdicts"]["0"]["verdict"] == "blocked_zone"
        assert dash["alien_status"]["class_verdicts"]["1"]["verdict"] == "blocked_zone"
        assert len(dash["alien_status"]["probe_timestamps"]) == 2
        assert dash["alien_status"]["no_attackable_notified_window"] == dash["alien_status"]["window"]

        notifs2 = http.post(
            f"{h.base_url}/command", json={"command": "notifications_list", "status": "unread"}, timeout=10.0
        ).json()["items"]
        summary_notifs = [n for n in notifs2 if n.get("category") == "alien_attack"]
        assert len(summary_notifs) == 1
        assert "no attackable black hole class for this account (points 252727)" in str(summary_notifs[0]["message"])

        # Tick 3: wave setup blocked, no ALIEN_* actions emitted, and partial scan preserves verdicts/window.
        r_setup = http.post(
            f"{h.base_url}/command",
            json={"command": "alien_wave_setup", "ships": {"1": 5}, "dry_run": False},
            timeout=15.0,
        )
        assert r_setup.status_code == 200
        assert r_setup.json()["validated"] is False and "no attackable black hole class" in r_setup.json()["message"]
        preserved = alien_status_from_scan_result(
            {"alien_partial": True, "holes_partial": True, "alien": {"current_fleet_strength": 4800}, "holes": []},
            prev_status=dash["alien_status"],
            scanned_at_ts=clock.time() + 100.0,
        )
        assert set(preserved["class_verdicts"].keys()) == {"0", "1"}
        assert preserved["no_attackable_notified_window"] == dash["alien_status"]["window"]
