"""Bounded CAPTCHA/2FA-safe page refresh recovery for stuck BitMeUp login and portal loading screens."""

from __future__ import annotations

from collections.abc import Callable
import contextlib
import logging
import time
from typing import Any, NamedTuple, Optional

from backend.core import bounded_poll as _bp
from backend.core.redaction import redact_text
from backend.session import _browser_tabs as _bt
from backend.session import _browser_universe as _bu
from backend.session import auth as _a
from backend.session._browser_driver import (
    BROWSER_DOM_ERRORS,
    By,
    Keys,
    NoSuchElementException,
    StaleElementReferenceException,
    _finite_bounded_timeout,
)
from backend.session._browser_universe import BrowserConfigLike

_LOGGER = logging.getLogger(__name__)
_MAX_W = _bp.WAIT_FRAME_MAX_TIMEOUT_SECONDS
MAX_STUCK_LOGIN_REFRESHES: int = 2
_TFA_MSG = "Account requires a 2FA code. Pass --2fa <code> or set SPACEINVASION_2FA_CODE."
_NON_REFRESH = (_a.AntiBotChallengeError, _a.TwoFactorRequiredError, _a.LoginRejectedError, _a.ConfigurationError)
_DONE = ("in_game", "login_form")
type _GateFn = Optional[Callable[[str], None]]


class _SliceCfg(NamedTuple):
    headless: bool
    timeout: float
    typing_delay_range: tuple[float, float]


def _slice(cfg: BrowserConfigLike, default: float, n: int, cap: float) -> _SliceCfg:
    tot = _finite_bounded_timeout(cfg.timeout, default=default, min_val=0.05, max_val=cap)
    return _SliceCfg(cfg.headless, max(0.05, min(cap, tot / max(1, n))), cfg.typing_delay_range)


def is_clean_login_form_visible(driver: Any) -> bool:
    """Return True when both BitMeUp login email and password fields are rendered and visible."""
    vis = _bt._element_if_visible
    return bool(vis(driver, By.ID, "bitmeup.login.email") and vis(driver, By.ID, "bitmeup.login.password"))


def read_visible_login_error(driver: Any) -> str:
    """Return normalized visible `#form.error.login` text, or `""` if absent/detached."""
    err = _bt.element_if_visible(driver, By.ID, "form.error.login")
    if err is None:
        return ""
    try:
        return " ".join(str(err.text or "").split())
    except BROWSER_DOM_ERRORS:
        return ""


def assert_no_login_blocker(driver: Any, cfg: BrowserConfigLike, gate: _GateFn) -> None:
    """Raise immediately on CAPTCHA/Turnstile, 2FA prompt, or login rejection so refreshes never bypass gates."""
    _bu._handle_antibot_or_raise(driver, cfg, gate)
    if _bt.element_if_visible(driver, By.ID, "2fa-bitmeup-code") is not None:
        raise _a.TwoFactorRequiredError(_TFA_MSG)
    if txt := read_visible_login_error(driver):
        raise _a.LoginRejectedError(txt)


def _is_authed_or_in_game(driver: Any) -> bool:
    return bool(_bt.is_in_game_tab(driver) or _bt._is_portal_authenticated(driver))


def _submit_login_step(driver: Any, creds: _a.Credentials, cfg: BrowserConfigLike, gate: _GateFn) -> bool:
    """Fill credentials and submit once; returns True if submitted/navigated, False to retry on clean form."""
    email_el = driver.find_element(By.ID, "bitmeup.login.email")
    pass_el = driver.find_element(By.ID, "bitmeup.login.password")
    _bt._type_naturally(email_el, creds.email, cfg.typing_delay_range)
    _bt._type_naturally(pass_el, creds.password, cfg.typing_delay_range)
    stay_el = _bt.element_if_visible(driver, By.ID, "slideLoggedIn")
    if stay_el is not None:
        try:
            if stay_el.is_selected() != creds.stay_logged_in:
                stay_el.click()
        except StaleElementReferenceException:
            if _is_authed_or_in_game(driver):
                return True
            assert_no_login_blocker(driver, cfg, gate)
            stay_el = _bt.element_if_visible(driver, By.ID, "slideLoggedIn")
            if stay_el is not None and stay_el.is_selected() != creds.stay_logged_in:
                stay_el.click()
    submit_btn = _bt.element_if_visible(driver, By.CSS_SELECTOR, ".loginbutton")
    try:
        if submit_btn is not None:
            submit_btn.click()
        else:
            pass_el.send_keys(Keys.RETURN)
    except StaleElementReferenceException:
        assert_no_login_blocker(driver, cfg, gate)
        return _is_authed_or_in_game(driver) or not is_clean_login_form_visible(driver)
    return True


