"""Runtime, Europe/Berlin daily sync, charge-rate ETA, safety guards, and DB telemetry tests for Teleporter."""

from __future__ import annotations

from contextlib import ExitStack
from datetime import datetime
import json
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import requests

from backend.core.config import StrategyConfig
from backend.core.teleporter_status import (
    apply_teleporter_jump_delta,
    apply_teleporter_observation,
    build_teleporter_status_payload,
    is_teleporter_planet_due,
)
from backend.runtime.api.handlers import build_command_registry
from backend.runtime.api.validation import ApiRequestError
from tests.e2e.harness import E2ETestHarness, FakeSpaceInvasionServer
from tests.goldens.api_scenario import FORGE_ID, HOME_ID, OUTPOST_ID, FrozenClock
from tests.goldens.scenarios import GOLDEN_EPOCH

_BERLIN = ZoneInfo("Europe/Berlin")


def _berlin_ts(year: int, month: int, day: int, hour: int, minute: int = 0) -> float:
    return datetime(year, month, day, hour, minute, tzinfo=_BERLIN).timestamp()


def test_teleporter_berlin_daily_post_build_and_charge_rate_without_negative_drop() -> None:
    t_day1_morning = _berlin_ts(2026, 11, 24, 10, 0)
    t_day1_noon = _berlin_ts(2026, 11, 24, 14, 0)  # +4 hours
    t_day1_night = _berlin_ts(2026, 11, 24, 23, 55)
    t_day2_early = _berlin_ts(2026, 11, 25, 0, 10)  # Next Berlin day!

    # 1. Never due when b18 < 1; immediately due when construction finishes (b18 >= 1).
    assert is_teleporter_planet_due(None, current_level=0, now_ts=t_day1_morning) is False
    assert is_teleporter_planet_due(None, current_level=1, now_ts=t_day1_morning) is True

    # 2. Reading 1 -> no rate yet; same Berlin day -> not due unless level increased.
    e1 = apply_teleporter_observation(
        None,
        planet_id=HOME_ID,
        coords="03:120:07",
        name="Hub",
        level=1,
        particles_current=10_000,
        particles_max=50_000,
        portal_active=False,
        portal_countdown_seconds=None,
        portal_countdown_text=None,
        charge_rate_text=None,
        surplus_energy=1000,
        urplasma_detected=False,
        now_ts=t_day1_morning,
    )
    assert e1["particles_per_hour"] is None
    assert e1["hours_to_50k"] is None
    assert is_teleporter_planet_due(e1, current_level=1, now_ts=t_day1_night) is False
    assert is_teleporter_planet_due(e1, current_level=2, now_ts=t_day1_night) is True  # build finished!
    assert is_teleporter_planet_due(e1, current_level=1, now_ts=t_day2_early) is True  # Berlin day rolled!

    # 3. Reading 2 (+4h, +8,000 particles -> 2,000/h, 32,000 remaining -> 16.0h to 50k).
    e2 = apply_teleporter_observation(
        e1,
        planet_id=HOME_ID,
        coords="03:120:07",
        name="Hub",
        level=1,
        particles_current=18_000,
        particles_max=50_000,
        portal_active=False,
        portal_countdown_seconds=None,
        portal_countdown_text=None,
        charge_rate_text=None,
        surplus_energy=1000,
        urplasma_detected=False,
        now_ts=t_day1_noon,
    )
    assert e2["particles_per_hour"] == pytest.approx(2000.0)
    assert e2["hours_to_50k"] == pytest.approx(16.0)

    # 4. Reading >= 50,000 -> hours_to_50k == 0.0; post-jump drop resets cleanly with NO negative rate!
    e3 = apply_teleporter_jump_delta(
        e2,
        planet_id=HOME_ID,
        coords="03:120:07",
        name="Hub",
        level=1,
        particles_before=55_000,
        particles_after=5_000,
        particles_max=50_000,
        now_ts=t_day2_early,
    )
    assert e3["particles_current"] == 5_000
    assert e3["particles_per_hour"] is None
    assert e3["hours_to_50k"] is None
    assert e3["last_jump_particles_before"] == 55_000
    assert e3["last_jump_particles_after"] == 5_000

    # Also test unlogged particle drop via regular observation -> never emits negative rate!
    e_drop = apply_teleporter_observation(
        e2,
        planet_id=HOME_ID,
        coords="03:120:07",
        name="Hub",
        level=1,
        particles_current=2_000,
        particles_max=50_000,
        portal_active=False,
        portal_countdown_seconds=None,
        portal_countdown_text=None,
        charge_rate_text=None,
        surplus_energy=1000,
        urplasma_detected=False,
        now_ts=t_day2_early,
    )
    assert e_drop["particles_per_hour"] is None

    payload = build_teleporter_status_payload({"planets": {str(HOME_ID): e2}}, now_ts=t_day1_noon)
    assert payload["total_built"] == 1
    assert payload["planets"][str(HOME_ID)]["particles_per_hour"] == pytest.approx(2000.0)


