"""DOM matching, safe JS confirm() handling, reload readback, and details builder for `internalSpecs`."""

from __future__ import annotations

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
from backend.core.specialization import (
    SpecializationCandidate,
    SpecializationPageData,
    is_safe_specialization_confirm_text,
    specialization_candidate_to_dict,
    specialization_deny_reason,
)
from backend.parsing.specialization import SPECIALIZATION_CONTROL_SELECTOR, parse_specialization_page
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client._protocols import SELENIUM_NAV_ERRORS, WebElementLike
from backend.session.executor._protocols import BrowserClientLike, ExecutorContext
from backend.session.executor._types import call_with_interactive_priority
from backend.session.limiter import RateLimitError

SECURITY_ERRORS: tuple[type[BaseException], ...] = (
    AntiBotChallengeError,
    RateLimitError,
    SpaceInvasionAuthError,
)
_POST_CLICK_POLL_S: float = 2.0
_POST_CLICK_STEP_S: float = 0.1


def _norm_ws(raw: object) -> str:
    return " ".join(str(raw or "").split())


def _href_matches(live_href: str | None, expected_href: str | None) -> bool:
    if expected_href is None:
        return live_href is None or live_href == ""
    if live_href is None:
        return False
    red_live = redact_text(live_href).strip()
    red_exp = redact_text(expected_href).strip()
    if red_live == red_exp:
        return True
    if not red_exp.lower().startswith(("http://", "https://", "javascript:")):
        return red_live.endswith("/" + red_exp.lstrip("/")) or red_live.endswith(red_exp)
    return False


def _live_element_matches_and_safe(el: WebElementLike, target: SpecializationCandidate) -> bool:
    try:
        raw_txt = _norm_ws(el.text)
        if not raw_txt:
            raw_txt = _norm_ws(
                el.get_attribute("value")
                or el.get_attribute("title")
                or el.get_attribute("aria-label")
                or el.get_attribute("alt")
            )
        raw_href = el.get_attribute("href")
        raw_onclick = el.get_attribute("onclick")
        raw_action = el.get_attribute("action")
        extra_attrs = " ".join(
            str(el.get_attribute(attr) or "") for attr in ("id", "name", "title", "aria-label", "value", "class")
        )
    except SELENIUM_NAV_ERRORS:
        return False

    red_txt = redact_text(raw_txt)[:200]
    red_onclick = redact_text(raw_onclick).strip()[:400] if raw_onclick is not None and raw_onclick.strip() else None
    exp_onclick = redact_text(target.onclick).strip()[:400] if target.onclick is not None else None
    if red_txt != target.text or not _href_matches(raw_href, target.href) or red_onclick != exp_onclick:
        return False
    return (
        specialization_deny_reason(
            text=raw_txt,
            href=raw_href,
            onclick=raw_onclick,
            form_action=raw_action or target.form_action,
            extra_attrs=extra_attrs,
        )
        is None
    )


def find_live_specialization_control(
    client: BrowserClientLike,
    target: SpecializationCandidate,
) -> tuple[WebElementLike | None, str | None]:
    """Locate the unique live DOM element in `F_Hauptframe` matching `target` and passing deny-list checks."""
    try:
        client._switch_frame("F_Hauptframe")
        live_all = list(client.driver.find_elements(By.CSS_SELECTOR, SPECIALIZATION_CONTROL_SELECTOR))
    except SECURITY_ERRORS:
        raise
    except (NoSuchElementException, StaleElementReferenceException, WebDriverException) as exc:
        return None, f"Aborted: failed to locate specialization control in live DOM ({type(exc).__name__})."
    if 0 <= target.doc_index < len(live_all):
        cand_el = live_all[target.doc_index]
        if _live_element_matches_and_safe(cand_el, target):
            return cand_el, None
    matched = [el for el in live_all if _live_element_matches_and_safe(el, target)]
    if len(matched) == 1:
        return matched[0], None
    if len(matched) > 1:
        return None, f"Aborted: {len(matched)} live DOM controls matched specialization candidate; refusing to guess."
    return None, "Aborted: specialization candidate not found or failed live safety check."


def poll_specialization_confirm_or_nav(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    nav_token: str | None,
) -> tuple[str, str | None, bool, str | None]:
    """Poll briefly for JS `confirm()` or frame navigation; dismiss any unsafe prompt immediately."""

    def _step() -> tuple[bool, tuple[str, str | None, bool, str | None] | None]:
        try:
            alert = client.driver.switch_to.alert
            alert_txt = redact_text(str(alert.text or ""))
            if is_safe_specialization_confirm_text(alert_txt):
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
        wait_label="specialization.confirm_or_nav",
        clock_fn=ctx.clock,
        sleep_fn=ctx.sleeper,
        emit_timeout_event=False,
    )
    if not timed_out and res is not None:
        return res
    return "none", None, False, None


