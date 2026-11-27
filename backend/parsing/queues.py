"""Parsers for construction queues (``internalBuildings``) and research queue timers (``internalResearch``)."""

from __future__ import annotations

from collections.abc import Sequence
import re
import time

from bs4 import BeautifulSoup, Tag

from backend.core.coercion import coerce_bounded_int, coerce_finite_float
from backend.core.coords import normalize_coord_triple
from backend.core.model import BUILDING_ID_BY_NAME, QueueJob, ResearchOffer
from backend.core.redaction import redact_text
from backend.parsing._common import (
    HMS_TIMER_RE,
    attr_str,
    clean_queue_item_name,
    format_hms_seconds,
    parse_hms_seconds,
    tag_text,
)
from backend.parsing.models import RunningResearchRow

ABORT_HREF_PREFIX: str = "javascript:handleAbortRequest("
_DATE_STAMP_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\b")
_LEVEL_ENTRY_RE = re.compile(r"([A-Za-z][A-Za-z ]+?)\s*\(\s*Level\s+(\d+)\s*\)", re.ASCII)
_RESEARCH_LEVEL_RE = re.compile(r"([A-Za-z][A-Za-z0-9 -]*?)\s*\(\s*Level\s+(\d+)\s*\)", re.IGNORECASE | re.ASCII)
_DETAIL_RESEARCH_ID_RE = re.compile(r"action=internalDetail&type=research&id=(\d+)", re.IGNORECASE | re.ASCII)
_NEWPLANET_ID_RE = re.compile(r"newplanet=(\d+)", re.IGNORECASE | re.ASCII)


def _parse_queue_row(
    row_text: str,
    *,
    slot_num: int,
    top_timer_txt: str,
    top_pct_txt: str,
    cumulative_rem: float | None,
    ref_now: float,
    bname: str,
    lvl: int,
    norm_origin: str,
) -> tuple[QueueJob, float | None]:
    rem_s: float | None = None
    rem_txt = ""
    fin_ts: float | None = None
    if slot_num == 1:
        cand_timer = top_timer_txt
        if not cand_timer:
            m_hms = HMS_TIMER_RE.search(_DATE_STAMP_RE.sub("", row_text))
            if m_hms:
                cand_timer = m_hms.group(0)
        parsed_s = parse_hms_seconds(cand_timer)
        if parsed_s is not None:
            rem_s = parsed_s
            cumulative_rem = parsed_s
            rem_txt = format_hms_seconds(parsed_s)
            fin_ts = round(ref_now + parsed_s, 3)
        detail_txt = f"In construction ({top_pct_txt})" if top_pct_txt else "In construction"
    else:
        dur_s = parse_hms_seconds(_DATE_STAMP_RE.sub("", row_text))
        if dur_s is not None:
            if cumulative_rem is not None:
                cumulative_rem += dur_s
                rem_s = cumulative_rem
                rem_txt = format_hms_seconds(rem_s)
                fin_ts = round(ref_now + rem_s, 3)
            else:
                rem_s = dur_s
                rem_txt = format_hms_seconds(dur_s)
        detail_txt = f"In-game slot #{slot_num}"
    job = QueueJob(
        category="building",
        name=bname,
        building_id=BUILDING_ID_BY_NAME.get(bname.lower()),
        target_level=lvl,
        remaining_text=rem_txt,
        remaining_seconds=rem_s,
        finish_ts=fin_ts,
        queue_slot=slot_num,
        detail=detail_txt,
        origin_coords=norm_origin,
    )
    return job, cumulative_rem