def fill_and_submit_login_form(
    driver: Any,
    creds: _a.Credentials,
    cfg: BrowserConfigLike,
    wait_for_manual_gate: _GateFn = None,
) -> None:
    """Fill and submit the BitMeUp login form, surviving at most one transient stale-DOM re-render."""
    for attempt in range(2):
        try:
            if _submit_login_step(driver, creds, cfg, wait_for_manual_gate):
                return
        except (StaleElementReferenceException, NoSuchElementException):
            if _is_authed_or_in_game(driver):
                return
            assert_no_login_blocker(driver, cfg, wait_for_manual_gate)
            if attempt >= 1 or not is_clean_login_form_visible(driver):
                raise
        else:
            if attempt >= 1:
                raise _a.SpaceInvasionAuthError("BitMeUp login submit element stayed stale after retry.")


def _terminal(drv: Any, cfg: BrowserConfigLike, gate: _GateFn) -> Optional[bool]:
    assert_no_login_blocker(drv, cfg, gate)
    if _bt.is_in_game_tab(drv):
        return True
    return False if is_clean_login_form_visible(drv) else None


def reload_stuck_login_page(
    driver: Any, *, fallback_url: str = "", stage: str, attempt: int, max_attempts: int
) -> None:
    """Stop stalled loads and refresh the current login/portal page (falling back to `driver.get(fallback_url)`)."""
    _bt._reset_default_content(driver)
    cur = str(getattr(driver, "current_url", "") or "").strip()
    red = redact_text(cur or fallback_url or "<blank>")
    _LOGGER.warning("BitMeUp login stuck (%s, url=%s); refresh %d/%d.", stage, red, attempt, max_attempts)
    with contextlib.suppress(*BROWSER_DOM_ERRORS):
        driver.execute_script("try { window.stop(); } catch (_) {}")
    ref = getattr(driver, "refresh", None)
    if callable(ref) and cur and not cur.lower().startswith(("about:", "data:")):
        try:
            ref()
            return
        except BROWSER_DOM_ERRORS as exc:
            _LOGGER.warning("driver.refresh() failed at %s (%s); fallback get().", stage, redact_text(str(exc)))
    if fallback_url:
        driver.get(fallback_url)


def _poll(step: Callable[[], tuple[bool, str]], t_s: float, lbl: str, cap: float = _MAX_W, emit: bool = False) -> str:
    val, out = _bp.run_bounded_poll(
        step,
        timeout_s=t_s,
        poll_s=min(0.2, max(0.02, t_s / 3.0)),
        max_timeout_s=cap,
        wait_label=lbl,
        clock_fn=time.monotonic,
        sleep_fn=time.sleep,
        emit_timeout_event=emit,
    )
    return "" if out or not val else str(val)


def _poll_state(
    drv: Any, cfg: BrowserConfigLike, gate: _GateFn, t_s: float, lbl: str, game: bool = False, emit: bool = False
) -> str:
    def _step() -> tuple[bool, str]:
        term = _terminal(drv, cfg, gate)
        if game and term is True:
            return True, "in_game"
        if _bt._is_portal_authenticated(drv):
            return True, "portal"
        return (True, "login_form") if term is False else (False, "loading")

    return _poll(_step, t_s, lbl, emit=emit) or "loading"


