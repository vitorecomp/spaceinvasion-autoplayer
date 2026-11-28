"""Runtime HTTP API, DB ledger, page-ledger, antibot, and planner-isolation tests for alien commands."""

from __future__ import annotations

from contextlib import ExitStack
import json

import pytest
import requests

from backend.core.config import StrategyConfig
from backend.core.page_purpose import PAGE_LEDGER
from backend.parsing.models import EnergyBalance, GameState, PlanetState, Resources
from backend.planner.ai.runner import run_ai_planner
from backend.planner.heuristics import plan_actions
from backend.runtime.api.handlers._exec_alien import AlienExploreParams, AlienWaveSetupParams
from backend.runtime.api.handlers._exec_alien_attack import AlienAttackParams, AlienScanParams
from backend.runtime.api.validation import ApiRequestError, coerce_params
from tests.e2e.harness import E2ETestHarness, FakeClock, FakeSpaceInvasionServer
from tests.goldens.api_scenario import FrozenClock, build_config
from tests.goldens.scenarios import GOLDEN_EPOCH


def _boot_alien_harness(
    stack: ExitStack,
    *,
    sid: str = "super_secret_alien_sid",
) -> tuple[E2ETestHarness, FakeSpaceInvasionServer, requests.Session]:
    clock: FakeClock = FrozenClock(GOLDEN_EPOCH)
    planets = {
        200: {
            "planet_id": 200,
            "name": "Alien Prime",
            "coords": "02:380:12",
            "planet_type": "normal",
            "temperature": 15,
            "fields_max": 280,
            "resources": [10_000, 10_000, 10_000, 10_000],
            "storage": [100_000, 100_000, 100_000, 100_000],
            "energy": {"produced": 500, "used": 200},
            "buildings": {"b1": 12, "b8": 10},
            "ships": {"s1": 47, "s2": 104, "s4": 145},
            "defense": {},
            "building_queue": [],
        }
    }
    server = FakeSpaceInvasionServer(clock=clock, sid=sid, planets=planets, active_planet_id=200)
    http = requests.Session()
    http.trust_env = False
    stack.callback(http.close)
    h = stack.enter_context(E2ETestHarness(server=server, clock=clock, config=build_config()))
    return (h, server, http)


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"ships": "bad"},
        {"ships": []},
    ],
)
def test_alien_wave_setup_params_rejects_bad_shape(payload: dict[str, object]) -> None:
    with pytest.raises(ApiRequestError):
        coerce_params(AlienWaveSetupParams, payload)


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"page": "internalBuildings"},
        {"page": "internalAlien", "href_contains": ""},
        {"page": "internalAlien", "form_id": ""},
    ],
)
def test_alien_explore_params_rejects_bad_shape(payload: dict[str, object]) -> None:
    with pytest.raises(ApiRequestError):
        coerce_params(AlienExploreParams, payload)


