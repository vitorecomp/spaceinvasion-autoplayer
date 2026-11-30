"""Interactive DOM readiness checks for P0 escape-fast frame polling."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import NoReturn, Protocol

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

NAV_TIMING_PROBE_JS: str = (
    "if (typeof performance === 'undefined' || !performance.getEntriesByType) return null;"
    "var e = performance.getEntriesByType('navigation')[0];"
    "return e ? {rs: Number(e.responseStart || 0), re: Number(e.responseEnd || 0), "
    "di: Number(e.domInteractive || 0), dc: Number(e.domComplete || 0)} : null;"
)

FRAME_PROBE_JS: str = (
    "return {"
    "ready: String(document.readyState || ''), "
    "href: String(location.href || ''), "
    "token: (typeof window.__siNavToken === 'string') ? window.__siNavToken : null, "
    "nav: (typeof performance !== 'undefined' && performance.getEntriesByType) "
    "? (function(){var e = performance.getEntriesByType('navigation')[0]; "
    "return e ? {rs: Number(e.responseStart || 0), re: Number(e.responseEnd || 0), "
    "di: Number(e.domInteractive || 0), dc: Number(e.domComplete || 0)} : null;})() : null"
    "};"
)

HF_SID_JS: str = (
    "if (window.sid) return String(window.sid);"
    "if (window.SI_TPL && SI_TPL.galaxyMap && SI_TPL.galaxyMap.sid) return String(SI_TPL.galaxyMap.sid);"
    "var a = document.querySelector('a[href*=\"sid=\"]');"
    "if (a && a.href) return String(a.href);"
    "var oc = document.querySelector('[onclick*=\"sid=\"]');"
    "if (oc) return String(oc.getAttribute('onclick') || '');"
    "return '';"
)


def is_p0_interactive_dom_usable(expected_action: str | None, href: str, html: str) -> bool:
    """Return True when a P0 frame in `readyState=='interactive'` has complete usable form/table HTML."""
    html_s = str(html or "")
    href_l = str(href or "").lower()
    if "fleeterr." in href_l:
        return len(html_s) >= 16
    if len(html_s) < 64:
        return False
    html_l = html_s.lower()
    has_closed_markup = "</html>" in html_l or "</form>" in html_l or "</body>" in html_l
    if not has_closed_markup:
        return False
    exp = str(expected_action or "").strip().lower()
    if exp == "internalfleet":
        has_fleet_form = ('name="fleet"' in html_l) or ("internalsendfleet" in html_l) or ("<form" in html_l)
        has_inputs = ("<input" in html_l) or ("<select" in html_l)
        return has_fleet_form and has_inputs
    if exp == "internalsendfleet":
        return ("<form" in html_l) or ("internalsendfleetfinish" in html_l) or ("</table>" in html_l)
    return ("</html>" in html_l) or ("</table>" in html_l) or ("</body>" in html_l)


def frame_ready_for_wait(
    ready: object,
    *,
    recovered_timeout: bool,
    p0_fast: bool,
) -> bool:
    """Return True when probe `readyState` allows inspecting frame HTML."""
    if ready == "complete":
        return True
    return ready == "interactive" and (recovered_timeout or p0_fast)


def frame_html_usable_after_probe(
    ready: object,
    *,
    recovered_timeout: bool,
    p0_fast: bool,
    expected_action: str | None,
    href: str,
    html: str,
) -> bool:
    """Return True when the inspected HTML satisfies strict `"complete"` or usable P0 `"interactive"` rules."""
    if ready == "complete" or recovered_timeout:
        return True
    return ready == "interactive" and p0_fast and is_p0_interactive_dom_usable(expected_action, href, html)


def resolve_wait_poll_interval() -> float:
    """Use tighter 50ms frame polling on live P0 escapes, keeping 200ms elsewhere."""
    return 0.05 if is_p0_escape_fast_active() else 0.2


def raise_if_frame_sync_budget_low(frame_id: str, expected_action: str | None, exc: BaseException) -> None:
    """Abort a slow renderer wait early when an active tick/message sync budget is expired or nearly out."""
    if was_active_poll_deadline_triggered() or (
        (rem_sync := get_active_poll_deadline_remaining()) is not None and rem_sync <= 0.5
    ):
        raise SyncBudgetTimeoutError(
            f"Sync budget expired during renderer timeout on {frame_id} ({expected_action or 'ready'})."
        ) from exc


def raise_frame_wait_timeout(frame_id: str, expected_action: str | None) -> NoReturn:
    """Raise `SyncBudgetTimeoutError` when bounded by sync budget, otherwise `SpaceInvasionAuthError`."""
    label = f"{frame_id} ({expected_action or 'ready'})"
    if was_active_poll_deadline_triggered() or (
        (rem_sync := get_active_poll_deadline_remaining()) is not None and rem_sync <= 0.0
    ):
        raise SyncBudgetTimeoutError(f"Sync budget expired waiting for frame {label}.")
    raise SpaceInvasionAuthError(f"Timed out waiting for frame {label}.")


def normalize_sid_query(raw_sid: str) -> str:
    """Normalize a raw SpaceInvasion session identifier into `sid=<token>` or empty string."""
    cleaned = str(raw_sid or "").strip().lstrip("?&")
    if not cleaned:
        return ""
    if cleaned.lower().startswith("sid="):
        token = cleaned[4:].strip()
        return f"sid={token}" if token else ""
    return f"sid={cleaned}"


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
    if not isinstance(probe, Mapping):
        return None
    raw_nav = probe.get("nav")
    return raw_nav if isinstance(raw_nav, Mapping) else None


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
    if href:
        by_href = normalize_page_kind(href, fallback="")
        if by_href and by_href != "indexinternal.es":
            return by_href
    req = current_requested_page()
    if req:
        return normalize_page_kind(req)
    return normalize_page_kind(frame_id)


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


__all__ = [
    "FRAME_PROBE_JS",
    "HF_SID_JS",
    "NAV_TIMING_PROBE_JS",
    "extract_probe_nav_timing",
    "frame_html_usable_after_probe",
    "frame_ready_for_wait",
    "is_p0_interactive_dom_usable",
    "make_poll_sleep_tracker",
    "normalize_sid_query",
    "poll_client_bounded",
    "raise_frame_wait_timeout",
    "raise_if_frame_sync_budget_low",
    "read_live_nav_timing",
    "recover_nav_timeout",
    "resolve_wait_page_kind",
    "resolve_wait_poll_interval",
    "timed_client_sleep",
]
