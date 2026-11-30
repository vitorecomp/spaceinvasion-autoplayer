"""End-to-end tests for Merchant Assistant (`merchant_trade`, fee guard, Offer flow, cooldown, telemetry)."""

from __future__ import annotations

import math

import pytest
import requests

from backend.core.config import StrategyConfig
from backend.runtime.commander import CommanderOptions, run_commander_loop
from tests.e2e.harness import E2ETestHarness, FakeClock, FakeSpaceInvasionServer

HOME_ID = 12476


def _make_server(
    clock: FakeClock,
    *,
    merchant: dict[str, object] | None,
    pig_iron: int = 9_000_000,
    metal: int = 100_000,
    kryptonite: int = 500_000,
    spice: int = 900_000,
) -> FakeSpaceInvasionServer:
    return FakeSpaceInvasionServer(
        clock=clock,
        active_planet_id=HOME_ID,
        planets={
            HOME_ID: {
                "planet_id": HOME_ID,
                "name": "Merchant Prime",
                "coords": "02:381:04",
                "planet_type": "normal",
                "temperature": 20,
                "fields_max": 300,
                "resources": [pig_iron, metal, kryptonite, spice],
                "storage": [112_640_000, 51_200_000, 102_400_000, 25_600_000],
                "energy": {"produced": 4000, "used": 1000},
                "buildings": {"b1": 15, "b2": 12, "b3": 12, "b4": 10, "b5": 16, "b7": 10},
                "ships": {"s1": 10},
                "defense": {},
                "economy_rates": {f"resource{i}": 100 for i in range(1, 6)},
                "building_queue": [],
                "building_offers": None,
                "ship_offers": None,
            }
        },
        merchant=merchant,
    )


def _default_merchant(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "rates": {"pig_iron": 6.0, "metal": 2.5, "kryptonite": 3.0, "spice": 1.0},
        "key": "live-key-token",
        "submit_text": "trade",
        "production_per_sec": [37.286444, 40.879333, 35.670833, 9.1875],
    }
    base.update(overrides)
    return base


def _get_json(base_url: str, path: str) -> dict[str, object]:
    resp = requests.get(f"{base_url}{path}", timeout=30.0)
    resp.raise_for_status()
    return dict(resp.json())


def test_merchant_dry_run_and_live_offer_flow_updates_status_and_plan_eval() -> None:
    clock = FakeClock(1_700_000_000.0)
    server = _make_server(clock, merchant=_default_merchant())
    with E2ETestHarness(server=server, clock=clock, config=StrategyConfig(merchant_auto=True)) as h:
        # 1. Dry run (default dry_run=True): parses page, computes expected_receive, zero mutations
        dry = h.api.send_command(
            {"command": "merchant_trade", "planet_id": HOME_ID, "from": "pig_iron", "to": "metal", "amount": 3_600_000}
        )
        assert dry["ok"] is True
        assert dry["executed"] is False
        assert dry["dry_run"] is True
        assert dry["validated"] is True
        assert dry["planet_id"] == HOME_ID
        assert dry["expected_receive"] == 1_500_000
        assert dry["key_present"] is True
        assert dry["fee_detected"] is False
        assert dry["rates"]["metal"] == pytest.approx(2.5)
        assert dry["stocks"]["pig_iron"] == 9_000_000
        assert server.action_log == []

        # 2. Live trade (dry_run=False): native clicks + real keys + verify reload
        live = h.api.send_command(
            {
                "command": "merchant_trade",
                "planet_id": HOME_ID,
                "from": 1,
                "to": 2,
                "amount": 3_600_000,
                "dry_run": False,
            }
        )
        assert live["ok"] is True
        assert live["executed"] is True
        assert live["validated"] is True
        assert live["given"] == 3_600_000
        assert live["received"] == 1_500_000
        assert len(server.action_log) == 1
        assert server.action_log[0]["action"] == "merchant_trade"
        assert not any(ev.get("action") == "merchant_FORBIDDEN" for ev in server.action_log)
        assert server.planets[HOME_ID]["resources"][0] == 9_000_000 - 3_600_000
        assert server.planets[HOME_ID]["resources"][1] == 100_000 + 1_500_000

        # 3. Exposed on /bot_status and /dashboard
        bot_st = _get_json(h.base_url, "/bot_status")
        ms_bot = bot_st["merchant_status"]
        assert isinstance(ms_bot, dict)
        assert ms_bot["active"] is True
        assert ms_bot["trades_24h"] == 1
        assert ms_bot["given"]["pig_iron"] == 3_600_000
        assert ms_bot["received"]["metal"] == 1_500_000

        h.get_dashboard(refresh=0)
        h.bridge.wait_for_snapshot_rebuild()
        dash = h.get_dashboard(refresh=0)
        assert dash["merchant_status"]["active"] is True
        assert dash["merchant_status"]["trades_24h"] == 1

        # 4. Recorded in plan_eval_samples.empire_json['merchant'] (advance into next 5-min eval bucket)
        clock.advance(301.0)
        h.api.send_command({"command": "plan", "dry_run": True})
        assert h.bridge.ctx.db is not None
        samples = h.bridge.ctx.db.get_plan_eval_samples(limit=5)
        assert samples
        merchant_eval = samples[-1]["empire"]["merchant"]
        assert merchant_eval["active"] is True
        assert merchant_eval["trades_24h"] == 1
        assert merchant_eval["given"]["pig_iron"] == 3_600_000
        assert merchant_eval["received"]["metal"] == 1_500_000


