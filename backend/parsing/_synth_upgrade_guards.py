"""Pre-click currency, target-URL, balance, and live-DOM safety guards for `internalSynth` Node Upgrades."""

from __future__ import annotations

from dataclasses import dataclass
import re
from urllib.parse import parse_qs, urlparse

from bs4 import Tag

from backend.core.redaction import redact_text
from backend.parsing._common import attr_str, collapse_ws, tag_text
from backend.parsing._header import parse_header_urplasma_balance
from backend.parsing._shop_free_checks import (
    _CURRENCY_RE,
    _PAID_WORD_RE,
    PAID_QUERY_KEYS,
    ShopBalanceSnapshot,
    _has_price_or_currency_markers,
    balances_changed,
    read_shop_balances,
)

EXTRA_CURRENCY_RE = re.compile(
    r"(?:[¥₹₽₩₺₴฿₱₪₫]|\b(?:gbp|chf|cad|aud|jpy|brl|pln|rub|cny)\b)",
    re.IGNORECASE | re.ASCII,
)
_LOCATION_HREF_RE = re.compile(
    r"""(?:window\.)?location(?:\.href)?\s*=\s*(?P<q>["'])(?P<url>[^"']+)(?P=q)""",
    re.IGNORECASE | re.ASCII,
)
FORBIDDEN_SYNTH_CTRL_RE = re.compile(
    r"(?:activatesynthassi|coreup|coredown|resetnetwork|\bfree\s+slot\b|\bassistant\b)",
    re.IGNORECASE | re.ASCII,
)
_DISABLED_BG_RE = re.compile(r"background\s*:\s*#555\b", re.IGNORECASE | re.ASCII)
_SYNTH_ICON_RE = re.compile(r"/images/synth/synth\.png\b", re.IGNORECASE | re.ASCII)
_FORBIDDEN_ICON_RE = re.compile(r"(?:urplasma|bits?|eur|usd|token|coin|cash)", re.IGNORECASE | re.ASCII)
_FORBIDDEN_QUERY_KEYS: frozenset[str] = frozenset(
    {*PAID_QUERY_KEYS, "activatesynthassi", "coreup", "coredown", "resetnetwork"}
)


@dataclass(frozen=True)
class SynthUpgradeControlSpec:
    """Verified clickable Node Upgrade control for a single Synth tier."""

    tier: int
    cost: int
    tag: str
    text: str
    onclick: str
    href: str
    safe_target: str


@dataclass(frozen=True)
class SynthUpgradeConfirmVerdict:
    """Verdict from checking an unexpected JS confirm/alert dialog during Synth Upgrade."""

    safe: bool
    dialog_text: str
    reason: str | None


def read_synth_balances(html: str) -> ShopBalanceSnapshot:
    """Extract Urplasma and Bits header balances to verify zero paid spend on `internalSynth`."""
    snap = read_shop_balances(html)
    hdr_up = parse_header_urplasma_balance(html)
    if hdr_up is not None and snap.urplasma_shown is None:
        return ShopBalanceSnapshot(
            urplasma_shown=hdr_up,
            global_urplasma=snap.global_urplasma,
            uni_urplasma=snap.uni_urplasma,
            bits_shown=snap.bits_shown,
        )
    return snap


def synth_balances_unchanged(before: ShopBalanceSnapshot, after: ShopBalanceSnapshot) -> bool:
    """Return True when neither Urplasma nor Bits balances changed between pre and post click."""
    return not balances_changed(before, after)


def verify_synth_upgrade_confirm_dialog(*, dialog_text: str) -> SynthUpgradeConfirmVerdict:
    """Refuse any JS dialog mentioning currency, purchases, assistants, cores, or network reset."""
    cleaned = collapse_ws(redact_text(dialog_text or ""))
    if _CURRENCY_RE.search(cleaned) or EXTRA_CURRENCY_RE.search(cleaned) or _PAID_WORD_RE.search(cleaned):
        return SynthUpgradeConfirmVerdict(
            safe=False,
            dialog_text=cleaned,
            reason=f"Unsafe paid/currency marker in confirm dialog: {cleaned!r}",
        )
    if FORBIDDEN_SYNTH_CTRL_RE.search(cleaned):
        return SynthUpgradeConfirmVerdict(
            safe=False,
            dialog_text=cleaned,
            reason=f"Unsafe assistant/core/reset marker in confirm dialog: {cleaned!r}",
        )
    return SynthUpgradeConfirmVerdict(safe=True, dialog_text=cleaned, reason=None)


