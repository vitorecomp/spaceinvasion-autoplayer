"""Tests for Gift-O-Mat auto-credit accounting and guarded `buy_christmas_offer` (including headless Chrome)."""

from __future__ import annotations

from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import shutil
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

from backend.core.config import StrategyConfig, save_strategy_config
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.parsing.christmas_event import parse_event_shop_offers
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge import GameApiBridge
from backend.session.executor import ActionExecutor, execute_buy_christmas_offer_impl


def _sample_state() -> GameState:
    cap = Resources(pig_iron=1_000_000, metal=1_000_000, kryptonite=1_000_000, spice=1_000_000)
    return GameState(
        universe_id=31,
        user_id=9,
        nickname="cmdr",
        active_planet_id=101,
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
        active_queues=(),
        fleet_alerts=(),
        timestamp=time.time(),
    )


def _offer_row_html(tier: int, name: str, cost: int, idx: int) -> str:
    inp_id = f"gold-amount{tier}-{idx}-input"
    div_id = f"gold-amount{tier}-{idx}"
    return (
        f'<table width="100%" class="noshadow nachricht" cellspacing="0"><tbody><tr>'
        f"<td> {name} </td>"
        f'<td align="right"><div style="position:relative;">'
        f'<div style="display:none;" id="{div_id}">'
        f"<table><tbody><tr><td>Amount</td>"
        f'<td><input type="text" value="1" id="{inp_id}" maxlength="3"></td>'
        f'<td><input type="button" value="continue" '
        f"onclick=\"buy_pack({tier}, '{name}',{cost}, {idx}, '{inp_id}');\"></td>"
        f"</tr></tbody></table></div></div>"
        f"<a href=\"javascript:buy_pack({tier}, '{name}',{cost}, {idx});\">"
        f"<table><tbody><tr><td><b>{cost}</b></td>"
        f'<td><img src="/img/events/gifts/gift_{tier}_25.png"/></td></tr></tbody></table></a>'
        f"</td></tr></tbody></table>"
    )


def _shop_html(*, gifts: tuple[int, int, int, int] = (1200, 800, 19, 0), robot_state: str = "idle") -> str:
    g, b, y, r = gifts
    header = (
        '<div class="header-wrapper"><div onclick="location.href=\'indexInternal.es?action=internalEventShop&amp;sid=SEC1\';">'
        f'<table><tbody><tr><td><img src="/img/events/gifts/gift_1_25.png"/></td><td>{g}</td>'
        f'<td><img src="/img/events/gifts/gift_3_25.png"/></td><td>{y}</td></tr>'
        f'<tr><td><img src="/img/events/gifts/gift_2_25.png"/></td><td>{b}</td>'
        f'<td><img src="/img/events/gifts/gift_4_25.png"/></td><td>{r}</td></tr></tbody></table></div></div>'
    )
    if robot_state == "idle":
        robot = (
            '<div id="robot"><form name="hrobot" method="post" action="indexInternal.es?action=internalEventShop">'
            '<select name="htime"><option value="1">2 hours</option><option value="2">8 hours</option></select>'
            '<input type="submit" name="hsendBtn" value="Start" disabled="disabled"/></form></div>'
        )
    else:
        robot = '<div id="robot"><h3>Working</h3><div id="robot-cd">01:59:00</div></div>'

    cat1 = (
        _offer_row_html(1, "Int. Transmitter Free-Game", 250, 0)
        + _offer_row_html(1, "2x Multi-Production (12 hours)", 1000, 1)
        + _offer_row_html(1, "add +10 to Gift-Counter", 250, 8)
    )
    cat2 = _offer_row_html(2, "2x Multi-Production (24 hours)", 1000, 1) + _offer_row_html(
        2, "20% faster flights (24 hours)", 300, 8
    )
    tabs = (
        '<div id="shop"><div class="rahmen">'
        '<img src="/img/events/gifts/gift_1_200.png" style="cursor:pointer" onclick="chooseGiftCategory(1);">'
        '<img src="/img/events/gifts/gift_2_200.png" style="cursor:pointer" onclick="chooseGiftCategory(2);">'
        "</div>"
        f'<div id="gift-cat-1" style="display:block;">{cat1}</div>'
        f'<div id="gift-cat-2" style="display:none;">{cat2}</div>'
        "</div>"
    )
    santa = '<div onclick="gotoShop();"> get Santa-Gifts now </div>'
    return f"<html><body>{header}{robot}{tabs}{santa}</body></html>"


