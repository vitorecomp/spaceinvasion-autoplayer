"""Read-only HTML parsers for header Gold balance (`#pump`) and `internalEventShop&autoevent=1`."""

from __future__ import annotations

from dataclasses import dataclass
import re

from bs4 import BeautifulSoup, Tag

from backend.core.coercion import coerce_int
from backend.core.redaction import redact_text
from backend.parsing._common import attr_str, collapse_ws, safe_text, tag_text

_AUTOEVENT_RE = re.compile(r"(?:[?&])autoevent=1(?:[&#'\";\s]|$)", re.IGNORECASE | re.ASCII)
_EVENT_SHOP_HREF_RE = re.compile(r"(?:[?&])action=internalEventShop(?:[&#'\";\s]|$)", re.IGNORECASE | re.ASCII)
_TREASURE_COUNTER_RE = re.compile(
    r"treasure\s*hunt[^:]*:\s*([\d.,]+)\s*/\s*([\d.,]+)",
    re.IGNORECASE | re.ASCII,
)
_BUY_PACK_RE = re.compile(
    r"buy_pack\(\s*(\d+)\s*,\s*(['\"])(.*?)\2\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(['\"])([^'\"]*)\6\s*\)",
    re.IGNORECASE | re.DOTALL | re.ASCII,
)
_FORBIDDEN_OFFER_RE = re.compile(
    r"\b(?:urplasma|gotoshop|payment|checkout|eur|usd)\b|[€$£]",
    re.IGNORECASE | re.ASCII,
)
_COST_VALUE_RE = re.compile(
    r"(\d[\d.,]*)\s*(?:gold|urplasma|[€$£]|eur|usd)\b",
    re.IGNORECASE | re.ASCII,
)
_RATE_LIMIT_MARKERS: tuple[str, ...] = ("too many requests", "zu viele anfragen", "rate limit", "please wait a moment")
_NOISE_SELECTORS: tuple[str, ...] = (
    "script",
    "style",
    "#bnews-body",
    "#login-accept",
    ".header-wrapper",
    "#acc-overview",
)
_MAX_EXCERPT_CHARS: int = 1500


@dataclass(frozen=True)
class GoldShopOffer:
    """Single read-only Gold Shop offer row/card entry with Urplasma/real-money flag."""

    name: str
    cost: int
    idx: int = 0
    input_id: str = ""
    tier: int = 0
    forbidden: bool = False


@dataclass(frozen=True)
class GoldShopStatus:
    """Read-only parse snapshot for `internalEventShop&autoevent=1` and header Gold balance."""

    page_present: bool
    gold_balance: int | None
    treasure_hunt_count: int = 0
    treasure_hunt_max: int = 0
    offers: tuple[GoldShopOffer, ...] = ()
    text_excerpt: str = ""


def _parse_locale_int(raw: str, default: int = 0) -> int:
    digits = re.sub(r"[^\d]", "", str(raw or ""))
    return coerce_int(digits, default) if digits else default


def _is_gold_header_link(tag: Tag) -> bool:
    href = attr_str(tag, "href")
    return bool(_EVENT_SHOP_HREF_RE.search(href) and _AUTOEVENT_RE.search(href))


def parse_header_gold_balance(html: object, *, soup: BeautifulSoup | None = None) -> int | None:
    """Extract integer header Gold balance from `#pump` / `autoevent=1` header links with 0 extra views."""
    raw = safe_text(html) if html is not None else ""
    if not raw.strip():
        return None
    low = raw.lower()
    if "bitmeup-login" in low or "sip-tab-universe" in low:
        return None
    if "#pump" not in low and 'id="pump"' not in low and "id='pump'" not in low and "autoevent=1" not in low:
        return None
    eff_soup = BeautifulSoup(raw, "html.parser") if soup is None else soup
    root: BeautifulSoup | Tag = eff_soup.select_one(".header-wrapper") or eff_soup

    pump = root.select_one("#pump")
    if isinstance(pump, Tag):
        pump_link = pump.find("a")
        if pump_link is None or _is_gold_header_link(pump_link) or not attr_str(pump_link, "href"):
            val_txt = tag_text(pump)
            if re.search(r"\d", val_txt):
                return _parse_locale_int(val_txt, 0)

    for link in root.find_all("a"):
        if isinstance(link, Tag) and _is_gold_header_link(link):
            val_txt = tag_text(link)
            if re.fullmatch(r"[\d.,]+", val_txt):
                return _parse_locale_int(val_txt, 0)
            if (m := re.search(r"([\d.,]+)", val_txt)) is not None and "gold" in val_txt.lower():
                return _parse_locale_int(m.group(1), 0)
    return None


def _page_content_root(soup: BeautifulSoup) -> Tag | None:
    pc = soup.select_one(".page-content")
    if isinstance(pc, Tag):
        clone = BeautifulSoup(str(pc), "html.parser")
        for sel in _NOISE_SELECTORS:
            for node in clone.select(sel):
                node.decompose()
        body = clone.select_one(".page-content") or clone
        return body if isinstance(body, Tag) else None
    return None


def _has_gold_shop_markers(pc: Tag | None, raw_low: str) -> bool:
    if pc is None:
        return "buy_pack(" in raw_low and "gold" in raw_low
    pc_html_low = str(pc).lower()
    pc_txt_low = tag_text(pc).lower()
    if "buy_pack(" in pc_html_low:
        return True
    if "gold_new.png" in pc_html_low or "gold" in pc_txt_low:
        return bool(
            _TREASURE_COUNTER_RE.search(pc_txt_low)
            or "autoevent=1" in pc_html_low
            or "gold shop" in pc_txt_low
            or "event shop" in pc_txt_low
            or pc.select(".nachricht, .shop-item, .offer, .event-shop-item, button, input[type='submit']")
        )
    return False


