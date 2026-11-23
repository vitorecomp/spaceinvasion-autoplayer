"""Validation, API bridge, DB audit, and planner-isolation tests for `cancel_research`."""

from __future__ import annotations

from contextlib import ExitStack
import json

import pytest
import requests

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, QueueJob, Resources
from backend.planner.heuristics import plan_actions
from backend.runtime.api.handlers import build_command_registry
from backend.runtime.api.handlers._exec_build import CancelResearchParams
from backend.runtime.api.validation import ApiRequestError, coerce_params
from tests.e2e.harness import E2ETestHarness, FakeClock, FakeSpaceInvasionServer
from tests.goldens.api_scenario import FrozenClock, build_config
from tests.goldens.scenarios import GOLDEN_EPOCH


def test_cancel_research_validation_defaults_dry_run_true() -> None:
    registry = build_command_registry()
    spec = registry.get("cancel_research")
    assert spec is not None
    assert spec.needs_browser is True
    assert spec.mutates is True
    assert spec.params_type is CancelResearchParams

    parsed = coerce_params(CancelResearchParams, {"research_id": 1, "level": 14})
    assert parsed.research_id == 1
    assert parsed.level == 14
    assert parsed.dry_run is True

    parsed_live = coerce_params(CancelResearchParams, {"research_id": 1, "level": 14, "dry_run": False})
    assert parsed_live.dry_run is False


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"research_id": 1},
        {"level": 14},
        {"research_id": 0, "level": 14},
        {"research_id": 1, "level": 0},
        {"research_id": True, "level": 14},
        {"research_id": 1, "level": False},
        {"research_id": "not-an-int", "level": 14},
        {"research_id": 1, "level": 1.5},
        {"research_id": 1, "level": 14, "dry_run": "false"},
    ],
)
def test_cancel_research_validation_rejects_bad_params(payload: dict[str, object]) -> None:
    with pytest.raises(ApiRequestError):
        coerce_params(CancelResearchParams, payload)


def _boot_cancel_harness(
    stack: ExitStack,
    *,
    running_research: dict[str, object] | None,
    abort_confirm_mode: str = "confirm",
    abort_handler_js: dict[str, object] | None = None,
    top_show_confirm: bool = False,
    top_abort_layer_html: str | None = None,
    active_planet_id: int = 100,
) -> tuple[E2ETestHarness, FakeSpaceInvasionServer, requests.Session]:
    clock: FakeClock = FrozenClock(GOLDEN_EPOCH)
    planets = {
        100: {
            "planet_id": 100,
            "name": "Home Prime",
            "coords": "02:380:04",
            "planet_type": "normal",
            "temperature": 25,
            "fields_max": 230,
            "resources": [10_000, 10_000, 10_000, 10_000],
            "storage": [100_000, 100_000, 100_000, 100_000],
            "energy": {"produced": 500, "used": 200},
            "buildings": {"b1": 10, "b8": 5},
            "ships": {},
            "defense": {},
            "building_queue": [],
        },
        200: {
            "planet_id": 200,
            "name": "#PP Planet",
            "coords": "02:380:12",
            "planet_type": "normal",
            "temperature": 15,
            "fields_max": 280,
            "resources": [10_000, 10_000, 10_000, 10_000],
            "storage": [100_000, 100_000, 100_000, 100_000],
            "energy": {"produced": 500, "used": 200},
            "buildings": {"b1": 12, "b8": 10},
            "ships": {},
            "defense": {},
            "building_queue": [],
        },
    }
    server = FakeSpaceInvasionServer(
        clock=clock,
        sid="super_secret_api_sid",
        planets=planets,
        active_planet_id=active_planet_id,
        researches={"r1": 13, "r2": 10},
        running_research=running_research,
        abort_confirm_mode=abort_confirm_mode,
        abort_handler_js=abort_handler_js,
        top_show_confirm=top_show_confirm,
        top_abort_layer_html=top_abort_layer_html,
    )
    http = requests.Session()
    http.trust_env = False
    stack.callback(http.close)
    h = stack.enter_context(E2ETestHarness(server=server, clock=clock, config=build_config()))
    return h, server, http