class _FakeAlert:
    def __init__(self, dom: dict[str, Any], text: str) -> None:
        self._dom = dom
        self.text = text

    def accept(self) -> None:
        self._dom["alert"] = None
        pending = self._dom.pop("pending_purchase", None)
        if isinstance(pending, dict) and not self._dom.get("drop_balance_fail"):
            tier = int(pending["tier"])
            total = int(pending["total"])
            if self._dom.get("reload_clears_nav_token"):
                self._dom["deferred_credit"] = (tier, total)
                self._dom["nav_token"] = None
                return
            cur = list(self._dom["gifts"])
            cur[tier - 1] = max(0, cur[tier - 1] - total)
            self._dom["gifts"] = tuple(cur)
        self._dom["nav_token"] = f"tok_{int(self._dom.get('nav_seq', 0)) + 1}"
        self._dom["nav_seq"] = int(self._dom.get("nav_seq", 0)) + 1

    def dismiss(self) -> None:
        self._dom["alert"] = None
        self._dom["alert_dismissed"] = True


class _FakeSwitchTo:
    def __init__(self, dom: dict[str, Any]) -> None:
        self._dom = dom

    @property
    def alert(self) -> _FakeAlert:
        from selenium.common.exceptions import NoAlertPresentException

        txt = self._dom.get("alert")
        if not txt:
            raise NoAlertPresentException("no alert")
        return _FakeAlert(self._dom, str(txt))


class _FakeEl:
    def __init__(self, dom: dict[str, Any], kind: str, *, attrs: dict[str, str] | None = None) -> None:
        self._dom = dom
        self._kind = kind
        self._attrs = dict(attrs or {})

    def is_displayed(self) -> bool:
        if self._kind == "cat_div":
            return int(self._attrs.get("tier", "1")) == int(self._dom.get("active_tier", 1))
        if self._kind == "buy_trigger":
            return int(self._attrs.get("tier", "1")) == int(self._dom.get("active_tier", 1))
        if self._kind in ("amount_input", "continue_btn"):
            return self._dom.get("open_popover") == (
                int(self._attrs["tier"]),
                int(self._attrs["idx"]),
            )
        return True

    def is_enabled(self) -> bool:
        return True

    def get_attribute(self, name: str) -> str | None:
        if name == "value" and self._kind == "amount_input":
            return str(self._dom.get("amount_val", "1"))
        return self._attrs.get(name)

    @property
    def text(self) -> str:
        return self._attrs.get("text", "")

    def clear(self) -> None:
        self._dom["amount_val"] = ""

    def send_keys(self, val: str) -> None:
        self._dom["amount_val"] = str(self._dom.get("amount_val", "")) + str(val)

    def click(self) -> None:
        self._dom["clicks"].append((self._kind, dict(self._attrs)))
        if self._kind == "tab":
            self._dom["active_tier"] = int(self._attrs["tier"])
        elif self._kind == "buy_trigger":
            self._dom["open_popover"] = (int(self._attrs["tier"]), int(self._attrs["idx"]))
            self._dom["amount_val"] = "1"
        elif self._kind == "continue_btn":
            tier = int(self._attrs["tier"])
            cost = int(self._attrs["cost"])
            qty = int(self._dom.get("amount_val", "1"))
            self._dom["pending_purchase"] = {"tier": tier, "total": cost * qty}
            if self._dom.get("unsafe_confirm"):
                self._dom["alert"] = "Spend 50 Urplasma to buy Santa Pack?"
            else:
                self._dom["alert"] = "Are you sure you want to purchase the following Item?"
        elif self._kind == "hrobot_start":
            self._dom["robot_state"] = "running"