@pytest.mark.usefixtures("pg_dsn")
def test_alien_api_validation_and_dry_run_defaults_and_live_execution() -> None:
    with ExitStack() as stack:
        h, server, http = _boot_alien_harness(stack)
        # Prime cached state once so alien commands don't need an initial overview fetch.
        assert (
            http.post(f"{h.base_url}/command", json={"command": "plan", "refresh": True}, timeout=15.0).status_code
            == 200
        )

        # Handler validation rejects bad inputs with HTTP 400 before touching browser.
        views_before_400 = len(server.page_view_log)
        for bad_req in (
            {"command": "alien_wave_setup", "ships": {"0": 1}},
            {"command": "alien_wave_setup", "ships": {"1": -1}},
            {"command": "alien_wave_setup", "ships": {"1": True}},
            {"command": "alien_explore", "page": "internalAlien", "href_contains": "a", "form_id": "b"},
            {"command": "alien_explore", "page": "internalAlien", "fields": {"x": "1"}},
            {"command": "alien_explore", "page": "internalAlien", "form_id": "fleet-create", "fields": {"sid": "bad"}},
            {"command": "alien_explore", "page": "internalAlien", "dry_run": False},
        ):
            r400 = http.post(f"{h.base_url}/command", json=bad_req, timeout=10.0)
            assert r400.status_code == 400
        assert len(server.page_view_log) == views_before_400

        # 1) alien_wave_setup defaults to dry_run=True and tags PAGE_LEDGER purpose="alien".
        ledger_before = float(PAGE_LEDGER.snapshot()["by_purpose"].get("alien", 0.0))
        r_dry = http.post(
            f"{h.base_url}/command",
            json={"command": "alien_wave_setup", "ships": {"1": 10, "4": 2}},
            timeout=15.0,
        )
        assert r_dry.status_code == 200
        dry_body = r_dry.json()
        assert dry_body["ok"] is True
        assert dry_body["dry_run"] is True
        assert dry_body["executed"] is False
        assert dry_body["validated"] is True
        assert dry_body["planned_counts"] == {"1": 10, "4": 2}
        assert dry_body["total_power"] == 120
        assert dry_body["total_cargo_room"] == 60120
        assert dry_body["unused_power"] == 10048.0
        assert isinstance(dry_body["unused_power"], float)
        assert dry_body["parsed"]["mypower"] == 10168.0
        assert isinstance(dry_body["parsed"]["mypower"], float)
        assert dry_body["parsed"]["current_fleet_strength_text"] == "0"
        assert dry_body["parsed"]["available_fleet_strength_text"] == "10.168"
        assert server.alien_fleet_assembled is False
        assert float(PAGE_LEDGER.snapshot()["by_purpose"].get("alien", 0.0)) == ledger_before + 1.0

        # 2) alien_explore defaults to dry_run=True, tags "alien", redacts sid, marks shop refused.
        r_exp_dry = http.post(
            f"{h.base_url}/command",
            json={"command": "alien_explore", "page": "internalAlien", "href_contains": "internalAlienScan"},
            timeout=15.0,
        )
        assert r_exp_dry.status_code == 200
        exp_dry = r_exp_dry.json()
        assert exp_dry["ok"] is True
        assert exp_dry["dry_run"] is True
        assert exp_dry["matched_count"] == 1
        assert "super_secret_alien_sid" not in json.dumps(exp_dry)
        assert float(PAGE_LEDGER.snapshot()["by_purpose"].get("alien", 0.0)) == ledger_before + 2.0

        # 3) alien_explore live click navigates cleanly and returns redacted HTML + text under "alien".
        r_exp_live = http.post(
            f"{h.base_url}/command",
            json={
                "command": "alien_explore",
                "page": "internalAlien",
                "href_contains": "internalAlienScan",
                "dry_run": False,
            },
            timeout=15.0,
        )
        assert r_exp_live.status_code == 200
        exp_live = r_exp_live.json()
        assert exp_live["ok"] is True
        assert exp_live["executed"] is True
        assert "Alien Scanner" in exp_live["page_text"]
        assert "super_secret_alien_sid" not in json.dumps(exp_live)
        assert float(PAGE_LEDGER.snapshot()["by_purpose"].get("alien", 0.0)) == ledger_before + 4.0

        # 4) alien_wave_setup live run composes fleet, skips redundant internalHome reload, records ALIEN_WAVE_SETUP.
        views_before_setup = len(server.page_view_log)
        r_live = http.post(
            f"{h.base_url}/command",
            json={"command": "alien_wave_setup", "ships": {"1": 10, "4": 2}, "dry_run": False},
            timeout=15.0,
        )
        assert r_live.status_code == 200
        live_body = r_live.json()
        assert live_body["ok"] is True
        assert live_body["executed"] is True
        assert live_body["validated"] is True
        assert live_body["action"]["kind"] == "ALIEN_WAVE_SETUP"
        assert live_body["parsed"]["fleet_assembled"] is True
        assert "html" in live_body
        assert "super_secret_alien_sid" not in json.dumps(live_body)
        assert server.alien_fleet_assembled is True
        new_views = server.page_view_log[views_before_setup:]
        assert all(v.get("action") != "internalHome" for v in new_views)
        assert float(PAGE_LEDGER.snapshot()["by_purpose"].get("alien", 0.0)) == ledger_before + 6.0

        db = h.bridge.ctx.db
        assert db is not None
        hist = db.get_recent_actions(limit=20)
        alien_rows = [r for r in hist if r.get("kind") == "ALIEN_WAVE_SETUP" and r.get("executed")]
        assert len(alien_rows) == 1
        assert alien_rows[0]["command"] == "alien_wave_setup"
        assert not alien_rows[0]["dry_run"]
        assert "super_secret_alien_sid" not in json.dumps(alien_rows[0])


