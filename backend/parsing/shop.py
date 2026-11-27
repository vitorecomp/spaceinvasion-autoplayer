"""Pure HTML parser for read-only BitMeUp ``internalShop`` summary fields (`shop-read`)."""

from __future__ import annotations

from dataclasses import dataclass
import re

from bs4 import BeautifulSoup, Tag

from backend.core.coercion import parse_game_int

_TITLE_RE = re.compile(r"\s+")
_NUM_GRP = r"(\d[\d.,]*(?:\s\d{3})*)"
_GLOBAL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(rf"\bglobal(?:\s*[-:]?\s*(?:urplasma|account))?\s*[:=-]\s*{_NUM_GRP}", re.IGNORECASE),
    re.compile(rf"\b{_NUM_GRP}\s*(?:urplasma\s*)?\(\s*global\s*\)", re.IGNORECASE),
    re.compile(rf"\b{_NUM_GRP}\s*global\s+urplasma\b", re.IGNORECASE),
)
_UNI_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        rf"\b(?:uni(?:vers(?:e|um))?)(?:\s*[-:]?\s*urplasma)?\s*[:=-]\s*{_NUM_GRP}",
        re.IGNORECASE,
    ),
    re.compile(rf"\b{_NUM_GRP}\s*(?:urplasma\s*)?\(\s*(?:uni|univers(?:e|um))\s*\)", re.IGNORECASE),
    re.compile(rf"\b{_NUM_GRP}\s*(?:uni|univers(?:e|um))\s+urplasma\b", re.IGNORECASE),
)


@dataclass(frozen=True)
class ShopInspectSummary:
    """Extracted title and optional Urplasma balances from `internalShop` HTML."""

    title: str
    global_urplasma: int | None
    uni_urplasma: int | None


def _norm_space(raw: str) -> str:
    return _TITLE_RE.sub(" ", raw or "").strip()


def _extract_title(soup: BeautifulSoup) -> str:
    title_tag = soup.find("title")
    if isinstance(title_tag, Tag):
        txt = _norm_space(title_tag.get_text(" ", strip=True))
        if txt:
            return txt[:160]
    for sel in ("h1", "h2", ".shop-title", ".header", "#content h1"):
        node = soup.select_one(sel)
        if isinstance(node, Tag):
            txt = _norm_space(node.get_text(" ", strip=True))
            if txt:
                return txt[:160]
    return ""


def _parse_optional_amount(raw: object) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    txt = _norm_space(str(raw))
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


def parse_shop_inspect_summary(html: str) -> ShopInspectSummary:
    """Extract `<title>` and any printed Global / Uni Urplasma balances without clicking shop controls."""
    soup = BeautifulSoup(html or "", "html.parser")
    title = _extract_title(soup)
    for bad in soup.find_all(["script", "style"]):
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
    return ShopInspectSummary(title=title, global_urplasma=global_up, uni_urplasma=uni_up)


__all__ = ["ShopInspectSummary", "parse_shop_inspect_summary"]
