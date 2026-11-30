"""Read-only helper for opening the ``internalEconomy`` Bonus Inventory tab (``#setting-multi``)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from selenium.webdriver.common.by import By

from backend.core.bounded_poll import run_bounded_poll
from backend.core.page_timing import (
    begin_page_load,
    nav_wait_scope,
    page_nav_trigger_scope,
    pause_nav_wait_for_dom_read,
)
from backend.parsing.inventory import BonusInventoryPanelState, parse_bonus_inventory_panel
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client._page_timing_hooks import make_poll_sleep_tracker
from backend.session.client._protocols import (
    SELENIUM_NAV_ERRORS,
    WebDriverLike,
    WebElementLike,
    client_monotonic,
    client_sleep,
    safe_positive_timeout,
)
from backend.session.client._shop_claim_modal import is_shop_el_visible
from backend.session.client._state import ClientSessionState
from backend.session.client.guards import PageGuardChecker
from backend.session.limiter import RateLimitError

INVENTORY_WAIT_TIMEOUT_SECONDS: float = 10.0
_INVENTORY_TAB_SELECTORS: tuple[str, ...] = (
    '#spaceinvasion-menu button.menu__item[data-targetid="setting-multi"]',
    '#spaceinvasion-menu button[data-targetid="setting-multi"]',
    'button.menu__item[data-targetid="setting-multi"]',
    'button[data-targetid="setting-multi"]',
)


class InventoryInspectError(RuntimeError):
    """Explicit guardrail refusal or browser failure during ``inventory_inspect``."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "inventory_inspect_error",
        status_code: int = 502,
        clicked: bool = False,
        after_html: str = "",
        preferred_planet_id: int | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.status_code = status_code
        self.clicked = clicked
        self.after_html = after_html
        self.preferred_planet_id = preferred_planet_id


class InventoryTabNotFoundError(InventoryInspectError):
    """Raised when the ``internalEconomy`` Bonus Inventory tab button is absent or not interactable."""

    def __init__(self, message: str) -> None:
        super().__init__(message, error_code="inventory_tab_not_found", status_code=502, clicked=False)


class InventoryPanelTimeoutError(InventoryInspectError):
    """Raised when ``#setting-multi`` fails to open and finish loading before timeout."""

    def __init__(self, message: str, *, after_html: str = "") -> None:
        super().__init__(
            message,
            error_code="inventory_load_timeout",
            status_code=504,
            clicked=True,
            after_html=after_html,
        )


@dataclass(frozen=True)
class InventoryTabOpenResult:
    """Captured HTML and initial parsed ``#setting-multi`` state after opening Bonus Inventory."""

    html: str
    parsed: BonusInventoryPanelState
    tab_clicked: bool


def _is_economy_url(url: str) -> bool:
    low = str(url or "").lower()
    if not low or low.startswith(("about:", "data:")):
        return True
    if "bitmeup-login" in low or "sip-tab-universe" in low:
        return False
    if "internaleconomy" in low:
        return True
    return "action=" not in low


def _find_visible_inventory_tab_button(driver: WebDriverLike) -> WebElementLike | None:
    for selector in _INVENTORY_TAB_SELECTORS:
        try:
            candidates = driver.find_elements(By.CSS_SELECTOR, selector)
        except SELENIUM_NAV_ERRORS:
            candidates = []
        for cand in candidates:
            if is_shop_el_visible(cand):
                return cand
    try:
        menu_btns = driver.find_elements(By.CSS_SELECTOR, "#spaceinvasion-menu button, button.menu__item")
    except SELENIUM_NAV_ERRORS:
        menu_btns = []
    for btn in menu_btns:
        label = " ".join(str(btn.text or "").split()).lower()
        if label == "bonus inventory" and is_shop_el_visible(btn):
            return btn
    return None


def _is_panel_ready(parsed: BonusInventoryPanelState) -> bool:
    return bool(parsed.has_panel and not parsed.is_loading and (parsed.tab_active or not parsed.is_collapsed))


def _check_frame_stays_on_economy(
    driver: WebDriverLike,
    guards: PageGuardChecker,
    html: str,
) -> None:
    cur_url = str(driver.current_url or "")
    guards.check_page_guards(html)
    guards.check_portal_redirect(html, context_msg="Portal redirect while opening Bonus Inventory tab.")
    if not _is_economy_url(cur_url):
        raise InventoryInspectError(
            f"Left internalEconomy while opening Bonus Inventory tab (url={cur_url!r}).",
            error_code="inventory_left_economy_page",
            status_code=502,
            clicked=True,
            after_html=html,
        )


