"""Bounded settle and single-reload retry helper for partial/truncated `F_planets` JSON payloads."""

from __future__ import annotations

from collections.abc import Callable
import json
import logging
from typing import NoReturn

from selenium.common.exceptions import NoSuchElementException, StaleElementReferenceException, WebDriverException
from selenium.webdriver.common.by import By

from backend.core.page_timing import dom_ipc_scope
from backend.core.redaction import redact_text
from backend.parsing.models import GameState
from backend.parsing.overview import parse_planets_overview_json
from backend.session.auth import SpaceInvasionAuthError
from backend.session.client._frames_p0_fast import extract_json_container_from_html, mark_tracked_frame
from backend.session.client._protocols import (
    SELENIUM_NAV_ERRORS,
    client_monotonic,
    client_sleep,
    is_real_selenium_driver,
)
from backend.session.client._state import ClientSessionState
from backend.session.client.frames import FrameNavigator
from backend.session.client.guards import PageGuardChecker

_LOGGER = logging.getLogger(__name__)
_PLANETS_JSON_SETTLE_SECONDS: float = 0.2
_PLANETS_READY_MAX_WAIT_SECONDS: float = 0.8
_PLANETS_READY_POLL_SECONDS: float = 0.05
_PORTAL_REDIRECT_MSG = "Browser redirected to BitMeUp portal/login while reading planets overview."

_READ_JSON_CONTAINER_JS: str = (
    "var e = document.getElementById('json-container'); return e ? String(e.textContent || '') : null;"
)

type ContainerReadError = NoSuchElementException | StaleElementReferenceException
type ContainerReadResult = tuple[str, ContainerReadError | None, str]


def _safe_page_source(state: ClientSessionState) -> str:
    try:
        return str(state.driver.page_source or "")
    except SELENIUM_NAV_ERRORS:
        return ""


def read_json_container_locked(state: ClientSessionState) -> ContainerReadResult:
    """Read `#json-container` atomically via JS on real Selenium drivers, else via WebElement with stale guard."""
    if is_real_selenium_driver(state.driver):
        try:
            raw = state.driver.execute_script(_READ_JSON_CONTAINER_JS)
        except (NoSuchElementException, StaleElementReferenceException) as exc:
            return "", exc, _safe_page_source(state)
        except WebDriverException as exc:
            low = str(exc or "").lower()
            if "execution context" in low or "cannot find context" in low:
                return "", StaleElementReferenceException(str(exc)), _safe_page_source(state)
            raise
        if isinstance(raw, str) and raw:
            state.dom_healthy_epoch += 1
            return raw, None, ""
        if raw is None:
            return "", NoSuchElementException("missing #json-container in F_planets"), _safe_page_source(state)
    try:
        jc = state.driver.find_element(By.ID, "json-container")
        json_text = str(jc.get_attribute("textContent") or "")
        state.dom_healthy_epoch += 1
        return json_text, None, ""
    except (NoSuchElementException, StaleElementReferenceException) as exc:
        return "", exc, _safe_page_source(state)


def _settle_planets_frame_for_retry(state: ClientSessionState, frames: FrameNavigator) -> None:
    """Sleep briefly (~0.2s) and, on real Selenium drivers, wait boundedly for `readyState == 'complete'`."""
    client_sleep(_PLANETS_JSON_SETTLE_SECONDS)
    if not is_real_selenium_driver(state.driver):
        return
    deadline = client_monotonic() + _PLANETS_READY_MAX_WAIT_SECONDS
    while True:
        ready = ""
        try:
            with state.driver_lock, dom_ipc_scope():
                mark_tracked_frame(state, None)
                frames.switch_frame("F_planets")
                ready = str(state.driver.execute_script("return document.readyState || '';") or "")
        except SELENIUM_NAV_ERRORS:
            mark_tracked_frame(state, None)
            ready = ""
        if ready == "complete" or client_monotonic() >= deadline:
            return
        client_sleep(_PLANETS_READY_POLL_SECONDS)


def _check_current_planets_page_guards(
    state: ClientSessionState,
    frames: FrameNavigator,
    *,
    check_guards_fn: Callable[[str], None],
    check_portal_fn: Callable[..., None],
) -> None:
    html = ""
    try:
        with state.driver_lock, dom_ipc_scope():
            mark_tracked_frame(state, None)
            frames.switch_frame("F_planets")
            html = str(state.driver.page_source or "")
    except SELENIUM_NAV_ERRORS:
        mark_tracked_frame(state, None)
        html = ""
    if html:
        check_guards_fn(html)
        check_portal_fn(html, context_msg=_PORTAL_REDIRECT_MSG)


def _raise_redacted_parse_error(exc: ValueError) -> NoReturn:
    if isinstance(exc, json.JSONDecodeError):
        raise json.JSONDecodeError(redact_text(exc.msg), redact_text(exc.doc), exc.pos) from None
    raise ValueError(redact_text(str(exc))) from None


