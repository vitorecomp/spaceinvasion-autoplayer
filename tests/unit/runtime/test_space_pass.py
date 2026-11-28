"""Unit tests for Space Pass status due-logic, telemetry, notification dedupe, and guarded claiming."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import requests

from backend.core.config import StrategyConfig
from backend.core.page_purpose import PAGE_LEDGER
from backend.db.store import DatabaseStore
from backend.runtime.bridge._db_gateway import RuntimeDatabaseGateway
from backend.runtime.bridge._ledgers_plan_eval import record_plan_eval_sample
from backend.runtime.bridge._space_pass import (
    is_space_pass_status_due,
    sync_space_pass_notifications_for_db,
)
from backend.runtime.bridge.bridge import ModularGameApiBridge
from backend.session.executor._space_pass_dom import is_safe_space_pass_confirm_text
from tests.e2e.harness import E2ETestHarness, FakeClock, FakeSpaceInvasionServer
from tests.goldens.api_scenario import FORGE_ID, HOME_ID, build_planets

_BERLIN = ZoneInfo("Europe/Berlin")


def _berlin_ts(year: int, month: int, day: int, hour: int, minute: int = 0) -> float:
    return datetime(year, month, day, hour, minute, tzinfo=_BERLIN).timestamp()


def _make_server(
    tasks: list[dict[str, Any]],
    *,
    clock: FakeClock | None = None,
    active_planet_id: int = HOME_ID,
) -> FakeSpaceInvasionServer:
    return FakeSpaceInvasionServer(
        clock=clock or FakeClock(1_760_000_000.0),
        planets=build_planets(),
        active_planet_id=active_planet_id,
        space_pass={
            "runtime_text": "10:15:42:58",
            "runtime_seconds": 920578,
            "tasks": tasks,
        },
    )


def test_space_pass_status_due_logic_berlin_day_six_hour_and_disabled() -> None:
    t_22 = _berlin_ts(2026, 11, 22, 22, 0)
    assert is_space_pass_status_due({}, enabled=True, now_ts=t_22) is True
    assert is_space_pass_status_due({}, enabled=False, now_ts=t_22) is False

    meta = {"read_ts": t_22, "read_day": "2026-11-22"}
    # Same Berlin day -> not due.
    assert is_space_pass_status_due(meta, enabled=True, now_ts=_berlin_ts(2026, 11, 22, 23, 55)) is False
    # Next Berlin day, only 4h elapsed (< 6h minimum interval) -> not due.
    assert is_space_pass_status_due(meta, enabled=True, now_ts=_berlin_ts(2026, 11, 23, 2, 0)) is False
    # Next Berlin day, 6h elapsed -> due when enabled, not due when disabled.
    t_next_6h = _berlin_ts(2026, 11, 23, 4, 0)
    assert is_space_pass_status_due(meta, enabled=True, now_ts=t_next_6h) is True
    assert is_space_pass_status_due(meta, enabled=False, now_ts=t_next_6h) is False


def test_is_safe_space_pass_confirm_text() -> None:
    assert is_safe_space_pass_confirm_text("Collect free Space Pass reward on this planet?") is True
    assert is_safe_space_pass_confirm_text("Spend 35 Urplasma to finish this task?") is False
    assert is_safe_space_pass_confirm_text("Cost: 1.000 Urplasma") is False
    assert is_safe_space_pass_confirm_text("Unlock VIP Pass now?") is False
    assert is_safe_space_pass_confirm_text("Do you want to buy this boost?") is False


@pytest.mark.usefixtures("pg_dsn")
def test_space_pass_notification_dedupe_across_read_dismiss_period_and_collect(pg_dsn: str) -> None:
    store = DatabaseStore.from_dsn(pg_dsn)
    try:
        gw = RuntimeDatabaseGateway(store)
        status_ready: dict[str, Any] = {
            "tasks": [
                {
                    "period": "Weekly",
                    "name": "Spacia-Raid",
                    "done": 100,
                    "goal": 100,
                    "free_rewards": ["200x Transmitter free-spins", "10x Spice-Bonus (24h)"],
                    "free_collected": False,
                },
                {
                    "period": "Daily",
                    "name": "Rubblefields",
                    "done": 40,
                    "goal": 100,
                    "free_rewards": ["5x Research Assistant"],
                    "free_collected": False,
                },
            ]
        }
        raised1 = sync_space_pass_notifications_for_db(gw, status_ready, now_ts=1_760_000_000.0)
        assert len(raised1) == 1
        items = gw.get_notifications(status=None, limit=50)
        assert len(items) == 1
        assert items[0]["message"] == (
            "Space Pass reward ready: Spacia-Raid (200x Transmitter free-spins, 10x Spice-Bonus (24h))"
        )

        # Second sync on the same task+period does not duplicate.
        assert sync_space_pass_notifications_for_db(gw, status_ready, now_ts=1_760_000_060.0) == []
        assert len(gw.get_notifications(status=None, limit=50)) == 1

        # Marking read or dismissed still prevents duplicate creation for the same task+period.
        gw.acknowledge_notification(int(items[0]["id"]), status="read", ts=1_760_000_120.0)
        assert sync_space_pass_notifications_for_db(gw, status_ready, now_ts=1_760_000_180.0) == []
        assert len(gw.get_notifications(status=None, limit=50)) == 1

        # Different period for the same task name raises a fresh notification.
        status_new_period = {
            "tasks": [{**status_ready["tasks"][0], "period": "All Time"}],
        }
        raised2 = sync_space_pass_notifications_for_db(gw, status_new_period, now_ts=1_760_000_240.0)
        assert len(raised2) == 1
        assert len(gw.get_notifications(status=None, limit=50)) == 2

        # Once collected, active alert is dismissed and never re-raised.
        status_collected = {"tasks": [{**status_ready["tasks"][0], "free_collected": True}]}
        assert sync_space_pass_notifications_for_db(gw, status_collected, now_ts=1_760_000_300.0) == []
        all_rows = gw.get_notifications(status=None, limit=50)
        weekly_row = next(r for r in all_rows if r["dedupe_key"] == raised1[0])
        assert weekly_row["status"] == "dismissed"
    finally:
        store.close()


@pytest.mark.usefixtures("pg_dsn")
def test_space_pass_periodic_sync_exposes_views_purpose_and_plan_eval() -> None:
    clock = FakeClock(_berlin_ts(2026, 11, 22, 12, 0))
    server = _make_server(
        [
            {
                "stage": 1,
                "period": "All Time",
                "name": "Spacia-Raid",
                "description": "Attack 100 times Spacia",
                "done": 100,
                "goal": 100,
                "booster_urplasma_price": 35,
                "free_rewards": ["200x Transmitter free-spins"],
                "vip_rewards": ["25x Multi-Production (24h)"],
                "free_controls": [{"tag": "a", "text": "Collect", "onclick": "collectBattlePassReward(1, 0)"}],
            }
        ],
        clock=clock,
    )
    PAGE_LEDGER.reset()
    with E2ETestHarness(server=server, clock=clock, config=StrategyConfig()) as h:
        http = requests.Session()
        http.trust_env = False
        try:
            r_state = http.get(f"{h.base_url}/state?refresh=1", timeout=15)
            assert r_state.status_code == 200
            sp_views_1 = [v for v in server.page_view_log if v["action"] == "internalSpacePass"]
            assert len(sp_views_1) == 1
            snap_ledger = PAGE_LEDGER.snapshot()
            by_purpose = snap_ledger.get("by_purpose")
            assert isinstance(by_purpose, dict) and by_purpose.get("space_pass", 0) >= 1

            # Second refresh on the same Berlin day must not re-visit internalSpacePass.
            clock.advance(600.0)
            assert http.get(f"{h.base_url}/state?refresh=1", timeout=15).status_code == 200
            sp_views_2 = [v for v in server.page_view_log if v["action"] == "internalSpacePass"]
            assert len(sp_views_2) == 1

            # Exposed on /dashboard and /bot_status and persisted in meta.
            http.get(f"{h.base_url}/dashboard?refresh=0", timeout=10)
            h.bridge.wait_for_snapshot_rebuild()
            dash = http.get(f"{h.base_url}/dashboard?refresh=0", timeout=10).json()
            bot_st = http.get(f"{h.base_url}/bot_status", timeout=10).json()
            for payload in (dash["space_pass_status"], bot_st["space_pass_status"]):
                assert payload["enabled"] is True
                assert payload["due"] is False
                assert payload["runtime"]["text"] == "10:15:42:58"
                assert payload["tasks"][0]["name"] == "Spacia-Raid"
                assert payload["tasks"][0]["done"] == 100
            assert dash["notifications"]["unread_count"] == 1
            assert "Space Pass reward ready: Spacia-Raid" in dash["notifications"]["items"][0]["message"]

            # Recorded compactly in plan_eval_samples.empire_json.
            bridge = h.bridge
            assert isinstance(bridge, ModularGameApiBridge)
            assert bridge.ctx.last_state is not None
            clock.advance(400.0)
            recorded = record_plan_eval_sample(
                bridge.ctx,
                bridge.ctx.last_state,
                [],
                active_plan_result=None,
                active_rec=None,
                cfg=bridge.ctx.strategy_config,
                planner_mode="priority",
                now_ts=clock.time(),
            )
            assert recorded is True
            assert bridge.ctx.db is not None
            samples = bridge.ctx.db.get_plan_eval_samples(limit=5)
            assert samples
            assert samples[0]["empire"]["space_pass"] == [{"name": "Spacia-Raid", "done": 100, "goal": 100}]
        finally:
            http.close()


@pytest.mark.usefixtures("pg_dsn")
def test_space_pass_claim_dry_run_and_real_run_single_free_control_with_planet_select() -> None:
    clock = FakeClock(_berlin_ts(2026, 11, 22, 13, 0))
    server = _make_server(
        [
            {
                "stage": 4,
                "period": "All Time",
                "name": "Spacia-Raid",
                "description": "Attack 100 times Spacia",
                "done": 100,
                "goal": 100,
                "booster_urplasma_price": 35,
                "free_rewards": ["200x Transmitter free-spins"],
                "vip_rewards": ["25x Multi-Production (24h)"],
                "free_controls": [
                    {
                        "tag": "a",
                        "text": "Collect free reward",
                        "onclick": "collectBattlePassReward(4, 0)",
                        "confirm_text": "Collect free Space Pass reward on this planet?",
                    }
                ],
                "vip_controls": [{"tag": "a", "text": "Collect VIP", "onclick": "collectBattlePassReward(4, 1)"}],
            }
        ],
        clock=clock,
        active_planet_id=HOME_ID,
    )
    with E2ETestHarness(server=server, clock=clock, config=StrategyConfig()) as h:
        http = requests.Session()
        http.trust_env = False
        try:
            # Validation errors: bool / blank / unknown planet_id rejected with 400.
            assert (
                http.post(
                    f"{h.base_url}/command", json={"command": "space_pass_claim", "task": True}, timeout=10
                ).status_code
                == 400
            )
            assert (
                http.post(
                    f"{h.base_url}/command", json={"command": "space_pass_claim", "task": "  "}, timeout=10
                ).status_code
                == 400
            )
            assert (
                http.post(
                    f"{h.base_url}/command",
                    json={"command": "space_pass_claim", "task": "Spacia", "planet_id": 999999},
                    timeout=10,
                ).status_code
                == 400
            )

            # Dry run defaults to True, selects planet_id if given, redacts SID, caps HTML <= 6000, zero mutations.
            r_dry = http.post(
                f"{h.base_url}/command",
                json={"command": "space_pass_claim", "task": "Spacia", "planet_id": FORGE_ID},
                timeout=15,
            )
            assert r_dry.status_code == 200
            dry_body = r_dry.json()
            assert dry_body["ok"] is True
            assert dry_body["dry_run"] is True
            assert dry_body["executed"] is False
            assert dry_body["validated"] is True
            assert dry_body["page_planet_id"] == FORGE_ID
            assert dry_body["task"]["name"] == "Spacia-Raid"
            assert dry_body["eligible_free_control_count"] == 1
            assert isinstance(dry_body["task_html"], str) and 0 < len(dry_body["task_html"]) <= 6000
            assert server.sid not in dry_body["task_html"]
            assert server.action_log == []

            # Real run selects planet_id, clicks single free control, accepts safe confirm, re-parses, records history.
            r_live = http.post(
                f"{h.base_url}/command",
                json={"command": "space_pass_claim", "task": 0, "planet_id": FORGE_ID, "dry_run": False},
                timeout=15,
            )
            assert r_live.status_code == 200
            live_body = r_live.json()
            assert live_body["executed"] is True
            assert live_body["validated"] is True
            assert live_body["confirm_handled"] == "accepted"
            assert live_body["control_disappeared"] is True
            assert live_body["after_task"]["name"] == "Spacia-Raid"
            assert server.action_log == [
                {"action": "space_pass_claim", "planet_id": FORGE_ID, "stage": 4, "variant": "0"}
            ]
            assert live_body["notifications"]["unread_count"] == 0

            # Recorded in action_history with kind SPACE_PASS_CLAIM.
            bridge = h.bridge
            assert isinstance(bridge, ModularGameApiBridge)
            assert bridge.ctx.db is not None
            hist = bridge.ctx.db.get_recent_actions(limit=10)
            claim_rows = [row for row in hist if row.get("kind") == "SPACE_PASS_CLAIM" and not row.get("dry_run")]
            assert len(claim_rows) == 1
            assert bool(claim_rows[0]["executed"]) is True
        finally:
            http.close()


@pytest.mark.usefixtures("pg_dsn")
def test_space_pass_claim_refuses_booster_only_two_free_incomplete_and_urplasma_confirm() -> None:
    clock = FakeClock(_berlin_ts(2026, 11, 22, 14, 0))
    server = _make_server(
        [
            {
                "stage": 1,
                "period": "Daily",
                "name": "BoosterOnly",
                "done": 10,
                "goal": 10,
                "booster_urplasma_price": 35,
                "free_rewards": ["10x Spice"],
                "vip_rewards": ["20x Spice"],
                "free_controls": [],
                "vip_controls": [{"tag": "a", "text": "Collect VIP", "onclick": "collectBattlePassReward(1, 1)"}],
            },
            {
                "stage": 2,
                "period": "Daily",
                "name": "TwoFreeControls",
                "done": 10,
                "goal": 10,
                "booster_urplasma_price": 50,
                "free_rewards": ["10x Spice"],
                "vip_rewards": [],
                "free_controls": [
                    {"tag": "a", "text": "Collect A", "onclick": "collectBattlePassReward(2, 0)"},
                    {"tag": "a", "text": "Collect B", "onclick": "collectBattlePassReward(2, 2)"},
                ],
            },
            {
                "stage": 3,
                "period": "Daily",
                "name": "IncompleteTask",
                "done": 9,
                "goal": 10,
                "booster_urplasma_price": 35,
                "free_rewards": ["10x Spice"],
                "vip_rewards": [],
                "free_controls": [{"tag": "a", "text": "Collect", "onclick": "collectBattlePassReward(3, 0)"}],
            },
            {
                "stage": 4,
                "period": "Daily",
                "name": "UrplasmaTrap",
                "done": 10,
                "goal": 10,
                "booster_urplasma_price": 35,
                "free_rewards": ["10x Spice"],
                "vip_rewards": [],
                "free_controls": [
                    {
                        "tag": "a",
                        "text": "Collect",
                        "onclick": "collectBattlePassReward(4, 0)",
                        "confirm_text": "Confirm spending 35 Urplasma to claim?",
                    }
                ],
            },
            {
                "stage": 5,
                "period": "Daily",
                "name": "StickyControl",
                "done": 10,
                "goal": 10,
                "booster_urplasma_price": 35,
                "free_rewards": ["10x Spice"],
                "vip_rewards": [],
                "keep_control_after_claim": True,
                "free_controls": [{"tag": "a", "text": "Collect", "onclick": "collectBattlePassReward(5, 0)"}],
            },
        ],
        clock=clock,
    )
    with E2ETestHarness(server=server, clock=clock, config=StrategyConfig()) as h:
        http = requests.Session()
        http.trust_env = False
        try:
            # 1. Booster/VIP-only refused -> zero clicks, zero mutations.
            r1 = http.post(
                f"{h.base_url}/command",
                json={"command": "space_pass_claim", "task": "BoosterOnly", "dry_run": False},
                timeout=15,
            ).json()
            assert r1["executed"] is False and r1["validated"] is False
            assert "expected exactly 1" in r1["message"]
            assert server.action_log == []

            # 2. Two free controls refused -> zero clicks, zero mutations.
            r2 = http.post(
                f"{h.base_url}/command",
                json={"command": "space_pass_claim", "task": "TwoFreeControls", "dry_run": False},
                timeout=15,
            ).json()
            assert r2["executed"] is False and r2["validated"] is False
            assert "found 2" in r2["message"]
            assert server.action_log == []

            # 3. Incomplete task refused -> zero clicks, zero mutations.
            r3 = http.post(
                f"{h.base_url}/command",
                json={"command": "space_pass_claim", "task": "IncompleteTask", "dry_run": False},
                timeout=15,
            ).json()
            assert r3["executed"] is False and r3["validated"] is False
            assert "not complete" in r3["message"]
            assert server.action_log == []

            # 4. Confirm text mentioning "35 Urplasma" dismissed and aborted -> zero server mutations.
            r4 = http.post(
                f"{h.base_url}/command",
                json={"command": "space_pass_claim", "task": "UrplasmaTrap", "dry_run": False},
                timeout=15,
            ).json()
            assert r4["executed"] is False and r4["validated"] is False
            assert r4["confirm_handled"] == "dismissed"
            assert "35 Urplasma" in str(r4["confirm_text"])
            assert server.action_log == []

            # 5. Control does not disappear -> reported as failure, no retry (only 1 attempt in action_log).
            r5 = http.post(
                f"{h.base_url}/command",
                json={"command": "space_pass_claim", "task": "StickyControl", "dry_run": False},
                timeout=15,
            ).json()
            assert r5["executed"] is False and r5["validated"] is False
            assert r5["control_disappeared"] is False
            assert len(server.action_log) == 1
        finally:
            http.close()