@pytest.mark.usefixtures("pg_dsn")
def test_alien_commands_respect_antibot_captcha_pause() -> None:
    with ExitStack() as stack:
        h, server, http = _boot_alien_harness(stack)
        http.post(f"{h.base_url}/command", json={"command": "plan", "dry_run": True}, timeout=15.0)
        server.inject_antibot = "turnstile"
        server.inject_antibot_on_action = "internalAlien"

        resp = http.post(
            f"{h.base_url}/command",
            json={"command": "alien_explore", "page": "internalAlien", "dry_run": True},
            timeout=15.0,
        )
        assert resp.status_code != 200
        bot_status = http.get(f"{h.base_url}/bot_status", timeout=5.0).json()
        assert bot_status["captcha_blocked"] is True
        assert bot_status["paused"] is True


def test_planners_never_emit_alien_actions() -> None:
    state = GameState(
        timestamp=1_700_000_000.0,
        universe_id=31,
        user_id=103603,
        nickname="tester",
        active_planet_id=200,
        planets=(
            PlanetState(
                planet_id=200,
                name="Prime",
                coords="02:380:12",
                planet_type="normal",
                temperature=15,
                fields_used=60,
                fields_max=280,
                resources=Resources(pig_iron=50_000, metal=50_000, kryptonite=50_000, spice=50_000),
                storage=Resources(pig_iron=100_000, metal=100_000, kryptonite=100_000, spice=100_000),
                energy=EnergyBalance(produced=500, used=200),
                buildings={"b1": 10, "b2": 10, "b3": 10, "b4": 10, "b5": 10, "b8": 10},
                ships={"s1": 47, "s4": 145},
            ),
        ),
        researches={"r1": 5, "r2": 4},
    )
    heuristic_actions = plan_actions(state, config=StrategyConfig())
    assert all("ALIEN" not in act.kind for act in heuristic_actions)

    target_config: dict[str, object] = {
        "schema_version": 1,
        "inputs": {"universe_speedup_factor": 5.0},
        "planned_research_levels": {"r1": 6, "r2": 4},
        "planets": [
            {
                "slot": 1,
                "slot_index": 1,
                "planet_id": 200,
                "coords": "02:380:12",
                "name": "Prime",
                "is_placeholder": False,
                "planet_status": "colonized",
                "is_central_planet": True,
                "pays_for_research": True,
                "temperature": 15,
                "temperature_c": 15,
                "fields_max": 280,
                "buildings": [
                    {"key": "b1", "target_level": 12},
                    {"key": "b5", "target_level": 12},
                    {"key": "b8", "target_level": 10},
                ],
            }
        ],
    }
    ai_plan = run_ai_planner(state, target_config, params={"reward_weeks": 1, "ga_generations": 0})
    steps = ai_plan.get("steps")
    assert isinstance(steps, list)
    assert len(steps) > 0
    for step in steps:
        if isinstance(step, dict):
            assert "ALIEN" not in str(step.get("kind", "")).upper()


@pytest.mark.parametrize("payload", [{"galaxy": 0, "system": 1}, {"galaxy": 1, "system": 0}, {"galaxy": 1}])
def test_alien_attack_params_rejects_bad_coords(payload: dict[str, object]) -> None:
    coerce_params(AlienScanParams, {})
    with pytest.raises(ApiRequestError):
        coerce_params(AlienAttackParams, payload)


