"""Per-session-state cached active iframe focus tracking (`get_tracked_frame`, `mark_tracked_frame`)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import wraps
import threading
import weakref

from backend.core.page_timing import dom_ipc_scope, page_nav_trigger_scope
from backend.session.auth import SpaceInvasionAuthError
from backend.session.client._protocols import SELENIUM_NAV_ERRORS, WebDriverLike, client_monotonic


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


_FRAME_NAV_HREF_JS: str = (
    "var f = window.frameElement; var fid = f ? String(f.id || f.name || '') : '__top__'; "
    "if (fid !== arguments[1]) { return {ok: false, fid: fid || '__unnamed__'}; } "
    "location.href = arguments[0]; return {ok: true, fid: fid};"
)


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
    "get_tracked_frame",
    "mark_tracked_frame",
    "navigate_frame_url_checked",
    "read_target_frame_snapshot_batch",
]
