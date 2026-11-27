"""Pure HTML parsers for read-only BitMeUp ``internalShop`` summary & upgrades (`shop-read`)."""

from __future__ import annotations

from dataclasses import dataclass
import re
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup, Tag

from backend.core.coercion import parse_game_int

_SPACE_RE = re.compile(r"\s+")
_NUM_GRP = r"(\d[\d.,]*(?:\s\d{3})*)"
_RATIO_RE = re.compile(r"(\d[\d.,]*)\s*/\s*(\d[\d.,]*)")
_SE_SHOP_BALANCE_RE = re.compile(r'window\.seShop\s*=\s*\{.*?"balance"\s*:\s*(\d+)', re.DOTALL)
_GLOBAL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(rf"\bglobal(?:\s*[-:]?\s*(?:urplasma|account))?\s*[:=-]\s*{_NUM_GRP}", re.IGNORECASE),
    re.compile(rf"\b{_NUM_GRP}\s*(?:urplasma\s*)?\(\s*global\s*\)", re.IGNORECASE),
)
_UNI_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        rf"\b(?:uni(?:vers(?:e|um))?)(?:\s*[-:]?\s*urplasma)?\s*[:=-]\s*{_NUM_GRP}",
        re.IGNORECASE,
    ),
    re.compile(rf"\b{_NUM_GRP}\s*(?:urplasma\s*)?\(\s*(?:uni|univers(?:e|um))\s*\)", re.IGNORECASE),
)


@dataclass(frozen=True)
class ShopInspectSummary:
    """Extracted title and Urplasma balance metadata from `internalShop` HTML."""

    title: str
    urplasma_shown: int | None
    global_urplasma: int | None
    uni_urplasma: int | None


@dataclass(frozen=True)
class ShopUpgradeItem:
    """Single upgrade entry parsed from the `internalShop` Upgrades tab (`cat=upgrade`)."""

    upgrade_id: int | None
    category: str
    title: str
    description: str
    price: int | None
    bought: int | None
    max_limit: int | None
    control_href: str
    disabled: bool = False


def _norm_space(raw: object) -> str:
    return _SPACE_RE.sub(" ", str(raw or "")).strip()


def _extract_title(soup: BeautifulSoup) -> str:
    title_tag = soup.find("title")
    if isinstance(title_tag, Tag):
        txt = _norm_space(title_tag.get_text(" ", strip=True))
        if txt:
            return txt[:160]
    for sel in ("h1", "h2", ".se-ttitle", ".shop-title", ".header", "#content h1"):
        node = soup.select_one(sel)
        if isinstance(node, Tag):
            txt = _norm_space(node.get_text(" ", strip=True))
            if txt:
                return txt[:160]
    return ""


def _parse_optional_amount(raw: object) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    txt = _norm_space(raw)
    if not txt or not any(ch.isdigit() for ch in txt):
        return None
    return parse_game_int(txt)


def _extract_balance(
    soup: BeautifulSoup,
    text: str,
    *,
    selectors: tuple[str, ...],
    data_attrs: tuple[str, ...],
    patterns: tuple[re.Pattern[str], ...],
) -> int | None:
    for sel in selectors:
        node = soup.select_one(sel)
        if not isinstance(node, Tag):
            continue
        for attr in data_attrs:
            if (parsed := _parse_optional_amount(node.get(attr))) is not None:
                return parsed
        if (parsed := _parse_optional_amount(node.get_text(" ", strip=True))) is not None:
            return parsed
    for pat in patterns:
        if m := pat.search(text):
            if (parsed := _parse_optional_amount(m.group(1))) is not None:
                return parsed
    return None


def _extract_urplasma_shown(soup: BeautifulSoup, raw_html: str) -> int | None:
    for sel, attrs in (
        ("#se[data-balance]", ("data-balance",)),
        (".se-bar .se-bal", ()),
        (".se-bal", ()),
    ):
        node = soup.select_one(sel)
        if not isinstance(node, Tag):
            continue
        for attr in attrs:
            if (parsed := _parse_optional_amount(node.get(attr))) is not None:
                return parsed
        if (parsed := _parse_optional_amount(node.get_text(" ", strip=True))) is not None:
            return parsed
    if m := _SE_SHOP_BALANCE_RE.search(raw_html):
        return _parse_optional_amount(m.group(1))
    return None


