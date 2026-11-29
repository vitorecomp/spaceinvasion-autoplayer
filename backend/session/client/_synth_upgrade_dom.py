"""Live DOM, tab, modal, confirm-dialog, and reload helpers for `internalSynth` Node Upgrades."""

from __future__ import annotations

from selenium.common.exceptions import NoAlertPresentException, UnexpectedAlertPresentException
from selenium.webdriver.common.by import By

from backend.core.bounded_poll import run_bounded_poll
from backend.core.redaction import redact_text
from backend.parsing.synth_upgrade import (
    SynthUpgradeControlSpec,
    SynthUpgradePanelInspection,
    parse_synth_upgrade_panel,
    verify_live_synth_upgrade_control,
    verify_synth_upgrade_confirm_dialog,
)
from backend.session.client._protocols import (
    SELENIUM_NAV_ERRORS,
    WebDriverLike,
    WebElementLike,
    client_monotonic,
    client_sleep,
)
from backend.session.client._shop_claim_modal import is_shop_el_visible, scroll_and_click_once
from backend.session.client._synth_upgrade_types import SYNTH_UPGRADE_ERRORS, SynthUpgradeError
from backend.session.client.frames import FrameNavigator
from backend.session.client.guards import PageGuardChecker

_UPGRADES_TAB_SELECTORS: tuple[str, ...] = (
    "#tab-upgrades",
    "button.synth-tab#tab-upgrades",
    'button[id="tab-upgrades"]',
)
_TAB_WAIT_SECONDS: float = 3.0
_SETTLE_WAIT_SECONDS: float = 2.5


def safe_capture_html(driver: WebDriverLike, snap_box: dict[str, str]) -> str:
    """Return buffered HTML snapshot or read `driver.page_source` cleanly."""
    if snap_box.get("html"):
        return snap_box["html"]
    try:
        return str(driver.page_source or "")
    except SYNTH_UPGRADE_ERRORS:
        return ""


def check_visible_inpage_modals(driver: WebDriverLike, *, clicked: bool) -> None:
    """Abort immediately if any visible in-page modal contains unsafe currency or reset controls."""
    try:
        modals = [
            m
            for m in driver.find_elements(By.CSS_SELECTOR, '#se-modal, [role="dialog"], .modal')
            if is_shop_el_visible(m)
        ]
    except SELENIUM_NAV_ERRORS:
        return
    for modal in modals:
        dlg_txt = redact_text(" ".join(str(modal.text or "").split()))
        if not dlg_txt:
            continue
        verdict = verify_synth_upgrade_confirm_dialog(dialog_text=dlg_txt)
        if not verdict.safe:
            for btn in modal.find_elements(By.CSS_SELECTOR, 'button[data-close="1"], button'):
                if is_shop_el_visible(btn) and (
                    "abort" in str(btn.text or "").lower() or btn.get_attribute("data-close")
                ):
                    scroll_and_click_once(driver, btn)
                    break
            raise SynthUpgradeError(
                f"Aborted unsafe modal on internalSynth: {verdict.reason}",
                error_code="synth_upgrade_unsafe_modal",
                clicked=clicked,
            )


def find_visible_upgrades_tab_button(driver: WebDriverLike) -> WebElementLike:
    """Locate the unique visible `#tab-upgrades` control on `internalSynth`."""
    for sel in _UPGRADES_TAB_SELECTORS:
        try:
            hits = [c for c in driver.find_elements(By.CSS_SELECTOR, sel) if is_shop_el_visible(c)]
        except SELENIUM_NAV_ERRORS:
            hits = []
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise SynthUpgradeError(
                "Multiple visible '#tab-upgrades' buttons found on internalSynth.",
                error_code="synth_upgrades_tab_ambiguous",
                status_code=502,
            )
    try:
        tab_btns = [
            b
            for b in driver.find_elements(By.CSS_SELECTOR, "button.synth-tab, .synth-tabs button")
            if is_shop_el_visible(b)
        ]
    except SELENIUM_NAV_ERRORS:
        tab_btns = []
    text_hits = [b for b in tab_btns if " ".join(str(b.text or "").split()).lower() == "upgrades"]
    if len(text_hits) == 1:
        return text_hits[0]
    if len(text_hits) > 1:
        raise SynthUpgradeError(
            "Multiple visible 'Upgrades' tab buttons found on internalSynth.",
            error_code="synth_upgrades_tab_ambiguous",
            status_code=502,
        )
    raise SynthUpgradeError(
        "Visible '#tab-upgrades' button was not found on internalSynth.",
        error_code="synth_upgrades_tab_not_found",
        status_code=502,
    )


