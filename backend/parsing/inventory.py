"""Pure HTML/JS parsers for ``internalEconomy`` Bonus Inventory (`#setting-multi` & `SI_TPL.ecoOverview`)."""

from __future__ import annotations

from dataclasses import dataclass
import re

from bs4 import BeautifulSoup, Tag

from backend.core.coercion import cap_json_int
from backend.core.redaction import redact_text
from backend.parsing._common import attr_str, collapse_ws, tag_text
from backend.parsing._inventory_timers import EcoOverviewTimers, parse_eco_overview_timers
from backend.parsing._missions_redact import redact_mission_panel_content

_CAPACITY_RE = re.compile(r"(?:Capacity|Kapazit[aä]t)\s*[:\s]*(\d+)\s*/\s*(\d+)", re.IGNORECASE)
_LOADING_PHRASES: tuple[str, ...] = (
    "loading ...",
    "loading...",
    "loading inventory",
    "lade inventar",
    "wird geladen",
)
_EMPTY_PHRASES: tuple[str, ...] = (
    "no multi productions available",
    "no alien bonus items in inventory",
    "keine mehrfachproduktionen vorhanden",
    "keine alien-bonus",
)
_MAX_HEIGHT_ZERO_RE = re.compile(r"max-height\s*:\s*0(?:px|em|rem|%)?\b", re.IGNORECASE | re.ASCII)
_DISPLAY_NONE_RE = re.compile(r"display\s*:\s*none\b", re.IGNORECASE | re.ASCII)
_QTY_BEFORE_FACTOR_RE = re.compile(r"\b(\d+)\s*[x×]\s+(?=\d+(?:[.,]\d+)?\s*[x×]\b)", re.IGNORECASE)
_QTY_LABEL_RE = re.compile(r"\b(?:qty|quantity|amount|count|anzahl|menge)\s*[:=]?\s*(\d+)\b", re.IGNORECASE)
_QTY_PLUS_RE = re.compile(r"\b(\d+)\s*[x×]\s*(?=[+-]?\d+\s*%)", re.IGNORECASE)
_FACTOR_RE = re.compile(r"\b(\d+(?:[.,]\d+)?)\s*[x×](?!\s*[+-])(?=\s*(?:multi|\b))", re.IGNORECASE)
_PERCENT_RE = re.compile(r"([+-]?\d+)\s*%", re.ASCII)
_HOURS_RE = re.compile(r"\b(\d+(?:[.,]\d+)?)\s*(?:h|hr|hrs|hour|hours|std|stunde|stunden)\b", re.IGNORECASE)
_DAYS_RE = re.compile(r"\b(\d+(?:[.,]\d+)?)\s*(?:d|day|days|tag|tage)\b", re.IGNORECASE)
_TIMER_SPAN_RE = re.compile(
    r"(?:\b\d+\s*d(?:ays?)?\s+\d{1,2}\s*:\s*\d{2}(?:\s*:\s*\d{2})?\b|\b\d{1,3}\s*:\s*\d{2}\s*:\s*\d{2}\b"
    r"|\b\d+(?:[.,]\d+)?\s*(?:hours?|hrs?|days?|tage|std)\b"
    r"|(?:expires?|expiry|remaining|converted|left|active\s+for|runs?\s+out)[^;\n|)]{0,60})",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class InventoryItemRow:
    """Single parsed row inside ``#setting-multi`` Bonus Inventory without clicking any control."""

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


@dataclass(frozen=True)
class InventoryStockSection:
    """Parsed stock container (``multi production stock`` or ``alien bonus stock``)."""

    kind: str
    heading: str
    capacity_used: int | None
    capacity_max: int | None
    capacity_text: str
    empty_text: str
    rows: tuple[InventoryItemRow, ...]


@dataclass(frozen=True)
class BonusInventoryPanelState:
    """Full parsed state of the ``internalEconomy`` Bonus Inventory tab (``#setting-multi``)."""

    has_panel: bool
    is_collapsed: bool
    is_loading: bool
    tab_active: bool
    panel_html: str
    panel_text: str
    eco_overview: EcoOverviewTimers
    multi_production_stock: InventoryStockSection
    alien_bonus_stock: InventoryStockSection
    rows: tuple[InventoryItemRow, ...]


def _extract_control_info(row: Tag) -> tuple[str, str, bool]:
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
        clean_tgt = m_href.group(1) if m_href else redact_text(target)
        clean_tgt = re.sub(
            r"(\b(?:sid|key|token|auth)\s*[:=]\s*['\"]?)([A-Za-z0-9._+/=-]+)",
            lambda m: f"{m.group(1)}REDACTED" if m.group(2).upper() != "REDACTED" else m.group(0),
            clean_tgt,
            flags=re.IGNORECASE | re.ASCII,
        )
        disabled = ctrl.has_attr("disabled")
        is_max = safe_lbl.lower() == "max" or (disabled and "max" in safe_lbl.lower())
        return safe_lbl, clean_tgt, is_max
    low = tag_text(row).lower()
    if re.search(r"(?:^|\s)max(?:$|\s)", low):
        return "max", "", True
    return "", "", False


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
        m_f = _FACTOR_RE.search(scan_src)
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


def _find_candidate_row_tags(body_box: Tag) -> list[Tag]:
    trs = [tr for tr in body_box.select("tr") if isinstance(tr, Tag) and tr.find_all("td")]
    if trs:
        return trs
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
        return ctrl_holders
    leaf_divs: list[Tag] = []
    for div in body_box.find_all(["div", "li"], recursive=True):
        if not isinstance(div, Tag):
            continue
        if div.find(["div", "table"]):
            continue
        txt = collapse_ws(tag_text(div))
        if txt:
            leaf_divs.append(div)
    return leaf_divs


def _parse_item_row(kind: str, tag: Tag) -> InventoryItemRow | None:
    safe_frag = redact_mission_panel_content(str(tag))
    full_txt = collapse_ws(safe_frag.text)
    if not full_txt:
        return None
    low = full_txt.lower()
    if any(phrase in low for phrase in _EMPTY_PHRASES):
        return None
    safe_soup = BeautifulSoup(safe_frag.html, "html.parser")
    row_tag = safe_soup.find()
    if not isinstance(row_tag, Tag):
        return None
    raw_cells_list = [collapse_ws(tag_text(td)) for td in row_tag.find_all(["td", "div", "span"], recursive=False)]
    raw_cells = tuple(c for c in raw_cells_list if c)
    if not raw_cells:
        raw_cells = (full_txt,)
    ctrl_text, ctrl_target, at_max = _extract_control_info(row_tag)
    factor, percent, hours, qty = _extract_numeric_attributes(kind, full_txt, raw_cells, ctrl_text)
    timer_text = _extract_timer_text(full_txt, ctrl_text)
    title = full_txt
    if ctrl_text and title.endswith(ctrl_text) and len(title) > len(ctrl_text) + 2:
        title = title[: -len(ctrl_text)].strip(" |-:")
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
    )


