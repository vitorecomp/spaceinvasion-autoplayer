"""Low-level Selenium DOM click, input-fill, and planet-select helpers for `exec_ops`."""

from __future__ import annotations

from collections.abc import Callable
import contextlib
from dataclasses import dataclass
import re
from typing import Protocol, cast

from bs4 import BeautifulSoup, Tag
from selenium.common.exceptions import (
    ElementClickInterceptedException,
    NoSuchElementException,
    StaleElementReferenceException,
    WebDriverException,
)
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.remote.webdriver import WebDriver
from selenium.webdriver.remote.webelement import WebElement

from backend.core import catalog
from backend.core.page_timing import begin_page_load, page_nav_trigger_scope
from backend.session.client._frames_focus import click_element_trusted_fast, is_cdp_fast_click_driver
from backend.session.client._protocols import (
    SELENIUM_NAV_ERRORS,
    WebElementLike,
    clear_client_hauptframe_cache,
    is_real_selenium_driver,
)
from backend.session.executor._protocols import BrowserClientLike


class _SupportsExecute(Protocol):
    def execute(self, driver_command: str, params: dict[str, object] | None = None) -> object: ...


def mark_frame_nav(client: BrowserClientLike, frame_id: str = "F_Hauptframe", *, page_kind: str = "") -> str | None:
    if page_kind:
        begin_page_load(page_kind)
    clear_client_hauptframe_cache(client)
    try:
        tok = client._mark_frame_navigation(frame_id)
    except AttributeError:
        return None
    return tok if isinstance(tok, str) else None


def safe_click(client: BrowserClientLike, el: WebElementLike, *, already_scrolled: bool = False) -> None:
    use_fast = is_cdp_fast_click_driver(client.driver)
    if not already_scrolled and not use_fast:
        with contextlib.suppress(*SELENIUM_NAV_ERRORS):
            client.driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", el)
    try:
        click_element_trusted_fast(client.driver, el) if use_fast else el.click()
    except ElementClickInterceptedException:
        client.driver.execute_script("arguments[0].click();", el)


def timed_nav_safe_click(
    client: BrowserClientLike,
    el: WebElementLike,
    *,
    page_kind: str = "",
    clock_fn: Callable[[], float] | None = None,
    already_scrolled: bool = False,
) -> None:
    """Click `el` inside `page_nav_trigger_scope` so submit/link latency lands in `(a)`+`(b)`."""
    with page_nav_trigger_scope(page_kind, clock_fn=clock_fn):
        safe_click(client, el, already_scrolled=already_scrolled)


def click_visible_element(client: BrowserClientLike, el: WebElementLike) -> None:
    """Scroll `el` into view if needed and click it via trusted CDP mouse events or ordinary WebDriver click."""
    if is_cdp_fast_click_driver(client.driver):
        click_element_trusted_fast(client.driver, el)
        return
    with contextlib.suppress(*SELENIUM_NAV_ERRORS):
        client.driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", el)
    el.click()


def hover_element(client: BrowserClientLike, el: WebElementLike) -> None:
    """Move pointer onto `el` via Selenium `ActionChains` (or test-driver hover hook)."""
    if is_real_selenium_driver(client.driver) and isinstance(el, WebElement):
        ActionChains(cast(WebDriver, client.driver)).move_to_element(el).perform()
        return
    with contextlib.suppress(AttributeError, *SELENIUM_NAV_ERRORS):
        cast(_SupportsExecute, client.driver).execute("moveToElement", {"element": el})


def set_text_input_native(el: WebElementLike, value: str) -> None:
    """Type `value` into a visible text input strictly via ordinary WebDriver interactions."""
    with contextlib.suppress(*SELENIUM_NAV_ERRORS):
        el.click()
    el.clear()
    el.send_keys(value)
    with contextlib.suppress(WebDriverException, OSError, RuntimeError, ValueError, TypeError):
        cur_val = el.get_attribute("value")
        if isinstance(cur_val, (str, int, float)) and not isinstance(cur_val, bool) and str(cur_val) != value:
            el.send_keys(f"{Keys.CONTROL}a{Keys.BACKSPACE}")
            el.send_keys(value)