def parse_building_queue(
    html: str,
    *,
    now_ts: float | None = None,
    origin_coords: str = "",
) -> tuple[QueueJob, ...]:
    """Parse active and queued jobs from ``Construction queue``."""
    norm_origin = normalize_coord_triple(origin_coords, strict_bounds=False) if origin_coords else ""
    soup = BeautifulSoup(html, "html.parser")
    queue_table = next(
        (tbl for tbl in soup.find_all("table") if isinstance(tbl, Tag) and "Construction queue" in tag_text(tbl)),
        None,
    )
    if queue_table is None:
        return ()

    ref_now = coerce_finite_float(now_ts, time.time(), overflow_cap=None) if now_ts is not None else time.time()
    jobs: list[QueueJob] = []
    seen: set[tuple[str, int]] = set()
    cumulative_rem: float | None = None

    top_timer_el = queue_table.find(id="sicntbar-1-1")
    top_pct_el = queue_table.find(id="sicntbar-1-2")
    top_timer_txt = tag_text(top_timer_el) if isinstance(top_timer_el, Tag) else ""
    top_pct_txt = tag_text(top_pct_el) if isinstance(top_pct_el, Tag) else ""

    for tr in queue_table.find_all("tr"):
        if not isinstance(tr, Tag) or tr.find_parent("table") is not queue_table:
            continue
        row_text = tag_text(tr)
        if "Construction queue" in row_text:
            continue
        match = _LEVEL_ENTRY_RE.search(row_text)
        if not match:
            continue
        bname = clean_queue_item_name(match.group(1))
        if not bname:
            continue
        lvl = coerce_bounded_int(match.group(2), 0)
        key = (bname.lower(), lvl)
        if key in seen:
            continue
        seen.add(key)
        job, cumulative_rem = _parse_queue_row(
            row_text,
            slot_num=len(jobs) + 1,
            top_timer_txt=top_timer_txt,
            top_pct_txt=top_pct_txt,
            cumulative_rem=cumulative_rem,
            ref_now=ref_now,
            bname=bname,
            lvl=lvl,
            norm_origin=norm_origin,
        )
        jobs.append(job)

    if jobs:
        return tuple(jobs)
    for match in _LEVEL_ENTRY_RE.finditer(queue_table.get_text(" ", strip=True)):
        bname = clean_queue_item_name(match.group(1))
        if not bname:
            continue
        lvl = coerce_bounded_int(match.group(2), 0)
        key = (bname.lower(), lvl)
        if key in seen:
            continue
        seen.add(key)
        jobs.append(
            QueueJob(
                category="building",
                name=bname,
                building_id=BUILDING_ID_BY_NAME.get(bname.lower()),
                target_level=lvl,
                queue_slot=len(jobs) + 1,
                origin_coords=norm_origin,
            )
        )
    return tuple(jobs)


def parse_research_queue_timer(
    html: str,
    *,
    now_ts: float | None = None,
) -> tuple[str, float | None, float | None, str]:
    """Extract ``(remaining_text, remaining_seconds, finish_ts, detail)`` from ``internalResearch``."""
    if not html:
        return ("", None, None, "")
    soup = BeautifulSoup(html, "html.parser")
    t_el = soup.find(id="sicntbar-1-1")
    p_el = soup.find(id="sicntbar-1-2")
    t_txt = tag_text(t_el) if isinstance(t_el, Tag) else ""
    p_txt = tag_text(p_el) if isinstance(p_el, Tag) else ""
    rem_s = parse_hms_seconds(t_txt)
    detail = f"Researching ({p_txt})" if p_txt else "Researching"
    if rem_s is None:
        return ("", None, None, detail)
    ref_now = coerce_finite_float(now_ts, time.time(), overflow_cap=None) if now_ts is not None else time.time()
    return (format_hms_seconds(rem_s), rem_s, round(ref_now + rem_s, 3), detail)


def build_active_research_queue_jobs(
    html: str,
    active_offers: Sequence[ResearchOffer],
    prior_queues: Sequence[QueueJob] = (),
    *,
    now_ts: float | None = None,
) -> list[QueueJob]:
    """Build active research ``QueueJob`` objects with countdown timers from ``internalResearch``."""
    r_rem_txt, r_rem_s, r_fin_ts, r_det = parse_research_queue_timer(html, now_ts=now_ts)
    prev_home_res = next((q for q in prior_queues if q.category == "research"), None)
    if r_fin_ts is None and prev_home_res is not None:
        r_rem_txt = r_rem_txt or prev_home_res.remaining_text
        r_rem_s = prev_home_res.remaining_seconds
        r_fin_ts = prev_home_res.finish_ts
        r_det = r_det or prev_home_res.detail
    return [
        QueueJob(
            category="research",
            name=o.name,
            target_level=o.target_level,
            remaining_text=r_rem_txt,
            remaining_seconds=r_rem_s,
            finish_ts=r_fin_ts,
            queue_slot=1,
            detail=r_det or "Researching",
        )
        for o in active_offers
    ]