def test_merchant_post_trade_allows_two_minute_production_drift() -> None:
    clock = FakeClock(1_700_000_000.0)
    prod_pig = 37.286444
    # Simulate +60s of Pig iron production arriving between page loads (well inside 120s tolerance)
    drift = math.floor(prod_pig * 60.0)
    server = _make_server(
        clock,
        merchant=_default_merchant(
            post_trade_delta_override={"from_delta": -1_200_000 + drift, "to_delta": 500_000 + 2_000}
        ),
    )
    with E2ETestHarness(server=server, clock=clock, config=StrategyConfig()) as h:
        res = h.api.send_command(
            {
                "command": "merchant_trade",
                "planet_id": HOME_ID,
                "from": 1,
                "to": 2,
                "amount": 1_200_000,
                "dry_run": False,
            }
        )
        assert res["executed"] is True
        assert res["validated"] is True


@pytest.mark.parametrize(
    "merchant_overrides",
    [
        {"submit_text": "trade 5"},
        {"urplasma_class": True},
        {"urplasma_word": True},
    ],
)
def test_merchant_fee_guard_refuses_live_trade_and_triggers_cooldown_notification(
    merchant_overrides: dict[str, object],
) -> None:
    clock = FakeClock(1_700_000_000.0)
    server = _make_server(clock, merchant=_default_merchant(**merchant_overrides))
    with E2ETestHarness(server=server, clock=clock, config=StrategyConfig(merchant_auto=True)) as h:
        res = h.api.send_command(
            {
                "command": "merchant_trade",
                "planet_id": HOME_ID,
                "from": 1,
                "to": 2,
                "amount": 1_200_000,
                "dry_run": False,
            }
        )
        assert res["executed"] is False
        assert res["validated"] is False
        assert res["fee_detected"] is True
        assert server.action_log == []
        ms = res["merchant_status"]
        assert ms["active"] is False
        assert ms["cooldown_until_ts"] is not None
        assert float(ms["cooldown_until_ts"]) > clock.time()
        notifs = h.api.send_command({"command": "notifications_list"})
        merchant_notifs = [n for n in notifs["items"] if n.get("category") == "merchant"]
        assert len(merchant_notifs) == 1