class _FakeDriver:
    def __init__(self, dom: dict[str, Any]) -> None:
        self._dom = dom
        self.switch_to = _FakeSwitchTo(dom)

    @property
    def current_url(self) -> str:
        return "https://uni31.spaceinvasion.bitmeup.com/indexInternal.es?action=internalEventShop"

    @property
    def page_source(self) -> str:
        return _shop_html(gifts=tuple(self._dom["gifts"]), robot_state=str(self._dom.get("robot_state", "idle")))

    def execute_script(self, script: str, *_args: object) -> object:
        if "__siNavToken" in script:
            return self._dom.get("nav_token", "tok_0")
        if "scrollIntoView" in script:
            return None
        raise AssertionError(f"Unexpected JS call: {script}")

    def find_elements(self, _by: object, value: str) -> list[_FakeEl]:
        if "action=internalEventShop" in value:
            return [
                _FakeEl(
                    self._dom,
                    "header_shop",
                    attrs={"onclick": "location.href='indexInternal.es?action=internalEventShop&sid=SEC1';"},
                )
            ]
        if value == "gift-cat-1":
            return [_FakeEl(self._dom, "cat_div", attrs={"tier": "1"})]
        if value == "gift-cat-2":
            return [_FakeEl(self._dom, "cat_div", attrs={"tier": "2"})]
        if "chooseGiftCategory(" in value:
            for t in (1, 2, 3, 4):
                if f"chooseGiftCategory({t})" in value:
                    return [_FakeEl(self._dom, "tab", attrs={"tier": str(t), "onclick": f"chooseGiftCategory({t});"})]
            return []
        if 'a[href*="buy_pack("]' in value:
            tier = 2 if "gift-cat-2" in value else 1
            offers = parse_event_shop_offers(_shop_html(gifts=tuple(self._dom["gifts"])))
            return [
                _FakeEl(
                    self._dom,
                    "buy_trigger",
                    attrs={
                        "tier": str(o.tier),
                        "idx": str(o.idx),
                        "href": f"javascript:buy_pack({o.tier}, '{o.name}',{o.cost}, {o.idx});",
                    },
                )
                for o in offers
                if o.tier == tier
            ]
        if value.startswith("#gold-amount") and value.endswith("-input"):
            parts = value.replace("#gold-amount", "").replace("-input", "").split("-")
            return [_FakeEl(self._dom, "amount_input", attrs={"tier": parts[0], "idx": parts[1]})]
        if 'input[value="continue"]' in value:
            parts = value.split()[0].replace("#gold-amount", "").split("-")
            t, i = int(parts[0]), int(parts[1])
            offers = parse_event_shop_offers(_shop_html(gifts=tuple(self._dom["gifts"])))
            match = next(o for o in offers if o.tier == t and o.idx == i)
            return [
                _FakeEl(
                    self._dom,
                    "continue_btn",
                    attrs={
                        "tier": str(t),
                        "idx": str(i),
                        "cost": str(match.cost),
                        "value": "continue",
                        "onclick": f"buy_pack({t}, '{match.name}',{match.cost}, {i}, '{match.input_id}');",
                    },
                )
            ]
        if "htime" in value and "option" in value:
            return [_FakeEl(self._dom, "htime_opt", attrs={"value": "1"})]
        if "htime" in value:
            return []
        if "hsendBtn" in value:
            return [_FakeEl(self._dom, "hrobot_start", attrs={"name": "hsendBtn", "value": "Start"})]
        return []


class _FakeShopClient:
    def __init__(self, dom: dict[str, Any]) -> None:
        self.dom = dom
        self.driver = _FakeDriver(dom)
        self.last_header_gifts: dict[str, int] | None = None
        self.last_tutorial_escape_capture = None
        self.last_snapshot_observed_active_planet = True
        self.last_snapshot_observed_home = True

    def ensure_in_game(self, **_kw: object) -> None:
        return None

    def navigate_menu(self, action: str, **_kw: object) -> str:
        if action == "internalEventShop":
            self.dom["page"] = "eventshop"
        elif action == "internalHome":
            self.dom["page"] = "home"
        return self.driver.page_source

    def read_full_snapshot(self, **_kw: object) -> GameState:
        from backend.parsing.christmas_event import parse_header_gift_counters

        self.last_header_gifts = parse_header_gift_counters(self.driver.page_source)
        return _sample_state()

    def read_planets_overview(self, **_kw: object) -> GameState:
        return self.read_full_snapshot()

    def get_current_page_html(self) -> str:
        return self.driver.page_source

    def _switch_frame(self, _frame: str) -> None:
        return None

    def _mark_frame_navigation(self, _frame: str) -> str:
        return str(self.dom.get("nav_token", "tok_0"))

    def _wait_frame_ready(self, *_args: object, **_kwargs: object) -> str:
        self.dom.setdefault("wait_calls", []).append((_args, dict(_kwargs)))
        deferred = self.dom.pop("deferred_credit", None)
        if isinstance(deferred, tuple):
            tier, total = int(deferred[0]), int(deferred[1])
            cur = list(self.dom["gifts"])
            cur[tier - 1] = max(0, cur[tier - 1] - total)
            self.dom["gifts"] = tuple(cur)
        return self.driver.page_source

    def click(self, element: object) -> None:
        element.click()  # type: ignore[attr-defined]

    def __enter__(self) -> _FakeShopClient:
        return self

    def __exit__(self, *_args: object) -> None:
        return None