def extract_onclick_nav_url(onclick: str) -> str:
    """Extract relative navigation target from `onclick=\"location.href='...'\"` attributes."""
    m = _LOCATION_HREF_RE.search(onclick or "")
    return m.group("url").strip() if m else ""


def check_price_cell_icon(price_td: Tag) -> tuple[bool, str | None, str | None]:
    """Verify the price cell uses `/images/synth/synth.png` and zero paid/currency icons."""
    imgs = [img for img in price_td.find_all("img") if isinstance(img, Tag)]
    if not imgs:
        return False, "Missing Synth energy icon inside tier price cell.", "synth_upgrade_unsafe_currency"
    for img in imgs:
        src = attr_str(img, "src")
        alt = attr_str(img, "alt")
        title = attr_str(img, "title")
        combined = " ".join((src, alt, title))
        if _FORBIDDEN_ICON_RE.search(combined) or _CURRENCY_RE.search(combined):
            return (
                False,
                f"Refused non-Synth currency icon {src!r} on tier row.",
                "synth_upgrade_unsafe_currency",
            )
        if not _SYNTH_ICON_RE.search(src):
            return (
                False,
                f"Refused unexpected tier cost icon {src!r} (expected Synth energy icon).",
                "synth_upgrade_unsafe_currency",
            )
    return True, None, None


def validate_upgrade_target_url(raw_url: str, *, tier: int) -> tuple[str | None, str | None, str]:
    """Verify a tier click target navigates strictly to `internalSynth` `synthup=<int>`."""
    parsed = urlparse(raw_url)
    if parsed.scheme or parsed.netloc:
        return (
            f"Refused external/absolute Synth Upgrade target URL {redact_text(raw_url)!r}.",
            "synth_upgrade_unsafe_target",
            "",
        )
    if parsed.path and parsed.path not in ("indexInternal.es", "/indexInternal.es"):
        return (
            f"Refused unexpected Synth Upgrade path {parsed.path!r}.",
            "synth_upgrade_unsafe_target",
            "",
        )
    qs_low = {str(k).lower(): [str(v).strip() for v in vals] for k, vals in parse_qs(parsed.query).items()}
    bad_keys = sorted(k for k in qs_low if k in _FORBIDDEN_QUERY_KEYS)
    if bad_keys:
        return (
            f"Refused forbidden query parameter(s) {', '.join(bad_keys)} on Tier {tier}.",
            "synth_upgrade_forbidden_control",
            "",
        )
    act_vals = [v.lower() for v in qs_low.get("action", ())]
    up_vals = qs_low.get("synthup", ())
    if act_vals != ["internalsynth"] or not up_vals or not all(v.isdigit() for v in up_vals):
        return (
            f"Refused unexpected Synth Upgrade action target on Tier {tier}.",
            "synth_upgrade_unsafe_target",
            "",
        )
    return None, None, redact_text(raw_url)


