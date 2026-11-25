"""Runtime & executor tests for `SPACEINVASION_SPECIALIZATION`, periodic sync, alerts, and API commands."""

from __future__ import annotations

from contextlib import ExitStack
import logging

import pytest
import requests

from backend.core.config import StrategyConfig
from backend.runtime.bridge.bridge import ModularGameApiBridge
from backend.runtime.bridge.specialization import (
    get_specialization_dashboard_status,
    note_specialization_tutorial_completed,
)
from tests.e2e.harness import E2ETestHarness, FakeClock, FakeSpaceInvasionServer


def _boot_spec_harness(
    stack: ExitStack,
    *,
    specialization: dict[str, object] | None,
    account_points: int = 1_900_000,
    tutorial: dict[str, object] | None = None,
    planner_mode: str = "priority",
) -> tuple[E2ETestHarness, FakeSpaceInvasionServer, FakeClock, requests.Session]:
    clock = FakeClock(1_760_000_000.0)
    server = FakeSpaceInvasionServer(
        clock=clock,
        universe_id=31,
        user_id=101,
        nickname="SpecCommander",
        sid="LIVE_SECRET_SID_98765",
        account_points=account_points,
        tutorial=tutorial,
        specialization=specialization,
    )
    http = requests.Session()
    http.trust_env = False
    stack.callback(http.close)
    cfg = StrategyConfig(planner_mode=planner_mode, allow_galaxy_scan=False)
    harness = E2ETestHarness(server=server, clock=clock, config=cfg)
    h = stack.enter_context(harness)
    return h, server, clock, http


def _spec_views(server: FakeSpaceInvasionServer) -> int:
    return sum(1 for v in server.page_view_log if v.get("action") == "internalSpecs")


