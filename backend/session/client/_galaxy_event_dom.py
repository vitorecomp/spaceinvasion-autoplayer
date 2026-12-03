"""Read-only single-JS-call DOM inspector (with Selenium fallback) for 2D Galaxy `#flight-event`."""

from __future__ import annotations

from collections.abc import Mapping
import contextlib
from dataclasses import dataclass
import json
import re
from typing import Final

from selenium.webdriver.common.by import By

from backend.core.coercion import coerce_int
from backend.parsing.galaxy import extract_galaxy_system_coords, parse_galaxy_system_html
from backend.session.client._galaxy_spy_poll import (
    _read_planet_slots,
    _read_visible_error,
    first_displayed,
    read_visible_text,
)
from backend.session.client._protocols import SELENIUM_NAV_ERRORS, WebDriverLike

_SLOTS_RE = re.compile(r"(\d+)\s*/\s*(\d+)")
_INT_RE = re.compile(r"\d[\d.,]*")
_EVENT_IMG_RE = re.compile(r"/img/planet/planet_7\d+_small\.gif", re.IGNORECASE)
_JSON_EL_NONEMPTY_RE = re.compile(r"""id\s*=\s*["']json-element["'][^>]*>\s*\{""", re.IGNORECASE)

# Strictly read-only DOM inspector: zero clicks, zero DOM writes, zero event dispatches.
_INSPECT_EVENT_DOM_JS: Final[str] = (
    "var pos = Number(arguments[0] || 0);"
    "var wantMeta = Boolean(arguments[1]);"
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
    "var evEl = firstVis('#flight-event');"
    "var out = {"
    "  _ok: true,"
    "  pageview_throttled: Boolean(pvErr && pvAmt),"
    "  error_text: errTxt,"
    "  slots_text: txtOf(document.querySelector('#planet-slots')),"
    "  ships_text: txtOf(document.querySelector('#flight-event-ships')),"
    "  event_visible: Boolean(evEl),"
    "  ms_visible: Boolean(firstVis('#message-fleetstart, #message-fleetstart-mobile')),"
    "  ms2_visible: Boolean(firstVis('#message-fleetstart-2, #message-fleetstart-2-mobile')),"
    "  target_coords_text: txtOf(firstVis('#target-coords, #target-coords-mobile'))"
    "};"
    "if (wantMeta) {"
    "  out.origin_coords = txtOf(firstVis('#planet-coords'));"
    "  var galEl = document.querySelector('#fa-gal');"
    "  var sunEl = document.querySelector('#fa-sun');"
    "  out.fa_gal = galEl ? String(galEl.value || '') : null;"
    "  out.fa_sun = sunEl ? String(sunEl.value || '') : null;"
    "  var lbl = '';"
    "  var btnEl = firstVis('#flight-event span.fa-space-shuttle');"
    "  if (btnEl) lbl = String(btnEl.getAttribute('title') || btnEl.getAttribute('data-original-title') || '').trim();"
    "  if (!lbl && evEl) lbl = String(evEl.getAttribute('title') || evEl.getAttribute('data-original-title') || '').trim();"
    "  if (!lbl && evEl) {"
    "    var evTxt = txtOf(evEl);"
    "    lbl = evTxt ? evTxt.split(/\\r?\\n/)[0].trim().slice(0, 80) : '';"
    "  }"
    "  out.event_label = lbl;"
    "}"
    "if (pos > 0) {"
    "  var planets = null;"
    "  if (window.si && window.si.result && window.si.result.planets && typeof window.si.result.planets === 'object') {"
    "    planets = window.si.result.planets;"
    "  } else {"
    "    var jEl = document.querySelector('#json-element');"
    "    if (jEl) {"
    "      var jRaw = String(jEl.value || jEl.textContent || '').trim();"
    "      if (jRaw && jRaw.charAt(0) === '{') {"
    "        try {"
    "          var parsed = JSON.parse(jRaw);"
    "          if (parsed && parsed.planets && typeof parsed.planets === 'object') planets = parsed.planets;"
    "        } catch (_e) {}"
    "      }"
    "    }"
    "  }"
    "  if (planets) {"
    "    out.json_present = true;"
    "    var row = null;"
    "    if (Array.isArray(planets)) {"
    "      var cand = planets[pos - 1];"
    "      if (cand && typeof cand === 'object' && (!cand.position || Number(cand.position) === pos)) {"
    "        row = cand;"
    "      } else {"
    "        for (var ai = 0; ai < planets.length; ai++) {"
    "          var ait = planets[ai];"
    "          if (ait && typeof ait === 'object' && Number(ait.position || (ai + 1)) === pos) { row = ait; break; }"
    "        }"
    "      }"
    "    } else {"
    "      row = planets[String(pos)];"
    "      if (!row || typeof row !== 'object') {"
    "        var ks = Object.keys(planets);"
    "        for (var j = 0; j < ks.length; j++) {"
    "          var it = planets[ks[j]];"
    "          if (it && typeof it === 'object' && Number(it.position || 0) === pos) { row = it; break; }"
    "        }"
    "      }"
    "    }"
    "    if (row && typeof row === 'object') {"
    "      var img = String(row.image || row.img || '');"
    "      out.is_event_planet = Boolean(row.isEventPlanet || row.is_event_planet || /\\/img\\/planet\\/planet_7\\d+_small\\.gif/i.test(img));"
    "      var pid = Number(row.id || 0);"
    "      out.planet_id = (pid > 0 && isFinite(pid)) ? pid : null;"
    "    } else {"
    "      out.is_event_planet = false;"
    "      out.planet_id = null;"
    "    }"
    "  } else {"
    "    out.json_present = false;"
    "    out.is_event_planet = false;"
    "    out.planet_id = null;"
    "  }"
    "}"
    "return out;"
)