def test_merchant_readback_mismatch_aborts_before_submit() -> None:
    clock = FakeClock(1_700_000_000.0)
    server = _make_server(clock, merchant=_default_merchant(readback_tamper={"toAmount": "999"}))
    with E2ETestHarness(server=server, clock=clock, config=StrategyConfig()) as h:
        res = h.api.send_command(
            {
                "command": "merchant_trade",
                "planet_id": HOME_ID,
                "from": 1,
                "to": 2,
                "amount": 1_200_000,
                "dry_run": False,
            }
        )
        assert res["executed"] is False
        assert res["validated"] is False
        assert "read-back mismatch" in str(res["validation_error"]).lower()
        assert server.action_log == []


def test_merchant_post_trade_mismatch_fails_without_retry_and_preserves_both_pages() -> None:
    clock = FakeClock(1_700_000_000.0)
    server = _make_server(
        clock,
        merchant=_default_merchant(post_trade_delta_override={"from_delta": 0, "to_delta": 0}),
    )
    with E2ETestHarness(server=server, clock=clock, config=StrategyConfig(merchant_auto=True)) as h:
        res = h.api.send_command(
            {
                "command": "merchant_trade",
                "planet_id": HOME_ID,
                "from": 1,
                "to": 2,
                "amount": 1_200_000,
                "dry_run": False,
            }
        )
        assert res["executed"] is False
        assert res["validated"] is False
        # Strictly NO retry: only one POST reached the fake server
        assert len([a for a in server.action_log if a.get("action") == "merchant_trade"]) == 1
        insp = res["inspection"]
        assert insp["before_stocks"]["pig_iron"] == 9_000_000
        assert insp["after_stocks"]["pig_iron"] == 9_000_000
        assert res["merchant_status"]["active"] is False
        assert res["merchant_status"]["cooldown_until_ts"] is not None

        # Second failure bumps the SAME single deduped notification (not duplicates)
        h.api.send_command(
            {
                "command": "merchant_trade",
                "planet_id": HOME_ID,
                "from": 1,
                "to": 2,
                "amount": 1_200_000,
                "dry_run": False,
            }
        )
        notifs = h.api.send_command({"command": "notifications_list"})
        merchant_notifs = [n for n in notifs["items"] if n.get("category") == "merchant"]
        assert len(merchant_notifs) == 1


def test_merchant_inactive_loads_zero_trade_pages_and_active_throttles_6h_refresh() -> None:
    clock = FakeClock(1_700_000_000.0)
    server_off = _make_server(clock, merchant=None)
    with E2ETestHarness(server=server_off, clock=clock, config=StrategyConfig()) as h:
        _get_json(h.base_url, "/state?refresh=1")
        bot_off = _get_json(h.base_url, "/bot_status")
        assert isinstance(bot_off["merchant_status"], dict)
        assert bot_off["merchant_status"]["active"] is False
        trade_views = [v for v in server_off.page_view_log if v.get("action") == "internalTrade"]
        assert trade_views == []

    server_on = _make_server(clock, merchant=_default_merchant())
    with E2ETestHarness(server=server_on, clock=clock, config=StrategyConfig(planet_limit_from_universe=False)) as h:
        _get_json(h.base_url, "/state?refresh=1")
        first_views = len([v for v in server_on.page_view_log if v.get("action") == "internalTrade"])
        assert first_views == 1
        bot_on = _get_json(h.base_url, "/bot_status")
        assert isinstance(bot_on["merchant_status"], dict)
        assert bot_on["merchant_status"]["active"] is True

        # Second state refresh 1 hour later must NOT reload internalTrade (6h throttle)
        clock.advance(3600.0)
        _get_json(h.base_url, "/state?refresh=1")
        second_views = len([v for v in server_on.page_view_log if v.get("action") == "internalTrade"])
        assert second_views == 1


def _make_space_pass_server(
    clock: FakeClock,
    *,
    tasks: list[dict[str, object]],
    merchant: dict[str, object] | None = None,
) -> FakeSpaceInvasionServer:
    srv = _make_server(clock, merchant=merchant)
    srv.space_pass = {
        "runtime_text": "10:15:42:58",
        "runtime_seconds": 920578,
        "tasks": [dict(t) for t in tasks],
    }
    return srv


