"""Pure HTML parser for the weekly Event Rotation schedule on `internalUniverse`."""

from __future__ import annotations

from datetime import date, datetime, timezone
import re
import time
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
from bs4.element import Tag

from backend.core.event_rules import canonical_special_event_key, normalize_event_slug
from backend.core.redaction import redact_text
from backend.parsing._common import attr_str, collapse_ws, tag_text
from backend.parsing.missions import parse_pioneer_path, pioneer_path_to_special_event

_BERLIN_TZ = ZoneInfo("Europe/Berlin")
_ARROW_SEP = r"(?:->|→|–|-)"
_DATE_SPAN_NAMED_RE = re.compile(
    rf"\b(\d{{1,2}})\.\s*(?:([A-Za-zäöüÄÖÜ]+)\s+)?{_ARROW_SEP}\s*(\d{{1,2}})\.\s*([A-Za-zäöüÄÖÜ]+)\b",
    re.ASCII,
)
_DATE_SPAN_DM_RE = re.compile(
    rf"\b(\d{{1,2}})\.(\d{{1,2}})\.(?:(\d{{4}}))?\s*{_ARROW_SEP}\s*(\d{{1,2}})\.(\d{{1,2}})\.(?:(\d{{4}}))?\b",
    re.ASCII,
)
_DATE_SPAN_ISO_RE = re.compile(
    rf"\b(\d{{4}}-\d{{2}}-\d{{2}})\s*{_ARROW_SEP}\s*(\d{{4}}-\d{{2}}-\d{{2}})\b",
    re.ASCII,
)
_DATE_SPAN_ANY_RE = re.compile(
    rf"(?:{_DATE_SPAN_NAMED_RE.pattern})|(?:{_DATE_SPAN_DM_RE.pattern})|(?:{_DATE_SPAN_ISO_RE.pattern})",
    re.ASCII,
)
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


def _infer_year_near_ref(month: int, ref_day: date) -> int:
    year = ref_day.year
    if ref_day.month >= 10 and month <= 3:
        year += 1
    elif ref_day.month <= 2 and month >= 10:
        year -= 1
    return year


def _resolve_date_span(span_text: str, ref_day: date) -> tuple[str | None, str | None]:
    match_named = _DATE_SPAN_NAMED_RE.search(span_text)
    if match_named:
        s_day = int(match_named.group(1))
        s_month_raw = match_named.group(2)
        e_day = int(match_named.group(3))
        e_month = _MONTHS.get(match_named.group(4).strip().lower())
        if e_month is None:
            return None, None
        e_year = _infer_year_near_ref(e_month, ref_day)
        if s_month_raw:
            s_month = _MONTHS.get(s_month_raw.strip().lower())
            if s_month is None:
                return None, None
            s_year = (e_year - 1) if s_month > e_month else e_year
        elif s_day <= e_day:
            s_month, s_year = e_month, e_year
        else:
            s_month = 12 if e_month == 1 else (e_month - 1)
            s_year = (e_year - 1) if e_month == 1 else e_year
        try:
            return date(s_year, s_month, s_day).isoformat(), date(e_year, e_month, e_day).isoformat()
        except ValueError:
            return None, None
    match_dm = _DATE_SPAN_DM_RE.search(span_text)
    if match_dm:
        s_day, s_month = int(match_dm.group(1)), int(match_dm.group(2))
        e_day, e_month = int(match_dm.group(4)), int(match_dm.group(5))
        e_year = int(match_dm.group(6)) if match_dm.group(6) else _infer_year_near_ref(e_month, ref_day)
        if match_dm.group(3):
            s_year = int(match_dm.group(3))
        else:
            s_year = (e_year - 1) if (s_month > e_month or (s_month == e_month and s_day > e_day)) else e_year
        try:
            return date(s_year, s_month, s_day).isoformat(), date(e_year, e_month, e_day).isoformat()
        except ValueError:
            return None, None
    match_iso = _DATE_SPAN_ISO_RE.search(span_text)
    if match_iso:
        try:
            sd = date.fromisoformat(match_iso.group(1)).isoformat()
            ed = date.fromisoformat(match_iso.group(2)).isoformat()
            return sd, ed
        except ValueError:
            return None, None
    return None, None


