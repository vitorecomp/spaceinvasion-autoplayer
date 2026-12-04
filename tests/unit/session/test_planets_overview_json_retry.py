"""Hermetic unit tests for b65: F_planets partial/truncated JSON retry and post-action overview fallback."""

from __future__ import annotations

import json
import logging
from typing import Any
from unittest.mock import patch

import pytest
from selenium.common.exceptions import NoSuchElementException, WebDriverException
from selenium.webdriver.common.by import By

from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client import GameBrowserClient, PageViewLimiter, RateLimitError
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
_TRUNCATED_PLANETS_JSON = _VALID_PLANETS_JSON[:120]


class _FakeEl:
    def __init__(self, *, attrs: dict[str, str] | None = None) -> None:
        self._attrs = dict(attrs or {})

    def get_attribute(self, name: str) -> str | None:
        return self._attrs.get(name)


class _FakeSwitchTo:
    def __init__(self, driver: _PlanetsFakeDriver) -> None:
        self._driver = driver

    def default_content(self) -> None:
        self._driver.default_content_calls += 1
        self._driver.active_frame = None

    def frame(self, target: object) -> None:
        fid = "F_planets" if (target is self._driver.planets_frame or target == "F_planets") else str(target)
        self._driver.frame_switch_calls.append(fid)
        self._driver.active_frame = fid


class _PlanetsFakeDriver:
    def __init__(
        self,
        *,
        container_sequence: list[str | Exception],
        ready_states: list[str] | None = None,
        page_source: str = "<html><body>planets</body></html>",
        page_source_on_missing: str | None = None,
    ) -> None:
        self.planets_frame = _FakeEl(
            attrs={"id": "F_planets", "src": "https://uni.test/indexInternal.es?action=internalPlanetsOverview&sid=s1"}
        )
        self.active_frame: str | None = None
        self.default_content_calls = 0
        self.frame_switch_calls: list[str] = []
        self.switch_to = _FakeSwitchTo(self)
        self.current_url = "https://uni.test/indexInternal.es?action=internalHome&sid=s1"
        self.page_source = page_source
        self._page_source_on_missing = page_source_on_missing
        self._seq = list(container_sequence)
        self._ready_states = list(ready_states or ["complete"])
        self.ready_probes = 0
        self.container_reads = 0

    def find_element(self, by: str, value: str) -> _FakeEl:
        if by == By.ID and value == "F_planets":
            return self.planets_frame
        if by == By.ID and value == "json-container":
            if self.active_frame != "F_planets":
                raise NoSuchElementException("top document has no #json-container")
            self.container_reads += 1
            item = self._seq.pop(0) if len(self._seq) > 1 else self._seq[0]
            if isinstance(item, Exception):
                if self._page_source_on_missing is not None:
                    self.page_source = self._page_source_on_missing
                raise item
            return _FakeEl(attrs={"textContent": item})
        raise NoSuchElementException(f"No element {by}={value}")

    def execute_script(self, script: str, *_args: object) -> object:
        if "location.href" in script:
            return "https://uni.test/indexInternal.es?action=internalPlanetsOverview&sid=s1"
        if "document.readyState" in script:
            if self.active_frame != "F_planets":
                return "complete"
            self.ready_probes += 1
            return self._ready_states.pop(0) if len(self._ready_states) > 1 else self._ready_states[0]
        return ""


def _make_client(drv: _PlanetsFakeDriver) -> GameBrowserClient:
    lim = PageViewLimiter(max_views_per_minute=10_000, min_delay_range=(0.0, 0.0))
    return GameBrowserClient(drv, min_nav_delay=(0.0, 0.0), page_limiter=lim)  # type: ignore[arg-type]