@pytest.mark.usefixtures("pg_dsn")
def test_env_unset_never_reads_internal_specs_and_exposes_dashboard(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SPACEINVASION_SPECIALIZATION", raising=False)
    with ExitStack() as stack:
        h, server, _clock, http = _boot_spec_harness(
            stack,
            specialization={"tiers": {"miner": 0, "fleeter": 2, "researcher": 0, "alien": 0}, "earned_milestones": 3},
        )
        assert http.get(f"{h.base_url}/state", timeout=15).status_code == 200
        assert _spec_views(server) == 0
        dash = http.get(f"{h.base_url}/dashboard?refresh=0", timeout=15).json()
        assert dash["specialization"] == {
            "configured": [],
            "tiers": {"miner": 0, "fleeter": 0, "researcher": 0, "alien": 0},
            "free_points": 0,
            "last_read_ts": None,
            "last_result": None,
        }
        assert not any(a.get("kind") == "SPECIALIZATION_SPEND" for a in dash.get("plan", []))


@pytest.mark.usefixtures("pg_dsn")
def test_unknown_env_path_logs_warning_creates_console_notice_and_disables(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("SPACEINVASION_SPECIALIZATION", "fleeter,unknown_path")
    with caplog.at_level(logging.WARNING), ExitStack() as stack:
        h, server, _clock, http = _boot_spec_harness(
            stack,
            specialization={"tiers": {"miner": 0, "fleeter": 2, "researcher": 0, "alien": 0}, "earned_milestones": 3},
        )
        assert any("unknown_path" in rec.getMessage() for rec in caplog.records)
        notifs = http.post(f"{h.base_url}/command", json={"command": "notifications_list"}, timeout=15).json()
        spec_notifs = [n for n in notifs["items"] if n.get("category") == "specialization"]
        assert len(spec_notifs) == 1
        assert "unknown_path" in spec_notifs[0]["message"]
        assert http.get(f"{h.base_url}/state", timeout=15).status_code == 200
        assert _spec_views(server) == 0
        dash = http.get(f"{h.base_url}/dashboard?refresh=0", timeout=15).json()
        assert dash["specialization"]["configured"] == []


@pytest.mark.usefixtures("pg_dsn")
def test_periodic_read_daily_milestone_crossing_and_tutorial_trigger(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPACEINVASION_SPECIALIZATION", "fleeter,miner")
    with ExitStack() as stack:
        h, server, clock, http = _boot_spec_harness(
            stack,
            specialization={"tiers": {"miner": 0, "fleeter": 2, "researcher": 0, "alien": 0}, "earned_milestones": 2},
            account_points=1_900_000,
        )
        assert isinstance(h.bridge, ModularGameApiBridge)
        # Initial read runs once.
        assert http.get(f"{h.base_url}/state", timeout=15).status_code == 200
        assert _spec_views(server) == 1
        # Same day, below milestone -> no extra read.
        clock.advance(600.0)
        assert http.get(f"{h.base_url}/state", timeout=15).status_code == 200
        assert _spec_views(server) == 1
        # Cross 2,000,000 points same day -> triggers one extra read.
        server.account_points = 2_100_000
        assert http.post(f"{h.base_url}/command", json={"command": "menu_refresh"}, timeout=15).status_code == 200
        clock.advance(600.0)
        assert http.get(f"{h.base_url}/state", timeout=15).status_code == 200
        assert _spec_views(server) == 2
        # Stay at 2.2M same day -> no extra read.
        server.account_points = 2_200_000
        assert http.post(f"{h.base_url}/command", json={"command": "menu_refresh"}, timeout=15).status_code == 200
        clock.advance(600.0)
        assert http.get(f"{h.base_url}/state", timeout=15).status_code == 200
        assert _spec_views(server) == 2
        # Tutorial completion trigger -> one extra read same day.
        assert note_specialization_tutorial_completed(h.bridge.ctx, now_ts=clock.time()) is True
        clock.advance(600.0)
        assert http.get(f"{h.base_url}/state", timeout=15).status_code == 200
        assert _spec_views(server) == 3
        # Next Europe/Berlin day (+24h) -> daily read runs once.
        clock.advance(86_400.0)
        assert http.get(f"{h.base_url}/state", timeout=15).status_code == 200
        assert _spec_views(server) == 4


@pytest.mark.usefixtures("pg_dsn")
def test_one_candidate_dry_run_and_live_native_click_verified_with_confirm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPACEINVASION_SPECIALIZATION", "fleeter,miner")
    with ExitStack() as stack:
        h, server, _clock, http = _boot_spec_harness(
            stack,
            specialization={
                "tiers": {"miner": 0, "fleeter": 2, "researcher": 0, "alien": 0},
                "earned_milestones": 3,
                "confirm_text": "Activate Tier 3 of the fleeter?",
            },
        )
        # Status command reads page and populates dashboard.
        st_resp = http.post(f"{h.base_url}/command", json={"command": "specialization_status"}, timeout=15).json()
        assert st_resp["ok"] is True
        assert st_resp["specialization"]["tiers"]["fleeter"] == 2
        assert st_resp["specialization"]["free_points"] == 1
        assert st_resp["recommended_path"] == "fleeter"

        # Default specialization_spend is dry_run=True and never clicks.
        dry_resp = http.post(f"{h.base_url}/command", json={"command": "specialization_spend"}, timeout=15).json()
        assert dry_resp["ok"] is True
        assert dry_resp["dry_run"] is True
        assert dry_resp["executed"] is False
        assert dry_resp["candidate_count"] == 1
        assert "LIVE_SECRET_SID_98765" not in str(dry_resp)
        assert server.action_log == []

        # Planner emits P1 SPECIALIZATION_SPEND.
        plan_resp = http.post(f"{h.base_url}/command", json={"command": "plan", "dry_run": True}, timeout=15).json()
        spec_acts = [a for a in plan_resp["actions"] if a["kind"] == "SPECIALIZATION_SPEND"]
        assert len(spec_acts) == 1
        assert spec_acts[0]["priority"] == "P1"
        assert spec_acts[0]["target_name"] == "fleeter"

        # Live spend performs a native click, accepts safe confirm, and verifies tier+1 & free-1.
        live_resp = http.post(
            f"{h.base_url}/command", json={"command": "specialization_spend", "dry_run": False}, timeout=15
        ).json()
        assert live_resp["ok"] is True
        assert live_resp["executed"] is True
        assert live_resp["validated"] is True
        assert live_resp["before_tier"] == 2 and live_resp["after_tier"] == 3
        assert live_resp["before_free_points"] == 1 and live_resp["after_free_points"] == 0
        assert live_resp["confirm_handled"] == "accepted"
        assert live_resp["specialization"]["tiers"]["fleeter"] == 3
        assert live_resp["specialization"]["free_points"] == 0
        assert any(e.get("action") == "specialization_spend" and e.get("path") == "fleeter" for e in server.action_log)
        assert not any("FORBIDDEN" in str(e.get("action")) for e in server.action_log)
        # Native click used, never JS click.
        assert h.driver is not None
        assert len(h.driver.native_click_log) >= 1
        assert h.driver.js_click_log == []


@pytest.mark.usefixtures("pg_dsn")
def test_multiple_candidates_alerts_without_click_and_operator_picks_index(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPACEINVASION_SPECIALIZATION", "fleeter,miner")
    with ExitStack() as stack:
        h, server, _clock, http = _boot_spec_harness(
            stack,
            specialization={
                "tiers": {"miner": 0, "fleeter": 2, "researcher": 0, "alien": 0},
                "earned_milestones": 3,
                "extra_controls": {
                    "fleeter": [
                        '<a href="indexInternal.es?action=internalSpecs&amp;spendSpec=fleeter&amp;alt=1{sq_amp}">Unlock Alt</a>'
                    ]
                },
            },
        )
        # Live spend with 2 candidates refuses to click and raises one console alert with redacted candidates.
        res = http.post(
            f"{h.base_url}/command", json={"command": "specialization_spend", "dry_run": False}, timeout=15
        ).json()
        assert res["executed"] is False
        assert res["candidate_count"] == 2
        assert server.action_log == []
        notifs = http.post(f"{h.base_url}/command", json={"command": "notifications_list"}, timeout=15).json()
        spec_notifs = [n for n in notifs["items"] if n.get("category") == "specialization"]
        assert len(spec_notifs) == 1
        assert "LIVE_SECRET_SID_98765" not in str(spec_notifs[0])
        assert "Activate Tier 3" in spec_notifs[0]["message"]
        assert "Unlock Alt" in spec_notifs[0]["message"]

        # Operator picks candidate_index=1 explicitly -> spends point & verifies.
        picked = http.post(
            f"{h.base_url}/command",
            json={"command": "specialization_spend", "path": "fleeter", "candidate_index": 1, "dry_run": False},
            timeout=15,
        ).json()
        assert picked["executed"] is True
        assert picked["validated"] is True
        assert picked["after_tier"] == 3
        assert picked["after_free_points"] == 0


@pytest.mark.usefixtures("pg_dsn")
def test_zero_candidates_and_denied_controls_never_click_and_raise_one_alert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SPACEINVASION_SPECIALIZATION", "fleeter")
    with ExitStack() as stack:
        h, server, _clock, http = _boot_spec_harness(
            stack,
            specialization={
                "tiers": {"miner": 0, "fleeter": 2, "researcher": 0, "alien": 0},
                "earned_milestones": 3,
                "omit_controls": True,
                "extra_controls": {
                    "fleeter": [
                        '<a href="indexInternal.es?action=internalSpecs&amp;resetSpec=1{sq_amp}">Reset for 500 Urplasma</a>',
                        '<button onclick="buyBooster()">Buy Premium Booster €4.99</button>',
                    ]
                },
            },
        )
        res = http.post(
            f"{h.base_url}/command", json={"command": "specialization_spend", "dry_run": False}, timeout=15
        ).json()
        assert res["executed"] is False
        assert res["candidate_count"] == 0
        assert len(res["denied_candidates"]) == 2
        assert server.action_log == []
        notifs = http.post(f"{h.base_url}/command", json={"command": "notifications_list"}, timeout=15).json()
        spec_notifs = [n for n in notifs["items"] if n.get("category") == "specialization"]
        assert len(spec_notifs) == 1


@pytest.mark.usefixtures("pg_dsn")
def test_verification_failure_raises_one_alert_and_pauses_24h(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPACEINVASION_SPECIALIZATION", "fleeter,miner")
    with ExitStack() as stack:
        h, _server, clock, http = _boot_spec_harness(
            stack,
            specialization={
                "tiers": {"miner": 0, "fleeter": 2, "researcher": 0, "alien": 0},
                "earned_milestones": 3,
                "fail_verify": True,
            },
        )
        res = http.post(
            f"{h.base_url}/command", json={"command": "specialization_spend", "dry_run": False}, timeout=15
        ).json()
        assert res["executed"] is True
        assert res["validated"] is False
        assert res["verification_failed"] is True
        notifs = http.post(f"{h.base_url}/command", json={"command": "notifications_list"}, timeout=15).json()
        spec_notifs = [n for n in notifs["items"] if n.get("category") == "specialization"]
        assert len(spec_notifs) == 1
        assert spec_notifs[0]["severity"] == "error"

        # Planner does not retry during 24h pause.
        clock.advance(23 * 3600.0)
        plan_paused = http.post(
            f"{h.base_url}/command", json={"command": "plan", "dry_run": True, "refresh": False}, timeout=15
        ).json()
        assert not any(a["kind"] == "SPECIALIZATION_SPEND" for a in plan_paused["actions"])

        # After 24h pause expires, planner can emit again.
        clock.advance(2 * 3600.0)
        plan_resumed = http.post(
            f"{h.base_url}/command", json={"command": "plan", "dry_run": True, "refresh": False}, timeout=15
        ).json()
        assert any(a["kind"] == "SPECIALIZATION_SPEND" for a in plan_resumed["actions"])


@pytest.mark.usefixtures("pg_dsn")
def test_list_order_skips_tier4_and_unsafe_confirm_is_dismissed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPACEINVASION_SPECIALIZATION", "fleeter,miner")
    with ExitStack() as stack:
        h, server, _clock, http = _boot_spec_harness(
            stack,
            specialization={
                "tiers": {"miner": 1, "fleeter": 4, "researcher": 0, "alien": 0},
                "earned_milestones": 6,
                "confirm_text": "Reset all specializations for 500 Urplasma?",
            },
        )
        assert isinstance(h.bridge, ModularGameApiBridge)
        # First verify unsafe confirm is dismissed without spending.
        aborted = http.post(
            f"{h.base_url}/command", json={"command": "specialization_spend", "dry_run": False}, timeout=15
        ).json()
        assert aborted["executed"] is False
        assert aborted["target_path"] == "miner"
        assert aborted["confirm_handled"] == "dismissed"
        assert server.action_log == []

        # Clear unsafe confirm -> spends on miner (since fleeter is already tier 4).
        server.specialization["confirm_text"] = None  # type: ignore[index]
        spent = http.post(
            f"{h.base_url}/command", json={"command": "specialization_spend", "dry_run": False}, timeout=15
        ).json()
        assert spent["executed"] is True
        assert spent["validated"] is True
        assert spent["target_path"] == "miner"
        assert spent["before_tier"] == 1 and spent["after_tier"] == 2
        dash_spec = get_specialization_dashboard_status(h.bridge.ctx)
        assert dash_spec["tiers"]["miner"] == 2
        assert dash_spec["free_points"] == 0


@pytest.mark.usefixtures("pg_dsn")
def test_ai_planner_mode_emits_p1_specialization_spend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPACEINVASION_SPECIALIZATION", "fleeter,miner")
    with ExitStack() as stack:
        h, _server, _clock, http = _boot_spec_harness(
            stack,
            specialization={"tiers": {"miner": 0, "fleeter": 2, "researcher": 0, "alien": 0}, "earned_milestones": 3},
            planner_mode="ai_planner",
        )
        assert isinstance(h.bridge, ModularGameApiBridge)
        assert http.get(f"{h.base_url}/state", timeout=15).status_code == 200
        assert h.bridge.ctx.last_state is not None
        hybrid_actions = h.bridge.plan_assembly.plan_hybrid_ai_actions_locked(
            h.bridge.ctx.last_state,
            {"steps": [], "summary": {}},
            h.bridge.ctx.strategy_config,
            record_conflicts=False,
        )
        spec_acts = [a for a in hybrid_actions if a.kind == "SPECIALIZATION_SPEND"]
        assert len(spec_acts) == 1
        assert spec_acts[0].priority == "P1"
        assert spec_acts[0].target_name == "fleeter"
        assert spec_acts[0].target_level == 3
