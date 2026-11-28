"""Shared models, balance checks, and free/0 confirmation guards for `shop_claim_free`."""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
import re
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup, Tag

from backend.core.coercion import parse_game_int
from backend.core.redaction import redact_text
from backend.parsing._common import attr_str, collapse_ws, tag_text
from backend.parsing.shop import parse_shop_inspect_summary

SUPPORTED_FREE_SHOP_ITEMS: tuple[str, ...] = ("black_friday_gift", "expansion_tier_1")

_DISPLAY_NONE_RE = re.compile(r"display\s*:\s*none", re.IGNORECASE | re.ASCII)
_CURRENCY_RE = re.compile(
    r"(?:[€$£]|\d[\d.,]*\s*(?:eur|usd|urplasma|up|bits?|shoptokens?)\b|\b(?:eur|usd|urplasma|bits?|shoptokens?)\b)",
    re.IGNORECASE | re.ASCII,
)
_PAID_WORD_RE = re.compile(r"\b(?:buy|price|cost|purchase|kaufen|preis|kosten)\b", re.IGNORECASE | re.ASCII)
_FREE_WORD_RE = re.compile(r"\b(?:free|kostenlos|gratis|0)\b", re.IGNORECASE | re.ASCII)
_CLAIMED_HINT_RE = re.compile(
    r"\b(?:claimed|collected|already\s+claimed|bereits\s+abgeholt|abgeholt)\b", re.I | re.ASCII
)
_THANKS_INT_RE = re.compile(r"(\d+)\s*x?\s*(?:int\.?\s*transmitter|transmitter)", re.IGNORECASE | re.ASCII)
_CONFIRM_SAFE_VAL_RE = re.compile(
    r"^(?:free|kostenlos|gratis|0(?:\s*(?:urplasma|up|bits?|€|\$|eur|usd))?)$",
    re.IGNORECASE | re.ASCII,
)
_NONZERO_NUM_RE = re.compile(r"\b(\d+(?:[.,]\d+)?)\b", re.ASCII)
_BITS_LABEL_RE = re.compile(r"\bbits\s*[:=]?\s*(\d[\d.,]*)\b", re.IGNORECASE | re.ASCII)
_AFTERWARDS_RE = re.compile(r"\bafterwards\s*[:=]?\s*(\d[\d.,]*(?:\s*(?:urplasma|up|bits?))?)\b", re.I | re.ASCII)
_EXP_SHOP_URL_B64_RE = re.compile(
    r"""expShopBuy\(\s*-?\d+\s*,\s*[^,]+?\s*,\s*["'][^"']*["']\s*,\s*(?P<qb>["'])(?P<b64>[^"']*)(?P=qb)\s*,\s*(?P<qu>["'])(?P<url>[^"']*)(?P=qu)""",
    re.IGNORECASE | re.ASCII,
)
PAID_QUERY_KEYS: tuple[str, ...] = ("price", "cost", "urplasma", "amount", "bits", "eur", "usd")


@dataclass(frozen=True)
class ShopBalanceSnapshot:
    """Urplasma and Bits balances visible on `internalShop` before/after claiming."""

    urplasma_shown: int | None
    global_urplasma: int | None
    uni_urplasma: int | None
    bits_shown: int | None = None

    def as_dict(self) -> dict[str, int | None]:
        return {
            "urplasma_shown": self.urplasma_shown,
            "global_urplasma": self.global_urplasma,
            "uni_urplasma": self.uni_urplasma,
            "bits_shown": self.bits_shown,
        }


@dataclass(frozen=True)
class ShopFreeControlSpec:
    """Exact single free claim control metadata extracted from an `Offers` card."""

    kind: str
    tag: str
    text: str
    href: str
    onclick: str
    safe_target: str


@dataclass(frozen=True)
class ShopFreeOfferInspection:
    """Guarded inspection of one supported free item on `internalShop`."""

    item: str
    offers_tab_present: bool
    offers_section_active: bool
    card_present: bool
    card_title: str
    contents: tuple[str, ...]
    end_time: str
    claimed_hint: bool
    control_count: int
    eligible_control_count: int
    control: ShopFreeControlSpec | None
    blocked_reason: str | None
    blocked_code: str | None


@dataclass(frozen=True)
class ShopClaimReceivedInfo:
    """Parsed received items and Interdimensional Transmitter free-game count after claiming."""

    items: tuple[str, ...]
    transmitter_games: int


