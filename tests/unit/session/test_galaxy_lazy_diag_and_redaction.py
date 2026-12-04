"""Unit tests for b61: lazy F_Navi p_galaxy diagnostics on open_galaxy and sid= redaction across guards/diag."""

from __future__ import annotations

import logging

import pytest
from selenium.common.exceptions import NoSuchElementException, WebDriverException
from selenium.webdriver.common.by import By

from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client import GameBrowserClient, PageViewLimiter
from backend.session.client._guards_diag import capture_dom_diag
from backend.session.limiter import RateLimitError

_SECRET_TOP = "TOPSECRET_SID_111"
_SECRET_FRAME = "FRAMESECRET_SID_222"
_SECRET_NAVI = "NAVISECRET_SID_333"
_SECRET_HTML = "HTMLSECRET_SID_444"
_SECRET_ERR = "ERRSECRET_SID_555"
_ALL_SECRETS = (_SECRET_TOP, _SECRET_FRAME, _SECRET_NAVI, _SECRET_HTML, _SECRET_ERR)


class _El:
    def __init__(self, eid: str) -> None:
        self._eid = eid

    def get_attribute(self, name: str) -> str:
        return self._eid if name == "id" else ""


class _SwitchTo:
    def __init__(self, drv: _RealLikeCdpDriver) -> None:
        self._drv = drv

    def default_content(self) -> None:
        self._drv.events.append("switch:default")
        self._drv.current_frame = None

    def frame(self, target: object) -> None:
        fid = target.get_attribute("id") if isinstance(target, _El) else str(target)
        self._drv.events.append(f"switch:{fid}")
        self._drv.current_frame = fid

    def parent_frame(self) -> None:
        self._drv.current_frame = None

    def window(self, _handle: str) -> None:
        self._drv.current_frame = None

    def new_window(self, _kind: str = "tab") -> None:
        self._drv.current_frame = None


class _RealLikeCdpDriver:
    __module__ = "selenium.webdriver.chrome.webdriver"

    def __init__(
        self,
        *,
        fail_nav_exc: BaseException | None = None,
        fail_p_galaxy_exc: BaseException | None = None,
        fail_top_url_exc: BaseException | None = None,
    ) -> None:
        self._top_url = f"https://spaceinvasion.bitmeup.com/indexGame.es?sid={_SECRET_TOP}"
        self._fail_top_url_exc = fail_top_url_exc
        self.fail_nav_exc = fail_nav_exc
        self.fail_p_galaxy_exc = fail_p_galaxy_exc
        self.window_handles = ["win-1"]
        self.current_frame: str | None = "F_Hauptframe"
        self.switch_to = _SwitchTo(self)
        self.events: list[str] = []
        self.nav_token: str | None = None
        self.frames: dict[str, dict[str, str]] = {
            "F_Navi": {
                "href": f"https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalNavi&sid={_SECRET_NAVI}",
                "html": "<html><body>navi</body></html>",
            },
            "F_Hauptframe": {
                "href": f"https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalHome&sid={_SECRET_FRAME}",
                "html": (
                    "<!doctype html><html><body><div id='galaxy-bar'></div>"
                    "<input name='galaxy' value='2'/><input name='system' value='314'/>"
                    '<textarea id=\'json-element\'>{"position":{"galaxy":2,"system":314},"planets":{}}</textarea>'
                    "</body></html>"
                ),
            },
        }

    @property
    def current_url(self) -> str:
        if self._fail_top_url_exc is not None:
            raise self._fail_top_url_exc
        return self._top_url

    @property
    def page_source(self) -> str:
        return self.frames[self.current_frame]["html"] if self.current_frame else "<html></html>"

    def execute_cdp_cmd(self, _cmd: str, _params: dict[str, object]) -> object:
        return {}

    def find_element(self, by: str, value: str) -> _El:
        if by == By.ID and value in self.frames:
            return _El(value)
        raise NoSuchElementException(f"missing {by}={value}")

    def find_elements(self, _by: str, _value: str) -> list[_El]:
        return []

    def execute_script(self, script: str, *args: object) -> object:
        if "window.p_galaxy" in script:
            self.events.append(f"exec:p_galaxy@{self.current_frame}")
            if self.fail_p_galaxy_exc is not None:
                raise self.fail_p_galaxy_exc
            return (
                f"function p_galaxy(){{ location.href='indexInternal.es?action=internalGalaxy&sid={_SECRET_NAVI}'; }}"
            )
        if "window.top && window.top.document" in script and "F_Navi" in script:
            self.events.append("exec:shell_sid")
            return f"sid={_SECRET_NAVI}"
        if "window.__siNavToken = arguments[0]" in script:
            self.nav_token = str(args[0])
            return self.current_frame or "__top__"
        if "location.href = arguments[0]" in script and args:
            self.events.append(f"exec:nav@{self.current_frame}")
            if self.fail_nav_exc is not None:
                raise self.fail_nav_exc
            self.frames["F_Hauptframe"]["href"] = str(args[0])
            self.nav_token = None
            return {"ok": True, "fid": "F_Hauptframe"}
        if "typeof window.__siNavToken" in script:
            fid = self.current_frame or "F_Hauptframe"
            return {
                "ready": "complete",
                "href": self.frames[fid]["href"],
                "token": self.nav_token,
                "fid": fid,
                "nav": {"rs": 10.0, "re": 20.0, "di": 30.0, "dc": 40.0},
            }
        if "return String(location.href" in script or "return location.href" in script:
            self.events.append(f"exec:href@{self.current_frame}")
            return self.frames[self.current_frame]["href"] if self.current_frame else self._top_url
        if "maxG" in script and "window.si" in script:
            return {"ok": True, "maxG": 14, "maxS": 400}
        return None


