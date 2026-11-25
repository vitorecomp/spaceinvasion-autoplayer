"""Step 2 (`internalSendFleet`) flight speed `<select name="speed">` / radio selection helpers."""

from __future__ import annotations

from bs4 import BeautifulSoup
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import Select

from backend.core.standing_save import STANDING_SAVE_SPEED_OPTIONS, normalize_speed_pct
from backend.session.executor._dom import safe_click
from backend.session.executor._protocols import BrowserClientLike


def _parse_option_pct(raw_val: str, raw_txt: str, *, is_radio: bool = False) -> int | None:
    txt = str(raw_txt or "").strip()
    val = str(raw_val or "").strip()
    if txt.endswith("%"):
        try:
            return normalize_speed_pct(txt)
        except ValueError:
            pass
    if val:
        try:
            return normalize_speed_pct(val)
        except ValueError:
            if is_radio and val.isascii() and val.isdigit():
                scaled = int(val) * 10
                if scaled in STANDING_SAVE_SPEED_OPTIONS:
                    return scaled
    return None


def parse_step2_speed_options(send_soup: BeautifulSoup, form_css: str) -> list[int]:
    """Return available descending speed percentages (`100..10`) parsed from Step 2 HTML."""
    found: set[int] = set()
    sel = (send_soup.select_one(f'{form_css} select[name="speed"]') if form_css else None) or send_soup.select_one(
        'select[name="speed"]'
    )
    if sel is not None:
        for opt in sel.find_all("option"):
            pct = _parse_option_pct(str(opt.get("value") or ""), opt.get_text(" ", strip=True))
            if pct is not None:
                found.add(pct)
    if not found:
        radios = (
            send_soup.select(f'{form_css} input[type="radio"][name="speed"]')
            if form_css
            else send_soup.select('input[type="radio"][name="speed"]')
        )
        for rad in radios:
            parent_txt = rad.parent.get_text(" ", strip=True) if rad.parent is not None else ""
            pct = _parse_option_pct(str(rad.get("value") or ""), parent_txt, is_radio=True)
            if pct is not None:
                found.add(pct)
    return sorted(found, reverse=True)


def _select_from_dropdown(client: BrowserClientLike, form_css: str, want: int) -> bool:
    selectors = (f'{form_css} select[name="speed"]', 'select[name="speed"]') if form_css else ('select[name="speed"]',)
    for css in selectors:
        try:
            els = list(client.driver.find_elements(By.CSS_SELECTOR, css))
        except WebDriverException:
            els = []
        for sel_el in els:
            try:
                opts = list(sel_el.find_elements(By.TAG_NAME, "option"))
            except WebDriverException:
                opts = []
            matched_val: str | None = None
            matched_opt = None
            for opt in opts:
                ov = str(opt.get_attribute("value") or "").strip()
                ot = str(opt.text or "").strip()
                if _parse_option_pct(ov, ot) == want:
                    matched_val = ov
                    matched_opt = opt
                    break
            if matched_opt is None:
                continue
            if matched_val is not None:
                try:
                    Select(sel_el).select_by_value(matched_val)  # type: ignore[arg-type]
                    return True
                except WebDriverException:
                    pass
            try:
                safe_click(client, matched_opt)
                return True
            except WebDriverException:
                continue
    return False


def _select_from_radios(client: BrowserClientLike, form_css: str, want: int) -> bool:
    css = f'{form_css} input[type="radio"][name="speed"]' if form_css else 'input[type="radio"][name="speed"]'
    try:
        radios = list(client.driver.find_elements(By.CSS_SELECTOR, css))
    except WebDriverException:
        radios = []
    want_vals = {str(want), str(want // 10)}
    for rad in radios:
        try:
            val = str(rad.get_attribute("value") or "").strip()
            if val not in want_vals:
                continue
            if not rad.is_selected():
                safe_click(client, rad)
            return True
        except WebDriverException:
            continue
    return False


def select_step2_speed_pct(
    client: BrowserClientLike,
    send_soup: BeautifulSoup,
    form_css: str,
    speed_pct: int | None,
) -> tuple[bool, int | None, list[int]]:
    """Select `speed_pct` (`10..100` step 10) in Step 2 `<select name="speed">` (or radio fallback).

    Returns `(ok, selected_pct, available_options)`. When `speed_pct is None`, reads options without clicking.
    """
    avail = parse_step2_speed_options(send_soup, form_css)
    if speed_pct is None:
        default_sel = 100 if 100 in avail else (avail[0] if avail else None)
        return True, default_sel, avail
    try:
        want = normalize_speed_pct(speed_pct)
    except ValueError:
        return False, None, avail
    if want is None:
        return True, (100 if 100 in avail else (avail[0] if avail else None)), avail
    if _select_from_dropdown(client, form_css, want):
        if want not in avail:
            avail = sorted({*avail, want}, reverse=True)
        return True, want, avail
    if _select_from_radios(client, form_css, want):
        if want not in avail:
            avail = sorted({*avail, want}, reverse=True)
        return True, want, avail
    return False, None, avail


__all__ = ["parse_step2_speed_options", "select_step2_speed_pct"]
