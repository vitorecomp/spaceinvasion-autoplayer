"""Hermetic + real headless Chrome tests for b67: F_planets stale/missing recovery, Urplasma research-cut skip, and Gold Shop banner/log filtering."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
from pathlib import Path
import shutil
import threading
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from selenium.common.exceptions import NoSuchElementException, StaleElementReferenceException, WebDriverException
from selenium.webdriver.common.by import By

from backend.core.christmas_spend_policy import resolve_reducible_active_research_remaining_seconds
from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, QueueJob, ResearchOffer, Resources
from backend.core.research_queue_state import (
    URPLASMA_EXTRACTION_RESEARCH_ID,
    is_non_reducible_research_name,
    is_research_job_time_reducible,
    resolve_active_research_remaining_seconds,
)
from backend.parsing.gold_shop import parse_gold_event_shop
from backend.runtime.commander._christmas import maybe_auto_spend_christmas_gifts_in_batch
from backend.runtime.commander._gold_shop import maybe_run_gold_shop_maintenance
from backend.runtime.commander._types import BotControlSnapshot
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client import GameBrowserClient, PageViewLimiter, RateLimitError
from backend.session.executor._gold_shop import execute_buy_gold_market_offer_impl
from backend.session.executor._gold_shop_dom import format_gold_deduction_error
from backend.session.executor._planet_state import read_overview_from_action_page

_VALID_PLANETS_JSON = json.dumps(
    {
        "info": {"user": {"id": 42, "name": "Pilot"}, "universe": {"id": 31}},
        "planets": [
            {
                "id": 801,
                "name": "Homeworld",
                "coords": "02:380:12",
                "planetType": "normal",
                "temp": 20,
                "fields": {"used": 50, "max": 200},
                "energy": {"produced": 600, "used": 400},
                "resources": {"roheisen": 1000, "metall": 2000, "kryptonit": 3000, "spice": 400},
                "storage": {"roheisen": 50000, "metall": 50000, "kryptonit": 50000, "spice": 50000},
                "buildings": {"b1": {"level": 10, "name": "Pig iron mine"}},
                "ships": {"s11": {"count": 20}},
                "defense": {},
            }
        ],
    }
)


class _StubEl:
    def __init__(self, *, attrs: dict[str, str] | None = None, stale_on_attr: bool = False) -> None:
        self._attrs = dict(attrs or {})
        self._stale_on_attr = stale_on_attr

    def get_attribute(self, name: str) -> str | None:
        if self._stale_on_attr:
            raise StaleElementReferenceException("element detached mid-reload")
        return self._attrs.get(name)


class _StubSwitchTo:
    def __init__(self, drv: Any) -> None:
        self._drv = drv

    def default_content(self) -> None:
        self._drv.active_frame = None

    def frame(self, target: object) -> None:
        self._drv.active_frame = (
            "F_planets" if (target is self._drv.planets_frame or target == "F_planets") else str(target)
        )


class _BasePlanetsStub:
    def __init__(
        self,
        *,
        js_seq: list[object] | None = None,
        el_seq: list[object] | None = None,
        page_sources: list[str] | None = None,
    ) -> None:
        self.planets_frame = _StubEl(
            attrs={"id": "F_planets", "src": "https://uni.test/indexInternal.es?action=internalPlanetsOverview&sid=s1"}
        )
        self.active_frame: str | None = None
        self.switch_to = _StubSwitchTo(self)
        self.current_url = "https://uni.test/indexGame.es?sid=s1"
        self._js_seq = list(js_seq or [])
        self._el_seq = list(el_seq or [])
        self._page_sources = list(page_sources or ["<html><body>planets</body></html>"])
        self.find_json_calls = 0
        self.atomic_js_calls = 0

    @property
    def page_source(self) -> str:
        return self._page_sources.pop(0) if len(self._page_sources) > 1 else self._page_sources[0]

    def find_element(self, by: str, value: str) -> _StubEl:
        if by == By.ID and value == "F_planets":
            return self.planets_frame
        if by == By.ID and value == "json-container":
            if self.active_frame != "F_planets":
                raise NoSuchElementException("outside F_planets")
            self.find_json_calls += 1
            item = self._el_seq.pop(0) if len(self._el_seq) > 1 else self._el_seq[0]
            if isinstance(item, Exception):
                raise item
            if isinstance(item, _StubEl):
                return item
            return _StubEl(attrs={"textContent": str(item)})
        raise NoSuchElementException(f"{by}={value}")

    def execute_script(self, script: str, *_args: object) -> object:
        if "location.href" in script:
            return "https://uni.test/indexInternal.es?action=internalPlanetsOverview&sid=s1"
        if "document.readyState" in script:
            return "complete"
        if "getElementById('json-container')" in script:
            self.atomic_js_calls += 1
            if not self._js_seq:
                return None
            item = self._js_seq.pop(0) if len(self._js_seq) > 1 else self._js_seq[0]
            if isinstance(item, Exception):
                raise item
            return item
        return ""


def _make_real_selenium_stub(*, js_seq: list[object], page_sources: list[str] | None = None) -> _BasePlanetsStub:
    real_cls = type("Chrome", (_BasePlanetsStub,), {"__module__": "selenium.webdriver.chrome.webdriver"})
    return real_cls(js_seq=js_seq, page_sources=page_sources)


def _make_client(drv: object, *, timeout: float = 0.2) -> GameBrowserClient:
    lim = PageViewLimiter(max_views_per_minute=10_000, min_delay_range=(0.0, 0.0))
    return GameBrowserClient(drv, min_nav_delay=(0.0, 0.0), timeout=timeout, page_limiter=lim)  # type: ignore[arg-type]


def test_atomic_json_container_read_and_stale_or_missing_recovery_on_refresh_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Atomic JS read avoids two-step stale race; transient stale/missing recovers via settle or single reload."""
    sleeps: list[float] = []
    monkeypatch.setattr("backend.session.client._reader_planets_retry.client_sleep", sleeps.append)

    reloads = [0]

    def _forbid_reload(*_a: object, **_kw: object) -> str | None:
        reloads[0] += 1
        return None

    # 1. Real Selenium driver reads #json-container atomically in 1 execute_script (0 find_element calls).
    drv_atomic = _make_real_selenium_stub(js_seq=[_VALID_PLANETS_JSON])
    with patch("backend.session.client.reader.run_timed_planets_reload", side_effect=_forbid_reload):
        st = _make_client(drv_atomic).read_planets_overview(refresh=False)
    assert st.planets[0].planet_id == 801
    assert drv_atomic.atomic_js_calls == 1
    assert drv_atomic.find_json_calls == 0
    assert reloads[0] == 0

    # 2. Real Selenium driver gets None (mid-reload absent #json-container) -> settles -> atomic re-read recovers!
    drv_mid_absent = _make_real_selenium_stub(js_seq=[None, _VALID_PLANETS_JSON])
    with patch("backend.session.client.reader.run_timed_planets_reload", side_effect=_forbid_reload):
        st2 = _make_client(drv_mid_absent).read_planets_overview(refresh=False)
    assert st2.planets[0].planet_id == 801
    assert drv_mid_absent.atomic_js_calls == 2
    assert reloads[0] == 0

    # 3. Real Selenium driver gets Execution context destroyed mid-script -> treated as stale -> settles & recovers!
    drv_ctx_lost = _make_real_selenium_stub(
        js_seq=[
            WebDriverException("Execution context was destroyed, most likely because of a navigation."),
            _VALID_PLANETS_JSON,
        ]
    )
    with patch("backend.session.client.reader.run_timed_planets_reload", side_effect=_forbid_reload):
        st3 = _make_client(drv_ctx_lost).read_planets_overview(refresh=False)
    assert st3.planets[0].planet_id == 801
    assert reloads[0] == 0

    # 4. Non-real driver hits StaleElementReferenceException inside get_attribute -> settles -> recovers!
    drv_stale = _BasePlanetsStub(el_seq=[_StubEl(stale_on_attr=True), _VALID_PLANETS_JSON])
    with patch("backend.session.client.reader.run_timed_planets_reload", side_effect=_forbid_reload):
        st4 = _make_client(drv_stale).read_planets_overview(refresh=False)
    assert st4.planets[0].planet_id == 801
    assert drv_stale.find_json_calls == 2
    assert reloads[0] == 0

    # 5. Missing on initial read AND settle re-read -> single fallback F_planets reload recovers cleanly!
    drv_reload = _BasePlanetsStub(el_seq=[NoSuchElementException("missing"), NoSuchElementException("still missing")])
    reload_calls = [0]

    def _ok_reload(*_a: object, **_kw: object) -> str:
        reload_calls[0] += 1
        return f'<html><body><div id="json-container">{_VALID_PLANETS_JSON}</div></body></html>'

    with patch("backend.session.client.reader.run_timed_planets_reload", side_effect=_ok_reload):
        st5 = _make_client(drv_reload).read_planets_overview(refresh=False)
    assert st5.planets[0].planet_id == 801
    assert reload_calls[0] == 1

    # 6. CAPTCHA / portal redirect on initial missing HTML raises IMMEDIATELY (0 sleeps, 0 reloads!).
    sleeps.clear()
    drv_cap = _make_real_selenium_stub(
        js_seq=[None], page_sources=['<html><body><div class="cf-turnstile">Verify</div></body></html>']
    )
    with (
        patch("backend.session.client.reader.run_timed_planets_reload", side_effect=_forbid_reload),
        pytest.raises(AntiBotChallengeError),
    ):
        _make_client(drv_cap).read_planets_overview(refresh=False)
    assert sleeps == [] and reloads[0] == 0

    drv_portal = _make_real_selenium_stub(
        js_seq=[None], page_sources=['<html><body><div id="bitmeup-login">Login</div></body></html>']
    )
    with (
        patch("backend.session.client.reader.run_timed_planets_reload", side_effect=_forbid_reload),
        pytest.raises(SpaceInvasionAuthError, match="BitMeUp portal/login"),
    ):
        _make_client(drv_portal).read_planets_overview(refresh=False)
    assert sleeps == [] and reloads[0] == 0

    # 7. CAPTCHA appearing on settle re-read raises AntiBotChallengeError BEFORE fallback reload (0 reloads!).
    drv_mid_cap = _make_real_selenium_stub(
        js_seq=[None, None],
        page_sources=[
            "<html><body>loading</body></html>",
            '<html><body><div class="cf-turnstile">Verify</div></body></html>',
        ],
    )
    with (
        patch("backend.session.client.reader.run_timed_planets_reload", side_effect=_forbid_reload),
        pytest.raises(AntiBotChallengeError),
    ):
        _make_client(drv_mid_cap).read_planets_overview(refresh=False)
    assert reloads[0] == 0

    # 8. Permanent missing #json-container after reload raises SpaceInvasionAuthError (auth expiry preserved).
    drv_dead = _BasePlanetsStub(el_seq=[NoSuchElementException("gone")])
    with (
        patch(
            "backend.session.client.reader.run_timed_planets_reload", return_value="<html><body>expired</body></html>"
        ),
        pytest.raises(SpaceInvasionAuthError, match="missing #json-container"),
    ):
        _make_client(drv_dead).read_planets_overview(refresh=False)


