"""Pure HTML parser for the weekly Event Rotation schedule on `internalUniverse`."""

from __future__ import annotations

from datetime import date, datetime, timezone
import re
import time
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
from bs4.element import Tag

from backend.core.event_rules import normalize_event_slug
from backend.core.redaction import redact_text
from backend.parsing._common import attr_str, collapse_ws, tag_text

_BERLIN_TZ = ZoneInfo("Europe/Berlin")
_DATE_SPAN_RE = re.compile(r"\b(\d{1,2})\.\s*(?:->|→|–|-)\s*(\d{1,2})\.\s*([A-Za-zäöüÄÖÜ]+)\b", re.ASCII)
_ACTIVE_GREEN_RE = re.compile(r"rgba\(\s*0\s*,\s*(?:1[2-9]\d|2\d\d)\s*,\s*0\b", re.IGNORECASE | re.ASCII)
_DISPLAY_NONE_RE = re.compile(r"display\s*:\s*none", re.IGNORECASE | re.ASCII)

_MONTHS: dict[str, int] = {
    "january": 1,
    "januar": 1,
    "jan": 1,
    "february": 2,
    "februar": 2,
    "feb": 2,
    "march": 3,
    "märz": 3,
    "maerz": 3,
    "mar": 3,
    "april": 4,
    "apr": 4,
    "may": 5,
    "mai": 5,
    "june": 6,
    "juni": 6,
    "jun": 6,
    "july": 7,
    "juli": 7,
    "jul": 7,
    "august": 8,
    "aug": 8,
    "september": 9,
    "sep": 9,
    "sept": 9,
    "october": 10,
    "oktober": 10,
    "oct": 10,
    "okt": 10,
    "november": 11,
    "nov": 11,
    "december": 12,
    "dezember": 12,
    "dec": 12,
    "dez": 12,
}


def _resolve_date_span(span_text: str, ref_day: date) -> tuple[str | None, str | None]:
    match = _DATE_SPAN_RE.search(span_text)
    if not match:
        return None, None
    s_day, e_day = int(match.group(1)), int(match.group(2))
    e_month = _MONTHS.get(match.group(3).strip().lower())
    if e_month is None:
        return None, None
    e_year = ref_day.year
    if ref_day.month >= 10 and e_month <= 3:
        e_year += 1
    elif ref_day.month <= 2 and e_month >= 10:
        e_year -= 1
    if s_day <= e_day:
        s_month, s_year = e_month, e_year
    else:
        s_month = 12 if e_month == 1 else (e_month - 1)
        s_year = (e_year - 1) if e_month == 1 else e_year
    try:
        return date(s_year, s_month, s_day).isoformat(), date(e_year, e_month, e_day).isoformat()
    except ValueError:
        return None, None


def _card_has_visible_boost(card: Tag) -> bool:
    for node in card.find_all(["div", "span"], recursive=True):
        if "boost" not in tag_text(node).lower():
            continue
        cur: Tag | None = node
        hidden = False
        while cur is not None and cur is not card.parent:
            if _DISPLAY_NONE_RE.search(attr_str(cur, "style")):
                hidden = True
                break
            cur = cur.parent if isinstance(cur.parent, Tag) else None
        if not hidden:
            return True
    return False


def _strip_boost_noise(text: str) -> str:
    return collapse_ws(re.sub(r"\bboost\b", "", text, flags=re.IGNORECASE))


def _record_event_candidate(
    raw_name: str,
    span_text: str,
    *,
    is_green: bool,
    has_boost: bool,
    ref_day: date,
    entries: list[dict[str, object]],
    seen: set[tuple[str, str, str]],
    unknown_rows: list[str],
) -> None:
    clean_name = _strip_boost_noise(_DATE_SPAN_RE.sub("", raw_name)).strip(" -:|")
    start_iso, end_iso = _resolve_date_span(span_text, ref_day)
    if not clean_name:
        if span_text.strip():
            unknown_rows.append(redact_text(collapse_ws(span_text)[:120]))
        return
    slug = normalize_event_slug(clean_name)
    if slug is None:
        row_txt = redact_text(collapse_ws(f"{clean_name} {span_text}")[:120])
        if row_txt and row_txt not in unknown_rows:
            unknown_rows.append(row_txt)
        return
    dedupe_key = (slug, start_iso or "", end_iso or "")
    if dedupe_key in seen:
        return
    seen.add(dedupe_key)
    entries.append(
        {
            "slug": slug,
            "name": clean_name,
            "start_date": start_iso,
            "end_date": end_iso,
            "active": bool(is_green),
            "boost": bool(has_boost),
        }
    )