def escape_css_attr(val: str) -> str:
    """Escape backslashes and double quotes for double-quoted CSS attribute selectors."""
    return val.replace("\\", "\\\\").replace('"', '\\"')


def set_text_input_value(client: BrowserClientLike, el: WebElementLike, value: str) -> str:
    el.clear()
    el.send_keys(value)
    with contextlib.suppress(WebDriverException, OSError, RuntimeError, ValueError, TypeError):
        cur_val = el.get_attribute("value")
        if isinstance(cur_val, (str, int, float)) and not isinstance(cur_val, bool):
            if str(cur_val) == value:
                return value
            js_ret = client.driver.execute_script(
                "arguments[0].value = arguments[1]; "
                "arguments[0].dispatchEvent(new Event('input', {bubbles: true})); "
                "arguments[0].dispatchEvent(new Event('keyup', {bubbles: true})); "
                "arguments[0].dispatchEvent(new Event('change', {bubbles: true})); "
                "return String(arguments[0].value || '');",
                el,
                value,
            )
            if isinstance(js_ret, (str, int, float)) and not isinstance(js_ret, bool):
                return str(js_ret)
    return value


def _is_inside_fleet_target_form(select_tag: Tag) -> bool:
    for parent in select_tag.parents:
        if not isinstance(parent, Tag) or parent.name != "form":
            continue
        fname = str(parent.get("name") or "").strip().lower()
        faction = str(parent.get("action") or "").strip().lower()
        if fname == "fleet" or "internalsendfleet" in faction:
            return True
    return False


def find_header_planet_select_tag(soup: BeautifulSoup) -> Tag | None:
    """Return the header `<select name='planet'>` tag, never target selects inside `form[name='fleet']`."""
    fselect_tag = soup.select_one('form[name="fselect"] select[name="planet"]')
    if isinstance(fselect_tag, Tag):
        return fselect_tag
    for candidate in soup.find_all("select", attrs={"name": "planet"}):
        if not isinstance(candidate, Tag) or _is_inside_fleet_target_form(candidate):
            continue
        if any(
            "newplanet=" in str(opt.get("value") or "").lower()
            for opt in candidate.find_all("option")
            if isinstance(opt, Tag)
        ):
            return candidate
    return None


def _extract_chooser_target(soup: BeautifulSoup, target_re: re.Pattern[str]) -> tuple[bool, str | None]:
    chooser = soup.select_one("#planet-chooser")
    if not isinstance(chooser, Tag):
        return False, None
    href_re = re.compile(r"location\.href\s*=\s*(['\"])(.*?)\1", re.IGNORECASE | re.DOTALL)
    for cell in chooser.select("[onclick]"):
        if not isinstance(cell, Tag):
            continue
        onclick_s = str(cell.get("onclick") or "")
        if not target_re.search(onclick_s):
            continue
        m_href = href_re.search(onclick_s)
        url_val = m_href.group(2).strip() if m_href else onclick_s.strip()
        box = soup.select_one('table[onmouseover*="planet-chooser"] .chat_background')
        cell_coords = re.search(r"(\d{1,2}:\d{1,3}:\d{1,2})", cell.get_text(" ", strip=True), re.ASCII)
        box_coords = (
            re.search(r"(\d{1,2}:\d{1,3}:\d{1,2})", box.get_text(" ", strip=True), re.ASCII)
            if isinstance(box, Tag)
            else None
        )
        if cell_coords is not None and box_coords is not None and cell_coords.group(1) == box_coords.group(1):
            return False, None
        return True, url_val
    return False, None