def _find_date_span_matches(text: str) -> list[str]:
    return [m.group(0) for m in _DATE_SPAN_ANY_RE.finditer(text)]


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
    special_by_key: dict[str, dict[str, object]],
) -> None:
    clean_name = _strip_boost_noise(_DATE_SPAN_ANY_RE.sub("", raw_name)).strip(" -:|")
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
        ev_key = canonical_special_event_key(clean_name, start_iso, end_iso, span_text)
        if ev_key:
            existing = special_by_key.get(ev_key)
            if existing is None:
                special_by_key[ev_key] = {
                    "key": ev_key,
                    "name": redact_text(clean_name)[:120],
                    "start_date": start_iso,
                    "end_date": end_iso,
                    "dates_text": redact_text(collapse_ws(span_text))[:80],
                    "active": bool(is_green),
                    "boost": bool(has_boost),
                }
            else:
                existing["active"] = bool(existing.get("active")) or bool(is_green)
                existing["boost"] = bool(existing.get("boost")) or bool(has_boost)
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
    candidates: list[Tag] = []
    for node in soup.find_all(["td", "div", "table"]):
        txt = tag_text(node).lower()
        if "event rotation" in txt or "events this month" in txt:
            outer = node.find_parent("table") or node
            if _DATE_SPAN_ANY_RE.search(tag_text(outer)):
                candidates.append(outer)
    if candidates:
        return min(candidates, key=lambda t: len(tag_text(t)))
    # Walk up from "Events this Month" wrapper when title sits in an earlier header table.
    for node in soup.find_all(["td", "div"]):
        txt = tag_text(node).lower()
        if "events this month" in txt or "event rotation" in txt:
            cur = node.parent if isinstance(node.parent, Tag) else None
            while cur is not None and not _DATE_SPAN_ANY_RE.search(tag_text(cur)):
                cur = cur.parent if isinstance(cur.parent, Tag) else None
            if cur is not None:
                return cur
    return None


def _scan_event_section(
    section: Tag,
    ref_day: date,
) -> tuple[list[dict[str, object]], list[str], list[dict[str, object]]]:
    entries: list[dict[str, object]] = []
    seen: set[tuple[str, str, str]] = set()
    unknown_rows: list[str] = []
    special_by_key: dict[str, dict[str, object]] = {}

    # 1) Primary current-month cards inside Event Rotation (preserve active green highlight & boost badge).
    for div in section.find_all("div"):
        style = attr_str(div, "style")
        if "rgba(" not in style.lower():
            continue
        txt = tag_text(div)
        spans = _find_date_span_matches(txt)
        if len(spans) != 1:
            continue
        _record_event_candidate(
            txt,
            spans[0],
            is_green=bool(_ACTIVE_GREEN_RE.search(style)),
            has_boost=_card_has_visible_boost(div),
            ref_day=ref_day,
            entries=entries,
            seen=seen,
            unknown_rows=unknown_rows,
            special_by_key=special_by_key,
        )

    # 2) Upcoming month mini-tables (`td` span + `td` event name).
    for tr in section.find_all("tr"):
        cells = tr.find_all("td", recursive=False)
        if len(cells) != 2:
            continue
        left_t, right_t = tag_text(cells[0]), tag_text(cells[1])
        if len(_find_date_span_matches(f"{left_t} {right_t}")) != 1:
            continue
        left_spans = _find_date_span_matches(left_t)
        right_spans = _find_date_span_matches(right_t)
        if not (left_spans or right_spans):
            continue
        span_txt = left_spans[0] if left_spans else right_spans[0]
        name_txt = right_t if left_spans else left_t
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
            special_by_key=special_by_key,
        )
    return entries, unknown_rows, list(special_by_key.values())


def parse_universe_events(html: object, *, ref_ts: float | None = None) -> dict[str, object]:
    """Parse weekly Event Rotation entries and non-rotation special events from `internalUniverse` HTML."""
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
    entries, unknown_rows, special_events = _scan_event_section(section, ref_day)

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

    for item in special_events:
        sd, ed = item.get("start_date"), item.get("end_date")
        if not item.get("active") and isinstance(sd, str) and isinstance(ed, str) and sd <= today_iso <= ed:
            item["active"] = True

    pioneer = parse_pioneer_path(html)
    pioneer_ev = pioneer_path_to_special_event(pioneer, ref_ts=eff_ts) if pioneer is not None else None
    if pioneer_ev is not None:
        existing_keys = {str(item.get("key") or "") for item in special_events}
        if str(pioneer_ev.get("key") or "") not in existing_keys:
            special_events.append(pioneer_ev)

    out: dict[str, object] = {
        "active_event": active_entry["slug"] if active_entry else None,
        "active_name": active_entry["name"] if active_entry else None,
        "active_start": active_entry["start_date"] if active_entry else None,
        "active_end": active_entry["end_date"] if active_entry else None,
        "has_boost": bool(active_entry.get("boost")) if active_entry else False,
        "entries": entries,
        "unknown_rows": unknown_rows,
    }
    if special_events:
        out["special_events"] = special_events
    return out


__all__ = ["parse_universe_events"]
