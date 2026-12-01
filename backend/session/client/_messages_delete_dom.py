"""DOM query, HTML row-checkbox extraction, and form-control locators for batched message deletion."""

from __future__ import annotations

from collections.abc import Callable, Sequence
import contextlib
import re

from bs4 import BeautifulSoup, Tag
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import Select

from backend.parsing.inbox import is_confirmed_messages_page_html, parse_inbox_messages_html
from backend.session.auth import SpaceInvasionAuthError, detect_antibot_challenge
from backend.session.client._messages_dom import click_with_scroll_retry, first_visible_element, scroll_into_view
from backend.session.client._protocols import (
    SELENIUM_NAV_ERRORS,
    WebDriverLike,
    WebElementLike,
    is_real_selenium_driver,
)
from backend.session.limiter import is_server_rate_limit_html

_CHECK_ID_RE = re.compile(r"(?:^check[_-]|(?:del|delete|msg|message|id)\[)(\d{1,20})", re.IGNORECASE | re.ASCII)
_SELECT_ALL_TOKENS: tuple[str, ...] = (
    "checktop",
    "js-msg-all",
    "allmessages",
    "checkall",
    "selectall",
    "markall",
    "toggleall",
    "all_msg",
    "setall",
)


def is_select_all_fields(
    *,
    name: str = "",
    elem_id: str = "",
    css_class: str = "",
    onclick: str = "",
    onchange: str = "",
    title: str = "",
) -> bool:
    """Return True when HTML/DOM attributes identify a `select all` checkbox control."""
    nm = name.strip().lower()
    cid = elem_id.strip().lower()
    if nm in ("check", "checktop") or cid in ("check", "checktop"):
        return True
    for txt in (nm, cid, css_class.lower(), onclick.lower(), onchange.lower(), title.lower()):
        if txt and any(tok in txt for tok in _SELECT_ALL_TOKENS):
            return True
    return False


def is_select_all_el(cb: WebElementLike, *, known_name: str | None = None) -> bool:
    """Return True when a Selenium checkbox element is a `select all` control."""
    nm = known_name if known_name is not None else str(cb.get_attribute("name") or "")
    cid = str(cb.get_attribute("id") or "")
    cls = str(cb.get_attribute("class") or "")
    onclick = str(cb.get_attribute("onclick") or "")
    onchange = str(cb.get_attribute("onchange") or "")
    title = str(cb.get_attribute("title") or "")
    return is_select_all_fields(
        name=nm,
        elem_id=cid,
        css_class=cls,
        onclick=onclick,
        onchange=onchange,
        title=title,
    )


def extract_msg_id_fields(*, name: str = "", elem_id: str = "", value: str = "") -> str:
    """Extract numeric SpaceInvasion `server_msg_id` from checkbox attributes."""
    for raw in (name.strip(), elem_id.strip()):
        m = _CHECK_ID_RE.search(raw)
        if m:
            return m.group(1)
    val = value.strip()
    if val.isascii() and val.isdigit() and val not in ("0", "1"):
        return val
    return ""


def checkbox_msg_id(cb: WebElementLike, *, known_name: str | None = None) -> str:
    """Extract numeric SpaceInvasion `server_msg_id` from a Selenium checkbox element."""
    nm = known_name if known_name is not None else str(cb.get_attribute("name") or "")
    for raw in (nm.strip(), str(cb.get_attribute("id") or "").strip()):
        m = _CHECK_ID_RE.search(raw)
        if m:
            return m.group(1)
    val = str(cb.get_attribute("value") or "").strip()
    return extract_msg_id_fields(name="", elem_id="", value=val)


def _bs4_attr_str(tag: Tag, attr: str) -> str:
    val = tag.get(attr)
    if isinstance(val, (list, tuple)):
        return " ".join(str(x) for x in val).strip()
    return str(val or "").strip()


