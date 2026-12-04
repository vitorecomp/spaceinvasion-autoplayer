"""DOM state inspection and launch-confirmation polling for 2D Galaxy quick-spy."""

from __future__ import annotations

from collections.abc import Mapping
import contextlib
from dataclasses import dataclass
import re
from typing import Final

from selenium.webdriver.common.by import By

from backend.core.bounded_poll import run_bounded_poll
from backend.session.client._protocols import (
    SELENIUM_NAV_ERRORS,
    WebDriverLike,
    WebElementLike,
    client_monotonic,
    client_sleep,
)
from backend.session.client.guards import PageGuardChecker
from backend.session.limiter import RateLimitError

_SLOTS_RE = re.compile(r"(\d+)\s*/\s*(\d+)")
_INT_RE = re.compile(r"\d[\d.,]*")

# Strictly read-only inspector for 2D Galaxy quick-spy polling (zero clicks/mutations/dispatch).
_INSPECT_SPY_DOM_JS: Final[str] = (
    "function isVis(el) {"
    "  if (!el) return false;"
    "  var cur = el;"
    "  while (cur && cur.nodeType === 1) {"
    "    var st = window.getComputedStyle ? window.getComputedStyle(cur) : cur.style;"
    "    if (st && (st.display === 'none' || st.visibility === 'hidden' || st.visibility === 'collapse')) return false;"
    "    if (cur.hidden) return false;"
    "    cur = cur.parentElement;"
    "  }"
    "  var r = el.getBoundingClientRect ? el.getBoundingClientRect() : null;"
    "  if (r && r.width === 0 && r.height === 0) {"
    "    var cr = el.getClientRects ? el.getClientRects() : null;"
    "    if (!cr || cr.length === 0) return false;"
    "  }"
    "  return true;"
    "}"
    "function firstVis(sel) {"
    "  var list = document.querySelectorAll(sel);"
    "  for (var i = 0; i < list.length; i++) { if (isVis(list[i])) return list[i]; }"
    "  return null;"
    "}"
    "function txtOf(el) {"
    "  if (!el) return '';"
    "  var raw = (typeof el.innerText === 'string' && el.innerText !== '') ? el.innerText : (el.textContent || '');"
    "  return String(raw).trim();"
    "}"
    "var pvErr = firstVis('#pageview-error');"
    "var pvAmt = pvErr ? txtOf(firstVis('#pageview-amount')) : '';"
    "var errTxt = '';"
    "if (firstVis('#message-error')) { errTxt = txtOf(document.querySelector('#message-error-text')); }"
    "if (!errTxt && firstVis('#message-error-mobile')) {"
    "  errTxt = txtOf(document.querySelector('#message-error-text-mobile'));"
    "}"
    "return {"
    "  _ok: true,"
    "  pageview_throttled: Boolean(pvErr && pvAmt),"
    "  error_text: errTxt,"
    "  slots_text: txtOf(document.querySelector('#planet-slots')),"
    "  ships_text: txtOf(document.querySelector('#flight-spy-ships')),"
    "  spy_visible: Boolean(firstVis('#flight-spy')),"
    "  ms_visible: Boolean(firstVis('#message-fleetstart, #message-fleetstart-mobile')),"
    "  ms2_visible: Boolean(firstVis('#message-fleetstart-2, #message-fleetstart-2-mobile')),"
    "  target_coords_text: txtOf(firstVis('#target-coords, #target-coords-mobile'))"
    "};"
)


@dataclass(frozen=True)
class SpyDomSnapshot:
    """Snapshot of visible 2D Galaxy slots, probes, and fleet banners before/after clicking spy."""

    slots: tuple[int, int] | None
    ships: int | None
    spy_visible: bool
    ms_visible: bool
    ms2_visible: bool
    target_coords_text: str
    pageview_throttled: bool = False
    error_text: str = ""