@dataclass(frozen=True)
class ShopClaimConfirmCheck:
    """Result of verifying a confirmation modal or JS `confirm()` dialog is strictly free / 0."""

    is_free_zero: bool
    price_text: str
    dialog_text: str
    reason: str | None


def _read_bits_balance(html: str) -> int | None:
    soup = BeautifulSoup(html or "", "html.parser")
    for el in soup.select("[data-bits], [data-bits-balance], #se-bits, .se-bits, .se-bal-bits"):
        if isinstance(el, Tag):
            raw = attr_str(el, "data-bits") or attr_str(el, "data-bits-balance") or tag_text(el)
            if raw and any(ch.isdigit() for ch in raw):
                return parse_game_int(raw)
    for bar in soup.select("#se-bar, .se-bar"):
        if not isinstance(bar, Tag):
            continue
        for lbl in bar.select(".se-bar-t, span, b, div"):
            if isinstance(lbl, Tag) and collapse_ws(tag_text(lbl)).lower() == "bits":
                sib = lbl.find_next_sibling(class_="se-bal")
                if isinstance(sib, Tag):
                    raw = tag_text(sib)
                    if any(ch.isdigit() for ch in raw):
                        return parse_game_int(raw)
        if m := _BITS_LABEL_RE.search(collapse_ws(tag_text(bar))):
            return parse_game_int(m.group(1))
    return None


def read_shop_balances(html: str) -> ShopBalanceSnapshot:
    """Extract all shown Urplasma and Bits balances from `internalShop` HTML."""
    summary = parse_shop_inspect_summary(html)
    return ShopBalanceSnapshot(
        urplasma_shown=summary.urplasma_shown,
        global_urplasma=summary.global_urplasma,
        uni_urplasma=summary.uni_urplasma,
        bits_shown=_read_bits_balance(html),
    )


def balances_changed(before: ShopBalanceSnapshot, after: ShopBalanceSnapshot) -> bool:
    """Return True if any recorded Urplasma or Bits balance changed or vanished after claiming."""
    return (
        before.urplasma_shown != after.urplasma_shown
        or before.global_urplasma != after.global_urplasma
        or before.uni_urplasma != after.uni_urplasma
        or before.bits_shown != after.bits_shown
    )


def _is_hidden(tag: Tag, *, stop_at: Tag | None = None) -> bool:
    cur: Tag | None = tag
    while isinstance(cur, Tag):
        if cur.attrs is None or cur.has_attr("hidden") or _DISPLAY_NONE_RE.search(attr_str(cur, "style")):
            return True
        if cur is stop_at:
            break
        cur = cur.parent if isinstance(cur.parent, Tag) else None
    return False


def _has_price_or_currency_markers(tag: Tag, *, text: str) -> bool:
    price_sel = (
        ".expz__price, .se-btn--eur, .se-btn--up, .se-btn--bits, [data-p], [data-price], [data-cost], [data-bits]"
    )
    if tag.select_one(price_sel) is not None:
        return True
    if any(attr_str(tag, a) for a in ("data-p", "data-price", "data-cost", "data-bits")):
        return True
    return bool(_CURRENCY_RE.search(text) or _PAID_WORD_RE.search(text))


def _has_free_word(text: str) -> bool:
    return _FREE_WORD_RE.search(text) is not None


def _has_claimed_hint(text: str) -> bool:
    return _CLAIMED_HINT_RE.search(text) is not None


def _build_inspection(
    *,
    item: str,
    offers_tab_present: bool,
    offers_section_active: bool,
    card_present: bool,
    card_title: str,
    contents: tuple[str, ...] = (),
    end_time: str = "",
    claimed_hint: bool = False,
    control_count: int = 0,
    free_ctrls: tuple[ShopFreeControlSpec, ...] = (),
    blocked_reason: str | None = None,
    blocked_code: str | None = None,
) -> ShopFreeOfferInspection:
    eff_reason = blocked_reason
    eff_code = blocked_code
    if eff_reason is None:
        if control_count > 1 or len(free_ctrls) > 1:
            eff_reason = (
                f"Refused: expected exactly 1 visible free control on '{card_title}', found "
                f"{len(free_ctrls)} free ({control_count} total)."
            )
            eff_code = "shop_free_ambiguous_control"
        elif len(free_ctrls) == 0:
            eff_reason = (
                f"'{card_title}' appears already claimed."
                if claimed_hint
                else f"No verified free/0 'Claim' control found inside '{card_title}'."
            )
            eff_code = "shop_free_already_claimed" if claimed_hint else "shop_free_control_not_found"
    return ShopFreeOfferInspection(
        item=item,
        offers_tab_present=offers_tab_present,
        offers_section_active=offers_section_active,
        card_present=card_present,
        card_title=card_title,
        contents=contents,
        end_time=end_time,
        claimed_hint=claimed_hint,
        control_count=control_count,
        eligible_control_count=len(free_ctrls),
        control=free_ctrls[0] if eff_reason is None and len(free_ctrls) == 1 else None,
        blocked_reason=eff_reason,
        blocked_code=eff_code,
    )


