"""DOM lookup, planet switching, and JS confirm() handling for `space_pass_claim`."""

from __future__ import annotations

import re

from selenium.common.exceptions import (
    NoAlertPresentException,
    NoSuchElementException,
    StaleElementReferenceException,
    UnexpectedAlertPresentException,
    WebDriverException,
)
from selenium.webdriver.common.by import By

from backend.core.bounded_poll import run_bounded_poll
from backend.core.redaction import redact_text
from backend.parsing.space_pass import (
    SpacePassControl,
    SpacePassData,
    SpacePassTask,
    is_forbidden_space_pass_control,
    space_pass_control_to_dict,
    space_pass_task_to_dict,
)
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client._protocols import SELENIUM_NAV_ERRORS, WebElementLike
from backend.session.executor._planet_state import (
    confirmed_planet_mismatch_id,
    extract_selected_planet_id,
    record_observed_planet,
)
from backend.session.executor._protocols import BrowserClientLike, ExecutorContext
from backend.session.executor._types import call_with_interactive_priority
from backend.session.executor.planet_select import PlanetSelector
from backend.session.limiter import RateLimitError

_CONTROL_SELECTOR: str = "a, button, input, [onclick]"
_DIGIT_URPLASMA_RE: re.Pattern[str] = re.compile(r"\d[\d.,\s]*urplasma", re.IGNORECASE | re.ASCII)
_UNSAFE_CONFIRM_TERMS: tuple[str, ...] = ("urplasma", "vip", "buy")
SECURITY_ERRORS: tuple[type[BaseException], ...] = (AntiBotChallengeError, RateLimitError, SpaceInvasionAuthError)
_POST_CLICK_POLL_S: float = 2.0
_POST_CLICK_STEP_S: float = 0.1


def is_safe_space_pass_confirm_text(text: str) -> bool:
    """Return True iff JS `confirm()` text mentions no Urplasma amount, urplasma, vip, or buy."""
    low = str(text or "").lower()
    if _DIGIT_URPLASMA_RE.search(low):
        return False
    return not any(term in low for term in _UNSAFE_CONFIRM_TERMS)


def resolve_space_pass_task(data: SpacePassData, query: int | str) -> tuple[SpacePassTask | None, str | None]:
    """Resolve a Space Pass task by 0-based index or case-insensitive name substring."""
    tasks = data.tasks
    if isinstance(query, int) and not isinstance(query, bool):
        if 0 <= query < len(tasks):
            return tasks[query], None
        return None, f"Space Pass task index {query} out of range (found {len(tasks)} task(s))."
    needle = str(query or "").strip().lower()
    if not needle:
        return None, "Space Pass task selector must be a non-empty name substring or integer index."
    exact = [t for t in tasks if t.name.strip().lower() == needle]
    if len(exact) == 1:
        return exact[0], None
    matches = [t for t in tasks if needle in t.name.lower()]
    if len(matches) == 1:
        return matches[0], None
    if len(matches) > 1:
        return None, f"Ambiguous Space Pass task {query!r}; matched: {', '.join(t.name for t in matches)}."
    if needle.isascii() and needle.isdigit() and 0 <= (idx := int(needle)) < len(tasks):
        return tasks[idx], None
    avail = ", ".join(t.name for t in tasks) or "none"
    return None, f"No Space Pass task matching {query!r}. Available: {avail}."