def test_space_pass_auto_claim_unlocks_merchant_and_tracks_window_and_passive_expiry() -> None:
    clock = FakeClock(1_760_000_000.0)
    tasks: list[dict[str, object]] = [
        {
            "stage": 1,
            "period": "Daily",
            "name": "Assistant Milestone",
            "description": "Earn an Assistant pack",
            "done": 100,
            "goal": 100,
            "free_rewards": ["1x Assistant pack (24h)"],
            "vip_rewards": [],
            "free_controls": [
                {
                    "tag": "a",
                    "text": "Collect",
                    "onclick": "collectBattlePassReward(1, 0)",
                    "confirm_text": "Collect free Space Pass reward on this planet?",
                }
            ],
            "unlock_merchant": _default_merchant(),
        },
        {
            "stage": 2,
            "period": "Daily",
            "name": "Assistant Milestone 2",
            "description": "Second Assistant pack",
            "done": 100,
            "goal": 100,
            "free_rewards": ["1x Assistant pack (24h)"],
            "vip_rewards": [],
            "free_controls": [
                {
                    "tag": "a",
                    "text": "Collect",
                    "onclick": "collectBattlePassReward(2, 0)",
                    "confirm_text": "Collect free Space Pass reward on this planet?",
                }
            ],
            "unlock_merchant": _default_merchant(),
        },
    ]
    # Start with NO Merchant active and Space Pass ready with an Assistant pack reward.
    server = _make_space_pass_server(clock, tasks=[tasks[0]], merchant=None)
    cfg = StrategyConfig(merchant_auto=True, space_pass_auto_claim=True, planet_limit_from_universe=False)
    with E2ETestHarness(server=server, clock=clock, config=cfg) as h:
        # 1. Initial state refresh observes internalSpacePass and confirms Merchant is inactive.
        _get_json(h.base_url, "/state?refresh=1")
        bot_before = _get_json(h.base_url, "/bot_status")
        assert bot_before["merchant_status"]["active"] is False

        # Plan emits P2 SPACE_PASS_CLAIM for Assistant Milestone.
        plan_resp = h.api.send_command({"command": "plan", "refresh": False})
        sp_acts = [a for a in plan_resp["actions"] if a["kind"] == "SPACE_PASS_CLAIM"]
        assert len(sp_acts) == 1
        assert sp_acts[0]["target_name"] == "Assistant Milestone"

        # 2. Live claim executes via commander-style command, triggers one-shot menu_refresh,
        #    and activates Merchant immediately with started_ts == claim_ts!
        navi_views_before = len([v for v in server.page_view_log if v.get("frame") == "F_Navi"])
        claim_res = h.api.send_command(
            {"command": "space_pass_claim", "task": "Assistant Milestone", "planet_id": HOME_ID, "dry_run": False}
        )
        assert claim_res["executed"] is True
        assert claim_res["validated"] is True
        navi_views_after = len([v for v in server.page_view_log if v.get("frame") == "F_Navi"])
        assert navi_views_after == navi_views_before + 1

        ms_after = claim_res["merchant_status"]
        assert ms_after["active"] is True
        started_1 = float(ms_after["started_ts"])
        ends_1 = float(ms_after["ends_ts_estimate"])
        sweep_1 = float(ms_after["sweep_from_ts"])
        assert ends_1 == pytest.approx(started_1 + 24 * 3600.0, abs=1.0)
        assert sweep_1 == pytest.approx(ends_1 - 90 * 60.0, abs=1.0)

        # Exposed identically on /dashboard and /bot_status.
        h.get_dashboard(refresh=0)
        h.bridge.wait_for_snapshot_rebuild()
        dash = h.get_dashboard(refresh=0)
        assert dash["merchant_status"]["started_ts"] == ms_after["started_ts"]
        assert dash["merchant_status"]["ends_ts_estimate"] == ms_after["ends_ts_estimate"]
        assert dash["merchant_status"]["sweep_from_ts"] == ms_after["sweep_from_ts"]

        # 3. Advance clock to ends_ts_estimate - 600 s -> closes cleanly with ZERO internalTrade loads
        #    and ZERO F_Navi reloads; executor refuses trade without any click, alert, or cooldown.
        trade_views_before_exp = len([v for v in server.page_view_log if v.get("action") == "internalTrade"])
        navi_views_before_close = len([v for v in server.page_view_log if v.get("frame") == "F_Navi"])
        clock.advance((ends_1 - 600.0) - clock.time())
        _get_json(h.base_url, "/state?refresh=1")
        assert len([v for v in server.page_view_log if v.get("action") == "internalTrade"]) == trade_views_before_exp
        assert len([v for v in server.page_view_log if v.get("frame") == "F_Navi"]) == navi_views_before_close
        bot_exp = _get_json(h.base_url, "/bot_status")
        assert bot_exp["merchant_status"]["active"] is False

        closed_res = h.api.send_command(
            {
                "command": "merchant_trade",
                "planet_id": HOME_ID,
                "from": 1,
                "to": 2,
                "amount": 1_200_000,
                "dry_run": False,
            }
        )
        assert closed_res["executed"] is False
        assert closed_res["validated"] is False
        assert closed_res["message"] == "Merchant window closed"
        assert closed_res["merchant_status"]["cooldown_until_ts"] is None
        assert len([v for v in server.page_view_log if v.get("action") == "internalTrade"]) == trade_views_before_exp
        notifs_closed = h.api.send_command({"command": "notifications_list"})
        assert [n for n in notifs_closed["items"] if n.get("category") in ("merchant", "action_aborted")] == []

        # At ends_ts_estimate + 60 s -> Day 2 `internalSpacePass` takes Tick 1 panel slot, then next read runs
        # the single F_Navi menu_refresh (link still there, no newer claim -> inactive, zero internalTrade loads).
        clock.advance((ends_1 + 60.0) - clock.time())
        _get_json(h.base_url, "/state?refresh=1")
        clock.advance(605.0)
        _get_json(h.base_url, "/state?refresh=1")
        assert len([v for v in server.page_view_log if v.get("frame") == "F_Navi"]) == navi_views_before_close + 1
        assert len([v for v in server.page_view_log if v.get("action") == "internalTrade"]) == trade_views_before_exp
        assert _get_json(h.base_url, "/bot_status")["merchant_status"]["active"] is False

        clock.advance(300.0)
        _get_json(h.base_url, "/state?refresh=1")
        assert len([v for v in server.page_view_log if v.get("frame") == "F_Navi"]) == navi_views_before_close + 1

        # Manual menu_refresh WITHOUT a newer claim keeps Merchant inactive even while F_Navi still lists internalTrade.
        h.api.send_command({"command": "menu_refresh"})
        assert _get_json(h.base_url, "/bot_status")["merchant_status"]["active"] is False

        # 4. Claiming a NEWER Assistant pack runs menu_refresh and reactivates Merchant with the new window.
        assert server.space_pass is not None
        server.space_pass["tasks"].append(dict(tasks[1]))
        claim_2 = h.api.send_command(
            {"command": "space_pass_claim", "task": "Assistant Milestone 2", "planet_id": HOME_ID, "dry_run": False}
        )
        assert claim_2["executed"] is True
        ms_2 = claim_2["merchant_status"]
        assert ms_2["active"] is True
        assert float(ms_2["started_ts"]) > started_1
        assert float(ms_2["ends_ts_estimate"]) == pytest.approx(float(ms_2["started_ts"]) + 24 * 3600.0, abs=1.0)