def test_gift_o_mat_auto_credit_accounting_on_running_to_idle(tmp_path: Path) -> None:
    """Running -> idle transition without Collect button increments runs_completed and logs bell delta."""
    dom: dict[str, Any] = {"gifts": (723, 276, 19, 0), "robot_state": "idle", "clicks": [], "active_tier": 1}
    cli = _FakeShopClient(dom)
    cfg_path = tmp_path / "cfg.json"
    save_strategy_config(StrategyConfig(planner_mode="priority", max_planets=3), cfg_path)
    br = GameApiBridge(
        debug_port=9222,
        db_path=str(tmp_path / "auto_credit.db"),
        log_dir=tmp_path / "logs",
        config_path=cfg_path,
        client_factory=lambda _port: cli,  # type: ignore[arg-type,return-value]
    )
    try:
        br.state_cache.record_state(_sample_state(), fetched_home=True)
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(br.ctx, "is_browser_port_open", lambda: True)
            # 1) Cycle #3 starts with G:723 B:276.
            start_res = br.handle_command({"command": "run_gift_o_mat", "dry_run": False})
            assert start_res["ok"] is True and start_res["started"] is True
            assert start_res["status"]["gift_o_mat"]["runs_completed"] == 0

            # 2) Home header already synced G:949 B:382 via home_check, then Gift-O-Mat finishes into idle!
            dom["gifts"] = (949, 382, 19, 0)
            br.handle_command({"command": "home_check"})
            dom["robot_state"] = "idle"
            next_res = br.handle_command({"command": "run_gift_o_mat", "dry_run": False})
            assert next_res["ok"] is True and next_res["started"] is True
            assert next_res["auto_collected"] is True
            assert next_res["auto_reward_text"] == "+226 green, +106 blue"
            gom = next_res["status"]["gift_o_mat"]
            assert gom["runs_completed"] == 1
            assert float(gom["last_collected_ts"]) > 0.0
            assert gom["last_reward_text"] == "+226 green, +106 blue"
            assert br.ctx.db is not None
            notifs = [n for n in br.ctx.db.get_notifications(limit=20) if n.get("category") == "christmas_event"]
            assert len(notifs) == 1
            assert notifs[0]["requires_action"] is False
            assert "+226 green, +106 blue" in str(notifs[0]["message"])

            # 3) Cycle #4 auto-credits observed via dry_run=True, refresh=True, and does NOT double-count on live Start.
            dom["gifts"] = (1049, 432, 19, 0)
            dom["robot_state"] = "idle"
            ref_res = br.handle_command({"command": "run_gift_o_mat", "refresh": True})
            assert ref_res["status"]["gift_o_mat"]["runs_completed"] == 2
            assert ref_res["status"]["gift_o_mat"]["last_reward_text"] == "+100 green, +50 blue"
            start2 = br.handle_command({"command": "run_gift_o_mat", "dry_run": False})
            assert start2["started"] is True and start2["auto_collected"] is False
            assert start2["status"]["gift_o_mat"]["runs_completed"] == 2
    finally:
        br.close()


