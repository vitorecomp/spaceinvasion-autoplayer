"""Read-only browser tab click and `#uni-quests` load waiter for `internalUniverse` Missions."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import re
from urllib.parse import urlparse

from selenium.common.exceptions import UnexpectedAlertPresentException
from selenium.webdriver.common.by import By

from backend.parsing.missions import (
    extract_opened_mission_content,
    inspect_missions_card_target,
    parse_missions_panel_state,
    text_has_mission_price_or_currency,
)
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client._missions_overlay_cleanup import (
    dismiss_js_alert_if_present,
    is_displayed_safe,
    read_top_document_html,
    safe_capture_mission_htmls,
)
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
from backend.session.limiter import RateLimitError

MISSIONS_WAIT_TIMEOUT_SECONDS: float = 15.0
MISSIONS_CARD_CLICK_WAIT_SECONDS: float = 4.0
MISSIONS_POLL_INTERVAL_SECONDS: float = 0.2
_CARD_CLICK_ERRORS: tuple[type[BaseException], ...] = (LookupError, *SELENIUM_NAV_ERRORS)
_MISSIONS_TAB_SELECTORS: tuple[str, ...] = (
    '#spaceinvasion-menu button.menu__item[data-targetid="uni-tab-missions"]',
    '#spaceinvasion-menu button[data-targetid="uni-tab-missions"]',
    'button[data-targetid="uni-tab-missions"]',
)


class MissionsTabNotFoundError(LookupError):
    """Raised when the visible `Missions` tab button cannot be found on `internalUniverse`."""


class MissionsPanelTimeoutError(RuntimeError):
    """Raised when `#uni-quests` stays on its loading message beyond the 15s wait budget."""


class MissionsCardClickError(RuntimeError):
    """Explicit guardrail refusal or locator failure when opening one daily mission card."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "mission_card_click_failed",
        status_code: int = 409,
        clicked: bool = False,
        after_html: str = "",
        alert_text: str = "",
        after_top_html: str = "",
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.status_code = status_code
        self.clicked = clicked
        self.after_html = after_html
        self.alert_text = alert_text
        self.after_top_html = after_top_html


@dataclass(frozen=True)
class MissionCardClickResult:
    """Raw post-click `F_Hauptframe` + top `default_content()` HTML and dismissed JS alert text."""

    after_html: str
    alert_text: str
    before_top_html: str = ""
    after_top_html: str = ""


def _find_visible_missions_tab_button(driver: WebDriverLike) -> WebElementLike:
    for selector in _MISSIONS_TAB_SELECTORS:
        try:
            candidates = list(driver.find_elements(By.CSS_SELECTOR, selector) or ())
        except SELENIUM_NAV_ERRORS:
            candidates = []
        for cand in candidates:
            if is_displayed_safe(cand):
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
        if label == "missions" and is_displayed_safe(cand):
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


def _live_card_title(el: WebElementLike) -> str:
    try:
        title_els = list(el.find_elements(By.CSS_SELECTOR, ".bmu-q-strip-t") or ())
    except SELENIUM_NAV_ERRORS:
        title_els = []
    for node in title_els:
        txt = " ".join(str(node.text or "").split())
        if txt:
            return txt
    raw = " ".join(str(el.text or "").split())
    return re.sub(r"\s+\d+\s+bits\b.*$", "", raw, flags=re.IGNORECASE).strip()