def test_read_overview_from_action_page_handles_stale_element_with_prev_state_and_reraises_without(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Confirmed post-action overlay recovers cleanly on StaleElementReferenceException when `prev_state` is valid."""
    prev_state = GameState(
        timestamp=1_700_000_000.0,
        universe_id=31,
        user_id=42,
        nickname="Pilot",
        active_planet_id=801,
        planets=(
            PlanetState(
                planet_id=801,
                name="Homeworld",
                coords="02:380:12",
                planet_type="normal",
                temperature=20,
                fields_used=50,
                fields_max=200,
                energy=EnergyBalance(produced=600, used=400),
                resources=Resources(1000, 2000, 3000, 400),
                storage=Resources(50000, 50000, 50000, 50000),
                ships={"s11": 20},
            ),
        ),
    )
    page_html = "<html><body><script>var ress = [1500, 2500, 3500, 300];</script><div>Recycle sent</div></body></html>"

    class _RaiseCli:
        def __init__(self, exc: Exception) -> None:
            self._exc = exc

        def read_planets_overview(self, *, refresh: bool = True, priority: str = "normal") -> GameState:
            _ = (refresh, priority)
            raise self._exc

    cli_stale: Any = _RaiseCli(StaleElementReferenceException("stale node ?sid=SECRET_STALE_99"))
    with caplog.at_level(logging.WARNING, logger="backend.session.executor._planet_state"):
        out = read_overview_from_action_page(cli_stale, prev_state, 801, page_html, deduct_ships={"s11": 4})
    assert isinstance(out, GameState)
    assert out.planets[0].resources == Resources(1500, 2500, 3500, 300)
    assert out.planets[0].ships["s11"] == 16
    assert "SECRET_STALE_99" not in caplog.text

    with pytest.raises(StaleElementReferenceException):
        read_overview_from_action_page(cli_stale, None, 801, page_html)

    for fatal in (
        AntiBotChallengeError("CAPTCHA"),
        SpaceInvasionAuthError("expired"),
        RateLimitError("throttled", retry_after=10.0),
        WebDriverException("chrome not reachable"),
    ):
        with pytest.raises(type(fatal)):
            read_overview_from_action_page(_RaiseCli(fatal), prev_state, 801, page_html)  # type: ignore[arg-type]


def _make_research_state(
    *,
    now_ts: float,
    job_name: str,
    building_id: int | None = None,
    detail: str = "",
    offers: tuple[ResearchOffer, ...] = (),
) -> GameState:
    return GameState(
        timestamp=now_ts,
        universe_id=31,
        user_id=42,
        nickname="Pilot",
        active_planet_id=801,
        speedup_factor=20.0,
        planets=(
            PlanetState(
                planet_id=801,
                name="Homeworld",
                coords="02:380:12",
                planet_type="normal",
                temperature=20,
                fields_used=50,
                fields_max=200,
                energy=EnergyBalance(produced=600, used=400),
                resources=Resources(1000, 2000, 3000, 400),
                storage=Resources(50000, 50000, 50000, 50000),
            ),
        ),
        active_queues=(
            QueueJob(
                category="research",
                name=job_name,
                building_id=building_id,
                detail=detail,
                finish_ts=now_ts + 200.0 * 3600.0,
            ),
        ),
        research_offers=offers,
    )


def test_urplasma_extraction_excluded_from_reducible_research_and_holds_currency_in_both_shops() -> None:
    """Urplasma-extraction skips research cuts and HOLDS currency when allow_research=True (buffs/chests still run)."""
    assert URPLASMA_EXTRACTION_RESEARCH_ID == 16
    for non_red in ("Urplasma-extraction", "Urplasma-Extraktion", "Urplasma-Abbau", "URPLASMA extraction"):
        assert is_non_reducible_research_name(non_red) is True
    for red in ("Ion technology", "Hyperspace technology", "Mining technology", "", None):
        assert is_non_reducible_research_name(red) is False

    now = 1_765_000_000.0
    st_id16 = _make_research_state(now_ts=now, job_name="Special tech", building_id=16)
    st_en = _make_research_state(now_ts=now, job_name="Urplasma-extraction")
    st_de = _make_research_state(now_ts=now, job_name="Urplasma-Extraktion")
    st_detail = _make_research_state(now_ts=now, job_name="Research", detail="Urplasma-Abbau Lv 4")
    st_offer = _make_research_state(
        now_ts=now,
        job_name="",
        offers=(
            ResearchOffer(
                research_id=16,
                research_key="r16",
                name="Urplasma-extraction",
                current_level=3,
                target_level=4,
                cost=Resources(0, 0, 0, 0),
                can_research=False,
                status_text="active",
                active=True,
            ),
        ),
    )
    st_normal = _make_research_state(now_ts=now, job_name="Hyperspace technology", building_id=10)

    for st_ur in (st_id16, st_en, st_de, st_detail, st_offer):
        assert is_research_job_time_reducible(st_ur.active_queues[0], state=st_ur) is False
        assert resolve_active_research_remaining_seconds(st_ur, now_ts=now) == pytest.approx(200.0 * 3600.0)
        assert resolve_reducible_active_research_remaining_seconds(st_ur, now_ts=now) is None

    assert is_research_job_time_reducible(st_normal.active_queues[0], state=st_normal) is True
    assert resolve_reducible_active_research_remaining_seconds(st_normal, now_ts=now) == pytest.approx(200.0 * 3600.0)

    sent: list[dict[str, object]] = []

    class _CmdApi:
        def send_command(self, payload: dict[str, object]) -> dict[str, object]:
            sent.append(dict(payload))
            return {"ok": True, "executed": True}

        def get_bot_control(self) -> dict[str, object]:
            return {}

    lgr = logging.getLogger("test_b67_urplasma")
    gold_shop = {
        "page_present": True,
        "gold_balance": 25,
        "unopened_chests": 0,
        "gold_seen_ts": now,
        "shop_last_seen_ts": now,
        "offers": [
            {"idx": 1, "name": "Int. Transmitter Free Game", "cost": 5, "forbidden": False},
            {"idx": 2, "name": "4 hours reseach time reduction", "cost": 5, "forbidden": False},
        ],
    }
    snap_gold = BotControlSnapshot(
        paused=False,
        strategy_config_raw={"christmas_auto_spend_auto": True, "allow_raids": True},
        advent_calendar={"daily_login_bonus_present": False},
    )

    # 1. Gold Shop with allow_research=True (default): Urplasma-extraction active -> HOLDS Gold (0 IDT buys)!
    sent.clear()
    ok_g_ur = maybe_run_gold_shop_maintenance(
        _CmdApi(),  # type: ignore[arg-type]
        snapshot=snap_gold,
        state=st_en,
        next_action=None,
        effective_live=True,
        probation_active=False,
        logger=lgr,
        gold_shop=gold_shop,
        now_ts=now,
    )
    assert ok_g_ur is False
    assert sent == []

    # 1b. Gold chests STILL open cleanly during Urplasma-extraction (Gold safely banked)!
    sent.clear()
    ok_g_chest = maybe_run_gold_shop_maintenance(
        _CmdApi(),  # type: ignore[arg-type]
        snapshot=snap_gold,
        state=st_en,
        next_action=None,
        effective_live=True,
        probation_active=False,
        logger=lgr,
        gold_shop={**gold_shop, "unopened_chests": 10, "loot_batches": [1, 5, 10]},
        now_ts=now,
    )
    assert ok_g_chest is True
    assert sent == [{"command": "open_gold_chests", "batch_size": 10, "dry_run": False}]

    # 1c. Gold Shop with allow_research=False (StrategyConfig or raw snapshot) -> IDT fallback allowed!
    sent.clear()
    ok_g_no_res = maybe_run_gold_shop_maintenance(
        _CmdApi(),  # type: ignore[arg-type]
        snapshot=snap_gold,
        state=st_en,
        next_action=None,
        strategy_cfg=StrategyConfig(
            christmas_auto_spend_auto=True, allow_raids=True, allow_research=False, operator_quiet_hours_utc=""
        ),
        effective_live=True,
        probation_active=False,
        logger=lgr,
        gold_shop=gold_shop,
        now_ts=now,
    )
    assert ok_g_no_res is True
    assert sent == [{"command": "buy_gold_market_offer", "idx": 1, "amount": 5, "dry_run": False}]

    # 1d. Gold Shop: normal reducible research active -> immediately buys idx=2 research cut!
    sent.clear()
    ok_g_norm = maybe_run_gold_shop_maintenance(
        _CmdApi(),  # type: ignore[arg-type]
        snapshot=snap_gold,
        state=st_normal,
        next_action=None,
        effective_live=True,
        probation_active=False,
        logger=lgr,
        gold_shop=gold_shop,
        now_ts=now,
    )
    assert ok_g_norm is True
    assert sent == [{"command": "buy_gold_market_offer", "idx": 2, "amount": 5, "dry_run": False}]

    # 2. Christmas Shop with allow_research=True (default): Urplasma-extraction active -> HOLDS gifts (0 IDT buys)!
    xmas_offers = [
        {"tier": 1, "idx": 2, "cost": 100, "name": "4 hours research time reduction"},
        {"tier": 1, "idx": 3, "cost": 100, "name": "Interdimensional Transmitter free-game"},
        {"tier": 2, "idx": 4, "cost": 200, "name": "10 hours research time reduction"},
        {"tier": 2, "idx": 5, "cost": 150, "name": "Interdimensional Transmitter free-game"},
        {"tier": 2, "idx": 6, "cost": 300, "name": "20% faster flights (24 hours)"},
        {"tier": 2, "idx": 7, "cost": 500, "name": "Inactive Farmer (+50% steal) (24 hours)"},
    ]
    snap_xmas = BotControlSnapshot(
        paused=False,
        strategy_config_raw={"christmas_auto_spend_auto": True, "allow_raids": True},
        advent_calendar={"daily_login_bonus_present": False},
        christmas_event={
            "enabled": True,
            "due": False,
            "offers": xmas_offers,
            "gifts": {"green": 400, "blue": 600, "yellow": 0, "red": 0},
            "faster_flights_until_ts": now + 20.0 * 3600.0,
            "inactive_farmer_until_ts": now + 20.0 * 3600.0,
        },
    )
    sent.clear()
    ok_x_ur = maybe_auto_spend_christmas_gifts_in_batch(
        _CmdApi(),  # type: ignore[arg-type]
        snapshot=snap_xmas,
        state=st_en,
        next_action=None,
        effective_live=True,
        probation_active=False,
        logger=lgr,
        now_ts=now,
    )
    assert ok_x_ur is False
    assert sent == []

    # 2b. Christmas 24h buffs STILL renew cleanly during Urplasma-extraction!
    snap_xmas_buff = BotControlSnapshot(
        paused=False,
        strategy_config_raw={"christmas_auto_spend_auto": True, "allow_raids": True},
        advent_calendar={"daily_login_bonus_present": False},
        christmas_event={
            **dict(snap_xmas.christmas_event or {}),
            "faster_flights_until_ts": 0.0,
        },
    )
    sent.clear()
    ok_x_buff = maybe_auto_spend_christmas_gifts_in_batch(
        _CmdApi(),  # type: ignore[arg-type]
        snapshot=snap_xmas_buff,
        state=st_en,
        next_action=None,
        effective_live=True,
        probation_active=False,
        logger=lgr,
        now_ts=now,
    )
    assert ok_x_buff is True
    assert sent == [{"command": "buy_christmas_offer", "tier": 2, "idx": 6, "amount": 1, "dry_run": False}]

    # 2c. Christmas Shop with allow_research=False -> IDT fallback allowed!
    snap_xmas_no_res = BotControlSnapshot(
        paused=False,
        strategy_config_raw={"christmas_auto_spend_auto": True, "allow_raids": True, "allow_research": False},
        advent_calendar={"daily_login_bonus_present": False},
        christmas_event=dict(snap_xmas.christmas_event or {}),
    )
    sent.clear()
    ok_x_no_res = maybe_auto_spend_christmas_gifts_in_batch(
        _CmdApi(),  # type: ignore[arg-type]
        snapshot=snap_xmas_no_res,
        state=st_en,
        next_action=None,
        effective_live=True,
        probation_active=False,
        logger=lgr,
        now_ts=now,
    )
    assert ok_x_no_res is True
    assert sent == [{"command": "buy_christmas_offer", "tier": 2, "idx": 5, "amount": 4, "dry_run": False}]

    # 2d. Christmas Shop: normal reducible research active -> immediately buys tier-2 10h research cut!
    sent.clear()
    ok_x_norm = maybe_auto_spend_christmas_gifts_in_batch(
        _CmdApi(),  # type: ignore[arg-type]
        snapshot=snap_xmas,
        state=st_normal,
        next_action=None,
        effective_live=True,
        probation_active=False,
        logger=lgr,
        now_ts=now,
    )
    assert ok_x_norm is True
    assert sent == [{"command": "buy_christmas_offer", "tier": 2, "idx": 4, "amount": 3, "dry_run": False}]

    # 3. Minimal strategy_cfg stub without `allow_research` attribute defaults safely to hold=True!
    stub_cfg = SimpleNamespace(
        christmas_auto_spend_auto=True,
        allow_raids=True,
        boost_day_start_utc="",
        operator_quiet_hours_utc="",
    )
    sent.clear()
    assert (
        maybe_run_gold_shop_maintenance(
            _CmdApi(),  # type: ignore[arg-type]
            snapshot=BotControlSnapshot(paused=False, advent_calendar={"daily_login_bonus_present": False}),
            state=st_en,
            next_action=None,
            strategy_cfg=stub_cfg,
            effective_live=True,
            probation_active=False,
            logger=lgr,
            gold_shop=gold_shop,
            now_ts=now,
        )
        is False
    )
    assert (
        maybe_auto_spend_christmas_gifts_in_batch(
            _CmdApi(),  # type: ignore[arg-type]
            snapshot=BotControlSnapshot(
                paused=False,
                advent_calendar={"daily_login_bonus_present": False},
                christmas_event=dict(snap_xmas.christmas_event or {}),
            ),
            state=st_en,
            next_action=None,
            strategy_cfg=stub_cfg,
            effective_live=True,
            probation_active=False,
            logger=lgr,
            now_ts=now,
        )
        is False
    )
    assert sent == []


def test_gold_shop_parser_excludes_chest_loot_banners_and_gold_log_and_formats_deduction_hint() -> None:
    """Chest reward banners and Gold Log rows never collide with real offers; deduction failure carries redacted hint."""
    html = (
        '<html><body><div class="header-wrapper">'
        '<div id="pump"><a href="indexInternal.es?action=internalEventShop&amp;autoevent=1"><b>282</b></a></div>'
        '</div><div class="page-content">'
        '<div class="nachricht ecoshadow"><table>'
        "<tr><td>Pig iron: 4795935</td><td>Metal: 1325591</td><td>Kryptonite: 5801347</td>"
        "<td>Spice: 820616</td><td>Gold: 47</td></tr>"
        "<tr><td>Roheisen: 120000 Metall: 80000 Kryptonit: 50000 Spice: 10000 Gold: 12</td></tr>"
        "</table></div>"
        '<div class="nachricht ecoshadow">'
        '<div id="gold-amount-1"><input id="gold-amount-1-input" value="1" />'
        '<input type="button" value="continue" onclick="buy_pack(\'Int. Transmitter Free Game\',5, 1, \'gold-amount-1-input\');" /></div>'
        "</div>"
        '<div class="nachricht ecoshadow">'
        '<div id="gold-amount-9"><input id="gold-amount-9-input" value="1" />'
        '<input type="button" value="continue" onclick="buy_pack(\'+10% alien loot\',15, 9, \'gold-amount-9-input\');" /></div>'
        "</div>"
        '<div class="nachricht ecoshadow"><table><tr><td>Planet move</td><td>100 Gold</td></tr></table></div>'
        '<div class="nachricht ecoshadow"><h3>Gold Log</h3><table>'
        "<tr><td>2026-12-04 11:53:36</td><td>buy item: Int. Transmitter Free Game - 5 Gold</td></tr>"
        "<tr><td>2026-12-04 11:50:00</td><td>Chest reward: 15 Gold</td></tr>"
        "</table></div>"
        "</div></body></html>"
    )
    st = parse_gold_event_shop(html)
    assert st.page_present is True
    assert st.gold_balance == 282
    names = [o.name for o in st.offers]
    assert names == ["Int. Transmitter Free Game", "+10% alien loot", "Planet move"]
    idx9 = [o for o in st.offers if o.idx == 9]
    assert len(idx9) == 1 and idx9[0].name == "+10% alien loot" and idx9[0].cost == 15
    assert st.offers[2].forbidden is True

    # Redacted hint helper + executor deduction failure error message
    msg = format_gold_deduction_error(277, 282, "Research cannot be reduced for Urplasma ?sid=SECRET_HINT_42")
    assert msg.startswith("Gold deduction failed: expected 277, got 282. Page hint: ")
    assert "Research cannot be reduced for Urplasma" in msg
    assert "SECRET_HINT_42" not in msg and "REDACTED" in msg
    assert format_gold_deduction_error(277, 282, "") == "Gold deduction failed: expected 277, got 282."

    # Verify execute_buy_gold_market_offer_impl appends redacted Page hint when Gold balance stays unchanged.
    shop_unchanged = (
        '<html><body><div class="header-wrapper">'
        '<div id="pump"><a href="indexInternal.es?action=internalEventShop&amp;autoevent=1"><b>282</b></a></div>'
        '</div><div class="page-content">'
        "<div>Error: Research time reduction not allowed here sid=LEAK_SHOP_77</div>"
        '<div id="gold-amount-2"><input id="gold-amount-2-input" value="1" />'
        '<input type="button" value="continue" onclick="buy_pack(\'4 hours reseach time reduction\',5, 2, \'gold-amount-2-input\');" /></div>'
        '<div id="gs-overlay"><div id="gs-ov-item">4 hours reseach time reduction</div><div id="gs-ov-price">5</div>'
        '<button class="gsov__go">Exchange</button></div>'
        "</div></body></html>"
    )

    class _BtnEl:
        def __init__(self, *, text: str = "", value: str = "", onclick: str = "") -> None:
            self.text = text
            self._value = value
            self._onclick = onclick

        def is_displayed(self) -> bool:
            return True

        def clear(self) -> None:
            self._value = ""

        def send_keys(self, v: str) -> None:
            self._value = v

        def click(self) -> None:
            return None

        def get_attribute(self, name: str) -> str:
            return {"value": self._value, "onclick": self._onclick}.get(name, "")

    inp_el = _BtnEl(value="1")
    cont_el = _BtnEl(
        value="continue", onclick="buy_pack('4 hours reseach time reduction',5, 2, 'gold-amount-2-input');"
    )
    ov_el = _BtnEl(text="ok")
    item_el = _BtnEl(text="4 hours reseach time reduction")
    price_el = _BtnEl(text="5")
    go_el = _BtnEl(text="Exchange")

    class _NoDeductDriver:
        page_source = shop_unchanged

        def execute_script(self, script: str, *_a: object) -> object:
            if "__siNavToken" in script:
                return "changed"
            return None

        def find_elements(self, _by: str, css: str) -> list[_BtnEl]:
            return {
                "#gold-amount-2-input": [inp_el],
                '#gold-amount-2 input[value="continue"]': [cont_el],
                "#gs-overlay": [ov_el],
                "#gs-ov-item": [item_el],
                "#gs-ov-price": [price_el],
                "button.gsov__go": [go_el],
            }.get(css, [])

    class _NoDeductCli:
        driver = _NoDeductDriver()

        def open_header_bar_action(self, *_a: object, **_kw: object) -> str:
            return shop_unchanged

        def _switch_frame(self, _f: str) -> None:
            return None

        def _mark_frame_navigation(self, _f: str) -> str:
            return "tok_1"

        def _wait_frame_ready(self, *_a: object, **_kw: object) -> str:
            return shop_unchanged

    with (
        patch("backend.session.executor._gold_shop.open_header_bar_action_impl", return_value=shop_unchanged),
        pytest.raises(RuntimeError, match="Gold deduction failed: expected 277, got 282") as exc_info,
    ):
        execute_buy_gold_market_offer_impl(_NoDeductCli(), idx=2, amount=1, dry_run=False)  # type: ignore[arg-type]
    err_txt = str(exc_info.value)
    assert "Page hint:" in err_txt
    assert "not allowed here" in err_txt
    assert "LEAK_SHOP_77" not in err_txt and "REDACTED" in err_txt


def test_planets_atomic_read_and_mid_reload_recovery_real_headless_chrome() -> None:
    """Real headless Chrome (`127.0.0.1:0`) verifies atomic `#json-container` read and mid-reload recovery."""
    chrome_bin = shutil.which("google-chrome") or shutil.which("chromium")
    cached_drivers = sorted((Path.home() / ".cache" / "selenium" / "chromedriver").glob("**/chromedriver"))
    if not chrome_bin or not cached_drivers:
        pytest.skip("google-chrome or cached chromedriver not present in environment")

    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options
    from selenium.webdriver.chrome.service import Service

    mode_box: dict[str, Any] = {"mode": "normal", "planets_hits": 0, "shell_hits": 0}

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path.startswith("/indexGame.es"):
                mode_box["shell_hits"] += 1
                body = (
                    "<!doctype html><html><body>"
                    '<iframe id="F_planets" src="/indexInternal.es?action=internalPlanetsOverview"></iframe>'
                    '<iframe id="F_Hauptframe" src="/home"></iframe>'
                    '<iframe id="F_Navi" src="/navi"></iframe>'
                    "</body></html>"
                ).encode()
            elif "internalPlanetsOverview" in self.path:
                mode_box["planets_hits"] += 1
                hit = int(mode_box["planets_hits"])
                mode = str(mode_box["mode"])
                if mode == "delayed_inject":
                    body = (
                        "<!doctype html><html><body><script>"
                        f"setTimeout(function(){{ var d=document.createElement('div'); d.id='json-container';"
                        f"d.textContent={_VALID_PLANETS_JSON!r}; document.body.appendChild(d); }}, 120);"
                        "</script></body></html>"
                    ).encode()
                elif mode == "missing_then_reload" and hit == 1:
                    body = b"<!doctype html><html><body>reloading...</body></html>"
                elif mode == "self_reloading" and hit == 1:
                    body = (
                        b"<!doctype html><html><body><script>"
                        b"setTimeout(function(){ location.reload(); }, 60);"
                        b"</script></body></html>"
                    )
                else:
                    body = f'<!doctype html><html><body><div id="json-container">{_VALID_PLANETS_JSON}</div></body></html>'.encode()
            else:
                body = b"<!doctype html><html><body>ok</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: object) -> None:
            return None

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
        base = f"http://127.0.0.1:{port}"
        lim = PageViewLimiter(max_views_per_minute=10_000, min_delay_range=(0.0, 0.0))
        cli = GameBrowserClient(driver, min_nav_delay=(0.0, 0.0), timeout=5.0, page_limiter=lim)

        # 1. Normal atomic read
        mode_box.update({"mode": "normal", "planets_hits": 0, "shell_hits": 0})
        driver.get(f"{base}/indexGame.es")
        st1 = cli.read_planets_overview(refresh=False)
        assert st1.planets[0].planet_id == 801
        assert mode_box["planets_hits"] == 1 and mode_box["shell_hits"] == 1

        # 2. Initially missing #json-container injected after 120ms -> settles & recovers with 0 reloads!
        mode_box.update({"mode": "delayed_inject", "planets_hits": 0, "shell_hits": 0})
        driver.get(f"{base}/indexGame.es")
        st2 = cli.read_planets_overview(refresh=False)
        assert st2.planets[0].planet_id == 801
        assert mode_box["planets_hits"] == 1 and mode_box["shell_hits"] == 1

        # 3. Missing #json-container on hit #1 -> settles -> single fallback F_planets reload recovers cleanly!
        mode_box.update({"mode": "missing_then_reload", "planets_hits": 0, "shell_hits": 0})
        driver.get(f"{base}/indexGame.es")
        st3 = cli.read_planets_overview(refresh=False)
        assert st3.planets[0].planet_id == 801
        assert mode_box["planets_hits"] == 2 and mode_box["shell_hits"] == 1

        # 4. Active in-flight iframe self-reload on hit #1 -> settles & recovers on hit #2 without top-shell reload!
        mode_box.update({"mode": "self_reloading", "planets_hits": 0, "shell_hits": 0})
        driver.get(f"{base}/indexGame.es")
        st4 = cli.read_planets_overview(refresh=False)
        assert st4.planets[0].planet_id == 801
        assert mode_box["planets_hits"] == 2 and mode_box["shell_hits"] == 1
    finally:
        driver.quit()
        server.shutdown()
        server.server_close()