def find_newplanet_switch_target(html: str, planet_id: int) -> tuple[bool, str | None]:
    """Inspect header planet switcher (`fselect` / `#planet-chooser`) via BS4; return `(needs_switch, target_value)`."""
    pid = catalog.safe_optional_int(planet_id, None)
    if pid is None or pid < 0 or pid > catalog.MAX_JSON_SAFE_INT:
        return False, None
    if not html or "newplanet=" not in html.lower():
        return False, None
    soup = BeautifulSoup(html, "html.parser")
    target_re = re.compile(rf"newplanet={pid}(?!\d)", re.IGNORECASE | re.ASCII)
    select_el = find_header_planet_select_tag(soup)
    target_value: str | None = None
    selected_value: str | None = None
    has_newplanet = False
    if select_el is not None:
        for opt in select_el.find_all("option"):
            if not isinstance(opt, Tag):
                continue
            val = str(opt.get("value") or "")
            if "newplanet=" in val.lower():
                has_newplanet = True
            if target_re.search(val):
                target_value = val
            if opt.has_attr("selected"):
                selected_value = val
    if not has_newplanet or target_value is None:
        return _extract_chooser_target(soup, target_re)
    if selected_value is not None and target_re.search(selected_value):
        return False, None
    return True, target_value


def find_header_select_element(client: BrowserClientLike, eff_html: str) -> WebElementLike:
    """Locate the header `<select name='planet'>`, excluding fleet destination selects."""
    low_html = eff_html.lower()
    select_count = low_html.count('name="planet"') + low_html.count("name='planet'")
    if select_count > 1:
        if 'name="fselect"' in low_html or "name='fselect'" in low_html:
            return client.driver.find_element(By.CSS_SELECTOR, 'form[name="fselect"] select[name="planet"]')
        for cand in client.driver.find_elements(By.CSS_SELECTOR, 'select[name="planet"]'):
            opts = cand.find_elements(By.TAG_NAME, "option")
            if any("newplanet=" in str(opt.get_attribute("value") or "").lower() for opt in opts):
                return cand
        raise NoSuchElementException("No header select[name='planet'] with newPlanet options")
    return client.driver.find_element(By.CSS_SELECTOR, 'select[name="planet"]')


_ANY_NEWPLANET_RE = re.compile(r"newplanet=(\d+)", re.IGNORECASE | re.ASCII)


@dataclass(frozen=True)
class OptionScanResult:
    """Scanned `<option>` state for a header planet `<select>` element."""

    chosen_val: str | None
    chosen_opt: WebElementLike | None
    dom_selected_pid: int | None
    dom_has_newplanet: bool
    already_selected: bool
    matched_in_html: bool = False


def scan_planet_options_from_html(
    html: str,
    target_re: re.Pattern[str],
    initial_val: str | None,
) -> OptionScanResult | None:
    """Inspect header `<select>` options from parsed `html` without WebDriver option IPC loops."""
    if not html:
        return None
    soup = BeautifulSoup(html, "html.parser")
    select_tag = find_header_planet_select_tag(soup)
    if select_tag is None:
        return None
    chosen_val = initial_val
    matched_in_html = False
    dom_selected_pid: int | None = None
    dom_has_newplanet = False
    for opt in select_tag.find_all("option"):
        if not isinstance(opt, Tag):
            continue
        val = str(opt.get("value") or "")
        if "newplanet=" in val.lower():
            dom_has_newplanet = True
        is_sel = opt.has_attr("selected")
        if is_sel:
            m_dom = _ANY_NEWPLANET_RE.search(val)
            if m_dom:
                pid_s = m_dom.group(1)
                if pid_s.isascii() and pid_s.isdigit() and len(pid_s) <= 18:
                    dom_selected_pid = int(pid_s)
        if target_re.search(val):
            if is_sel:
                return OptionScanResult(
                    chosen_val=val,
                    chosen_opt=None,
                    dom_selected_pid=dom_selected_pid,
                    dom_has_newplanet=dom_has_newplanet,
                    already_selected=True,
                    matched_in_html=True,
                )
            chosen_val = val
            matched_in_html = True
    return OptionScanResult(
        chosen_val=chosen_val if (matched_in_html or not dom_has_newplanet) else None,
        chosen_opt=None,
        dom_selected_pid=dom_selected_pid,
        dom_has_newplanet=dom_has_newplanet,
        already_selected=False,
        matched_in_html=matched_in_html,
    )