def _outer_row_for_seed(seed: Tag) -> Tag | None:
    ancestors: list[Tag] = []
    cur: Tag | None = seed.find_parent("tr")
    while isinstance(cur, Tag):
        ancestors.append(cur)
        cur = cur.find_parent("tr")
    if not ancestors:
        return None
    for tr in ancestors:
        if _RESEARCH_LEVEL_RE.search(tag_text(tr)):
            return tr
    # Skip inner countdown table rows nested inside a <td> when looking for the outer queue row.
    for tr in ancestors:
        if tr.find_parent("td") is None:
            return tr
    return ancestors[0]


def _find_running_research_tr(soup: BeautifulSoup) -> Tag | None:
    for elem_id in ("counter1", "sicntbar-1-1"):
        node = soup.find(id=elem_id)
        if isinstance(node, Tag):
            row = _outer_row_for_seed(node)
            if row is not None:
                return row
    for anchor in soup.find_all("a", href=True):
        if isinstance(anchor, Tag) and attr_str(anchor, "href").strip().startswith(ABORT_HREF_PREFIX):
            row = _outer_row_for_seed(anchor)
            if row is not None:
                return row
    return None


def _extract_running_research_name_level(row_tr: Tag, row_text: str) -> tuple[str, int | None]:
    for cell in row_tr.find_all("td", recursive=False):
        if not isinstance(cell, Tag):
            continue
        if cell.find(id="counter1") is not None or cell.find(id="sicntbar-1-1") is not None:
            continue
        match = _RESEARCH_LEVEL_RE.search(tag_text(cell))
        if match:
            lvl = coerce_bounded_int(match.group(2), 0)
            return clean_queue_item_name(match.group(1)), (lvl if lvl > 0 else None)
    match = _RESEARCH_LEVEL_RE.search(row_text)
    if match:
        lvl = coerce_bounded_int(match.group(2), 0)
        return clean_queue_item_name(match.group(1)), (lvl if lvl > 0 else None)
    return "", None


def parse_running_research_row(html: str) -> RunningResearchRow | None:
    """Parse the active research queue row and cancel anchor from ``internalResearch``."""
    if not html:
        return None
    soup = BeautifulSoup(html, "html.parser")
    row_tr = _find_running_research_tr(soup)
    if row_tr is None:
        return None
    raw_row_text = tag_text(row_tr)
    if not raw_row_text:
        return None
    row_text = redact_text(raw_row_text)
    name, level = _extract_running_research_name_level(row_tr, raw_row_text)

    timer_el = row_tr.find(id="sicntbar-1-1")
    pct_el = row_tr.find(id="sicntbar-1-2")
    rem_txt = tag_text(timer_el) if isinstance(timer_el, Tag) else ""
    pct_txt = tag_text(pct_el) if isinstance(pct_el, Tag) else ""

    research_id: int | None = None
    planet_id: int | None = None
    planet_coords = ""
    has_cancel = False
    cancel_text: str | None = None
    cancel_href: str | None = None
    other_hrefs: list[str] = []

    for anchor in row_tr.find_all("a", href=True):
        if not isinstance(anchor, Tag):
            continue
        raw_href = attr_str(anchor, "href").strip()
        if not raw_href:
            continue
        redacted_href = redact_text(raw_href)
        if research_id is None:
            m_rid = _DETAIL_RESEARCH_ID_RE.search(raw_href)
            if m_rid:
                parsed_rid = coerce_bounded_int(m_rid.group(1), 0)
                if parsed_rid > 0:
                    research_id = parsed_rid
        if planet_id is None:
            m_pid = _NEWPLANET_ID_RE.search(raw_href)
            if m_pid:
                parsed_pid = coerce_bounded_int(m_pid.group(1), 0)
                if parsed_pid > 0:
                    planet_id = parsed_pid
                    planet_coords = normalize_coord_triple(tag_text(anchor), strict_bounds=False)
        if not has_cancel and raw_href.startswith(ABORT_HREF_PREFIX):
            has_cancel = True
            cancel_text = redact_text(tag_text(anchor))
            cancel_href = redacted_href
        else:
            other_hrefs.append(redacted_href)

    return RunningResearchRow(
        row_text=row_text,
        name=name,
        level=level,
        research_id=research_id,
        planet_id=planet_id,
        planet_coords=planet_coords,
        remaining_text=rem_txt,
        progress_text=pct_txt,
        has_cancel_anchor=has_cancel,
        cancel_text=cancel_text,
        cancel_href=cancel_href,
        other_anchor_hrefs=tuple(other_hrefs),
    )