@pytest.mark.usefixtures("pg_dsn")
def test_cancel_research_api_dry_run_default_then_live_cancel_records_history() -> None:
    running = {
        "research_id": 1,
        "name": "Mining technology",
        "level": 14,
        "planet_id": 200,
        "planet_name": "#PP Planet",
        "planet_coords": "02:380:12",
        "remaining": "18:01:22:29",
        "progress": "9%",
        "list_id": 18399581,
    }
    handler_js: dict[str, object] = {
        "where": "top",
        "source": "function handleAbortRequest(k, u) { top.framework.confirm(u + '&sid=super_secret_api_sid'); }",
        "callees": {
            "top.framework.confirm": "function confirm(u) { return '?sid=super_secret_api_sid'; }",
        },
    }
    pre_open_layer = (
        '<div id="si.abortwarn" style="display: block;">'
        '<span id="si.abortwarn-span">Cancel research? '
        '<a href="?sid=super_secret_api_sid" onclick="abortCallback(true)">Yes</a></span></div>'
    )
    with ExitStack() as stack:
        h, server, http = _boot_cancel_harness(
            stack,
            running_research=running,
            abort_handler_js=handler_js,
            top_abort_layer_html=pre_open_layer,
            active_planet_id=100,
        )

        # Reject unknown research_id with HTTP 400.
        bad = http.post(
            f"{h.base_url}/command",
            json={"command": "cancel_research", "research_id": 9999, "level": 1},
            timeout=15.0,
        )
        assert bad.status_code == 400
        assert bad.json()["ok"] is False

        # Warm state with home page showing active research queue.
        warm = http.post(f"{h.base_url}/command", json={"command": "plan", "dry_run": True}, timeout=15.0)
        assert warm.status_code == 200

        # Omitting dry_run defaults to dry_run=True and inspects the running planet read-only.
        dry_resp = http.post(
            f"{h.base_url}/command",
            json={"command": "cancel_research", "research_id": 1, "level": 14},
            timeout=15.0,
        )
        assert dry_resp.status_code == 200
        dry_body = dry_resp.json()
        assert dry_body["ok"] is True
        assert dry_body["command"] == "cancel_research"
        assert dry_body["dry_run"] is True
        assert dry_body["executed"] is False
        assert dry_body["validated"] is True
        assert dry_body["has_cancel_anchor"] is True
        assert dry_body["cancel_text"] == "Cancel"
        assert "javascript:handleAbortRequest(" in str(dry_body["cancel_href"])
        assert "sid=REDACTED" in str(dry_body["cancel_href"])
        assert dry_body["abort_handler_where"] == "top"
        assert "handleAbortRequest" in str(dry_body["abort_handler_source"])
        assert "sid=REDACTED" in str(dry_body["abort_handler_source"])
        assert "top.framework.confirm" in (dry_body["abort_handler_callees"] or {})
        assert "sid=REDACTED" in str(dry_body["abort_handler_callees"]["top.framework.confirm"])
        assert dry_body["abort_layer_visible"] is True
        assert 'id="si.abortwarn"' in str(dry_body["abort_layer_html"])
        assert "sid=REDACTED" in str(dry_body["abort_layer_html"])
        assert "super_secret_api_sid" not in json.dumps(dry_body)
        assert server.running_research is not None
        assert server.action_log == []

        # Live execution cancels, records CANCEL_RESEARCH in action_history, and refreshes state.
        live_resp = http.post(
            f"{h.base_url}/command",
            json={"command": "cancel_research", "research_id": 1, "level": 14, "dry_run": False},
            timeout=15.0,
        )
        assert live_resp.status_code == 200
        live_body = live_resp.json()
        assert live_body["ok"] is True
        assert live_body["dry_run"] is False
        assert live_body["executed"] is True
        assert live_body["validated"] is True
        assert live_body["action"]["kind"] == "CANCEL_RESEARCH"
        assert live_body["inspection"]["confirmation_kind"] == "js_confirm"
        assert server.running_research is None
        assert all(q.get("category") != "research" for q in (live_body.get("state") or {}).get("active_queues") or [])
        assert "super_secret_api_sid" not in json.dumps(live_body)

        # Verify action_history DB ledger recorded kind=CANCEL_RESEARCH.
        db = h.bridge.ctx.db
        assert db is not None
        hist = db.get_recent_actions(limit=20)
        live_rows = [r for r in hist if r.get("kind") == "CANCEL_RESEARCH" and r.get("executed")]
        assert len(live_rows) == 1
        assert live_rows[0]["command"] == "cancel_research"
        assert not live_rows[0]["dry_run"]
        assert "super_secret_api_sid" not in json.dumps(live_rows[0])


@pytest.mark.usefixtures("pg_dsn")
def test_cancel_research_api_antibot_triggers_captcha_pause() -> None:
    running = {
        "research_id": 1,
        "name": "Mining technology",
        "level": 14,
        "planet_id": 200,
    }
    with ExitStack() as stack:
        h, server, http = _boot_cancel_harness(stack, running_research=running, active_planet_id=200)
        http.post(f"{h.base_url}/command", json={"command": "plan", "dry_run": True}, timeout=15.0)
        server.inject_antibot = "turnstile"
        server.inject_antibot_on_action = "internalResearch"

        resp = http.post(
            f"{h.base_url}/command",
            json={"command": "cancel_research", "research_id": 1, "level": 14},
            timeout=15.0,
        )
        assert resp.status_code != 200
        bot_status = http.get(f"{h.base_url}/bot_status", timeout=5.0).json()
        assert bot_status["captcha_blocked"] is True
        assert bot_status["paused"] is True


def test_planners_never_emit_cancel_research() -> None:
    state = GameState(
        timestamp=1_700_000_000.0,
        universe_id=31,
        user_id=103603,
        nickname="ventkx86",
        active_planet_id=200,
        planets=(
            PlanetState(
                planet_id=200,
                name="#PP Planet",
                coords="02:380:12",
                planet_type="normal",
                temperature=15,
                fields_used=60,
                fields_max=280,
                resources=Resources(pig_iron=50_000, metal=50_000, kryptonite=50_000, spice=50_000),
                storage=Resources(pig_iron=100_000, metal=100_000, kryptonite=100_000, spice=100_000),
                energy=EnergyBalance(produced=500, used=200),
                buildings={"b1": 10, "b2": 10, "b3": 10, "b4": 10, "b5": 10, "b8": 10},
            ),
        ),
        researches={"r1": 13},
        active_queues=(
            QueueJob(
                category="research",
                name="Mining technology (Level 14)",
                origin_coords="02:380:12",
                remaining_text="19:16:00:00",
                remaining_seconds=1_700_000.0,
            ),
        ),
    )
    actions = plan_actions(state, config=StrategyConfig())
    assert all(act.kind != "CANCEL_RESEARCH" for act in actions)