def collect_html_row_checkboxes(html: str) -> list[tuple[str, str]]:
    """Extract ordered `(name_attr, server_msg_id)` pairs for row checkboxes in HTML."""
    if not html or "checkbox" not in html.lower():
        return []
    soup = BeautifulSoup(html, "html.parser")
    scope: Tag | BeautifulSoup = soup.find("form", attrs={"name": "messages"}) or soup
    out: list[tuple[str, str]] = []
    for inp in scope.find_all("input"):
        if _bs4_attr_str(inp, "type").lower() != "checkbox":
            continue
        nm = _bs4_attr_str(inp, "name")
        cid = _bs4_attr_str(inp, "id")
        if is_select_all_fields(
            name=nm,
            elem_id=cid,
            css_class=_bs4_attr_str(inp, "class"),
            onclick=_bs4_attr_str(inp, "onclick"),
            onchange=_bs4_attr_str(inp, "onchange"),
            title=_bs4_attr_str(inp, "title"),
        ):
            continue
        mid = extract_msg_id_fields(name=nm, elem_id=cid, value=_bs4_attr_str(inp, "value"))
        out.append((nm, mid))
    return out


def find_messages_form(driver: WebDriverLike) -> WebElementLike | None:
    """Locate the visible SpaceInvasion messages `<form>` element."""
    form = first_visible_element(driver, 'form[name="messages"]')
    if form is not None:
        return form
    try:
        forms = driver.find_elements(By.TAG_NAME, "form")
    except SELENIUM_NAV_ERRORS:
        return None
    for cand in forms:
        try:
            if cand.find_elements(
                By.CSS_SELECTOR, 'select[name="todo_top"], select[name="todo"], input[name^="check_"]'
            ):
                return cand
        except SELENIUM_NAV_ERRORS:
            continue
    return None


def _select_deleted_option_in_el(driver: WebDriverLike, sel_el: WebElementLike) -> tuple[bool, str]:
    scroll_into_view(driver, sel_el)
    try:
        selector = Select(sel_el)  # type: ignore[arg-type]
        for opt in selector.options:
            val = str(opt.get_attribute("value") or "").strip().upper()
            if val in ("DELETED", "DELETE", "DEL"):
                selector.select_by_value(str(opt.get_attribute("value") or ""))
                return True, ""
        for opt in selector.options:
            val = str(opt.get_attribute("value") or "").strip().upper()
            txt = str(opt.text or "").strip().lower()
            if "ALL" in val or "all " in txt or "alle " in txt:
                continue
            if any(tok in txt for tok in ("delete marked", "markierte löschen", "markierte loeschen", "delete")):
                opt.click()
                return True, ""
    except SELENIUM_NAV_ERRORS as exc:
        return False, f"messages: failed to select delete option ({type(exc).__name__})"
    return False, "messages: delete option not found in dropdown"


def select_delete_marked_option(driver: WebDriverLike, form: WebElementLike) -> tuple[bool, bool, str]:
    """Select the `DELETED` action option in visible form dropdowns (never `ALLDELETED`)."""
    named: Sequence[WebElementLike] = ()
    with contextlib.suppress(*SELENIUM_NAV_ERRORS):
        named = form.find_elements(By.CSS_SELECTOR, 'select[name="todo_top"], select[name="todo"]')
    targets: list[WebElementLike] = []
    for cand in named:
        with contextlib.suppress(*SELENIUM_NAV_ERRORS):
            if cand.is_displayed() and cand not in targets:
                targets.append(cand)
    if not targets:
        with contextlib.suppress(*SELENIUM_NAV_ERRORS):
            for cand in form.find_elements(By.CSS_SELECTOR, "select"):
                with contextlib.suppress(*SELENIUM_NAV_ERRORS):
                    if cand.is_displayed():
                        targets.append(cand)
                        break
    if not targets:
        return False, False, "messages: delete action dropdown not visible"
    prefer_top = False
    for sel_el in targets:
        ok, warn = _select_deleted_option_in_el(driver, sel_el)
        if not ok:
            return False, False, warn
        with contextlib.suppress(*SELENIUM_NAV_ERRORS):
            if str(sel_el.get_attribute("name") or "").strip() == "todo_top":
                prefer_top = True
    return True, prefer_top, ""