def test_space_pass_auto_claim_attempts_at_most_once_per_berlin_day_on_failure() -> None:
    clock = FakeClock(1_760_000_000.0)
    sticky_task: dict[str, object] = {
        "stage": 5,
        "period": "Daily",
        "name": "Sticky Reward",
        "description": "Control stays present after click",
        "done": 10,
        "goal": 10,
        "free_rewards": ["10x Spice"],
        "vip_rewards": [],
        "keep_control_after_claim": True,
        "free_controls": [{"tag": "a", "text": "Collect", "onclick": "collectBattlePassReward(5, 0)"}],
    }
    server = _make_space_pass_server(clock, tasks=[sticky_task], merchant=None)
    cfg = StrategyConfig(space_pass_auto_claim=True)
    with E2ETestHarness(server=server, clock=clock, config=cfg) as h:
        _get_json(h.base_url, "/state?refresh=1")
        plan_1 = h.api.send_command({"command": "plan", "refresh": False})
        assert any(a["kind"] == "SPACE_PASS_CLAIM" and a["target_name"] == "Sticky Reward" for a in plan_1["actions"])

        # Live attempt fails (control did not disappear) -> recorded in attempted_claims for today.
        res = h.api.send_command(
            {"command": "space_pass_claim", "task": "Sticky Reward", "planet_id": HOME_ID, "dry_run": False}
        )
        assert res["executed"] is False
        assert res["validated"] is False

        # Subsequent plan on the same Berlin day does NOT re-emit SPACE_PASS_CLAIM for Sticky Reward.
        plan_2 = h.api.send_command({"command": "plan", "refresh": False})
        assert not any(
            a["kind"] == "SPACE_PASS_CLAIM" and a["target_name"] == "Sticky Reward" for a in plan_2["actions"]
        )

        # Advancing 24 hours into the next Berlin day makes it eligible again.
        clock.advance(24 * 3600.0)
        plan_3 = h.api.send_command({"command": "plan", "refresh": False})
        assert any(a["kind"] == "SPACE_PASS_CLAIM" and a["target_name"] == "Sticky Reward" for a in plan_3["actions"])


