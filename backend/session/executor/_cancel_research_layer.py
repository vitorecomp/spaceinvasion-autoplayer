"""Top-document `#si.abortwarn` confirmation layer inspection and native click handling."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import re

from selenium.common.exceptions import (
    ElementNotInteractableException,
    NoSuchElementException,
    StaleElementReferenceException,
    UnexpectedAlertPresentException,
    WebDriverException,
)
from selenium.webdriver.common.by import By

from backend.core.bounded_poll import run_bounded_poll
from backend.core.redaction import redact_text
from backend.session.client._protocols import SELENIUM_NAV_ERRORS, WebElementLike
from backend.session.executor._cancel_research_inspect import (
    ALERT_OR_SECURITY_ERRORS,
    SECURITY_ERRORS,
    AbortLayerInfo,
    describe_element_in_doc,
    el_is_displayed,
)
from backend.session.executor._cancel_research_js import (
    HAS_TOP_SHOW_CONFIRM_JS,
    INSPECT_ABORT_LAYER_JS,
)
from backend.session.executor._dom import safe_click
from backend.session.executor._planet_state import pace_client_action, sleep_action_delay
from backend.session.executor._protocols import BrowserClientLike, ExecutorContext

ABORT_LAYER_ID: str = "si.abortwarn"
ABORT_LAYER_SPAN_ID: str = "si.abortwarn-span"
ABORT_LAYER_HTML_MAX_CHARS: int = 4000
_ABORT_LAYER_CLICKABLE_CSS: str = 'button, a, input[type="button"], input[type="submit"], [onclick]'
_TOP_LAYER_POLL_TIMEOUT_S: float = 5.0
_TOP_LAYER_POLL_INTERVAL_S: float = 0.1

_RETURN_FALSE_RE: re.Pattern[str] = re.compile(r"\breturn\s+false\b\s*;?", re.IGNORECASE | re.ASCII)
_TRUE_TOKEN_RE: re.Pattern[str] = re.compile(r"\btrue\b", re.IGNORECASE | re.ASCII)
_FALSE_TOKEN_RE: re.Pattern[str] = re.compile(r"\bfalse\b", re.IGNORECASE | re.ASCII)
_ONE_ARG_RE: re.Pattern[str] = re.compile(r"\(\s*1\s*\)", re.ASCII)
_ZERO_ARG_RE: re.Pattern[str] = re.compile(r"\(\s*0\s*\)", re.ASCII)

_CONFIRM_TEXTS: frozenset[str] = frozenset({"yes", "ja", "ok", "confirm"})
_DENY_TEXTS: frozenset[str] = frozenset({"no", "nein", "cancel", "close"})


@dataclass(frozen=True)
class TopLayerOutcome:
    """Result of waiting for, validating, and clicking inside top `#si.abortwarn`."""

    nav_token: str | None = None
    confirmation_kind: str | None = None
    confirmation_detail: str | None = None
    abort_layer: AbortLayerInfo | None = None
    abort_layer_candidates: tuple[str, ...] = ()
    error: str | None = None


def has_top_show_confirm(client: BrowserClientLike) -> bool:
    """Return True when `window.top.showConfirm` is a function (evaluated read-only in main frame)."""
    try:
        client._switch_frame("F_Hauptframe")
        return bool(client.driver.execute_script(HAS_TOP_SHOW_CONFIRM_JS))
    except ALERT_OR_SECURITY_ERRORS:
        raise
    except SELENIUM_NAV_ERRORS:
        return False


def inspect_abort_layer(client: BrowserClientLike) -> AbortLayerInfo:
    """Inspect top `#si.abortwarn` read-only, returning visibility and redacted outerHTML (<=4000 chars)."""
    try:
        client.driver.switch_to.default_content()
        raw = client.driver.execute_script(INSPECT_ABORT_LAYER_JS)
    except ALERT_OR_SECURITY_ERRORS:
        raise
    except SELENIUM_NAV_ERRORS:
        raw = None
    if isinstance(raw, Mapping):
        raw_html = raw.get("html")
        redacted_html = (
            redact_text(str(raw_html))[:ABORT_LAYER_HTML_MAX_CHARS] if isinstance(raw_html, str) and raw_html else None
        )
        return AbortLayerInfo(visible=bool(raw.get("visible")), html=redacted_html)
    try:
        client.driver.switch_to.default_content()
        el = client.driver.find_element(By.ID, ABORT_LAYER_ID)
    except NoSuchElementException:
        return AbortLayerInfo(visible=False, html=None)
    except ALERT_OR_SECURITY_ERRORS:
        raise
    except SELENIUM_NAV_ERRORS:
        return AbortLayerInfo(visible=False, html=None)
    visible = el_is_displayed(el)
    try:
        outer = el.get_attribute("outerHTML")
    except SELENIUM_NAV_ERRORS:
        outer = None
    html = redact_text(str(outer))[:ABORT_LAYER_HTML_MAX_CHARS] if isinstance(outer, str) and outer else None
    return AbortLayerInfo(visible=visible, html=html)


def _control_label_text(el: WebElementLike) -> str:
    try:
        txt = " ".join(str(el.text or "").split()).strip()
    except SELENIUM_NAV_ERRORS:
        txt = ""
    if txt:
        return txt.lower()
    try:
        val = " ".join(str(el.get_attribute("value") or "").split()).strip()
    except SELENIUM_NAV_ERRORS:
        val = ""
    return val.lower()


def classify_abort_layer_control(el: WebElementLike) -> tuple[str, str]:
    """Classify a clickable control inside `#si.abortwarn` as `confirm`, `deny`, or `other`."""
    try:
        onclick_raw = str(el.get_attribute("onclick") or "")
        href_raw = str(el.get_attribute("href") or "")
    except SELENIUM_NAV_ERRORS:
        onclick_raw, href_raw = "", ""
    # Strip `return false;` (standard link default-prevent idiom) before checking confirm/deny tokens.
    action_clean = _RETURN_FALSE_RE.sub(" ", f"{onclick_raw} {href_raw}")
    has_true = bool(_TRUE_TOKEN_RE.search(action_clean))
    has_false = bool(_FALSE_TOKEN_RE.search(action_clean))
    has_one = bool(_ONE_ARG_RE.search(action_clean))
    has_zero = bool(_ZERO_ARG_RE.search(action_clean))
    confirm_by_action = (has_true and not has_false) or has_one
    deny_by_action = has_false or has_zero

    label = _control_label_text(el)
    confirm_by_text = label in _CONFIRM_TEXTS
    deny_by_text = label in _DENY_TEXTS

    if confirm_by_action and deny_by_action:
        role = "other"
    elif confirm_by_action:
        role = "confirm"
    elif deny_by_action:
        role = "deny"
    elif confirm_by_text and not deny_by_text:
        role = "confirm"
    elif deny_by_text and not confirm_by_text:
        role = "deny"
    else:
        role = "other"
    return role, f"{role}: {describe_element_in_doc('top', el)}"


def _read_layer_question_text(client: BrowserClientLike, layer_el: WebElementLike) -> str:
    parts: list[str] = []
    try:
        span_el = client.driver.find_element(By.ID, ABORT_LAYER_SPAN_ID)
        span_txt = " ".join(str(span_el.text or "").split())
        if span_txt:
            parts.append(span_txt)
    except SELENIUM_NAV_ERRORS:
        pass
    try:
        layer_txt = " ".join(str(layer_el.text or "").split())
        if layer_txt:
            parts.append(layer_txt)
    except SELENIUM_NAV_ERRORS:
        pass
    return redact_text(" ".join(parts))


def _collect_layer_candidates(
    layer_el: WebElementLike,
) -> tuple[list[WebElementLike], list[WebElementLike], tuple[str, ...]]:
    confirm_els: list[WebElementLike] = []
    deny_els: list[WebElementLike] = []
    descriptions: list[str] = []
    for el in layer_el.find_elements(By.CSS_SELECTOR, _ABORT_LAYER_CLICKABLE_CSS):
        if not el_is_displayed(el):
            continue
        role, desc = classify_abort_layer_control(el)
        descriptions.append(desc)
        if role == "confirm":
            confirm_els.append(el)
        elif role == "deny":
            deny_els.append(el)
    return confirm_els, deny_els, tuple(descriptions[:30])


def _wait_for_top_abort_layer(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    nav_token: str | None,
    *,
    try_accept_js_confirm: Callable[[BrowserClientLike], tuple[bool, str | None]],
    frame_token_changed: Callable[[BrowserClientLike, str | None], bool],
) -> tuple[AbortLayerInfo, TopLayerOutcome | None]:
    layer_info = AbortLayerInfo()

    def _step() -> tuple[bool, TopLayerOutcome | None]:
        nonlocal layer_info
        accepted, alert_txt = try_accept_js_confirm(client)
        if accepted:
            return True, TopLayerOutcome(
                nav_token=nav_token, confirmation_kind="js_confirm", confirmation_detail=alert_txt
            )
        try:
            if frame_token_changed(client, nav_token):
                return True, TopLayerOutcome(nav_token=nav_token, confirmation_kind="direct")
            layer_info = inspect_abort_layer(client)
            if layer_info.visible:
                return True, None
        except UnexpectedAlertPresentException:
            return False, None
        except SECURITY_ERRORS:
            raise
        except SELENIUM_NAV_ERRORS as exc:
            return True, TopLayerOutcome(
                confirmation_kind="error",
                abort_layer=layer_info,
                error=f"Aborted: error waiting for top #{ABORT_LAYER_ID} ({type(exc).__name__}).",
            )
        return False, None

    outcome, timed_out = run_bounded_poll(
        _step,
        timeout_s=_TOP_LAYER_POLL_TIMEOUT_S,
        poll_s=_TOP_LAYER_POLL_INTERVAL_S,
        wait_label="cancel_research.top_layer",
        clock_fn=ctx.clock,
        sleep_fn=ctx.sleeper,
        emit_timeout_event=True,
    )
    if not timed_out:
        return layer_info, outcome
    return layer_info, TopLayerOutcome(
        confirmation_kind="abort_layer_not_displayed",
        abort_layer=layer_info,
        error=(
            f"Aborted: clicked cancel anchor (top.showConfirm present), but top #{ABORT_LAYER_ID} "
            "was not displayed within 5s."
        ),
    )


def _click_top_layer_confirm(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    confirm_el: WebElementLike,
    *,
    nav_token: str | None,
    layer_info: AbortLayerInfo,
    candidate_descs: tuple[str, ...],
    try_accept_js_confirm: Callable[[BrowserClientLike], tuple[bool, str | None]],
) -> TopLayerOutcome:
    confirm_desc = describe_element_in_doc("top", confirm_el)
    pace_client_action(ctx, client, priority="interactive")
    sleep_action_delay(ctx)
    try:
        safe_click(client, confirm_el)
    except UnexpectedAlertPresentException:
        accepted, alert_txt = try_accept_js_confirm(client)
        if not accepted:
            return TopLayerOutcome(
                confirmation_kind="abort_layer_error",
                confirmation_detail=confirm_desc,
                abort_layer=layer_info,
                abort_layer_candidates=candidate_descs,
                error=(
                    f"Aborted: unexpected alert while clicking confirm in top #{ABORT_LAYER_ID}; "
                    "layer stays open in the top document."
                ),
            )
        confirm_desc = f"{confirm_desc} | {alert_txt}"
    except SECURITY_ERRORS:
        raise
    except (ElementNotInteractableException, StaleElementReferenceException, WebDriverException) as exc:
        return TopLayerOutcome(
            confirmation_kind="abort_layer_error",
            confirmation_detail=confirm_desc,
            abort_layer=layer_info,
            abort_layer_candidates=candidate_descs,
            error=(
                f"Aborted: native click on confirm control in top #{ABORT_LAYER_ID} failed ({type(exc).__name__}); "
                "layer stays open in the top document."
            ),
        )
    try:
        client._switch_frame("F_Hauptframe")
    except SECURITY_ERRORS:
        raise
    except SELENIUM_NAV_ERRORS:
        pass
    return TopLayerOutcome(
        nav_token=nav_token,
        confirmation_kind="top_abort_layer",
        confirmation_detail=confirm_desc,
        abort_layer=layer_info,
        abort_layer_candidates=candidate_descs,
    )


def handle_top_abort_layer(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    nav_token: str | None,
    *,
    try_accept_js_confirm: Callable[[BrowserClientLike], tuple[bool, str | None]],
    frame_token_changed: Callable[[BrowserClientLike, str | None], bool],
) -> TopLayerOutcome:
    """Wait for top `#si.abortwarn`, validate research question and confirm/deny controls, and click confirm."""
    layer_info, early = _wait_for_top_abort_layer(
        ctx,
        client,
        nav_token,
        try_accept_js_confirm=try_accept_js_confirm,
        frame_token_changed=frame_token_changed,
    )
    if early is not None:
        return early

    try:
        client.driver.switch_to.default_content()
        layer_el = client.driver.find_element(By.ID, ABORT_LAYER_ID)
        question_text = _read_layer_question_text(client, layer_el)
        confirm_els, deny_els, candidate_descs = _collect_layer_candidates(layer_el)
    except SECURITY_ERRORS:
        raise
    except SELENIUM_NAV_ERRORS as exc:
        return TopLayerOutcome(
            confirmation_kind="abort_layer_error",
            abort_layer=layer_info,
            error=(
                f"Aborted: failed to inspect top #{ABORT_LAYER_ID} ({type(exc).__name__}); "
                "layer stays open in the top document."
            ),
        )

    if "research" not in question_text.lower():
        return TopLayerOutcome(
            confirmation_kind="abort_layer_question_mismatch",
            abort_layer=layer_info,
            abort_layer_candidates=candidate_descs,
            error=(
                f"Aborted: top #{ABORT_LAYER_ID} text does not mention 'research' "
                f"({question_text[:120]!r}); nothing clicked, layer stays open in the top document."
            ),
        )

    if len(confirm_els) != 1 or len(deny_els) < 1:
        return TopLayerOutcome(
            confirmation_kind="abort_layer_ambiguous_controls",
            abort_layer=layer_info,
            abort_layer_candidates=candidate_descs,
            error=(
                f"Aborted: top #{ABORT_LAYER_ID} had {len(confirm_els)} confirm and {len(deny_els)} deny "
                "candidate(s) (expected exactly 1 confirm and >=1 distinct deny); "
                "nothing clicked, layer stays open in the top document."
            ),
        )

    return _click_top_layer_confirm(
        ctx,
        client,
        confirm_els[0],
        nav_token=nav_token,
        layer_info=layer_info,
        candidate_descs=candidate_descs,
        try_accept_js_confirm=try_accept_js_confirm,
    )
