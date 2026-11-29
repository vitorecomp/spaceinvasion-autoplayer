"""Pure HTML/JS parsers for ``internalEconomy`` Bonus Inventory (`#setting-multi` & `SI_TPL.ecoOverview`)."""

from __future__ import annotations

from dataclasses import dataclass
import re

from bs4 import BeautifulSoup, Tag

from backend.core.coercion import cap_json_int
from backend.core.redaction import redact_text
from backend.parsing._common import attr_str, collapse_ws, tag_text
from backend.parsing._inventory_rows import (
    EMPTY_PHRASES,
    InventoryItemRow,
    find_candidate_row_tags,
    parse_item_row,
)
from backend.parsing._inventory_timers import EcoOverviewTimers, parse_eco_overview_timers

_CAPACITY_RE = re.compile(r"(?:Capacity|Kapazit[aä]t)\s*[:\s]*(\d+)\s*/\s*(\d+)", re.IGNORECASE)
_LOADING_PHRASES: tuple[str, ...] = (
    "loading ...",
    "loading...",
    "loading inventory",
    "lade inventar",
    "wird geladen",
)
_MAX_HEIGHT_ZERO_RE = re.compile(r"max-height\s*:\s*0(?:px|em|rem|%)?\b", re.IGNORECASE | re.ASCII)
_DISPLAY_NONE_RE = re.compile(r"display\s*:\s*none\b", re.IGNORECASE | re.ASCII)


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
    for subsection, row_tag in find_candidate_row_tags(body_tag):
        parsed = parse_item_row(kind, row_tag, subsection=subsection)
        if parsed is not None:
            rows.append(parsed)
    body_txt = collapse_ws(tag_text(body_tag))
    empty_text = body_txt if (not rows and any(p in body_txt.lower() for p in EMPTY_PHRASES)) else ""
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
    raw_cls = tab_btn.get("class") if isinstance(tab_btn, Tag) else None
    tab_cls = raw_cls if isinstance(raw_cls, str) else " ".join(str(c) for c in (raw_cls or ()))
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
    raw_p_cls = panel.get("class")
    panel_cls = raw_p_cls if isinstance(raw_p_cls, str) else " ".join(str(c) for c in (raw_p_cls or ()))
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