def scan_planet_options(
    select_el: WebElementLike,
    target_re: re.Pattern[str],
    initial_val: str | None,
) -> OptionScanResult:
    """Inspect header `<select>` options via WebDriver and return match + selection state."""
    chosen_val = initial_val
    chosen_opt: WebElementLike | None = None
    dom_selected_pid: int | None = None
    dom_has_newplanet = False
    for opt in select_el.find_elements(By.TAG_NAME, "option"):
        val = str(opt.get_attribute("value") or "")
        if "newplanet=" in val.lower():
            dom_has_newplanet = True
        try:
            raw_sel = opt.is_selected()
            is_sel = isinstance(raw_sel, (bool, int)) and bool(raw_sel)
        except StaleElementReferenceException:
            raise
        except SELENIUM_NAV_ERRORS:
            is_sel = False
        if is_sel:
            m_dom = _ANY_NEWPLANET_RE.search(val)
            if m_dom:
                pid_s = m_dom.group(1)
                if pid_s.isascii() and pid_s.isdigit() and len(pid_s) <= 18:
                    dom_selected_pid = int(pid_s)
        if target_re.search(val):
            if is_sel:
                return OptionScanResult(
                    chosen_val=val,
                    chosen_opt=opt,
                    dom_selected_pid=dom_selected_pid,
                    dom_has_newplanet=dom_has_newplanet,
                    already_selected=True,
                )
            chosen_val = val
            chosen_opt = opt
    return OptionScanResult(
        chosen_val=chosen_val,
        chosen_opt=chosen_opt,
        dom_selected_pid=dom_selected_pid,
        dom_has_newplanet=dom_has_newplanet,
        already_selected=False,
    )


def resolve_chooser_target_cell(
    client: BrowserClientLike,
    target_re: re.Pattern[str],
    *,
    target_pid: int | None = None,
) -> tuple[WebElementLike | None, bool]:
    """Hover header planet chooser and return matching visible cell, or `(None, stale)`."""
    cells: list[WebElementLike] = []
    if target_pid is not None and target_pid > 0:
        with contextlib.suppress(*SELENIUM_NAV_ERRORS):
            cells = list(
                client.driver.find_elements(
                    By.CSS_SELECTOR, f"#planet-chooser td[onclick*='newPlanet={int(target_pid)}']"
                )
            )
    if not cells:
        cells = list(client.driver.find_elements(By.CSS_SELECTOR, "#planet-chooser td[onclick]"))
    matching: list[WebElementLike] = []
    for cell in cells:
        try:
            onclick_s = str(cell.get_attribute("onclick") or "")
        except StaleElementReferenceException:
            return None, True
        except SELENIUM_NAV_ERRORS:
            continue
        if target_re.search(onclick_s):
            matching.append(cell)
    if not matching:
        return None, False
    triggers = client.driver.find_elements(
        By.CSS_SELECTOR, 'table[onmouseover*="planet-chooser"] .chat_background'
    ) or client.driver.find_elements(By.CSS_SELECTOR, 'table[onmouseover*="planet-chooser"]')
    try:
        if triggers:
            hover_element(client, triggers[0])
        preferred = matching if len(matching) == 1 else ([c for c in matching if str(c.text or "").strip()] or matching)
        target_cell = preferred[0]
        return (target_cell, False) if target_cell.is_displayed() else (None, False)
    except StaleElementReferenceException:
        return None, True
    except SELENIUM_NAV_ERRORS:
        return None, False
