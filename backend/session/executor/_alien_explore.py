"""Guarded single-step Alien Wave page explorer (`alien_explore`)."""

from __future__ import annotations

from collections.abc import Mapping
import re

from selenium.common.exceptions import (
    ElementClickInterceptedException,
    NoAlertPresentException,
    NoSuchElementException,
    StaleElementReferenceException,
    UnexpectedAlertPresentException,
    WebDriverException,
)
from selenium.webdriver.common.by import By

from backend.core.page_purpose import RANK_PAGE_KIND, page_purpose
from backend.core.page_timing import begin_page_load, page_nav_trigger_scope
from backend.core.redaction import redact_text
from backend.parsing.alien import extract_visible_main_text
from backend.session.client._protocols import WebElementLike
from backend.session.executor._alien_explore_parse import (
    ALLOWED_ALIEN_EXPLORE_PAGES,
    build_explore_dry_run_result,
    evaluate_refusal,
    extract_alien_explore_candidates,
)
from backend.session.executor._protocols import BrowserClientLike
from backend.session.executor._types import call_with_interactive_priority

_FLEET_DISPATCH_RE = re.compile(r"action\s*=\s*(?:internalSendFleet|internalFleet)[A-Za-z0-9_]*", re.IGNORECASE)


def _live_element_has_urplasma_class(el: WebElementLike) -> bool:
    own_cls = str(el.get_attribute("class") or "")
    if "urplasma" in own_cls.lower():
        return True
    try:
        children = el.find_elements(By.CSS_SELECTOR, "*")
    except (NoSuchElementException, StaleElementReferenceException, WebDriverException):
        return False
    return any("urplasma" in str(child.get_attribute("class") or "").lower() for child in children)


def _find_live_scope_root(client: BrowserClientLike) -> WebElementLike | None:
    for selector in (".page-content", "#page-content", "main"):
        try:
            matches = client.driver.find_elements(By.CSS_SELECTOR, selector)
            if matches:
                return matches[0]
        except WebDriverException:
            continue
    return None


def _fill_form_fields(form_el: WebElementLike, fields: Mapping[str, str], form_id: str) -> str | None:
    controls = list(form_el.find_elements(By.CSS_SELECTOR, "input, select, textarea"))
    for fname, fval in fields.items():
        if fname.lower() == "sid":
            return "Refused: cannot overwrite protected field 'sid'."
        matched_ctrl: WebElementLike | None = None
        for ctrl in controls:
            if str(ctrl.get_attribute("name") or "") == fname:
                matched_ctrl = ctrl
                break
        if matched_ctrl is None:
            return f"Aborted: form {form_id!r} has no field named {fname!r}."
        ctrl_type = str(matched_ctrl.get_attribute("type") or "").lower()
        if ctrl_type == "hidden":
            return f"Refused: cannot modify hidden field {fname!r}."
        try:
            options = list(matched_ctrl.find_elements(By.TAG_NAME, "option"))
        except WebDriverException:
            options = []
        if options:
            picked = False
            for opt in options:
                opt_val = str(opt.get_attribute("value") or opt.text or "")
                if opt_val == fval:
                    opt.click()
                    picked = True
                    break
            if not picked:
                return f"Aborted: select field {fname!r} has no option {fval!r}."
        else:
            matched_ctrl.clear()
            matched_ctrl.send_keys(str(fval))
    return None


def _check_form_submit_buttons(form_el: WebElementLike) -> tuple[list[WebElementLike], str | None]:
    submit_btns = list(
        form_el.find_elements(By.CSS_SELECTOR, 'input[type="submit"], button[type="submit"], button:not([type])')
    )
    form_action = str(form_el.get_attribute("action") or "")
    for btn in submit_btns:
        btn_text = str(btn.get_attribute("value") or btn.text or "")
        btn_onclick = str(btn.get_attribute("onclick") or "")
        btn_title = str(btn.get_attribute("title") or "")
        reasons = evaluate_refusal(
            texts=(btn_text, btn_onclick, btn_title, form_action),
            target_action_str=btn_onclick if "action=" in btn_onclick.lower() else form_action,
            urplasma_class=_live_element_has_urplasma_class(btn),
        )
        if reasons:
            return ([], f"Refused: form submit button blocked ({'; '.join(reasons)}).")
    return (submit_btns, None)