def test_read_planets_overview_recovers_truncated_json_on_settle_reread(monkeypatch: pytest.MonkeyPatch) -> None:
    """Truncated `#json-container` on `refresh=False` forces a real `F_planets` re-switch and recovers without reload."""
    drv = _PlanetsFakeDriver(container_sequence=[_TRUNCATED_PLANETS_JSON, _VALID_PLANETS_JSON])
    client = _make_client(drv)

    sleeps: list[float] = []

    def _sleep_and_drop_frame_focus(sec: float) -> None:
        sleeps.append(sec)
        # Simulate F_planets detaching / Chrome losing frame focus back to top document during settle.
        drv.active_frame = None

    monkeypatch.setattr("backend.session.client._reader_planets_retry.client_sleep", _sleep_and_drop_frame_focus)

    reload_calls = 0

    def _forbid_reload(*_a: object, **_kw: object) -> str | None:
        nonlocal reload_calls
        reload_calls += 1
        return None

    with patch("backend.session.client.reader.run_timed_planets_reload", side_effect=_forbid_reload):
        st = client.read_planets_overview(refresh=False)

    assert isinstance(st, GameState)
    assert st.universe_id == 31
    assert len(st.planets) == 1 and st.planets[0].planet_id == 801
    assert drv.container_reads == 2
    assert drv.default_content_calls >= 2
    assert drv.frame_switch_calls == ["F_planets", "F_planets"]
    assert reload_calls == 0
    assert sleeps == [pytest.approx(0.2)]

    # On real Selenium drivers, settle clears tracked frame and re-switches F_planets on every readyState probe + reread.
    drv_real = _PlanetsFakeDriver(
        container_sequence=[_TRUNCATED_PLANETS_JSON, _VALID_PLANETS_JSON],
        ready_states=["loading", "interactive", "complete"],
    )
    client_real = _make_client(drv_real)

    real_sleeps: list[float] = []
    now = [100.0]

    def _adv_sleep(sec: float) -> None:
        real_sleeps.append(sec)
        now[0] += sec
        # Drop frame focus on every sleep so stale cached-frame tracking would probe top document and fail.
        drv_real.active_frame = None

    monkeypatch.setattr("backend.session.client._reader_planets_retry.client_sleep", _adv_sleep)
    monkeypatch.setattr("backend.session.client._reader_planets_retry.client_monotonic", lambda: now[0])
    monkeypatch.setattr("backend.session.client._reader_planets_retry.is_real_selenium_driver", lambda _d: True)

    with patch("backend.session.client.reader.run_timed_planets_reload", side_effect=_forbid_reload):
        st_real = client_real.read_planets_overview(refresh=False)
    assert st_real.planets[0].planet_id == 801
    assert drv_real.ready_probes == 3
    assert drv_real.default_content_calls >= 5
    assert drv_real.frame_switch_calls == ["F_planets"] * 5
    assert real_sleeps == [pytest.approx(0.2), pytest.approx(0.05), pytest.approx(0.05)]
    assert reload_calls == 0


def test_read_planets_overview_falls_back_to_single_frame_reload_and_redacts_permanent_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Persistent truncation on settle re-read falls back once to `_reload_planets_frame`; permanent error is redacted."""
    sleeps: list[float] = []
    monkeypatch.setattr("backend.session.client._reader_planets_retry.client_sleep", sleeps.append)

    drv = _PlanetsFakeDriver(container_sequence=[_TRUNCATED_PLANETS_JSON, _TRUNCATED_PLANETS_JSON])
    client = _make_client(drv)
    reload_calls = 0

    def _fake_reload(*_a: object, **_kw: object) -> str:
        nonlocal reload_calls
        reload_calls += 1
        return f'<html><body><div id="json-container">{_VALID_PLANETS_JSON}</div></body></html>'

    with patch("backend.session.client.reader.run_timed_planets_reload", side_effect=_fake_reload):
        st = client.read_planets_overview(refresh=False)

    assert isinstance(st, GameState)
    assert st.planets[0].planet_id == 801
    assert reload_calls == 1
    assert drv.container_reads == 2
    assert sleeps == [pytest.approx(0.2)]

    # If refresh=True already reloaded F_planets and both reads stay malformed with sid=, do NOT reload twice & redact.
    bad_with_sid = '{"url": "indexInternal.es?action=internalHome&sid=SECRETTOKEN999"'
    drv_bad = _PlanetsFakeDriver(container_sequence=[bad_with_sid, bad_with_sid])
    client_bad = _make_client(drv_bad)
    reload_bad_calls = 0

    def _fake_bad_reload(*_a: object, **_kw: object) -> str:
        nonlocal reload_bad_calls
        reload_bad_calls += 1
        return f'<html><body><div id="json-container">{bad_with_sid}</div></body></html>'

    with (
        caplog.at_level(logging.WARNING, logger="backend.session.client._reader_planets_retry"),
        patch("backend.session.client.reader.run_timed_planets_reload", side_effect=_fake_bad_reload),
        pytest.raises(json.JSONDecodeError) as exc_info,
    ):
        client_bad.read_planets_overview(refresh=True)

    assert reload_bad_calls == 1
    assert "SECRETTOKEN999" not in str(exc_info.value)
    assert "SECRETTOKEN999" not in exc_info.value.doc
    assert any("Failed to parse F_planets overview JSON" in r.message for r in caplog.records)
    assert all("SECRETTOKEN999" not in r.message for r in caplog.records)


def test_read_planets_overview_preserves_missing_container_antibot_and_portal_guards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing `#json-container`, Turnstile CAPTCHA, and BitMeUp portal redirect keep exact security error handling."""
    monkeypatch.setattr("backend.session.client._reader_planets_retry.client_sleep", lambda _s: None)

    # 1. Plain missing #json-container -> SpaceInvasionAuthError (session expired).
    drv_miss = _PlanetsFakeDriver(
        container_sequence=[NoSuchElementException("missing")],
        page_source="<html><body>Empty session page</body></html>",
    )
    with pytest.raises(SpaceInvasionAuthError, match="missing #json-container"):
        _make_client(drv_miss).read_planets_overview(refresh=False)

    # 2. Missing #json-container on Turnstile CAPTCHA page -> AntiBotChallengeError.
    drv_cap = _PlanetsFakeDriver(
        container_sequence=[NoSuchElementException("missing")],
        page_source='<html><body><div class="cf-turnstile">Verify you are human</div></body></html>',
    )
    with pytest.raises(AntiBotChallengeError):
        _make_client(drv_cap).read_planets_overview(refresh=False)

    # 3. Missing #json-container on BitMeUp portal redirect -> SpaceInvasionAuthError (portal/login).
    drv_portal = _PlanetsFakeDriver(
        container_sequence=[NoSuchElementException("missing")],
        page_source='<html><body><div class="bitmeup-login">Log in</div></body></html>',
    )
    with pytest.raises(SpaceInvasionAuthError, match="BitMeUp portal/login"):
        _make_client(drv_portal).read_planets_overview(refresh=False)

    # 4. Truncated JSON on initial read followed by CAPTCHA on settle re-read -> AntiBotChallengeError (0 reloads!).
    drv_mid_cap = _PlanetsFakeDriver(
        container_sequence=[_TRUNCATED_PLANETS_JSON, NoSuchElementException("missing")],
        page_source_on_missing='<html><body><div class="cf-turnstile">Verify</div></body></html>',
    )
    reloads = 0

    def _count_reload(*_a: object, **_kw: object) -> str | None:
        nonlocal reloads
        reloads += 1
        return None

    with (
        patch("backend.session.client.reader.run_timed_planets_reload", side_effect=_count_reload),
        pytest.raises(AntiBotChallengeError),
    ):
        _make_client(drv_mid_cap).read_planets_overview(refresh=False)
    assert reloads == 0


