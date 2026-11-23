"""End-to-end tests for Merchant Assistant (`merchant_trade`, fee guard, Offer flow, cooldown, telemetry)."""

from __future__ import annotations

import math

import pytest
import requests

from backend.core.config import StrategyConfig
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
    with E2ETestHarness(server=server_on, clock=clock, config=StrategyConfig()) as h:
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
