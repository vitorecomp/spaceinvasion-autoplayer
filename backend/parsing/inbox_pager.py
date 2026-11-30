"""Pure HTML parser for SpaceInvasion `internalMessages` pagination and page-size controls."""

from __future__ import annotations

from dataclasses import dataclass
import re

from bs4 import BeautifulSoup, Tag

from backend.core.redaction import redact_sensitive
from backend.parsing._common import attr_str, tag_text
from backend.parsing._inbox_classify import extract_message_folder_links

_START_PARAM_RE = re.compile(r"[?&]start=(\d{1,9})\b", re.IGNORECASE | re.ASCII)
_STANDARD_PAGE_SIZES: frozenset[int] = frozenset({10, 25, 50, 75, 100})
_SKIP_SELECT_NAMES: frozenset[str] = frozenset({"todo", "todo_top", "filter_battle_own", "planet"})
_NEXT_ARROW_TOKENS: frozenset[str] = frozenset({">", ">>", "›", "»", "next", "weiter", "nächste"})
_PAGER_SELECTORS: str = ".msg-top__pager, .msg-bot__pager, .msg-bottom__pager, .msg-pager, .pager, .pagination"


@dataclass(frozen=True)
class InboxPagerInfo:
    """Pagination offsets, page-size options, and sanitized pager HTML for an inbox folder page."""

    folder_type: str
    current_start: int
    selected_page_size: int
    page_size_options: tuple[int, ...]
    pager_offsets: tuple[int, ...]
    next_start: int | None
    next_href: str
    pager_html: str
    visible_rows: int
    total_count: int | None
    unread_count: int | None


def _extract_start_from_text(raw: str) -> int | None:
    if not raw:
        return None
    match = _START_PARAM_RE.search(raw)
    if not match:
        return None
    val = int(match.group(1))
    return val if val >= 0 else None


def _extract_page_size_select(soup: BeautifulSoup) -> tuple[int, tuple[int, ...], str]:
    for sel in soup.find_all("select"):
        if not isinstance(sel, Tag):
            continue
        sel_name = attr_str(sel, "name").strip().lower()
        if sel_name in _SKIP_SELECT_NAMES:
            continue
        opts: list[int] = []
        selected_val = 0
        for opt in sel.find_all("option"):
            if not isinstance(opt, Tag):
                continue
            raw_v = attr_str(opt, "value").strip() or tag_text(opt).strip()
            if not raw_v.isdigit():
                continue
            num = int(raw_v)
            if 5 <= num <= 500:
                if num not in opts:
                    opts.append(num)
                if opt.has_attr("selected"):
                    selected_val = num
        if len(opts) >= 2 and (_STANDARD_PAGE_SIZES & set(opts)):
            return selected_val, tuple(opts), redact_sensitive(str(sel))[:1200]
    return 0, (), ""


def _collect_pager_links(
    soup: BeautifulSoup,
    *,
    folder_type: str,
) -> tuple[dict[int, str], int | None, str]:
    offset_hrefs: dict[int, str] = {}
    arrow_next_start: int | None = None
    arrow_next_href = ""
    low_folder = folder_type.strip().lower()

    pagers = [el for el in soup.select(_PAGER_SELECTORS) if isinstance(el, Tag)]
    anchors: list[Tag] = []
    seen_anchor_ids: set[int] = set()
    for p_el in pagers:
        for anc in p_el.find_all("a"):
            if isinstance(anc, Tag) and id(anc) not in seen_anchor_ids:
                seen_anchor_ids.add(id(anc))
                anchors.append(anc)
    for anc in soup.find_all("a"):
        if not isinstance(anc, Tag) or id(anc) in seen_anchor_ids:
            continue
        href = attr_str(anc, "href")
        onclick = attr_str(anc, "onclick")
        combined = f"{href} {onclick}".lower()
        if "start=" in combined and "internalmessages" in combined:
            if not low_folder or f"type={low_folder}" in combined or "type=" not in combined:
                seen_anchor_ids.add(id(anc))
                anchors.append(anc)

    for anc in anchors:
        href = attr_str(anc, "href")
        onclick = attr_str(anc, "onclick")
        off = _extract_start_from_text(href)
        if off is None:
            off = _extract_start_from_text(onclick)
        if off is None:
            continue
        clean_href = redact_sensitive(href) if href else ""
        offset_hrefs.setdefault(off, clean_href)
        txt = tag_text(anc).strip().lower()
        if arrow_next_start is None and txt in _NEXT_ARROW_TOKENS:
            arrow_next_start = off
            arrow_next_href = clean_href
    return offset_hrefs, arrow_next_start, arrow_next_href


