"""Hermetic + pure-Selenium Chrome tests for Gold Chests opening, Gold Market purchases, policy, & commander."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import logging
from pathlib import Path
import shutil
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pytest
from selenium.common.exceptions import NoAlertPresentException

from backend.core.config import StrategyConfig
from backend.core.gold_shop_spend_policy import (
    GoldMarketSpendDecision,
    choose_gold_chest_open_batch,
    choose_gold_market_auto_spend,
    classify_gold_market_offer,
)
from backend.core.model import EnergyBalance, GameState, PlanetState, QueueJob, Resources
from backend.db.config_store import save_strategy_config
from backend.runtime.api import ApiRequestError
from backend.runtime.bridge import GameApiBridge
from backend.runtime.commander import BotControlSnapshot, run_post_tick_maintenance
from backend.runtime.commander_client import GameApiError

_BASE_TS: float = 1_796_200_000.0


def _sample_state(*, research_rem_s: float = 0.0, speedup_factor: float = 1.0) -> GameState:
    cap = Resources(pig_iron=1_000_000, metal=1_000_000, kryptonite=1_000_000, spice=1_000_000)
    planet = PlanetState(
        planet_id=10,
        name="Hub",
        coords="02:380:12",
        planet_type="normal",
        temperature=10,
        fields_used=50,
        fields_max=300,
        resources=Resources(pig_iron=100_000, metal=100_000, kryptonite=100_000, spice=100_000),
        storage=cap,
        energy=EnergyBalance(produced=500, used=100),
        buildings={"b8": 14, "b10": 6},
    )
    queues = (
        (
            QueueJob(
                category="research",
                name="Energy technology",
                remaining_text="05:00:00",
                finish_timestamp=_BASE_TS + research_rem_s,
            ),
        )
        if research_rem_s > 0.0
        else ()
    )
    return GameState(
        universe_id=31,
        user_id=100,
        nickname="tester",
        active_planet_id=10,
        planets=(planet,),
        active_queues=queues,
        speedup_factor=speedup_factor,
        timestamp=_BASE_TS,
    )


def _gold_shop_html(
    *,
    gold: int,
    chests: int,
    modal_price_override: str | None = None,
    modal_item_override: str | None = None,
) -> str:
    return (
        "<html><body>"
        '<div class="header-wrapper">'
        '<a href="indexInternal.es?action=internalEventShop&amp;autoevent=1&amp;sid=SEC1"> Gold </a>'
        '<div id="pump"><a href="indexInternal.es?action=internalEventShop&amp;autoevent=1&amp;sid=SEC1">'
        f"<b>{gold}</b></a></div></div>"
        '<div class="page-content">'
        '<div class="nachricht ecoshadow">'
        f'<img src="/img/events/gold/chest.jpeg" /> <span>x{chests}</span>'
        '<input type="button" value="1x loot" onclick="location.href=\'indexInternal.es?action=internalEventShop&amp;sid=SEC1&amp;autoevent=1&amp;chest=1\';" />'
        '<input type="button" value="5x loot" onclick="location.href=\'indexInternal.es?action=internalEventShop&amp;sid=SEC1&amp;autoevent=1&amp;chest=5\';" />'
        '<input type="button" value="10x loot" onclick="location.href=\'indexInternal.es?action=internalEventShop&amp;sid=SEC1&amp;autoevent=1&amp;chest=10\';" />'
        "</div>"
        '<div class="nachricht ecoshadow"><div>hunted this week: 40 / 700</div></div>'
        '<div class="nachricht ecoshadow" data-offer-idx="2">'
        "<h3>4 hours reseach time reduction</h3>"
        '<b>5</b><img src="/img/events/gold/gold_new.png" />'
        '<div id="gold-amount-2">'
        '<span>Amount</span><input id="gold-amount-2-input" value="1" />'
        '<input type="button" value="continue" onclick="buy_pack(\'4 hours reseach time reduction\',5, 2, \'gold-amount-2-input\');" />'
        "</div></div>"
        '<div class="nachricht ecoshadow" data-offer-idx="3">'
        "<h3>Int. Transmitter Free Game</h3>"
        '<b>5</b><img src="/img/events/gold/gold_new.png" />'
        '<div id="gold-amount-3">'
        '<input id="gold-amount-3-input" value="1" />'
        '<input type="button" value="continue" onclick="buy_pack(\'Int. Transmitter Free Game\',5, 3, \'gold-amount-3-input\');" />'
        "</div></div>"
        '<div class="nachricht ecoshadow" data-offer-idx="5">'
        "<h3>Planet move</h3>"
        '<b>100</b><img src="/img/events/gold/gold_new.png" />'
        '<div id="gold-amount-5">'
        '<input id="gold-amount-5-input" value="1" />'
        '<input type="button" value="continue" onclick="buy_pack(\'Planet move\',100, 5, \'gold-amount-5-input\');" />'
        "</div></div>"
        f'<div id="gs-overlay">'
        f'<div id="gs-ov-item">{modal_item_override or ""}</div>'
        f'<div id="gs-ov-price">{modal_price_override or ""}</div>'
        '<button type="button" class="gsov__go" onclick="gsConfirmGo();">Exchange</button>'
        '<button type="button" class="gsov__cancel" onclick="gsCloseConfirm();">Cancel</button>'
        "</div></div></body></html>"
    )


class _FakeEl:
    def __init__(
        self, dom: dict[str, object], *, kind: str, attrs: dict[str, str], text: str = "", displayed: bool = True
    ) -> None:
        self._dom = dom
        self._kind = kind
        self._attrs = attrs
        self._text = text
        self._displayed = displayed

    @property
    def text(self) -> str:
        if self._kind == "ov_item":
            return str(self._dom.get("modal_item") or "")
        if self._kind == "ov_price":
            return str(self._dom.get("modal_price") or "")
        return self._text

    def is_displayed(self) -> bool:
        if self._kind in {"inp_2", "cont_2"}:
            return bool(self._dom.get("pop_2_visible", False))
        if self._kind in {"overlay", "ov_go", "ov_cancel"}:
            return bool(self._dom.get("overlay_visible", False))
        return self._displayed

    def get_attribute(self, name: str) -> str:
        if self._kind == "inp_2" and name == "value":
            return str(self._dom.get("inp_2_val", "1"))
        return self._attrs.get(name, "")

    def clear(self) -> None:
        if self._kind == "inp_2":
            self._dom["inp_2_val"] = ""

    def send_keys(self, val: str) -> None:
        if self._kind == "inp_2":
            self._dom["inp_2_val"] = str(val)

    def click(self) -> None:
        clicks = self._dom.setdefault("clicks", [])
        if isinstance(clicks, list):
            clicks.append(self._kind)
        if self._kind == "header_gold":
            self._dom["page"] = "gold_shop"
        elif self._kind == "chest_10":
            self._dom["chests"] = max(0, int(self._dom["chests"]) - 10)  # type: ignore[arg-type]
            self._dom["gold"] = int(self._dom["gold"]) + 50  # type: ignore[arg-type]
        elif self._kind == "trigger_2":
            self._dom["pop_2_visible"] = True
        elif self._kind == "cont_2":
            amt = int(str(self._dom.get("inp_2_val") or "1"))
            self._dom["overlay_visible"] = True
            self._dom["modal_item"] = self._dom.get("override_item") or "4 hours reseach time reduction"
            self._dom["modal_price"] = self._dom.get("override_price") or str(5 * amt)
        elif self._kind == "ov_go":
            amt = int(str(self._dom.get("inp_2_val") or "1"))
            self._dom["gold"] = max(0, int(self._dom["gold"]) - 5 * amt)  # type: ignore[arg-type]
            self._dom["overlay_visible"] = False
            self._dom["pop_2_visible"] = False
        elif self._kind == "ov_cancel":
            self._dom["overlay_visible"] = False


class _FakeGoldDriver:
    def __init__(self, dom: dict[str, object]) -> None:
        self._dom = dom
        self.switch_to = SimpleNamespace(
            default_content=lambda: None,
            frame=lambda _f: None,
            alert=SimpleNamespace(accept=self._no_alert),
        )

    def _no_alert(self) -> None:
        raise NoAlertPresentException("no alert")

    @property
    def current_url(self) -> str:
        if self._dom.get("page") == "gold_shop":
            return "https://uni31.spaceinvasion.bitmeup.com/indexInternal.es?action=internalEventShop&autoevent=1"
        return "https://uni31.spaceinvasion.bitmeup.com/indexInternal.es?action=internalHome"

    def execute_script(self, script: str, *_args: object) -> object:
        if "location.href" in script:
            return self.current_url
        return None

    @property
    def page_source(self) -> str:
        if self._dom.get("page") == "gold_shop":
            return _gold_shop_html(
                gold=int(self._dom.get("gold", 0)),  # type: ignore[call-overload]
                chests=int(self._dom.get("chests", 0)),  # type: ignore[call-overload]
            )
        return (
            "<html><body>"
            '<div class="header-wrapper"><div id="pump">'
            '<a href="indexInternal.es?action=internalEventShop&amp;autoevent=1&amp;sid=SEC1">'
            f"<b>{self._dom.get('gold', 0)}</b></a></div></div></body></html>"
        )

    def find_elements(self, _by: object, selector: str) -> list[_FakeEl]:
        if "internalEventShop" in selector:
            return [
                _FakeEl(
                    self._dom,
                    kind="header_gold",
                    attrs={"href": "indexInternal.es?action=internalEventShop&autoevent=1&sid=SEC1"},
                    text="Gold",
                )
            ]
        if "chest=10" in selector:
            return [
                _FakeEl(
                    self._dom,
                    kind="chest_10",
                    attrs={
                        "onclick": "location.href='indexInternal.es?action=internalEventShop&sid=SEC1&autoevent=1&chest=10';"
                    },
                    text="10x loot",
                )
            ]
        if selector == "#gold-amount-2-input":
            return [_FakeEl(self._dom, kind="inp_2", attrs={"id": "gold-amount-2-input"})]
        if "gold-amount-2" in selector and "continue" not in selector and "buy_pack" not in selector:
            return [
                _FakeEl(
                    self._dom, kind="trigger_2", attrs={"data-offer-idx": "2"}, text="4 hours reseach time reduction"
                )
            ]
        if "continue" in selector or "buy_pack" in selector:
            return [
                _FakeEl(
                    self._dom,
                    kind="cont_2",
                    attrs={
                        "value": "continue",
                        "onclick": "buy_pack('4 hours reseach time reduction',5, 2, 'gold-amount-2-input');",
                    },
                )
            ]
        if selector == "#gs-overlay":
            return [_FakeEl(self._dom, kind="overlay", attrs={"id": "gs-overlay"})]
        if selector == "#gs-ov-item":
            return [_FakeEl(self._dom, kind="ov_item", attrs={"id": "gs-ov-item"})]
        if selector == "#gs-ov-price":
            return [_FakeEl(self._dom, kind="ov_price", attrs={"id": "gs-ov-price"})]
        if selector == "button.gsov__go":
            return [_FakeEl(self._dom, kind="ov_go", attrs={"class": "gsov__go"}, text="Exchange")]
        if selector == "button.gsov__cancel":
            return [_FakeEl(self._dom, kind="ov_cancel", attrs={"class": "gsov__cancel"}, text="Cancel")]
        return []


class _FakeGoldClient:
    def __init__(self, dom: dict[str, object]) -> None:
        self._dom = dom
        self.driver = _FakeGoldDriver(dom)
        self.last_tutorial_escape_capture = None
        self.last_snapshot_observed_active_planet = True
        self.last_snapshot_observed_home = True

    def ensure_in_game(self, **_kw: object) -> None:
        return None

    def navigate_menu(self, action: str, **_kw: object) -> str:
        self._dom["page"] = "gold_shop" if action == "internalGoldShop" else "home"
        return self.driver.page_source

    def read_planets_overview(self, **_kw: object) -> GameState:
        return _sample_state()

    def read_page_frames(self, *, frame: str | None = None, include_html: bool = False) -> object:
        del frame
        html = self.driver.page_source
        return SimpleNamespace(
            frames=[SimpleNamespace(name="Hauptframe", url=self.driver.current_url, html_bytes=len(html))],
            selected_frame="Hauptframe",
            selected_html_bytes=len(html),
            selected_html=(html if include_html else None),
        )

    def _switch_frame(self, _frame: str) -> None:
        return None

    def _mark_frame_navigation(self, _frame: str) -> str:
        return "tok1"

    def _wait_frame_ready(self, _frame: str, **_kw: object) -> str:
        return self.driver.page_source

    def __enter__(self) -> _FakeGoldClient:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def close(self) -> None:
        return None


def test_gold_shop_spend_policy_rules_and_cooldowns() -> None:
    """Verify chest batch selection (`10/5/1`), 4h research-cut anti-overburn, TX fallback, & forbidden filtering."""
    assert (
        choose_gold_chest_open_batch({"unopened_chests": 40, "loot_batches": [1, 5, 10]}, enabled=True, now_ts=1000.0)
        == 10
    )
    assert (
        choose_gold_chest_open_batch({"unopened_chests": 7, "loot_batches": [1, 5, 10]}, enabled=True, now_ts=1000.0)
        == 5
    )
    assert (
        choose_gold_chest_open_batch({"unopened_chests": 3, "loot_batches": [1, 5, 10]}, enabled=True, now_ts=1000.0)
        == 1
    )
    assert choose_gold_chest_open_batch({"unopened_chests": 0}, enabled=True, now_ts=1000.0) is None
    assert (
        choose_gold_chest_open_batch({"unopened_chests": 40, "auto_open_last_ts": 970.0}, enabled=True, now_ts=1000.0)
        is None
    )
    assert (
        choose_gold_chest_open_batch({"unopened_chests": 40, "last_error_ts": 800.0}, enabled=True, now_ts=1000.0)
        is None
    )

    offers = [
        {"idx": 2, "name": "4 hours reseach time reduction", "cost": 5, "forbidden": False},
        {"idx": 3, "name": "Int. Transmitter Free Game", "cost": 5, "forbidden": False},
        {"idx": 4, "name": "2x produktion", "cost": 10, "forbidden": False},
        {"idx": 5, "name": "Planet move", "cost": 100, "forbidden": True},
    ]
    assert bool(classify_gold_market_offer("Planet move")["is_forbidden"]) is True

    # 9h remaining -> at most 2x 4h cuts (2*4h + 600s <= 9h); never 3x (over-burn)
    d1 = choose_gold_market_auto_spend(
        {"gold_balance": 100, "offers": offers},
        enabled=True,
        allow_raids=False,
        speedup_factor=10.0,
        active_research_remaining_seconds=9.0 * 3600.0,
        now_ts=1000.0,
    )
    assert d1 == GoldMarketSpendDecision(
        idx=2,
        offer_name="4 hours reseach time reduction",
        amount=2,
        unit_cost=5,
        total_cost=10,
        category="research_reduction",
        reason="active_research_cut_4h",
    )

    # 2h remaining -> falls back to TX Free Game (batch capped at 10)
    d2 = choose_gold_market_auto_spend(
        {"gold_balance": 100, "offers": offers},
        enabled=True,
        allow_raids=False,
        speedup_factor=10.0,
        active_research_remaining_seconds=2.0 * 3600.0,
        now_ts=1000.0,
    )
    assert d2 is not None and d2.idx == 3 and d2.amount == 10 and d2.category == "transmitter_free_game"

    # Never 2x produktion even when no research/TX exists
    assert (
        choose_gold_market_auto_spend(
            {"gold_balance": 100, "offers": [offers[2], offers[3]]},
            enabled=True,
            allow_raids=False,
            speedup_factor=1.0,
            active_research_remaining_seconds=0.0,
            now_ts=1000.0,
        )
        is None
    )


def test_open_gold_chests_buy_market_offer_guards_and_commander(tmp_path: Path) -> None:
    """Verify dry-run default, live chest open, modal confirm flow, forbidden/mismatch guards, & commander hook."""
    dom: dict[str, object] = {
        "page": "home",
        "gold": 15,
        "chests": 40,
        "pop_2_visible": False,
        "overlay_visible": False,
        "clicks": [],
    }
    cli = _FakeGoldClient(dom)
    cfg_path = tmp_path / "cfg.json"
    save_strategy_config(
        StrategyConfig(planner_mode="priority", max_planets=3, christmas_auto_spend_auto=True), cfg_path
    )
    br = GameApiBridge(
        debug_port=9222,
        db_path=str(tmp_path / "gs.db"),
        log_dir=tmp_path / "logs",
        config_path=cfg_path,
        client_factory=lambda _p: cli,
    )
    try:
        br.state_cache.record_state(_sample_state(), fetched_home=True)
        with patch.object(br.ctx, "is_browser_port_open", return_value=True):
            with pytest.raises(ApiRequestError):
                br.handle_command({"command": "open_gold_chests", "batch_size": 3})

            # 1) Default dry_run=True checks cached catalog (0 browser views) before & after navigate("internalGoldShop")
            empty_c = br.handle_command({"command": "open_gold_chests"})
            assert empty_c["ok"] is False and empty_c["blocked_reason"] == "gold_shop_catalog_empty"
            br.handle_command({"command": "navigate", "action": "internalGoldShop"})
            dry_c = br.handle_command({"command": "open_gold_chests"})
            assert (
                dry_c["ok"] is True
                and dry_c["dry_run"] is True
                and dry_c["executed"] is False
                and dry_c["would_open"] is True
            )
            assert "chest_10" not in dom["clicks"]  # type: ignore[operator]

            # 2) Live open_gold_chests(batch_size=10, dry_run=False)
            live_c = br.handle_command({"command": "open_gold_chests", "batch_size": 10, "dry_run": False})
            assert live_c["ok"] is True and live_c["executed"] is True
            assert live_c["chests_before"] == 40 and live_c["chests_after"] == 30
            assert live_c["gold_before"] == 15 and live_c["gold_after"] == 65

            # 3) Live buy_gold_market_offer(idx=2, amount=3, dry_run=False) via popup + #gs-overlay
            dom["clicks"] = []
            live_b = br.handle_command({"command": "buy_gold_market_offer", "idx": 2, "amount": 3, "dry_run": False})
            assert live_b["ok"] is True and live_b["executed"] is True and live_b["total_cost"] == 15
            assert live_b["gold_before"] == 65 and live_b["gold_after"] == 50
            assert dom["clicks"] == ["header_gold", "trigger_2", "cont_2", "ov_go"]

            # 4) Forbidden offer blocked without opening modal
            forb = br.handle_command({"command": "buy_gold_market_offer", "idx": 5, "amount": 1, "dry_run": False})
            assert forb["ok"] is False and forb["blocked_reason"] == "forbidden_offer"

            # 5) Modal price mismatch cancels dialog & blocks safely (numeric mismatch AND Urplasma currency trap)
            dom["clicks"] = []
            dom["override_price"] = "999"
            bad_m = br.handle_command({"command": "buy_gold_market_offer", "idx": 2, "amount": 1, "dry_run": False})
            assert bad_m["ok"] is False and bad_m["blocked_reason"] == "modal_mismatch"
            assert "ov_cancel" in dom["clicks"]  # type: ignore[operator]
            assert "ov_go" not in dom["clicks"]  # type: ignore[operator]

            dom["clicks"] = []
            dom["override_price"] = "15 Urplasma"
            ur_m = br.handle_command({"command": "buy_gold_market_offer", "idx": 2, "amount": 3, "dry_run": False})
            assert ur_m["ok"] is False and ur_m["blocked_reason"] == "modal_mismatch"
            assert "ov_cancel" in dom["clicks"]  # type: ignore[operator]
            assert "ov_go" not in dom["clicks"]  # type: ignore[operator]
    finally:
        br.close()

    # 6) Commander post-tick hook refreshes stale Gold Shop, opens chests, & auto-spends cleanly
    sent: list[dict[str, object]] = []
    state_gold = {
        "gold_balance": 50,
        "gold_seen_ts": time.time(),
        "shop_last_seen_ts": 0.0,
        "unopened_chests": 10,
        "loot_batches": [1, 5, 10],
        "offers": [],
    }

    class _CmdApi:
        def get_bot_control(self) -> dict[str, object]:
            return {"gold_shop": dict(state_gold)}

        def send_command(self, payload: dict[str, object]) -> dict[str, object]:
            sent.append(dict(payload))
            if payload.get("command") == "navigate":
                state_gold["shop_last_seen_ts"] = time.time()
                return {"ok": True}
            return {
                "ok": True,
                "executed": True,
                "chests_before": 10,
                "chests_after": 0,
                "gold_before": 50,
                "gold_after": 100,
            }

    snap = BotControlSnapshot(
        strategy_config_raw={"christmas_auto_spend_auto": True, "allow_raids": False, "operator_quiet_hours_utc": ""}
    )
    run_post_tick_maintenance(
        _CmdApi(),  # type: ignore[arg-type]
        snapshot=snap,
        state=_sample_state(),
        actual_action=None,
        actual_result=None,
        next_action=None,
        outcomes=[],
        sleep_s=30.0,
        eff_min_interval_s=5.0,
        run_loop=True,
        effective_live=True,
        probation_active=False,
        logger=logging.getLogger("test.gold.cmd"),
    )
    assert [c["command"] for c in sent] == ["navigate", "open_gold_chests"]
    assert sent[1]["batch_size"] == 10 and sent[1]["dry_run"] is False

    # 7) Post-event safety: failing `navigate internalGoldShop` enforces >=900s cooldown across ticks & stale header stops spins
    fail_calls: list[str] = []

    class _FailNavApi:
        def get_bot_control(self) -> dict[str, object]:
            return {
                "gold_shop": {
                    "gold_balance": 50,
                    "gold_seen_ts": time.time(),
                    "shop_last_seen_ts": 0.0,
                    "unopened_chests": 0,
                    "treasure_hunt": {"count": 40, "max": 700},
                    "offers": [],
                }
            }

        def send_command(self, payload: dict[str, object]) -> dict[str, object]:
            fail_calls.append(str(payload.get("command")))
            raise GameApiError("Header bar action 'internalGoldShop' not found")

    fail_api = _FailNavApi()
    for _ in range(3):
        run_post_tick_maintenance(
            fail_api,  # type: ignore[arg-type]
            snapshot=snap,
            state=_sample_state(),
            actual_action=None,
            actual_result=None,
            next_action=None,
            outcomes=[],
            sleep_s=30.0,
            eff_min_interval_s=5.0,
            run_loop=True,
            effective_live=True,
            probation_active=False,
            logger=logging.getLogger("test.gold.cmd.fail"),
        )
    assert fail_calls == ["navigate"]

    stale_calls: list[str] = []

    class _StalePostEventApi:
        def get_bot_control(self) -> dict[str, object]:
            return {
                "gold_shop": {
                    "gold_balance": 50,
                    "gold_seen_ts": time.time() - 7200.0,
                    "shop_last_seen_ts": time.time() - 7200.0,
                    "unopened_chests": 0,
                    "treasure_hunt": {"count": 40, "max": 700},
                    "offers": [],
                }
            }

        def send_command(self, payload: dict[str, object]) -> dict[str, object]:
            stale_calls.append(str(payload.get("command")))
            return {"ok": True}

    run_post_tick_maintenance(
        _StalePostEventApi(),  # type: ignore[arg-type]
        snapshot=snap,
        state=_sample_state(),
        actual_action=None,
        actual_result=None,
        next_action=None,
        outcomes=[],
        sleep_s=30.0,
        eff_min_interval_s=5.0,
        run_loop=True,
        effective_live=True,
        probation_active=False,
        logger=logging.getLogger("test.gold.cmd.stale"),
    )
    assert stale_calls == []


def test_gold_shop_chests_and_market_headless_chrome_pure_selenium(tmp_path: Path) -> None:
    """Exercise real headless Chrome DOM clicks for `chest=10` and `#gold-amount-2` + `#gs-overlay` modal."""
    chrome_bin = shutil.which("google-chrome") or shutil.which("chromium")
    cached_drivers = sorted((Path.home() / ".cache" / "selenium" / "chromedriver").glob("**/chromedriver"))
    if not chrome_bin or not cached_drivers:
        pytest.skip("google-chrome or cached chromedriver not present in environment")

    from selenium import webdriver
    from selenium.common.exceptions import WebDriverException
    from selenium.webdriver.chrome.options import Options
    from selenium.webdriver.chrome.service import Service

    state_box = {"gold": 25, "chests": 20}

    def _render_html() -> str:
        js = (
            "<script>"
            "function revealOffer(i){var e=document.getElementById('gold-amount-'+i);if(e)e.style.display='block';}"
            "function buy_pack(name,cost,idx,inpId){"
            "var amt=parseInt(document.getElementById(inpId).value,10)||1;"
            "window.__pendingGoldUrl='/indexInternal.es?action=internalEventShop&autoevent=1&buy='+idx+'&c='+(cost*amt);"
            "document.getElementById('gs-ov-item').textContent=name;"
            "document.getElementById('gs-ov-price').textContent=String(cost*amt);"
            "document.getElementById('gs-overlay').style.display='block';"
            "}"
            "function gsConfirmGo(){if(window.__pendingGoldUrl)window.location.href=window.__pendingGoldUrl;}"
            "function gsCloseConfirm(){document.getElementById('gs-overlay').style.display='none';}"
            "</script>"
        )
        raw = _gold_shop_html(gold=state_box["gold"], chests=state_box["chests"])
        raw = raw.replace('id="gold-amount-2">', 'id="gold-amount-2" style="display:none;">')
        raw = raw.replace('data-offer-idx="2">', 'data-offer-idx="2" onclick="revealOffer(2);">')
        raw = raw.replace('id="gs-overlay">', 'id="gs-overlay" style="display:none;">')
        return raw.replace("</body>", js + "</body>")

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            qs = parse_qs(urlparse(self.path).query)
            if "chest" in qs:
                b = int(qs["chest"][0])
                state_box["chests"] = max(0, state_box["chests"] - b)
                state_box["gold"] += 5 * b
            if "buy" in qs:
                state_box["gold"] = max(0, state_box["gold"] - int(qs["c"][0]))
            body = _render_html().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()

    opts = Options()
    opts.binary_location = chrome_bin
    for arg in ("--headless=new", "--no-sandbox", "--disable-dev-shm-usage"):
        opts.add_argument(arg)
    try:
        driver = webdriver.Chrome(service=Service(str(cached_drivers[-1])), options=opts)
    except WebDriverException as exc:
        server.shutdown()
        server.server_close()
        pytest.skip(f"Headless Chrome cannot start in restricted namespace: {exc}")

    try:
        driver.get(f"http://127.0.0.1:{port}/indexInternal.es?action=internalEventShop&autoevent=1")

        class _LiveCli:
            def __init__(self, drv: webdriver.Chrome) -> None:
                self.driver = drv

            def ensure_in_game(self, **_kw: object) -> None:
                return None

            def open_header_bar_action(self, action: str, **_kw: object) -> str:
                assert action == "internalGoldShop"
                self.driver.get(f"http://127.0.0.1:{port}/indexInternal.es?action=internalEventShop&autoevent=1")
                return str(self.driver.page_source or "")

            def _switch_frame(self, _frame: str) -> None:
                return None

            def _mark_frame_navigation(self, _frame: str) -> str:
                self.driver.execute_script("window.__siNavToken = 'si_tok';")
                return "si_tok"

            def _wait_frame_ready(self, *_a: object, **_kw: object) -> str:
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    if self.driver.execute_script("return window.__siNavToken || null;") is None:
                        break
                    time.sleep(0.05)
                return str(self.driver.page_source or "")

            def click(self, el: object) -> None:
                el.click()  # type: ignore[attr-defined]

            def __enter__(self) -> _LiveCli:
                return self

            def __exit__(self, *_a: object) -> None:
                return None

            def close(self) -> None:
                return None

        cfg_path = tmp_path / "chrome_cfg.json"
        save_strategy_config(StrategyConfig(planner_mode="priority", max_planets=3), cfg_path)
        br = GameApiBridge(
            debug_port=9222,
            db_path=str(tmp_path / "chrome_gold.db"),
            log_dir=tmp_path / "logs",
            config_path=cfg_path,
            client_factory=lambda _p: _LiveCli(driver),
        )
        try:
            br.state_cache.record_state(_sample_state(), fetched_home=True)
            with patch.object(br.ctx, "is_browser_port_open", return_value=True):
                c_res = br.handle_command({"command": "open_gold_chests", "batch_size": 10, "dry_run": False})
                assert c_res["ok"] is True and c_res["chests_before"] == 20 and c_res["chests_after"] == 10
                assert c_res["gold_before"] == 25 and c_res["gold_after"] == 75

                b_res = br.handle_command({"command": "buy_gold_market_offer", "idx": 2, "amount": 2, "dry_run": False})
                assert b_res["ok"] is True and b_res["total_cost"] == 10
                assert b_res["gold_before"] == 75 and b_res["gold_after"] == 65
                assert b_res["modal_item"] == "4 hours reseach time reduction" and b_res["modal_price"] == "10"
        finally:
            br.close()
    finally:
        driver.quit()
        server.shutdown()
        server.server_close()
