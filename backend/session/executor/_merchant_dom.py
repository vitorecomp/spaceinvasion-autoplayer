"""Low-level Selenium DOM interaction helpers for `internalTrade` (Merchant Assistant)."""

from __future__ import annotations

from collections.abc import Mapping
import contextlib
import logging
import math
import re
from typing import Protocol, runtime_checkable

from selenium.common.exceptions import NoSuchElementException, WebDriverException
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys

from backend.parsing.trade import TRADE_RES_ID_TO_KEY, TradePageData, trade_page_to_dict
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client._frames_inspect import PageFramesSnapshot
from backend.session.client._protocols import SELENIUM_NAV_ERRORS, WebElementLike, call_with_optional_priority
from backend.session.executor._protocols import BrowserClientLike
from backend.session.limiter import RateLimitError

_LOGGER = logging.getLogger(__name__)

SECURITY_ERRORS: tuple[type[BaseException], ...] = (
    RateLimitError,
    AntiBotChallengeError,
    SpaceInvasionAuthError,
)
_NAVI_MERCHANT_ENTRY_RE = re.compile(r"(?:action\s*=\s*internalTrade\b|['\"]internalTrade['\"])", re.IGNORECASE)
_URPLASMA_RE = re.compile(r"urplasma", re.IGNORECASE)
_PLAIN_DOM_INT_RE = re.compile(r"^\s*\d[\d.,\s]*\s*$")


@runtime_checkable
class _NaviFramesReader(Protocol):
    def read_page_frames(
        self,
        *,
        frame: str | None = None,
        include_html: bool = False,
    ) -> object: ...


def navi_has_merchant_entry(client: object) -> bool | None:
    """Return True/False if `F_Navi` HTML is readable (zero page loads), or None if unavailable."""
    if not isinstance(client, _NaviFramesReader):
        return None
    try:
        snap = client.read_page_frames(frame="F_Navi", include_html=True)
    except WebDriverException:
        return None
    raw_html: object = None
    if isinstance(snap, PageFramesSnapshot):
        raw_html = snap.selected_html
    elif isinstance(snap, Mapping):
        raw_html = snap.get("selected_html")
    if not isinstance(raw_html, str) or not raw_html.strip():
        return None
    return bool(_NAVI_MERCHANT_ENTRY_RE.search(raw_html))


def parse_dom_int(raw: str | None) -> int | None:
    """Parse a formatted integer displayed in `#fromAmount` / `#toAmount` (strips separators)."""
    digits = re.sub(r"[^0-9]", "", raw or "")
    if not digits:
        return None
    try:
        return int(digits)
    except ValueError:
        return None


def open_merchant_page(client: BrowserClientLike, *, priority: str = "interactive") -> str:
    """Open `internalTrade` via the navigation menu in `F_Navi`."""
    prio = "normal" if str(priority).strip().lower() == "normal" else "interactive"
    raw = call_with_optional_priority(client.navigate_menu, "internalTrade", priority=prio)
    return str(raw or "")


def native_click(client: BrowserClientLike, element: WebElementLike) -> None:
    """Scroll `element` into view and click it natively (no JS click bypass)."""
    with contextlib.suppress(*SELENIUM_NAV_ERRORS):
        client.driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", element)
    element.click()


def type_amount_input(client: BrowserClientLike, amount_el: WebElementLike, amount: int) -> None:
    """Clear `#amountInput` and enter `amount` via real keyboard input (no JS value assignment)."""
    native_click(client, amount_el)
    amount_el.clear()
    with contextlib.suppress(*SELENIUM_NAV_ERRORS):
        cur = str(amount_el.get_attribute("value") or "").strip()
        if cur:
            amount_el.send_keys(Keys.CONTROL + "a")
            amount_el.send_keys(Keys.BACKSPACE)
    amount_el.send_keys(str(amount))