def _make_client(drv: _RealLikeCdpDriver) -> GameBrowserClient:
    lim = PageViewLimiter(max_views_per_minute=10_000, min_delay_range=(0.0, 0.0))
    return GameBrowserClient(drv, detach_on_close=True, page_limiter=lim, min_nav_delay=(0.0, 0.0), timeout=2.0)  # type: ignore[arg-type]


def test_open_galaxy_happy_path_skips_f_navi_and_p_galaxy_js() -> None:
    """Happy-path `open_galaxy` with `detach_on_close=True` on real Chrome never switches to `F_Navi` or reads `p_galaxy`."""
    drv = _RealLikeCdpDriver()
    cli = _make_client(drv)
    html, gal, sys_num = cli.open_galaxy_with_coords(galaxy=2, system=314)
    assert "galaxy-bar" in html
    assert (gal, sys_num) == (2, 314)
    assert "switch:F_Navi" not in drv.events
    assert not any(ev.startswith("exec:p_galaxy") for ev in drv.events)


def test_open_galaxy_failure_captures_hauptframe_before_f_navi_and_redacts_all_sids(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """On `open_galaxy` failure, `capture_dom_diag` reads `F_Hauptframe` BEFORE `F_Navi` `p_galaxy`, with zero raw `sid=`."""
    nav_err = WebDriverException(
        f"timeout loading https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalGalaxy&sid={_SECRET_ERR}"
    )
    drv = _RealLikeCdpDriver(fail_nav_exc=nav_err)
    cli = _make_client(drv)
    with caplog.at_level(logging.WARNING, logger="backend.session.client.galaxy"):
        with pytest.raises(WebDriverException):
            cli.open_galaxy_with_coords(galaxy=2, system=314)

    warn_msgs = [r.getMessage() for r in caplog.records if "open_galaxy_failed" in r.getMessage()]
    assert len(warn_msgs) == 1
    msg = warn_msgs[0]
    for sec in _ALL_SECRETS:
        assert sec not in msg, f"Leaked raw sid {sec!r} in open_galaxy_failed: {msg}"
    assert "sid=REDACTED" in msg
    assert "action=internalHome" in msg

    # Verify F_Hauptframe href was captured BEFORE switching to F_Navi for window.p_galaxy!
    nav_idx = drv.events.index("exec:nav@F_Hauptframe")
    diag_href_idx = drv.events.index("exec:href@F_Hauptframe", nav_idx + 1)
    navi_switch_idx = drv.events.index("switch:F_Navi", nav_idx + 1)
    p_gal_idx = drv.events.index("exec:p_galaxy@F_Navi")
    assert nav_idx < diag_href_idx < navi_switch_idx < p_gal_idx

    # Also verify exception inside p_galaxy JS read is redacted cleanly
    caplog.clear()
    drv2 = _RealLikeCdpDriver(
        fail_nav_exc=nav_err,
        fail_p_galaxy_exc=WebDriverException(f"p_galaxy failed on sid={_SECRET_NAVI}"),
    )
    cli2 = _make_client(drv2)
    with caplog.at_level(logging.WARNING, logger="backend.session.client.galaxy"):
        with pytest.raises(WebDriverException):
            cli2.open_galaxy_with_coords(galaxy=2, system=314)
    msg2 = [r.getMessage() for r in caplog.records if "open_galaxy_failed" in r.getMessage()][0]
    for sec in _ALL_SECRETS:
        assert sec not in msg2
    assert "<err:" in msg2 and "sid=REDACTED" in msg2


def test_capture_dom_diag_and_guard_warnings_redact_all_sid_fields(caplog: pytest.LogCaptureFixture) -> None:
    """`capture_dom_diag`, `antibot_challenge`, `rate_limit_guard_triggered`, and missing-shell errors redact `sid=`."""
    throttle_html = (
        f"<html><body><p>You made more than 60 page views at "
        f"https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalHome&sid={_SECRET_HTML}</p></body></html>"
    )
    drv = _RealLikeCdpDriver()
    cli = _make_client(drv)
    diag = capture_dom_diag(cli._state, throttle_html)
    diag_text = str(diag)
    for sec in _ALL_SECRETS:
        assert sec not in diag_text, f"Leaked raw sid {sec!r} in capture_dom_diag: {diag_text}"
    assert "sid=REDACTED" in str(diag["top_url"])
    assert "sid=REDACTED" in str(diag["frame_href"])
    assert "sid=REDACTED" in str(diag["matched_made_more_than"])
    assert "sid=REDACTED" in str(diag["matched_page_views"])
    assert "sid=REDACTED" in str(diag["visible_text_preview"])

    # top_url_err redaction when driver.current_url raises an exception carrying sid=
    drv_err = _RealLikeCdpDriver(fail_top_url_exc=WebDriverException(f"bad tab url ?sid={_SECRET_ERR}"))
    cli_err = _make_client(drv_err)
    diag_err = capture_dom_diag(cli_err._state)
    assert _SECRET_ERR not in str(diag_err["top_url_err"])
    assert "sid=REDACTED" in str(diag_err["top_url_err"])

    # Guards warning logs (antibot_challenge + rate_limit_guard_triggered) never leak sid=
    antibot_html = (
        f"<html><head><title>Just a moment...</title></head>"
        f"<body><div class='cf-turnstile'>sid={_SECRET_HTML}</div></body></html>"
    )
    with caplog.at_level(logging.WARNING, logger="backend.session.client.guards"):
        with pytest.raises(AntiBotChallengeError):
            cli._guards.check_page_guards(antibot_html)
        with pytest.raises(RateLimitError):
            cli._guards.check_page_guards(throttle_html)

    guard_logs = "\n".join(r.getMessage() for r in caplog.records)
    assert "antibot_challenge" in guard_logs
    assert "rate_limit_guard_triggered" in guard_logs
    for sec in _ALL_SECRETS:
        assert sec not in guard_logs, f"Leaked raw sid {sec!r} in guard warning logs!"

    # Missing-shell SpaceInvasionAuthError redacts current_url sid=
    drv_missing = _RealLikeCdpDriver()
    drv_missing.frames = {}
    cli_missing = _make_client(drv_missing)
    with pytest.raises(SpaceInvasionAuthError) as exc_info:
        cli_missing.ensure_in_game(force=True)
    assert _SECRET_TOP not in str(exc_info.value)
    assert "sid=REDACTED" in str(exc_info.value)