def _parse_gold_shop_offers(root: Tag) -> tuple[GoldShopOffer, ...]:
    offers: list[GoldShopOffer] = []
    seen_packs: set[tuple[int, int, str]] = set()
    covered_nodes: set[int] = set()

    for el in root.find_all(True):
        if not isinstance(el, Tag):
            continue
        oc = attr_str(el, "onclick")
        if "buy_pack" not in oc or (m := _BUY_PACK_RE.search(oc)) is None:
            continue
        tier, raw_name, cost, idx, input_id = int(m.group(1)), m.group(3), int(m.group(4)), int(m.group(5)), m.group(7)
        name = redact_text(collapse_ws(raw_name))[:160]
        key = (tier, idx, name.lower())
        if key in seen_packs:
            continue
        seen_packs.add(key)
        row_parent = el.find_parent(["tr", "li"])
        if row_parent is None:
            div_parent = el.find_parent("div")
            if isinstance(div_parent, Tag):
                pack_btns = div_parent.select("[onclick*='buy_pack']")
                if len(pack_btns) <= 1 and not div_parent.select(".offer, .shop-item, .event-shop-item"):
                    row_parent = div_parent
        row_ctx = tag_text(row_parent if isinstance(row_parent, Tag) else el)
        forbidden = bool(_FORBIDDEN_OFFER_RE.search(f"{name} {oc} {row_ctx}"))
        offers.append(
            GoldShopOffer(
                name=name,
                cost=max(0, cost),
                idx=max(0, idx),
                input_id=redact_text(str(input_id or "").strip())[:64],
                tier=max(0, tier),
                forbidden=forbidden,
            )
        )
        covered_nodes.add(id(row_parent if isinstance(row_parent, Tag) else el))

    for card in root.select(".shop-item, .offer, .event-shop-item, tr"):
        if not isinstance(card, Tag) or id(card) in covered_nodes:
            continue
        txt = tag_text(card)
        if not txt or len(txt) < 3:
            continue
        has_action = bool(card.select("button, input[type='submit'], input[type='button'], a[onclick], a[href*='buy']"))
        m_cost = _COST_VALUE_RE.search(txt)
        if not has_action and m_cost is None:
            continue
        raw_title_el = card.select_one("h2, h3, h4, .title, .name, strong, b, td")
        raw_title = tag_text(raw_title_el) if isinstance(raw_title_el, Tag) else txt
        name = redact_text(collapse_ws(raw_title or txt))[:160]
        if not name:
            continue
        cost = _parse_locale_int(m_cost.group(1), 0) if m_cost is not None else 0
        attrs_blob = " ".join(
            f"{attr_str(n, 'onclick')} {attr_str(n, 'href')}"
            for n in [card, *card.find_all(["a", "button", "input"])]
            if isinstance(n, Tag)
        )
        forbidden = bool(_FORBIDDEN_OFFER_RE.search(f"{txt} {attrs_blob}"))
        idx_val = coerce_int(attr_str(card, "data-idx") or attr_str(card, "data-offer-id"), len(offers))
        input_tag = card.select_one("input[id]")
        input_id = redact_text(attr_str(input_tag, "id") if isinstance(input_tag, Tag) else "")[:64]
        offers.append(
            GoldShopOffer(name=name, cost=max(0, cost), idx=max(0, idx_val), input_id=input_id, forbidden=forbidden)
        )
    return tuple(offers)


def parse_gold_event_shop(html: object) -> GoldShopStatus:
    """Read-only parser for `internalEventShop&autoevent=1` Gold Shop status, offers, and excerpt."""
    raw = safe_text(html) if html is not None else ""
    if not raw.strip():
        return GoldShopStatus(page_present=False, gold_balance=None)
    low = raw.lower()
    if "bitmeup-login" in low or "sip-tab-universe" in low:
        return GoldShopStatus(page_present=False, gold_balance=None)
    if any(tok in low for tok in _RATE_LIMIT_MARKERS) and "buy_pack" not in low and ".page-content" not in low:
        return GoldShopStatus(page_present=False, gold_balance=None)

    soup = BeautifulSoup(raw, "html.parser")
    gold_balance = parse_header_gold_balance(raw, soup=soup)
    pc = _page_content_root(soup)
    if not _has_gold_shop_markers(pc, low):
        return GoldShopStatus(page_present=False, gold_balance=gold_balance)

    scope_root: Tag = pc if pc is not None else soup
    pc_txt = tag_text(scope_root)
    th_m = _TREASURE_COUNTER_RE.search(pc_txt)
    th_count = _parse_locale_int(th_m.group(1), 0) if th_m is not None else 0
    th_max = _parse_locale_int(th_m.group(2), 0) if th_m is not None else 0
    offers = _parse_gold_shop_offers(scope_root)
    excerpt = redact_text(collapse_ws(pc_txt))[:_MAX_EXCERPT_CHARS]
    return GoldShopStatus(
        page_present=True,
        gold_balance=gold_balance,
        treasure_hunt_count=th_count,
        treasure_hunt_max=th_max,
        offers=offers,
        text_excerpt=excerpt,
    )


__all__ = [
    "GoldShopOffer",
    "GoldShopStatus",
    "parse_gold_event_shop",
    "parse_header_gold_balance",
]