def wait_for_landing_ready_with_refresh(
    driver: Any,
    cfg: BrowserConfigLike,
    wait_for_manual_gate: _GateFn,
    *,
    landing_url: str = "",
    max_refreshes: int = MAX_STUCK_LOGIN_REFRESHES,
) -> bool:
    """Wait for portal auth or login form, refreshing up to `max_refreshes` times when stuck loading."""
    eff, gate, url = max(0, int(max_refreshes)), wait_for_manual_gate, landing_url
    scfg = _slice(cfg, 25.0, eff + 1, _MAX_W)
    for i in range(eff + 1):
        st = _poll_state(driver, cfg, gate, scfg.timeout, "browser_portal.landing_ready", emit=True)
        if st in ("portal", "login_form"):
            return st == "portal"
        assert_no_login_blocker(driver, cfg, gate)
        if i < eff:
            reload_stuck_login_page(driver, fallback_url=url, stage="landing_ready", attempt=i + 1, max_attempts=eff)
    raise _a.SpaceInvasionAuthError("Timed out waiting for SpaceInvasion login form or portal to render in Chrome.")


def submit_login_and_wait_with_refresh(
    driver: Any,
    creds: _a.Credentials,
    cfg: BrowserConfigLike,
    two_factor_provider: Optional[Callable[[], str]],
    wait_for_manual_gate: _GateFn,
    *,
    landing_url: str,
    submit_fn: Callable[[Any, _a.Credentials, BrowserConfigLike], None],
    wait_outcome_fn: Callable[..., None],
    max_refreshes: int = MAX_STUCK_LOGIN_REFRESHES,
) -> None:
    """Submit login credentials and recover from post-submit loading stalls with bounded CAPTCHA/2FA-safe refreshes."""
    eff, resub, gate, url = max(0, int(max_refreshes)), False, wait_for_manual_gate, landing_url
    scfg = _slice(cfg, 25.0, eff + 1, _MAX_W)
    submit_fn(driver, creds, cfg)
    for i in range(eff + 1):
        try:
            wait_outcome_fn(driver, creds, scfg, two_factor_provider, gate)
            return
        except _NON_REFRESH:
            raise
        except _a.SpaceInvasionAuthError:
            assert_no_login_blocker(driver, cfg, gate)
            if i >= eff:
                raise
            reload_stuck_login_page(driver, fallback_url=url, stage="login_outcome", attempt=i + 1, max_attempts=eff)
            post = _poll_state(driver, cfg, gate, min(3.0, scfg.timeout), "browser_portal.login_refresh", game=True)
            if post in ("portal", "in_game"):
                return
            if post == "login_form":
                if resub:
                    raise _a.SpaceInvasionAuthError("BitMeUp login form reappeared after refresh.") from None
                resub = True
                submit_fn(driver, creds, cfg)


def extract_portal_universes_with_refresh(
    driver: Any,
    cfg: BrowserConfigLike,
    wait_for_manual_gate: _GateFn,
    *,
    landing_url: str = "",
    require_in_game: bool = False,
) -> tuple[_a.UniverseOption, ...]:
    """Extract portal universes, refreshing once if empty on a stuck non-gated portal page."""
    w_s = _finite_bounded_timeout(cfg.timeout, default=2.5, min_val=0.05, max_val=2.5)
    unis = _bu._extract_portal_universes(driver, wait_seconds=w_s)
    if unis or not require_in_game or _bt.is_in_game_tab(driver):
        return unis
    if _terminal(driver, cfg, wait_for_manual_gate) is not None:
        return ()
    reload_stuck_login_page(driver, fallback_url=landing_url, stage="extract_universes", attempt=1, max_attempts=1)
    pst = _poll_state(driver, cfg, wait_for_manual_gate, min(4.0, w_s), "browser_portal.extract_refresh", game=True)
    return () if pst in _DONE else _bu._extract_portal_universes(driver, wait_seconds=w_s)