def _parse_stock_section(box: Tag, *, kind: str, default_heading: str) -> InventoryStockSection:
    children = [ch for ch in box.find_all(recursive=False) if isinstance(ch, Tag)]
    head_tag = children[0] if children else None
    head_raw = collapse_ws(tag_text(head_tag)) if head_tag is not None else default_heading
    cap_used: int | None = None
    cap_max: int | None = None
    cap_text = ""
    m_cap = _CAPACITY_RE.search(head_raw) or _CAPACITY_RE.search(collapse_ws(tag_text(box)))
    if m_cap:
        cap_used = cap_json_int(int(m_cap.group(1)))
        cap_max = cap_json_int(int(m_cap.group(2)))
        cap_text = f"Capacity {cap_used}/{cap_max}"
    heading = collapse_ws(_CAPACITY_RE.sub("", head_raw)) or default_heading
    body_tag = children[1] if len(children) >= 2 else box
    rows: list[InventoryItemRow] = []
    for row_tag in _find_candidate_row_tags(body_tag):
        parsed = _parse_item_row(kind, row_tag)
        if parsed is not None:
            rows.append(parsed)
    body_txt = collapse_ws(tag_text(body_tag))
    empty_text = body_txt if (not rows and any(p in body_txt.lower() for p in _EMPTY_PHRASES)) else ""
    return InventoryStockSection(
        kind=kind,
        heading=heading,
        capacity_used=cap_used,
        capacity_max=cap_max,
        capacity_text=cap_text,
        empty_text=redact_text(empty_text) if empty_text else "",
        rows=tuple(rows),
    )