def parse_shop_inspect_summary(html: str) -> ShopInspectSummary:
    """Extract `<title>`, single printed `urplasma_shown`, and explicit Global/Uni balances if shown."""
    raw = html or ""
    soup = BeautifulSoup(raw, "html.parser")
    title = _extract_title(soup)
    urplasma_shown = _extract_urplasma_shown(soup, raw)
    for bad in soup.select("script, style, .se-task"):
        if isinstance(bad, Tag):
            bad.decompose()
    visible_text = _norm_space(soup.get_text(" ", strip=True))
    global_up = _extract_balance(
        soup,
        visible_text,
        selectors=("[data-global-urplasma]", "#global-urplasma", ".global-urplasma", ".urplasma-global"),
        data_attrs=("data-global-urplasma", "data-value"),
        patterns=_GLOBAL_PATTERNS,
    )
    uni_up = _extract_balance(
        soup,
        visible_text,
        selectors=("[data-uni-urplasma]", "#uni-urplasma", ".uni-urplasma", ".urplasma-uni"),
        data_attrs=("data-uni-urplasma", "data-value"),
        patterns=_UNI_PATTERNS,
    )
    return ShopInspectSummary(
        title=title,
        urplasma_shown=urplasma_shown,
        global_urplasma=global_up,
        uni_urplasma=uni_up,
    )


def _extract_bought_max(tile: Tag) -> tuple[int | None, int | None]:
    cnt_node = tile.select_one(".se-cnt")
    if isinstance(cnt_node, Tag):
        if m := _RATIO_RE.search(_norm_space(cnt_node.get_text(" ", strip=True))):
            return _parse_optional_amount(m.group(1)), _parse_optional_amount(m.group(2))
    return None, None


def _parse_upgrade_tile(tile: Tag) -> ShopUpgradeItem:
    btn = tile.select_one("button[data-url], a[href]")
    href = ""
    category = ""
    upgrade_id: int | None = None
    price: int | None = None
    disabled = False
    btn_title = ""
    btn_desc = ""
    if isinstance(btn, Tag):
        raw_href = btn.get("data-url") if btn.name == "button" else btn.get("href")
        href = _norm_space(raw_href)
        qs = parse_qs(urlparse(href).query)
        category = _norm_space((qs.get("cat") or ("",))[0])
        upgrade_id = _parse_optional_amount((qs.get("id") or ("",))[0])
        price = _parse_optional_amount(btn.get("data-p"))
        if price is None:
            price = _parse_optional_amount(btn.get_text(" ", strip=True))
        disabled = btn.has_attr("disabled")
        btn_title = _norm_space(btn.get("data-t"))
        btn_desc = _norm_space(btn.get("data-v"))

    b_tag = tile.find("b")
    title = btn_title or (_norm_space(b_tag.get_text(" ", strip=True)) if isinstance(b_tag, Tag) else "")
    desc_tag = next(
        (sp for sp in tile.find_all("span", recursive=False) if "se-tag" not in (sp.get("class") or [])), None
    )
    description = btn_desc or (_norm_space(desc_tag.get_text(" ", strip=True)) if isinstance(desc_tag, Tag) else "")
    bought, max_limit = _extract_bought_max(tile)
    if max_limit is not None and max_limit > 0 and bought is not None and bought >= max_limit:
        disabled = True
    return ShopUpgradeItem(
        upgrade_id=upgrade_id,
        category=category or "upgrade",
        title=title,
        description=description,
        price=price,
        bought=bought,
        max_limit=max_limit,
        control_href=href,
        disabled=disabled,
    )


def parse_shop_upgrades(html: str) -> tuple[ShopUpgradeItem, ...]:
    """Parse `cat=upgrade` entries (title, price, bought/max, control href) without clicking controls."""
    soup = BeautifulSoup(html or "", "html.parser")
    tiles = [t for t in soup.select('section.se-sec[data-sec="upgrades"] .se-tile') if isinstance(t, Tag)]
    if not tiles:
        for t in soup.select(".se-tile"):
            if isinstance(t, Tag) and t.select_one('button[data-url*="cat=upgrade"], a[href*="cat=upgrade"]'):
                tiles.append(t)
    items = [_parse_upgrade_tile(t) for t in tiles]
    return tuple(item for item in items if item.title or item.control_href)


__all__ = [
    "ShopInspectSummary",
    "ShopUpgradeItem",
    "parse_shop_inspect_summary",
    "parse_shop_upgrades",
]