def fill_offer_form_natively(
    client: BrowserClientLike,
    *,
    from_id: int,
    to_id: int,
    amount: int,
) -> tuple[WebElementLike | None, str | None]:
    """Perform native Offer-mode clicks and real key input inside `#tradeForm`."""
    try:
        client._switch_frame("F_Hauptframe")
        form = client.driver.find_element(By.ID, "tradeForm")
    except SECURITY_ERRORS:
        raise
    except (WebDriverException, NoSuchElementException, RuntimeError) as exc:
        return None, f"Aborted: #tradeForm not found in F_Hauptframe ({exc})."

    try:
        mode_radios = form.find_elements(By.CSS_SELECTOR, 'input[name="mode"][value="1"]')
        if mode_radios:
            mode_el = mode_radios[0]
            try:
                selected = bool(mode_el.is_selected())
            except WebDriverException:
                selected = False
            if not selected:
                native_click(client, mode_el)

        step1_tile = form.find_element(By.CSS_SELECTOR, f'#step1Tiles label.res-tile[data-res="{from_id}"]')
        native_click(client, step1_tile)

        step2_tile = form.find_element(By.CSS_SELECTOR, f'#step2Tiles label[data-res="{to_id}"]')
        native_click(client, step2_tile)

        amount_el = form.find_element(By.ID, "amountInput")
        type_amount_input(client, amount_el, amount)
    except SECURITY_ERRORS:
        raise
    except (WebDriverException, NoSuchElementException, RuntimeError) as exc:
        return None, f"Aborted: failed during native Offer-mode UI input ({exc})."

    return form, None


def _read_attr_or_text(form: WebElementLike, element_id: str, *, attr: str | None = None) -> str:
    try:
        el = form.find_element(By.ID, element_id)
    except (WebDriverException, NoSuchElementException):
        return ""
    try:
        if attr is not None:
            return str(el.get_attribute(attr) or "").strip()
        return str(el.text or "").strip()
    except WebDriverException:
        return ""


def readback_and_verify_offer_form(
    form: WebElementLike,
    *,
    from_id: int,
    to_id: int,
    amount: int,
    expected_receive: int,
) -> tuple[dict[str, object], str | None]:
    """Read back visible preview and hidden inputs inside `#tradeForm` and verify exact match."""
    from_amount_raw = _read_attr_or_text(form, "fromAmount")
    to_amount_raw = _read_attr_or_text(form, "toAmount")
    ttype_val = _read_attr_or_text(form, "ttype", attr="value")
    from_res_val = _read_attr_or_text(form, "fromRes", attr="value")
    to_res_val = _read_attr_or_text(form, "toRes", attr="value")
    hidden_amt_val = _read_attr_or_text(form, "amountInputHidden", attr="value")
    key_val = ""
    with contextlib.suppress(WebDriverException, NoSuchElementException):
        key_el = form.find_element(By.CSS_SELECTOR, 'input[name="key"]')
        key_val = str(key_el.get_attribute("value") or "").strip()

    from_amount_int = parse_dom_int(from_amount_raw)
    to_amount_int = parse_dom_int(to_amount_raw)
    readback: dict[str, object] = {
        "from_amount_text": from_amount_raw,
        "from_amount": from_amount_int,
        "to_amount_text": to_amount_raw,
        "to_amount": to_amount_int,
        "ttype": ttype_val,
        "from_res": from_res_val,
        "to_res": to_res_val,
        "amount_hidden": hidden_amt_val,
        "key_present": bool(key_val),
    }

    mismatches: list[str] = []
    if not key_val:
        mismatches.append("missing trade key")
    if ttype_val != "1":
        mismatches.append(f"ttype={ttype_val!r} != '1'")
    if from_res_val != str(from_id):
        mismatches.append(f"fromRes={from_res_val!r} != '{from_id}'")
    if to_res_val != str(to_id):
        mismatches.append(f"toRes={to_res_val!r} != '{to_id}'")
    if hidden_amt_val != str(amount):
        mismatches.append(f"amountInputHidden={hidden_amt_val!r} != '{amount}'")
    if from_amount_int != amount:
        mismatches.append(f"fromAmount={from_amount_int!r} ({from_amount_raw!r}) != {amount}")
    if to_amount_int != expected_receive:
        mismatches.append(f"toAmount={to_amount_int!r} ({to_amount_raw!r}) != {expected_receive}")

    if mismatches:
        return readback, "Aborted: Offer form read-back mismatch (" + "; ".join(mismatches) + ")."
    return readback, None