def _known_balance_set(b: ShopBalanceSnapshot | None, *, include_bits: bool) -> set[int]:
    if b is None:
        return set()
    vals = (b.urplasma_shown, b.global_urplasma, b.uni_urplasma, b.bits_shown if include_bits else None)
    return {v for v in vals if v is not None}


def _check_dialog_after_balance(after_text: str, balances_before: ShopBalanceSnapshot | None) -> str | None:
    clean_after = collapse_ws(redact_text(after_text))
    if not clean_after:
        return None
    has_digit = any(ch.isdigit() for ch in clean_after)
    if _CURRENCY_RE.search(clean_after):
        if not has_digit or any(sym in clean_after for sym in ("€", "$", "£")):
            return f"Confirm dialog 'Afterwards' shows currency cost: {clean_after!r}."
        after_val = parse_game_int(clean_after)
        if "bit" in clean_after.lower():
            b_now = balances_before.bits_shown if balances_before is not None else None
            if b_now is None or after_val != b_now:
                return f"Confirm dialog would change Bits balance (before={b_now}, after={clean_after!r})."
            return None
        known_up = _known_balance_set(balances_before, include_bits=False)
        if not known_up or after_val not in known_up:
            return f"Confirm dialog would change Urplasma balance (after={clean_after!r})."
        return None
    if has_digit and balances_before is not None:
        after_val = parse_game_int(clean_after)
        known_all = _known_balance_set(balances_before, include_bits=True)
        if known_all and after_val not in known_all:
            return f"Confirm dialog 'Afterwards' balance {after_val} differs from before {balances_before.as_dict()}."
    return None


def verify_shop_free_confirm_dialog(
    *,
    price_text: str = "",
    dialog_text: str = "",
    button_text: str = "",
    after_text: str = "",
    balances_before: ShopBalanceSnapshot | None = None,
) -> ShopClaimConfirmCheck:
    """Verify confirm modal or JS `confirm()` states strictly Free/0 with unchanged Urplasma & Bits."""
    clean_price = collapse_ws(redact_text(price_text))
    clean_dialog = collapse_ws(redact_text(dialog_text))
    clean_btn = collapse_ws(button_text)

    if _CURRENCY_RE.search(clean_price):
        return ShopClaimConfirmCheck(
            False, clean_price, clean_dialog, f"Confirm dialog price contains currency/Urplasma: {clean_price!r}."
        )
    if clean_price and not _CONFIRM_SAFE_VAL_RE.fullmatch(clean_price):
        return ShopClaimConfirmCheck(
            False, clean_price, clean_dialog, f"Confirm dialog price is not Free/0: {clean_price!r}."
        )
    if not clean_price:
        if _CURRENCY_RE.search(clean_dialog):
            return ShopClaimConfirmCheck(
                False, clean_price, clean_dialog, f"Confirm dialog mentions currency/Urplasma: {clean_dialog!r}."
            )
        if not _FREE_WORD_RE.search(clean_dialog):
            return ShopClaimConfirmCheck(
                False, clean_price, clean_dialog, f"Confirm dialog does not explicitly state Free/0: {clean_dialog!r}."
            )
    if _CURRENCY_RE.search(clean_btn) or "€" in clean_btn or "$" in clean_btn:
        return ShopClaimConfirmCheck(
            False, clean_price, clean_dialog, f"Confirm action button indicates paid cost: {clean_btn!r}."
        )
    for num_m in _NONZERO_NUM_RE.finditer(clean_price):
        if parse_game_int(num_m.group(1)) != 0:
            return ShopClaimConfirmCheck(
                False, clean_price, clean_dialog, f"Confirm dialog shows non-zero price {num_m.group(1)!r}."
            )
    if after_err := _check_dialog_after_balance(after_text, balances_before):
        return ShopClaimConfirmCheck(False, clean_price, clean_dialog, after_err)
    return ShopClaimConfirmCheck(True, clean_price or "Free", clean_dialog, None)


