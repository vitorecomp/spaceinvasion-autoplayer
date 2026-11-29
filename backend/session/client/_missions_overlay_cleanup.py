"""Overlay close helpers and last-resort top-document reload for mission page cleanup."""

from __future__ import annotations

from collections.abc import Callable
import re
from typing import Protocol, runtime_checkable

from selenium.common.exceptions import NoAlertPresentException
from selenium.webdriver.common.by import By

from backend.core.bounded_poll import run_bounded_poll
from backend.core.page_purpose import note_requested_page
from backend.core.redaction import redact_text
from backend.parsing.missions import (
    DialogCloseInspection,
    has_visible_mission_modal,
    inspect_dialog_close_candidates,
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
from backend.session.client.frames import FrameNavigator

_CLOSE_CTRL_CSS = (
    "#bmu-q-overlay button, #bmu-q-overlay a, #bmu-q-overlay [role='button'], "
    "#bmu-q-overlay .bmu-q-win-x, .bmu-q-win .bmu-q-win-x, .bmu-q-win-x, "
    "#bmu-q-confirm button, #bmu-q-confirm a, #bmu-q-confirm [role='button'], "
    "#bmu-q-confirm .bmu-q-cf-no, .bmu-q-cf-no, "
    '.bmu-q-modal button, .bmu-q-modal a, .bmu-q-modal [role="button"], .bmu-q-modal [data-dismiss], '
    '.bmu-modal button, .bmu-modal a, [role="dialog"] button, [role="dialog"] a, [role="dialog"] [role="button"], '
    ".se-modal button, .se-modal [data-close], .se-modal [data-oddsclose], "
    ".ui-dialog button, .ui-dialog .ui-dialog-titlebar-close, .modal button, .modal [data-dismiss]"
)
_FORBIDDEN_CLICK_RE = re.compile(
    r"(?:\b(?:confirm|start|accept|pick|choose|submit|ok|yes|ja|buy|price|cost|urplasma|bits|weekly|spend|claim)\b|[€$£])",
    re.IGNORECASE | re.ASCII,
)
_CLOSE_LABELS: frozenset[str] = frozenset(
    {"close", "schließen", "schliessen", "cancel", "abbrechen", "abort", "dismiss", "×", "✕", "✖", "x", "no", "nein"}
)
_CLEANUP_NAV_ERRORS: tuple[type[BaseException], ...] = (NoAlertPresentException, AttributeError, *SELENIUM_NAV_ERRORS)


def dismiss_js_alert_if_present(driver: WebDriverLike) -> str | None:
    """Dismiss any open JS alert/confirm cleanly (never accept) and return redacted text if present."""
    try:
        alert = driver.switch_to.alert
    except (NoAlertPresentException, AttributeError):
        return None
    raw_txt = redact_text(str(alert.text or ""))
    alert.dismiss()
    return raw_txt


def dismiss_leftover_alert(driver: WebDriverLike) -> None:
    """Best-effort dismissal of any stray JS alert without accepting it."""
    try:
        dismiss_js_alert_if_present(driver)
    except _CLEANUP_NAV_ERRORS:
        pass


def is_displayed_safe(el: WebElementLike) -> bool:
    """Return True iff WebElement reports displayed without throwing navigation errors."""
    try:
        return bool(el.is_displayed())
    except SELENIUM_NAV_ERRORS:
        return False


def context_has_visible_modal(driver: WebDriverLike, frames: FrameNavigator, *, in_top: bool) -> bool:
    """Inspect either `default_content()` or `F_Hauptframe` for any remaining visible modal/overlay."""
    if in_top:
        driver.switch_to.default_content()
    else:
        frames.switch_frame("F_Hauptframe")
    return has_visible_mission_modal(str(driver.page_source or ""))


def _matches_close_spec(el: WebElementLike, spec: DialogCloseInspection) -> bool:
    txt = " ".join(str(el.text or "").split()).lower()
    aria = " ".join(str(el.get_attribute("aria-label") or "").split()).lower()
    title = " ".join(str(el.get_attribute("title") or "").split()).lower()
    cls = str(el.get_attribute("class") or "").lower()
    cls_tokens = set(cls.split())
    href = str(el.get_attribute("href") or "")
    onclick = str(el.get_attribute("onclick") or "")
    dismiss = str(
        el.get_attribute("data-dismiss")
        or el.get_attribute("data-bs-dismiss")
        or el.get_attribute("data-close")
        or el.get_attribute("data-oddsclose")
        or ""
    )
    if _FORBIDDEN_CLICK_RE.search(" ".join((txt, aria, title, href, onclick))):
        return False
    spec_cls_tokens = set(spec.close_class.lower().split())
    if "bmu-q-cf-no" in spec_cls_tokens:
        return "bmu-q-cf-no" in cls_tokens
    if "bmu-q-win-x" in spec_cls_tokens:
        return "bmu-q-win-x" in cls_tokens
    return bool(
        (spec.close_id and str(el.get_attribute("id") or "") == spec.close_id)
        or (spec.dismiss_attr and dismiss == spec.dismiss_attr)
        or (spec.close_label and txt == spec.close_label.lower())
        or txt in _CLOSE_LABELS
        or aria in _CLOSE_LABELS
        or "close" in cls
        or "dismiss" in cls
    )


def matching_close_element(driver: WebDriverLike, spec: DialogCloseInspection) -> WebElementLike | None:
    """Return the unique live visible element matching `spec`, else None."""
    try:
        candidates = list(driver.find_elements(By.CSS_SELECTOR, _CLOSE_CTRL_CSS) or ())
    except SELENIUM_NAV_ERRORS:
        return None
    matched = [el for el in candidates if is_displayed_safe(el) and _matches_close_spec(el, spec)]
    return matched[0] if len(matched) == 1 else None


def _click_close_once_in_context(driver: WebDriverLike, frames: FrameNavigator, *, in_top: bool) -> tuple[bool, bool]:
    if in_top:
        driver.switch_to.default_content()
    else:
        frames.switch_frame("F_Hauptframe")
    html = str(driver.page_source or "")
    spec = inspect_dialog_close_candidates(html)
    if not spec.modal_present:
        return False, True
    if not spec.unambiguous:
        return True, False
    ctrl = matching_close_element(driver, spec)
    if ctrl is None:
        return True, False
    try:
        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", ctrl)
    except SELENIUM_NAV_ERRORS:
        pass
    try:
        ctrl.click()
    except SELENIUM_NAV_ERRORS:
        return True, False

    def _step_close() -> tuple[bool, bool]:
        after_html = str(driver.page_source or "")
        if not has_visible_mission_modal(after_html):
            return True, True
        if inspect_dialog_close_candidates(after_html) != spec:
            return True, False
        return False, False

    closed, timed_out = run_bounded_poll(
        _step_close,
        timeout_s=1.2,
        poll_s=0.15,
        max_timeout_s=1.2,
        wait_label="missions.close_overlay",
        clock_fn=client_monotonic,
        sleep_fn=client_sleep,
        emit_timeout_event=False,
    )
    return True, (False if timed_out else bool(closed))


def try_close_dialog_stack(driver: WebDriverLike, frames: FrameNavigator, *, in_top: bool) -> tuple[bool, bool]:
    """Dismiss up to 2 stacked modals (e.g. `#bmu-q-confirm` over `#bmu-q-overlay`) safely."""
    saw_modal = False
    for _step in range(2):
        modal_present, closed = _click_close_once_in_context(driver, frames, in_top=in_top)
        if not modal_present:
            return saw_modal, True
        saw_modal = True
        if closed:
            return True, True
    return saw_modal, not context_has_visible_modal(driver, frames, in_top=in_top)


@runtime_checkable
class _RefreshableDriver(Protocol):
    def refresh(self) -> None: ...


def reload_top_document(state: ClientSessionState, driver: WebDriverLike, frames: FrameNavigator) -> None:
    """Reload top-level frameset as last resort when `#bmu-q-overlay` blocks `F_Hauptframe`."""
    note_requested_page("indexGame")
    state.pace(priority="interactive")
    nav_token: str | None = None
    try:
        nav_token = frames.mark_frame_navigation("F_Hauptframe")
    except SELENIUM_NAV_ERRORS:
        nav_token = None
    driver.switch_to.default_content()
    if isinstance(driver, _RefreshableDriver):
        driver.refresh()
    else:
        driver.execute_script("location.reload();")
    wait_budget = safe_positive_timeout(state.timeout, 12.0, min_val=0.05, max_val=20.0)

    def _step_reload() -> tuple[bool, None]:
        driver.switch_to.default_content()
        try:
            ready = str(driver.execute_script("return document.readyState;") or "")
        except SELENIUM_NAV_ERRORS:
            ready = ""
        top_html = str(driver.page_source or "")
        return (ready == "complete" and not has_visible_mission_modal(top_html)), None

    run_bounded_poll(
        _step_reload,
        timeout_s=wait_budget,
        poll_s=0.15,
        max_timeout_s=20.0,
        wait_label="missions.reload_top_document",
        clock_fn=client_monotonic,
        sleep_fn=client_sleep,
        emit_timeout_event=True,
    )
    frames.wait_frame_ready("F_Hauptframe", expected_action=None, nav_token=nav_token)


def read_top_document_html(driver: WebDriverLike) -> str:
    """Switch focus to top `default_content()` and return its current HTML source."""
    driver.switch_to.default_content()
    return str(driver.page_source or "")


def safe_capture_mission_htmls(
    driver: WebDriverLike,
    switch_frame_fn: Callable[[str], None],
    *,
    last_html: str,
    last_top_html: str,
) -> tuple[str, str]:
    """Capture both `F_Hauptframe` and top `default_content()` HTML cleanly on post-click fallback."""
    snap_html, snap_top_html = last_html, last_top_html
    if not snap_html:
        try:
            switch_frame_fn("F_Hauptframe")
            snap_html = str(driver.page_source or "")
        except SELENIUM_NAV_ERRORS:
            snap_html = ""
    if not snap_top_html:
        try:
            snap_top_html = read_top_document_html(driver)
        except SELENIUM_NAV_ERRORS:
            snap_top_html = ""
    return snap_html, snap_top_html


__all__ = [
    "context_has_visible_modal",
    "dismiss_js_alert_if_present",
    "dismiss_leftover_alert",
    "is_displayed_safe",
    "read_top_document_html",
    "reload_top_document",
    "safe_capture_mission_htmls",
    "try_close_dialog_stack",
]