def test_buy_christmas_offer_guards_and_live_execution(tmp_path: Path) -> None:
    """Validate parameter bounds, counter-trap refusal, balance & stacking guards, and live DOM flow."""
    dom: dict[str, Any] = {"gifts": (1200, 800, 19, 0), "robot_state": "running", "clicks": [], "active_tier": 1}
    cli = _FakeShopClient(dom)
    cfg_path = tmp_path / "cfg_buy.json"
    save_strategy_config(StrategyConfig(planner_mode="priority", max_planets=3), cfg_path)
    br = GameApiBridge(
        debug_port=9222,
        db_path=str(tmp_path / "buy.db"),
        log_dir=tmp_path / "logs",
        config_path=cfg_path,
        client_factory=lambda _port: cli,  # type: ignore[arg-type,return-value]
    )
    try:
        br.state_cache.record_state(_sample_state(), fetched_home=True)
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(br.ctx, "is_browser_port_open", lambda: True)
            with pytest.raises(ApiRequestError):
                br.handle_command({"command": "buy_christmas_offer", "tier": 5, "idx": 0})
            with pytest.raises(ApiRequestError):
                br.handle_command({"command": "buy_christmas_offer", "tier": 1, "idx": 0, "amount": 51})

            empty_dry = br.handle_command({"command": "buy_christmas_offer", "tier": 1, "idx": 1})
            assert empty_dry["ok"] is False and empty_dry["blocked_reason"] == "event_shop_catalog_empty"

            # Populate catalog via run_gift_o_mat(refresh=True), then verify dry-run makes 0 clicks.
            br.handle_command({"command": "run_gift_o_mat", "refresh": True})
            dom["clicks"] = []

            # Counter trap blocked unless allow_counter_trap=True.
            trap_dry = br.handle_command({"command": "buy_christmas_offer", "tier": 1, "idx": 8})
            assert trap_dry["ok"] is False and trap_dry["blocked_reason"] == "counter_trap_blocked"
            trap_ok = br.handle_command(
                {"command": "buy_christmas_offer", "tier": 1, "idx": 8, "allow_counter_trap": True}
            )
            assert trap_ok["ok"] is True and trap_ok["would_buy"] is True

            # Insufficient balance check.
            low_dry = br.handle_command({"command": "buy_christmas_offer", "tier": 1, "idx": 1, "amount": 2})
            assert low_dry["ok"] is False and low_dry["blocked_reason"] == "insufficient_gifts"

            # Valid dry run preview.
            ok_dry = br.handle_command({"command": "buy_christmas_offer", "tier": 1, "idx": 1, "amount": 1})
            assert ok_dry["ok"] is True and ok_dry["would_buy"] is True and ok_dry["total_cost"] == 1000
            assert ok_dry["gifts_after_expected"]["green"] == 200
            assert dom["clicks"] == []

            # Stacking guard: higher active multiplier blocks buying 2x Multi-Production.
            assert br.ctx.db is not None
            cur_ts = time.time()
            br.ctx.db.save_meta_json(
                "economy_stacking_state",
                {
                    "active_detection": {
                        "source": "inventory",
                        "bucket": "normal",
                        "factor": 5,
                        "duration_hours": 24,
                        "started_ts": cur_ts - 300.0,
                    }
                },
                ts=cur_ts,
            )
            stk_block = br.handle_command({"command": "buy_christmas_offer", "tier": 1, "idx": 1, "amount": 1})
            assert stk_block["ok"] is False and stk_block["blocked_reason"] == "stacking_active_higher_multiplier"

            # Boost-day hold window guard blocks inside configured boost_day_start_utc window.
            br.ctx.db.save_meta_json("economy_stacking_state", {}, ts=cur_ts)
            hold_iso = datetime.fromtimestamp(cur_ts + 3600.0, tz=UTC).strftime("%Y-%m-%dT%H:%M:00Z")
            br.handle_command({"command": "update_config", "config": {"boost_day_start_utc": hold_iso}})
            hold_block = br.handle_command({"command": "buy_christmas_offer", "tier": 1, "idx": 1, "amount": 1})
            assert hold_block["ok"] is False and hold_block["blocked_reason"] == "stacking_boost_day_hold_window"

            # Clear stacking/boost-day guard -> live buy succeeds on hidden tier=2 tab (amount=2 -> 600 blue).
            br.handle_command({"command": "update_config", "config": {"boost_day_start_utc": ""}})
            live_res = br.handle_command(
                {"command": "buy_christmas_offer", "tier": 2, "idx": 8, "amount": 2, "dry_run": False}
            )
            assert live_res["ok"] is True and live_res["executed"] is True and live_res["balance_verified"] is True
            assert live_res["gifts_before"]["blue"] == 800 and live_res["gifts_after"]["blue"] == 200
            assert live_res["confirm_handled"] == "accepted_alert"

            # Unsafe confirm (Urplasma) aborts live execution without subtracting balance.
            dom["unsafe_confirm"] = True
            unsafe_res = br.handle_command(
                {"command": "buy_christmas_offer", "tier": 1, "idx": 0, "amount": 1, "dry_run": False}
            )
            assert unsafe_res["ok"] is False and dom.get("alert_dismissed") is True
            assert dom["gifts"] == (1200, 200, 19, 0)

            # Unchanged balance fails closed.
            dom["unsafe_confirm"] = False
            dom["drop_balance_fail"] = True
            noop_res = br.handle_command(
                {"command": "buy_christmas_offer", "tier": 1, "idx": 0, "amount": 1, "dry_run": False}
            )
            assert noop_res["ok"] is False and noop_res["blocked_reason"] == "balance_verification_failed"
    finally:
        br.close()