def inspect_live_submit_and_fee_guard(
    form: WebElementLike,
) -> tuple[WebElementLike | None, dict[str, object], str | None]:
    """Verify `#tradeSubmit` is enabled with text `'trade'` and zero urplasma markers in `#tradeForm`."""
    try:
        submit = form.find_element(By.ID, "tradeSubmit")
    except (WebDriverException, NoSuchElementException) as exc:
        return (
            None,
            {"fee_detected": True, "submit_text": "", "submit_enabled": False},
            (f"Aborted by fee guard: #tradeSubmit missing inside #tradeForm ({exc})."),
        )

    submit_text = " ".join(str(submit.text or "").strip().split())
    try:
        enabled = bool(submit.is_enabled())
    except WebDriverException:
        enabled = False
    disabled_attr = None
    with contextlib.suppress(WebDriverException):
        disabled_attr = submit.get_attribute("disabled")
    if disabled_attr is not None and str(disabled_attr).strip().lower() not in ("", "false"):
        enabled = False

    has_urplasma_el = False
    with contextlib.suppress(WebDriverException):
        for el in form.find_elements(
            By.CSS_SELECTOR, '[class*="urplasma" i], [class*="Urplasma"], [class*="URPLASMA"]'
        ):
            if el is not None:
                has_urplasma_el = True
                break
    if not has_urplasma_el:
        with contextlib.suppress(WebDriverException):
            for el in form.find_elements(By.CSS_SELECTOR, "[class]"):
                cls = str(el.get_attribute("class") or "")
                if _URPLASMA_RE.search(cls):
                    has_urplasma_el = True
                    break

    form_outer = ""
    with contextlib.suppress(WebDriverException):
        form_outer = str(form.get_attribute("outerHTML") or "")
    form_text = ""
    with contextlib.suppress(WebDriverException):
        form_text = str(form.text or "")
    has_urplasma_word = bool(_URPLASMA_RE.search(form_outer) or _URPLASMA_RE.search(form_text))

    fee_detected = submit_text.lower() != "trade" or has_urplasma_el or has_urplasma_word
    guard_info: dict[str, object] = {
        "submit_text": submit_text,
        "submit_enabled": enabled,
        "has_urplasma_class": has_urplasma_el,
        "has_urplasma_word": has_urplasma_word,
        "fee_detected": fee_detected,
    }
    if fee_detected:
        return (
            None,
            guard_info,
            (
                f"Aborted by fee guard: submit_text={submit_text!r}, "
                f"urplasma_class={has_urplasma_el}, urplasma_word={has_urplasma_word}."
            ),
        )
    if not enabled:
        return None, guard_info, "Aborted: #tradeSubmit is disabled after filling Offer form."
    return submit, guard_info, None


def wait_trade_reload_html(client: BrowserClientLike, *, nav_token: str | None) -> str:
    """Wait for `F_Hauptframe` to reload `internalTrade` after submit and return its HTML."""
    try:
        html = client._wait_frame_ready("F_Hauptframe", expected_action="internalTrade", nav_token=nav_token)
        if isinstance(html, str) and html.strip():
            return html
    except TypeError:
        html = client._wait_frame_ready("F_Hauptframe", expected_action="internalTrade")
        if isinstance(html, str) and html.strip():
            return html
    except AttributeError:
        pass
    client._switch_frame("F_Hauptframe")
    return str(client.driver.page_source or "")


MERCHANT_PRODUCTION_DRIFT_SECONDS: float = 120.0
_READ_LIVE_RESS_JS = (
    "return (typeof ress !== 'undefined' && Array.isArray(ress) && ress.length >= 4) ? ress.slice(0, 4) : null;"
)