def build_space_pass_claim_details(
    *,
    data: SpacePassData | None,
    page_pid: int | None,
    task: SpacePassTask | None = None,
    task_html: str | None = None,
    after_data: SpacePassData | None = None,
    after_task: SpacePassTask | None = None,
    control_disappeared: bool | None = None,
    confirm_handled: str | None = None,
    confirm_text: str | None = None,
    clicked_control: SpacePassControl | None = None,
    claimed_task: tuple[str, str] | None = None,
) -> dict[str, object]:
    """Build redacted structured inspection/outcome details for `space_pass_claim`."""
    latest_data = after_data if after_data is not None else data
    parsed_page: dict[str, object] | None = (
        {
            "runtime": {"text": latest_data.runtime_text, "seconds": latest_data.runtime_seconds},
            "tasks": [
                {**space_pass_task_to_dict(t), "free_collected_hint": bool(t.free_collected_hint)}
                for t in latest_data.tasks
            ],
        }
        if latest_data is not None
        else None
    )
    free_eligible = [c for c in task.controls if c.row == "free" and not c.forbidden] if task is not None else []
    details: dict[str, object] = {
        "page_planet_id": page_pid,
        "runtime": {"text": data.runtime_text, "seconds": data.runtime_seconds} if data is not None else None,
        "task": space_pass_task_to_dict(task) if task is not None else None,
        "controls": [space_pass_control_to_dict(c) for c in task.controls] if task is not None else [],
        "eligible_free_control_count": len(free_eligible),
        "task_html": task_html,
        "after_task": space_pass_task_to_dict(after_task) if after_task is not None else None,
        "control_disappeared": control_disappeared,
        "confirm_handled": confirm_handled,
        "confirm_text": redact_text(confirm_text) if confirm_text is not None else None,
        "clicked_control": space_pass_control_to_dict(clicked_control) if clicked_control is not None else None,
        "parsed_space_pass": parsed_page,
    }
    if claimed_task is not None:
        details["claimed_period"] = claimed_task[0]
        details["claimed_name"] = claimed_task[1]
    return details


def open_space_pass_page(
    ctx: ExecutorContext,
    selector: PlanetSelector,
    client: BrowserClientLike,
    *,
    requested_pid: int | None,
) -> tuple[str, int | None, str | None]:
    """Load `internalSpacePass` and switch `<select name='planet'>` when `requested_pid` is given."""
    call_with_interactive_priority(client.ensure_in_game)
    nav_raw = call_with_interactive_priority(client.navigate_menu, "internalSpacePass")
    html = nav_raw if isinstance(nav_raw, str) else ""
    page_pid = extract_selected_planet_id(html, "internalSpacePass")
    if page_pid is not None:
        record_observed_planet(ctx, page_pid, confirmed=True)
    if requested_pid is not None and requested_pid > 0:
        switched = False
        if page_pid != requested_pid:
            switched, updated_html = selector.select_planet_if_needed(client, requested_pid, html=html)
            if switched and updated_html:
                html = updated_html
                page_pid = extract_selected_planet_id(html, "internalSpacePass") or ctx.observed_active_planet_id
        mismatch = confirmed_planet_mismatch_id(ctx, requested_pid)
        if (
            mismatch is not None
            or (page_pid is not None and page_pid != requested_pid)
            or (page_pid != requested_pid and not switched)
        ):
            return (
                html,
                page_pid,
                f"Aborted: failed to select planet {requested_pid} on internalSpacePass (observed={page_pid}).",
            )
    return html, page_pid, None


def _norm_ws(raw: str | None) -> str:
    return " ".join(str(raw or "").split())


def _href_matches(live_href: str | None, expected_href: str | None) -> bool:
    if expected_href is None:
        return live_href is None or live_href == ""
    if live_href is None:
        return False
    red_live, red_exp = redact_text(live_href).strip(), redact_text(expected_href).strip()
    if red_live == red_exp:
        return True
    if not red_exp.lower().startswith(("http://", "https://", "javascript:")):
        return red_live.endswith("/" + red_exp.lstrip("/")) or red_live.endswith(red_exp)
    return False


def _live_control_matches(el: WebElementLike, target: SpacePassControl) -> bool:
    try:
        raw_txt = _norm_ws(el.text)
        if not raw_txt and target.tag == "input":
            raw_txt = _norm_ws(el.get_attribute("value") or el.get_attribute("aria-label") or el.get_attribute("title"))
        raw_href, raw_onclick = el.get_attribute("href"), el.get_attribute("onclick")
    except SELENIUM_NAV_ERRORS:
        return False
    red_txt = redact_text(raw_txt)
    red_onclick = redact_text(raw_onclick).strip() if raw_onclick is not None else None
    exp_onclick = redact_text(target.onclick).strip() if target.onclick is not None else None
    if red_txt != target.text or not _href_matches(raw_href, target.href) or red_onclick != exp_onclick:
        return False
    live_hay = f"{red_txt} {raw_href or ''} {raw_onclick or ''}".lower()
    return "getpass" not in live_hay and not is_forbidden_space_pass_control(
        row="free", text=red_txt, href=raw_href, onclick=raw_onclick
    )


