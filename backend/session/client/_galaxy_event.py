"""Visible-UI WebDriver 2D Galaxy event-flight dispatch (`#galaxy-bar` -> `#flight-event`)."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
import json
import re

from selenium.webdriver.common.by import By

from backend.core.bounded_poll import run_bounded_poll
from backend.core.coercion import coerce_int
from backend.core.coords import normalize_coords
from backend.core.page_purpose import note_galaxy_views
from backend.parsing.galaxy import parse_galaxy_system_html
from backend.session.client._galaxy_dom import GalaxyDomOps
from backend.session.client._galaxy_spy import (
    StepGalaxyFn,
    _click_planet_dot,
    _ensure_2d_system_ready,
    _type_input_native,
)
from backend.session.client._galaxy_spy_poll import (
    _read_planet_slots,
    _read_visible_error,
    first_displayed,
    read_visible_text,
)
from backend.session.client._protocols import (
    SELENIUM_NAV_ERRORS,
    WebDriverLike,
    WebElementLike,
    client_monotonic,
    client_sleep,
)
from backend.session.client._state import ClientSessionState
from backend.session.client.frames import FrameNavigator
from backend.session.client.guards import PageGuardChecker
from backend.session.limiter import RateLimitError

_INT_RE = re.compile(r"\d[\d.,]*")
_EVENT_IMG_RE = re.compile(r"/img/planet/planet_7\d+_small\.gif", re.IGNORECASE)
_LAUNCH_BTN_CSS = "#flight-event span.fa-space-shuttle, #flight-event [onclick*=\"startFlight('event'\"]"


@dataclass(frozen=True)
class _EventDomSnapshot:
    slots: tuple[int, int] | None
    ships: int | None
    event_visible: bool
    ms_visible: bool
    ms2_visible: bool
    target_coords_text: str


def _read_event_ships(driver: WebDriverLike) -> int | None:
    try:
        els = driver.find_elements(By.CSS_SELECTOR, "#flight-event-ships")
    except SELENIUM_NAV_ERRORS:
        return None
    for el in els:
        with contextlib.suppress(*SELENIUM_NAV_ERRORS):
            m = _INT_RE.search(str(el.text or ""))
            if m:
                digits = re.sub(r"[^\d]", "", m.group(0))
                if digits:
                    return int(digits)
    return None


def _read_event_label(driver: WebDriverLike) -> str:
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


def _read_slot_event_meta(
    driver: WebDriverLike, html: str, *, galaxy: int, system: int, position: int
) -> tuple[bool, bool]:
    """Return `(json_present, is_event_planet)` for `position` from `#json-element` or parsed HTML."""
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
                return True, is_ev
            return True, False
    if html:
        with contextlib.suppress(ValueError, TypeError, KeyError, AttributeError):
            slots = parse_galaxy_system_html(html, galaxy=galaxy, system=system)
            if slots:
                matched = next((s for s in slots if s.position == position), None)
                return True, bool(matched is not None and matched.is_event_planet)
    return False, False


def _capture_event_dom_snapshot(driver: WebDriverLike) -> _EventDomSnapshot:
    return _EventDomSnapshot(
        slots=_read_planet_slots(driver),
        ships=_read_event_ships(driver),
        event_visible=first_displayed(driver, "#flight-event") is not None,
        ms_visible=first_displayed(driver, "#message-fleetstart, #message-fleetstart-mobile") is not None,
        ms2_visible=first_displayed(driver, "#message-fleetstart-2, #message-fleetstart-2-mobile") is not None,
        target_coords_text=read_visible_text(driver, "#target-coords, #target-coords-mobile"),
    )


def _poll_event_dom_outcome(
    driver: WebDriverLike,
    guards: PageGuardChecker,
    *,
    timeout_s: float,
    before: _EventDomSnapshot,
    qty: int,
) -> dict[str, object]:
    def _step() -> tuple[bool, dict[str, object] | None]:
        if first_displayed(driver, "#pageview-error") is not None and read_visible_text(driver, "#pageview-amount"):
            guards.check_page_guards(driver.page_source or "")
            raise RateLimitError(
                "SpaceInvasion 2D Galaxy AJAX per-minute page-view throttle hit.",
                server_throttle=True,
            )
        err_text = _read_visible_error(driver)
        if err_text:
            return True, {"supported": True, "submitted": True, "started": False, "error": err_text}
        after = _capture_event_dom_snapshot(driver)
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
            before.event_visible
            and not after.event_visible
            and (
                slots_inc
                or ships_dec
                or after.ms_visible
                or after.ms2_visible
                or (before.ships is not None and before.ships <= qty)
            )
        )
        reason = (
            "slots_inc"
            if slots_inc
            else (
                "ships_dec"
                if ships_dec
                else ("banner_ok" if banner_ok else ("hidden_complete" if hidden_complete else ""))
            )
        )
        if reason:
            out: dict[str, object] = {
                "supported": True,
                "submitted": True,
                "started": True,
                "confirmation_reason": reason,
                "error": "",
            }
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
        poll_s=0.1,
        max_timeout_s=4.5,
        wait_label="galaxy.poll_event_dom",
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
        "error": "2D Galaxy event-flight launch could not be confirmed in visible DOM after click.",
    }


def _precheck_event_bar(
    driver: WebDriverLike,
    *,
    actual_gal: int,
    actual_sys: int,
    position: int,
    quantity: int,
    expected_origin_coords: str,
    html: str,
    dry_run: bool,
) -> tuple[WebElementLike | None, str, dict[str, object] | None]:
    def _fail(
        msg: str, *, target_gone: bool = False, still_ev: bool = True, rem: int | None = None
    ) -> dict[str, object]:
        out: dict[str, object] = {
            "supported": True,
            "submitted": False,
            "started": False,
            "target_gone": target_gone,
            "target_still_event_planet": still_ev,
            "error": msg,
            "html": driver.page_source or html,
            "galaxy": actual_gal,
            "system": actual_sys,
        }
        if rem is not None:
            out["remaining_probes"] = rem
        return out

    json_ok, is_ev_slot = _read_slot_event_meta(driver, html, galaxy=actual_gal, system=actual_sys, position=position)
    if json_ok and not is_ev_slot:
        return (
            None,
            "",
            _fail(
                f"Event planet gone at [{actual_gal:02d}:{actual_sys:03d}:{position:02d}]",
                target_gone=True,
                still_ev=False,
            ),
        )
    if expected_origin_coords:
        shown = normalize_coords(read_visible_text(driver, "#planet-coords"))
        exp_norm = normalize_coords(expected_origin_coords)
        if shown and exp_norm and shown != exp_norm:
            return None, "", _fail(f"2D Galaxy active colony [{shown}] differs from requested [{exp_norm}]")
    gal_inps = driver.find_elements(By.CSS_SELECTOR, "#fa-gal")
    sun_inps = driver.find_elements(By.CSS_SELECTOR, "#fa-sun")
    if (gal_inps and coerce_int(gal_inps[0].get_attribute("value"), -1) != actual_gal) or (
        sun_inps and coerce_int(sun_inps[0].get_attribute("value"), -1) != actual_sys
    ):
        return None, "", _fail(f"Galaxy view header mismatch for {actual_gal:02d}:{actual_sys:03d}")
    if not _click_planet_dot(driver, position):
        return None, "", _fail(f"2D Galaxy planet dot [{actual_gal:02d}:{actual_sys:03d}:{position:02d}] unavailable")
    if first_displayed(driver, "#flight-event") is None:
        return None, "", _fail("2D Galaxy #flight-event bar hidden or unavailable", still_ev=is_ev_slot)
    ships_before = _read_event_ships(driver)
    if ships_before is not None and ships_before < quantity:
        return (
            None,
            "",
            _fail(
                f"Insufficient spy probes in #flight-event-ships ({ships_before} < {quantity})",
                rem=ships_before,
            ),
        )
    event_label = _read_event_label(driver)
    qty_el = first_displayed(driver, "#fleet-event")
    launch_btn = first_displayed(driver, _LAUNCH_BTN_CSS)
    if qty_el is None or not qty_el.is_enabled() or launch_btn is None:
        return None, event_label, _fail("2D Galaxy #fleet-event input or launch icon unavailable", rem=ships_before)
    if dry_run:
        return (
            None,
            event_label,
            {
                "supported": True,
                "submitted": False,
                "started": False,
                "dry_run": True,
                "target_gone": False,
                "target_still_event_planet": True,
                "event_label": event_label,
                "remaining_probes": ships_before,
                "error": "",
                "html": driver.page_source or html,
                "galaxy": actual_gal,
                "system": actual_sys,
            },
        )
    if not _type_input_native(qty_el, str(quantity)):
        return None, event_label, _fail("Failed to enter quantity into #fleet-event", rem=ships_before)
    return launch_btn, event_label, None


def dispatch_galaxy_event_via_ui(
    state: ClientSessionState,
    frames: FrameNavigator,
    guards: PageGuardChecker,
    dom: GalaxyDomOps,
    step_fn: StepGalaxyFn,
    *,
    galaxy: int,
    system: int,
    position: int,
    quantity: int = 1,
    priority: str = "interactive",
    expected_origin_coords: str = "",
    dry_run: bool = False,
) -> dict[str, object]:
    """Operate visible `#galaxy-bar` -> `#flight-event` controls natively without injected dispatch scripts."""
    qty_clamped = max(1, min(9, coerce_int(quantity, 1)))
    driver = state.driver
    frames.switch_frame("F_Hauptframe")
    ok_2d, html, actual_gal, actual_sys = _ensure_2d_system_ready(
        driver, dom, step_fn, galaxy=galaxy, system=system, priority=priority
    )
    frames.switch_frame("F_Hauptframe")
    if not ok_2d:
        return {
            "supported": False,
            "submitted": False,
            "started": False,
            "target_gone": False,
            "error": "2D Galaxy controls unavailable",
            "html": html,
            "galaxy": actual_gal,
            "system": actual_sys,
        }

    dom.sync_galaxy_json_textarea()
    html = driver.page_source or html
    launch_btn, event_label, pre_res = _precheck_event_bar(
        driver,
        actual_gal=actual_gal,
        actual_sys=actual_sys,
        position=position,
        quantity=qty_clamped,
        expected_origin_coords=expected_origin_coords,
        html=html,
        dry_run=dry_run,
    )
    if pre_res is not None or launch_btn is None:
        return pre_res or {}

    before_snap = _capture_event_dom_snapshot(driver)
    state.pace(priority=priority)
    frames.switch_frame("F_Hauptframe")
    try:
        launch_btn.click()
        note_galaxy_views(1)
    except SELENIUM_NAV_ERRORS as exc:
        return {
            "supported": True,
            "submitted": False,
            "started": False,
            "target_gone": False,
            "event_label": event_label,
            "error": str(exc),
            "html": driver.page_source or html,
            "galaxy": actual_gal,
            "system": actual_sys,
        }

    outcome = _poll_event_dom_outcome(driver, guards, timeout_s=state.timeout, before=before_snap, qty=qty_clamped)
    frames.switch_frame("F_Hauptframe")
    dom.sync_galaxy_json_textarea()
    post_html = driver.page_source or html
    guards.check_page_guards(post_html)
    json_ok, still_ev = _read_slot_event_meta(
        driver, post_html, galaxy=actual_gal, system=actual_sys, position=position
    )
    outcome["html"] = post_html
    outcome["galaxy"] = actual_gal
    outcome["system"] = actual_sys
    outcome["event_label"] = event_label
    outcome["target_gone"] = False
    outcome["target_still_event_planet"] = still_ev if json_ok else True
    return outcome


__all__ = ["dispatch_galaxy_event_via_ui"]