@pytest.mark.usefixtures("pg_dsn")
def test_alien_scan_and_attack_api_end_to_end() -> None:
    with ExitStack() as stack:
        h, server, http = _boot_alien_harness(stack)
        server.alien_fleet_assembled = True
        assert (
            http.post(f"{h.base_url}/command", json={"command": "plan", "refresh": True}, timeout=15.0).status_code
            == 200
        )

        for bad in (
            {"command": "alien_attack", "galaxy": 2, "system": 380, "ships": {"0": 1}},
            {"command": "alien_attack", "galaxy": 2, "system": 380, "ships": {"4": 0}},
        ):
            assert http.post(f"{h.base_url}/command", json=bad, timeout=10.0).status_code == 400

        ledger_before = float(PAGE_LEDGER.snapshot()["by_purpose"].get("alien", 0.0))
        r_scan = http.post(f"{h.base_url}/command", json={"command": "alien_scan"}, timeout=15.0)
        assert r_scan.status_code == 200
        scan = r_scan.json()
        assert scan["ok"] is True and scan["hole_count"] == 2
        assert scan["alien"]["attacks_used"] == 0 and scan["alien"]["spice_limit"] == 500_000
        assert float(PAGE_LEDGER.snapshot()["by_purpose"].get("alien", 0.0)) == ledger_before + 2.0

        r_dry = http.post(
            f"{h.base_url}/command", json={"command": "alien_attack", "galaxy": 2, "system": 380}, timeout=15.0
        )
        assert r_dry.status_code == 200
        dry = r_dry.json()
        assert dry["dry_run"] is True and dry["validated"] is True and dry["executed"] is False
        assert dry["origin_planet_id"] == 200
        assert dry["hole_level"] == 0
        assert dry["hole_keys"] == ["al", "att", "g", "id", "l", "r", "s", "t"]
        assert dry["issue"] is True
        assert "hole_level=0" in dry["message"] and "issue=True" in dry["message"]
        assert dry["alien_status"]["blocked_classes"] == {}
        assert dry["expected_rewards"] == {"spice": 100_000, "emblems": 5, "other": {}}
        assert server.launched_fleets == []

        # Cached fleet slots busy: dry_run still inspects hole and sets slot_free=False.
        h.bridge.ctx.fleet_slot_cooldown_until[200] = 1e18
        r_busy_dry = http.post(
            f"{h.base_url}/command", json={"command": "alien_attack", "galaxy": 2, "system": 380}, timeout=15.0
        )
        assert r_busy_dry.status_code == 200
        busy_dry = r_busy_dry.json()
        assert (
            busy_dry["validated"] is True
            and busy_dry["slot_free"] is False
            and busy_dry["expected_rewards"]["spice"] > 0
        )

        # dry_run=False checks live internalFleet: unconfirmed slot banner refuses cleanly.
        r_busy_live = http.post(
            f"{h.base_url}/command",
            json={"command": "alien_attack", "galaxy": 2, "system": 380, "dry_run": False},
            timeout=15.0,
        )
        assert r_busy_live.status_code == 200
        busy_live = r_busy_live.json()
        assert (
            busy_live["validated"] is False
            and busy_live["slot_free"] is False
            and "free fleet slot" in busy_live["message"]
        )

        # Live internalFleet with free non-reserved slot (3 total, 1 filled, 1 reserved) clears cooldown and launches.
        orig_render = server._render_fleet_step1_html
        server._render_fleet_step1_html = (  # type: ignore[method-assign]
            lambda ap, sq_amp: orig_render(ap, sq_amp).replace(
                "</body>",
                "<div>Fleet bases (available: 3, filled: 1) Only flights from here: [02:380:12]</div></body>",
            )
        )
        try:
            r_live = http.post(
                f"{h.base_url}/command",
                json={"command": "alien_attack", "galaxy": 2, "system": 380, "dry_run": False},
                timeout=15.0,
            )
        finally:
            server._render_fleet_step1_html = orig_render  # type: ignore[method-assign]
        assert r_live.status_code == 200
        live = r_live.json()
        assert (
            live["validated"] is True
            and live["executed"] is True
            and live["slot_free"] is True
            and live["action"]["kind"] == "ALIEN_ATTACK"
            and live["action"]["target_id"] == 9001
            and 200 not in h.bridge.ctx.fleet_slot_cooldown_until
        )
        assert len(server.launched_fleets) == 1

        db = h.bridge.ctx.db
        assert db is not None
        rows = [r for r in db.get_recent_actions(limit=20) if r.get("kind") == "ALIEN_ATTACK" and r.get("executed")]
        assert len(rows) == 1
        with db._store.repositories() as repos:
            full_rows = [
                r for r in repos.telemetry.list_recent_actions(limit=20) if r.kind == "ALIEN_ATTACK" and r.executed
            ]
        assert len(full_rows) == 1 and full_rows[0].target_id == 9001
        insp = (json.loads(full_rows[0].details_json or "{}").get("inspection")) or {}
        assert insp.get("planned_ships") == live["planned_ships"]
        assert insp.get("expected_rewards") == {"spice": 100_000, "emblems": 5, "other": {}}

        # Wait timer expiry before antibot test: confirm alien_scan + alien_attack also respect antibot pause.
        server.inject_antibot = "turnstile"
        r_anti = http.post(f"{h.base_url}/command", json={"command": "alien_scan"}, timeout=15.0)
        assert r_anti.status_code != 200
        assert http.get(f"{h.base_url}/bot_status", timeout=5.0).json()["captcha_blocked"] is True