@dataclass(frozen=True)
class EventDomSnapshot:
    """Read-only snapshot of 2D Galaxy `#flight-event` visibility, counters, banners, and slot metadata."""

    slots: tuple[int, int] | None
    ships: int | None
    event_visible: bool
    ms_visible: bool
    ms2_visible: bool
    target_coords_text: str
    pageview_throttled: bool = False
    error_text: str = ""
    json_present: bool = False
    is_event_planet: bool = False
    planet_id: int | None = None
    origin_coords: str = ""
    fa_gal: int | None = None
    fa_sun: int | None = None
    event_label: str = ""


def _parse_slots_text(text: str) -> tuple[int, int] | None:
    m = _SLOTS_RE.search(text or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def _parse_int_text(text: str) -> int | None:
    m = _INT_RE.search(text or "")
    if not m:
        return None
    digits = re.sub(r"[^\d]", "", m.group(0))
    return int(digits) if digits else None


def html_has_fresh_system_json(html: str, galaxy: int, system: int) -> bool:
    """Return True when `html` already holds non-empty `#json-element` JSON matching `(galaxy, system)`."""
    if not html or galaxy <= 0 or system <= 0:
        return False
    if _JSON_EL_NONEMPTY_RE.search(html) is None:
        return False
    return extract_galaxy_system_coords(html, default=(0, 0)) == (galaxy, system)


def read_event_ships_selenium(driver: WebDriverLike) -> int | None:
    """Read `#flight-event-ships` probe count via Selenium fallback."""
    try:
        els = driver.find_elements(By.CSS_SELECTOR, "#flight-event-ships")
    except SELENIUM_NAV_ERRORS:
        return None
    for el in els:
        with contextlib.suppress(*SELENIUM_NAV_ERRORS):
            val = _parse_int_text(str(el.text or ""))
            if val is not None:
                return val
    return None


def read_event_label_selenium(driver: WebDriverLike) -> str:
    """Read visible `#flight-event` tooltip or label via Selenium fallback."""
    for css in ("#flight-event span.fa-space-shuttle", "#flight-event"):
        el = first_displayed(driver, css)
        if el is None:
            continue
        with contextlib.suppress(*SELENIUM_NAV_ERRORS):
            title = str(el.get_attribute("title") or el.get_attribute("data-original-title") or "").strip()
            if title:
                return title
    txt = read_visible_text(driver, "#flight-event")
    return txt.splitlines()[0].strip()[:80] if txt else ""


def read_slot_event_meta(
    driver: WebDriverLike, html: str, *, galaxy: int, system: int, position: int
) -> tuple[bool, bool, int | None]:
    """Return `(json_present, is_event_planet, planet_id)` for `position` from `#json-element` or HTML."""
    with contextlib.suppress(*SELENIUM_NAV_ERRORS, ValueError, TypeError):
        for el in driver.find_elements(By.CSS_SELECTOR, "#json-element"):
            raw = str(el.get_attribute("value") or el.text or "").strip()
            if not raw.startswith("{"):
                continue
            parsed = json.loads(raw)
            planets = parsed.get("planets") if isinstance(parsed, dict) else None
            if not isinstance(planets, dict):
                continue
            row = planets.get(str(position))
            if not isinstance(row, dict):
                row = next(
                    (
                        item
                        for item in planets.values()
                        if isinstance(item, dict) and coerce_int(item.get("position"), 0) == position
                    ),
                    None,
                )
            if isinstance(row, dict):
                img = str(row.get("image") or row.get("img") or "")
                is_ev = bool(row.get("isEventPlanet") or row.get("is_event_planet") or _EVENT_IMG_RE.search(img))
                pid = coerce_int(row.get("id"), 0)
                return True, is_ev, (int(pid) if pid > 0 else None)
            return True, False, None
    if html:
        with contextlib.suppress(ValueError, TypeError, KeyError, AttributeError):
            slots = parse_galaxy_system_html(html, galaxy=galaxy, system=system)
            if slots:
                matched = next((s for s in slots if s.position == position), None)
                return True, bool(matched is not None and matched.is_event_planet), None
    return False, False, None


def _snapshot_from_js_dict(
    raw: Mapping[str, object],
    *,
    position: int,
    html: str,
    galaxy: int,
    system: int,
) -> EventDomSnapshot:
    json_present = bool(raw.get("json_present", False))
    is_ev = bool(raw.get("is_event_planet", False))
    raw_pid = raw.get("planet_id")
    pid = coerce_int(raw_pid, 0) if raw_pid is not None else 0
    if position > 0 and not json_present and html:
        with contextlib.suppress(ValueError, TypeError, KeyError, AttributeError):
            slots = parse_galaxy_system_html(html, galaxy=galaxy, system=system)
            if slots:
                matched = next((s for s in slots if s.position == position), None)
                json_present = True
                is_ev = bool(matched is not None and matched.is_event_planet)
    raw_gal = raw.get("fa_gal")
    raw_sun = raw.get("fa_sun")
    return EventDomSnapshot(
        slots=_parse_slots_text(str(raw.get("slots_text") or "")),
        ships=_parse_int_text(str(raw.get("ships_text") or "")),
        event_visible=bool(raw.get("event_visible", False)),
        ms_visible=bool(raw.get("ms_visible", False)),
        ms2_visible=bool(raw.get("ms2_visible", False)),
        target_coords_text=str(raw.get("target_coords_text") or "").strip(),
        pageview_throttled=bool(raw.get("pageview_throttled", False)),
        error_text=str(raw.get("error_text") or "").strip(),
        json_present=json_present,
        is_event_planet=is_ev,
        planet_id=int(pid) if pid > 0 else None,
        origin_coords=str(raw.get("origin_coords") or "").strip(),
        fa_gal=coerce_int(raw_gal, -1) if raw_gal is not None else None,
        fa_sun=coerce_int(raw_sun, -1) if raw_sun is not None else None,
        event_label=str(raw.get("event_label") or "").strip(),
    )


def inspect_event_dom_snapshot(
    driver: WebDriverLike,
    *,
    position: int = 0,
    include_meta: bool = False,
    html: str = "",
    galaxy: int = 0,
    system: int = 0,
) -> EventDomSnapshot:
    """Capture 2D Galaxy `#flight-event` DOM state in 1 read-only JS call, falling back to Selenium."""
    with contextlib.suppress(*SELENIUM_NAV_ERRORS, AttributeError, TypeError, ValueError):
        raw = driver.execute_script(_INSPECT_EVENT_DOM_JS, int(position), bool(include_meta))
        if isinstance(raw, Mapping) and raw.get("_ok") is True:
            return _snapshot_from_js_dict(raw, position=position, html=html, galaxy=galaxy, system=system)

    pv_throttled = first_displayed(driver, "#pageview-error") is not None and bool(
        read_visible_text(driver, "#pageview-amount")
    )
    err_text = _read_visible_error(driver)
    json_ok, is_ev, pid = (
        read_slot_event_meta(driver, html, galaxy=galaxy, system=system, position=position)
        if position > 0
        else (False, False, None)
    )
    origin_coords = ""
    fa_gal: int | None = None
    fa_sun: int | None = None
    event_label = ""
    if include_meta:
        origin_coords = read_visible_text(driver, "#planet-coords")
        with contextlib.suppress(*SELENIUM_NAV_ERRORS):
            gal_inps = driver.find_elements(By.CSS_SELECTOR, "#fa-gal")
            sun_inps = driver.find_elements(By.CSS_SELECTOR, "#fa-sun")
            fa_gal = coerce_int(gal_inps[0].get_attribute("value"), -1) if gal_inps else None
            fa_sun = coerce_int(sun_inps[0].get_attribute("value"), -1) if sun_inps else None
        event_label = read_event_label_selenium(driver)
    return EventDomSnapshot(
        slots=_read_planet_slots(driver),
        ships=read_event_ships_selenium(driver),
        event_visible=first_displayed(driver, "#flight-event") is not None,
        ms_visible=first_displayed(driver, "#message-fleetstart, #message-fleetstart-mobile") is not None,
        ms2_visible=first_displayed(driver, "#message-fleetstart-2, #message-fleetstart-2-mobile") is not None,
        target_coords_text=read_visible_text(driver, "#target-coords, #target-coords-mobile"),
        pageview_throttled=pv_throttled,
        error_text=err_text,
        json_present=json_ok,
        is_event_planet=is_ev,
        planet_id=pid,
        origin_coords=origin_coords,
        fa_gal=fa_gal,
        fa_sun=fa_sun,
        event_label=event_label,
    )


__all__ = [
    "EventDomSnapshot",
    "html_has_fresh_system_json",
    "inspect_event_dom_snapshot",
    "read_event_label_selenium",
    "read_event_ships_selenium",
    "read_slot_event_meta",
]
