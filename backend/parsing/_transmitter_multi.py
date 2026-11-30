"""Parsers for Interdimensional Transmitter `x5`/`x10` button safety and multi-prize extraction."""

from __future__ import annotations

from collections import Counter
import re

from bs4 import BeautifulSoup, Tag

from backend.parsing._common import attr_str, safe_text, tag_text
from backend.parsing._transmitter_extras import parse_transmitter_history_rows

TM_BUTTON_ID_BY_PLAY_COUNT: dict[int, str] = {
    1: "tm.submit",
    5: "tm.submit.1",
    10: "tm.submit.2",
}

_FREE_LABEL_RE = re.compile(r"\b(?:free|gratis|kostenlos|frei)\b", re.IGNORECASE)
_MULTI_TIER_TOKEN_RE = re.compile(r"\b(?:x\s*(?:5|10)|(?:5|10)\s*x)\b", re.IGNORECASE | re.ASCII)
_PRICE_TEXT_RE = re.compile(
    r"(?:\b(?:activate\s+for|aktivieren\s+f[uü]r)\b|\b\d+\s*(?:up|urplasma)\b|\burplasma\b)",
    re.IGNORECASE,
)
_BARE_DIGIT_RE = re.compile(r"\b\d+\b", re.ASCII)
_HIDDEN_STYLE_RE = re.compile(r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\b", re.IGNORECASE)
_URPLASMA_SEL = ".urplasma-icon-30, .urplasma-base, [class*='urplasma']"


def _has_urplasma_marker_in_tag(tag: Tag) -> bool:
    if tag.select_one(_URPLASMA_SEL) is not None:
        return True
    txt = tag_text(tag)
    if _PRICE_TEXT_RE.search(txt):
        return True
    stripped = _MULTI_TIER_TOKEN_RE.sub(" ", txt)
    if _BARE_DIGIT_RE.search(stripped):
        return True
    return False


def inspect_transmitter_button_controls(html: object, *, play_count: int = 1) -> dict[str, object]:
    """Inspect target `#tm.submit` / `.1` / `.2` button and surrounding cell for zero-Urplasma safety."""
    btn_id = TM_BUTTON_ID_BY_PLAY_COUNT.get(int(play_count), "tm.submit")
    raw = safe_text(html) if html is not None else ""
    out: dict[str, object] = {
        "play_count": int(play_count),
        "button_id": btn_id,
        "button_present": False,
        "button_visible_html": False,
        "button_disabled": False,
        "button_has_free_label": False,
        "button_text": "",
        "button_has_urplasma": False,
        "adjacent_has_urplasma": False,
        "adjacent_text": "",
    }
    if not raw:
        return out
    soup = BeautifulSoup(raw, "html.parser")
    form = soup.find(id="tm.form")
    scope: Tag = form if isinstance(form, Tag) else soup
    btn = scope.find(id=btn_id)
    if not isinstance(btn, Tag):
        return out
    out["button_present"] = True
    btn_txt = tag_text(btn)
    style = attr_str(btn, "style")
    disabled = btn.has_attr("disabled") or attr_str(btn, "aria-disabled").strip().lower() == "true"
    out["button_disabled"] = bool(disabled)
    out["button_visible_html"] = bool(not disabled and not _HIDDEN_STYLE_RE.search(style))
    out["button_has_free_label"] = bool(_FREE_LABEL_RE.search(btn_txt))
    out["button_text"] = btn_txt
    out["button_has_urplasma"] = _has_urplasma_marker_in_tag(btn)
    parent = btn.parent
    if isinstance(parent, Tag) and parent.name in ("td", "div", "span"):
        p_style = attr_str(parent, "style")
        if _HIDDEN_STYLE_RE.search(p_style):
            out["button_visible_html"] = False
        if len(parent.find_all("button")) <= 1 and not parent.find_all("a"):
            out["adjacent_has_urplasma"] = _has_urplasma_marker_in_tag(parent)
            out["adjacent_text"] = tag_text(parent)
        else:
            adj_tags = [
                t
                for t in (btn.previous_sibling, btn.next_sibling)
                if isinstance(t, Tag) and t.name not in ("a", "button")
            ]
            out["adjacent_has_urplasma"] = any(_has_urplasma_marker_in_tag(t) for t in adj_tags)
            out["adjacent_text"] = " ".join(tag_text(t) for t in adj_tags).strip()
    return out


def extract_transmitter_multi_prizes(
    before_html: object,
    after_html: object,
    *,
    ajax_win_hint: str = "",
) -> tuple[list[str], str]:
    """Extract all newly won prizes (`unten` multiset diff oldest->newest) plus raw banner text."""
    after_raw = safe_text(after_html) if after_html is not None else ""
    before_raw = safe_text(before_html) if before_html is not None else ""
    banner_chunks: list[str] = []
    if after_raw:
        soup = BeautifulSoup(after_raw, "html.parser")
        for sel in ('[data-idt-teil="gewinn"] #winning', '[data-idt-teil="gewinn"]', '[data-idt-teil="meldung"]'):
            el = soup.select_one(sel)
            if isinstance(el, Tag):
                txt = tag_text(el)
                if txt and txt not in banner_chunks:
                    banner_chunks.append(txt)
    hint = str(ajax_win_hint or "").strip()
    if hint and all(hint not in c for c in banner_chunks):
        banner_chunks.insert(0, hint)
    raw_banner = " | ".join(banner_chunks)[:600]

    before_rows = parse_transmitter_history_rows(before_raw) if before_raw else []
    after_rows = parse_transmitter_history_rows(after_raw) if after_raw else []
    before_counts = Counter((ts_s, dk, rew, is_free) for ts_s, _ts, dk, rew, is_free in before_rows)
    prizes: list[str] = []
    # `after_rows` is newest-first in the HTML table; walk reversed to preserve chronological win order.
    for ts_s, _ts, dk, rew, is_free in reversed(after_rows):
        sig = (ts_s, dk, rew, is_free)
        if before_counts[sig] > 0:
            before_counts[sig] -= 1
            continue
        if rew:
            prizes.append(rew)
    if not prizes and banner_chunks:
        prizes.append(banner_chunks[0])
    return prizes, raw_banner


__all__ = [
    "TM_BUTTON_ID_BY_PLAY_COUNT",
    "extract_transmitter_multi_prizes",
    "inspect_transmitter_button_controls",
]