def _find_event_rotation_section(soup: BeautifulSoup) -> Tag | None:
    for node in soup.find_all(["td", "div", "table"]):
        txt = tag_text(node).lower()
        if "event rotation" in txt or "events this month" in txt:
            outer = node.find_parent("table") or node
            if _DATE_SPAN_RE.search(tag_text(outer)):
                return outer
    # Walk up from "Events this Month" wrapper when title sits in an earlier header table.
    for node in soup.find_all(["td", "div"]):
        txt = tag_text(node).lower()
        if "events this month" in txt or "event rotation" in txt:
            cur = node.parent if isinstance(node.parent, Tag) else None
            while cur is not None and not _DATE_SPAN_RE.search(tag_text(cur)):
                cur = cur.parent if isinstance(cur.parent, Tag) else None
            if cur is not None:
                return cur
    return None


def parse_universe_events(html: object, *, ref_ts: float | None = None) -> dict[str, object]:
    """Parse weekly Event Rotation entries from `internalUniverse` HTML (tolerant of unknown rows)."""
    if not isinstance(html, str) or not html.strip():
        return {
            "active_event": None,
            "active_name": None,
            "active_start": None,
            "active_end": None,
            "has_boost": False,
            "entries": [],
            "unknown_rows": [],
        }
    eff_ts = float(ref_ts) if ref_ts is not None and ref_ts > 0.0 else time.time()
    ref_day = datetime.fromtimestamp(eff_ts, tz=timezone.utc).astimezone(_BERLIN_TZ).date()
    soup = BeautifulSoup(html, "html.parser")
    section = _find_event_rotation_section(soup) or soup

    entries: list[dict[str, object]] = []
    seen: set[tuple[str, str, str]] = set()
    unknown_rows: list[str] = []

    # 1) Primary current-month cards inside Event Rotation (preserve active green highlight & boost badge).
    for div in section.find_all("div"):
        style = attr_str(div, "style")
        if "rgba(" not in style.lower():
            continue
        txt = tag_text(div)
        spans = _DATE_SPAN_RE.findall(txt)
        if len(spans) != 1:
            continue
        m_span = _DATE_SPAN_RE.search(txt)
        assert m_span is not None
        _record_event_candidate(
            txt,
            m_span.group(0),
            is_green=bool(_ACTIVE_GREEN_RE.search(style)),
            has_boost=_card_has_visible_boost(div),
            ref_day=ref_day,
            entries=entries,
            seen=seen,
            unknown_rows=unknown_rows,
        )

    # 2) Upcoming month mini-tables (`td` span + `td` event name).
    for tr in section.find_all("tr"):
        cells = tr.find_all("td", recursive=False)
        if len(cells) != 2:
            continue
        left_t, right_t = tag_text(cells[0]), tag_text(cells[1])
        if len(_DATE_SPAN_RE.findall(f"{left_t} {right_t}")) != 1:
            continue
        m_left = _DATE_SPAN_RE.search(left_t)
        m_right = _DATE_SPAN_RE.search(right_t)
        if not (m_left or m_right):
            continue
        span_txt = m_left.group(0) if m_left else (m_right.group(0) if m_right else "")
        name_txt = right_t if m_left else left_t
        if not name_txt:
            continue
        _record_event_candidate(
            name_txt,
            span_txt,
            is_green=False,
            has_boost=False,
            ref_day=ref_day,
            entries=entries,
            seen=seen,
            unknown_rows=unknown_rows,
        )

    # Fallback active match by Berlin date if no explicit green card was present.
    today_iso = ref_day.isoformat()
    active_entry = next((e for e in entries if e["active"]), None)
    if active_entry is None:
        active_entry = next(
            (
                e
                for e in entries
                if e["start_date"] and e["end_date"] and str(e["start_date"]) <= today_iso <= str(e["end_date"])
            ),
            None,
        )
        if active_entry is not None:
            active_entry["active"] = True

    return {
        "active_event": active_entry["slug"] if active_entry else None,
        "active_name": active_entry["name"] if active_entry else None,
        "active_start": active_entry["start_date"] if active_entry else None,
        "active_end": active_entry["end_date"] if active_entry else None,
        "has_boost": bool(active_entry.get("boost")) if active_entry else False,
        "entries": entries,
        "unknown_rows": unknown_rows,
    }


__all__ = ["parse_universe_events"]