def _driver_panel_visible(driver: WebDriverLike) -> bool:
    try:
        hits = [el for el in driver.find_elements(By.CSS_SELECTOR, "#panel-upgrades") if is_shop_el_visible(el)]
    except SELENIUM_NAV_ERRORS:
        return False
    return len(hits) == 1


def open_upgrades_tab(
    driver: WebDriverLike,
    guards: PageGuardChecker,
    frames: FrameNavigator,
    *,
    pre_html: str = "",
) -> tuple[str, SynthUpgradePanelInspection]:
    """Open visible `#tab-upgrades` and return `(tab_html, panel_inspection)` once `#panel-upgrades` shows."""
    frames.switch_frame("F_Hauptframe")
    cur_html = pre_html or str(driver.page_source or "")
    guards.check_page_guards(cur_html)
    guards.check_portal_redirect(cur_html, context_msg="Portal redirect on internalSynth before Upgrades tab click.")
    pre_insp = parse_synth_upgrade_panel(cur_html)
    if pre_insp.synth_state is None:
        raise SynthUpgradeError(
            pre_insp.blocked_reason or "Could not parse SI_TPL.synth from internalSynth.",
            error_code=pre_insp.blocked_code or "synth_parse_failed",
            status_code=502,
            after_html=cur_html,
        )
    if not pre_insp.tab_present or not pre_insp.panel_present:
        raise SynthUpgradeError(
            "Upgrades tab/panel (#tab-upgrades / #panel-upgrades) missing on internalSynth.",
            error_code="synth_upgrades_panel_missing",
            status_code=502,
            after_html=cur_html,
        )
    if pre_insp.panel_visible:
        return cur_html, pre_insp

    tab_btn = find_visible_upgrades_tab_button(driver)
    verdict = verify_synth_upgrade_confirm_dialog(dialog_text=str(tab_btn.text or ""))
    if not verdict.safe:
        raise SynthUpgradeError(
            f"Refused unsafe Upgrades tab control: {verdict.reason}",
            error_code="synth_upgrade_forbidden_control",
            status_code=409,
        )
    scroll_and_click_once(driver, tab_btn)

    def _step_tab() -> tuple[bool, tuple[str, SynthUpgradePanelInspection | None]]:
        frames.switch_frame("F_Hauptframe")
        tab_html = str(driver.page_source or "")
        guards.check_page_guards(tab_html)
        guards.check_portal_redirect(tab_html, context_msg="Portal redirect while opening internalSynth Upgrades tab.")
        insp = parse_synth_upgrade_panel(
            tab_html, panel_visible_override=True if _driver_panel_visible(driver) else None
        )
        return (bool(insp.panel_visible), (tab_html, insp))

    res, timed_out = run_bounded_poll(
        _step_tab,
        timeout_s=_TAB_WAIT_SECONDS,
        poll_s=0.05,
        max_timeout_s=_TAB_WAIT_SECONDS,
        wait_label="synth.upgrades_tab",
        clock_fn=client_monotonic,
        sleep_fn=client_sleep,
        emit_timeout_event=True,
    )
    tab_html, insp = res if res is not None else ("", None)
    if not timed_out and insp is not None:
        return tab_html, insp
    raise SynthUpgradeError(
        "Upgrades panel (#panel-upgrades) did not become visible after clicking #tab-upgrades.",
        error_code="synth_upgrades_tab_timeout",
        status_code=502,
        after_html=tab_html,
    )


