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
_CHEST_BATCH_RE = re.compile(r"(?:[?&])chest=(\d+)(?:[&#'\";\s]|$)", re.IGNORECASE | re.ASCII)
_CHEST_COUNT_RE = re.compile(r"\bx\s*([\d.,]+)\b", re.IGNORECASE | re.ASCII)
_TREASURE_COUNTER_RE = re.compile(
    r"(?:treasure\s*hunt|hunted\s+this\s+week|woche\s+gejagt)[^:\n]*:\s*([\d.,]+)\s*/\s*([\d.,]+)",
    re.IGNORECASE | re.ASCII,
)
_BUY_PACK_RE = re.compile(
    r"buy_pack\(\s*(\d+)\s*,\s*(['\"])(.*?)\2\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(['\"])([^'\"]*)\6\s*\)",
    re.IGNORECASE | re.DOTALL | re.ASCII,
)
_BUY_PACK_4_RE = re.compile(
    r"buy_pack\(\s*(['\"])(.*?)\1\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(['\"])([^'\"]*)\5\s*\)",
    re.IGNORECASE | re.DOTALL | re.ASCII,
)
_FORBIDDEN_OFFER_RE = re.compile(
    r"\b(?:urplasma|gotoshop|payment|checkout|eur|usd|planet\s*move|planeten[\s-]*umzug)\b|[€$£]",
    re.IGNORECASE | re.ASCII,
)
_COST_VALUE_RE = re.compile(
    r"(\d[\d.,]*)\s*(?:gold|urplasma|[€$£]|eur|usd)\b",
    re.IGNORECASE | re.ASCII,
)
_CHEST_LOOT_RES_RE = re.compile(
    r"\b(?:pig\s*iron|roheisen|metal|metall|kryptonite|kryptonit|spice|gold)\s*:",
    re.IGNORECASE | re.ASCII,
)
_GOLD_LOG_TS_RE = re.compile(r"\b(?:\d{4}-\d{2}-\d{2}|\d{2}\.\d{2}\.\d{4})\s+\d{2}:\d{2}:\d{2}\b", re.ASCII)
_GOLD_LOG_TEXT_RE = re.compile(r"\b(?:buy\s+item\s*:|item\s+gekauft\s*:|gold\s*log)\b", re.IGNORECASE | re.ASCII)
_GOLD_LOG_HEAD_RE = re.compile(r"\bgold\s*log\b", re.IGNORECASE | re.ASCII)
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
    unopened_chests: int = 0
    loot_batches: tuple[int, ...] = ()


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
        return ("buy_pack(" in raw_low or "chest=" in raw_low) and ("gold" in raw_low or "autoevent=1" in raw_low)
    pc_html_low = str(pc).lower()
    pc_txt_low = tag_text(pc).lower()
    if "buy_pack(" in pc_html_low or "gs-overlay" in pc_html_low or "chest.jpeg" in pc_html_low:
        return True
    if "gold_new.png" in pc_html_low or "gold" in pc_txt_low or "chest=" in pc_html_low:
        return bool(
            _TREASURE_COUNTER_RE.search(pc_txt_low)
            or "autoevent=1" in pc_html_low
            or "gold shop" in pc_txt_low
            or "event shop" in pc_txt_low
            or pc.select(".nachricht, .shop-item, .offer, .event-shop-item, button, input[type='submit']")
        )
    return False


def _parse_chest_widget(root: Tag) -> tuple[int, tuple[int, ...]]:
    batches: set[int] = set()
    for el in root.find_all(True):
        if not isinstance(el, Tag):
            continue
        for attr_name in ("onclick", "href"):
            val = attr_str(el, attr_name)
            if "chest=" not in val or not _AUTOEVENT_RE.search(val):
                continue
            if (m := _CHEST_BATCH_RE.search(val)) is not None and (batch := int(m.group(1))) > 0:
                batches.add(batch)

    unopened = 0
    for img in root.find_all("img"):
        if not isinstance(img, Tag):
            continue
        src = attr_str(img, "src").lower()
        if "chest" not in src:
            continue
        container: Tag | None = img.parent if isinstance(img.parent, Tag) else None
        for _ in range(3):
            if container is None or "buy_pack" in str(container).lower():
                break
            clone = BeautifulSoup(str(container), "html.parser")
            for btn in clone.select("button, input, a, [onclick*='chest='], [href*='chest=']"):
                btn.decompose()
            if (cm := _CHEST_COUNT_RE.search(tag_text(clone))) is not None:
                unopened = max(0, _parse_locale_int(cm.group(1), 0))
                return unopened, tuple(sorted(batches))
            container = container.parent if isinstance(container.parent, Tag) else None
    return unopened, tuple(sorted(batches))


def _match_buy_pack(blob: str) -> tuple[int, str, int, int, str] | None:
    if "buy_pack" not in blob:
        return None
    if (m5 := _BUY_PACK_RE.search(blob)) is not None:
        return int(m5.group(1)), m5.group(3), int(m5.group(4)), int(m5.group(5)), m5.group(7)
    if (m4 := _BUY_PACK_4_RE.search(blob)) is not None:
        return 0, m4.group(2), int(m4.group(3)), int(m4.group(4)), m4.group(6)
    return None


def _is_inside_covered_or_popup(card: Tag, covered_nodes: set[int]) -> bool:
    if id(card) in covered_nodes:
        return True
    if card.select("[onclick*='buy_pack'], [href*='buy_pack'], [onclick*='chest='], [href*='chest=']"):
        return True
    cur: Tag | None = card
    while isinstance(cur, Tag):
        if id(cur) in covered_nodes:
            return True
        cid = attr_str(cur, "id").lower()
        if cid == "gs-overlay" or cid.startswith("gold-amount-"):
            return True
        cur = cur.parent if isinstance(cur.parent, Tag) else None
    return False


