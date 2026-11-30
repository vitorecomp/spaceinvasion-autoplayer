"""DOM anchor click and multi-document confirmation handling for `cancel_research`."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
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

from backend.core.bounded_poll import run_bounded_poll
from backend.core.page_timing import begin_page_load
from backend.core.redaction import redact_text
from backend.parsing.pages import ABORT_HREF_PREFIX
from backend.session.client._protocols import SELENIUM_NAV_ERRORS, WebElementLike
from backend.session.executor._cancel_research_inspect import (
    ALERT_OR_SECURITY_ERRORS,
    SECURITY_ERRORS,
    AbortLayerInfo,
    DocTarget,
    ElementSig,
    build_cancel_inspection,
    describe_element_in_doc,
    diff_visible_documents,
    discover_document_targets,
    el_is_displayed,
    snapshot_visible_documents,
    switch_to_document,
)
from backend.session.executor._cancel_research_layer import (
    handle_top_abort_layer,
    has_top_show_confirm,
    inspect_abort_layer,
)
from backend.session.executor._dom import mark_frame_nav, timed_nav_safe_click
from backend.session.executor._planet_state import (
    extract_selected_planet_id,
    pace_client_action,
    record_observed_planet,
    sleep_action_delay,
)
from backend.session.executor._protocols import BrowserClientLike, ExecutorContext
from backend.session.executor.planet_select import PlanetSelector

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
_CONFIRM_POLL_TIMEOUT_S: float = 5.0
_CONFIRM_POLL_INTERVAL_S: float = 0.1

__all__ = [
    "ABORT_CONFIRM_BUTTON_SELECTOR",
    "SECURITY_ERRORS",
    "CancelClickOutcome",
    "build_cancel_inspection",
    "click_and_confirm_cancel_anchor",
    "switch_to_research_planet",
]


@dataclass(frozen=True)
class CancelClickOutcome:
    """Result of clicking the cancel anchor and handling any confirmation prompt."""

    nav_token: str | None = None
    confirmation_kind: str | None = None
    confirmation_detail: str | None = None
    observed_after_click: tuple[str, ...] = ()
    abort_layer: AbortLayerInfo | None = None
    abort_layer_candidates: tuple[str, ...] = ()
    error: str | None = None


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
            begin_page_load("internalResearch")
            pace_client_action(ctx, client, priority="interactive")
            nav_token = mark_frame_nav(client)
            sleep_action_delay(ctx)
            timed_nav_safe_click(client, anchor, page_kind="internalResearch", clock_fn=ctx.clock)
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
    doc_label: str,
    btn: WebElementLike,
    *,
    nav_token: str | None,
) -> CancelClickOutcome:
    # Keep driver focus in `doc_label` and reuse `nav_token` already planted on `F_Hauptframe`.
    btn_desc = describe_element_in_doc(doc_label, btn)
    pace_client_action(ctx, client, priority="interactive")
    sleep_action_delay(ctx)
    try:
        timed_nav_safe_click(client, btn, page_kind="internalResearch", clock_fn=ctx.clock)
    except UnexpectedAlertPresentException:
        accepted, alert_txt = _try_accept_js_confirm(client)
        if accepted:
            return CancelClickOutcome(
                nav_token=nav_token,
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
            error=f"Aborted: confirmation button click failed in {doc_label} ({type(exc).__name__}).",
        )
    return CancelClickOutcome(
        nav_token=nav_token,
        confirmation_kind="in_page_layer",
        confirmation_detail=btn_desc,
    )


def _scan_documents_for_confirm_button(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    nav_token: str | None,
) -> CancelClickOutcome | None:
    discovered = discover_document_targets(client)
    ordered = [DocTarget(label="frame:F_Hauptframe", frame_id="F_Hauptframe")]
    ordered.extend(t for t in discovered if t.label == "top")
    ordered.extend(t for t in discovered if t.label not in ("top", "frame:F_Hauptframe"))
    for doc in ordered:
        if not switch_to_document(client, doc):
            continue
        try:
            btns = [
                el
                for el in client.driver.find_elements(By.CSS_SELECTOR, ABORT_CONFIRM_BUTTON_SELECTOR)
                if el_is_displayed(el)
            ]
        except ALERT_OR_SECURITY_ERRORS:
            raise
        except SELENIUM_NAV_ERRORS:
            continue
        if len(btns) == 1:
            return _click_layer_confirm_button(ctx, client, doc.label, btns[0], nav_token=nav_token)
        if len(btns) > 1:
            stay_note = (
                "confirmation layer stays open in the top document."
                if doc.label == "top"
                else "confirmation layer left open without clicking or closing."
            )
            return CancelClickOutcome(
                confirmation_kind="ambiguous_layer",
                observed_after_click=tuple(describe_element_in_doc(doc.label, el) for el in btns[:10]),
                error=(
                    f"Aborted: {len(btns)} visible controls matched ABORT_CONFIRM_BUTTON_SELECTOR in {doc.label}; "
                    f"{stay_note}"
                ),
            )
    return None


def _handle_post_click_confirmation(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    nav_token: str | None,
    before_snapshots: Mapping[str, Counter[ElementSig]],
) -> CancelClickOutcome:
    def _step() -> tuple[bool, CancelClickOutcome | None]:
        accepted, alert_txt = _try_accept_js_confirm(client)
        if accepted:
            return True, CancelClickOutcome(
                nav_token=nav_token, confirmation_kind="js_confirm", confirmation_detail=alert_txt
            )
        try:
            if _frame_token_changed(client, nav_token):
                return True, CancelClickOutcome(nav_token=nav_token, confirmation_kind="direct")
            matched_outcome = _scan_documents_for_confirm_button(ctx, client, nav_token)
            if matched_outcome is not None:
                return True, matched_outcome
        except UnexpectedAlertPresentException:
            return False, None
        except SECURITY_ERRORS:
            raise
        except SELENIUM_NAV_ERRORS as exc:
            return True, CancelClickOutcome(
                confirmation_kind="error",
                error=f"Aborted: error inspecting confirmation state ({type(exc).__name__}).",
            )
        return False, None

    outcome, timed_out = run_bounded_poll(
        _step,
        timeout_s=_CONFIRM_POLL_TIMEOUT_S,
        poll_s=_CONFIRM_POLL_INTERVAL_S,
        wait_label="cancel_research.post_click_confirm",
        clock_fn=ctx.clock,
        sleep_fn=ctx.sleeper,
        emit_timeout_event=True,
    )
    if not timed_out and outcome is not None:
        return outcome

    _check_frame_guards_safe(client)
    after_snapshots = snapshot_visible_documents(client)
    appeared = diff_visible_documents(before_snapshots, after_snapshots)
    layer_info = inspect_abort_layer(client)
    if appeared:
        in_top = any(item.startswith("[top]") for item in appeared)
        where_note = "in the top document" if in_top else "without closing"
        err = (
            "Aborted: clicked cancel anchor and a confirmation layer appeared, but no button matched "
            f"ABORT_CONFIRM_BUTTON_SELECTOR; nothing clicked, layer stays open {where_note}."
        )
    else:
        err = (
            "Aborted: clicked cancel anchor, but no confirm() dialog, matching confirmation "
            "layer button, newly visible element, or navigation was seen across main, top, and same-origin frames."
        )
    return CancelClickOutcome(
        confirmation_kind="unmatched_after_click",
        observed_after_click=appeared,
        abort_layer=layer_info,
        error=err,
    )


def click_and_confirm_cancel_anchor(ctx: ExecutorContext, client: BrowserClientLike) -> CancelClickOutcome:
    """Click the unique `handleAbortRequest(` anchor and accept any confirm dialog or layer."""
    use_top_layer = has_top_show_confirm(client)
    before_snapshots = {} if use_top_layer else snapshot_visible_documents(client)
    cancel_el, anchor_err = _find_live_cancel_anchor(client)
    if anchor_err is not None or cancel_el is None:
        return CancelClickOutcome(error=anchor_err or "Aborted: cancel anchor missing.")
    begin_page_load("internalResearch")
    pace_client_action(ctx, client, priority="interactive")
    nav_token = mark_frame_nav(client)
    sleep_action_delay(ctx)
    try:
        timed_nav_safe_click(client, cancel_el, page_kind="internalResearch", clock_fn=ctx.clock)
    except UnexpectedAlertPresentException:
        pass
    except SECURITY_ERRORS:
        raise
    except (ElementNotInteractableException, StaleElementReferenceException, WebDriverException) as exc:
        return CancelClickOutcome(error=f"Aborted: failed to click cancel anchor ({type(exc).__name__}).")
    if use_top_layer:
        res = handle_top_abort_layer(
            ctx,
            client,
            nav_token,
            try_accept_js_confirm=_try_accept_js_confirm,
            frame_token_changed=_frame_token_changed,
        )
        return CancelClickOutcome(
            nav_token=res.nav_token,
            confirmation_kind=res.confirmation_kind,
            confirmation_detail=res.confirmation_detail,
            observed_after_click=res.abort_layer_candidates,
            abort_layer=res.abort_layer,
            abort_layer_candidates=res.abort_layer_candidates,
            error=res.error,
        )
    return _handle_post_click_confirmation(ctx, client, nav_token, before_snapshots)