def raise_missing_planets_container(
    guards: PageGuardChecker, missing_exc: ContainerReadError, missing_html: str
) -> NoReturn:
    """Run anti-bot and portal-redirect checks before raising session expiry on missing `#json-container`."""
    guards.check_page_guards(missing_html)
    guards.check_portal_redirect(missing_html, context_msg=_PORTAL_REDIRECT_MSG)
    raise SpaceInvasionAuthError(
        "SpaceInvasion session expired (missing #json-container in F_planets)."
    ) from missing_exc


def recover_missing_planets_container(
    state: ClientSessionState,
    frames: FrameNavigator,
    guards: PageGuardChecker,
    *,
    missing_exc: ContainerReadError,
    missing_html: str,
    reread_container_fn: Callable[[], ContainerReadResult],
    reload_frame_fn: Callable[[], str | None],
) -> tuple[str, bool]:
    """Recover transient mid-reload missing/stale `#json-container` on `refresh=False` without swallowing guards."""
    _ = missing_exc
    guards.check_page_guards(missing_html)
    guards.check_portal_redirect(missing_html, context_msg=_PORTAL_REDIRECT_MSG)

    _settle_planets_frame_for_retry(state, frames)
    jtxt1, m_exc1, m_html1 = reread_container_fn()
    if m_exc1 is None:
        _LOGGER.info("Recovered missing/stale #json-container in F_planets after brief settle re-read.")
        return jtxt1, False

    guards.check_page_guards(m_html1)
    guards.check_portal_redirect(m_html1, context_msg=_PORTAL_REDIRECT_MSG)

    mark_tracked_frame(state, None)
    jtxt2, m_exc2, m_html2 = load_reloaded_planets_json(
        state, reload_frame_fn=reload_frame_fn, reread_container_fn=reread_container_fn
    )
    if m_exc2 is None:
        _LOGGER.warning("Recovered missing/stale #json-container in F_planets after fallback F_planets reload.")
        return jtxt2, True

    raise_missing_planets_container(guards, m_exc2, m_html2 or missing_html)


def load_reloaded_planets_json(
    state: ClientSessionState,
    *,
    reload_frame_fn: Callable[[], str | None],
    reread_container_fn: Callable[[], ContainerReadResult],
) -> ContainerReadResult:
    """Reload `F_planets` and extract `#json-container` HTML or fall back to direct DOM read."""
    reloaded_html = reload_frame_fn()
    extracted = extract_json_container_from_html(reloaded_html)
    if extracted:
        with state.driver_lock:
            state.dom_healthy_epoch += 1
        return extracted, None, ""
    return reread_container_fn()


def parse_planets_overview_with_retry(
    state: ClientSessionState,
    frames: FrameNavigator,
    guards: PageGuardChecker,
    *,
    json_text: str,
    already_reloaded: bool,
    reread_container_fn: Callable[[], ContainerReadResult],
    reload_frame_fn: Callable[[], str | None],
) -> GameState:
    """Parse `F_planets` JSON with a bounded settle re-read and one fallback frame reload on truncation."""
    try:
        return parse_planets_overview_json(json_text)
    except (json.JSONDecodeError, ValueError) as first_exc:
        last_exc: ValueError = first_exc

    # Attempt 1: brief settle (+ readyState=='complete' on real Chrome), re-switch F_planets, re-read container.
    _settle_planets_frame_for_retry(state, frames)
    jtxt1, m_exc1, m_html1 = reread_container_fn()
    if m_exc1 is not None:
        guards.check_page_guards(m_html1)
        guards.check_portal_redirect(m_html1, context_msg=_PORTAL_REDIRECT_MSG)
        if already_reloaded:
            raise_missing_planets_container(guards, m_exc1, m_html1)
    else:
        try:
            parsed = parse_planets_overview_json(jtxt1)
            _LOGGER.info("Recovered truncated F_planets overview JSON after brief settle re-read.")
            return parsed
        except (json.JSONDecodeError, ValueError) as exc1:
            last_exc = exc1

    # Attempt 2: reload F_planets once if this call has not already reloaded it.
    if not already_reloaded:
        mark_tracked_frame(state, None)
        jtxt2, m_exc2, m_html2 = load_reloaded_planets_json(
            state, reload_frame_fn=reload_frame_fn, reread_container_fn=reread_container_fn
        )
        if m_exc2 is not None:
            raise_missing_planets_container(guards, m_exc2, m_html2)
        try:
            parsed2 = parse_planets_overview_json(jtxt2)
            _LOGGER.warning("Recovered truncated F_planets overview JSON after fallback F_planets reload.")
            return parsed2
        except (json.JSONDecodeError, ValueError) as exc2:
            last_exc = exc2

    _check_current_planets_page_guards(
        state, frames, check_guards_fn=guards.check_page_guards, check_portal_fn=guards.check_portal_redirect
    )
    _LOGGER.warning(
        "Failed to parse F_planets overview JSON after retry (already_reloaded=%s): %s",
        already_reloaded,
        redact_text(str(last_exc)),
    )
    _raise_redacted_parse_error(last_exc)


__all__ = [
    "ContainerReadError",
    "ContainerReadResult",
    "load_reloaded_planets_json",
    "parse_planets_overview_with_retry",
    "raise_missing_planets_container",
    "read_json_container_locked",
    "recover_missing_planets_container",
]