def find_visible_select_all(
    scope: WebDriverLike | WebElementLike,
    preferred: WebElementLike | None = None,
) -> WebElementLike | None:
    """Locate the visible `checkTop`/`#check` select-all checkbox inside `scope`."""
    if preferred is not None:
        with contextlib.suppress(*SELENIUM_NAV_ERRORS):
            pname = str(preferred.get_attribute("name") or "").strip()
            pid = str(preferred.get_attribute("id") or "").strip()
            if pname:
                hit = first_visible_element(scope, f'input[type="checkbox"][name="{pname}"]')
                if hit is not None:
                    return hit
            if pid == "check":
                hit = first_visible_element(scope, "input#check", 'form[name="messages"] input#check')
                if hit is not None:
                    return hit
            if preferred.is_displayed():
                return preferred
    return first_visible_element(
        scope,
        'input[name="checkTop"]',
        "input.js-msg-all-top",
        "input.js-msg-all",
        'input[name="check"]',
        "input#check",
    )


def make_checkbox_finder(
    form: WebElementLike,
    driver: WebDriverLike,
    fallback_cb: WebElementLike,
    cb_name: str,
) -> Callable[[], WebElementLike | None]:
    """Return a finder using `fallback_cb` initially and re-querying only on stale retry."""
    used_initial = False

    def _find() -> WebElementLike | None:
        nonlocal used_initial
        if not used_initial:
            used_initial = True
            return fallback_cb
        if cb_name:
            found = first_visible_element(form, f'input[type="checkbox"][name="{cb_name}"]')
            if found is not None:
                return found
            found = first_visible_element(driver, f'input[type="checkbox"][name="{cb_name}"]')
            if found is not None:
                return found
        return fallback_cb

    return _find


def make_select_all_finder(
    form: WebElementLike,
    select_all_cb: WebElementLike,
) -> Callable[[], WebElementLike | None]:
    """Return a finder using `select_all_cb` initially and re-querying only on stale retry."""
    used_initial = False

    def _find() -> WebElementLike | None:
        nonlocal used_initial
        if not used_initial:
            used_initial = True
            return select_all_cb
        return find_visible_select_all(form, select_all_cb)

    return _find


def pick_preferred_select_all(candidates: Sequence[WebElementLike]) -> WebElementLike | None:
    """Prefer top `checkTop` / `.js-msg-all` controls over legacy bottom select-all."""
    if not candidates:
        return None
    for cand in candidates:
        with contextlib.suppress(*SELENIUM_NAV_ERRORS):
            nm = str(cand.get_attribute("name") or "").strip().lower()
            cls = str(cand.get_attribute("class") or "").lower()
            if nm == "checktop" or "js-msg-all" in cls:
                return cand
    return candidates[0]


def has_visible_row_checkbox(form: WebElementLike, html_rows: Sequence[tuple[str, str]]) -> bool:
    """Confirm at least one displayed row checkbox exists using minimal Selenium calls."""
    if first_visible_element(form, 'input[name^="check_"]') is not None:
        return True
    first_html_name = next((nm for nm, _mid in html_rows if nm), "")
    if first_html_name:
        if first_visible_element(form, f'input[type="checkbox"][name="{first_html_name}"]') is not None:
            return True
    try:
        cbs = list(form.find_elements(By.CSS_SELECTOR, 'input[type="checkbox"]'))
    except SELENIUM_NAV_ERRORS:
        return False
    for cb in cbs:
        with contextlib.suppress(*SELENIUM_NAV_ERRORS):
            nm = str(cb.get_attribute("name") or "").strip()
            if cb.is_displayed() and not is_select_all_el(cb, known_name=nm):
                return True
    return False


