"""Row-level DOM/attribute parsers for ``#setting-multi`` Bonus Inventory tables."""

from __future__ import annotations

from dataclasses import dataclass
import re

from bs4 import Tag

from backend.core.coercion import cap_json_int
from backend.core.redaction import redact_text
from backend.parsing._common import attr_str, collapse_ws, tag_text
from backend.parsing._missions_redact import redact_mission_panel_content

_EMPTY_PHRASES: tuple[str, ...] = (
    "no multi productions available",
    "no alien bonus items in inventory",
    "keine mehrfachproduktionen vorhanden",
    "keine alien-bonus",
)
EMPTY_PHRASES: tuple[str, ...] = _EMPTY_PHRASES
_SUBSECTION_PHRASES: tuple[str, ...] = (
    "normal multi production",
    "event multi production",
    "alien spice gain",
    "alien spice cap",
    "normale mehrfachproduktion",
    "event-mehrfachproduktion",
)
_HEADER_CELL_TOKENS: frozenset[str] = frozenset(
    {
        "amount",
        "factor",
        "duration",
        "bonus",
        "anzahl",
        "faktor",
        "dauer",
        "action",
        "aktion",
        "status",
    }
)
_QTY_BEFORE_FACTOR_RE = re.compile(r"\b(\d+)\s*[x×]\s+(?=\d+(?:[.,]\d+)?\s*[x×]\b)", re.IGNORECASE)
_QTY_LABEL_RE = re.compile(r"\b(?:qty|quantity|amount|count|anzahl|menge)\s*[:=]?\s*(\d+)\b", re.IGNORECASE)
_QTY_PLUS_RE = re.compile(r"\b(\d+)\s*[x×]\s*(?=[+-]?\d+\s*%)", re.IGNORECASE)
_PREFIX_FACTOR_RE = re.compile(r"(?<![a-z0-9])[x×]\s*(\d+(?:[.,]\d+)?)\b", re.IGNORECASE)
_SUFFIX_FACTOR_RE = re.compile(r"\b(\d+(?:[.,]\d+)?)\s*[x×](?!\s*[+-])(?=\s*(?:multi|\b))", re.IGNORECASE)
_PERCENT_RE = re.compile(r"([+-]?\d+)\s*%", re.ASCII)
_HOURS_RE = re.compile(r"\b(\d+(?:[.,]\d+)?)\s*(?:h|hr|hrs|hour|hours|std|stunde|stunden)\b", re.IGNORECASE)
_DAYS_RE = re.compile(r"\b(\d+(?:[.,]\d+)?)\s*(?:d|day|days|tag|tage)\b", re.IGNORECASE)
_ACTION_PARAM_RE = re.compile(r"\b((?:enableProd|enableAlienBonus|useMulti|useAlien)=\d+)\b", re.IGNORECASE | re.ASCII)
_TIMER_SPAN_RE = re.compile(
    r"(?:\b\d+\s*d(?:ays?)?\s+\d{1,2}\s*:\s*\d{2}(?:\s*:\s*\d{2})?\b|\b\d{1,3}\s*:\s*\d{2}\s*:\s*\d{2}\b"
    r"|\b\d+(?:[.,]\d+)?\s*(?:hours?|hrs?|days?|tage|std)\b"
    r"|(?:expires?|expiry|remaining|converted|left|active\s+for|runs?\s+out)[^;\n|)]{0,60})",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class InventoryItemRow:
    """Single parsed item row inside ``#setting-multi`` Bonus Inventory without clicking any control."""

    kind: str
    title: str
    factor: float | None
    percent: int | None
    hours: float | None
    quantity: int | None
    timer_text: str
    control_text: str
    control_target: str
    at_max: bool
    raw_cells: tuple[str, ...]
    subsection: str = ""
    action_param: str = ""


def _scrub_inline_secrets(text: str) -> str:
    return re.sub(
        r"(\b(?:sid|key|token|auth)\s*[:=]\s*['\"]?)([A-Za-z0-9._+/=-]+)",
        lambda m: f"{m.group(1)}REDACTED" if m.group(2).upper() != "REDACTED" else m.group(0),
        text,
        flags=re.IGNORECASE | re.ASCII,
    )


def _extract_control_info(row: Tag) -> tuple[str, str, str, bool]:
    controls: list[Tag] = []
    for cand in row.select('a, button, input[type="submit"], input[type="button"], [onclick]'):
        if isinstance(cand, Tag):
            controls.append(cand)
    if controls:
        ctrl = controls[0]
        raw_lbl = collapse_ws(attr_str(ctrl, "value") or tag_text(ctrl))
        href = attr_str(ctrl, "href")
        onclick = attr_str(ctrl, "onclick")
        target = href or onclick
        if not target:
            form = ctrl.find_parent("form")
            if isinstance(form, Tag):
                target = attr_str(form, "action") or attr_str(form, "method") or "form"
        safe_lbl = redact_mission_panel_content(f"<span>{raw_lbl}</span>").text
        safe_tgt = redact_mission_panel_content(f'<a href="{target}">x</a>').html
        m_href = re.search(r'href="([^"]*)"', safe_tgt)
        clean_tgt = _scrub_inline_secrets(m_href.group(1) if m_href else redact_text(target))
        m_param = _ACTION_PARAM_RE.search(target) or _ACTION_PARAM_RE.search(clean_tgt)
        action_param = m_param.group(1) if m_param else ""
        disabled = ctrl.has_attr("disabled")
        is_max = safe_lbl.lower() == "max" or (disabled and "max" in safe_lbl.lower())
        return safe_lbl, clean_tgt, action_param, is_max
    low = tag_text(row).lower()
    if re.search(r"(?:^|\s)max(?:$|\s)", low):
        return "max", "", "", True
    return "", "", "", False


def _extract_numeric_attributes(
    kind: str, text: str, raw_cells: tuple[str, ...], ctrl_text: str
) -> tuple[float | None, int | None, float | None, int | None]:
    clean_body = text
    if ctrl_text and clean_body.endswith(ctrl_text):
        clean_body = clean_body[: -len(ctrl_text)].strip()

    qty: int | None = None
    m_q_lbl = _QTY_LABEL_RE.search(clean_body)
    m_q_pre = _QTY_BEFORE_FACTOR_RE.search(clean_body)
    m_q_plus = _QTY_PLUS_RE.search(clean_body)
    if m_q_lbl:
        qty = cap_json_int(int(m_q_lbl.group(1)))
    elif m_q_pre:
        qty = cap_json_int(int(m_q_pre.group(1)))
    elif kind == "alien_bonus" and m_q_plus:
        qty = cap_json_int(int(m_q_plus.group(1)))
    else:
        for cell in raw_cells:
            c_st = cell.strip()
            if c_st.isdigit() and 0 < int(c_st) <= 9999:
                qty = cap_json_int(int(c_st))
                break

    factor: float | None = None
    if kind == "multi_production":
        scan_src = _QTY_BEFORE_FACTOR_RE.sub("", clean_body, count=1) if m_q_pre else clean_body
        m_f = _PREFIX_FACTOR_RE.search(scan_src) or _SUFFIX_FACTOR_RE.search(scan_src)
        if m_f:
            try:
                factor = float(m_f.group(1).replace(",", "."))
            except ValueError:
                factor = None

    percent: int | None = None
    m_pct = _PERCENT_RE.search(clean_body)
    if m_pct and kind == "alien_bonus":
        percent = int(m_pct.group(1))

    hours: float | None = None
    m_h = _HOURS_RE.search(clean_body)
    m_d = _DAYS_RE.search(clean_body)
    if m_h:
        hours = float(m_h.group(1).replace(",", "."))
    elif m_d:
        hours = round(float(m_d.group(1).replace(",", ".")) * 24.0, 4)

    if qty is None and (factor is not None or percent is not None or clean_body):
        qty = 1
    return factor, percent, hours, qty


def _extract_timer_text(row_text: str, ctrl_text: str) -> str:
    src = row_text
    if ctrl_text and src.endswith(ctrl_text):
        src = src[: -len(ctrl_text)].strip()
    hits: list[str] = []
    for m in _TIMER_SPAN_RE.finditer(src):
        seg = collapse_ws(m.group(0))
        if seg and seg not in hits:
            hits.append(seg)
    return "; ".join(hits)


def _match_subsection_heading(text: str) -> str:
    clean = collapse_ws(text)
    low = clean.lower()
    for phrase in _SUBSECTION_PHRASES:
        if low == phrase or low.startswith(f"{phrase} "):
            return clean
    return ""


def _is_non_item_table_row(tr: Tag, cells: list[str], has_ctrl: bool) -> bool:
    if has_ctrl:
        return False
    non_empty = [c for c in cells if c]
    if not non_empty:
        return True
    low_joined = " ".join(c.lower() for c in non_empty)
    if any(phrase in low_joined for phrase in _EMPTY_PHRASES):
        return True
    if all(c.lower() in _HEADER_CELL_TOKENS for c in non_empty):
        return True
    return len(non_empty) == 1 and bool(_match_subsection_heading(non_empty[0]))


def _collect_table_item_rows(body_box: Tag) -> list[tuple[str, Tag]]:
    rows_out: list[tuple[str, Tag]] = []
    cur_sub = ""
    for tr in body_box.select("tr"):
        if not isinstance(tr, Tag):
            continue
        if tr.find("table") is not None:
            sub = _match_subsection_heading(tag_text(tr))
            if sub:
                cur_sub = sub
            continue
        td_tags = tr.find_all(["td", "th"], recursive=False)
        if not td_tags:
            continue
        cells = [collapse_ws(tag_text(c)) for c in td_tags]
        sub_only = _match_subsection_heading(" ".join(c for c in cells if c))
        has_ctrl = tr.select_one('a, button, input[type="submit"], input[type="button"], [onclick]') is not None
        if sub_only and not has_ctrl:
            cur_sub = sub_only
            continue
        if _is_non_item_table_row(tr, cells, has_ctrl):
            continue
        rows_out.append((cur_sub, tr))
    return rows_out


def find_candidate_row_tags(body_box: Tag) -> list[tuple[str, Tag]]:
    """Return ``(subsection, tag)`` pairs for actual item rows inside one Bonus Inventory stock box."""
    if body_box.select("tr"):
        return _collect_table_item_rows(body_box)
    ctrl_holders: list[Tag] = []
    seen_ids: set[int] = set()
    for ctrl in body_box.select('a, button, input[type="submit"], input[type="button"], [onclick]'):
        if not isinstance(ctrl, Tag):
            continue
        cur: Tag | None = ctrl
        chosen: Tag = ctrl
        while isinstance(cur, Tag) and cur is not body_box:
            if cur.name in ("div", "li", "form") and len(cur.select('a, button, input[type="submit"]')) <= 2:
                chosen = cur
                if cur.name in ("div", "li"):
                    break
            cur = cur.parent if isinstance(cur.parent, Tag) else None
        if id(chosen) not in seen_ids:
            seen_ids.add(id(chosen))
            ctrl_holders.append(chosen)
    if ctrl_holders:
        return [("", tag) for tag in ctrl_holders]
    leaf_divs: list[tuple[str, Tag]] = []
    for div in body_box.find_all(["div", "li"], recursive=True):
        if not isinstance(div, Tag) or div.find(["div", "table"]):
            continue
        txt = collapse_ws(tag_text(div))
        if txt and not any(p in txt.lower() for p in _EMPTY_PHRASES) and not _match_subsection_heading(txt):
            leaf_divs.append(("", div))
    return leaf_divs


def parse_item_row(kind: str, tag: Tag, *, subsection: str = "") -> InventoryItemRow | None:
    """Parse one leaf item row inside ``#setting-multi`` without modifying secrets."""
    safe_frag = redact_mission_panel_content(str(tag))
    full_txt = collapse_ws(safe_frag.text)
    if not full_txt:
        return None
    low = full_txt.lower()
    if any(phrase in low for phrase in _EMPTY_PHRASES):
        return None
    safe_soup = redact_soup_tag(safe_frag.html)
    if safe_soup is None:
        return None
    raw_cells_list = [collapse_ws(tag_text(td)) for td in safe_soup.find_all(["td", "div", "span"], recursive=False)]
    raw_cells = tuple(c for c in raw_cells_list if c) or (full_txt,)
    ctrl_text, ctrl_target, action_param, at_max = _extract_control_info(safe_soup)
    factor, percent, hours, qty = _extract_numeric_attributes(kind, full_txt, raw_cells, ctrl_text)
    timer_text = _extract_timer_text(full_txt, ctrl_text)
    base_title = full_txt
    if ctrl_text and base_title.endswith(ctrl_text) and len(base_title) > len(ctrl_text) + 2:
        base_title = base_title[: -len(ctrl_text)].strip(" |-:")
    clean_sub = collapse_ws(subsection)
    if clean_sub and clean_sub.lower() not in base_title.lower():
        title = f"{clean_sub}: {base_title}"
    else:
        title = base_title
    return InventoryItemRow(
        kind=kind,
        title=title,
        factor=factor,
        percent=percent,
        hours=hours,
        quantity=qty,
        timer_text=timer_text,
        control_text=ctrl_text,
        control_target=ctrl_target,
        at_max=at_max,
        raw_cells=raw_cells,
        subsection=clean_sub,
        action_param=action_param,
    )


def redact_soup_tag(html: str) -> Tag | None:
    """Parse sanitized HTML fragment and return its root ``Tag`` if valid."""
    from bs4 import BeautifulSoup

    tag = BeautifulSoup(html, "html.parser").find()
    return tag if isinstance(tag, Tag) else None


__all__ = [
    "EMPTY_PHRASES",
    "InventoryItemRow",
    "find_candidate_row_tags",
    "parse_item_row",
]