def _select_live_target(
    client: BrowserClientLike,
    *,
    href_contains: str | None,
    form_id: str | None,
    fields: Mapping[str, str],
) -> tuple[WebElementLike | None, WebElementLike | None, list[WebElementLike], str | None]:
    scope = _find_live_scope_root(client)
    search_root = scope if scope is not None else client.driver
    if href_contains is not None:
        live_links = [
            el
            for el in search_root.find_elements(By.TAG_NAME, "a")
            if href_contains in str(el.get_attribute("href") or "")
            or href_contains in str(el.get_attribute("onclick") or "")
        ]
        if len(live_links) != 1:
            return (None, None, [], f"Aborted: live DOM matched {len(live_links)} links (expected 1).")
        target = live_links[0]
        raw_href = str(target.get_attribute("href") or "")
        raw_onclick = str(target.get_attribute("onclick") or "")
        reasons = evaluate_refusal(
            texts=(target.text, raw_href, raw_onclick, str(target.get_attribute("title") or "")),
            target_action_str=f"{raw_href} {raw_onclick}",
            urplasma_class=_live_element_has_urplasma_class(target),
        )
        if reasons:
            return (None, None, [], f"Refused: {'; '.join(reasons)}")
        return (target, None, [], None)

    if not form_id:
        return (None, None, [], "Aborted: neither href_contains nor form_id was supplied.")
    live_forms = [
        el for el in search_root.find_elements(By.TAG_NAME, "form") if str(el.get_attribute("id") or "") == form_id
    ]
    if len(live_forms) != 1:
        return (None, None, [], f"Aborted: live DOM matched {len(live_forms)} forms with id {form_id!r}.")
    form_el = live_forms[0]
    raw_action = str(form_el.get_attribute("action") or "")
    reasons = evaluate_refusal(
        texts=(
            form_el.text,
            raw_action,
            str(form_el.get_attribute("onclick") or ""),
            str(form_el.get_attribute("title") or ""),
        ),
        target_action_str=raw_action,
        urplasma_class=_live_element_has_urplasma_class(form_el),
    )
    if reasons:
        return (None, None, [], f"Refused: {'; '.join(reasons)}")
    submit_btns, btn_err = _check_form_submit_buttons(form_el)
    if btn_err is not None:
        return (None, None, [], btn_err)
    fill_err = _fill_form_fields(form_el, fields, form_id)
    if fill_err is not None:
        return (None, None, [], fill_err)
    return (None, form_el, submit_btns, None)


def _handle_confirm_if_present(client: BrowserClientLike) -> tuple[bool, bool, str | None]:
    """Return `(aborted_for_urplasma, confirm_seen, alert_text)`."""
    try:
        alert = client.driver.switch_to.alert
    except NoAlertPresentException:
        return (False, False, None)
    text = str(alert.text or "")
    if "urplasma" in text.lower():
        alert.dismiss()
        return (True, True, text)
    alert.accept()
    return (False, True, text)


def _read_current_frame_url(client: BrowserClientLike) -> str:
    try:
        raw = client.driver.execute_script("return String(location.href || '');")
        if isinstance(raw, str) and raw:
            return raw
    except (WebDriverException, UnexpectedAlertPresentException):
        pass
    try:
        return str(client.driver.current_url or "")
    except UnexpectedAlertPresentException:
        return ""


def _dispatch_target_click(
    client: BrowserClientLike,
    link_el: WebElementLike | None,
    form_el: WebElementLike | None,
    submit_btns: list[WebElementLike],
) -> None:
    try:
        if link_el is not None:
            try:
                link_el.click()
            except ElementClickInterceptedException:
                client.driver.execute_script("arguments[0].click();", link_el)
        elif submit_btns:
            btn = submit_btns[0]
            try:
                btn.click()
            except ElementClickInterceptedException:
                client.driver.execute_script("arguments[0].click();", btn)
        elif form_el is not None:
            client.driver.execute_script("arguments[0].submit();", form_el)
    except UnexpectedAlertPresentException:
        pass