def find_visible_submit(scope: WebElementLike | WebDriverLike, *, prefer_top: bool = False) -> WebElementLike | None:
    """Locate the visible, enabled delete form submit button (`todoTopGo` preferred when top select used)."""
    if prefer_top:
        with contextlib.suppress(*SELENIUM_NAV_ERRORS):
            for btn in scope.find_elements(By.CSS_SELECTOR, 'input[name="todoTopGo"], button[name="todoTopGo"]'):
                with contextlib.suppress(*SELENIUM_NAV_ERRORS):
                    if btn.is_displayed() and btn.is_enabled():
                        return btn
    with contextlib.suppress(*SELENIUM_NAV_ERRORS):
        for btn in scope.find_elements(By.CSS_SELECTOR, 'input[type="submit"], button[type="submit"], button'):
            with contextlib.suppress(*SELENIUM_NAV_ERRORS):
                if btn.is_displayed() and btn.is_enabled():
                    return btn
    return None


def post_delete_rows_changed(
    current_html: str,
    post_html: str,
    *,
    checked_ids: Sequence[str],
    clean_ids: set[str],
) -> bool:
    """Return True when at least one targeted message row is actually absent from `post_html`."""
    target_sids = set(checked_ids) | set(clean_ids)
    if not target_sids:
        target_sids = {sid for _, sid in collect_html_row_checkboxes(current_html) if sid}
    if not target_sids:
        return False
    post_sids = {sid for _, sid in collect_html_row_checkboxes(post_html) if sid} | {
        str(m.server_msg_id).strip() for m in parse_inbox_messages_html(post_html) if m.server_msg_id
    }
    return any(sid not in post_sids for sid in target_sids)


def is_frame_wait_timeout_auth_error(exc: SpaceInvasionAuthError) -> bool:
    """Return True when `SpaceInvasionAuthError` was raised solely for a frame-wait timeout."""
    return "timed out waiting for frame" in str(exc).lower()


def verify_live_select_all_rows(
    driver: WebDriverLike,
    form: WebElementLike,
    html_rows: Sequence[tuple[str, str]],
) -> str:
    """Confirm a live `checkTop`/select-all click checked row boxes, falling back to `#check` if unbound."""
    if not is_real_selenium_driver(driver) or not html_rows or not (first_nm := html_rows[0][0]):
        return ""
    first_row = first_visible_element(form, f'input[type="checkbox"][name="{first_nm}"]')
    if first_row is None or first_row.is_selected():
        return ""
    bot_cb = first_visible_element(form, "input#check", 'input[name="check"]')
    if bot_cb is not None and not bot_cb.is_selected():
        click_with_scroll_retry(driver, make_select_all_finder(form, bot_cb), label="messages:check_all")
    return "" if first_row.is_selected() else "messages: select_all did not check row checkboxes"


def verify_post_delete_fallback_html(
    current_html: str,
    fb_html: str,
    *,
    checked_ids: Sequence[str],
    clean_ids: set[str],
    timeout_exc: SpaceInvasionAuthError | None,
) -> tuple[bool, str, tuple[str, ...]]:
    """Confirm post-timeout delete fallback only on verified `internalMessages` HTML with vanished rows."""
    if (
        is_server_rate_limit_html(fb_html)
        or detect_antibot_challenge(200, fb_html) is not None
        or not is_confirmed_messages_page_html(fb_html)
    ):
        if timeout_exc is not None and ("bitmeup-login" in fb_html.lower() or "sip-tab-universe" in fb_html.lower()):
            raise timeout_exc
        return (False, fb_html, ("messages: post-delete wait timed out outside internalMessages",))
    if post_delete_rows_changed(current_html, fb_html, checked_ids=checked_ids, clean_ids=clean_ids):
        return (True, fb_html, ())
    return (False, fb_html, ("messages: post-delete wait timed out with unchanged rows",))