@pytest.mark.usefixtures("pg_dsn")
def test_alien_attack_missing_hole_exposes_si_diagnostics_over_api() -> None:
    with ExitStack() as stack:
        h, server, http = _boot_alien_harness(stack)
        server.alien_fleet_assembled = True
        assert (
            http.post(f"{h.base_url}/command", json={"command": "plan", "refresh": True}, timeout=15.0).status_code
            == 200
        )
        r_miss = http.post(
            f"{h.base_url}/command", json={"command": "alien_attack", "galaxy": 1, "system": 1}, timeout=15.0
        )
        assert r_miss.status_code == 200
        body = r_miss.json()
        assert body["validated"] is False
        assert body["si_galaxy"] == 1 and body["si_sun"] == 1
        assert body["result_type"] == "object"
        assert body["has_position"] is True and body["has_start_time"] is True
        assert body["hole_type"] == "boolean"
        assert body["hole_keys"] == []
        assert body["si_hole_json"] == "false" and body["result_hole_json"] == "false"
        assert body["result_keys"] == ["position", "planets", "my", "sun"]
        assert body["hole_container_displayed"] is False
        assert "si.galaxy=1" in body["message"] and "typeof si.result='object'" in body["message"]


@pytest.mark.usefixtures("pg_dsn")
def test_alien_wave_setup_refused_before_probe_and_when_all_blocked() -> None:
    from backend.core.alien_probe import apply_alien_class_verdict_to_status
    from backend.core.alien_status import normalize_alien_status
    from backend.runtime.bridge._alien_status import save_alien_status

    with ExitStack() as stack:
        h, server, http = _boot_alien_harness(stack)
        assert (
            http.post(f"{h.base_url}/command", json={"command": "plan", "refresh": True}, timeout=15.0).status_code
            == 200
        )

        unprobed = normalize_alien_status(
            {
                "window": "2026-11-20 => 2026-11-26",
                "time_left": "02:00:00:00",
                "time_left_seconds": 172_800,
                "wave_active": True,
                "fleet_assembled": False,
                "holes": [{"hole_id": 1, "galaxy": 2, "system": 378, "level_class": 1, "required_power": 500}],
            },
            now_ts=GOLDEN_EPOCH,
        )
        save_alien_status(h.bridge.ctx, unprobed, now_ts=GOLDEN_EPOCH)

        views_before = len(server.page_view_log)
        r_unprobed = http.post(
            f"{h.base_url}/command",
            json={"command": "alien_wave_setup", "ships": {"1": 5}, "dry_run": False},
            timeout=15.0,
        )
        assert r_unprobed.status_code == 200
        b_unprobed = r_unprobed.json()
        assert b_unprobed["validated"] is False and b_unprobed["executed"] is False
        assert "not probed yet" in b_unprobed["message"]
        assert len(server.page_view_log) == views_before

        blocked = apply_alien_class_verdict_to_status(
            unprobed, level_class=1, verdict="blocked_zone", issue="incorrect attack zone!", now_ts=GOLDEN_EPOCH
        )
        save_alien_status(h.bridge.ctx, blocked, now_ts=GOLDEN_EPOCH)
        r_blk = http.post(
            f"{h.base_url}/command",
            json={"command": "alien_wave_setup", "ships": {"1": 5}, "dry_run": True},
            timeout=15.0,
        )
        assert r_blk.status_code == 200
        b_blk = r_blk.json()
        assert b_blk["validated"] is False and b_blk["executed"] is False
        assert "no attackable black hole class" in b_blk["message"]
        assert len(server.page_view_log) == views_before

        ok_st = apply_alien_class_verdict_to_status(
            unprobed, level_class=1, verdict="ok", issue=True, now_ts=GOLDEN_EPOCH
        )
        save_alien_status(h.bridge.ctx, ok_st, now_ts=GOLDEN_EPOCH)
        r_ok = http.post(
            f"{h.base_url}/command",
            json={"command": "alien_wave_setup", "ships": {"1": 5}, "dry_run": True},
            timeout=15.0,
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["validated"] is True
