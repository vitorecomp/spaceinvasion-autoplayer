"""Interactive DOM readiness checks for P0 escape-fast frame polling."""

from __future__ import annotations

from backend.core.hostile_fast import is_p0_escape_fast_active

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


__all__ = [
    "FRAME_PROBE_JS",
    "HF_SID_JS",
    "frame_html_usable_after_probe",
    "frame_ready_for_wait",
    "is_p0_interactive_dom_usable",
    "resolve_wait_poll_interval",
]
