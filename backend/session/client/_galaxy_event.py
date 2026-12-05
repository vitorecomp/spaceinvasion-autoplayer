"""Visible-UI WebDriver 2D Galaxy event-flight dispatch (`#galaxy-bar` -> `#flight-event`)."""

from __future__ import annotations

import contextlib
import logging
from typing import Final

from selenium.webdriver.remote.webelement import WebElement

from backend.core.bounded_poll import run_bounded_poll
from backend.core.coercion import coerce_int
from backend.core.coords import normalize_coords
from backend.core.page_purpose import note_galaxy_views
from backend.session.client import _galaxy_spy as _gs
from backend.session.client._frames_focus import click_element_trusted_fast
from backend.session.client._galaxy_compact_dom import parse_slot_event_flag_from_json, read_compact_or_full_galaxy_html
from backend.session.client._galaxy_dom import GalaxyDomOps
from backend.session.client._galaxy_event_dom import (
    EventDomSnapshot,
    html_has_fresh_system_json,
    inspect_event_dom_snapshot,
)
from backend.session.client._galaxy_spy_poll import first_displayed
from backend.session.client._protocols import (
    SELENIUM_NAV_ERRORS,
    WebDriverLike,
    WebElementLike,
    client_monotonic,
    client_sleep,
    is_real_selenium_driver,
)
from backend.session.client._state import ClientSessionState
from backend.session.client.frames import FrameNavigator
from backend.session.client.guards import PageGuardChecker
from backend.session.limiter import RateLimitError

_LOGGER = logging.getLogger(__name__)
_LAUNCH_BTN_CSS = "#flight-event span.fa-space-shuttle, #flight-event [onclick*=\"startFlight('event'\"]"
_SLOW_INFO_THRESHOLD_S: float = 4.0
_SLOW_WARN_THRESHOLD_S: float = 8.0
_PROBE_EVENT_CONTROLS_JS: Final[str] = (
    f"{_gs._JS_IS_VIS_FN}"
    "function fv(sel){var l=document.querySelectorAll(sel);"
    "for(var i=0;i<l.length;i++){if(_siVis(l[i]))return l[i];}return null;}"
    "var q=fv(arguments[0]),b=fv(arguments[1]);"
    "return[q,b,Boolean(q&&!q.disabled),q?String(q.value||'').trim():''];"
)


def _poll_event_dom_outcome(
    driver: WebDriverLike,
    guards: PageGuardChecker,
    *,
    timeout_s: float,
    before: EventDomSnapshot,
    qty: int,
) -> dict[str, object]:
    def _step() -> tuple[bool, dict[str, object] | None]:
        after = inspect_event_dom_snapshot(driver)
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
        poll_s=0.05,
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


def _event_fail(
    driver: WebDriverLike,
    html: str,
    actual_gal: int,
    actual_sys: int,
    msg: str,
    *,
    supported: bool = True,
    dry_run: bool = False,
    event_label: str | None = None,
    target_gone: bool = False,
    still_ev: bool = True,
    rem: int | None = None,
) -> dict[str, object]:
    out: dict[str, object] = {
        "supported": supported,
        "submitted": False,
        "started": False,
        "target_gone": target_gone,
        "target_still_event_planet": still_ev,
        "error": msg,
        "html": (html or (driver.page_source or "")) if (target_gone or dry_run) else (driver.page_source or html),
        "galaxy": actual_gal,
        "system": actual_sys,
    }
    if dry_run:
        out["dry_run"] = True
    if event_label is not None:
        out["event_label"] = event_label
    if rem is not None:
        out["remaining_probes"] = rem
    return out


def _resolve_event_bar_controls(
    driver: WebDriverLike,
) -> tuple[WebElementLike | None, WebElementLike | None, bool, str | None]:
    if is_real_selenium_driver(driver):
        with contextlib.suppress(*SELENIUM_NAV_ERRORS, TypeError):
            res = driver.execute_script(_PROBE_EVENT_CONTROLS_JS, "#fleet-event", _LAUNCH_BTN_CSS)
            if isinstance(res, list) and len(res) == 4:
                q_el = res[0] if isinstance(res[0], WebElement) else None
                b_el = res[1] if isinstance(res[1], WebElement) else None
                return q_el, b_el, bool(res[2]), str(res[3] or "")
    qty_el = first_displayed(driver, "#fleet-event")
    launch_btn = first_displayed(driver, _LAUNCH_BTN_CSS)
    return qty_el, launch_btn, bool(qty_el is not None and qty_el.is_enabled()), None


