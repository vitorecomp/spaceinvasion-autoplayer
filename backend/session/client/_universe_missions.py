"""Read-only browser tab click and `#uni-quests` load waiter for `internalUniverse` Missions."""

from __future__ import annotations

from collections.abc import Callable
from urllib.parse import urlparse

from selenium.webdriver.common.by import By

from backend.parsing.missions import parse_missions_panel_state
from backend.session.client._protocols import (
    SELENIUM_NAV_ERRORS,
    WebDriverLike,
    WebElementLike,
    client_monotonic,
    client_sleep,
    safe_positive_timeout,
)
from backend.session.client._state import ClientSessionState
from backend.session.client.guards import PageGuardChecker

MISSIONS_WAIT_TIMEOUT_SECONDS: float = 15.0
MISSIONS_POLL_INTERVAL_SECONDS: float = 0.2
_MISSIONS_TAB_SELECTORS: tuple[str, ...] = (
    '#spaceinvasion-menu button.menu__item[data-targetid="uni-tab-missions"]',
    '#spaceinvasion-menu button[data-targetid="uni-tab-missions"]',
    'button[data-targetid="uni-tab-missions"]',
)


class MissionsTabNotFoundError(LookupError):
    """Raised when the visible `Missions` tab button cannot be found on `internalUniverse`."""


class MissionsPanelTimeoutError(RuntimeError):
    """Raised when `#uni-quests` stays on its loading message beyond the 15s wait budget."""


def _is_visible_element(el: WebElementLike) -> bool:
    try:
        return bool(el.is_displayed())
    except SELENIUM_NAV_ERRORS:
        return False


def _find_visible_missions_tab_button(driver: WebDriverLike) -> WebElementLike:
    for selector in _MISSIONS_TAB_SELECTORS:
        try:
            candidates = list(driver.find_elements(By.CSS_SELECTOR, selector) or ())
        except SELENIUM_NAV_ERRORS:
            candidates = []
        for cand in candidates:
            if _is_visible_element(cand):
                return cand
    try:
        menu_buttons = list(driver.find_elements(By.CSS_SELECTOR, "#spaceinvasion-menu button") or ())
    except SELENIUM_NAV_ERRORS:
        menu_buttons = []
    for cand in menu_buttons:
        try:
            label = " ".join(str(cand.text or "").split()).lower()
        except SELENIUM_NAV_ERRORS:
            label = ""
        if label == "missions" and _is_visible_element(cand):
            return cand
    raise MissionsTabNotFoundError("Visible 'Missions' tab button was not found on internalUniverse.")


def _check_frame_stays_on_universe(driver: WebDriverLike, guards: PageGuardChecker, html: str) -> None:
    guards.check_page_guards(html)
    guards.check_portal_redirect(
        html,
        context_msg="Browser redirected to BitMeUp portal/login while waiting for internalUniverse missions.",
    )
    try:
        href = str(driver.execute_script("return String(location.href || '');") or "")
    except SELENIUM_NAV_ERRORS:
        href = ""
    if href:
        parsed = urlparse(href)
        host = (parsed.hostname or "").lower()
        if "mebulalegends" in host or (host and "bitmeup.com" in host and "spaceinvasion" not in host):
            raise MissionsPanelTimeoutError(
                f"Unexpected navigation away from game frame while inspecting missions: {host}"
            )


def open_universe_missions_tab_impl(
    state: ClientSessionState,
    guards: PageGuardChecker,
    *,
    switch_frame_fn: Callable[[str], None],
    timeout_seconds: float = MISSIONS_WAIT_TIMEOUT_SECONDS,
    poll_interval_seconds: float = MISSIONS_POLL_INTERVAL_SECONDS,
) -> str:
    """Click the visible `Missions` tab in `F_Hauptframe` once and wait up to 15s for `#uni-quests`."""
    driver = state.driver
    eff_timeout = safe_positive_timeout(timeout_seconds, MISSIONS_WAIT_TIMEOUT_SECONDS, min_val=0.05, max_val=60.0)
    eff_poll = safe_positive_timeout(poll_interval_seconds, MISSIONS_POLL_INTERVAL_SECONDS, min_val=0.01, max_val=1.0)

    switch_frame_fn("F_Hauptframe")
    tab_btn = _find_visible_missions_tab_button(driver)
    try:
        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", tab_btn)
    except SELENIUM_NAV_ERRORS:
        pass
    # Single ordinary click on the tab button only; zero JS-click fallbacks, zero retries, zero external links.
    tab_btn.click()

    deadline = client_monotonic() + eff_timeout
    while True:
        switch_frame_fn("F_Hauptframe")
        html = str(driver.page_source or "")
        _check_frame_stays_on_universe(driver, guards, html)
        panel_state = parse_missions_panel_state(html)
        if panel_state.has_quests_container and not panel_state.is_loading:
            return html
        now_mono = client_monotonic()
        if now_mono >= deadline:
            raise MissionsPanelTimeoutError(
                f"Timed out after {eff_timeout:.1f}s waiting for #uni-quests missions panel to finish loading."
            )
        client_sleep(min(eff_poll, max(0.01, deadline - now_mono)))


__all__ = [
    "MISSIONS_POLL_INTERVAL_SECONDS",
    "MISSIONS_WAIT_TIMEOUT_SECONDS",
    "MissionsPanelTimeoutError",
    "MissionsTabNotFoundError",
    "open_universe_missions_tab_impl",
]
