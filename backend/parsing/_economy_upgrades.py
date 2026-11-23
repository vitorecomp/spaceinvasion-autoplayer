"""Parser for the ``internalEconomy`` Building Upgrade panel."""

from __future__ import annotations

import re

from bs4 import BeautifulSoup, Tag

from backend.core.coercion import cap_json_int
from backend.core.redaction import redact_text
from backend.parsing._common import attr_str, collapse_ws, safe_text, tag_text

BUY_UPGRADE_CALL_RE: re.Pattern[str] = re.compile(
    r"buyUpgrade\s*\(\s*(?:'(?:\\.|[^'])*'|\"(?:\\.|[^\"])*\")\s*,\s*(\d+)\s*,\s*(\d+)\s*\)",
    re.IGNORECASE | re.ASCII,
)

_ACTIVE_SLOTS_RE: re.Pattern[str] = re.compile(
    r"(?:Active\s+Building\s+Upgrades|Aktive\s+Geb(?:ä|ae)ude-?Upgrades)\s*\[\s*(\d+)\s*/\s*(\d+)\s*\]",
    re.IGNORECASE,
)
_BRACKET_COUNTS_RE: re.Pattern[str] = re.compile(r"\[\s*(\d+)\s*/\s*(\d+)\s*\]", re.ASCII)
_DETAIL_BID_RE: re.Pattern[str] = re.compile(
    r"(?:\?|&)type=building(?:&|\b)[^#]*?\bid=(\d+)\b", re.IGNORECASE | re.ASCII
)
_SIMPLE_BID_RE: re.Pattern[str] = re.compile(r"\bid=(\d+)\b", re.IGNORECASE | re.ASCII)

_UPGRADE_BUILDING_ALIASES: dict[str, int] = {
    "pig iron mine": 1,
    "roheisenmine": 1,
    "blast furnace": 2,
    "hochofen": 2,
    "kryptonite mine": 3,
    "kryptonitmine": 3,
    "spice mine": 4,
    "spicemine": 4,
    "fusion plant": 5,
    "fusionskraftwerk": 5,
}
_VALID_UPGRADE_BIDS: frozenset[int] = frozenset({1, 2, 3, 4, 5})


def _extract_bid_from_card(card: Tag) -> int | None:
    for anchor in card.find_all("a"):
        if not isinstance(anchor, Tag):
            continue
        href = attr_str(anchor, "href")
        m_buy = BUY_UPGRADE_CALL_RE.search(href)
        if m_buy:
            bid = int(m_buy.group(1))
            if bid in _VALID_UPGRADE_BIDS:
                return bid
        m_det = _DETAIL_BID_RE.search(href) or (
            _SIMPLE_BID_RE.search(href) if "type=building" in href.lower() else None
        )
        if m_det:
            bid = int(m_det.group(1))
            if bid in _VALID_UPGRADE_BIDS:
                return bid
        name_attr = attr_str(anchor, "name").strip()
        if name_attr.isdigit() and int(name_attr) in _VALID_UPGRADE_BIDS:
            return int(name_attr)
    low_txt = tag_text(card).lower()
    for alias, bid in _UPGRADE_BUILDING_ALIASES.items():
        if alias in low_txt:
            return bid
    return None


def _card_for_slot_node(node: Tag, panel: Tag) -> Tag:
    cur: Tag = node
    best: Tag = node
    while True:
        txt = tag_text(cur)
        count = len(_ACTIVE_SLOTS_RE.findall(txt)) or len(_BRACKET_COUNTS_RE.findall(txt))
        if count > 1:
            return best
        if _extract_bid_from_card(cur) is not None:
            return cur
        best = cur
        parent = cur.parent
        if not isinstance(parent, Tag) or cur is panel:
            return best
        cur = parent


def _collect_free_links(panel: Tag) -> set[int]:
    free_bids: set[int] = set()
    for anchor in panel.find_all("a"):
        if not isinstance(anchor, Tag):
            continue
        href = attr_str(anchor, "href")
        m_buy = BUY_UPGRADE_CALL_RE.search(href)
        if m_buy:
            bid = int(m_buy.group(1))
            opt = int(m_buy.group(2))
            if bid in _VALID_UPGRADE_BIDS and opt == 0:
                free_bids.add(bid)
    return free_bids


def parse_building_upgrades(html: object) -> dict[int, dict[str, object]] | None:
    """Parse the Building Upgrade panel from ``internalEconomy`` HTML.

    Returns ``{building_id: {"active": int, "max": int, "has_free_link": bool}}``
    for each building in the panel, or ``None`` if the Building Upgrade panel is absent.
    """
    raw_html = safe_text(html) if html is not None else ""
    if not raw_html:
        return None
    soup = BeautifulSoup(raw_html, "html.parser")
    panel_node = soup.find(id="setting-upgrade")
    if isinstance(panel_node, Tag):
        panel: Tag | BeautifulSoup = panel_node
    else:
        body_txt = tag_text(soup)
        if not _ACTIVE_SLOTS_RE.search(body_txt):
            return None
        panel = soup

    panel_tag = panel if isinstance(panel, Tag) else soup
    free_bids = _collect_free_links(panel_tag) if isinstance(panel, Tag) else set()
    if isinstance(panel, BeautifulSoup):
        for anchor in panel.find_all("a"):
            if not isinstance(anchor, Tag):
                continue
            m_buy = BUY_UPGRADE_CALL_RE.search(attr_str(anchor, "href"))
            if m_buy and int(m_buy.group(1)) in _VALID_UPGRADE_BIDS and int(m_buy.group(2)) == 0:
                free_bids.add(int(m_buy.group(1)))

    out: dict[int, dict[str, object]] = {}
    for text_node in panel.find_all(string=_ACTIVE_SLOTS_RE):
        match = _ACTIVE_SLOTS_RE.search(str(text_node))
        parent = text_node.parent
        if match is None or not isinstance(parent, Tag):
            continue
        card = _card_for_slot_node(parent, panel if isinstance(panel, Tag) else parent)
        bid = _extract_bid_from_card(card)
        if bid is None or bid in out:
            continue
        active_cnt = cap_json_int(max(0, int(match.group(1))))
        max_cnt = cap_json_int(max(0, int(match.group(2))))
        out[bid] = {
            "active": active_cnt,
            "max": max_cnt,
            "has_free_link": bid in free_bids,
        }

    if not out:
        return None
    return {bid: out[bid] for bid in sorted(out)}


def extract_economy_page_text(html: object, *, max_len: int = 800) -> str:
    """Extract clean, secret-redacted visible text from an ``internalEconomy`` response."""
    raw_html = safe_text(html) if html is not None else ""
    if not raw_html:
        return ""
    soup = BeautifulSoup(raw_html, "html.parser")
    for junk in soup(["script", "style"]):
        junk.decompose()
    text = redact_text(collapse_ws(soup.get_text(" ", strip=True)))
    return text[:max_len] + "...[truncated]" if len(text) > max_len else text


__all__ = [
    "BUY_UPGRADE_CALL_RE",
    "extract_economy_page_text",
    "parse_building_upgrades",
]