def inspect_tier_control(
    ctrl: Tag | None, *, tier: int, cost: int
) -> tuple[bool, bool, SynthUpgradeControlSpec | None, str | None, str | None]:
    """Validate and summarize a parsed DOM button/link on one Node Upgrades tier row."""
    if ctrl is None:
        return False, False, None, None, None
    c_txt = collapse_ws(tag_text(ctrl))
    onclick = attr_str(ctrl, "onclick")
    href = attr_str(ctrl, "href")
    style = attr_str(ctrl, "style")
    classes = [str(c).lower() for c in (ctrl.get("class") or ())]
    combined_meta = " ".join((c_txt, onclick, href, attr_str(ctrl, "title"), attr_str(ctrl, "aria-label")))
    if _has_price_or_currency_markers(ctrl, text=combined_meta) or EXTRA_CURRENCY_RE.search(combined_meta):
        return (
            True,
            False,
            None,
            f"Refused currency or paid marker on Tier {tier} control.",
            "synth_upgrade_unsafe_currency",
        )
    if FORBIDDEN_SYNTH_CTRL_RE.search(combined_meta):
        return (
            True,
            False,
            None,
            f"Refused assistant/core/reset control on Tier {tier}.",
            "synth_upgrade_forbidden_control",
        )
    raw_url = href or extract_onclick_nav_url(onclick)
    is_disabled = ctrl.has_attr("disabled") or bool(_DISABLED_BG_RE.search(style)) or ("disabled" in classes)
    if not raw_url:
        if is_disabled or "glow" not in classes:
            return True, False, None, None, None
        return (
            True,
            False,
            None,
            f"Tier {tier} control lacks safe navigation target.",
            "synth_upgrade_unsafe_target",
        )
    url_err, url_code, safe_target = validate_upgrade_target_url(raw_url, tier=tier)
    if url_err is not None:
        return True, False, None, url_err, url_code
    spec = SynthUpgradeControlSpec(
        tier=tier,
        cost=cost,
        tag=str(ctrl.name or "button"),
        text=c_txt,
        onclick=redact_text(onclick),
        href=redact_text(href),
        safe_target=safe_target,
    )
    return True, not is_disabled, spec, None, None


def verify_live_synth_upgrade_control(
    *,
    tag: str,
    text: str,
    onclick: str,
    href: str,
    style: str,
    class_attr: str,
    disabled_attr: object,
    extra_meta: str = "",
    tier: int,
    cost: int,
) -> tuple[bool, SynthUpgradeControlSpec | None, str | None, str | None]:
    """Validate live Selenium control attributes against Synth Node Upgrade safety guards."""
    c_txt = collapse_ws(text)
    classes = [c.lower() for c in class_attr.split() if c]
    combined = " ".join((c_txt, onclick, href, extra_meta))
    if _CURRENCY_RE.search(combined) or EXTRA_CURRENCY_RE.search(combined) or _PAID_WORD_RE.search(combined):
        return (
            False,
            None,
            f"Refused currency or paid marker on Tier {tier} live control.",
            "synth_upgrade_unsafe_currency",
        )
    if FORBIDDEN_SYNTH_CTRL_RE.search(combined):
        return (
            False,
            None,
            f"Refused assistant/core/reset marker on Tier {tier} live control.",
            "synth_upgrade_forbidden_control",
        )
    if disabled_attr is not None and str(disabled_attr).lower() not in ("", "false", "0"):
        return False, None, f"Tier {tier} live control is disabled.", "synth_upgrade_control_not_found"
    if bool(_DISABLED_BG_RE.search(style)) or ("disabled" in classes):
        return False, None, f"Tier {tier} live control has disabled styling.", "synth_upgrade_control_not_found"
    raw_url = href.strip() or extract_onclick_nav_url(onclick)
    if not raw_url:
        return False, None, f"Tier {tier} live control lacks navigation target.", "synth_upgrade_unsafe_target"
    url_err, url_code, safe_target = validate_upgrade_target_url(raw_url, tier=tier)
    if url_err is not None:
        return False, None, url_err, url_code
    spec = SynthUpgradeControlSpec(
        tier=tier,
        cost=cost,
        tag=tag or "button",
        text=c_txt,
        onclick=redact_text(onclick),
        href=redact_text(href),
        safe_target=safe_target,
    )
    return True, spec, None, None


__all__ = [
    "EXTRA_CURRENCY_RE",
    "FORBIDDEN_SYNTH_CTRL_RE",
    "SynthUpgradeConfirmVerdict",
    "SynthUpgradeControlSpec",
    "check_price_cell_icon",
    "extract_onclick_nav_url",
    "inspect_tier_control",
    "read_synth_balances",
    "synth_balances_unchanged",
    "validate_upgrade_target_url",
    "verify_live_synth_upgrade_control",
    "verify_synth_upgrade_confirm_dialog",
]