def test_buy_christmas_offer_empty_cache_enforces_live_guards_and_reload_wait_handover(tmp_path: Path) -> None:
    """Empty catalog cache still enforces live stacking/boost-day guards, and cur_tok=None invokes _wait_frame_ready."""
    dom: dict[str, Any] = {
        "gifts": (1200, 800, 19, 0),
        "robot_state": "running",
        "clicks": [],
        "active_tier": 1,
        "nav_token": "tok_0",
        "reload_clears_nav_token": True,
    }
    cli = _FakeShopClient(dom)
    cfg_path = tmp_path / "cfg_empty_live.json"
    save_strategy_config(StrategyConfig(planner_mode="priority", max_planets=3), cfg_path)
    br = GameApiBridge(
        debug_port=9222,
        db_path=str(tmp_path / "empty_live.db"),
        log_dir=tmp_path / "logs",
        config_path=cfg_path,
        client_factory=lambda _port: cli,  # type: ignore[arg-type,return-value]
    )
    try:
        br.state_cache.record_state(_sample_state(), fetched_home=True)
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(br.ctx, "is_browser_port_open", lambda: True)
            assert br.ctx.db is not None
            cur_ts = time.time()

            # 1) Empty catalog cache + active 5x boost blocks BEFORE clicking buy_trigger/continue_btn.
            br.ctx.db.save_meta_json(
                "economy_stacking_state",
                {
                    "active_detection": {
                        "source": "inventory",
                        "bucket": "normal",
                        "factor": 5,
                        "duration_hours": 24,
                        "started_ts": cur_ts - 120.0,
                    }
                },
                ts=cur_ts,
            )
            res_stack = br.handle_command(
                {"command": "buy_christmas_offer", "tier": 1, "idx": 1, "amount": 1, "dry_run": False}
            )
            assert res_stack["ok"] is False and res_stack["blocked_reason"] == "stacking_active_higher_multiplier"
            assert not any(kind in ("buy_trigger", "continue_btn") for kind, _ in dom["clicks"])
            assert dom["gifts"] == (1200, 800, 19, 0)

            # 2) Empty catalog cache + boost_day_start_utc hold window blocks BEFORE clicking buy_trigger/continue_btn.
            br.ctx.db.save_meta_json("economy_stacking_state", {}, ts=cur_ts)
            hold_iso = datetime.fromtimestamp(cur_ts + 3600.0, tz=UTC).strftime("%Y-%m-%dT%H:%M:00Z")
            br.handle_command({"command": "update_config", "config": {"boost_day_start_utc": hold_iso}})
            res_hold = br.handle_command(
                {"command": "buy_christmas_offer", "tier": 1, "idx": 1, "amount": 1, "dry_run": False}
            )
            assert res_hold["ok"] is False and res_hold["blocked_reason"] == "stacking_boost_day_hold_window"
            assert not any(kind in ("buy_trigger", "continue_btn") for kind, _ in dom["clicks"])
            assert dom["gifts"] == (1200, 800, 19, 0)

            # 3) Full-page reload where cur_tok becomes None after nav_tok='tok_0' MUST hand off to _wait_frame_ready.
            br.handle_command({"command": "update_config", "config": {"boost_day_start_utc": ""}})
            res_ok = br.handle_command(
                {"command": "buy_christmas_offer", "tier": 1, "idx": 1, "amount": 1, "dry_run": False}
            )
            assert res_ok["ok"] is True and res_ok["executed"] is True and res_ok["balance_verified"] is True
            assert res_ok["gifts_after"]["green"] == 200
            assert any(
                kw.get("expected_action") == "internalEventShop" and kw.get("nav_token") == "tok_0"
                for _args, kw in dom.get("wait_calls", [])
            )
    finally:
        br.close()