def find_live_space_pass_control(
    client: BrowserClientLike,
    target: SpacePassControl,
    *,
    doc_idx: int,
) -> tuple[WebElementLike | None, str | None]:
    """Locate the unique live DOM element in `F_Hauptframe` matching `target` and passing safety checks."""
    try:
        client._switch_frame("F_Hauptframe")
        live_all = list(client.driver.find_elements(By.CSS_SELECTOR, _CONTROL_SELECTOR))
    except SECURITY_ERRORS:
        raise
    except (NoSuchElementException, StaleElementReferenceException, WebDriverException) as exc:
        return None, f"Aborted: failed to locate free control in live DOM ({type(exc).__name__})."
    matched_pairs = [(i, el) for i, el in enumerate(live_all) if _live_control_matches(el, target)]
    if len(matched_pairs) == 1:
        return matched_pairs[0][1], None
    if len(matched_pairs) > 1:
        for i, el in matched_pairs:
            if i == doc_idx:
                return el, None
        return None, f"Aborted: {len(matched_pairs)} live DOM elements matched free control; refusing to guess."
    return None, "Aborted: free reward control not found in live DOM."


def poll_space_pass_confirm_or_nav(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    nav_token: str | None,
) -> tuple[str, str | None, bool, str | None]:
    """Poll briefly for JS `confirm()` or frame navigation; dismiss unsafe confirm prompts immediately."""

    def _step() -> tuple[bool, tuple[str, str | None, bool, str | None] | None]:
        try:
            alert = client.driver.switch_to.alert
            alert_txt = redact_text(str(alert.text or ""))
            if is_safe_space_pass_confirm_text(alert_txt):
                alert.accept()
                return True, ("accepted", alert_txt, False, None)
            alert.dismiss()
            return True, ("dismissed", alert_txt, False, f"Aborted: dismissed unsafe confirm dialog ({alert_txt}).")
        except (NoAlertPresentException, AttributeError):
            pass
        if nav_token is not None:
            try:
                client._switch_frame("F_Hauptframe")
                if client.driver.execute_script("return (window.__siNavToken || '');") != nav_token:
                    return True, ("none", None, True, None)
            except UnexpectedAlertPresentException:
                return False, None
            except SECURITY_ERRORS:
                raise
            except SELENIUM_NAV_ERRORS:
                pass
        return False, None

    res, timed_out = run_bounded_poll(
        _step,
        timeout_s=_POST_CLICK_POLL_S,
        poll_s=_POST_CLICK_STEP_S,
        wait_label="space_pass.confirm_or_nav",
        clock_fn=ctx.clock,
        sleep_fn=ctx.sleeper,
        emit_timeout_event=False,
    )
    if not timed_out and res is not None:
        return res
    return "none", None, False, None


def read_after_space_pass_claim_html(
    client: BrowserClientLike,
    *,
    nav_token: str | None,
    expect_nav: bool,
) -> str:
    """Wait for frame reload (or read live DOM) after a free-reward claim click."""
    if expect_nav:
        return str(
            client._wait_frame_ready("F_Hauptframe", expected_action="internalSpacePass", nav_token=nav_token) or ""
        )
    try:
        client._switch_frame("F_Hauptframe")
        html = str(client.driver.page_source or "")
    except SECURITY_ERRORS:
        raise
    except SELENIUM_NAV_ERRORS:
        html = ""
    if html:
        client._check_page_guards(html)
        return html
    nav_raw = call_with_interactive_priority(client.navigate_menu, "internalSpacePass")
    return nav_raw if isinstance(nav_raw, str) else ""


__all__ = [
    "SECURITY_ERRORS",
    "build_space_pass_claim_details",
    "find_live_space_pass_control",
    "is_safe_space_pass_confirm_text",
    "open_space_pass_page",
    "poll_space_pass_confirm_or_nav",
    "read_after_space_pass_claim_html",
    "resolve_space_pass_task",
]