def _locate_live_daily_card(driver: WebDriverLike, card_title: str) -> WebElementLike:
    try:
        weekly_els = list(
            driver.find_elements(
                By.CSS_SELECTOR, "#uni-quests .bmu-q-strip-w, #uni-quests [data-weekly], #uni-quests .bmu-q-bar"
            )
            or ()
        )
    except SELENIUM_NAV_ERRORS:
        weekly_els = []
    for w_el in weekly_els:
        if is_displayed_safe(w_el) and card_title.lower() in str(w_el.text or "").lower():
            raise MissionsCardClickError(
                "Refused: matching element sits inside the weekly mission bar.",
                error_code="weekly_bar_forbidden",
                status_code=400,
            )

    try:
        candidates = list(
            driver.find_elements(By.CSS_SELECTOR, "#uni-quests .bmu-q-strip-d .bmu-q-strip-c, #uni-quests .bmu-q-card")
            or ()
        )
    except SELENIUM_NAV_ERRORS:
        candidates = []

    matched: list[WebElementLike] = []
    for cand in candidates:
        if not is_displayed_safe(cand):
            continue
        cls_txt = str(cand.get_attribute("class") or "").lower()
        if "bmu-q-strip-w" in cls_txt or "bmu-q-bar" in cls_txt or cand.get_attribute("data-weekly") is not None:
            continue
        if _live_card_title(cand).lower() != card_title.lower():
            continue
        for attr_name in ("title", "href", "onclick"):
            if hit := text_has_mission_price_or_currency(str(cand.get_attribute(attr_name) or "")):
                raise MissionsCardClickError(
                    f"Refused: price/Urplasma marker {hit!r} detected on live card.",
                    error_code="mission_price_or_urplasma_detected",
                    status_code=409,
                )
        if hit := text_has_mission_price_or_currency(str(cand.text or "")):
            raise MissionsCardClickError(
                f"Refused: price/Urplasma marker {hit!r} detected on live card.",
                error_code="mission_price_or_urplasma_detected",
                status_code=409,
            )
        matched.append(cand)

    if len(matched) != 1:
        code = "mission_card_ambiguous" if len(matched) > 1 else "mission_card_not_found"
        raise MissionsCardClickError(
            f"Expected 1 visible daily card titled {card_title!r}, found {len(matched)}.",
            error_code=code,
            status_code=409 if len(matched) > 1 else 404,
        )
    return matched[0]


def _finish_card_alert(
    driver: WebDriverLike,
    guards: PageGuardChecker,
    switch_frame_fn: Callable[[str], None],
    *,
    alert_text: str,
    before_top_html: str,
) -> MissionCardClickResult:
    switch_frame_fn("F_Hauptframe")
    last_html = str(driver.page_source or "")
    last_top_html = read_top_document_html(driver)
    switch_frame_fn("F_Hauptframe")
    _check_frame_stays_on_universe(driver, guards, last_html)
    return MissionCardClickResult(
        after_html=last_html, alert_text=alert_text, before_top_html=before_top_html, after_top_html=last_top_html
    )


def _poll_until_card_opened(
    driver: WebDriverLike,
    guards: PageGuardChecker,
    switch_frame_fn: Callable[[str], None],
    *,
    card_title: str,
    before_html: str,
    before_top_html: str,
    eff_timeout: float,
    eff_poll: float,
    snap_state: dict[str, str],
) -> MissionCardClickResult:
    deadline = client_monotonic() + eff_timeout
    while True:
        if (maybe_alert := dismiss_js_alert_if_present(driver)) is not None:
            snap_state["alert"] = maybe_alert
            return _finish_card_alert(
                driver, guards, switch_frame_fn, alert_text=maybe_alert, before_top_html=before_top_html
            )
        switch_frame_fn("F_Hauptframe")
        last_html = str(driver.page_source or "")
        snap_state["html"] = last_html
        _check_frame_stays_on_universe(driver, guards, last_html)
        last_top_html = read_top_document_html(driver)
        snap_state["top_html"] = last_top_html
        if last_top_html:
            guards.check_page_guards(last_top_html)
        switch_frame_fn("F_Hauptframe")
        panel_state = parse_missions_panel_state(last_html)
        opened = extract_opened_mission_content(
            before_html, last_html, card_title=card_title, before_top_html=before_top_html, after_top_html=last_top_html
        )
        if (not panel_state.is_loading and (opened.opened_detected or opened.panel_changed)) or (
            client_monotonic() >= deadline
        ):
            return MissionCardClickResult(
                after_html=last_html, alert_text="", before_top_html=before_top_html, after_top_html=last_top_html
            )
        client_sleep(min(eff_poll, max(0.01, deadline - client_monotonic())))


