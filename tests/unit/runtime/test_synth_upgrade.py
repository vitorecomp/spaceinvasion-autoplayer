"""Runtime, telemetry, and safety-guardrail tests for operator `synth_upgrade` command."""

from __future__ import annotations

import json
import logging
from pathlib import Path
import re
from typing import Any

import pytest
import requests

from backend.core.config import StrategyConfig
from backend.core.synth import synth_upgrade_tier_cost
from backend.core.synth_chooser import choose_synth_nodes_for_state, empire_production_per_day
from backend.parsing.synth import parse_synth_page
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.commander import run_commander_tick
from backend.runtime.commander_client import GameApiClient
from tests.e2e.harness import E2ETestHarness, FakeClock, FakeSpaceInvasionServer
from tests.goldens.api_scenario import HOME_ID, build_planets
from tests.pg_harness import run_pg_query

_OVER_BUDGET_HTML = (Path(__file__).resolve().parents[2] / "fixtures" / "internal_synth_over_budget.html").read_text(
    encoding="utf-8"
)


def _extract_fixture_nodes_and_items() -> tuple[list[dict[str, Any]], dict[str, Any]]:
    decoder = json.JSONDecoder()
    m_nodes = re.search(r"nodes\s*:\s*\[", _OVER_BUDGET_HTML)
    assert m_nodes is not None
    nodes, _ = decoder.raw_decode(_OVER_BUDGET_HTML, m_nodes.end() - 1)
    m_items = re.search(r"items\s*:\s*\{", _OVER_BUDGET_HTML)
    assert m_items is not None
    items, _ = decoder.raw_decode(_OVER_BUDGET_HTML, m_items.end() - 1)
    return list(nodes), dict(items)


def _seed_over_budget_server(
    *,
    energy: int = 2_000_000,
    tier: int = 0,
    deleted: bool = False,
    include_planet_switcher: bool = True,
) -> FakeSpaceInvasionServer:
    nodes, items = _extract_fixture_nodes_and_items()
    srv = FakeSpaceInvasionServer(
        clock=FakeClock(1_764_350_000.0),
        planets=build_planets(),
        active_planet_id=HOME_ID,
        include_planet_switcher=include_planet_switcher,
    )
    srv.synth_nodes = nodes
    srv.synth_items = items
    srv.synth_tier = tier
    srv.synth_energy = energy
    srv.synth_deleted = deleted
    srv.synth_active_nodes = [1, 2, 3, 4, 5, 136, 127, 128]
    srv.synth_inactive_nodes = [129, 130, 131, 132, 133, 134]
    srv.synth_total_points = 8
    srv.synth_used = 14
    srv.synth_free = -6
    return srv


@pytest.mark.usefixtures("pg_dsn")
def test_synth_upgrade_dry_run_is_default_and_never_clicks_tier_control() -> None:
    srv = _seed_over_budget_server(energy=2_000_000)
    with E2ETestHarness(server=srv, config=StrategyConfig(allow_synth_nodes=False)) as h:
        resp = requests.post(f"{h.base_url}/command", json={"command": "synth_upgrade"}, timeout=15)
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["ok"] is True
        assert data["dry_run"] is True
        assert data["executed"] is False
        assert data["would_click"] is True
        assert data["current_tier_before"] == 0
        assert data["energy_before"] == 2_000_000
        assert data["over_budget_before"] == 6
        assert [step["tier"] for step in data["planned_tiers"]] == list(range(1, 12))
        assert data["tiers_bought"] == 0
        assert data["action_recorded"] is False
        assert data["placed_nodes"] is False
        assert srv.action_log == []

        rows = run_pg_query(h.bridge.ctx.db, "SELECT kind FROM action_history WHERE kind = 'SYNTH_UPGRADE'")
        assert rows == []