def _parse_slots_text(text: str) -> tuple[int, int] | None:
    m = _SLOTS_RE.search(text or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def _parse_int_text(text: str) -> int | None:
    m = _INT_RE.search(text or "")
    if not m:
        return None
    digits = re.sub(r"[^\d]", "", m.group(0))
    return int(digits) if digits else None


def first_displayed(driver: WebDriverLike, css: str) -> WebElementLike | None:
    """Return the first displayed element matching `css` via WebDriver, or `None`."""
    try:
        for el in driver.find_elements(By.CSS_SELECTOR, css):
            with contextlib.suppress(*SELENIUM_NAV_ERRORS):
                if el.is_displayed():
                    return el
    except SELENIUM_NAV_ERRORS:
        return None
    return None


def read_visible_text(driver: WebDriverLike, css: str) -> str:
    """Return stripped `.text` of the first displayed element matching `css`."""
    el = first_displayed(driver, css)
    if el is None:
        return ""
    with contextlib.suppress(*SELENIUM_NAV_ERRORS):
        return str(el.text or "").strip()
    return ""


def _read_planet_slots(driver: WebDriverLike) -> tuple[int, int] | None:
    try:
        els = driver.find_elements(By.CSS_SELECTOR, "#planet-slots")
    except SELENIUM_NAV_ERRORS:
        return None
    for el in els:
        with contextlib.suppress(*SELENIUM_NAV_ERRORS):
            parsed = _parse_slots_text(str(el.text or ""))
            if parsed is not None:
                return parsed
    return None


def _read_spy_ships(driver: WebDriverLike) -> int | None:
    try:
        els = driver.find_elements(By.CSS_SELECTOR, "#flight-spy-ships")
    except SELENIUM_NAV_ERRORS:
        return None
    for el in els:
        with contextlib.suppress(*SELENIUM_NAV_ERRORS):
            val = _parse_int_text(str(el.text or ""))
            if val is not None:
                return val
    return None


def _read_visible_error(driver: WebDriverLike) -> str:
    if first_displayed(driver, "#message-error") is not None:
        els = driver.find_elements(By.CSS_SELECTOR, "#message-error-text")
        if els:
            with contextlib.suppress(*SELENIUM_NAV_ERRORS):
                txt = str(els[0].text or "").strip()
                if txt:
                    return txt
    if first_displayed(driver, "#message-error-mobile") is not None:
        els = driver.find_elements(By.CSS_SELECTOR, "#message-error-text-mobile")
        if els:
            with contextlib.suppress(*SELENIUM_NAV_ERRORS):
                txt = str(els[0].text or "").strip()
                if txt:
                    return txt
    return ""


def capture_spy_dom_snapshot(driver: WebDriverLike) -> SpyDomSnapshot:
    """Capture visible `#planet-slots`, `#flight-spy-ships`, errors, and banners (1 JS call or Selenium fallback)."""
    with contextlib.suppress(*SELENIUM_NAV_ERRORS, AttributeError, TypeError, ValueError):
        raw = driver.execute_script(_INSPECT_SPY_DOM_JS)
        if isinstance(raw, Mapping) and raw.get("_ok") is True:
            return SpyDomSnapshot(
                slots=_parse_slots_text(str(raw.get("slots_text") or "")),
                ships=_parse_int_text(str(raw.get("ships_text") or "")),
                spy_visible=bool(raw.get("spy_visible", False)),
                ms_visible=bool(raw.get("ms_visible", False)),
                ms2_visible=bool(raw.get("ms2_visible", False)),
                target_coords_text=str(raw.get("target_coords_text") or "").strip(),
                pageview_throttled=bool(raw.get("pageview_throttled", False)),
                error_text=str(raw.get("error_text") or "").strip(),
            )
    pv_throttled = first_displayed(driver, "#pageview-error") is not None and bool(
        read_visible_text(driver, "#pageview-amount")
    )
    return SpyDomSnapshot(
        slots=_read_planet_slots(driver),
        ships=_read_spy_ships(driver),
        spy_visible=first_displayed(driver, "#flight-spy") is not None,
        ms_visible=first_displayed(driver, "#message-fleetstart, #message-fleetstart-mobile") is not None,
        ms2_visible=first_displayed(driver, "#message-fleetstart-2, #message-fleetstart-2-mobile") is not None,
        target_coords_text=read_visible_text(driver, "#target-coords, #target-coords-mobile"),
        pageview_throttled=pv_throttled,
        error_text=_read_visible_error(driver),
    )


def has_2d_galaxy_dom(driver: WebDriverLike, html: str) -> bool:
    """Return `True` when 2D Galaxy controls (`#flight-spy`, `#galaxy-bar`, `.planet-hit`) exist."""
    low = (html or "").lower()
    if any(
        tok in low for tok in ('id="flight-spy"', "id='flight-spy'", 'id="galaxy-bar"', "id='galaxy-bar'", "planet-hit")
    ):
        return True
    try:
        return bool(driver.find_elements(By.CSS_SELECTOR, "#flight-spy, #galaxy-bar, .planet-hit"))
    except SELENIUM_NAV_ERRORS:
        return False


def is_non_2d_galaxy_page(url: str, html: str, driver: WebDriverLike) -> bool:
    """Return `True` when `F_Hauptframe` is already on a legacy/non-2D `internalGalaxy` page."""
    if has_2d_galaxy_dom(driver, html):
        return False
    low_u = (url or "").lower()
    low_h = (html or "").lower()
    return (
        "internalgalaxy" in low_u or 'action="internalgalaxy"' in low_h or ("p_galaxy" in low_h and "<table" in low_h)
    )


def poll_spy_dom_outcome(
    driver: WebDriverLike,
    guards: PageGuardChecker,
    *,
    timeout_s: float,
    before: SpyDomSnapshot,
    qty: int,
) -> dict[str, object]:
    """Poll visible 2D Galaxy DOM after clicking the spy icon until confirmed, errored, or timed out."""

    def _step() -> tuple[bool, dict[str, object] | None]:
        after = capture_spy_dom_snapshot(driver)
        if after.pageview_throttled:
            guards.check_page_guards(driver.page_source or "")
            raise RateLimitError(
                "SpaceInvasion 2D Galaxy AJAX per-minute page-view throttle hit.",
                server_throttle=True,
            )
        if after.error_text:
            return True, {"supported": True, "submitted": True, "started": False, "error": after.error_text}
        slots_inc = before.slots is not None and after.slots is not None and after.slots[0] > before.slots[0]
        ships_dec = before.ships is not None and after.ships is not None and after.ships < before.ships
        banner_ok = (after.ms_visible and (not before.ms_visible or slots_inc or ships_dec)) or (
            after.ms2_visible
            and (
                not before.ms2_visible
                or after.target_coords_text != before.target_coords_text
                or slots_inc
                or ships_dec
            )
        )
        hidden_complete = (
            before.spy_visible
            and not after.spy_visible
            and (
                slots_inc
                or ships_dec
                or after.ms_visible
                or after.ms2_visible
                or (before.ships is not None and before.ships <= qty)
            )
        )
        if slots_inc or ships_dec or banner_ok or hidden_complete:
            out: dict[str, object] = {"supported": True, "submitted": True, "started": True, "error": ""}
            if after.slots is not None:
                out["slots_used"] = after.slots[0]
                out["slots_max"] = after.slots[1]
            if after.ships is not None:
                out["remaining_probes"] = after.ships
            return True, out
        return False, None

    res, timed_out = run_bounded_poll(
        _step,
        timeout_s=min(4.5, max(0.5, timeout_s * 0.4)),
        poll_s=0.05,
        max_timeout_s=4.5,
        wait_label="galaxy.poll_spy_dom",
        clock_fn=client_monotonic,
        sleep_fn=client_sleep,
        emit_timeout_event=True,
    )
    if not timed_out and res is not None:
        return res
    return {
        "supported": True,
        "submitted": True,
        "started": False,
        "error": "2D Galaxy spy launch could not be confirmed in visible DOM after click.",
    }