def test_teleporter_command_registry_defaults_and_param_specs() -> None:
    registry = build_command_registry()
    insp_spec = next(s for s in registry.specs() if s.name == "teleporter_inspect")
    jump_spec = next(s for s in registry.specs() if s.name == "teleporter_jump")
    assert insp_spec.needs_browser and insp_spec.mutates
    assert jump_spec.needs_browser and jump_spec.mutates
    with pytest.raises(ApiRequestError):
        registry.dispatch(
            object(), {"command": "teleporter_jump", "from_planet_id": 1, "to_planet_id": 1, "ships": {"s1": 1}}
        )  # type: ignore[arg-type]
    with pytest.raises(ApiRequestError):
        registry.dispatch(object(), {"command": "teleporter_jump", "from_planet_id": 1, "to_planet_id": 2, "ships": {}})  # type: ignore[arg-type]
    with pytest.raises(ApiRequestError):
        registry.dispatch(
            object(), {"command": "teleporter_jump", "from_planet_id": 1, "to_planet_id": 2, "ships": {"s9": 1}}
        )  # type: ignore[arg-type]
    with pytest.raises(ApiRequestError):
        registry.dispatch(
            object(),  # type: ignore[arg-type]
            {
                "command": "teleporter_jump",
                "from_planet_id": 1,
                "to_planet_id": 2,
                "ships": {"s1": 1},
                "cargo": {"invalid": 10},
            },
        )