def test_buy_christmas_offer_headless_chrome_pure_selenium() -> None:
    """Exercise pure-Selenium buy_christmas_offer clicks & inputs in real headless Chrome."""
    chrome_bin = shutil.which("google-chrome") or shutil.which("chromium")
    cached_drivers = sorted((Path.home() / ".cache" / "selenium" / "chromedriver").glob("**/chromedriver"))
    if not chrome_bin or not cached_drivers:
        pytest.skip("google-chrome or cached chromedriver not present in environment")

    from selenium import webdriver
    from selenium.common.exceptions import WebDriverException
    from selenium.webdriver.chrome.options import Options
    from selenium.webdriver.chrome.service import Service

    state_box = {"gifts": [1200, 800, 19, 0]}

    def _render_page() -> str:
        base = _shop_html(gifts=tuple(state_box["gifts"]), robot_state="running")  # type: ignore[arg-type]
        js = (
            "<script>"
            "function chooseGiftCategory(t){"
            "for(var i=1;i<=2;i++){var e=document.getElementById('gift-cat-'+i);if(e)e.style.display=(i===t?'block':'none');}"
            "}"
            "function buy_pack(t,name,cost,idx,inpId){"
            "if(!inpId){"
            "var pop=document.getElementById('gold-amount'+t+'-'+idx);"
            "if(pop)pop.style.display=(pop.style.display==='none'?'block':'none');"
            "return;"
            "}"
            "var amt=parseInt(document.getElementById(inpId).value,10)||1;"
            "if(confirm('Are you sure you want to purchase the following Item? ('+amt+'x '+name+')')){"
            "window.location.href='/indexInternal.es?action=internalEventShop&buy=1&t='+t+'&c='+(cost*amt);"
            "}"
            "}"
            "</script>"
        )
        return base.replace("</body>", js + "</body>")

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            if qs.get("buy") == ["1"]:
                t = int(qs["t"][0])
                c = int(qs["c"][0])
                state_box["gifts"][t - 1] = max(0, state_box["gifts"][t - 1] - c)
            body = _render_page().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    opts = Options()
    opts.binary_location = chrome_bin
    opts.add_argument("--headless=new")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    try:
        driver = webdriver.Chrome(service=Service(str(cached_drivers[-1])), options=opts)
    except WebDriverException as exc:
        server.shutdown()
        server.server_close()
        pytest.skip(f"Headless Chrome cannot start inside restricted network namespace: {exc}")
    try:
        driver.get(f"http://127.0.0.1:{port}/indexInternal.es?action=internalEventShop")

        class _LiveCli:
            def __init__(self, drv: webdriver.Chrome) -> None:
                self.driver = drv

            def ensure_in_game(self, **_kw: object) -> None:
                return None

            def get_current_page_html(self) -> str:
                return str(self.driver.page_source or "")

            def navigate_menu(self, action: str, **_kw: object) -> str:
                assert action == "internalEventShop"
                self.driver.get(f"http://127.0.0.1:{port}/indexInternal.es?action=internalEventShop")
                return self.get_current_page_html()

            def _switch_frame(self, _frame: str) -> None:
                return None

            def _mark_frame_navigation(self, _frame: str) -> str:
                tok = "si_test_tok"
                self.driver.execute_script("window.__siNavToken = arguments[0];", tok)
                return tok

            def _wait_frame_ready(self, *_args: object, **_kwargs: object) -> str:
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    cur = self.driver.execute_script(
                        "return (typeof window.__siNavToken === 'string') ? window.__siNavToken : null;"
                    )
                    if cur is None:
                        break
                    time.sleep(0.05)
                return self.get_current_page_html()

            def click(self, element: object) -> None:
                element.click()  # type: ignore[attr-defined]

        exec_ctx = ActionExecutor(clock=time.monotonic, sleeper=time.sleep)._ctx
        cli = _LiveCli(driver)

        # Buy 1x Tier-1 '2x Multi-Production (12 hours)' (1000 green).
        res1 = execute_buy_christmas_offer_impl(exec_ctx, cli, tier=1, idx=1, amount=1)  # type: ignore[arg-type]
        assert res1.before_gifts["green"] == 1200 and res1.after_gifts["green"] == 200
        assert res1.confirm_handled == "accepted_alert"

        # Buy 2x Tier-2 '20% faster flights' (hidden tab -> chooseGiftCategory(2) -> 2*300=600 blue).
        res2 = execute_buy_christmas_offer_impl(exec_ctx, cli, tier=2, idx=8, amount=2)  # type: ignore[arg-type]
        assert res2.before_gifts["blue"] == 800 and res2.after_gifts["blue"] == 200
        assert res2.confirm_handled == "accepted_alert"
    finally:
        driver.quit()
        server.shutdown()
        server.server_close()
