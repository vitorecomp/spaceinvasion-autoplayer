"""Interactive DOM readiness checks for P0 escape-fast frame polling."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import json
import logging
from typing import NoReturn, Protocol

from bs4 import BeautifulSoup
from selenium.common.exceptions import NoSuchFrameException, StaleElementReferenceException, WebDriverException

from backend.core.bounded_poll import (
    SyncBudgetTimeoutError,
    get_active_poll_deadline_remaining,
    run_bounded_poll,
    was_active_poll_deadline_triggered,
)
from backend.core.coercion import coerce_finite_float
from backend.core.page_purpose import current_requested_page
from backend.core.page_timing import (
    active_pending_page_kind,
    dom_ipc_scope,
    normalize_page_kind,
    pause_nav_wait_for_dom_read,
    timed_deliberate_sleep,
)
from backend.session.auth import SpaceInvasionAuthError
from backend.session.client._frame_wait_diag import build_frame_wait_timeout_error
from backend.session.client._frames_focus import get_tracked_frame as get_tracked_frame
from backend.session.client._frames_focus import mark_tracked_frame as mark_tracked_frame
from backend.session.client._guards_diag import is_renderer_timeout
from backend.session.client._protocols import (
    SELENIUM_NAV_ERRORS,
    client_monotonic,
    client_sleep,
    is_real_selenium_driver,
)

_LOGGER = logging.getLogger(__name__)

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
    "internalsendfleetfinish": tuple(
        "success fleeterr internalfleet internalsendfleet <form </table> si_tpl.headerload planet-chooser sp-own- error-box info-box".split()
    ),
    "internalhome": ("fadata", "si_tpl.headerload", "fleetactions", "planet-chooser", "sp-own-", "active factor"),
    "internalweaponfactory": ("internalbuilditem", "buildship", 'name="ship', "name='ship", "type=ship"),
    "internalbuildings": ("internalbuilditem", "type=building", "buildings-panel", "planet-chooser"),
    "internalresearch": ("type=research", "internalbuilditem", "planet-chooser", 'name="fselect"'),
    "internaleconomy": ("ecooverview", 'id="ress"', 'name="resource1"', "setting-multi", "planet-chooser"),
    "internaltransmitter": ('id="tm.form"', "id='tm.form'", "si_tpl.idt", "tm.submit", "internaltransmitter"),
    "internalspacepass": ("internalspacepass", "getreward", "spacepass", "space-pass", "planet-chooser"),
    "internalgalaxy": ('name="galaxy"', "name='galaxy'", "si_tpl.galaxy"),
    "internaldetail": ("<table", "<form", "internaldetail"),
    "internalsynth": ("si_tpl.synth",),
    "internaltoplist": ("internaltoplist", "toplist"),
    "internalspecs": ("tier ", "internalspecs", "planet-chooser"),
    "internaltrade": ("<form", "planet-chooser", "internaltrade"),
    "internalshop": ("internalshop", "planet-chooser", "global-urplasma"),
    "internaleventshop": ("buy_pack(", 'name="hrobot"', 'id="robot"', "gold-amount", "planet-chooser"),
    "internaluniverse": ("uni-quests", "internaluniverse", "planet-chooser"),
    "internalsettings": ("internalsettings", "planet"),
}
_NEEDS_FORM = frozenset({"internalfleet", "internalsendfleet", "internalweaponfactory"})
_EARLY_OK = frozenset(_INTERACTIVE_ANCHORS) | _NEEDS_FORM
_STEP2_LAUNCH_TOKENS = ("submit", 'id="gobutton"', "id='gobutton'", "fleet-start-button", "startfleet(")
_STEP2_FORM_TOKENS = tuple(
    'internalsendfleet step=launch name="mission" name=\'mission\' id="send_fleet_form" name="todo" name=\'todo\' gofleet( id="fleet" name="fleet" name=\'fleet\''.split()
)
_STEP2_BLOCK_TOKENS = ("error-box", "(forbidden)", "(verboten)")
_EARLY_FINISH = frozenset("indexinternal.es internalsendfleet internalsendfleetfinish internalfleet".split())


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


def resolve_interactive_wait_action(expected_action: str | None, href: str, page_kind_hint: str = "") -> str | None:
    """Use `page_kind_hint` for bare `indexInternal.es` POSTs or `internalSendFleetFinish` redirects."""
    if expected_action:
        return expected_action
    href_l = str(href or "").lower()
    hint_act = normalize_page_kind(page_kind_hint, fallback="").lower() if page_kind_hint else ""
    if hint_act == "internalsendfleetfinish" and (
        "fleeterr." in href_l
        or ("indexinternal.es" in href_l and normalize_page_kind(href_l, fallback="").lower() in _EARLY_FINISH)
    ):
        return page_kind_hint
    if "indexinternal.es" in href_l and "action=" not in href_l and hint_act in _EARLY_OK:
        return page_kind_hint
    return expected_action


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


def _is_step2_interactive_usable(html_l: str) -> bool:
    if any(b in html_l for b in _STEP2_BLOCK_TOKENS) and ('name="todo"' in html_l or 'id="fleet"' in html_l):
        return True
    return any(b in html_l for b in _STEP2_LAUNCH_TOKENS) and any(f in html_l for f in _STEP2_FORM_TOKENS)


def is_interactive_dom_usable(expected_action: str | None, href: str, html: str) -> bool:
    """Return True when non-P0 `interactive` frame HTML has closing tag (`</body>`/`</form>`/`</html>`) and anchor."""
    if isinstance(html_l := _interactive_prep(href, html, allow_close=True), bool):
        return html_l
    act = _resolve_interactive_action(expected_action, str(href or "").lower())
    if "fleeterr" in html_l and act in ("internalfleet", "internalsendfleet", "internalsendfleetfinish"):
        return True
    if act in _NEEDS_FORM and ("<form" not in html_l or "</form>" not in html_l):
        return False
    if act == "internalfleet":
        return all(f'name="{k}"' in html_l or f"name='{k}'" in html_l for k in ("gal", "sun", "pla"))
    if act == "internalsendfleet":
        return _is_step2_interactive_usable(html_l)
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
    """Return tight 50ms frame polling interval for all frame waits."""
    return 0.05


def log_slow_frame_timing_if_needed(
    driver: object,
    page_kind: str,
    ready: object,
    allow_interactive: bool,
    nav_timing: Mapping[str, object] | None,
    wall_s: float,
    slept_s: float,
    *,
    trig_s: float = 0.0,
    wait_s: float | None = None,
) -> None:
    """Emit a concise breakdown when a live Chrome load (`trig_s + wait_s`) takes >= 1.5s (`WARNING` at >= 2.0s)."""
    trig = max(0.0, float(trig_s))
    wait = max(0.0, float(wall_s) - trig) if wait_s is None else max(0.0, float(wait_s))
    total = max(float(wall_s), trig + wait)
    if total < 1.5 or not is_real_selenium_driver(driver):
        return
    nt = nav_timing if isinstance(nav_timing, Mapping) else {}
    lvl = logging.WARNING if total >= 2.0 else logging.INFO
    _LOGGER.log(
        lvl,
        "frame_wait.slow page=%s ready=%s allow_interactive=%s wall_ms=%d trig_ms=%d wait_ms=%d re_ms=%d di_ms=%d dc_ms=%d sleep_ms=%d",
        page_kind,
        str(ready or ""),
        allow_interactive,
        int(round(total * 1000)),
        int(round(trig * 1000)),
        int(round(wait * 1000)),
        int(round(coerce_finite_float(nt.get("re"), 0.0))),
        int(round(coerce_finite_float(nt.get("di"), 0.0))),
        int(round(coerce_finite_float(nt.get("dc"), 0.0))),
        int(round(slept_s * 1000)),
    )


def _is_sync_low(grace_s: float) -> bool:
    rem = get_active_poll_deadline_remaining()
    return was_active_poll_deadline_triggered() or (rem is not None and rem <= grace_s)


def raise_if_frame_sync_budget_low(frame_id: str, expected_action: str | None, exc: BaseException) -> None:
    """Abort a slow renderer wait early when an active tick/message sync budget is expired or nearly out."""
    if _is_sync_low(0.5):
        raise SyncBudgetTimeoutError(
            f"Sync budget expired during renderer timeout on {frame_id} ({expected_action or 'ready'})."
        ) from exc


def raise_frame_wait_timeout(
    frame_id: str, expected_action: str | None, *, state: object | None = None, diag: object = None
) -> NoReturn:
    """Clear tracked frame focus (when provided), record diagnostics, and raise timeout error."""
    if state is not None:
        mark_tracked_frame(state, None)
    raise build_frame_wait_timeout_error(frame_id, expected_action, sync_low=_is_sync_low(0.0), diag=diag)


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
    return normalize_page_kind(active_pending_page_kind() or current_requested_page() or frame_id)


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


def check_frame_guards_paused(
    html: str,
    check_guards_fn: Callable[[str], None],
    check_portal_redirect_fn: Callable[..., None],
    redirect_msg: str,
) -> None:
    """Verify guards and portal redirect with nav-wait clock paused around DOM read."""
    with pause_nav_wait_for_dom_read():
        check_guards_fn(html)
        check_portal_redirect_fn(html, context_msg=redirect_msg)
