"""Card-level helpers for ``parse_research_page``."""

from __future__ import annotations

from collections.abc import Mapping
import re

from bs4 import Tag

from backend.core.coercion import coerce_bounded_int
from backend.core.model import ResearchOffer, Resources
from backend.parsing._common import attr_opt_str, attr_str, tag_text
from backend.parsing.models import RunningResearchRow

_TOTAL_RESEARCH_TIME_RE = re.compile(
    r"(?:total\s+research\s+time|gesamtforschungszeit)\s*:\s*(?:(\d+)\s*[dt]\s+)?(\d{1,3}):(\d{2}):(\d{2})",
    re.IGNORECASE | re.ASCII,
)


def _parse_research_total_duration_seconds(card_text: str) -> float | None:
    m_dur = _TOTAL_RESEARCH_TIME_RE.search(card_text)
    if not m_dur:
        return None
    days = coerce_bounded_int(m_dur.group(1) or 0, 0)
    hours = coerce_bounded_int(m_dur.group(2), 0)
    mins = coerce_bounded_int(m_dur.group(3), 0)
    secs = coerce_bounded_int(m_dur.group(4), 0)
    total = float(days * 86400 + hours * 3600 + mins * 60 + secs)
    return total if total > 0.0 else None


def _extract_research_card_duration(card: Tag | None, anchor: Tag, rid_num: int) -> float | None:
    detail_re = re.compile(r"action=internalDetail&type=research&id=(\d+)", re.ASCII)
    cur: Tag | None = card or anchor
    for _ in range(8):
        if not isinstance(cur, Tag):
            break
        other_ids = {
            m.group(1).lstrip("0") or "0"
            for link in cur.find_all("a", href=True)
            if isinstance(link, Tag)
            for m in (detail_re.search(attr_str(link, "href")),)
            if m
        }
        if len(other_ids) > 1:
            break
        if other_ids == {str(rid_num)}:
            dur = _parse_research_total_duration_seconds(tag_text(cur))
            if dur is not None:
                return dur
        cur = cur.parent if isinstance(cur.parent, Tag) else None
    return None


def _matches_running_research(
    running_row: RunningResearchRow | None,
    rid_num: int,
    name: str,
    res_link: Tag | None,
) -> bool:
    if running_row is None or res_link is not None:
        return False
    if running_row.research_id is not None:
        return int(running_row.research_id) == int(rid_num)
    return bool(running_row.name) and running_row.name.strip().lower() == name.strip().lower()


def build_research_offer_from_card(
    card: Tag | None,
    anchor: Tag,
    rid_num: int,
    name: str,
    levels: Mapping[str, int],
    running_row: RunningResearchRow | None,
    *,
    cost: Resources,
) -> ResearchOffer:
    """Build a ``ResearchOffer`` for one research card, clearing next-level costs when running."""
    card_text = tag_text(card) if card is not None else name
    dur_seconds = _extract_research_card_duration(card, anchor, rid_num)
    rkey = f"r{rid_num}"
    cur_lvl = max(0, coerce_bounded_int(levels.get(rkey, 0), 0))
    target_lvl = cur_lvl + 1
    raw_link = card.select_one(f'a[href*="internalBuildItem"][href*="researchID={rid_num}"]') if card else None
    res_link = raw_link if isinstance(raw_link, Tag) else None
    card_lower = card_text.lower()
    matches_running = _matches_running_research(running_row, rid_num, name, res_link)
    is_active = res_link is None and (
        matches_running or any(tok in card_lower for tok in ("cancel", "abort", "in research"))
    )
    if matches_running and running_row is not None and running_row.level is not None and running_row.level > cur_lvl:
        target_lvl = running_row.level
        cur_lvl = max(cur_lvl, target_lvl - 1)
    if res_link is not None:
        link_text = tag_text(res_link)
        m_lvl = re.search(r"(\d+)", link_text, re.ASCII)
        if m_lvl:
            parsed_tgt = coerce_bounded_int(m_lvl.group(1), -1)
            if parsed_tgt >= 0:
                target_lvl = parsed_tgt
                cur_lvl = max(cur_lvl, target_lvl - 1)
        return ResearchOffer(
            research_id=rid_num,
            research_key=rkey,
            name=name,
            current_level=cur_lvl,
            target_level=target_lvl,
            cost=cost,
            can_research=True,
            status_text=link_text,
            research_href=attr_opt_str(res_link, "href"),
            active=is_active,
            duration_seconds=dur_seconds,
        )
    status = "In research" if is_active else ("Not enough resources" if "not enough" in card_lower else "Unavailable")
    # Live running research cards display the NEXT (target_level + 1) level's "Required:" cost and duration.
    return ResearchOffer(
        research_id=rid_num,
        research_key=rkey,
        name=name,
        current_level=cur_lvl,
        target_level=target_lvl,
        cost=Resources() if is_active else cost,
        can_research=False,
        status_text=status,
        research_href=None,
        active=is_active,
        duration_seconds=None if is_active else dur_seconds,
    )