@pytest.mark.usefixtures("pg_dsn")
def test_synth_upgrade_live_multi_tier_restores_over_budget_and_places_free_nodes() -> None:
    srv = _seed_over_budget_server(energy=2_000_000)
    with E2ETestHarness(server=srv, config=StrategyConfig(allow_synth_nodes=False)) as h:
        state_resp = requests.post(f"{h.base_url}/command", json={"command": "ensure_session"}, timeout=15)
        assert state_resp.status_code == 200

        resp = requests.post(
            f"{h.base_url}/command",
            json={"command": "synth_upgrade", "dry_run": False, "max_tiers": 30},
            timeout=30,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["ok"] is True
        assert data["dry_run"] is False
        assert data["executed"] is True
        assert data["current_tier_before"] == 0
        assert data["current_tier_after"] == 11
        assert data["energy_before"] == 2_000_000
        assert data["energy_after"] == 2_000_000 - 1_709_926
        assert data["tiers_bought"] == 11
        assert [s["tier"] for s in data["purchased_tiers"]] == list(range(1, 12))
        assert data["balance_unchanged"] is True
        assert data["placed_nodes"] is True
        assert len(data["placed_node_ids"]) == 5
        assert srv.synth_inactive_nodes == []
        assert len(srv.synth_active_nodes) == 19
        assert data["cleanup_ok"] is True
        assert data["planet_switch_verified"] is True
        assert data["action_recorded"] is True
        assert isinstance(data["notification_id"], int)
        assert data["critical_alert"] is False
        assert len(data["raw_redacted_html"]) <= 32768
        assert srv.sid not in data["raw_redacted_html"]

        upgrade_logs = [e for e in srv.action_log if e.get("action") == "synth_upgrade"]
        place_logs = [e for e in srv.action_log if e.get("action") == "synth_place"]
        assert [int(e["tier"]) for e in upgrade_logs] == list(range(1, 12))
        assert len(place_logs) == 1
        assert place_logs[0]["nodes"] == data["placed_node_ids"]

        # Assert PostgreSQL has exactly 1 SYNTH_UPGRADE row and 1 synth_upgrade notification
        act_rows = run_pg_query(
            h.bridge.ctx.db,
            "SELECT kind, command, executed, dry_run, details_json->>'raw_redacted_html' AS html "
            "FROM action_history WHERE command = 'synth_upgrade'",
        )
        assert len(act_rows) == 1
        assert act_rows[0]["kind"] == "SYNTH_UPGRADE"
        assert bool(act_rows[0]["executed"]) is True and bool(act_rows[0]["dry_run"]) is False
        assert len(str(act_rows[0]["html"] or "")) <= 32768

        notif_rows = run_pg_query(
            h.bridge.ctx.db,
            "SELECT category, action_kind, severity FROM ui_notifications WHERE category = 'synth_upgrade'",
        )
        assert len(notif_rows) == 1
        assert notif_rows[0]["category"] == "synth_upgrade"
        assert notif_rows[0]["action_kind"] == "SYNTH_UPGRADE"
        assert notif_rows[0]["severity"] == "info"

        # Verify placed nodes match greedy chooser output on Tier 11 state
        after_synth_html = srv.render_frame("F_Hauptframe", f"indexInternal.es?action=internalSynth&sid={srv.sid}")[1]
        parsed_after = parse_synth_page(after_synth_html)
        assert parsed_after is not None
        assert parsed_after.points.over_budget == 0
        assert parsed_after.points.free == 0
        assert parsed_after.points.synth == 11
        assert choose_synth_nodes_for_state(parsed_after, empire_production_per_day(h.bridge.ctx.last_state)) == []  # type: ignore[arg-type]


@pytest.mark.usefixtures("pg_dsn")
def test_synth_upgrade_max_tiers_limit_and_validation() -> None:
    srv = _seed_over_budget_server(energy=2_000_000)
    with E2ETestHarness(server=srv) as h:
        bad = requests.post(f"{h.base_url}/command", json={"command": "synth_upgrade", "max_tiers": 0}, timeout=15)
        assert bad.status_code == 400
        bad2 = requests.post(f"{h.base_url}/command", json={"command": "synth_upgrade", "max_tiers": 31}, timeout=15)
        assert bad2.status_code == 400

        res = requests.post(
            f"{h.base_url}/command",
            json={"command": "synth_upgrade", "dry_run": False, "max_tiers": 2},
            timeout=20,
        )
        assert res.status_code == 200
        data = res.json()
        assert data["tiers_bought"] == 2
        assert data["current_tier_after"] == 2
        assert data["energy_after"] == 2_000_000 - (synth_upgrade_tier_cost(1) + synth_upgrade_tier_cost(2))

    srv11 = _seed_over_budget_server(energy=3_000_000)
    with E2ETestHarness(server=srv11) as h:
        res11 = requests.post(
            f"{h.base_url}/command",
            json={"command": "synth_upgrade", "dry_run": False, "max_tiers": 11},
            timeout=30,
        )
        assert res11.status_code == 200
        data11 = res11.json()
        assert data11["ok"] is True
        assert data11["tiers_bought"] == 11
        assert data11["current_tier_after"] == 11
        assert data11["energy_after"] == 3_000_000 - 1_709_926
        assert data11["next_tier"] == 12
        assert data11["affordable"] is True
        assert [int(e["tier"]) for e in srv11.action_log if e.get("action") == "synth_upgrade"] == list(range(1, 12))


@pytest.mark.usefixtures("pg_dsn")
def test_synth_upgrade_aborts_before_click_on_safety_guards_and_gates() -> None:
    # 1. deleted=True
    srv_del = _seed_over_budget_server(energy=2_000_000, deleted=True)
    with E2ETestHarness(server=srv_del) as h:
        r = requests.post(f"{h.base_url}/command", json={"command": "synth_upgrade", "dry_run": False}, timeout=15)
        assert r.status_code == 400
        assert "reset" in r.json()["error"].lower()
        with pytest.raises(ApiRequestError) as ei:
            h.bridge.handle_command({"command": "synth_upgrade", "dry_run": False})
        assert ei.value.error_code == "synth_upgrade_reset_active"
        assert ei.value.status_code == 409
        assert srv_del.action_log == []

    # 2. Urplasma / price mismatch on DOM row
    srv_curr = _seed_over_budget_server(energy=2_000_000)
    srv_curr.synth_row_currency_tamper = {1: "Urplasma"}
    with E2ETestHarness(server=srv_curr) as h:
        r = requests.post(f"{h.base_url}/command", json={"command": "synth_upgrade", "dry_run": False}, timeout=15)
        assert r.status_code == 400
        with pytest.raises(ApiRequestError) as ei2:
            h.bridge.handle_command({"command": "synth_upgrade", "dry_run": False})
        assert ei2.value.error_code == "synth_upgrade_unsafe_currency"
        assert srv_curr.action_log == []

    srv_price = _seed_over_budget_server(energy=2_000_000)
    srv_price.synth_tier_cost_tamper = {1: "12.000"}
    with E2ETestHarness(server=srv_price) as h:
        r = requests.post(f"{h.base_url}/command", json={"command": "synth_upgrade", "dry_run": False}, timeout=15)
        assert r.status_code == 400
        with pytest.raises(ApiRequestError) as ei3:
            h.bridge.handle_command({"command": "synth_upgrade", "dry_run": False})
        assert ei3.value.error_code == "synth_upgrade_price_mismatch"
        assert srv_price.action_log == []

    # 3. Paused / hostile gates make zero browser page views
    srv_gate = _seed_over_budget_server(energy=2_000_000)
    srv_gate.hostile_alerts = ["Incoming fleet!"]
    with E2ETestHarness(server=srv_gate) as h:
        requests.post(f"{h.base_url}/command", json={"command": "combat_overview", "refresh": True}, timeout=15)
        views_before = len(srv_gate.page_view_log)
        r = requests.post(f"{h.base_url}/command", json={"command": "synth_upgrade", "dry_run": True}, timeout=15)
        assert r.status_code == 400
        with pytest.raises(ApiRequestError) as ei4:
            h.bridge.handle_command({"command": "synth_upgrade", "dry_run": True})
        assert ei4.value.error_code == "hostile_alert_active"
        assert len(srv_gate.page_view_log) == views_before

        r_pause = requests.post(f"{h.base_url}/command", json={"command": "bot_control", "paused": True}, timeout=15)
        assert r_pause.status_code == 200
        r2 = requests.post(f"{h.base_url}/command", json={"command": "synth_upgrade", "dry_run": False}, timeout=15)
        assert r2.status_code == 400
        with pytest.raises(ApiRequestError) as ei5:
            h.bridge.handle_command({"command": "synth_upgrade", "dry_run": False})
        assert ei5.value.error_code == "automation_paused"
        assert len(srv_gate.page_view_log) == views_before

        h.bridge.ctx.bot_control["paused"] = False
        h.bridge.ctx.bot_control["captcha_blocked"] = True
        r3 = requests.post(f"{h.base_url}/command", json={"command": "synth_upgrade", "dry_run": False}, timeout=15)
        assert r3.status_code == 503
        assert len(srv_gate.page_view_log) == views_before


@pytest.mark.usefixtures("pg_dsn")
def test_synth_upgrade_finally_logs_critical_on_balance_drop_and_unverified_switch(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # 1. Post-click Urplasma drop -> CRITICAL log + SYNTH_UPGRADE row + error notification
    srv_drop = _seed_over_budget_server(energy=20_000)
    srv_drop.synth_post_upgrade_urplasma_drop = 25
    with E2ETestHarness(server=srv_drop) as h, caplog.at_level(logging.CRITICAL):
        with pytest.raises(ApiRequestError) as ei:
            h.bridge.handle_command({"command": "synth_upgrade", "dry_run": False})
        assert ei.value.error_code == "synth_upgrade_balance_changed"
        assert ei.value.status_code == 500
        assert any("CRITICAL:" in rec.message for rec in caplog.records if rec.levelno >= logging.CRITICAL)
        notifs = run_pg_query(
            h.bridge.ctx.db,
            "SELECT severity, message FROM ui_notifications WHERE category = 'synth_upgrade'",
        )
        assert len(notifs) == 1 and notifs[0]["severity"] == "error"

    caplog.clear()

    # 2. Unverified planet switch in finally cleanup -> ok=False + critical_alert=True + CRITICAL log
    srv_nosw = _seed_over_budget_server(energy=10_000, include_planet_switcher=False)
    with E2ETestHarness(server=srv_nosw) as h, caplog.at_level(logging.CRITICAL):
        resp = requests.post(f"{h.base_url}/command", json={"command": "synth_upgrade", "dry_run": False}, timeout=20)
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is False
        assert data["critical_alert"] is True
        assert data["planet_switch_verified"] is False
        assert data["action_recorded"] is True
        assert isinstance(data["notification_id"], int)
        assert any("CRITICAL:" in rec.message for rec in caplog.records if rec.levelno >= logging.CRITICAL)


def _fresh_synth_status(h: E2ETestHarness) -> dict[str, Any]:
    h.bridge.get_dashboard(refresh=False)
    h.bridge.wait_for_snapshot_rebuild()
    dash = h.bridge.get_dashboard(refresh=False)
    assert isinstance(dash["synth_status"], dict)
    return dict(dash["synth_status"])


@pytest.mark.usefixtures("pg_dsn")
def test_auto_p2_synth_tick_upgrades_affordable_tiers_and_places_nodes() -> None:
    srv = _seed_over_budget_server(energy=2_000_000)
    cfg = StrategyConfig(
        allow_synth_nodes=True,
        allow_research=False,
        allow_shipyard=False,
        allow_multi_planet=False,
        space_pass_status_enabled=False,
        space_pass_auto_claim=False,
    )
    with E2ETestHarness(server=srv, config=cfg) as h, GameApiClient(h.base_url) as api:
        dry_res = api.send_command({"command": "synth_place", "dry_run": True})
        assert dry_res["executed"] is False
        assert dry_res["dry_run"] is True
        assert "Would upgrade 11 Synth tier(s) up to Tier 11" in str(dry_res["message"])
        assert srv.action_log == []

        dry_status = dry_res["synth_status"]
        assert dry_status["synth_tier"] == 0
        assert dry_status["next_upgrade_tier"] == 1
        assert dry_status["next_upgrade_cost"] == synth_upgrade_tier_cost(1)
        assert dry_status["upgrade_due"] is True
        assert dry_status["due"] is True

        plan_before = api.send_command({"command": "plan"})
        p2_synth = [a for a in plan_before["actions"] if a.get("kind") == "SYNTH_PLACE_NODES"]
        assert len(p2_synth) == 1
        assert p2_synth[0]["priority"] == "P2"
        assert p2_synth[0]["executable_now"] is True

        _, _, _, _, outcomes = run_commander_tick(api, live=True, max_actions=10, config=cfg)
        assert any(o.get("command") == "synth_place" and o.get("executed") for o in outcomes), outcomes

        upgrade_logs = [e for e in srv.action_log if e.get("action") == "synth_upgrade"]
        place_logs = [e for e in srv.action_log if e.get("action") == "synth_place"]
        assert [int(e["tier"]) for e in upgrade_logs] == list(range(1, 12))
        assert len(place_logs) == 1
        assert len(place_logs[0]["nodes"]) == 5
        assert srv.synth_tier == 11
        assert srv.synth_energy == 2_000_000 - 1_709_926
        assert srv.synth_inactive_nodes == []
        assert srv.synth_free == 0
        assert len(srv.synth_active_nodes) == 19

        st = _fresh_synth_status(h)
        assert st["synth_tier"] == 11
        assert st["energy"] == 290_074
        assert st["free"] == 0
        assert st["over_budget"] == 0
        assert st["next_upgrade_tier"] == 12
        assert st["next_upgrade_cost"] == synth_upgrade_tier_cost(12)
        assert st["upgrade_due"] is False
        assert st["due"] is False

        assert h.bridge.ctx.last_state is not None
        after_html = srv.render_frame("F_Hauptframe", f"indexInternal.es?action=internalSynth&sid={srv.sid}")[1]
        parsed_after = parse_synth_page(after_html)
        assert parsed_after is not None
        assert choose_synth_nodes_for_state(parsed_after, empire_production_per_day(h.bridge.ctx.last_state)) == []

        plan_after = api.send_command({"command": "plan"})
        assert [a for a in plan_after["actions"] if a.get("kind") == "SYNTH_PLACE_NODES"] == []

        # Same-day energy growth above Tier 12 threshold (864,960) re-arms P2 SYNTH_PLACE_NODES
        srv.synth_energy = 900_000
        api.send_command({"command": "navigate", "action": "internalSynth"})
        st2 = _fresh_synth_status(h)
        assert st2["last_checked_day"] == st2["today_day_key"]
        assert st2["free"] == 0
        assert st2["synth_tier"] == 11
        assert st2["next_upgrade_tier"] == 12
        assert st2["next_upgrade_cost"] == synth_upgrade_tier_cost(12)
        assert st2["upgrade_due"] is True
        assert st2["due"] is True

        plan_rearmed = api.send_command({"command": "plan"})
        assert [a.get("priority") for a in plan_rearmed["actions"] if a.get("kind") == "SYNTH_PLACE_NODES"] == ["P2"]

        _, _, _, _, outcomes2 = run_commander_tick(api, live=True, max_actions=10, config=cfg)
        assert any(o.get("command") == "synth_place" and o.get("executed") for o in outcomes2), outcomes2
        assert srv.synth_tier == 12
        assert srv.synth_energy == 900_000 - synth_upgrade_tier_cost(12)
        assert srv.synth_free == 0
        assert len(srv.synth_active_nodes) == 20
        st3 = _fresh_synth_status(h)
        assert st3["synth_tier"] == 12
        assert st3["upgrade_due"] is False
        assert st3["due"] is False


@pytest.mark.usefixtures("pg_dsn")
def test_auto_synth_tick_safety_abort_marks_failed_and_preserves_guards() -> None:
    # 1. Automated safety abort (Urplasma currency on tier 1) -> zero clicks + failed day set (no same-day retry loop)
    srv_bad = _seed_over_budget_server(energy=2_000_000)
    srv_bad.synth_row_currency_tamper = {1: "Urplasma"}
    cfg_on = StrategyConfig(allow_synth_nodes=True)
    with E2ETestHarness(server=srv_bad, config=cfg_on) as h:
        res = requests.post(f"{h.base_url}/command", json={"command": "synth_place", "dry_run": False}, timeout=20)
        assert res.status_code == 200
        data = res.json()
        assert data["executed"] is False
        assert srv_bad.action_log == []
        st_bad = data["synth_status"]
        assert st_bad["last_failed_day"] == st_bad["today_day_key"]
        assert bool(st_bad["last_error"])
        assert st_bad["upgrade_due"] is False
        assert st_bad["due"] is False

        plan_bad = requests.post(f"{h.base_url}/command", json={"command": "plan"}, timeout=15).json()
        assert [a for a in plan_bad["actions"] if a.get("kind") == "SYNTH_PLACE_NODES"] == []

    # 2. allow_synth_nodes=False refuses automated upgrade/placement and omits P2 rule even when upgrade_due=True
    srv_off = _seed_over_budget_server(energy=2_000_000)
    with E2ETestHarness(server=srv_off, config=StrategyConfig(allow_synth_nodes=False)) as h:
        requests.post(f"{h.base_url}/command", json={"command": "navigate", "action": "internalSynth"}, timeout=15)
        st_off = _fresh_synth_status(h)
        assert st_off["upgrade_due"] is True
        assert st_off["due"] is True
        plan_off = requests.post(f"{h.base_url}/command", json={"command": "plan"}, timeout=15).json()
        assert [a for a in plan_off["actions"] if a.get("kind") == "SYNTH_PLACE_NODES"] == []
        guarded = requests.post(
            f"{h.base_url}/command", json={"command": "synth_place", "dry_run": False}, timeout=15
        ).json()
        assert guarded["executed"] is False
        assert "allow_synth_nodes=true" in str(guarded["message"])
        assert srv_off.action_log == []

    # 3. Energy < 10,000 and free == 0 preserves daily check without upgrade attempt
    srv_low = _seed_over_budget_server(energy=500, tier=0)
    srv_low.synth_inactive_nodes = []
    srv_low.synth_used = 8
    srv_low.synth_free = 0
    with E2ETestHarness(server=srv_low, config=cfg_on) as h:
        res_low = requests.post(
            f"{h.base_url}/command", json={"command": "synth_place", "dry_run": False}, timeout=15
        ).json()
        assert res_low["ok"] is True
        assert res_low["executed"] is False
        assert srv_low.action_log == []
        st_low = res_low["synth_status"]
        assert st_low["last_checked_day"] == st_low["today_day_key"]
        assert st_low["next_upgrade_tier"] == 1
        assert st_low["next_upgrade_cost"] == 10_000
        assert st_low["upgrade_due"] is False
        assert st_low["due"] is False

    # 4. Max tier 30 and deleted=True never set upgrade_due=True
    srv_max = _seed_over_budget_server(energy=50_000_000, tier=30)
    srv_max.synth_inactive_nodes = []
    srv_max.synth_total_points = 30
    srv_max.synth_used = 30
    srv_max.synth_free = 0
    with E2ETestHarness(server=srv_max, config=cfg_on) as h:
        requests.post(f"{h.base_url}/command", json={"command": "navigate", "action": "internalSynth"}, timeout=15)
        st_max = _fresh_synth_status(h)
        assert st_max["synth_tier"] == 30
        assert st_max["next_upgrade_tier"] is None
        assert st_max["next_upgrade_cost"] is None
        assert st_max["upgrade_due"] is False

    srv_del = _seed_over_budget_server(energy=2_000_000, tier=0, deleted=True)
    with E2ETestHarness(server=srv_del, config=cfg_on) as h:
        requests.post(f"{h.base_url}/command", json={"command": "navigate", "action": "internalSynth"}, timeout=15)
        st_del = _fresh_synth_status(h)
        assert st_del["deleted"] is True
        assert st_del["upgrade_due"] is False
        assert st_del["due"] is False
        plan_del = requests.post(f"{h.base_url}/command", json={"command": "plan"}, timeout=15).json()
        assert [a for a in plan_del["actions"] if a.get("kind") == "SYNTH_PLACE_NODES"] == []