def _resolve_folder_header_counts(html: str, *, folder_type: str) -> tuple[int | None, int | None]:
    low_f = (folder_type or "").strip().lower() or "inbox"
    for ft, _href, unread, total in extract_message_folder_links(html):
        if ft == low_f:
            return int(unread), int(total)
    return None, None


def _count_visible_rows(soup: BeautifulSoup) -> int:
    form = soup.select_one('form[name="messages"]')
    scope: Tag = form if isinstance(form, Tag) else soup
    row_cbs = [cb for cb in scope.select('input[type="checkbox"][name^="check_"]') if isinstance(cb, Tag)]
    if row_cbs:
        return len(row_cbs)
    return len(
        [
            el
            for el in scope.select("div.message, div.msg, tr.message, tr.msg, tr[id^='msg'], div[id^='msg']")
            if isinstance(el, Tag)
        ]
    )


def _extract_current_start(soup: BeautifulSoup, *, page_size: int, default_start: int) -> int:
    form = soup.select_one('form[name="messages"]')
    if isinstance(form, Tag):
        act_start = _extract_start_from_text(attr_str(form, "action"))
        if act_start is not None:
            return act_start
    if page_size > 0:
        for active in soup.select(".msg-top__pager .active, .msg-top__pager strong, .msg-top__pager b, .pager .active"):
            txt = tag_text(active).strip()
            if txt.isdigit() and int(txt) >= 1:
                return (int(txt) - 1) * page_size
    return max(0, int(default_start))


def parse_inbox_pager_info(
    html: str,
    *,
    folder_type: str = "",
    default_start: int = 0,
) -> InboxPagerInfo:
    """Parse `.msg-top__pager`, bottom pagers, `start=` offsets, and page-size `<select>` options."""
    raw = str(html or "")
    soup = BeautifulSoup(raw, "html.parser")
    sel_size, size_opts, size_select_html = _extract_page_size_select(soup)
    current_start = _extract_current_start(soup, page_size=sel_size, default_start=default_start)
    offset_hrefs, arrow_next_start, arrow_next_href = _collect_pager_links(soup, folder_type=folder_type)
    offsets = tuple(sorted(offset_hrefs))
    visible_rows = _count_visible_rows(soup)
    unread_cnt, total_cnt = _resolve_folder_header_counts(raw, folder_type=folder_type)

    next_start: int | None = None
    next_href = ""
    higher = [off for off in offsets if off > current_start]
    if higher:
        next_start = higher[0]
        next_href = offset_hrefs.get(next_start, "")
    elif arrow_next_start is not None and arrow_next_start > current_start:
        next_start = arrow_next_start
        next_href = arrow_next_href
    elif total_cnt is not None and visible_rows > 0:
        eff_step = sel_size if sel_size > 0 else visible_rows
        if (current_start + visible_rows) < total_cnt and eff_step > 0:
            next_start = current_start + eff_step

    snippets: list[str] = []
    for p_el in soup.select(_PAGER_SELECTORS):
        if isinstance(p_el, Tag):
            snippets.append(redact_sensitive(str(p_el))[:1200])
    if size_select_html:
        snippets.append(size_select_html)
    pager_html = "\n".join(snippets)[:3500]

    return InboxPagerInfo(
        folder_type=(folder_type or "").strip().lower(),
        current_start=current_start,
        selected_page_size=sel_size,
        page_size_options=size_opts,
        pager_offsets=offsets,
        next_start=next_start,
        next_href=next_href,
        pager_html=pager_html,
        visible_rows=visible_rows,
        total_count=total_cnt,
        unread_count=unread_cnt,
    )


def inbox_pager_to_dict(info: InboxPagerInfo) -> dict[str, object]:
    """Serialize `InboxPagerInfo` into a JSON-friendly dictionary."""
    return {
        "folder_type": info.folder_type,
        "current_start": info.current_start,
        "selected_page_size": info.selected_page_size,
        "page_size_options": list(info.page_size_options),
        "pager_offsets": list(info.pager_offsets),
        "next_start": info.next_start,
        "next_href": info.next_href,
        "pager_html": info.pager_html,
        "visible_rows": info.visible_rows,
        "total_count": info.total_count,
        "unread_count": info.unread_count,
    }


__all__ = ["InboxPagerInfo", "inbox_pager_to_dict", "parse_inbox_pager_info"]