def _empty_section(kind: str, heading: str) -> InventoryStockSection:
    return InventoryStockSection(
        kind=kind, heading=heading, capacity_used=None, capacity_max=None, capacity_text="", empty_text="", rows=()
    )


def parse_bonus_inventory_panel(html: str) -> BonusInventoryPanelState:
    """Parse ``#setting-multi`` Bonus Inventory tab and ``SI_TPL.ecoOverview`` timers from ``internalEconomy`` HTML."""
    raw = str(html or "")
    eco_timers = parse_eco_overview_timers(raw)
    if not raw.strip():
        return BonusInventoryPanelState(
            has_panel=False,
            is_collapsed=True,
            is_loading=False,
            tab_active=False,
            panel_html="",
            panel_text="",
            eco_overview=eco_timers,
            multi_production_stock=_empty_section("multi_production", "multi production stock"),
            alien_bonus_stock=_empty_section("alien_bonus", "alien bonus stock"),
            rows=(),
        )
    soup = BeautifulSoup(raw, "html.parser")
    tab_btn = soup.select_one('button[data-targetid="setting-multi"]')
    tab_cls = " ".join(str(c) for c in (tab_btn.get("class") or [])) if isinstance(tab_btn, Tag) else ""
    tab_active = "is-active" in tab_cls.lower()

    panel = soup.select_one("#setting-multi")
    if not isinstance(panel, Tag):
        return BonusInventoryPanelState(
            has_panel=False,
            is_collapsed=True,
            is_loading=False,
            tab_active=tab_active,
            panel_html="",
            panel_text="",
            eco_overview=eco_timers,
            multi_production_stock=_empty_section("multi_production", "multi production stock"),
            alien_bonus_stock=_empty_section("alien_bonus", "alien bonus stock"),
            rows=(),
        )

    panel_style = attr_str(panel, "style")
    panel_cls = " ".join(str(c) for c in (panel.get("class") or []))
    is_collapsed = (
        bool(
            _MAX_HEIGHT_ZERO_RE.search(panel_style) or _DISPLAY_NONE_RE.search(panel_style) or panel.has_attr("hidden")
        )
        and "is-open" not in panel_cls.lower()
        and "active" not in panel_cls.lower()
        and not tab_active
    )
    panel_text_raw = collapse_ws(tag_text(panel))
    low_txt = panel_text_raw.lower()
    is_loading = any(p in low_txt for p in _LOADING_PHRASES)

    multi_sec = _empty_section("multi_production", "multi production stock")
    alien_sec = _empty_section("alien_bonus", "alien bonus stock")
    container = panel.find("center") or panel
    if isinstance(container, Tag):
        for child in container.find_all("div", recursive=False):
            if not isinstance(child, Tag):
                continue
            ct = collapse_ws(tag_text(child)).lower()
            if "multi production" in ct or "mehrfachproduktion" in ct:
                multi_sec = _parse_stock_section(
                    child, kind="multi_production", default_heading="multi production stock"
                )
            elif "alien bonus" in ct or "alien-bonus" in ct:
                alien_sec = _parse_stock_section(child, kind="alien_bonus", default_heading="alien bonus stock")

    combined_rows = (*multi_sec.rows, *alien_sec.rows)
    return BonusInventoryPanelState(
        has_panel=True,
        is_collapsed=is_collapsed,
        is_loading=is_loading,
        tab_active=tab_active,
        panel_html=str(panel),
        panel_text=redact_text(panel_text_raw),
        eco_overview=eco_timers,
        multi_production_stock=multi_sec,
        alien_bonus_stock=alien_sec,
        rows=combined_rows,
    )


__all__ = [
    "BonusInventoryPanelState",
    "EcoOverviewTimers",
    "InventoryItemRow",
    "InventoryStockSection",
    "parse_bonus_inventory_panel",
    "parse_eco_overview_timers",
]
