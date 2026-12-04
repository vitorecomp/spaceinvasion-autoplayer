"""DOM selector, safety filter, and `buy_pack` trigger/continue matchers for `internalGoldShop`."""

from __future__ import annotations

import contextlib
import re
from urllib.parse import unquote

from selenium.webdriver.common.by import By

from backend.core.redaction import redact_text
from backend.session.client._protocols import SELENIUM_NAV_ERRORS, WebDriverLike, WebElementLike

_FORBIDDEN_CTRL_RE = re.compile(
    r"\b(?:urplasma|gotoshop|globalcollect|payment|checkout|eur|usd|planet\s*move|planeten[\s-]*umzug)\b|[€$£]",
    re.IGNORECASE | re.ASCII,
)
_BP3_TRIG_RE = re.compile(r"buy_pack\(\s*(['\"])(.*?)\1\s*,\s*(\d+)\s*,\s*(\d+)\s*\)", re.I | re.S)
_BP4_TIER_TRIG_RE = re.compile(r"buy_pack\(\s*(\d+)\s*,\s*(['\"])(.*?)\2\s*,\s*(\d+)\s*,\s*(\d+)\s*\)", re.I | re.S)
_BP4_RE = re.compile(r"buy_pack\(\s*(['\"])(.*?)\1\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(['\"])([^'\"]*)\5\s*\)", re.I | re.S)
_BP5_RE = re.compile(r"buy_pack\(\s*(\d+)\s*,\s*(['\"])(.*?)\2\s*,\s*(\d+)\s*,\s*(\d+)\s*,", re.I | re.S)
_LOOKUP_ERRS: tuple[type[BaseException], ...] = (AttributeError, *SELENIUM_NAV_ERRORS)


def is_forbidden_ctrl_text(text: str) -> bool:
    """Return True when element/modal text contains Urplasma, real-money, or Planet move keywords."""
    return bool(_FORBIDDEN_CTRL_RE.search(text))


def is_safe_ctrl(el: WebElementLike) -> bool:
    """Return True iff element has non-empty safe label/action attributes and is displayed."""
    href_raw = str(el.get_attribute("href") or "")
    href_dec = unquote(href_raw) if "%" in href_raw else href_raw
    parts = [str(el.get_attribute(k) or "") for k in ("value", "onclick")] + [href_raw, href_dec, str(el.text or "")]
    blob = " ".join(parts)
    return bool(blob.strip()) and not _FORBIDDEN_CTRL_RE.search(blob) and bool(el.is_displayed())


def _matches_buy_pack_trigger_blob(blob: str, *, idx: int, cost: int, expected_name: str) -> bool:
    if "buy_pack" not in blob.lower():
        return False
    # Reject 4-arg (Gold Shop) / 5-arg (tiered) calls carrying an input_id (`continue` buttons).
    if _BP4_RE.search(blob) or _BP5_RE.search(blob):
        return False
    if (m3 := _BP3_TRIG_RE.search(blob)) is not None:
        parsed_name, parsed_cost, parsed_idx = m3.group(2), int(m3.group(3)), int(m3.group(4))
    elif (m4 := _BP4_TIER_TRIG_RE.search(blob)) is not None:
        parsed_name, parsed_cost, parsed_idx = m4.group(3), int(m4.group(4)), int(m4.group(5))
    else:
        return False
    if parsed_idx != idx or parsed_cost != cost or _FORBIDDEN_CTRL_RE.search(parsed_name):
        return False
    if expected_name:
        norm_parsed = redact_text(" ".join(parsed_name.split()))[:160].lower()
        if norm_parsed != expected_name:
            return False
    return True


def is_buy_pack_reveal_trigger(el: WebElementLike, *, idx: int, cost: int, offer_name: str = "") -> bool:
    """Return True when `el` is a visible safe `buy_pack` reveal link/button without an input_id arg."""
    if not is_safe_ctrl(el):
        return False
    expected_name = redact_text(" ".join(offer_name.split()))[:160].lower() if offer_name else ""
    for attr in ("href", "onclick"):
        raw = str(el.get_attribute(attr) or "")
        val = unquote(raw) if attr == "href" and "%" in raw else raw
        if _matches_buy_pack_trigger_blob(val, idx=idx, cost=cost, expected_name=expected_name):
            return True
    return False


def find_buy_pack_reveal_trigger(
    driver: WebDriverLike, *, idx: int, cost: int, offer_name: str = ""
) -> WebElementLike | None:
    """Locate the visible `buy_pack` trigger (`<a>` or `[onclick]`) for offer `(idx, cost)`."""
    selectors = (
        f'div.nachricht:has(#gold-amount-{idx}) a[href*="buy_pack("]',
        f'div.nachricht:has(#gold-amount-{idx}) [onclick*="buy_pack("]',
        f'tr:has(#gold-amount-{idx}) a[href*="buy_pack("]',
        f'tr:has(#gold-amount-{idx}) [onclick*="buy_pack("]',
        'a[href*="buy_pack("], [onclick*="buy_pack("]',
    )
    for css in selectors:
        with contextlib.suppress(*_LOOKUP_ERRS):
            for el in driver.find_elements(By.CSS_SELECTOR, css) or ():
                if is_buy_pack_reveal_trigger(el, idx=idx, cost=cost, offer_name=offer_name):
                    return el
    return None


def find_buy_pack_continue(driver: WebDriverLike, *, idx: int, cost: int) -> WebElementLike | None:
    """Locate the visible `continue` button inside `#gold-amount-<idx>` matching `(idx, cost)`."""
    for css in (
        f'#gold-amount-{idx} input[value="continue"]',
        f'#gold-amount-{idx} [onclick*="buy_pack"]',
        '[onclick*="buy_pack"]',
    ):
        for el in driver.find_elements(By.CSS_SELECTOR, css) or ():
            oc = str(el.get_attribute("onclick") or "")
            m4, m5 = _BP4_RE.search(oc), _BP5_RE.search(oc)
            ok = (
                (int(m4.group(3)) == cost and int(m4.group(4)) == idx)
                if m4
                else (m5 is not None and int(m5.group(4)) == cost and int(m5.group(5)) == idx)
            )
            if ok and is_safe_ctrl(el):
                return el
    return None


def format_gold_deduction_error(
    expected: int,
    actual: int | None,
    excerpt: str,
    *,
    fallback_html: str = "",
) -> str:
    """Format Gold deduction mismatch error with a compact redacted page excerpt hint if present."""
    base = f"Gold deduction failed: expected {expected}, got {actual}."
    raw_hint = str(excerpt or "").strip()
    if not raw_hint and fallback_html:
        raw_hint = re.sub(r"<[^>]+>", " ", fallback_html)
    hint = redact_text(" ".join(raw_hint.split()))[:200]
    return f"{base} Page hint: {hint}" if hint else base


__all__ = [
    "find_buy_pack_continue",
    "find_buy_pack_reveal_trigger",
    "format_gold_deduction_error",
    "is_buy_pack_reveal_trigger",
    "is_forbidden_ctrl_text",
    "is_safe_ctrl",
]