def parse_shop_claim_received_info(after_html: str, *, before_contents: tuple[str, ...] = ()) -> ShopClaimReceivedInfo:
    """Extract post-claim received reward notices and Transmitter free-game count cleanly from `internalShop`."""
    soup = BeautifulSoup(after_html or "", "html.parser")
    hits: list[str] = []
    for sel in (".se-thanks", ".se-msg", ".se-ok", "#se-thanks", ".notice", ".success"):
        for node in soup.select(sel):
            if isinstance(node, Tag) and not _is_hidden(node):
                txt = collapse_ws(redact_text(tag_text(node)))
                if txt and txt not in hits:
                    hits.append(txt[:240])
    if not hits and before_contents:
        hits.extend(before_contents)
    tx_games = 0
    for source_txt in (" ".join(hits), " ".join(before_contents)):
        m_tx = _THANKS_INT_RE.search(source_txt)
        if m_tx:
            tx_games = max(0, parse_game_int(m_tx.group(1)))
            break
    if tx_games > 0:
        note = f"Free Interdimensional Transmitter games: {tx_games}"
        if note not in hits:
            hits.append(note)
    return ShopClaimReceivedInfo(items=tuple(hits), transmitter_games=tx_games)


def exp_call_extra_unsafe(onclick: str) -> str | None:
    """Validate optional 4th/5th `expShopBuy(...)` preview/URL args carry no paid cost."""
    m = _EXP_SHOP_URL_B64_RE.search(onclick or "")
    if not m:
        return None
    qs = parse_qs(urlparse(m.group("url")).query)
    if bad_k := next((k for k in PAID_QUERY_KEYS if k in qs), None):
        return f"expShopBuy URL contains paid parameter {bad_k!r}."
    raw_b64 = m.group("b64").strip()
    if len(raw_b64) >= 8 and re.fullmatch(r"[A-Za-z0-9+/=]+", raw_b64):
        try:
            dec = base64.b64decode(raw_b64, validate=True).decode("utf-8", "replace")
            p_soup = BeautifulSoup(dec, "html.parser")
            if _has_price_or_currency_markers(p_soup, text=collapse_ws(tag_text(p_soup))):
                return "expShopBuy preview HTML contains price/currency marker."
        except (binascii.Error, ValueError):
            pass
    return None


def card_balance_change_reason(card: Tag, balances: ShopBalanceSnapshot) -> str | None:
    """Return refusal reason if `card` indicates Urplasma or Bits balance would change."""
    for attr in ("data-after-urplasma", "data-after-bits", "data-balance-after"):
        raw = attr_str(card, attr)
        if raw and any(ch.isdigit() for ch in raw):
            suffix = " Bits" if "bits" in attr else ""
            if err := _check_dialog_after_balance(f"{raw}{suffix}", balances):
                return err
        for node in card.select(f"[{attr}]"):
            if isinstance(node, Tag) and (nraw := attr_str(node, attr)) and any(ch.isdigit() for ch in nraw):
                suffix = " Bits" if "bits" in attr else ""
                if err := _check_dialog_after_balance(f"{nraw}{suffix}", balances):
                    return err
    for m in _AFTERWARDS_RE.finditer(collapse_ws(tag_text(card))):
        if err := _check_dialog_after_balance(m.group(1), balances):
            return err
    return None


def parse_shop_claim_received(after_html: str, *, before_contents: tuple[str, ...] = ()) -> tuple[str, ...]:
    """Return tuple of received notice lines after a free shop claim."""
    return parse_shop_claim_received_info(after_html, before_contents=before_contents).items


__all__ = [
    "PAID_QUERY_KEYS",
    "SUPPORTED_FREE_SHOP_ITEMS",
    "ShopBalanceSnapshot",
    "ShopClaimConfirmCheck",
    "ShopClaimReceivedInfo",
    "ShopFreeControlSpec",
    "ShopFreeOfferInspection",
    "_build_inspection",
    "_has_claimed_hint",
    "_has_free_word",
    "_has_price_or_currency_markers",
    "_is_hidden",
    "balances_changed",
    "card_balance_change_reason",
    "exp_call_extra_unsafe",
    "parse_shop_claim_received",
    "parse_shop_claim_received_info",
    "read_shop_balances",
    "verify_shop_free_confirm_dialog",
]