def _try_direct(drv: Any, uni: _a.UniverseOption, scfg: _SliceCfg, gate: _GateFn, sibs: tuple[str, ...]) -> bool:
    h0 = list(getattr(drv, "window_handles", None) or [])
    drv.get(uni.url)
    if _bu.wait_for_universe_entry(drv, scfg, gate, previous_handles=h0):
        return True
    assert_no_login_blocker(drv, scfg, gate)
    return bool(
        _bt._is_portal_authenticated(drv)
        and _bu.click_portal_universe_dom(drv, uni, sibling_labels=sibs, poll_timeout_s=min(2.0, scfg.timeout))
        and _bu.wait_for_universe_entry(drv, scfg, gate, previous_handles=h0)
    )


def _poll_play(drv: Any, uni: _a.UniverseOption, scfg: _SliceCfg, gate: _GateFn, sibs: tuple[str, ...]) -> str:
    pt = min(2.5, scfg.timeout)

    def _step() -> tuple[bool, str]:
        if (term := _terminal(drv, scfg, gate)) is not None:
            return True, ("in_game" if term else "login_form")
        ok = _bt._is_portal_authenticated(drv) and _bu.click_portal_universe_dom(
            drv, uni, sibling_labels=sibs, poll_timeout_s=min(2.0, pt)
        )
        return (True, "clicked") if ok else (False, "")

    return _poll(_step, pt, "browser_portal.portal_play_ready", cap=5.0)


def enter_universe_with_refresh(
    driver: Any,
    matched: _a.UniverseOption,
    cfg: BrowserConfigLike,
    wait_for_manual_gate: _GateFn,
    *,
    landing_url: str = "",
    target_uni: str = "",
    sibling_labels: tuple[str, ...] = (),
    max_refreshes: int = MAX_STUCK_LOGIN_REFRESHES,
) -> tuple[bool, _a.UniverseOption]:
    """Enter target universe, refreshing stuck portal loading screens up to `max_refreshes` times."""
    eff, cur, sibs, tgt = max(0, int(max_refreshes)), matched, sibling_labels, target_uni or matched.label
    scfg, gate, url = _slice(cfg, 15.0, eff + 1, 15.0), wait_for_manual_gate, landing_url
    if _try_direct(driver, cur, scfg, gate, sibs):
        return True, cur
    for i in range(1, eff + 1):
        if (term := _terminal(driver, cfg, gate)) is not None:
            return term, cur
        reload_stuck_login_page(driver, fallback_url=url, stage="portal_universe_entry", attempt=i, max_attempts=eff)
        pst = _poll_state(driver, cfg, gate, min(4.0, scfg.timeout), "browser_portal.portal_refresh", game=True)
        if pst in _DONE:
            return pst == "in_game", cur
        fu = _bu._extract_portal_universes(driver, wait_seconds=min(2.5, scfg.timeout))
        if fu and (fresh := _bu._resolve_universe_choice(fu, tgt)) is not None:
            cur = fresh
            sibs = tuple(u.label for u in fu if u.label.strip().lower() != fresh.label.strip().lower()) or sibs
        h1 = list(getattr(driver, "window_handles", None) or [])
        if (cst := _poll_play(driver, cur, scfg, gate, sibs)) in _DONE:
            return cst == "in_game", cur
        if cst == "clicked" and _bu.wait_for_universe_entry(driver, scfg, gate, previous_handles=h1):
            return True, cur
        if (term := _terminal(driver, cfg, gate)) is not None:
            return term, cur
        if _try_direct(driver, cur, scfg, gate, sibs):
            return True, cur
    return False, cur


__all__ = (
    "MAX_STUCK_LOGIN_REFRESHES assert_no_login_blocker enter_universe_with_refresh "
    "extract_portal_universes_with_refresh fill_and_submit_login_form is_clean_login_form_visible "
    "read_visible_login_error reload_stuck_login_page submit_login_and_wait_with_refresh "
    "wait_for_landing_ready_with_refresh"
).split()