def _run_matched_explore_target(
    client: BrowserClientLike,
    *,
    page: str,
    href_contains: str | None,
    form_id: str | None,
    fields: Mapping[str, str],
) -> dict[str, object]:
    link_el, form_el, submit_btns, sel_err = _select_live_target(
        client, href_contains=href_contains, form_id=form_id, fields=fields
    )
    if sel_err is not None:
        return {"executed": False, "dry_run": False, "page": page, "message": sel_err}

    begin_page_load("internalAlien")
    call_with_interactive_priority(client._pace)
    nav_token = client._mark_frame_navigation("F_Hauptframe")
    client._switch_frame("F_Hauptframe")
    with page_nav_trigger_scope("internalAlien"):
        _dispatch_target_click(client, link_el, form_el, submit_btns)

    aborted_urplasma, confirm_seen, confirm_text = _handle_confirm_if_present(client)
    if aborted_urplasma:
        red_confirm = redact_text(confirm_text or "")
        return {
            "executed": False,
            "dry_run": False,
            "page": page,
            "confirm_dismissed": True,
            "confirm_text": red_confirm,
            "message": f"Refused: dismissed JS confirm mentioning Urplasma ({red_confirm}).",
        }

    after_html = client._wait_frame_ready("F_Hauptframe", nav_token=nav_token)
    after_url = _read_current_frame_url(client)
    is_fleet_dispatch = bool(
        _FLEET_DISPATCH_RE.search(after_url)
        or _FLEET_DISPATCH_RE.search(after_html)
        or "internalsendfleet" in after_html.lower()
    )
    return {
        "executed": True,
        "dry_run": False,
        "page": page,
        "url": redact_text(after_url),
        "html": redact_text(after_html),
        "page_text": extract_visible_main_text(after_html, max_chars=6000),
        "is_fleet_dispatch": is_fleet_dispatch,
        "confirm_accepted": confirm_seen,
        "confirm_text": redact_text(confirm_text) if confirm_text else None,
        "message": (
            "Arrived at fleet-dispatch page; stopped without further action."
            if is_fleet_dispatch
            else f"Explored {page} successfully."
        ),
    }


def execute_alien_explore_impl(
    client: BrowserClientLike,
    *,
    page: str,
    href_contains: str | None = None,
    form_id: str | None = None,
    fields: Mapping[str, object] | None = None,
    dry_run: bool = True,
) -> dict[str, object]:
    """Open an `internalAlien*` page, list guarded candidates, or execute one safe click/form submit."""
    if page not in ALLOWED_ALIEN_EXPLORE_PAGES:
        return {
            "executed": False,
            "dry_run": dry_run,
            "page": page,
            "message": f"Unsupported alien explore page: {page!r}.",
        }

    str_fields = {str(k): str(v) for k, v in (fields or {}).items()}
    with page_purpose("alien", rank=RANK_PAGE_KIND):
        call_with_interactive_priority(client.ensure_in_game)
        page_html = client.open_alien_page(page, priority="interactive")
        client._switch_frame("F_Hauptframe")
        current_url = _read_current_frame_url(client)
        links, forms, buttons = extract_alien_explore_candidates(
            page_html, href_contains=href_contains, form_id=form_id
        )
        pool = links if href_contains is not None else (forms if form_id is not None else [])
        matched = [item for item in pool if item["matched"]]

        if dry_run:
            return build_explore_dry_run_result(
                page=page,
                url=current_url,
                links=links,
                forms=forms,
                buttons=buttons,
                matched_count=len(matched),
                message=f"[DRY-RUN] Inspected {page}: {len(links)} links, {len(forms)} forms, {len(buttons)} buttons ({len(matched)} matched).",
            )

        if len(matched) != 1:
            return build_explore_dry_run_result(
                page=page,
                url=current_url,
                links=links,
                forms=forms,
                buttons=buttons,
                matched_count=len(matched),
                dry_run=False,
                message=f"Aborted: expected exactly 1 match on {page}, found {len(matched)}.",
            )
        chosen = matched[0]
        if chosen["refused"]:
            return build_explore_dry_run_result(
                page=page,
                url=current_url,
                links=links,
                forms=forms,
                buttons=buttons,
                matched_count=1,
                dry_run=False,
                message=f"Refused: matched candidate blocked ({chosen['refuse_reason']}).",
            )
        return _run_matched_explore_target(
            client, page=page, href_contains=href_contains, form_id=form_id, fields=str_fields
        )


__all__ = [
    "ALLOWED_ALIEN_EXPLORE_PAGES",
    "execute_alien_explore_impl",
]
