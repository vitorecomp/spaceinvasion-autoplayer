"""DOM anchor click and confirmation-dialog handling for `cancel_research`."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import re

from selenium.common.exceptions import (
    ElementNotInteractableException,
    NoAlertPresentException,
    NoSuchElementException,
    StaleElementReferenceException,
    UnexpectedAlertPresentException,
    WebDriverException,
)
from selenium.webdriver.common.by import By

from backend.core.redaction import redact_text
from backend.parsing.models import RunningResearchRow
from backend.parsing.pages import ABORT_HREF_PREFIX
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client._protocols import SELENIUM_NAV_ERRORS, WebElementLike
from backend.session.executor._dom import mark_frame_nav, safe_click
from backend.session.executor._planet_state import (
    extract_selected_planet_id,
    pace_client_action,
    record_observed_planet,
    sleep_action_delay,
)
from backend.session.executor._protocols import BrowserClientLike, ExecutorContext
from backend.session.executor.planet_select import PlanetSelector
from backend.session.limiter import RateLimitError

# Single selector constant for an in-page confirmation layer if handleAbortRequest opens one instead of confirm().
ABORT_CONFIRM_BUTTON_SELECTOR: str = (
    '[data-action="confirm"], '
    '[data-confirm="true"], '
    '[onclick*="confirmAbort"], '
    '[onclick*="executeAbort"], '
    '[id*="abort"] [id*="confirm"], '
    '[id*="abort"] [class*="confirm"], '
    '[id*="abort"] button.confirm, '
    '[id*="abort"] button[type="submit"], '
    '[id*="abort"] input[type="submit"], '
    '[id*="abort"] a[href*="internalBuildItem"], '
    '[id*="confirm"] [onclick*="confirm"], '
    '[id*="confirm"] [onclick*="abort"], '
    '[id*="confirm"] button.confirm, '
    '[id*="confirm"] button[type="submit"], '
    '[id*="confirm"] input[type="submit"], '
    '[id*="confirm"] a[href*="internalBuildItem"], '
    '[role="dialog"] [data-action="confirm"], '
    '[role="dialog"] button.confirm, '
    '[role="dialog"] button[type="submit"], '
    '[role="dialog"] input[type="submit"], '
    '[role="dialog"] .btn-confirm, '
    '[role="dialog"] .confirm-btn, '
    '[role="dialog"] a[href*="internalBuildItem"]'
)

_ABORT_ANCHOR_CSS: str = f'a[href^="{ABORT_HREF_PREFIX}"]'
_COUNTER_ABORT_ANCHOR_CSS: str = f"#counter1 {_ABORT_ANCHOR_CSS}"
_VISIBLE_DIAG_CSS: str = (
    '[role="dialog"], [id*="abort"], [id*="confirm"], [id*="modal"], [id*="layer"], '
    'button, input[type="submit"], input[type="button"]'
)
_CONFIRM_POLL_TIMEOUT_S: float = 1.5
_CONFIRM_POLL_INTERVAL_S: float = 0.1
SECURITY_ERRORS: tuple[type[BaseException], ...] = (
    AntiBotChallengeError,
    RateLimitError,
    SpaceInvasionAuthError,
)


@dataclass(frozen=True)
class CancelClickOutcome:
    """Result of clicking the cancel anchor and handling any confirmation prompt."""

    nav_token: str | None = None
    confirmation_kind: str | None = None
    confirmation_detail: str | None = None
    observed_after_click: tuple[str, ...] = ()
    error: str | None = None


def _el_is_displayed(el: WebElementLike) -> bool:
    try:
        return bool(el.is_displayed())
    except AttributeError:
        return True
    except SELENIUM_NAV_ERRORS:
        return False


def _describe_element(el: WebElementLike) -> str:
    parts: list[str] = []
    for attr in ("id", "class", "type", "value", "href", "onclick"):
        try:
            val = el.get_attribute(attr)
        except SELENIUM_NAV_ERRORS:
            val = None
        if val:
            parts.append(f"{attr}={redact_text(str(val))[:120]}")
    try:
        txt = redact_text(" ".join(str(el.text or "").split()))[:80]
    except SELENIUM_NAV_ERRORS:
        txt = ""
    if txt:
        parts.append(f"text={txt!r}")
    return ", ".join(parts) if parts else "<element>"


def _describe_visible_after_click(client: BrowserClientLike) -> tuple[str, ...]:
    seen: list[str] = []
    try:
        client._switch_frame("F_Hauptframe")
        for el in client.driver.find_elements(By.CSS_SELECTOR, _VISIBLE_DIAG_CSS):
            if len(seen) >= 15:
                break
            if _el_is_displayed(el):
                seen.append(_describe_element(el))
    except SECURITY_ERRORS:
        raise
    except SELENIUM_NAV_ERRORS:
        pass
    return tuple(seen)


def _try_accept_js_confirm(client: BrowserClientLike) -> tuple[bool, str | None]:
    try:
        alert = client.driver.switch_to.alert
        txt = redact_text(str(alert.text or ""))
        alert.accept()
        return True, txt
    except (NoAlertPresentException, AttributeError):
        return False, None


def _frame_token_changed(client: BrowserClientLike, nav_token: str | None) -> bool:
    if nav_token is None:
        return False
    try:
        client._switch_frame("F_Hauptframe")
        cur = client.driver.execute_script("return (window.__siNavToken || '');")
        return cur != nav_token
    except UnexpectedAlertPresentException:
        raise
    except SELENIUM_NAV_ERRORS:
        return False


def _check_frame_guards_safe(client: BrowserClientLike) -> None:
    try:
        client._switch_frame("F_Hauptframe")
        html = str(client.driver.page_source or "")
    except SECURITY_ERRORS:
        raise
    except SELENIUM_NAV_ERRORS:
        return
    if html:
        client._check_page_guards(html)


def switch_to_research_planet(
    ctx: ExecutorContext,
    selector: PlanetSelector,
    client: BrowserClientLike,
    target_pid: int,
    html: str,
) -> tuple[str, bool]:
    """Switch `internalResearch` to `target_pid` via dropdown, falling back to a `newPlanet=` anchor."""
    switched, updated_html = selector.select_planet_if_needed(client, target_pid, html=html)
    if switched and updated_html:
        return updated_html, True
    if ctx.observed_active_planet_id == target_pid and ctx.observed_active_planet_confirmed is True:
        return html, True
    target_re = re.compile(rf"newplanet={target_pid}(?!\d)", re.IGNORECASE | re.ASCII)
    try:
        client._switch_frame("F_Hauptframe")
        for anchor in client.driver.find_elements(By.CSS_SELECTOR, 'a[href*="newPlanet="]'):
            if not target_re.search(str(anchor.get_attribute("href") or "")):
                continue
            pace_client_action(ctx, client, priority="interactive")
            nav_token = mark_frame_nav(client)
            sleep_action_delay(ctx)
            safe_click(client, anchor)
            new_html = client._wait_frame_ready("F_Hauptframe", expected_action="internalResearch", nav_token=nav_token)
            obs_pid = extract_selected_planet_id(new_html or "", "internalResearch")
            record_observed_planet(ctx, obs_pid if obs_pid is not None else target_pid, confirmed=True)
            return (new_html if isinstance(new_html, str) else ""), True
    except SECURITY_ERRORS:
        raise
    except SELENIUM_NAV_ERRORS:
        return html, False
    return html, False


def _find_live_cancel_anchor(client: BrowserClientLike) -> tuple[WebElementLike | None, str | None]:
    try:
        client._switch_frame("F_Hauptframe")
        candidates = list(client.driver.find_elements(By.CSS_SELECTOR, _COUNTER_ABORT_ANCHOR_CSS))
        if not candidates:
            candidates = list(client.driver.find_elements(By.CSS_SELECTOR, _ABORT_ANCHOR_CSS))
        matched = [el for el in candidates if str(el.get_attribute("href") or "").strip().startswith(ABORT_HREF_PREFIX)]
    except SECURITY_ERRORS:
        raise
    except (NoSuchElementException, StaleElementReferenceException, WebDriverException) as exc:
        return None, f"Aborted: failed to locate cancel anchor in DOM ({type(exc).__name__})."
    if not matched:
        return None, "Aborted: cancel anchor (javascript:handleAbortRequest(...)) not found in live DOM."
    if len(matched) > 1:
        return None, f"Aborted: found {len(matched)} handleAbortRequest anchors on page; refusing to guess."
    return matched[0], None


def _click_layer_confirm_button(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    btn: WebElementLike,
) -> CancelClickOutcome:
    btn_desc = _describe_element(btn)
    pace_client_action(ctx, client, priority="interactive")
    layer_nav_token = mark_frame_nav(client)
    sleep_action_delay(ctx)
    try:
        safe_click(client, btn)
    except UnexpectedAlertPresentException:
        accepted, alert_txt = _try_accept_js_confirm(client)
        if accepted:
            return CancelClickOutcome(
                nav_token=layer_nav_token,
                confirmation_kind="in_page_layer_and_js_confirm",
                confirmation_detail=f"{btn_desc} | {alert_txt}",
            )
        return CancelClickOutcome(
            confirmation_kind="error",
            confirmation_detail=btn_desc,
            error="Aborted: unexpected alert while clicking confirmation button.",
        )
    except SECURITY_ERRORS:
        raise
    except (ElementNotInteractableException, StaleElementReferenceException, WebDriverException) as exc:
        return CancelClickOutcome(
            confirmation_kind="in_page_layer_error",
            confirmation_detail=btn_desc,
            error=f"Aborted: confirmation button click failed ({type(exc).__name__}).",
        )
    return CancelClickOutcome(
        nav_token=layer_nav_token,
        confirmation_kind="in_page_layer",
        confirmation_detail=btn_desc,
    )


def _handle_post_click_confirmation(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    nav_token: str | None,
) -> CancelClickOutcome:
    deadline = ctx.clock() + _CONFIRM_POLL_TIMEOUT_S
    while True:
        accepted, alert_txt = _try_accept_js_confirm(client)
        if accepted:
            return CancelClickOutcome(
                nav_token=nav_token, confirmation_kind="js_confirm", confirmation_detail=alert_txt
            )
        try:
            if _frame_token_changed(client, nav_token):
                return CancelClickOutcome(nav_token=nav_token, confirmation_kind="direct")
            client._switch_frame("F_Hauptframe")
            btns = [
                el
                for el in client.driver.find_elements(By.CSS_SELECTOR, ABORT_CONFIRM_BUTTON_SELECTOR)
                if _el_is_displayed(el)
            ]
        except UnexpectedAlertPresentException:
            continue
        except SECURITY_ERRORS:
            raise
        except SELENIUM_NAV_ERRORS as exc:
            return CancelClickOutcome(
                confirmation_kind="error",
                error=f"Aborted: error inspecting confirmation state ({type(exc).__name__}).",
            )

        if len(btns) == 1:
            return _click_layer_confirm_button(ctx, client, btns[0])
        if len(btns) > 1:
            return CancelClickOutcome(
                confirmation_kind="ambiguous_layer",
                observed_after_click=tuple(_describe_element(el) for el in btns[:10]),
                error=(
                    f"Aborted: {len(btns)} visible controls matched ABORT_CONFIRM_BUTTON_SELECTOR; "
                    "stopping without clicking."
                ),
            )
        if ctx.clock() >= deadline:
            break
        ctx.sleeper(_CONFIRM_POLL_INTERVAL_S)

    _check_frame_guards_safe(client)
    return CancelClickOutcome(
        confirmation_kind="unmatched_after_click",
        observed_after_click=_describe_visible_after_click(client),
        error=(
            "Aborted: clicked cancel anchor, but no confirm() dialog, matching confirmation "
            "layer button, or navigation was seen."
        ),
    )


def click_and_confirm_cancel_anchor(ctx: ExecutorContext, client: BrowserClientLike) -> CancelClickOutcome:
    """Click the unique `handleAbortRequest(` anchor and accept any confirm dialog or layer."""
    cancel_el, anchor_err = _find_live_cancel_anchor(client)
    if anchor_err is not None or cancel_el is None:
        return CancelClickOutcome(error=anchor_err or "Aborted: cancel anchor missing.")
    pace_client_action(ctx, client, priority="interactive")
    nav_token = mark_frame_nav(client)
    sleep_action_delay(ctx)
    try:
        safe_click(client, cancel_el)
    except UnexpectedAlertPresentException:
        pass
    except SECURITY_ERRORS:
        raise
    except (ElementNotInteractableException, StaleElementReferenceException, WebDriverException) as exc:
        return CancelClickOutcome(error=f"Aborted: failed to click cancel anchor ({type(exc).__name__}).")
    return _handle_post_click_confirmation(ctx, client, nav_token)


def build_cancel_inspection(
    row: RunningResearchRow | None,
    *,
    page_pid: int | None,
    matches_expected: bool,
    confirmation_kind: str | None = None,
    confirmation_detail: str | None = None,
    observed_after_click: Sequence[str] = (),
) -> dict[str, object]:
    """Assemble the redacted inspection dictionary returned by `cancel_research`."""
    return {
        "running": row is not None,
        "matches_expected": matches_expected,
        "page_planet_id": page_pid,
        "row_planet_id": row.planet_id if row is not None else None,
        "row_planet_coords": row.planet_coords if row is not None else "",
        "row_research_id": row.research_id if row is not None else None,
        "row_name": row.name if row is not None else "",
        "row_level": row.level if row is not None else None,
        "row_text": row.row_text if row is not None else None,
        "remaining_text": row.remaining_text if row is not None else "",
        "progress_text": row.progress_text if row is not None else "",
        "has_cancel_anchor": row.has_cancel_anchor if row is not None else False,
        "cancel_text": row.cancel_text if row is not None else None,
        "cancel_href": row.cancel_href if row is not None else None,
        "other_anchor_hrefs": list(row.other_anchor_hrefs) if row is not None else [],
        "confirmation_kind": confirmation_kind,
        "confirmation_detail": confirmation_detail,
        "observed_after_click": list(observed_after_click),
    }