@pytest.mark.usefixtures("pg_dsn")
def test_teleporter_api_daily_sync_inspect_safety_and_jump_e2e() -> None:
    clock = FrozenClock(GOLDEN_EPOCH)
    planets: dict[int, dict[str, Any]] = {
        HOME_ID: {
            "planet_id": HOME_ID,
            "name": "Hub",
            "coords": "03:120:07",
            "planet_type": "normal",
            "temperature": 20,
            "fields_max": 300,
            "resources": [400_000, 400_000, 400_000, 400_000],
            "storage": [5_000_000, 5_000_000, 5_000_000, 5_000_000],
            "energy": {"produced": 2000, "used": 1000},
            "buildings": {"b1": 20, "b8": 12, "b9": 13, "b17": 2, "b18": 1},
            "ships": {"s1": 10, "s2": 20},
            "defense": {},
            "building_queue": [],
        },
        FORGE_ID: {
            "planet_id": FORGE_ID,
            "name": "Colony",
            "coords": "03:120:08",
            "planet_type": "normal",
            "temperature": 20,
            "fields_max": 300,
            "resources": [100_000, 100_000, 100_000, 100_000],
            "storage": [5_000_000, 5_000_000, 5_000_000, 5_000_000],
            "energy": {"produced": 2000, "used": 1000},
            "buildings": {"b1": 20, "b17": 2, "b18": 1},
            "ships": {"s1": 5},
            "defense": {},
            "building_queue": [],
        },
        OUTPOST_ID: {
            "planet_id": OUTPOST_ID,
            "name": "Rock",
            "coords": "03:120:09",
            "planet_type": "asteroid",
            "temperature": -20,
            "fields_max": 50,
            "resources": [10_000, 10_000, 10_000, 10_000],
            "storage": [500_000, 500_000, 500_000, 500_000],
            "energy": {"produced": 0, "used": 0},
            "buildings": {"b9": 5},
            "ships": {"s1": 5},
            "defense": {},
            "building_queue": [],
        },
    }
    server = FakeSpaceInvasionServer(
        clock=clock,
        sid="super_secret_tp_sid",
        planets=planets,
        active_planet_id=HOME_ID,
        researches={"r14": 6},
    )
    server.enable_teleport_mission = True
    server.teleporter_pages = {
        HOME_ID: {"level": 1, "particles": 30_000, "particles_max": 50_000, "portal_active": False},
        FORGE_ID: {"level": 1, "particles": 60_000, "particles_max": 50_000, "portal_active": True},
    }
    http = requests.Session()
    http.trust_env = False
    cfg = StrategyConfig(allow_multi_planet=True)

    with ExitStack() as stack:
        stack.callback(http.close)
        h = stack.enter_context(E2ETestHarness(server=server, clock=clock, config=cfg))

        # 1. Priming snapshot runs post-build teleporter detail read once for both b18>=1 planets!
        r_plan = http.post(f"{h.base_url}/command", json={"command": "plan", "refresh": True}, timeout=15.0)
        assert r_plan.status_code == 200
        views_after_first = sum(1 for v in server.page_view_log if v["action"] == "internalDetail")
        assert views_after_first == 2

        # Second plan refresh on same Berlin day makes ZERO extra internalDetail reads!
        http.post(f"{h.base_url}/command", json={"command": "plan", "refresh": True}, timeout=15.0)
        assert sum(1 for v in server.page_view_log if v["action"] == "internalDetail") == 2

        http.get(f"{h.base_url}/dashboard?refresh=0", timeout=10.0)
        h.bridge.wait_for_snapshot_rebuild()
        dash = http.get(f"{h.base_url}/dashboard?refresh=0", timeout=10.0).json()
        tp = dash["teleporter"]
        assert tp["total_built"] == 2
        assert tp["planets"][str(HOME_ID)]["particles_current"] == 30_000
        assert tp["planets"][str(FORGE_ID)]["particles_current"] == 60_000
        assert tp["planets"][str(FORGE_ID)]["hours_to_50k"] == 0.0

        # 2. Advance 2h + add 10,000 particles -> second Berlin day reads & computes 5,000/h and 2.0h to 50k.
        clock.advance(86_400.0)
        server.teleporter_pages[HOME_ID]["particles"] = 45_000  # +15,000 in 24h -> 625.0/h!
        http.post(f"{h.base_url}/command", json={"command": "plan", "refresh": True}, timeout=15.0)
        h.bridge.publish_snapshot()
        tp2 = http.get(f"{h.base_url}/dashboard?refresh=0", timeout=10.0).json()["teleporter"]
        assert tp2["planets"][str(HOME_ID)]["particles_per_hour"] == pytest.approx(625.0, abs=0.5)
        assert tp2["planets"][str(HOME_ID)]["hours_to_50k"] == pytest.approx(8.0, abs=0.05)

        # 3. Guarded teleporter_inspect: redacts sid, refuses <50k live activation, refuses Urplasma activation.
        r_insp = http.post(f"{h.base_url}/command", json={"command": "teleporter_inspect", "planet_id": HOME_ID}).json()
        assert r_insp["ok"] is True and r_insp["dry_run"] is True and r_insp["executed"] is False
        assert "super_secret_tp_sid" not in r_insp["html"]
        assert "Loaded particles: 45000 / 50000" in r_insp["page_text"]

        # Live activate with 45,000 (< 50,000) -> REFUSED!
        r_low = http.post(
            f"{h.base_url}/command",
            json={"command": "teleporter_inspect", "planet_id": HOME_ID, "activate": True, "dry_run": False},
        ).json()
        assert r_low["executed"] is False and r_low["validated"] is False
        assert "50000" in r_low["message"]

        # Charge Hub to 60,000, test Urplasma-only guard -> REFUSED!
        server.teleporter_pages[HOME_ID]["particles"] = 60_000
        server.teleporter_pages[HOME_ID]["urplasma_only"] = True
        r_up = http.post(
            f"{h.base_url}/command",
            json={"command": "teleporter_inspect", "planet_id": HOME_ID, "activate": True, "dry_run": False},
        ).json()
        assert r_up["executed"] is False and r_up["validated"] is False
        assert "urplasma" in r_up["message"].lower()
        server.teleporter_pages[HOME_ID]["urplasma_only"] = False

        # 4. teleporter_jump guards: rejects asteroid & capacity overflow; dry-run checks Step 2 Teleport radio.
        r_ast = http.post(
            f"{h.base_url}/command",
            json={
                "command": "teleporter_jump",
                "from_planet_id": HOME_ID,
                "to_planet_id": OUTPOST_ID,
                "ships": {"s1": 2},
            },
        ).json()
        assert r_ast["executed"] is False and r_ast["validated"] is False
        assert "asteroid" in r_ast["message"].lower()

        r_dry_jump = http.post(
            f"{h.base_url}/command",
            json={
                "command": "teleporter_jump",
                "from_planet_id": HOME_ID,
                "to_planet_id": FORGE_ID,
                "ships": {"s2": 2},
                "cargo": {"metal": 10_000, "spice": 5_000},
                "activate_missing": True,
                "dry_run": True,
            },
        ).json()
        assert r_dry_jump["dry_run"] is True and r_dry_jump["executed"] is False and r_dry_jump["validated"] is True, (
            f"dry_jump failed: {r_dry_jump}"
        )
        assert r_dry_jump["inspection"]["teleport_radio_found"] is True
        assert server.launched_fleets == []

        # 5. Live jump with activate_missing=True: activates Hub (>=50k, free), launches Teleport once, records before/after & cargo!
        r_live_jump = http.post(
            f"{h.base_url}/command",
            json={
                "command": "teleporter_jump",
                "from_planet_id": HOME_ID,
                "to_planet_id": FORGE_ID,
                "ships": {"s2": 2},
                "cargo": {"metal": 10_000, "spice": 5_000},
                "activate_missing": True,
                "dry_run": False,
            },
        ).json()
        assert r_live_jump["ok"] is True and r_live_jump["executed"] is True and r_live_jump["dry_run"] is False, (
            f"live_jump failed: {r_live_jump}"
        )
        assert len(server.launched_fleets) == 1
        assert server.launched_fleets[0]["mission"] == "10"
        assert r_live_jump["from_particles_before"] == 60_000
        assert r_live_jump["from_particles_after"] == 10_000
        assert r_live_jump["to_particles_before"] == 60_000
        assert r_live_jump["to_particles_after"] == 10_000
        assert r_live_jump["cargo_moved"]["metal"] == 10_000
        assert r_live_jump["cargo_moved"]["spice"] == 5_000

        # Dashboard teleporter has clean post-jump state with NO negative rate.
        tp_post = r_live_jump["teleporter"]["planets"]
        assert tp_post[str(HOME_ID)]["particles_current"] == 10_000
        assert tp_post[str(HOME_ID)]["particles_per_hour"] is None
        assert tp_post[str(FORGE_ID)]["particles_current"] == 10_000

        # PostgreSQL action_history has TELEPORTER_JUMP with particles before/after + cargo_moved!
        db = h.bridge.ctx.db
        assert db is not None
        with db._store.repositories() as repos:
            hist = repos.telemetry.list_recent_actions(limit=20)
        jump_rows = [r for r in hist if r.kind == "TELEPORTER_JUMP" and not r.dry_run]
        assert len(jump_rows) == 1
        details = json.loads(jump_rows[0].details_json or "{}")
        insp = details.get("inspection", details)
        assert insp["from_particles_before"] == 60_000
        assert insp["from_particles_after"] == 10_000
        assert insp["to_particles_before"] == 60_000
        assert insp["to_particles_after"] == 10_000
        assert insp["cargo_moved"]["metal"] == 10_000
        assert insp["cargo_moved"]["spice"] == 5_000