def locate_live_tier_control(driver: WebDriverLike, expected: SynthUpgradeControlSpec) -> WebElementLike:
    """Locate and re-validate the unique live `#panel-upgrades` upgrade button matching `expected`."""
    check_visible_inpage_modals(driver, clicked=False)
    try:
        synth_hits = [
            el
            for el in driver.find_elements(
                By.CSS_SELECTOR, '#panel-upgrades [onclick*="synthup"], #panel-upgrades [href*="synthup"]'
            )
            if is_shop_el_visible(el)
        ]
    except SELENIUM_NAV_ERRORS:
        synth_hits = []
    if len(synth_hits) != 1:
        raise SynthUpgradeError(
            f"Expected 1 visible Tier {expected.tier} Synth Upgrade button, found {len(synth_hits)}.",
            error_code="synth_upgrade_ambiguous_control" if len(synth_hits) > 1 else "synth_upgrade_control_not_found",
        )
    target = synth_hits[0]
    tgt_onclick = str(target.get_attribute("onclick") or "")
    tgt_href = str(target.get_attribute("href") or "")
    try:
        glow_hits = [
            el
            for el in driver.find_elements(By.CSS_SELECTOR, "#panel-upgrades button.glow, #panel-upgrades a.glow")
            if is_shop_el_visible(el)
        ]
    except SELENIUM_NAV_ERRORS:
        glow_hits = []
    if len(glow_hits) > 1 or (
        glow_hits
        and (
            str(glow_hits[0].get_attribute("onclick") or "") != tgt_onclick
            or str(glow_hits[0].get_attribute("href") or "") != tgt_href
        )
    ):
        raise SynthUpgradeError(
            "Multiple active glow controls detected inside #panel-upgrades.",
            error_code="synth_upgrade_ambiguous_control",
        )
    extra_meta = " ".join(
        str(target.get_attribute(attr) or "")
        for attr in ("title", "aria-label", "data-price", "data-cost", "data-urplasma", "data-amount")
    )
    ok, spec, err_msg, err_code = verify_live_synth_upgrade_control(
        tag=str(target.get_attribute("tagName") or expected.tag or "button").lower(),
        text=str(target.text or ""),
        onclick=tgt_onclick,
        href=tgt_href,
        style=str(target.get_attribute("style") or ""),
        class_attr=str(target.get_attribute("class") or ""),
        disabled_attr=target.get_attribute("disabled"),
        extra_meta=extra_meta,
        tier=expected.tier,
        cost=expected.cost,
    )
    if not ok or spec is None:
        raise SynthUpgradeError(
            err_msg or f"Live Tier {expected.tier} control failed safety validation.",
            error_code=err_code or "synth_upgrade_unsafe_target",
        )
    if spec.safe_target != expected.safe_target:
        raise SynthUpgradeError(
            f"Live Tier {expected.tier} target {spec.safe_target!r} disagrees with inspected DOM {expected.safe_target!r}.",
            error_code="synth_upgrade_unsafe_target",
        )
    return target


def check_js_confirm(driver: WebDriverLike, snap_box: dict[str, str]) -> tuple[str, str] | None:
    """Inspect and handle a browser alert/confirm dialog if one opened after click."""
    try:
        alert = driver.switch_to.alert
    except (NoAlertPresentException, AttributeError):
        return None
    raw_txt = redact_text(str(alert.text or ""))
    snap_box["alert"] = raw_txt
    verdict = verify_synth_upgrade_confirm_dialog(dialog_text=raw_txt)
    if not verdict.safe:
        alert.dismiss()
        raise SynthUpgradeError(
            f"Aborted unsafe JS confirm dialog: {verdict.reason}",
            error_code="synth_upgrade_unsafe_confirm",
            clicked=True,
            alert_text=raw_txt,
        )
    alert.accept()
    return "accepted_alert", raw_txt


def settle_after_upgrade_click(
    driver: WebDriverLike,
    guards: PageGuardChecker,
    frames: FrameNavigator,
    *,
    nav_token: str,
    snap_box: dict[str, str],
) -> tuple[str, str, str]:
    """Wait for JS alert handling, reload completion, and frame-ready guard checks after click."""

    def _step_settle() -> tuple[bool, tuple[str, str]]:
        js_hit = check_js_confirm(driver, snap_box)
        if js_hit is not None:
            return True, js_hit
        frames.switch_frame("F_Hauptframe")
        cur_html = str(driver.page_source or "")
        if cur_html:
            snap_box["html"] = cur_html
        check_visible_inpage_modals(driver, clicked=True)
        try:
            cur_tok = driver.execute_script(
                "return (typeof window.__siNavToken === 'string') ? window.__siNavToken : null;"
            )
        except UnexpectedAlertPresentException:
            return False, ("none", "")
        except SELENIUM_NAV_ERRORS:
            cur_tok = None
        if cur_tok != nav_token:
            return True, ("none", "")
        return False, ("none", "")

    res, _ = run_bounded_poll(
        _step_settle,
        timeout_s=_SETTLE_WAIT_SECONDS,
        poll_s=0.05,
        max_timeout_s=_SETTLE_WAIT_SECONDS,
        wait_label="synth.upgrade_settle",
        clock_fn=client_monotonic,
        sleep_fn=client_sleep,
        emit_timeout_event=False,
    )
    confirm_handled, confirm_text = res if res is not None else ("none", "")

    frames.switch_frame("F_Hauptframe")
    after_html = frames.wait_frame_ready("F_Hauptframe", expected_action="internalSynth", nav_token=nav_token)
    if after_html:
        snap_box["html"] = after_html
    guards.check_page_guards(after_html)
    guards.check_portal_redirect(
        after_html, context_msg="Portal redirect while re-reading internalSynth after Synth upgrade click."
    )
    return after_html, confirm_handled, confirm_text


__all__ = [
    "check_js_confirm",
    "check_visible_inpage_modals",
    "find_visible_upgrades_tab_button",
    "locate_live_tier_control",
    "open_upgrades_tab",
    "safe_capture_html",
    "settle_after_upgrade_click",
]