def read_after_specialization_click(
    client: BrowserClientLike,
    *,
    nav_token: str | None,
    expect_nav: bool,
    target_path: str,
    before_tier: int,
    before_free: int,
) -> SpecializationPageData | None:
    """Wait for reload (or reload `internalSpecs` once) to verify post-click tier & free-points state."""
    html = ""
    if expect_nav:
        try:
            raw = client._wait_frame_ready("F_Hauptframe", expected_action="internalSpecs", nav_token=nav_token)
            html = raw if isinstance(raw, str) else ""
        except SECURITY_ERRORS:
            raise
        except SELENIUM_NAV_ERRORS:
            html = ""
    if not html:
        try:
            client._switch_frame("F_Hauptframe")
            html = str(client.driver.page_source or "")
        except SECURITY_ERRORS:
            raise
        except SELENIUM_NAV_ERRORS:
            html = ""
        if html:
            client._check_page_guards(html)
    parsed = parse_specialization_page(html)
    if (
        parsed is not None
        and parsed.tiers.get(target_path) == before_tier + 1
        and parsed.free_points == before_free - 1
    ):
        return parsed
    reload_raw = call_with_interactive_priority(client.navigate_menu, "internalSpecs")
    reload_html = reload_raw if isinstance(reload_raw, str) else ""
    reloaded = parse_specialization_page(reload_html)
    return reloaded if reloaded is not None else parsed


def serialize_specialization_page_for_bridge(data: SpecializationPageData | None) -> dict[str, object] | None:
    """Serialize parsed `internalSpecs` fields for runtime `meta` persistence."""
    if data is None:
        return None
    return {
        "tiers": dict(data.tiers),
        "free_points": int(data.free_points),
        "earned_milestones": int(data.earned_milestones),
        "total_milestones": int(data.total_milestones),
        "reset_countdown_text": data.reset_countdown_text,
    }


def build_specialization_details(
    *,
    data: SpecializationPageData | None,
    target_path: str | None = None,
    candidates: tuple[SpecializationCandidate, ...] = (),
    denied_candidates: tuple[SpecializationCandidate, ...] = (),
    selected_index: int | None = None,
    clicked_candidate: SpecializationCandidate | None = None,
    after_data: SpecializationPageData | None = None,
    confirm_handled: str | None = None,
    confirm_text: str | None = None,
    alert_reason: str | None = None,
    verification_failed: bool = False,
) -> dict[str, object]:
    """Build redacted inspection and verification details for `SPECIALIZATION_SPEND`."""
    latest = after_data if after_data is not None else data
    before_tier = data.tiers.get(target_path, 0) if (data is not None and target_path is not None) else None
    after_tier = after_data.tiers.get(target_path, 0) if (after_data is not None and target_path is not None) else None
    return {
        "target_path": target_path,
        "tiers": dict(latest.tiers) if latest is not None else {},
        "free_points": int(latest.free_points) if latest is not None else 0,
        "before_tier": before_tier,
        "after_tier": after_tier,
        "before_free_points": int(data.free_points) if data is not None else None,
        "after_free_points": int(after_data.free_points) if after_data is not None else None,
        "earned_milestones": int(latest.earned_milestones) if latest is not None else 0,
        "total_milestones": int(latest.total_milestones) if latest is not None else 0,
        "candidates": [specialization_candidate_to_dict(c) for c in candidates],
        "denied_candidates": [specialization_candidate_to_dict(c) for c in denied_candidates],
        "candidate_count": len(candidates),
        "selected_candidate_index": selected_index,
        "clicked_candidate": (
            specialization_candidate_to_dict(clicked_candidate) if clicked_candidate is not None else None
        ),
        "confirm_handled": confirm_handled,
        "confirm_text": redact_text(confirm_text) if confirm_text is not None else None,
        "alert_reason": alert_reason,
        "verification_failed": bool(verification_failed),
        "parsed_specialization": serialize_specialization_page_for_bridge(latest),
    }


__all__ = [
    "SECURITY_ERRORS",
    "build_specialization_details",
    "find_live_specialization_control",
    "poll_specialization_confirm_or_nav",
    "read_after_specialization_click",
    "serialize_specialization_page_for_bridge",
]