@pytest.mark.usefixtures("pg_dsn")
def test_teleporter_hybrid_ai_mode_injects_p2_pair_and_keeps_optimizer_zero() -> None:
    clock = FrozenClock(GOLDEN_EPOCH)
    planets: dict[int, dict[str, Any]] = {
        HOME_ID: {
            "planet_id": HOME_ID,
            "name": "Hub",
            "coords": "03:120:07",
            "planet_type": "normal",
            "temperature": 20,
            "fields_max": 300,
            "resources": [2_500_000, 2_500_000, 2_500_000, 1_000_000],
            "storage": [5_000_000, 5_000_000, 5_000_000, 5_000_000],
            "energy": {"produced": 3000, "used": 1000},
            "buildings": {"b1": 20, "b2": 18, "b3": 19, "b4": 15, "b5": 16, "b8": 12, "b9": 13, "b17": 2, "b18": 0},
            "ships": {"s1": 5},
            "defense": {},
            "building_queue": [],
        },
        FORGE_ID: {
            "planet_id": FORGE_ID,
            "name": "Colony",
            "coords": "03:120:08",
            "planet_type": "normal",
            "temperature": 20,
            "fields_max": 300,
            "resources": [2_500_000, 2_500_000, 2_500_000, 1_000_000],
            "storage": [5_000_000, 5_000_000, 5_000_000, 5_000_000],
            "energy": {"produced": 3000, "used": 1000},
            "buildings": {"b1": 20, "b2": 18, "b3": 19, "b4": 15, "b5": 16, "b17": 2, "b18": 0},
            "ships": {"s1": 5},
            "defense": {},
            "building_queue": [],
        },
    }
    server = FakeSpaceInvasionServer(
        clock=clock,
        sid="tp_hybrid_sid",
        planets=planets,
        active_planet_id=HOME_ID,
        researches={"r1": 10, "r2": 10, "r14": 6, "r15": 2},
    )
    http = requests.Session()
    http.trust_env = False
    cfg = StrategyConfig(
        planner_mode="priority",
        teleporter_pair_auto=True,
        allow_multi_planet=True,
        allow_raids=False,
        allow_transport=False,
        allow_shipyard=False,
        auto_throttle_blast_furnace=False,
        max_planets=2,
    )

    with ExitStack() as stack:
        stack.callback(http.close)
        h = stack.enter_context(E2ETestHarness(server=server, clock=clock, config=cfg))

        http.post(f"{h.base_url}/command", json={"command": "ensure_session"}, timeout=15.0)
        http.post(f"{h.base_url}/command", json={"command": "plan", "refresh": True}, timeout=15.0)
        co = http.post(
            f"{h.base_url}/command",
            json={
                "command": "config_optimizer_run",
                "sync": True,
                "auto_replan_ai": False,
                "params": {"catalogue_grid_size": 64, "catalogue_priority_steps": 2, "ga_generations": 0},
            },
            timeout=20.0,
        ).json()
        assert co["ok"] is True, co
        co_res = co.get("result") or {}
        for p_entry in co_res.get("planets", ()):
            if isinstance(p_entry, dict):
                bldgs = p_entry.get("buildings")
                if isinstance(bldgs, dict):
                    assert int(bldgs.get("b18", 0) or 0) == 0

        ai = http.post(
            f"{h.base_url}/command",
            json={
                "command": "ai_planner_run",
                "sync": True,
                "params": {"reward_weeks": 2, "ga_generations": 0},
            },
            timeout=20.0,
        ).json()
        assert ai["ok"] is True, ai
        ai_res = ai.get("result") or {}
        assert not any(
            str(s.get("kind") or "").upper() in ("TELEPORTER_INSPECT", "TELEPORTER_JUMP")
            or str(s.get("key") or "") == "b18"
            for s in ai_res.get("steps", ())
            if isinstance(s, dict)
        )

        plan_resp = http.post(
            f"{h.base_url}/command",
            json={"command": "plan", "planner_mode": "ai_planner", "refresh": True},
            timeout=15.0,
        ).json()
        assert plan_resp["ok"] is True, plan_resp
        assert plan_resp["effective_planner_mode"] == "ai_planner", plan_resp
        actions = plan_resp.get("actions") or []
        b18_acts = [a for a in actions if a.get("kind") == "BUILD" and a.get("target_id") == 18]
        # Hub keeps its 2.5M Metal reserved for P1 Starbase (3M M); only Colony has surplus above P0/P1!
        assert {(a["planet_id"], a["target_level"], a["priority"]) for a in b18_acts} == {
            (FORGE_ID, 1, "P2"),
        }, actions
        assert all(str(a.get("reason") or "").startswith("Teleporter experiment:") for a in b18_acts)
        assert not any(a.get("kind") in ("TELEPORTER_INSPECT", "TELEPORTER_JUMP") for a in actions)

        # Once Hub has surplus above P1 Starbase reserve, hybrid AI mode emits the full P2 pair!
        server.planets[HOME_ID]["resources"] = [4_000_000, 4_000_000, 4_000_000, 1_500_000]
        plan_resp2 = http.post(
            f"{h.base_url}/command",
            json={"command": "plan", "planner_mode": "ai_planner", "refresh": True},
            timeout=15.0,
        ).json()
        assert plan_resp2["ok"] is True, plan_resp2
        actions2 = plan_resp2.get("actions") or []
        b18_acts2 = [a for a in actions2 if a.get("kind") == "BUILD" and a.get("target_id") == 18]
        assert {(a["planet_id"], a["target_level"], a["priority"]) for a in b18_acts2} == {
            (HOME_ID, 1, "P2"),
            (FORGE_ID, 1, "P2"),
        }, actions2
        assert all(str(a.get("reason") or "").startswith("Teleporter experiment:") for a in b18_acts2)
        assert not any(a.get("kind") in ("TELEPORTER_INSPECT", "TELEPORTER_JUMP") for a in actions2)