def click_universe_mission_card_impl(
    state: ClientSessionState,
    guards: PageGuardChecker,
    *,
    switch_frame_fn: Callable[[str], None],
    card_title: str,
    before_html: str,
    timeout_seconds: float = MISSIONS_CARD_CLICK_WAIT_SECONDS,
    poll_interval_seconds: float = MISSIONS_POLL_INTERVAL_SECONDS,
) -> MissionCardClickResult:
    """Click one pre-verified daily mission card once and capture both `F_Hauptframe` and top overlay."""
    pre = inspect_missions_card_target(before_html, card_title)
    if pre.blocked_code is not None:
        st = (
            400
            if pre.blocked_code
            in ("weekly_bar_forbidden", "urplasma_mission_forbidden", "unsupported_mission_open_card")
            else 409
        )
        raise MissionsCardClickError(
            pre.blocked_reason or "Mission card refused.", error_code=pre.blocked_code, status_code=st
        )

    driver = state.driver
    eff_timeout = safe_positive_timeout(timeout_seconds, MISSIONS_CARD_CLICK_WAIT_SECONDS, min_val=0.05, max_val=20.0)
    eff_poll = safe_positive_timeout(poll_interval_seconds, MISSIONS_POLL_INTERVAL_SECONDS, min_val=0.01, max_val=1.0)
    before_top_html = read_top_document_html(driver)
    switch_frame_fn("F_Hauptframe")
    target_el = _locate_live_daily_card(driver, pre.requested_title)
    try:
        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", target_el)
    except SELENIUM_NAV_ERRORS:
        pass
    clicked = False
    snap_state = {"html": "", "top_html": "", "alert": ""}
    try:
        try:
            target_el.click()
            clicked = True
        except UnexpectedAlertPresentException:
            clicked = True
            snap_state["alert"] = dismiss_js_alert_if_present(driver) or ""
            return _finish_card_alert(
                driver, guards, switch_frame_fn, alert_text=snap_state["alert"], before_top_html=before_top_html
            )
        return _poll_until_card_opened(
            driver,
            guards,
            switch_frame_fn,
            card_title=pre.requested_title,
            before_html=before_html,
            before_top_html=before_top_html,
            eff_timeout=eff_timeout,
            eff_poll=eff_poll,
            snap_state=snap_state,
        )
    except (AntiBotChallengeError, SpaceInvasionAuthError, RateLimitError):
        raise
    except _CARD_CLICK_ERRORS as exc:
        if isinstance(exc, MissionsCardClickError) and (not clicked or exc.clicked):
            raise
        if clicked:
            snap_html, snap_top_html = safe_capture_mission_htmls(
                driver, switch_frame_fn, last_html=snap_state["html"], last_top_html=snap_state["top_html"]
            )
            err_code = exc.error_code if isinstance(exc, MissionsCardClickError) else "mission_post_click_error"
            status_code = exc.status_code if isinstance(exc, MissionsCardClickError) else 500
            msg = (
                str(exc)
                if isinstance(exc, MissionsCardClickError)
                else (f"Post-click error after clicking {pre.requested_title!r}: {type(exc).__name__}: {exc}")
            )
            raise MissionsCardClickError(
                msg,
                error_code=err_code,
                status_code=status_code,
                clicked=True,
                after_html=snap_html,
                alert_text=snap_state["alert"],
                after_top_html=snap_top_html,
            ) from exc
        raise


__all__ = [
    "MISSIONS_CARD_CLICK_WAIT_SECONDS",
    "MISSIONS_POLL_INTERVAL_SECONDS",
    "MISSIONS_WAIT_TIMEOUT_SECONDS",
    "MissionCardClickResult",
    "MissionsCardClickError",
    "MissionsPanelTimeoutError",
    "MissionsTabNotFoundError",
    "click_universe_mission_card_impl",
    "open_universe_missions_tab_impl",
]