def open_economy_bonus_inventory_tab_impl(
    state: ClientSessionState,
    guards: PageGuardChecker,
    *,
    switch_frame_fn: Callable[[str], None],
    timeout_seconds: float = INVENTORY_WAIT_TIMEOUT_SECONDS,
) -> str:
    """Click ``Bonus Inventory`` tab on ``internalEconomy`` once and wait for ``#setting-multi``.

    Strictly read-only: NEVER clicks any activate, convert, use, buy, or upgrade control
    inside ``#setting-multi``.
    """
    eff_timeout = safe_positive_timeout(timeout_seconds, INVENTORY_WAIT_TIMEOUT_SECONDS, min_val=0.05, max_val=60.0)
    driver = state.driver
    switch_frame_fn("F_Hauptframe")
    before_html = str(driver.page_source or "")
    guards.check_page_guards(before_html)
    guards.check_portal_redirect(
        before_html, context_msg="Portal redirect on internalEconomy before clicking Bonus Inventory."
    )
    before_parsed = parse_bonus_inventory_panel(before_html)
    if _is_panel_ready(before_parsed):
        return before_html

    tab_btn = _find_visible_inventory_tab_button(driver)
    if tab_btn is None:
        raise InventoryTabNotFoundError(
            "Visible 'Bonus Inventory' tab button ([data-targetid=\"setting-multi\"]) was not found on internalEconomy."
        )

    begin_page_load("inventory_tab")
    try:
        with page_nav_trigger_scope("inventory_tab", clock_fn=client_monotonic):
            tab_btn.click()
    except SELENIUM_NAV_ERRORS as exc:
        raise InventoryTabNotFoundError(
            f"Failed clicking 'Bonus Inventory' tab button: {type(exc).__name__}: {exc}"
        ) from exc

    last_html = [""]
    tracked_sleep, slept_box = make_poll_sleep_tracker(client_sleep)
    with nav_wait_scope("inventory_tab", clock_fn=client_monotonic) as nav_st:

        def _step() -> tuple[bool, str]:
            try:
                switch_frame_fn("F_Hauptframe")
                with pause_nav_wait_for_dom_read():
                    cur_html = str(driver.page_source or "")
            except SELENIUM_NAV_ERRORS as exc:
                raise InventoryInspectError(
                    f"Browser error reading #setting-multi after clicking Bonus Inventory tab: {type(exc).__name__}: {exc}",
                    error_code="inventory_read_failed",
                    status_code=502,
                    clicked=True,
                    after_html=last_html[0],
                ) from exc
            if cur_html:
                last_html[0] = cur_html
            try:
                with pause_nav_wait_for_dom_read():
                    _check_frame_stays_on_economy(driver, guards, cur_html)
            except (AntiBotChallengeError, SpaceInvasionAuthError, RateLimitError, InventoryInspectError):
                raise
            except SELENIUM_NAV_ERRORS as exc:
                raise InventoryInspectError(
                    f"Guard check failed after clicking Bonus Inventory tab: {type(exc).__name__}: {exc}",
                    error_code="inventory_guard_failed",
                    status_code=502,
                    clicked=True,
                    after_html=cur_html or last_html[0],
                ) from exc
            parsed = parse_bonus_inventory_panel(cur_html)
            ready_now = _is_panel_ready(parsed)
            if ready_now:
                nav_st.poll_sleep_s = slept_box[0]
                nav_st.succeeded = True
            return (ready_now, cur_html or last_html[0])

        got_html, timed_out = run_bounded_poll(
            _step,
            timeout_s=eff_timeout,
            poll_s=0.05,
            wait_label="inventory.open_tab",
            clock_fn=client_monotonic,
            sleep_fn=tracked_sleep,
            emit_timeout_event=True,
        )
    if not timed_out:
        return str(got_html or last_html[0])
    raise InventoryPanelTimeoutError(
        f"Timed out after {eff_timeout:.1f}s waiting for #setting-multi Bonus Inventory to open.",
        after_html=str(got_html or last_html[0]),
    )


__all__ = [
    "INVENTORY_WAIT_TIMEOUT_SECONDS",
    "InventoryInspectError",
    "InventoryPanelTimeoutError",
    "InventoryTabNotFoundError",
    "InventoryTabOpenResult",
    "open_economy_bonus_inventory_tab_impl",
]