def test_read_overview_from_action_page_falls_back_on_json_error_and_propagates_security_errors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Post-action overview overlay falls back to `prev_state` on JSON error while propagating auth/CAPTCHA/rate-limit."""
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
                resources=Resources(pig_iron=1000, metal=2000, kryptonite=3000, spice=400),
                storage=Resources(pig_iron=50000, metal=50000, kryptonite=50000, spice=50000),
                buildings={"b1": 10},
                ships={"s11": 20, "s4": 10},
            ),
        ),
    )
    page_html = (
        "<html><body><script>var ress = [1100, 2200, 3300, 350];</script><div>Fleet dispatched</div></body></html>"
    )

    class _RaisingClient:
        def __init__(self, exc: Exception) -> None:
            self._exc = exc
            self.calls: list[bool] = []

        def read_planets_overview(self, *, refresh: bool = True, priority: str = "normal") -> GameState:
            _ = priority
            self.calls.append(refresh)
            raise self._exc

    # 1. Transient JSONDecodeError with valid prev_state -> falls back cleanly with header resources + ship deduction!
    cli_json: Any = _RaisingClient(
        json.JSONDecodeError("Unterminated string sid=SECRET123", '{"a": "sid=SECRET123', 10)
    )
    with caplog.at_level(logging.WARNING, logger="backend.session.executor._planet_state"):
        out = read_overview_from_action_page(cli_json, prev_state, 801, page_html, deduct_ships={"s11": 5})

    assert cli_json.calls == [False]
    assert isinstance(out, GameState)
    p0 = out.planets[0]
    assert p0.resources == Resources(pig_iron=1100, metal=2200, kryptonite=3300, spice=350)
    assert p0.ships["s11"] == 15
    assert p0.ships["s4"] == 10
    assert any("Transient F_planets overview JSON decode failure" in r.message for r in caplog.records)
    assert all("SECRET123" not in r.message for r in caplog.records)

    # 2. ValueError also falls back cleanly when prev_state is valid, but re-raises when prev_state is None.
    cli_val: Any = _RaisingClient(ValueError("truncated overview payload"))
    out_val = read_overview_from_action_page(cli_val, prev_state, 801, page_html, deduct_ships={"s11": 2})
    assert isinstance(out_val, GameState) and out_val.planets[0].ships["s11"] == 18

    with pytest.raises(ValueError, match="truncated overview payload"):
        read_overview_from_action_page(cli_val, None, 801, page_html)

    # 3. Security / auth / rate-limit / WebDriver errors are NEVER swallowed!
    for sec_exc in (
        AntiBotChallengeError("CAPTCHA gate"),
        SpaceInvasionAuthError("Session expired"),
        RateLimitError("Rate limited", retry_after=30.0),
        WebDriverException("chrome not reachable"),
    ):
        cli_sec: Any = _RaisingClient(sec_exc)
        with pytest.raises(type(sec_exc)):
            read_overview_from_action_page(cli_sec, prev_state, 801, page_html, deduct_ships={"s11": 5})