def test_commander_autonomously_claims_space_pass_and_unlocks_merchant_in_one_tick() -> None:
    clock = FakeClock(1_760_000_000.0)
    task: dict[str, object] = {
        "stage": 3,
        "period": "Daily",
        "name": "Auto Pack",
        "description": "Auto-claim unlocks Merchant",
        "done": 100,
        "goal": 100,
        "free_rewards": ["1x Assistant pack (24h)"],
        "vip_rewards": [],
        "free_controls": [
            {
                "tag": "a",
                "text": "Collect",
                "onclick": "collectBattlePassReward(3, 0)",
                "confirm_text": "Collect free Space Pass reward on this planet?",
            }
        ],
        "unlock_merchant": _default_merchant(),
    }
    server = _make_space_pass_server(clock, tasks=[task], merchant=None)
    server.planets[HOME_ID]["building_offers"] = []
    cfg = StrategyConfig(
        allow_research=False,
        allow_fleet_research=False,
        allow_shipyard=False,
        allow_raids=False,
        allow_galaxy_scan=False,
        allow_transport=False,
        allow_transmitter=False,
        auto_throttle_blast_furnace=False,
        merchant_auto=True,
        space_pass_auto_claim=True,
    )
    with E2ETestHarness(server=server, clock=clock, config=cfg) as h:
        h.clock.advance(601.0)
        _get_json(h.base_url, "/state?refresh=1")
        rc = run_commander_loop(
            CommanderOptions(api_url=h.base_url, live=True, once=True, max_actions=2, log_dir=None),
            api=h.api,
        )
        assert rc == 0
        actions_done = [ev.get("action") for ev in server.action_log]
        assert actions_done[0] == "space_pass_claim"
        assert "merchant_trade" in actions_done
        bot_after = _get_json(h.base_url, "/bot_status")
        assert bot_after["merchant_status"]["active"] is True
        assert bot_after["merchant_status"]["trades_24h"] >= 1


