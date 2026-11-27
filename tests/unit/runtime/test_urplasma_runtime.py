"""Runtime HTTP/bridge tests for `/command research` id=16, busy-only ledger, config reset, and `/dashboard`."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
import requests

from backend.core.model import EnergyBalance, GameState, PlanetState, QueueJob, Resources
from backend.runtime.bridge.urplasma_status import (
    get_urplasma_dashboard_status,
    get_urplasma_lab_ledger_input,
    record_urplasma_balance,
    sync_urplasma_from_snapshot,
)
from tests.e2e.harness import E2ETestHarness, FakeSpaceInvasionServer
from tests.goldens.api_scenario import FrozenClock, build_config
from tests.goldens.scenarios import GOLDEN_EPOCH

_BASE_TS = datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc).timestamp()


@pytest.mark.usefixtures("pg_dsn")
def test_command_research_id_16_and_ledger_and_config_reset() -> None:
    clock = FrozenClock(GOLDEN_EPOCH)
    fake_planets = {
        100: {
            "planet_id": 100,
            "name": "Hub",
            "coords": "02:380:12",
            "planet_type": "normal",
            "temperature": 20,
            "fields_max": 260,
            "resources": [10_000, 10_000, 10_000, 10_000],
            "storage": [500_000, 500_000, 500_000, 500_000],
            "energy": {"produced": 500, "used": 200},
            "buildings": {"b1": 10, "b2": 10, "b3": 10, "b4": 10, "b5": 5, "b8": 12},
            "ships": {},
            "defense": {},
        }
    }
    offers = [
        {
            "research_id": 1,
            "name": "Mining technology",
            "target_level": 14,
            "cost": [8_192_000, 0, 4_096_000, 0],
            "can_research": False,
            "status_text": "Not enough resources",
        },
        {
            "research_id": 16,
            "name": "Urplasma-extraction",
            "target_level": 3,
            "cost": [0, 0, 0, 0],
            "can_research": True,
        },
    ]
    server = FakeSpaceInvasionServer(
        planets=fake_planets, clock=clock, researches={"r1": 13, "r16": 2}, research_offers=offers
    )
    http = requests.Session()
    http.trust_env = False
    try:
        with E2ETestHarness(server=server, config=build_config(), clock=clock) as h:
            # 1) Warm state and test /command research id=16 dry_run + alias + live.
            res_dry = http.post(
                f"{h.base_url}/command",
                json={"command": "research", "research_id": 16, "planet_id": 100, "dry_run": True},
                timeout=15.0,
            )
            assert res_dry.status_code == 200
            dry_b = res_dry.json()
            assert dry_b["ok"] is True and dry_b["dry_run"] is True and dry_b["executed"] is False
            assert dry_b["action"]["target_id"] == 16
            assert dry_b["action"]["cost"] == {"pig_iron": 0, "metal": 0, "kryptonite": 0, "spice": 0}

            res_alias = http.post(
                f"{h.base_url}/command",
                json={"command": "research", "research_id": "16", "planet_id": 100, "dry_run": True},
                timeout=15.0,
            )
            assert res_alias.status_code == 200 and res_alias.json()["action"]["target_id"] == 16

            res_live = http.post(
                f"{h.base_url}/command",
                json={"command": "research", "research_id": 16, "planet_id": 100, "dry_run": False},
                timeout=15.0,
            )
            assert res_live.status_code == 200
            assert res_live.json()["ok"] is True and res_live.json()["executed"] is True
            assert res_live.json()["action"]["target_id"] == 16

            # 2) Busy-only (u, r) ledger + idle exclusion + clock skew + /get_dashboard urplasma payload.
            ctx = h.bridge.ctx
            record_urplasma_balance(ctx, 42, source="transmitter", ts=_BASE_TS)

            def _mk_state(queues: tuple[QueueJob, ...], ts_val: float) -> GameState:
                hub = PlanetState(
                    planet_id=100,
                    name="Hub",
                    coords="02:380:12",
                    planet_type="normal",
                    temperature=20,
                    fields_used=50,
                    fields_max=260,
                    resources=Resources(20_000_000, 20_000_000, 20_000_000, 20_000_000),
                    storage=Resources(90_000_000, 90_000_000, 90_000_000, 90_000_000),
                    energy=EnergyBalance(500, 200),
                    buildings={"b8": 12},
                )
                return GameState(
                    universe_id=31,
                    user_id=1,
                    nickname="Op",
                    active_planet_id=100,
                    planets=(hub,),
                    researches={"r1": 13, "r16": 2},
                    active_queues=queues,
                    timestamp=ts_val,
                )

            fin_u = _BASE_TS + 30.0 * 3600.0
            st_u = _mk_state(
                (QueueJob(category="research", name="Urplasma-extraction", target_level=3, finish_ts=fin_u),), _BASE_TS
            )
            sync_urplasma_from_snapshot(ctx, st_u, ts=_BASE_TS)
            sync_urplasma_from_snapshot(ctx, st_u, ts=_BASE_TS - 365.0 * 86400.0)
            st_idle = _mk_state((), _BASE_TS + 10.0 * 86400.0)
            after_u = sync_urplasma_from_snapshot(ctx, st_idle, ts=_BASE_TS + 10.0 * 86400.0)
            assert after_u["u_seconds"] == pytest.approx(30.0 * 3600.0, abs=1.0)
            assert after_u["r_seconds"] == pytest.approx(0.0)
            assert after_u["runs_completed"] == 1
            assert after_u["urplasma_earned"] == 10

            t_n0 = _BASE_TS + 10.0 * 86400.0
            fin_n = t_n0 + 70.0 * 3600.0
            st_n = _mk_state(
                (QueueJob(category="research", name="Mining technology", target_level=14, finish_ts=fin_n),), t_n0
            )
            sync_urplasma_from_snapshot(ctx, st_n, ts=t_n0)
            after_n = sync_urplasma_from_snapshot(ctx, _mk_state((), fin_n + 50_000.0), ts=fin_n + 50_000.0)
            assert after_n["r_seconds"] == pytest.approx(70.0 * 3600.0, abs=1.0)
            dash_ur = get_urplasma_dashboard_status(ctx, _mk_state((), fin_n + 50_000.0), now_ts=fin_n + 50_000.0)
            assert dash_ur["balance"] == 42
            assert dash_ur["runs_completed"] == 1
            assert dash_ur["urplasma_earned"] == 10
            assert dash_ur["realized_share"] == pytest.approx(0.30, abs=0.005)
            assert dash_ur["target_share"] == pytest.approx(0.30)
            assert isinstance(dash_ur["lab_decision_line"], str) and dash_ur["lab_decision_line"]

            # 3) Setting validation + reset ledger when share changes.
            bad1 = http.post(
                f"{h.base_url}/command",
                json={"command": "update_config", "config": {"research_urplasma_lab_share": 1.25}},
                timeout=15.0,
            )
            bad2 = http.post(
                f"{h.base_url}/command",
                json={"command": "update_config", "config": {"research_urplasma_lab_share": True}},
                timeout=15.0,
            )
            assert bad1.status_code == 400 and bad2.status_code == 400

            upd = http.post(
                f"{h.base_url}/command",
                json={"command": "update_config", "config": {"research_urplasma_lab_share": 0.50}},
                timeout=15.0,
            )
            assert upd.status_code == 200
            assert upd.json()["config"]["research_urplasma_lab_share"] == pytest.approx(0.50)
            ledger_reset = get_urplasma_lab_ledger_input(ctx)
            assert ledger_reset["u_seconds"] == pytest.approx(0.0)
            assert ledger_reset["r_seconds"] == pytest.approx(0.0)
            assert ledger_reset["target_share"] == pytest.approx(0.50)

            dash_http = http.get(f"{h.base_url}/dashboard", timeout=15.0)
            assert dash_http.status_code == 200
            u_block = dash_http.json()["urplasma"]
            assert u_block["balance"] == 42 and u_block["target_share"] == pytest.approx(0.50)

            # 4) Read-only research_queue command returns numbered queue + ledger without browser calls.
            rq_res = http.post(f"{h.base_url}/command", json={"command": "research_queue"}, timeout=15.0)
            assert rq_res.status_code == 200
            rq_body = rq_res.json()
            assert rq_body["ok"] is True and rq_body["command"] == "research_queue"
            assert isinstance(rq_body["queue"], list)
            assert rq_body["ledger"]["balance"] == 42
            assert rq_body["ledger"]["target_share"] == pytest.approx(0.50)

            # 5) #932 stale linkless offers cached while running research -> research ends -> tick_once re-reads & starts #1!
            server.researches = {"r1": 13, "r2": 11, "r4": 8, "r16": 2}
            server.planets[100]["resources"] = [2_000_000, 2_000_000, 2_000_000, 2_000_000]
            server.research_offers = [
                {
                    "research_id": 4,
                    "name": "Rocket engine",
                    "target_level": 9,
                    "cost": [10_000, 20_000, 10_000, 5_000],
                    "can_research": False,
                    "research_href": None,
                    "status_text": "Research in progress",
                }
            ]
            # Seed running research state in bridge cache as if seen during active run.
            from backend.runtime.bridge._urplasma_ledger import find_active_research_job

            st_during_run = _mk_state(
                (QueueJob(category="research", name="Energy technology", target_level=12, finish_ts=_BASE_TS + 10.0),),
                _BASE_TS,
            )
            h.bridge.state_cache.record_state(st_during_run, fetched_research=True)
            assert ctx.research_offers_stale is True
            # Now research finishes cleanly on the live server!
            server.running_research = None
            server.research_offers = [
                {
                    "research_id": 4,
                    "name": "Rocket engine",
                    "target_level": 9,
                    "cost": [10_000, 20_000, 10_000, 5_000],
                    "can_research": True,
                    "status_text": "",
                }
            ]
            # Even with last_research_sync_at recent, tick_once sees research ended & re-reads internalResearch before planning!
            tick_r = http.post(f"{h.base_url}/command", json={"command": "tick_once"}, timeout=15.0)
            assert tick_r.status_code == 200 and tick_r.json()["ok"] is True
            assert ctx.last_state is not None
            assert any(o.research_id == 4 and o.can_research for o in ctx.last_state.research_offers)
            assert ctx.research_offers_stale is False
            _ = find_active_research_job

            # 6) b8 < 10 gate refuses Urplasma-extraction cleanly.
            server.planets[100]["buildings"]["b8"] = 9
            server.running_research = None
            ctx.last_state = None
            refused = http.post(
                f"{h.base_url}/command",
                json={"command": "research", "research_id": 16, "planet_id": 100, "dry_run": True},
                timeout=15.0,
            )
            assert refused.status_code == 200
            ref_b = refused.json()
            assert ref_b["executed"] is False and ref_b["action"]["executable_now"] is False
            assert "Research lab" in ref_b["action"]["reason"]
    finally:
        http.close()