def _prepare_event_qty(
    driver: WebDriverLike,
    qty_el: WebElementLike,
    quantity: int,
    bar_snap: EventDomSnapshot,
    actual_gal: int,
    actual_sys: int,
    html: str,
    *,
    pre_qty_val: str | None = None,
) -> tuple[dict[str, object] | None, EventDomSnapshot | None]:
    qty_val = pre_qty_val
    if qty_val is None:
        qty_val = ""
        with contextlib.suppress(*SELENIUM_NAV_ERRORS):
            qty_val = str(qty_el.get_attribute("value") or "").strip()
    if qty_val == str(quantity):
        return None, bar_snap
    if not _gs._type_input_native(qty_el, str(quantity)):
        msg = "Failed to enter quantity into #fleet-event"
        return _event_fail(driver, html, actual_gal, actual_sys, msg, rem=bar_snap.ships), None
    return None, None


def _log_slow_event_flight(
    actual_gal: int,
    actual_sys: int,
    position: int,
    times: tuple[float, float, float, float, float, float, float],
    dot_ms: int,
    probe_meta: dict[str, bool],
) -> None:
    total_s = times[-1] - times[0]
    if total_s < _SLOW_INFO_THRESHOLD_S:
        return
    t0, t_ensure2d, t_precheck, t_pace, t_click, t_poll, t_post = times
    log_fn = _LOGGER.warning if total_s >= _SLOW_WARN_THRESHOLD_S else _LOGGER.info
    log_fn(
        "event_flight.slow target=%02d:%03d:%02d total_ms=%d ensure2d_ms=%d precheck_ms=%d "
        "dot_ms=%d pace_ms=%d click_ms=%d poll_ms=%d post_probe_ms=%d compact=%s hits_trunc=%s",
        actual_gal,
        actual_sys,
        position,
        round(total_s * 1000),
        round((t_ensure2d - t0) * 1000),
        round((t_precheck - t_ensure2d) * 1000),
        dot_ms,
        round((t_pace - t_precheck) * 1000),
        round((t_click - t_pace) * 1000),
        round((t_poll - t_click) * 1000),
        round((t_post - t_poll) * 1000),
        bool(probe_meta.get("compact", False)),
        bool(probe_meta.get("hits_trunc", False)),
    )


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
) -> tuple[WebElementLike | None, str, dict[str, object] | None, EventDomSnapshot | None, int]:
    dot_ms = 0

    def _abort(
        msg: str, *, label: str = "", target_gone: bool = False, still_ev: bool = True, rem: int | None = None
    ) -> tuple[None, str, dict[str, object], None, int]:
        fail = _event_fail(
            driver, html, actual_gal, actual_sys, msg, target_gone=target_gone, still_ev=still_ev, rem=rem
        )
        return None, label, fail, None, dot_ms

    pre_snap = inspect_event_dom_snapshot(
        driver, position=position, include_meta=True, html=html, galaxy=actual_gal, system=actual_sys
    )
    if pre_snap.json_present and not pre_snap.is_event_planet:
        return _abort(
            f"Event planet gone at [{actual_gal:02d}:{actual_sys:03d}:{position:02d}]", target_gone=True, still_ev=False
        )
    if expected_origin_coords:
        shown, exp_norm = normalize_coords(pre_snap.origin_coords), normalize_coords(expected_origin_coords)
        if shown and exp_norm and shown != exp_norm:
            return _abort(f"2D Galaxy active colony [{shown}] differs from requested [{exp_norm}]")
    if (pre_snap.fa_gal is not None and pre_snap.fa_gal != actual_gal) or (
        pre_snap.fa_sun is not None and pre_snap.fa_sun != actual_sys
    ):
        return _abort(f"Galaxy view header mismatch for {actual_gal:02d}:{actual_sys:03d}")
    t_dot0 = client_monotonic()
    dot_ok = _gs._click_planet_dot(driver, position, planet_id=pre_snap.planet_id)
    dot_ms = round((client_monotonic() - t_dot0) * 1000)
    if not dot_ok:
        return _abort(f"2D Galaxy planet dot [{actual_gal:02d}:{actual_sys:03d}:{position:02d}] unavailable")

    bar_snap = inspect_event_dom_snapshot(driver, include_meta=True)
    if not bar_snap.event_visible:
        return _abort("2D Galaxy #flight-event bar hidden or unavailable", still_ev=pre_snap.is_event_planet)
    ships_before = bar_snap.ships
    if ships_before is not None and ships_before < quantity:
        return _abort(f"Insufficient spy probes in #flight-event-ships ({ships_before} < {quantity})", rem=ships_before)
    event_label = bar_snap.event_label
    qty_el, launch_btn, qty_enabled, pre_qty_val = _resolve_event_bar_controls(driver)
    if qty_el is None or not qty_enabled or launch_btn is None:
        return _abort("2D Galaxy #fleet-event input or launch icon unavailable", label=event_label, rem=ships_before)
    if dry_run:
        dry_res = _event_fail(
            driver, html, actual_gal, actual_sys, "", dry_run=True, event_label=event_label, rem=ships_before
        )
        return None, event_label, dry_res, None, dot_ms
    err_res, reused_snap = _prepare_event_qty(
        driver, qty_el, quantity, bar_snap, actual_gal, actual_sys, html, pre_qty_val=pre_qty_val
    )
    if err_res is not None:
        return None, event_label, err_res, None, dot_ms
    return launch_btn, event_label, None, reused_snap, dot_ms