def test_merchant_concurrent_fleet_landing_succeeds_with_verify_note_and_intended_ledger() -> None:
    # Live case (#316): 2,000,000 Pig iron -> 1,000,000 Kryptonite while a fleet lands +265,000 Pig iron
    # and +260,000 Kryptonite between before and after reads -> succeeds with verify_note, NO cooldown,
    # and ledger records intended 2,000,000 given / 1,000,000 received.
    clock = FakeClock(1_700_000_000.0)
    server = _make_server(
        clock,
        merchant=_default_merchant(
            post_trade_delta_override={
                "from_delta": -2_000_000 + 265_000,
                "to_delta": 1_000_000 + 260_000,
            }
        ),
    )
    with E2ETestHarness(server=server, clock=clock, config=StrategyConfig(merchant_auto=True)) as h:
        res = h.api.send_command(
            {
                "command": "merchant_trade",
                "planet_id": HOME_ID,
                "from": 1,
                "to": 3,
                "amount": 2_000_000,
                "dry_run": False,
            }
        )
        assert res["executed"] is True
        assert res["validated"] is True
        assert res["given"] == 2_000_000
        assert res["received"] == 1_000_000
        assert "pig_iron delta -1,735,000 outside expected" in str(res["verify_note"])
        ms = res["merchant_status"]
        assert ms["active"] is True
        assert ms["cooldown_until_ts"] is None
        assert ms["trades_24h"] == 1
        assert ms["given"]["pig_iron"] == 2_000_000
        assert ms["received"]["kryptonite"] == 1_000_000


def test_merchant_received_side_short_fails_without_retry_and_triggers_cooldown() -> None:
    # Received side short (< expected 1,000,000) even though given side dropped exactly -2,000,000 ->
    # fails with no retry and sets 30-min cooldown + inactive status.
    clock = FakeClock(1_700_000_000.0)
    server = _make_server(
        clock,
        merchant=_default_merchant(
            post_trade_delta_override={
                "from_delta": -2_000_000,
                "to_delta": 500_000,
            }
        ),
    )
    with E2ETestHarness(server=server, clock=clock, config=StrategyConfig(merchant_auto=True)) as h:
        res = h.api.send_command(
            {
                "command": "merchant_trade",
                "planet_id": HOME_ID,
                "from": 1,
                "to": 3,
                "amount": 2_000_000,
                "dry_run": False,
            }
        )
        assert res["executed"] is False
        assert res["validated"] is False
        assert "kryptonite delta +500,000 (expected >= +1,000,000)" in str(res["validation_error"])
        assert len([a for a in server.action_log if a.get("action") == "merchant_trade"]) == 1
        ms = res["merchant_status"]
        assert ms["active"] is False
        assert ms["cooldown_until_ts"] is not None
        assert float(ms["cooldown_until_ts"]) > clock.time()


