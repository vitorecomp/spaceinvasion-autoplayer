"""Per-session-state cached active iframe focus tracking (`get_tracked_frame`, `mark_tracked_frame`)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import wraps
import math
import re
import threading
import weakref

from selenium.common.exceptions import StaleElementReferenceException
from selenium.webdriver.common.by import By

from backend.core.page_timing import dom_ipc_scope, page_nav_trigger_scope
from backend.session.auth import SpaceInvasionAuthError
from backend.session.client._protocols import (
    SELENIUM_NAV_ERRORS,
    CdpCapableDriver,
    WebDriverLike,
    WebElementLike,
    client_monotonic,
    is_real_selenium_driver,
)


@dataclass(slots=True)
class _FocusSlot:
    drv_ref: weakref.ref[object] | None = None
    drv_id: int = 0
    frame: str | None = None
    hooked: bool = False


_FOCUS_LOCK = threading.RLock()
_FRAME_FOCUS_BY_STATE: dict[int, _FocusSlot] = {}
_HOOKED_SWITCHES: weakref.WeakKeyDictionary[object, set[int]] = weakref.WeakKeyDictionary()


def _drop_focus_slot(state_id: int, *, remove_slot: bool = True) -> None:
    with _FOCUS_LOCK:
        if remove_slot:
            _FRAME_FOCUS_BY_STATE.pop(state_id, None)
        for sids in _HOOKED_SWITCHES.values():
            sids.discard(state_id)


def _wrap_switch_method(orig: Callable[..., object], sw: object) -> Callable[..., object]:
    @wraps(orig)
    def _wrap(*args: object, **kw: object) -> object:
        with _FOCUS_LOCK:
            for sid in list(_HOOKED_SWITCHES.get(sw) or ()):
                if (slot := _FRAME_FOCUS_BY_STATE.get(sid)) is not None:
                    slot.frame = None
        return orig(*args, **kw)

    return _wrap


def _hook_switch_to(driver: object, state_id: int) -> bool:
    if type(driver).__module__.startswith("unittest.mock"):
        return False
    try:
        sw = driver.__getattribute__("switch_to")
        if sw is None or type(sw).__module__.startswith("unittest.mock"):
            return False
        if driver.__getattribute__("switch_to") is not sw:
            return False
        with _FOCUS_LOCK:
            if (state_ids := _HOOKED_SWITCHES.get(sw)) is not None:
                state_ids.add(state_id)
                return True
            bucket, sw_dict, wrapped = {state_id}, vars(sw), False
            for mname in ("default_content", "frame", "parent_frame", "window", "new_window"):
                try:
                    if callable(orig := sw.__getattribute__(mname)):
                        sw_dict[mname], wrapped = _wrap_switch_method(orig, sw), True
                except AttributeError:
                    continue
            if wrapped:
                _HOOKED_SWITCHES[sw] = bucket
            return wrapped
    except (AttributeError, TypeError):
        return False


def _focus_slot(state: object) -> _FocusSlot | None:
    try:
        drv, state_id = state.__getattribute__("driver"), id(state)
    except AttributeError:
        return None
    with _FOCUS_LOCK:
        if (slot := _FRAME_FOCUS_BY_STATE.get(state_id)) is None:
            try:
                weakref.finalize(state, _drop_focus_slot, state_id)
            except TypeError:
                return None
            slot = _FRAME_FOCUS_BY_STATE[state_id] = _FocusSlot()
        drv_id = id(drv) if drv is not None else 0
        if slot.drv_id != drv_id or (drv is not None and slot.drv_ref is not None and slot.drv_ref() is not drv):
            _drop_focus_slot(state_id, remove_slot=False)
            try:
                slot.drv_ref = weakref.ref(drv) if drv is not None else None
            except TypeError:
                slot.drv_ref = None
            slot.drv_id, slot.frame, slot.hooked = drv_id, None, False
        if drv is not None and not slot.hooked:
            slot.hooked = _hook_switch_to(drv, state_id)
        return slot


def get_tracked_frame(state: object) -> str | None:
    """Return currently focused iframe ID on `state` when hook-verified active."""
    with _FOCUS_LOCK:
        slot = _focus_slot(state)
        return slot.frame if (slot is not None and slot.hooked) else None


def mark_tracked_frame(state: object, frame_id: str | None) -> None:
    """Set or clear active iframe focus (`frame_id` or `None`) on `state`."""
    with _FOCUS_LOCK:
        if (slot := _focus_slot(state)) is not None:
            slot.frame = frame_id if (frame_id and slot.hooked) else None


_SID_QUERY_RE: re.Pattern[str] = re.compile(r"\bsid=([0-9a-zA-Z_-]+)")
_SID_CLEAN_RE: re.Pattern[str] = re.compile(r"(?:sid=)?([0-9a-zA-Z_-]+)", re.IGNORECASE)

_FRAME_NAV_HREF_JS: str = (
    "var f = window.frameElement; var fid = f ? String(f.id || f.name || '') : '__top__'; "
    "if (fid !== arguments[1]) { return {ok: false, fid: fid || '__unnamed__'}; } "
    "setTimeout(() => { location.href = arguments[0]; }, 0); return {ok: true, fid: fid};"
)

_FIND_FRAME_INDEX_JS: str = (
    "try {"
    "  var el = document.getElementById(arguments[0]);"
    "  if (!el || !el.contentWindow) return -1;"
    "  var frs = window.frames;"
    "  for (var i = 0; i < frs.length; i++) { if (frs[i] === el.contentWindow) return i; }"
    "  return -1;"
    "} catch (_e) { return -1; }"
)

_SHELL_SID_READ_JS: str = (
    "try {"
    "  var td = window.top && window.top.document;"
    "  if (!td) return '';"
    "  var nf = td.getElementById('F_Navi') || td.querySelector('iframe[name=\"Navi\"],frame[name=\"Navi\"]');"
    "  var nw = nf && nf.contentWindow;"
    "  if (!nw) return '';"
    "  var m = nw.SI_TPL && nw.SI_TPL.menu && nw.SI_TPL.menu.sid;"
    "  if (m) return String(m);"
    "  var nd = nf.contentDocument || nw.document;"
    "  var a = nd && nd.querySelector('a[href*=\"sid=\"]');"
    "  if (a && a.href) return String(a.href);"
    "  var loc = String(nw.location.href || '');"
    "  return loc.indexOf('sid=') !== -1 ? loc : '';"
    "} catch (_e) { return ''; }"
)

_TRUSTED_CLICK_POINT_JS: str = (
    "var el = arguments[0];"
    "if (!el || el.isConnected === false) return {ok: false, reason: 'detached'};"
    "if (el.disabled === true) return {ok: false, reason: 'disabled'};"
    "if (typeof el.scrollIntoView === 'function') el.scrollIntoView({block: 'center', inline: 'center'});"
    "var r = typeof el.getBoundingClientRect === 'function' ? el.getBoundingClientRect() : null;"
    "if (!r || !(r.width > 0 && r.height > 0)) return {ok: false, reason: 'zero_box'};"
    "var lx = r.left + r.width / 2, ly = r.top + r.height / 2;"
    "var hit = document.elementFromPoint(lx, ly);"
    "if (!hit || (hit !== el && !el.contains(hit))) return {ok: false, reason: 'intercepted'};"
    "var ox = 0, oy = 0, win = window;"
    "try {"
    "  for (var d = 0; d < 8 && win && win.frameElement; d++) {"
    "    var fe = win.frameElement;"
    "    var fr = fe.getBoundingClientRect();"
    "    ox += fr.left + (fe.clientLeft || 0);"
    "    oy += fr.top + (fe.clientTop || 0);"
    "    win = win.parent;"
    "  }"
    "  var tw = Number(win.innerWidth || 0), th = Number(win.innerHeight || 0);"
    "  var vx = ox + lx, vy = oy + ly;"
    "  if (tw > 0 && th > 0 && (vx < 0 || vy < 0 || vx >= tw || vy >= th)) return {ok: false, reason: 'offscreen'};"
    "  return {ok: true, x: vx, y: vy};"
    "} catch (_e) { return {ok: false, reason: 'xorigin'}; }"
)


def _normalize_extracted_sid(raw: object) -> str:
    if not isinstance(raw, str):
        return ""
    cleaned = raw.strip().lstrip("?&")
    if not cleaned:
        return ""
    if match := _SID_QUERY_RE.search(cleaned):
        return f"sid={match.group(1)}"
    if full := _SID_CLEAN_RE.fullmatch(cleaned):
        return f"sid={full.group(1)}"
    return ""


def try_read_shell_sid_without_switch(driver: WebDriverLike) -> str:
    """Read `F_Navi` `sid=<token>` via `window.top` in 1 IPC without switching frames on CDP Chrome."""
    if not (is_real_selenium_driver(driver) and isinstance(driver, CdpCapableDriver)):
        return ""
    try:
        return _normalize_extracted_sid(driver.execute_script(_SHELL_SID_READ_JS))
    except SELENIUM_NAV_ERRORS:
        return ""


def switch_to_frame_fast(driver: WebDriverLike, frame_id: str) -> None:
    """Switch from `default_content` into top-level `frame_id` via integer index on CDP Chrome, else by ID."""
    if is_real_selenium_driver(driver) and isinstance(driver, CdpCapableDriver):
        try:
            idx = driver.execute_script(_FIND_FRAME_INDEX_JS, frame_id)
            if isinstance(idx, int) and not isinstance(idx, bool) and idx >= 0:
                driver.switch_to.frame(idx)
                return
        except SELENIUM_NAV_ERRORS:
            pass
    driver.switch_to.frame(driver.find_element(By.ID, frame_id))


def click_element_trusted_fast(driver: WebDriverLike, el: WebElementLike) -> None:
    """Click `el` via verified viewport hit-test + CDP `Input.dispatchMouseEvent` (`isTrusted=true`), else `el.click()`."""
    if not (is_real_selenium_driver(driver) and isinstance(driver, CdpCapableDriver)):
        el.click()
        return
    try:
        pt = driver.execute_script(_TRUSTED_CLICK_POINT_JS, el)
    except StaleElementReferenceException:
        raise
    except SELENIUM_NAV_ERRORS:
        el.click()
        return
    if not isinstance(pt, Mapping) or pt.get("ok") is not True:
        el.click()
        return
    raw_x, raw_y = pt.get("x"), pt.get("y")
    if (
        isinstance(raw_x, bool)
        or isinstance(raw_y, bool)
        or not isinstance(raw_x, (int, float))
        or not isinstance(raw_y, (int, float))
    ):
        el.click()
        return
    vx, vy = float(raw_x), float(raw_y)
    if not (math.isfinite(vx) and math.isfinite(vy)):
        el.click()
        return
    pressed = False
    try:
        driver.execute_cdp_cmd(
            "Input.dispatchMouseEvent",
            {"type": "mouseMoved", "x": vx, "y": vy, "button": "none", "buttons": 0, "clickCount": 0},
        )
        pressed = True
        driver.execute_cdp_cmd(
            "Input.dispatchMouseEvent",
            {"type": "mousePressed", "x": vx, "y": vy, "button": "left", "buttons": 1, "clickCount": 1},
        )
        driver.execute_cdp_cmd(
            "Input.dispatchMouseEvent",
            {"type": "mouseReleased", "x": vx, "y": vy, "button": "left", "buttons": 0, "clickCount": 1},
        )
    except SELENIUM_NAV_ERRORS:
        if pressed:
            raise
        el.click()


def navigate_frame_url_checked(
    state: object,
    driver: WebDriverLike,
    switch_frame_fn: Callable[[str], None],
    frame_id: str,
    target_url: str,
    kind_lbl: str,
) -> None:
    """Verify `frameElement.id == frame_id` inside the same `execute_script` before `location.href`."""
    for nav_try in range(2):
        with dom_ipc_scope():
            switch_frame_fn(frame_id)
        with page_nav_trigger_scope(kind_lbl, clock_fn=client_monotonic):
            res = driver.execute_script(_FRAME_NAV_HREF_JS, target_url, frame_id)
        if not (isinstance(res, Mapping) and res.get("ok") is False):
            return
        mark_tracked_frame(state, None)
        if nav_try == 1:
            raise SpaceInvasionAuthError(f"Focused frame mismatch navigating {frame_id}: {res.get('fid')!r}")


_READ_FRAMES_BATCH_JS: str = (
    "try {"
    "  var tgt = String(arguments[0] || '');"
    "  var wantHtml = Boolean(arguments[1]);"
    "  var els = document.querySelectorAll('iframe, frame');"
    "  if (!els || !els.length) return null;"
    "  var out = [];"
    "  for (var i = 0; i < els.length; i++) {"
    "    var el = els[i];"
    "    var rn = String(el.getAttribute('name') || '').trim();"
    "    var ri = String(el.getAttribute('id') || '').trim();"
    "    var rs = String(el.getAttribute('src') || '').trim();"
    "    var nm = rn || ri || ('frame_' + i);"
    "    var hit = (tgt === nm || tgt === ri || tgt === rn);"
    "    if (!hit) { out.push({name: nm, url: rs, len: 0, html: null, hit: false}); continue; }"
    "    var w = el.contentWindow; var d = el.contentDocument || (w && w.document);"
    "    var loc = ''; try { loc = w ? String(w.location.href || '') : ''; } catch (_e) { return null; }"
    "    var root = d ? (d.documentElement || d.body) : null;"
    "    var h = ''; try { h = root ? String(root.outerHTML || '') : ''; } catch (_e2) { return null; }"
    "    if (!loc && !h) return null;"
    "    out.push({name: nm, url: loc || rs, len: h.length, html: wantHtml ? h : null, hit: true});"
    "  }"
    "  return out;"
    "} catch (_e) { return null; }"
)


def read_target_frame_snapshot_batch(
    driver: WebDriverLike,
    target_frame: str,
    *,
    include_html: bool,
) -> list[dict[str, object]] | None:
    """Read target iframe metadata/HTML in one top-document `execute_script`, returning `None` if unavailable."""
    try:
        rows = driver.execute_script(_READ_FRAMES_BATCH_JS, target_frame, bool(include_html))
    except SELENIUM_NAV_ERRORS:
        return None
    if isinstance(rows, list) and rows:
        return [row for row in rows if isinstance(row, dict)]
    return None


__all__ = [
    "click_element_trusted_fast",
    "get_tracked_frame",
    "mark_tracked_frame",
    "navigate_frame_url_checked",
    "read_target_frame_snapshot_batch",
    "switch_to_frame_fast",
    "try_read_shell_sid_without_switch",
]
