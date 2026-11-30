"""Interactive DOM readiness checks for P0 escape-fast frame polling."""

from __future__ import annotations

from typing import NoReturn, Protocol

from backend.core.bounded_poll import (
    SyncBudgetTimeoutError,
    get_active_poll_deadline_remaining,
    was_active_poll_deadline_triggered,
)
from backend.core.hostile_fast import is_p0_escape_fast_active
from backend.session.auth import SpaceInvasionAuthError
from backend.session.client._guards_diag import is_renderer_timeout

FRAME_PROBE_JS: str = (
    "return {"
    "ready: String(document.readyState || ''), "
    "href: String(location.href || ''), "
    "token: (typeof window.__siNavToken === 'string') ? window.__siNavToken : null"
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


__all__ = [
    "FRAME_PROBE_JS",
    "HF_SID_JS",
    "frame_html_usable_after_probe",
    "frame_ready_for_wait",
    "is_p0_interactive_dom_usable",
    "normalize_sid_query",
    "raise_frame_wait_timeout",
    "raise_if_frame_sync_budget_low",
    "recover_nav_timeout",
    "resolve_wait_poll_interval",
]