def dispatch_galaxy_event_via_ui(
    state: ClientSessionState,
    frames: FrameNavigator,
    guards: PageGuardChecker,
    dom: GalaxyDomOps,
    step_fn: _gs.StepGalaxyFn,
    *,
    galaxy: int,
    system: int,
    position: int,
    quantity: int = 1,
    priority: str = "interactive",
    expected_origin_coords: str = "",
    dry_run: bool = False,
    open_galaxy_fn: _gs.OpenGalaxyFn | None = None,
) -> dict[str, object]:
    """Operate visible `#galaxy-bar` -> `#flight-event` controls natively without injected dispatch scripts."""
    t0 = client_monotonic()
    qty_clamped = max(1, min(9, coerce_int(quantity, 1)))
    driver = state.driver
    frames.switch_frame("F_Hauptframe")
    ok_2d, html, actual_gal, actual_sys = _gs._ensure_2d_system_ready(
        driver,
        dom,
        step_fn,
        galaxy=galaxy,
        system=system,
        priority=priority,
        expected_origin_coords=expected_origin_coords,
        open_galaxy_fn=open_galaxy_fn,
    )
    frames.switch_frame("F_Hauptframe")
    if not ok_2d:
        return _event_fail(
            driver, html, actual_gal, actual_sys, "2D Galaxy controls unavailable", supported=False, still_ev=False
        )
    if not html_has_fresh_system_json(html, actual_gal, actual_sys):
        dom.sync_galaxy_json_textarea()
        html = driver.page_source or html
    t_ensure2d = client_monotonic()
    launch_btn, event_label, pre_res, pre_bar_snap, dot_ms = _precheck_event_bar(
        driver,
        actual_gal=actual_gal,
        actual_sys=actual_sys,
        position=position,
        quantity=qty_clamped,
        expected_origin_coords=expected_origin_coords,
        html=html,
        dry_run=dry_run,
    )
    t_precheck = client_monotonic()
    if pre_res is not None or launch_btn is None:
        return pre_res or {}
    before_snap = pre_bar_snap if pre_bar_snap is not None else inspect_event_dom_snapshot(driver)
    state.pace(priority=priority)
    t_pace = client_monotonic()
    frames.switch_frame("F_Hauptframe")
    try:
        click_element_trusted_fast(driver, launch_btn)
        note_galaxy_views(1)
    except SELENIUM_NAV_ERRORS as exc:
        return _event_fail(driver, html, actual_gal, actual_sys, str(exc), event_label=event_label, still_ev=True)
    t_click = client_monotonic()
    outcome = _poll_event_dom_outcome(driver, guards, timeout_s=state.timeout, before=before_snap, qty=qty_clamped)
    t_poll = client_monotonic()
    frames.switch_frame("F_Hauptframe")
    probe_meta: dict[str, bool] = {}
    post_html, post_probe = read_compact_or_full_galaxy_html(
        driver, dom, guards, include_hits=True, require_json=True, probe_meta=probe_meta
    )
    t_post = client_monotonic()
    post_html = post_html or html
    if post_probe is not None and post_probe.raw_json:
        json_ok, still_ev = parse_slot_event_flag_from_json(post_probe.raw_json, position)
    else:
        ps = inspect_event_dom_snapshot(driver, position=position, html=post_html, galaxy=actual_gal, system=actual_sys)
        json_ok, still_ev = ps.json_present, ps.is_event_planet
    outcome.update(
        {
            "html": post_html,
            "galaxy": actual_gal,
            "system": actual_sys,
            "event_label": event_label,
            "target_gone": False,
            "target_still_event_planet": still_ev if json_ok else True,
        }
    )
    times = (t0, t_ensure2d, t_precheck, t_pace, t_click, t_poll, t_post)
    _log_slow_event_flight(actual_gal, actual_sys, position, times, dot_ms, probe_meta)
    return outcome


__all__ = ["dispatch_galaxy_event_via_ui"]