def _is_non_offer_banner_or_log_row(card: Tag, txt: str) -> bool:
    """Exclude chest loot reward banners and Gold Log history rows from fallback offer matching."""
    if len(_CHEST_LOOT_RES_RE.findall(txt)) >= 2:
        return True
    if _GOLD_LOG_TS_RE.search(txt) or _GOLD_LOG_TEXT_RE.search(txt):
        return True
    anc: Tag | None = card.parent if isinstance(card.parent, Tag) else None
    for _ in range(4):
        if anc is None:
            break
        ident = f"{attr_str(anc, 'id')} {attr_str(anc, 'class')}".lower()
        if "gold-log" in ident or "goldlog" in ident or "gold_log" in ident:
            return True
        if anc.name == "table":
            head_els = anc.select("caption, thead, th")
            if any(_GOLD_LOG_HEAD_RE.search(tag_text(h)) for h in head_els if isinstance(h, Tag)):
                return True
            prev = anc.find_previous_sibling(["h1", "h2", "h3", "h4", "div", "p", "b", "strong"])
            if isinstance(prev, Tag) and len(ptxt := tag_text(prev)) <= 60 and _GOLD_LOG_HEAD_RE.search(ptxt):
                return True
        elif anc.name in ("div", "section") and not anc.select("[onclick*='buy_pack'], [href*='buy_pack']"):
            for h in anc.select("h1, h2, h3, h4, .title, strong, b"):
                if isinstance(h, Tag) and len(htxt := tag_text(h)) <= 60 and _GOLD_LOG_HEAD_RE.search(htxt):
                    return True
        anc = anc.parent if isinstance(anc.parent, Tag) else None
    return False


def _parse_gold_shop_offers(root: Tag) -> tuple[GoldShopOffer, ...]:
    offers: list[GoldShopOffer] = []
    seen_packs: set[tuple[int, int, str]] = set()
    covered_nodes: set[int] = set()

    for el in root.find_all(True):
        if not isinstance(el, Tag):
            continue
        oc = attr_str(el, "onclick")
        hr = attr_str(el, "href")
        matched = _match_buy_pack(oc) or _match_buy_pack(hr)
        if matched is None:
            continue
        tier, raw_name, cost, idx, input_id = matched
        name = redact_text(collapse_ws(raw_name))[:160]
        key = (tier, idx, name.lower())
        if not name or key in seen_packs:
            continue
        seen_packs.add(key)
        row_parent = el.find_parent(["tr", "li"])
        if row_parent is None:
            for cls_sel in ("div.nachricht", "div"):
                cand = el.find_parent("div") if cls_sel == "div" else el.find_parent("div", class_="nachricht")
                if isinstance(cand, Tag):
                    pack_btns = cand.select("[onclick*='buy_pack'], [href*='buy_pack']")
                    if len(pack_btns) <= 1 and not cand.select(".offer, .shop-item, .event-shop-item"):
                        row_parent = cand
                        break
        row_ctx = tag_text(row_parent if isinstance(row_parent, Tag) else el)
        forbidden = bool(_FORBIDDEN_OFFER_RE.search(f"{name} {oc} {hr} {row_ctx}"))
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
        pop_parent = el.find_parent(id=re.compile(r"^gold-amount-"))
        if isinstance(pop_parent, Tag):
            covered_nodes.add(id(pop_parent))

    for card in root.select(".shop-item, .offer, .event-shop-item, tr"):
        if not isinstance(card, Tag) or _is_inside_covered_or_popup(card, covered_nodes):
            continue
        txt = tag_text(card)
        if not txt or len(txt) < 3 or _is_non_offer_banner_or_log_row(card, txt):
            continue
        m_cost = _COST_VALUE_RE.search(txt)
        cost = _parse_locale_int(m_cost.group(1), 0) if m_cost is not None else 0
        attrs_blob = " ".join(
            f"{attr_str(n, 'onclick')} {attr_str(n, 'href')}"
            for n in [card, *card.find_all(["a", "button", "input"])]
            if isinstance(n, Tag)
        )
        forbidden = bool(_FORBIDDEN_OFFER_RE.search(f"{txt} {attrs_blob}"))
        if cost <= 0 and not forbidden:
            continue
        raw_title_el = card.select_one("h2, h3, h4, .title, .name, strong, b, td")
        raw_title = tag_text(raw_title_el) if isinstance(raw_title_el, Tag) else txt
        name = redact_text(collapse_ws(raw_title or txt))[:160]
        if not name or name.lower() in {"amount", "menge"}:
            continue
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
    unopened_chests, loot_batches = _parse_chest_widget(scope_root)
    offers = _parse_gold_shop_offers(scope_root)
    excerpt = redact_text(collapse_ws(pc_txt))[:_MAX_EXCERPT_CHARS]
    return GoldShopStatus(
        page_present=True,
        gold_balance=gold_balance,
        treasure_hunt_count=th_count,
        treasure_hunt_max=th_max,
        offers=offers,
        text_excerpt=excerpt,
        unopened_chests=unopened_chests,
        loot_batches=loot_batches,
    )


__all__ = [
    "GoldShopOffer",
    "GoldShopStatus",
    "parse_gold_event_shop",
    "parse_header_gold_balance",
]
