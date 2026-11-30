"""Pure HTML planning, body extraction, and Python-side merging for inbox message reading."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
import re

from bs4 import BeautifulSoup, Tag

from backend.parsing._common import attr_str, tag_text
from backend.parsing._inbox_classify import detect_inbox_flags
from backend.parsing._inbox_classify import should_expand_read_row as _should_expand_read_row
from backend.parsing._msg_dom import INNER_MESSAGE_BODY_RE, extract_element_msg_id, is_msg_toolbar_node

SPIO_CALL_RE = re.compile(r"showSpionageReport\s*\(\s*['\"]?(\d{1,20})['\"]?", re.IGNORECASE | re.ASCII)
BATTLE_CALL_RE = re.compile(r"showBattleReport\s*\(\s*['\"]?(\d{1,20})['\"]?", re.IGNORECASE | re.ASCII)
READ_PARAM_RE = re.compile(r"[?&]read=(\d{1,20})\b", re.IGNORECASE | re.ASCII)
_REPORT_JUNK_SELECTOR = (
    "style, #planet-coords, #planet-list, form#ress, #ress, "
    "#roheisen, #metall, #kryptonit, #spice, #tutorial, .tutorial, #speedup, .speedup, "
    'select[name="planet"], .messagebox, div[id^="msg-"], form[name="messages"]'
)


@dataclass(frozen=True)
class MessageExpandTask:
    """One visible message row trigger to operate via ordinary Selenium WebDriver actions."""

    server_msg_id: str
    kind: str  # "spio_popup" | "battle_hover" | "battle_popup" | "read_link"
    target_id: str
    selector: str
    fallback_selector: str = ""


def _expand_task_priority(task: MessageExpandTask, tr: Tag, *, folder_type: str) -> int:
    if task.kind in ("battle_hover", "battle_popup"):
        return 0
    if task.kind == "read_link":
        row_txt = tag_text(tr)
        _is_spy, _is_cs, is_battle, _is_rec, _is_stat, _is_ret = detect_inbox_flags(
            low=row_txt.lower(),
            subj_low=row_txt.lower(),
            body_for_parse=row_txt,
            subject=row_txt,
            f_low=(folder_type or "").strip().lower(),
            norm_coords="",
            exclude_coords=frozenset(),
            has_battle_attr=False,
        )
        return 1 if is_battle else 3
    if task.kind == "spio_popup":
        return 2
    return 4


def _extract_row_task(tr: Tag, *, folder_type: str, known_ids: Collection[str]) -> MessageExpandTask | None:
    if tr.find("tr") is not None or is_msg_toolbar_node(tr):
        return None
    if tr.select_one('[data-si-expanded="1"], .si-expanded-body, #json-element') is not None:
        return None
    mid = extract_element_msg_id(tr)
    if mid and mid in known_ids:
        return None

    spio_el = tr.select_one('[onclick*="showSpionageReport"]')
    if isinstance(spio_el, Tag):
        m_sp = SPIO_CALL_RE.search(attr_str(spio_el, "onclick"))
        if m_sp:
            rid = m_sp.group(1)
            if rid in known_ids:
                return None
            return MessageExpandTask(
                server_msg_id=mid or rid,
                kind="spio_popup",
                target_id=rid,
                selector=f'[onclick*="showSpionageReport({rid})"]',
                fallback_selector=f'[onclick*="showSpionageReport"][onclick*="{rid}"]',
            )

    bsum_el = tr.select_one("[data-bsum]")
    battle_el = tr.select_one('[onclick*="showBattleReport"]')
    battle_id = ""
    if isinstance(battle_el, Tag):
        m_bt = BATTLE_CALL_RE.search(attr_str(battle_el, "onclick"))
        if m_bt:
            battle_id = m_bt.group(1)
    if isinstance(bsum_el, Tag):
        bsum_val = attr_str(bsum_el, "data-bsum").strip()
        if bsum_val.isascii() and bsum_val.isdigit():
            if bsum_val in known_ids or (battle_id and battle_id in known_ids):
                return None
            fb_id = battle_id or bsum_val
            return MessageExpandTask(
                server_msg_id=mid or bsum_val,
                kind="battle_hover",
                target_id=bsum_val,
                selector=f'[data-bsum="{bsum_val}"]',
                fallback_selector=(f'[onclick*="showBattleReport"][onclick*="{fb_id}"]' if battle_el else ""),
            )
    if battle_id:
        if battle_id in known_ids:
            return None
        return MessageExpandTask(
            server_msg_id=mid or battle_id,
            kind="battle_popup",
            target_id=battle_id,
            selector=f'[onclick*="showBattleReport({battle_id})"]',
            fallback_selector=f'[onclick*="showBattleReport"][onclick*="{battle_id}"]',
        )

    read_el = tr.select_one('a[href*="action=internalMessages"][href*="read="]')
    if isinstance(read_el, Tag):
        m_rd = READ_PARAM_RE.search(attr_str(read_el, "href"))
        if m_rd:
            rd_id = m_rd.group(1)
            if rd_id in known_ids or not _should_expand_read_row(tag_text(tr), folder_type):
                return None
            return MessageExpandTask(
                server_msg_id=mid or rd_id,
                kind="read_link",
                target_id=rd_id,
                selector=f'a[href*="action=internalMessages"][href*="read={rd_id}"]',
                fallback_selector=f'a[href*="read={rd_id}"]',
            )
    return None


def plan_message_expansions(
    list_html: str,
    *,
    folder_type: str = "",
    known_server_msg_ids: Collection[str] = (),
    max_reads: int = 12,
) -> list[MessageExpandTask]:
    """Identify unpersisted visible message rows to read, prioritizing battle reports first."""
    soup = BeautifulSoup(list_html or "", "html.parser")
    scope = soup.select_one('form[name="messages"]') or soup
    known_set = {str(x).strip() for x in known_server_msg_ids if str(x).strip()}
    prioritized: list[tuple[int, int, MessageExpandTask]] = []
    seen: set[tuple[str, str]] = set()
    for seq_idx, tr in enumerate(scope.find_all("tr")):
        if not isinstance(tr, Tag):
            continue
        task = _extract_row_task(tr, folder_type=folder_type, known_ids=known_set)
        if task is None:
            continue
        key = (task.kind, task.target_id or task.server_msg_id)
        if key in seen:
            continue
        seen.add(key)
        prioritized.append((_expand_task_priority(task, tr, folder_type=folder_type), seq_idx, task))
    prioritized.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in prioritized[: max(1, max_reads)]]


def extract_opened_read_body(page_html: str) -> str:
    """Extract the opened single-message body shown on `internalMessages&read=<id>`."""
    soup = BeautifulSoup(page_html or "", "html.parser")
    nachricht = soup.select_one(".nachricht")
    if isinstance(nachricht, Tag):
        ntxt = tag_text(nachricht).strip()
        if len(ntxt) > 4:
            return ntxt
    form = soup.select_one('form[name="messages"]')
    if isinstance(form, Tag):
        for bad_top in form.select(".msg-top, .msg-top-cell"):
            if isinstance(bad_top, Tag):
                bad_top.decompose()
        for ctrl in form.select('input[type="checkbox"], select[name="todo"], select[name="todo_top"]'):
            if isinstance(ctrl, Tag):
                row_tr = ctrl.find_parent("tr")
                if isinstance(row_tr, Tag) and row_tr.select_one(".nachricht") is None:
                    row_tr.decompose()
    for bad in soup.select("script, style, header, nav, select, #planet-coords, #planet-list, .messagebox"):
        if isinstance(bad, Tag):
            bad.decompose()
    text = tag_text(soup)
    m_inner = INNER_MESSAGE_BODY_RE.search(text)
    if m_inner and len(m_inner.group(1).strip()) >= 8:
        return m_inner.group(0).strip()
    return text.strip()


def _collect_row_match_ids(tr: Tag) -> tuple[str, ...]:
    found: list[str] = []
    mid = extract_element_msg_id(tr)
    if mid:
        found.append(mid)
    for attr_sel, rx in (
        ('[onclick*="showSpionageReport"]', SPIO_CALL_RE),
        ('[onclick*="showBattleReport"]', BATTLE_CALL_RE),
    ):
        el = tr.select_one(attr_sel)
        if isinstance(el, Tag):
            m = rx.search(attr_str(el, "onclick"))
            if m and m.group(1) not in found:
                found.append(m.group(1))
    bsum = tr.select_one("[data-bsum]")
    if isinstance(bsum, Tag):
        bval = attr_str(bsum, "data-bsum").strip()
        if bval and bval not in found:
            found.append(bval)
    rd = tr.select_one('a[href*="read="]')
    if isinstance(rd, Tag):
        m_rd = READ_PARAM_RE.search(attr_str(rd, "href"))
        if m_rd and m_rd.group(1) not in found:
            found.append(m_rd.group(1))
    return tuple(found)


def merge_captured_bodies_into_list_html(list_html: str, captured_by_id: Mapping[str, str]) -> str:
    """Attach captured report HTML/text onto matching list rows in Python memory (never mutates Chrome DOM)."""
    if not captured_by_id:
        return list_html
    soup = BeautifulSoup(list_html or "", "html.parser")
    scope = soup.select_one('form[name="messages"]') or soup
    for tr in scope.find_all("tr"):
        if not isinstance(tr, Tag) or tr.find("tr") is not None:
            continue
        row_ids = _collect_row_match_ids(tr)
        matched_payload = next((captured_by_id[rid] for rid in row_ids if rid in captured_by_id), "")
        if not matched_payload:
            continue
        cells = tr.find_all("td", recursive=False)
        host: Tag = cells[-1] if cells else tr
        holder = soup.new_tag("div", attrs={"class": "si-expanded-body", "data-si-expanded": "1"})
        if "<" in matched_payload and ">" in matched_payload:
            frag = BeautifulSoup(matched_payload, "html.parser")
            is_bsum_overlay = frag.select_one("#battle-overlay, .bsum") is not None
            for sc in frag.find_all("script"):
                if isinstance(sc, Tag):
                    sc_txt = sc.string or sc.get_text() or ""
                    if attr_str(sc, "id") != "json-element" and "spy-report" not in sc_txt:
                        sc.decompose()
            for bad in frag.select(_REPORT_JUNK_SELECTOR):
                if isinstance(bad, Tag):
                    bad.decompose()
            if is_bsum_overlay:
                body_root = frag.body if isinstance(frag.body, Tag) else frag
                for child in list(body_root.contents):
                    holder.append(child)
            else:
                holder.string = tag_text(frag)[:8000]
        else:
            holder.string = matched_payload[:8000]
        host.append(holder)
    return str(soup)