def read_live_trade_stocks_before_submit(
    client: BrowserClientLike,
    form: WebElementLike,
    fallback_stocks: Mapping[str, int],
) -> dict[str, int]:
    """Read live planet stocks directly from the open `internalTrade` page right before submit click."""
    with contextlib.suppress(*SELENIUM_NAV_ERRORS):
        raw_arr = client.driver.execute_script(_READ_LIVE_RESS_JS)
        if isinstance(raw_arr, (list, tuple)) and len(raw_arr) >= 4:
            vals = [float(v) for v in raw_arr[:4] if not isinstance(v, bool) and isinstance(v, (int, float))]
            if len(vals) == 4 and all(math.isfinite(v) and v >= 0.0 for v in vals):
                return {TRADE_RES_ID_TO_KEY[i + 1]: max(0, math.floor(vals[i])) for i in range(4)}
    dom_stocks: dict[str, int] = {}
    for rid, key in TRADE_RES_ID_TO_KEY.items():
        raw_txt = _read_attr_or_text(form, f"step1Amt-{rid}")
        if _PLAIN_DOM_INT_RE.fullmatch(raw_txt) and (parsed := parse_dom_int(raw_txt)) is not None:
            dom_stocks[key] = parsed
    return dom_stocks if len(dom_stocks) == 4 else {**dict(fallback_stocks), **dom_stocks}


def verify_post_trade_deltas(
    before_page: TradePageData,
    after_page: TradePageData | None,
    *,
    planet_id: int,
    from_key: str,
    to_key: str,
    amount: int,
    expected_receive: int,
    before_stocks: Mapping[str, int] | None = None,
) -> tuple[bool, str, dict[str, object]]:
    """Verify reloaded `internalTrade` received stock rose by `>= expected_receive`; log given-side drift as note."""
    if after_page is None:
        return False, "Post-trade verification failed: reloaded page did not parse as internalTrade.", {}
    after_dict = trade_page_to_dict(after_page)
    if planet_id > 0 and after_page.planet_id is not None and after_page.planet_id != planet_id:
        msg = f"Post-trade verification failed: reloaded planet {after_page.planet_id} != expected {planet_id}."
        return False, msg, {"after": after_dict}
    eff_before = dict(before_stocks) if before_stocks is not None else dict(before_page.stocks)
    if from_key not in eff_before or to_key not in eff_before:
        return False, "Post-trade verification failed: pre-trade stocks missing from trade page.", {"after": after_dict}
    if from_key not in after_page.stocks or to_key not in after_page.stocks:
        msg = "Post-trade verification failed: post-trade stocks missing from reloaded page."
        return False, msg, {"after": after_dict}
    from_delta = int(after_page.stocks[from_key]) - int(eff_before[from_key])
    to_delta = int(after_page.stocks[to_key]) - int(eff_before[to_key])
    prod_from = float(before_page.production_per_sec.get(from_key, after_page.production_per_sec.get(from_key, 0.0)))
    max_drift = max(0, math.ceil(max(0.0, prod_from) * MERCHANT_PRODUCTION_DRIFT_SECONDS))
    from_lo, from_hi = -amount, -amount + max_drift
    verify_note = ""
    if to_delta >= expected_receive and not (from_lo <= from_delta <= from_hi):
        verify_note = (
            f"{from_key} delta {from_delta:+,} outside expected [{from_lo:+,}, {from_hi:+,}] "
            f"(concurrent landing/production); {to_key} delta {to_delta:+,} >= {expected_receive:+,}."
        )
        _LOGGER.info("Merchant trade verified with note: %s", verify_note)
    verify_info: dict[str, object] = {
        "after": after_dict,
        "before_stocks": eff_before,
        "after_stocks": dict(after_page.stocks),
        "from_delta": from_delta,
        "to_delta": to_delta,
        "expected_from_range": [from_lo, from_hi],
        "expected_to_min": expected_receive,
        "max_from_drift": max_drift,
        "verify_note": verify_note,
    }
    if to_delta < expected_receive:
        err = (
            f"Post-trade verification mismatch (no retry): {to_key} delta {to_delta:+,} "
            f"(expected >= {expected_receive:+,}); {from_key} delta {from_delta:+,} "
            f"(expected [{from_lo:+,}, {from_hi:+,}])."
        )
        return False, err, verify_info
    return True, "", verify_info


__all__ = [
    "MERCHANT_PRODUCTION_DRIFT_SECONDS",
    "SECURITY_ERRORS",
    "fill_offer_form_natively",
    "inspect_live_submit_and_fee_guard",
    "native_click",
    "navi_has_merchant_entry",
    "open_merchant_page",
    "parse_dom_int",
    "read_live_trade_stocks_before_submit",
    "readback_and_verify_offer_form",
    "type_amount_input",
    "verify_post_trade_deltas",
    "wait_trade_reload_html",
]
