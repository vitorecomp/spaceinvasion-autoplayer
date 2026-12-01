"""Interactive DOM readiness checks for P0 escape-fast frame polling."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import wraps
import json
import threading
from typing import NoReturn, Protocol
import weakref

from bs4 import BeautifulSoup
from selenium.common.exceptions import NoSuchFrameException, StaleElementReferenceException, WebDriverException

from backend.core.bounded_poll import (
    SyncBudgetTimeoutError,
    get_active_poll_deadline_remaining,
    run_bounded_poll,
    was_active_poll_deadline_triggered,
)
from backend.core.hostile_fast import is_p0_escape_fast_active
from backend.core.page_purpose import current_requested_page
from backend.core.page_timing import dom_ipc_scope, normalize_page_kind, timed_deliberate_sleep
from backend.session.auth import SpaceInvasionAuthError
from backend.session.client._guards_diag import is_renderer_timeout
from backend.session.client._protocols import (
    SELENIUM_NAV_ERRORS,
    client_monotonic,
    client_sleep,
    is_real_selenium_driver,
)

_NAV_JS: str = (
    "((typeof performance!=='undefined'&&performance.getEntriesByType)?(function(){var e=performance.getEntriesByType("
    "'navigation')[0];return e?{rs:Number(e.responseStart||0),re:Number(e.responseEnd||0),"
    "di:Number(e.domInteractive||0),dc:Number(e.domComplete||0)}:null;})():null)"
)
NAV_TIMING_PROBE_JS: str = f"return {_NAV_JS};"
FRAME_PROBE_JS: str = (
    "return {ready:String(document.readyState||''),href:String(location.href||''),"
    "token:(typeof window.__siNavToken==='string')?window.__siNavToken:null,"
    f"fid:(window.frameElement?String(window.frameElement.id||window.frameElement.name||''):'__top__'),nav:{_NAV_JS}}};"
)
PLANETS_RELOAD_PROBE_JS: str = (
    "var jc=document.getElementById('json-container'),p=Boolean(window.__siReloadPending),f=window.frameElement,"
    "r=String(document.readyState||''),h=Boolean(jc),w=!p&&(r==='complete'||(r==='interactive'&&h)),"
    f"root=document.documentElement||document.body;return {{pending:p,ready:r,has_json:h,nav:w?{_NAV_JS}:null,"
    "html:(w&&root)?String(root.outerHTML||''):'',fid:f?String(f.id||f.name||''):'__top__'};"
)
HF_SID_JS: str = (
    "if(window.sid)return String(window.sid);if(window.SI_TPL&&SI_TPL.galaxyMap&&SI_TPL.galaxyMap.sid)return String("
    "SI_TPL.galaxyMap.sid);var a=document.querySelector('a[href*=\"sid=\"]');if(a&&a.href)return String(a.href);"
    "var oc=document.querySelector('[onclick*=\"sid=\"]');return oc?String(oc.getAttribute('onclick')||''):'';"
)
_INTERACTIVE_ANCHORS: dict[str, tuple[str, ...]] = {
    "internalsendfleetfinish": ("success", "fleeterr", "internalfleet", "internalsendfleet", "<form", "</table>"),
    "internalhome": ("fadata", "si_tpl.headerload", "fleetactions", "planet-chooser", "sp-own-", "active factor"),
    "internalweaponfactory": ("internalbuilditem", "buildship", 'name="ship', "name='ship", "type=ship"),
    "internalbuildings": ("internalbuilditem", "type=building", "buildings-panel", "planet-chooser"),
    "internalresearch": ("type=research", "internalbuilditem", "planet-chooser", 'name="fselect"'),
    "internaleconomy": ("ecooverview", 'id="ress"', 'name="resource1"', "setting-multi", "planet-chooser"),
    "internaltransmitter": ('id="tm.form"', "id='tm.form'", "si_tpl.idt", "tm.submit", "internaltransmitter"),
    "internalspacepass": ("internalspacepass", "getreward", "spacepass", "space-pass", "planet-chooser"),
    "internalmessages": ("internalmessages", "showspionagereport", "showbattlereport", 'name="todo', "<table"),
    "internalgalaxy": ('name="galaxy"', "name='galaxy'", "si_tpl.galaxy"),
    "internaldetail": ("<table", "<form", "internaldetail"),
    "internalsynth": ("si_tpl.synth",),
    "internaltoplist": ("internaltoplist", "toplist"),
    "internalspecs": ("tier ", "internalspecs", "planet-chooser"),
    "internaltrade": ("<form", "planet-chooser", "internaltrade"),
    "internalshop": ("internalshop", "planet-chooser", "global-urplasma"),
    "internaluniverse": ("uni-quests", "internaluniverse", "planet-chooser"),
    "internalsettings": ("internalsettings", "planet"),
}
_NEEDS_FORM = frozenset({"internalfleet", "internalsendfleet", "internalweaponfactory"})
_EARLY_OK = frozenset(_INTERACTIVE_ANCHORS) | _NEEDS_FORM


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


def is_frame_switch_recovery_error(exc: BaseException) -> bool:
    """Return True when `exc` signals lost/stale frame focus recoverable by re-switching."""
    if isinstance(exc, (NoSuchFrameException, StaleElementReferenceException)):
        return True
    if not isinstance(exc, WebDriverException) or is_renderer_timeout(exc):
        return False
    m = str(exc or "").lower()
    keys = ("context was destroyed", "cannot find context", "frame detached", "frame was detached")
    return any(k in m for k in keys)


def extract_json_container_from_html(html: str | None) -> str | None:
    """Extract non-empty `#json-container` text from frame HTML without extra WebDriver IPC."""
    if not isinstance(html, str) or "json-container" not in html:
        return None
    node = BeautifulSoup(html, "html.parser").find(id="json-container")
    txt = node.get_text() if node is not None else ""
    return txt if txt.strip() else None


def is_planets_interactive_html_usable(*, has_json: object, html: str | None) -> bool:
    """Return True when `F_planets` `interactive` HTML ends cleanly (`</html>`) with valid JSON."""
    try:
        ok = bool(has_json and isinstance(html, str) and "</html>" in html.lower())
        return bool(ok and (raw := extract_json_container_from_html(html)) and isinstance(json.loads(raw), dict))
    except (ValueError, TypeError):
        return False


def _resolve_interactive_action(expected_action: str | None, href: str) -> str:
    act = normalize_page_kind(expected_action or href, fallback="").lower() if (expected_action or href) else ""
    return "" if (not expected_action and act == "indexinternal.es") else act


def can_accept_interactive_early(expected_action: str | None, href: str) -> bool:
    """Return True when `expected_action`/`href` maps to a page with verified `interactive` anchors."""
    return "fleeterr." in str(href or "").lower() or _resolve_interactive_action(expected_action, href) in _EARLY_OK


def _interactive_prep(href: str, html: str, *, allow_close: bool) -> str | bool:
    html_s = str(html or "")
    if "fleeterr." in str(href or "").lower():
        return len(html_s) >= 16
    html_l = html_s.lower() if len(html_s) >= 64 else ""
    ok = bool(html_l) and ("</html>" in html_l or (allow_close and ("</form>" in html_l or "</body>" in html_l)))
    return html_l if ok else False


def is_p0_interactive_dom_usable(expected_action: str | None, href: str, html: str) -> bool:
    """Return True when a P0 frame in `readyState=='interactive'` has complete usable form/table HTML."""
    if isinstance(html_l := _interactive_prep(href, html, allow_close=True), bool):
        return html_l
    exp = str(expected_action or "").strip().lower()
    if exp == "internalfleet":
        has_i = ("<input" in html_l) or ("<select" in html_l)
        return has_i and (('name="fleet"' in html_l) or ("internalsendfleet" in html_l) or ("<form" in html_l))
    if exp == "internalsendfleet":
        return ("<form" in html_l) or ("internalsendfleetfinish" in html_l) or ("</table>" in html_l)
    return ("</html>" in html_l) or ("</table>" in html_l) or ("</body>" in html_l)


def is_interactive_dom_usable(expected_action: str | None, href: str, html: str) -> bool:
    """Return True when non-P0 `interactive` frame HTML has closing `</html>` and page anchor."""
    if isinstance(html_l := _interactive_prep(href, html, allow_close=False), bool):
        return html_l
    act = _resolve_interactive_action(expected_action, str(href or "").lower())
    if "fleeterr" in html_l and act in ("internalfleet", "internalsendfleet", "internalsendfleetfinish"):
        return True
    if act in _NEEDS_FORM and ("<form" not in html_l or "</form>" not in html_l):
        return False
    if act == "internalfleet":
        return all(f'name="{k}"' in html_l or f"name='{k}'" in html_l for k in ("gal", "sun", "pla"))
    if act == "internalsendfleet":
        toks = ("internalsendfleet", "step=launch", 'name="mission"', 'id="send_fleet_form"')
        return "submit" in html_l and any(t in html_l for t in toks)
    return bool((anchors := _INTERACTIVE_ANCHORS.get(act)) and any(t in html_l for t in anchors))


def frame_ready_for_wait(
    ready: object, *, recovered_timeout: bool, p0_fast: bool, allow_interactive: bool = False
) -> bool:
    """Return True when probe `readyState` allows inspecting frame HTML."""
    return ready == "complete" or (ready == "interactive" and (recovered_timeout or p0_fast or allow_interactive))


def frame_html_usable_after_probe(
    ready: object, *, recovered_timeout: bool, p0_fast: bool, expected_action: str | None, href: str, html: str
) -> bool:
    """Return True when inspected HTML satisfies `complete`, P0 `interactive`, or verified `interactive` rules."""
    if ready == "complete" or recovered_timeout:
        return True
    return ready == "interactive" and (is_p0_interactive_dom_usable if p0_fast else is_interactive_dom_usable)(
        expected_action, href, html
    )


def resolve_wait_poll_interval() -> float:
    """Use tighter 50ms frame polling on live P0 escapes, keeping 200ms elsewhere."""
    return 0.05 if is_p0_escape_fast_active() else 0.2


def _is_sync_low(grace_s: float) -> bool:
    rem = get_active_poll_deadline_remaining()
    return was_active_poll_deadline_triggered() or (rem is not None and rem <= grace_s)


def raise_if_frame_sync_budget_low(frame_id: str, expected_action: str | None, exc: BaseException) -> None:
    """Abort a slow renderer wait early when an active tick/message sync budget is expired or nearly out."""
    if _is_sync_low(0.5):
        raise SyncBudgetTimeoutError(
            f"Sync budget expired during renderer timeout on {frame_id} ({expected_action or 'ready'})."
        ) from exc


def raise_frame_wait_timeout(frame_id: str, expected_action: str | None) -> NoReturn:
    """Raise `SyncBudgetTimeoutError` when bounded by sync budget, otherwise `SpaceInvasionAuthError`."""
    label = f"{frame_id} ({expected_action or 'ready'})"
    if _is_sync_low(0.0):
        raise SyncBudgetTimeoutError(f"Sync budget expired waiting for frame {label}.")
    raise SpaceInvasionAuthError(f"Timed out waiting for frame {label}.")


def normalize_sid_query(raw_sid: str) -> str:
    """Normalize a raw SpaceInvasion session identifier into `sid=<token>` or empty string."""
    cleaned = str(raw_sid or "").strip().lstrip("?&")
    token = cleaned[4:].strip() if cleaned.lower().startswith("sid=") else cleaned
    return f"sid={token}" if token else ""


class _NavRetryProto(Protocol):
    def recover_renderer_timeout(self) -> None: ...
    def try_read_landed_frame(
        self, frame_id: str, expected_action: str | None, *, nav_token: str | None = None
    ) -> str | None: ...


def recover_nav_timeout(
    nav: _NavRetryProto,
    frame_id: str,
    action: str,
    nav_exc: BaseException,
    attempt: int,
    nav_token: str | None,
    verb: str,
) -> str | None:
    """Recover once on renderer timeout during navigation or raise auth/sync-budget error on retry exhaustion."""
    if not is_renderer_timeout(nav_exc):
        raise nav_exc
    raise_if_frame_sync_budget_low(frame_id, action, nav_exc)
    if attempt >= 1:
        raise SpaceInvasionAuthError(f"Renderer timed out {verb} {action}.") from nav_exc
    nav.recover_renderer_timeout()
    landed = nav.try_read_landed_frame(frame_id, action, nav_token=nav_token)
    if landed is None:
        raise_if_frame_sync_budget_low(frame_id, action, nav_exc)
    return landed


def extract_probe_nav_timing(probe: object) -> Mapping[str, object] | None:
    """Extract `{rs, re, di, dc}` NavigationTiming dict from compound probe response when present."""
    raw = probe.get("nav") if isinstance(probe, Mapping) else None
    return raw if isinstance(raw, Mapping) else None


def read_live_nav_timing(driver: object) -> Mapping[str, object] | None:
    """Read `PerformanceNavigationTiming` in the current frame ONLY for real Selenium drivers."""
    if not is_real_selenium_driver(driver):
        return None
    try:
        with dom_ipc_scope():
            raw = driver.execute_script(NAV_TIMING_PROBE_JS)  # type: ignore[attr-defined]
        return raw if isinstance(raw, Mapping) else None
    except SELENIUM_NAV_ERRORS:
        return None


def resolve_wait_page_kind(expected_action: object, href: str, frame_id: str) -> str:
    """Resolve canonical low-cardinality `page_kind` for a frame wait completion."""
    if expected_action:
        return normalize_page_kind(expected_action)
    if href and (by_href := normalize_page_kind(href, fallback="")) and by_href != "indexinternal.es":
        return by_href
    return normalize_page_kind(current_requested_page() or frame_id)


def timed_client_sleep(seconds: float) -> float:
    """Sleep via `client_sleep` while attributing deliberate delay `(d)` onto the active page load."""
    return timed_deliberate_sleep(client_sleep, seconds, clock_fn=client_monotonic)


def make_poll_sleep_tracker(sleep_fn: Callable[[float], None]) -> tuple[Callable[[float], None], list[float]]:
    """Wrap a poll `sleep_fn` so total sleep waiting inside `run_bounded_poll` is recorded cleanly."""
    slept = [0.0]

    def _tracked_sleep(secs: float) -> None:
        slept[0] += max(0.0, float(secs))
        sleep_fn(secs)

    return _tracked_sleep, slept


def poll_client_bounded(
    step_fn: Callable[[], tuple[bool, str]],
    *,
    timeout_s: float,
    poll_s: float,
    max_timeout_s: float,
    wait_label: str,
    sleep_fn: Callable[[float], None],
) -> tuple[str, bool]:
    """Run bounded poll with `client_monotonic` and coerce result cleanly to `(str, timed_out)`."""
    out, timed = run_bounded_poll(
        step_fn,
        timeout_s=timeout_s,
        poll_s=poll_s,
        max_timeout_s=max_timeout_s,
        wait_label=wait_label,
        clock_fn=client_monotonic,
        sleep_fn=sleep_fn,
        emit_timeout_event=True,
    )
    return str(out or ""), timed