def test_merchant_window_close_prevents_stale_link_gate_and_post_end_sweep_failure() -> None:
    # Reproduces 2026-11-24 sequence (#378):
    # - Window ends 20:31:44 UTC (started 2026-11-23 20:31:44 UTC).
    # - Final sweep runs in [sweep_from_ts, ends - 600 s); no trade emitted/executed at/after ends - 600 s.
    # - At 20:32:38 (ends + 54 s), stale internalTrade link would trigger an anti-bot gate, but executor refuses
    #   with "Merchant window closed" and ZERO clicks/page loads -> gate never fires.
    # - At 20:32:44 (ends + 60 s), one menu_refresh confirms internalTrade is gone -> inactive.
    # - At 20:35:53 (ends + 249 s), a P1 sweep attempt of 4,428,861 Pig iron is refused cleanly with ZERO page loads,
    #   ZERO notifications, and ZERO cooldown.
    started_ts = 1_795_465_904.0  # 2026-11-23 20:31:44 UTC
    ends_ts = started_ts + 24 * 3600.0  # 2026-11-24 20:31:44 UTC
    clock = FakeClock(started_ts)
    server = _make_server(
        clock,
        merchant=_default_merchant(),
        pig_iron=4_928_861,
        metal=100_000,
        kryptonite=500_000,
        spice=900_000,
    )
    cfg = StrategyConfig(
        merchant_auto=True,
        merchant_pig_floor=500_000,
        merchant_min_trade=3_000_000,
        planet_limit_from_universe=False,
    )
    with E2ETestHarness(server=server, clock=clock, config=cfg) as h:
        _get_json(h.base_url, "/state?refresh=1")
        bot_init = _get_json(h.base_url, "/bot_status")
        assert bot_init["merchant_status"]["active"] is True
        actual_ends = float(bot_init["merchant_status"]["ends_ts_estimate"])
        assert actual_ends == pytest.approx(ends_ts, abs=5.0)

        # 1. Just before close margin (ends - 601 s): final sweep P1 MERCHANT_TRADE is still emitted.
        clock.advance((actual_ends - 601.0) - clock.time())
        plan_open = h.api.send_command({"command": "plan", "refresh": False})
        assert any(a["kind"] == "MERCHANT_TRADE" and a["priority"] == "P1" for a in plan_open["actions"])

        # 2. At ends - 600 s: planner emits ZERO MERCHANT_TRADE actions.
        clock.advance((actual_ends - 600.0) - clock.time())
        plan_closed = h.api.send_command({"command": "plan", "refresh": False})
        assert not any(a["kind"] == "MERCHANT_TRADE" for a in plan_closed["actions"])

        # 3. Arm an anti-bot trap on internalTrade and advance to 20:32:38 UTC (ends + 54 s).
        #    Attempting a live trade must refuse with zero clicks / zero page loads -> gate NEVER triggers!
        server.inject_antibot = "turnstile"
        server.inject_antibot_on_action = "internalTrade"
        clock.advance((actual_ends + 54.0) - clock.time())
        views_before_2032 = len(server.page_view_log)
        res_2032 = h.api.send_command(
            {
                "command": "merchant_trade",
                "planet_id": HOME_ID,
                "from": 1,
                "to": 2,
                "amount": 4_428_861,
                "dry_run": False,
            }
        )
        assert res_2032["ok"] is True
        assert res_2032["executed"] is False
        assert res_2032["validated"] is False
        assert res_2032["message"] == "Merchant window closed"
        assert res_2032["merchant_status"]["active"] is False
        assert res_2032["merchant_status"]["cooldown_until_ts"] is None
        assert res_2032["merchant_status"]["last_error"] == ""
        assert len(server.page_view_log) == views_before_2032
        assert _get_json(h.base_url, "/bot_status")["captcha_blocked"] is False

        # 4. Merchant link disappears from F_Navi; at ends + 60 s (20:32:44 UTC) exactly ONE menu_refresh runs.
        server.inject_antibot = None
        server.inject_antibot_on_action = None
        server.merchant = None
        navi_before = len([v for v in server.page_view_log if v.get("frame") == "F_Navi"])
        trade_before = len([v for v in server.page_view_log if v.get("action") == "internalTrade"])
        clock.advance((actual_ends + 60.0) - clock.time())
        _get_json(h.base_url, "/state?refresh=1")
        assert len([v for v in server.page_view_log if v.get("frame") == "F_Navi"]) == navi_before + 1
        assert len([v for v in server.page_view_log if v.get("action") == "internalTrade"]) == trade_before
        assert _get_json(h.base_url, "/bot_status")["merchant_status"]["active"] is False

        # 5. At 20:35:53 UTC (ends + 249 s): P1 sweep trade of 4,428,861 Pig iron is refused with zero page loads,
        #    no alert notification, and no cooldown; subsequent /state?refresh=1 does not repeat menu_refresh.
        clock.advance((actual_ends + 249.0) - clock.time())
        views_before_2035 = len(server.page_view_log)
        res_2035 = h.api.send_command(
            {
                "command": "merchant_trade",
                "planet_id": HOME_ID,
                "from": 1,
                "to": 2,
                "amount": 4_428_861,
                "dry_run": False,
            }
        )
        assert res_2035["executed"] is False
        assert res_2035["message"] == "Merchant window closed"
        assert res_2035["merchant_status"]["cooldown_until_ts"] is None
        assert res_2035["merchant_status"]["last_error"] == ""
        assert len(server.page_view_log) == views_before_2035

        _get_json(h.base_url, "/state?refresh=1")
        assert len([v for v in server.page_view_log if v.get("frame") == "F_Navi"]) == navi_before + 1

        notifs = h.api.send_command({"command": "notifications_list"})
        assert [n for n in notifs["items"] if n.get("category") in ("merchant", "action_aborted")] == []
