"""Unit tests for EV-optimal Christmas Event auto-spend policy, buff persistence, and Commander hook."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import logging
from pathlib import Path
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from backend.core.christmas_event import (
    CHRISTMAS_EVENT_META_KEY,
    normalize_christmas_event_state,
)
from backend.core.christmas_spend_policy import (
    choose_christmas_shop_auto_spend,
    compute_auto_spend_buff_reserves,
    resolve_active_research_remaining_seconds,
)
from backend.core.config import StrategyConfig, save_strategy_config
from backend.core.model import (
    EnergyBalance,
    GameState,
    PlanetState,
    PlannedAction,
    QueueJob,
    Resources,
)
from backend.core.settings import SettingsValidationError, validate_config_patch
from backend.runtime.bridge import GameApiBridge
from backend.runtime.commander import (
    BotControlSnapshot,
    maybe_auto_spend_christmas_gifts_in_batch,
    run_post_tick_maintenance,
)

_NOW: float = 1_796_120_000.0  # 2026-12-01 ~10:13 UTC


def _shuffled_live_offers() -> list[dict[str, object]]:
    """Mirror real `eventshop_2026-12-01.html` offer catalog with shifted indices to prove dynamic lookup."""
    return [
        {"tier": 1, "tier_color": "green", "name": "add +10 to Gift-Counter", "cost": 250, "idx": 1},
        {"tier": 1, "tier_color": "green", "name": "Buy with 50 Urplasma", "cost": 100, "idx": 2},
        {"tier": 1, "tier_color": "green", "name": "Int. Transmitter Free-Game", "cost": 250, "idx": 11},
        {"tier": 1, "tier_color": "green", "name": "2x Multi-Production (12 hours)", "cost": 1000, "idx": 12},
        {"tier": 1, "tier_color": "green", "name": "4 hours (active) research time reduction", "cost": 300, "idx": 14},
        {"tier": 1, "tier_color": "green", "name": "Inactive Farmer (+50% steal) (24 hours)", "cost": 1000, "idx": 15},
        {
            "tier": 1,
            "tier_color": "green",
            "name": "20% faster flights (24 hours)\nRecycle-, Colonize-, Transport-, Inactive-attack- und Event-flights",
            "cost": 500,
            "idx": 17,
        },
        {"tier": 2, "tier_color": "blue", "name": "add +20 to Gift-Counter", "cost": 250, "idx": 3},
        {"tier": 2, "tier_color": "blue", "name": "Int. Transmitter Free-Game", "cost": 150, "idx": 20},
        {"tier": 2, "tier_color": "blue", "name": "2x Multi-Production (24 hours)", "cost": 1000, "idx": 21},
        {"tier": 2, "tier_color": "blue", "name": "10 hours (active) research time reduction", "cost": 300, "idx": 25},
        {"tier": 2, "tier_color": "blue", "name": "Inactive Farmer (+50% steal) (24 hours)", "cost": 500, "idx": 26},
        {
            "tier": 2,
            "tier_color": "blue",
            "name": "20% faster flights (24 hours)\nRecycle-, Colonize-, Transport-, Inactive-attack- und Event-flights",
            "cost": 300,
            "idx": 28,
        },
        {"tier": 3, "tier_color": "yellow", "name": "add +100 to Gift-Counter", "cost": 250, "idx": 4},
        {"tier": 3, "tier_color": "yellow", "name": "3x Multi-Production (24 hours)", "cost": 250, "idx": 30},
        {"tier": 3, "tier_color": "yellow", "name": "5x Multi-Production (24 hours)", "cost": 1000, "idx": 31},
        {
            "tier": 3,
            "tier_color": "yellow",
            "name": "48 hours (active) research time reduction",
            "cost": 300,
            "idx": 35,
        },
        {"tier": 3, "tier_color": "yellow", "name": "Inactive Farmer (+50% steal) (24 hours)", "cost": 100, "idx": 36},
        {"tier": 3, "tier_color": "yellow", "name": "20% faster flights (24 hours)", "cost": 50, "idx": 38},
        {"tier": 4, "tier_color": "red", "name": "3x Multi-Production (24 hours)", "cost": 150, "idx": 40},
        {"tier": 4, "tier_color": "red", "name": "5x Multi-Production (24 hours)", "cost": 250, "idx": 41},
    ]


def _make_state(
    *,
    speedup_factor: float | None = 20.0,
    research_remaining_s: float | None = None,
    research_finish_ts: float | None = None,
    now_ts: float = _NOW,
) -> GameState:
    cap = Resources(pig_iron=1_000_000, metal=1_000_000, kryptonite=1_000_000, spice=1_000_000)
    queues: tuple[QueueJob, ...] = ()
    if research_remaining_s is not None or research_finish_ts is not None:
        queues = (
            QueueJob(
                category="research",
                name="Mining technology L14",
                remaining_seconds=research_remaining_s,
                finish_ts=research_finish_ts,
            ),
        )
    return GameState(
        universe_id=31,
        user_id=9,
        nickname="cmdr",
        active_planet_id=101,
        speedup_factor=speedup_factor,
        planets=(
            PlanetState(
                planet_id=101,
                name="Hub",
                coords="02:380:12",
                planet_type="normal",
                temperature=20,
                fields_used=200,
                fields_max=269,
                resources=Resources(pig_iron=50_000, metal=50_000, kryptonite=50_000, spice=50_000),
                storage=cap,
                energy=EnergyBalance(produced=1000, used=500),
            ),
        ),
        active_queues=queues,
        fleet_alerts=(),
        timestamp=now_ts,
    )


def test_christmas_auto_spend_setting_default_and_validation() -> None:
    assert StrategyConfig().christmas_auto_spend_auto is False
    ok = validate_config_patch({"christmas_auto_spend_auto": True}, strict_bools=True)
    assert ok["christmas_auto_spend_auto"] is True
    with pytest.raises(SettingsValidationError):
        validate_config_patch({"christmas_auto_spend_auto": "true"}, strict_bools=True)


def test_policy_priority_1_and_2_buffs_prefer_yellow_blue_green_and_respect_allow_raids() -> None:
    offers = _shuffled_live_offers()

    # Priority 1 prefers 50Y -> 300B -> 500G for 20% faster flights when expired/near expiry.
    d_y = choose_christmas_shop_auto_spend(
        {
            "offers": offers,
            "gifts": {"green": 1200, "blue": 900, "yellow": 50, "red": 0},
            "faster_flights_until_ts": _NOW + 1800.0,
        },
        enabled=True,
        allow_raids=True,
        speedup_factor=20.0,
        now_ts=_NOW,
    )
    assert d_y is not None and d_y.tier == 3 and d_y.idx == 38 and d_y.amount == 1

    d_b = choose_christmas_shop_auto_spend(
        {
            "offers": offers,
            "gifts": {"green": 1200, "blue": 300, "yellow": 40, "red": 0},
            "faster_flights_until_ts": 0.0,
        },
        enabled=True,
        allow_raids=True,
        speedup_factor=20.0,
        now_ts=_NOW,
    )
    assert d_b is not None and d_b.tier == 2 and d_b.idx == 28 and d_b.amount == 1

    d_g = choose_christmas_shop_auto_spend(
        {
            "offers": offers,
            "gifts": {"green": 500, "blue": 299, "yellow": 0, "red": 0},
            "faster_flights_until_ts": 0.0,
        },
        enabled=True,
        allow_raids=True,
        speedup_factor=20.0,
        now_ts=_NOW,
    )
    assert d_g is not None and d_g.tier == 1 and d_g.idx == 17 and d_g.amount == 1

    # Priority 2: once faster flights is healthy (> now + 1800), buy Inactive Farmer ONLY if allow_raids=True.
    ch_farmer = {
        "offers": offers,
        "gifts": {"green": 1000, "blue": 500, "yellow": 100, "red": 0},
        "faster_flights_until_ts": _NOW + 1801.0,
        "inactive_farmer_until_ts": _NOW + 1800.0,
    }
    # Default hold_for_research_reduction=True skips Inactive Farmer (allow_raids=False) and HOLDS gifts for research.
    d_no_raids_hold = choose_christmas_shop_auto_spend(
        ch_farmer,
        enabled=True,
        allow_raids=False,
        speedup_factor=20.0,
        active_research_remaining_seconds=None,
        now_ts=_NOW,
    )
    assert d_no_raids_hold is None

    # With hold_for_research_reduction=False, allow_raids=False still skips Farmer and falls back to IDT.
    d_no_raids = choose_christmas_shop_auto_spend(
        ch_farmer,
        enabled=True,
        allow_raids=False,
        speedup_factor=20.0,
        active_research_remaining_seconds=None,
        hold_for_research_reduction=False,
        now_ts=_NOW,
    )
    assert d_no_raids is not None and d_no_raids.category == "transmitter_free_game"

    d_farmer_y = choose_christmas_shop_auto_spend(
        ch_farmer, enabled=True, allow_raids=True, speedup_factor=20.0, now_ts=_NOW
    )
    assert d_farmer_y is not None and d_farmer_y.tier == 3 and d_farmer_y.idx == 36 and d_farmer_y.amount == 1

    d_farmer_b = choose_christmas_shop_auto_spend(
        {**ch_farmer, "gifts": {"green": 1000, "blue": 500, "yellow": 90, "red": 0}},
        enabled=True,
        allow_raids=True,
        speedup_factor=20.0,
        now_ts=_NOW,
    )
    assert d_farmer_b is not None and d_farmer_b.tier == 2 and d_farmer_b.idx == 26 and d_farmer_b.amount == 1

    d_farmer_g = choose_christmas_shop_auto_spend(
        {**ch_farmer, "gifts": {"green": 1000, "blue": 499, "yellow": 0, "red": 0}},
        enabled=True,
        allow_raids=True,
        speedup_factor=20.0,
        now_ts=_NOW,
    )
    assert d_farmer_g is not None and d_farmer_g.tier == 1 and d_farmer_g.idx == 15 and d_farmer_g.amount == 1


def test_policy_priority_3_research_cuts_buff_reserves_and_batch_caps() -> None:
    offers = _shuffled_live_offers()

    # Exact 12h reserve calculations:
    rb1, rg1 = compute_auto_spend_buff_reserves(
        {"blue": 250},
        allow_raids=True,
        faster_flights_until_ts=_NOW + 3600.0,
        inactive_farmer_until_ts=_NOW + 3600.0,
        now_ts=_NOW,
    )
    assert (rb1, rg1) == (800, 500)

    rb2, rg2 = compute_auto_spend_buff_reserves(
        {"blue": 300},
        allow_raids=False,
        faster_flights_until_ts=_NOW + 3600.0,
        inactive_farmer_until_ts=_NOW + 3600.0,
        now_ts=_NOW,
    )
    assert (rb2, rg2) == (300, 0)

    # Both buffs expire in 4h (<= 12h), so 800B reserved. With blue=1000 -> spendable_blue=200 < 300;
    # green=500 -> blue >= 300 so reserve_green=0 -> picks 1x 4h green cut!
    d_res = choose_christmas_shop_auto_spend(
        {
            "offers": offers,
            "gifts": {"green": 500, "blue": 1000, "yellow": 0, "red": 0},
            "faster_flights_until_ts": _NOW + 4 * 3600.0,
            "inactive_farmer_until_ts": _NOW + 4 * 3600.0,
        },
        enabled=True,
        allow_raids=True,
        speedup_factor=20.0,
        active_research_remaining_seconds=100.0 * 3600.0,
        now_ts=_NOW,
    )
    assert d_res is not None and d_res.tier == 1 and d_res.idx == 14 and d_res.amount == 1

    # Buffs > 12h healthy -> 0 reserves, Yellow 48h cut capped at min(3, max_safe).
    d_y3 = choose_christmas_shop_auto_spend(
        {
            "offers": offers,
            "gifts": {"green": 0, "blue": 0, "yellow": 1200, "red": 0},
            "faster_flights_until_ts": _NOW + 13 * 3600.0,
            "inactive_farmer_until_ts": _NOW + 13 * 3600.0,
        },
        enabled=True,
        allow_raids=True,
        speedup_factor=20.0,
        active_research_remaining_seconds=200.0 * 3600.0,
        now_ts=_NOW,
    )
    assert d_y3 is not None and d_y3.tier == 3 and d_y3.idx == 35 and d_y3.amount == 3

    # Blue 10h batch capped by remaining research time: 21h left -> max_safe=2 (leaves 1h >= 600s).
    d_b2 = choose_christmas_shop_auto_spend(
        {
            "offers": offers,
            "gifts": {"green": 0, "blue": 2000, "yellow": 0, "red": 0},
            "faster_flights_until_ts": _NOW + 13 * 3600.0,
            "inactive_farmer_until_ts": _NOW + 13 * 3600.0,
        },
        enabled=True,
        allow_raids=True,
        speedup_factor=20.0,
        active_research_remaining_seconds=21.0 * 3600.0,
        now_ts=_NOW,
    )
    assert d_b2 is not None and d_b2.tier == 2 and d_b2.idx == 25 and d_b2.amount == 2

    # 4h*3600 + 599s fails 600s buffer -> does NOT cut; default hold_for_research_reduction=True HOLDS gifts!
    d_short_hold = choose_christmas_shop_auto_spend(
        {
            "offers": offers,
            "gifts": {"green": 350, "blue": 150, "yellow": 0, "red": 0},
            "faster_flights_until_ts": _NOW + 13 * 3600.0,
            "inactive_farmer_until_ts": _NOW + 13 * 3600.0,
        },
        enabled=True,
        allow_raids=True,
        speedup_factor=20.0,
        active_research_remaining_seconds=4 * 3600.0 + 599.0,
        now_ts=_NOW,
    )
    assert d_short_hold is None

    # With hold_for_research_reduction=False, falls through cleanly to IDT!
    d_short = choose_christmas_shop_auto_spend(
        {
            "offers": offers,
            "gifts": {"green": 350, "blue": 150, "yellow": 0, "red": 0},
            "faster_flights_until_ts": _NOW + 13 * 3600.0,
            "inactive_farmer_until_ts": _NOW + 13 * 3600.0,
        },
        enabled=True,
        allow_raids=True,
        speedup_factor=20.0,
        active_research_remaining_seconds=4 * 3600.0 + 599.0,
        hold_for_research_reduction=False,
        now_ts=_NOW,
    )
    assert d_short is not None and d_short.category == "transmitter_free_game"
    assert d_short.tier == 2 and d_short.idx == 20 and d_short.amount == 1


def test_policy_priority_4_holds_for_qualifying_research_and_priority_5_multi_prod_rules() -> None:
    offers = _shuffled_live_offers()

    # Qualifying 10d research holds 150B / 250G instead of burning on IDT prematurely.
    d_hold = choose_christmas_shop_auto_spend(
        {
            "offers": offers,
            "gifts": {"green": 250, "blue": 150, "yellow": 0, "red": 0},
            "faster_flights_until_ts": _NOW + 13 * 3600.0,
            "inactive_farmer_until_ts": _NOW + 13 * 3600.0,
        },
        enabled=True,
        allow_raids=True,
        speedup_factor=20.0,
        active_research_remaining_seconds=240.0 * 3600.0,
        now_ts=_NOW,
    )
    assert d_hold is None

    # No IDT offers left + speedup_factor=20 -> Multi-Production MUST stay unused!
    no_idt_offers = [o for o in offers if "Transmitter" not in str(o["name"])]
    d_20x = choose_christmas_shop_auto_spend(
        {
            "offers": no_idt_offers,
            "gifts": {"green": 2000, "blue": 2000, "yellow": 1000, "red": 250},
            "faster_flights_until_ts": _NOW + 13 * 3600.0,
            "inactive_farmer_until_ts": _NOW + 13 * 3600.0,
        },
        enabled=True,
        allow_raids=True,
        speedup_factor=20.0,
        active_research_remaining_seconds=None,
        now_ts=_NOW,
    )
    assert d_20x is None

    # Default hold_for_research_reduction=True holds gifts instead of multi-prod when research-cut offers exist.
    assert (
        choose_christmas_shop_auto_spend(
            {
                "offers": no_idt_offers,
                "gifts": {"green": 2000, "blue": 2000, "yellow": 1000, "red": 0},
                "faster_flights_until_ts": _NOW + 13 * 3600.0,
                "inactive_farmer_until_ts": _NOW + 13 * 3600.0,
            },
            enabled=True,
            allow_raids=True,
            speedup_factor=1.0,
            active_research_remaining_seconds=None,
            now_ts=_NOW,
        )
        is None
    )

    # speedup_factor=1.0 with hold_for_research_reduction=False (or no research-cut offers) -> Multi-Prod allowed,
    # prefers 3x @ 250Y over 5x @ 1000Y, and respects boost-day hold!
    d_1x_y = choose_christmas_shop_auto_spend(
        {
            "offers": no_idt_offers,
            "gifts": {"green": 2000, "blue": 2000, "yellow": 1000, "red": 0},
            "faster_flights_until_ts": _NOW + 13 * 3600.0,
            "inactive_farmer_until_ts": _NOW + 13 * 3600.0,
        },
        enabled=True,
        allow_raids=True,
        speedup_factor=1.0,
        active_research_remaining_seconds=None,
        hold_for_research_reduction=False,
        now_ts=_NOW,
    )
    assert d_1x_y is not None and d_1x_y.tier == 3 and d_1x_y.idx == 30 and "3x" in d_1x_y.offer_name

    no_res_or_idt_offers = [o for o in no_idt_offers if "research" not in str(o["name"]).lower()]
    d_1x_no_res = choose_christmas_shop_auto_spend(
        {
            "offers": no_res_or_idt_offers,
            "gifts": {"green": 2000, "blue": 2000, "yellow": 1000, "red": 0},
            "faster_flights_until_ts": _NOW + 13 * 3600.0,
            "inactive_farmer_until_ts": _NOW + 13 * 3600.0,
        },
        enabled=True,
        allow_raids=True,
        speedup_factor=1.0,
        active_research_remaining_seconds=None,
        hold_for_research_reduction=True,
        now_ts=_NOW,
    )
    assert d_1x_no_res is not None and d_1x_no_res.tier == 3 and d_1x_no_res.idx == 30

    # Inside boost_day_start_utc hold window (within +-24h of 2026-12-01T18:00Z) -> blocked!
    d_held_bd = choose_christmas_shop_auto_spend(
        {
            "offers": no_idt_offers,
            "gifts": {"green": 2000, "blue": 2000, "yellow": 1000, "red": 250},
            "faster_flights_until_ts": _NOW + 13 * 3600.0,
            "inactive_farmer_until_ts": _NOW + 13 * 3600.0,
        },
        enabled=True,
        allow_raids=True,
        speedup_factor=1.0,
        active_research_remaining_seconds=None,
        hold_for_research_reduction=False,
        boost_day_start_utc="2026-12-01T18:00Z",
        now_ts=_NOW,
    )
    assert d_held_bd is None


def test_policy_cooldown_disabled_and_forbidden_traps_rejected() -> None:
    traps_only = [
        {"tier": 1, "tier_color": "green", "name": "add +10 to Gift-Counter", "cost": 10, "idx": 8},
        {"tier": 1, "tier_color": "green", "name": "get Santa-Gifts now", "cost": 10, "idx": 9},
        {"tier": 2, "tier_color": "blue", "name": "100 Urplasma bonus", "cost": 10, "idx": 10},
    ]
    assert (
        choose_christmas_shop_auto_spend(
            {"offers": traps_only, "gifts": {"green": 999, "blue": 999, "yellow": 999, "red": 999}},
            enabled=True,
            allow_raids=True,
            speedup_factor=1.0,
            now_ts=_NOW,
        )
        is None
    )

    offers = _shuffled_live_offers()
    assert (
        choose_christmas_shop_auto_spend(
            {"offers": offers, "gifts": {"green": 500}, "auto_spend_last_ts": _NOW - 299.0},
            enabled=True,
            allow_raids=True,
            now_ts=_NOW,
        )
        is None
    )
    assert (
        choose_christmas_shop_auto_spend(
            {"offers": offers, "gifts": {"green": 500}, "auto_spend_last_ts": _NOW - 300.0},
            enabled=True,
            allow_raids=True,
            now_ts=_NOW,
        )
        is not None
    )
    assert (
        choose_christmas_shop_auto_spend(
            {"offers": offers, "gifts": {"green": 500}, "last_error_ts": _NOW - 10.0},
            enabled=True,
            allow_raids=True,
            now_ts=_NOW,
        )
        is None
    )
    assert (
        choose_christmas_shop_auto_spend(
            {"offers": offers, "gifts": {"green": 500}},
            enabled=False,
            allow_raids=True,
            now_ts=_NOW,
        )
        is None
    )


def test_buff_timer_persistence_omits_when_zero_and_records_on_verified_live_buy(tmp_path: Path) -> None:
    empty_norm = normalize_christmas_event_state({}, now_ts=_NOW)
    assert "faster_flights_until_ts" not in empty_norm
    assert "inactive_farmer_until_ts" not in empty_norm
    assert "auto_spend_last_ts" not in empty_norm

    def _offer_row(tier: int, name: str, cost: int, idx: int) -> str:
        return (
            f'<table class="noshadow nachricht"><tr><td>{name}</td><td>'
            f'<div style="display:none;" id="gold-amount{tier}-{idx}">'
            f'<input id="gold-amount{tier}-{idx}-input" value="1"/>'
            f'<input type="button" value="continue" onclick="buy_pack({tier}, \'{name}\', {cost}, {idx}, \'gold-amount{tier}-{idx}-input\');"/>'
            f"</div>"
            f"<a href=\"javascript:buy_pack({tier}, '{name}', {cost}, {idx});\"><b>{cost}</b></a>"
            f"</td></tr></table>"
        )

    def _render_shop(gifts: tuple[int, int, int, int]) -> str:
        g, b, y, r = gifts
        hdr = (
            '<div class="header-wrapper"><div onclick="location.href=\'indexInternal.es?action=internalEventShop&amp;sid=S1\';">'
            f'<table><tr><td><img src="/img/events/gifts/gift_1_25.png"/></td><td>{g}</td>'
            f'<td><img src="/img/events/gifts/gift_3_25.png"/></td><td>{y}</td></tr>'
            f'<tr><td><img src="/img/events/gifts/gift_2_25.png"/></td><td>{b}</td>'
            f'<td><img src="/img/events/gifts/gift_4_25.png"/></td><td>{r}</td></tr></table></div></div>'
        )
        c1 = _offer_row(1, "Int. Transmitter Free-Game", 250, 0)
        c2 = _offer_row(2, "Inactive Farmer (+50% steal) (24 hours)", 500, 6) + _offer_row(
            2, "20% faster flights (24 hours)", 300, 8
        )
        return (
            f"<html><body>{hdr}"
            '<div id="robot"><h3>Working</h3><div id="robot-cd">01:40:00</div></div>'
            f'<div id="shop"><div id="gift-cat-1">{c1}</div><div id="gift-cat-2">{c2}</div></div>'
            "</body></html>"
        )

    class _FakeShopClient:
        def __init__(self) -> None:
            self.driver = None
            self.last_header_gifts = None
            self.last_advent_status = None
            self.last_home_html = None
            self.gifts = [500, 900, 10, 0]
            self.fail_deduct = False
            self.html = _render_shop(tuple(self.gifts))  # type: ignore[arg-type]

        def __enter__(self) -> _FakeShopClient:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read_full_snapshot(self, **_kw: object) -> GameState:
            return _make_state()

        def open_header_bar_action(self, action: str, *, priority: str = "interactive") -> str:
            _ = priority
            return self.navigate_menu(action)

        def navigate_menu(self, action: str, **_kw: object) -> str:
            assert action == "internalEventShop"
            self.html = _render_shop(tuple(self.gifts))  # type: ignore[arg-type]
            return self.html

        def execute_js(self, script: str, *_args: object) -> object:
            return True

        def switch_to_game_frame(self) -> None:
            return None

        def handle_shop_confirm_or_spend(self, tier: int, amount: int, cost: int) -> None:
            if not self.fail_deduct:
                self.gifts[tier - 1] -= amount * cost
            self.html = _render_shop(tuple(self.gifts))  # type: ignore[arg-type]

    client = _FakeShopClient()

    # Use monkeypatched executor on GameApiBridge to test `_finalize_live_purchase` & meta survival across shop refresh.
    cfg_path = tmp_path / "cfg.json"
    save_strategy_config(StrategyConfig(planner_mode="priority", max_planets=3), cfg_path)
    br = GameApiBridge(
        debug_port=9222,
        db_path=str(tmp_path / "shop_timers.db"),
        log_dir=tmp_path / "logs",
        config_path=cfg_path,
        client_factory=lambda _port: client,  # type: ignore[arg-type, return-value]
    )
    try:
        br.state_cache.record_state(_make_state(), fetched_home=True)
        # Before any purchase, /bot_status omits 0 buff timers.
        bc0 = br.get_bot_control()
        assert "faster_flights_until_ts" not in bc0["christmas_event"]
        assert "auto_spend_last_ts" not in bc0["christmas_event"]

        from backend.parsing.christmas_event import parse_christmas_event_shop

        def _fake_exec(
            _exec_ctx: object, cli: _FakeShopClient, *, tier: int, idx: int, amount: int, **_kw: object
        ) -> object:
            before_html = cli.navigate_menu("internalEventShop")
            parsed_b = parse_christmas_event_shop(before_html)
            offer = next(o for o in parsed_b.offers if o.tier == tier and o.idx == idx)
            cli.handle_shop_confirm_or_spend(tier, amount, offer.cost)
            after_html = _render_shop(tuple(cli.gifts))  # type: ignore[arg-type]
            parsed_a = parse_christmas_event_shop(after_html)
            return SimpleNamespace(
                before_html=before_html,
                after_html=after_html,
                before_offer=offer,
                before_gifts=dict(parsed_b.gifts or {}),
                after_gifts=dict(parsed_a.gifts or {}),
                confirm_handled=True,
                confirm_text="Are you sure?",
            )

        with (
            patch.object(br.ctx, "is_browser_port_open", return_value=True),
            patch(
                "backend.runtime.bridge._christmas_shop.execute_buy_christmas_offer_impl",
                side_effect=_fake_exec,
            ),
        ):
            # Dry-run block never sets auto_spend_last_ts.
            dry_miss = br.handle_command({"command": "buy_christmas_offer", "tier": 2, "idx": 99, "amount": 1})
            assert dry_miss["ok"] is False
            assert "auto_spend_last_ts" not in dry_miss["status"]

            # Failed balance verification keeps buff timers unset, while persisting auto_spend_last_ts cooldown!
            client.fail_deduct = True
            fail_res = br.handle_command(
                {"command": "buy_christmas_offer", "tier": 2, "idx": 8, "amount": 1, "dry_run": False}
            )
            assert fail_res["ok"] is False and fail_res["blocked_reason"] == "balance_verification_failed"
            assert "faster_flights_until_ts" not in br.get_bot_control()["christmas_event"]
            err_cd_ts = float(fail_res["status"]["auto_spend_last_ts"])
            assert err_cd_ts > 0.0
            assert (
                choose_christmas_shop_auto_spend(
                    {**fail_res["status"], "offers": _shuffled_live_offers(), "gifts": {"green": 500, "blue": 900}},
                    enabled=True,
                    allow_raids=True,
                    now_ts=err_cd_ts + 10.0,
                )
                is None
            )

            # Successful verified live buy persists faster_flights_until_ts and auto_spend_last_ts!
            client.fail_deduct = False
            ok_res = br.handle_command(
                {"command": "buy_christmas_offer", "tier": 2, "idx": 8, "amount": 1, "dry_run": False}
            )
            assert ok_res["ok"] is True and ok_res["balance_verified"] is True
            ch_after = ok_res["status"]
            assert float(ch_after["auto_spend_last_ts"]) > 0.0
            assert float(ch_after["faster_flights_until_ts"]) >= float(ch_after["auto_spend_last_ts"]) + 86390.0

            # Also verify Inactive Farmer persistence!
            ok_farmer = br.handle_command(
                {"command": "buy_christmas_offer", "tier": 2, "idx": 6, "amount": 1, "dry_run": False}
            )
            assert ok_farmer["ok"] is True and ok_farmer["balance_verified"] is True
            assert float(ok_farmer["status"]["inactive_farmer_until_ts"]) >= (
                float(ok_farmer["status"]["auto_spend_last_ts"]) + 86390.0
            )

            # Subsequent shop refresh (`run_gift_o_mat(refresh=True)`) preserves both buff timers!
            ref_res = br.handle_command({"command": "run_gift_o_mat", "refresh": True})
            assert float(ref_res["status"]["faster_flights_until_ts"]) == pytest.approx(
                float(ch_after["faster_flights_until_ts"])
            )
            assert float(ref_res["status"]["inactive_farmer_until_ts"]) == pytest.approx(
                float(ok_farmer["status"]["inactive_farmer_until_ts"])
            )
            assert br.ctx.db is not None
            persisted = br.ctx.db.load_meta_json(CHRISTMAS_EVENT_META_KEY)
            assert isinstance(persisted, dict)
            assert float(persisted["faster_flights_until_ts"]) > 0.0
            assert float(persisted["inactive_farmer_until_ts"]) > 0.0
    finally:
        br.close()


def test_commander_auto_spend_hook_guards_and_execution() -> None:
    sent_cmds: list[dict[str, object]] = []

    class _CmdApi:
        def send_command(self, payload: dict[str, object]) -> dict[str, object]:
            sent_cmds.append(dict(payload))
            return {"ok": True, "executed": True}

    lgr = logging.getLogger("test_auto_spend_cmd")
    offers = _shuffled_live_offers()
    # Deterministic non-23:59 UTC timestamp for blocked_cases so quiet-hours guard ("00:00-23:59") never flakes at 23:59 UTC.
    blocked_now = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    st_res_blocked = _make_state(
        speedup_factor=20.0, research_finish_ts=blocked_now + 240.0 * 3600.0, now_ts=blocked_now
    )
    assert resolve_active_research_remaining_seconds(st_res_blocked, now_ts=blocked_now) == pytest.approx(
        240.0 * 3600.0
    )

    snap_blocked_base = BotControlSnapshot(
        paused=False,
        strategy_config_raw={"christmas_auto_spend_auto": True, "allow_raids": True},
        christmas_event={
            "enabled": True,
            "due": False,
            "offers": offers,
            "gifts": {"green": 1000, "blue": 600, "yellow": 0, "red": 0},
            "faster_flights_until_ts": blocked_now + 3600.0 * 14.0,
            "inactive_farmer_until_ts": blocked_now + 3600.0 * 14.0,
        },
        advent_calendar={"enabled": True, "due": False, "daily_login_bonus_present": False},
    )

    # All blocking guards -> 0 browser calls:
    blocked_cases = [
        (replace(snap_blocked_base, strategy_config_raw={"christmas_auto_spend_auto": False}), {}),
        (replace(snap_blocked_base, paused=True), {}),
        (replace(snap_blocked_base, captcha_blocked=True), {}),
        (replace(snap_blocked_base, login_blocked=True), {}),
        (snap_blocked_base, {"probation_active": True}),
        (replace(snap_blocked_base, hostile_alert_active=True), {}),
        (replace(snap_blocked_base, advent_calendar={"daily_login_bonus_present": True}), {}),
        (
            replace(
                snap_blocked_base,
                strategy_config_raw={"christmas_auto_spend_auto": True, "operator_quiet_hours_utc": "00:00-23:59"},
            ),
            {},
        ),
        (
            snap_blocked_base,
            {
                "next_action": PlannedAction(
                    priority="P1",
                    kind="BUILD",
                    planet_id=101,
                    planet_coords="02:380:12",
                    target_name="Metal mine",
                    reason="p1",
                    executable_now=True,
                )
            },
        ),
    ]
    for s_case, kw in blocked_cases:
        assert (
            maybe_auto_spend_christmas_gifts_in_batch(
                _CmdApi(),  # type: ignore[arg-type]
                snapshot=s_case,
                state=st_res_blocked,
                next_action=kw.get("next_action"),  # type: ignore[arg-type]
                effective_live=True,
                probation_active=bool(kw.get("probation_active", False)),
                logger=lgr,
                now_ts=blocked_now,
            )
            is False
        )
    assert sent_cmds == []

    wall_now = time.time()
    st_res = _make_state(speedup_factor=20.0, research_finish_ts=wall_now + 240.0 * 3600.0, now_ts=wall_now)
    snap_ok = BotControlSnapshot(
        paused=False,
        strategy_config_raw={"christmas_auto_spend_auto": True, "allow_raids": True},
        christmas_event={
            "enabled": True,
            "due": False,
            "offers": offers,
            "gifts": {"green": 1000, "blue": 600, "yellow": 0, "red": 0},
            "faster_flights_until_ts": wall_now + 3600.0 * 14.0,
            "inactive_farmer_until_ts": wall_now + 3600.0 * 14.0,
        },
        advent_calendar={"enabled": True, "due": False, "daily_login_bonus_present": False},
    )

    # When Gift-O-Mat runs on a tick (`due=True`), auto-spend yields until next tick so stale offers aren't spent.
    snap_due = replace(snap_ok, christmas_event={**dict(snap_ok.christmas_event or {}), "due": True})
    run_post_tick_maintenance(
        _CmdApi(),  # type: ignore[arg-type]
        snapshot=snap_due,
        state=st_res,
        actual_action=None,
        actual_result=None,
        next_action=None,
        outcomes=[],
        sleep_s=30.0,
        eff_min_interval_s=5.0,
        run_loop=True,
        effective_live=True,
        probation_active=False,
        logger=lgr,
        strategy_cfg=StrategyConfig(christmas_auto_spend_auto=True, allow_raids=True),
    )
    assert sent_cmds == [{"command": "run_gift_o_mat", "dry_run": False, "auto": True}]

    # Eligible via `run_post_tick_maintenance` (`due=False`): picks 2x 10h research cut (600B // 300B = 2)!
    sent_cmds.clear()
    run_post_tick_maintenance(
        _CmdApi(),  # type: ignore[arg-type]
        snapshot=snap_ok,
        state=st_res,
        actual_action=None,
        actual_result=None,
        next_action=None,
        outcomes=[],
        sleep_s=30.0,
        eff_min_interval_s=5.0,
        run_loop=True,
        effective_live=True,
        probation_active=False,
        logger=lgr,
        strategy_cfg=StrategyConfig(christmas_auto_spend_auto=True, allow_raids=True),
    )
    assert sent_cmds == [{"command": "buy_christmas_offer", "tier": 2, "idx": 25, "amount": 2, "dry_run": False}]
