"""Pure HTML parser for the SpaceInvasion Classic header speed-bonus tooltip block."""

from __future__ import annotations

from datetime import datetime, timezone, tzinfo
import math
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from bs4 import BeautifulSoup, Tag

from backend.core.coercion import (
    MAX_ASCII_INT_DIGITS,
    MAX_JSON_SAFE_INT,
    cap_json_int,
    coerce_optional_finite_float,
)
from backend.core.model import SpeedBonusStatus, SpeedBonusTier
from backend.parsing._common import attr_str, tag_text

_ON_SHOW_RE = re.compile(r"onShowSpeedUpInfo", re.IGNORECASE | re.ASCII)
_STATUS_LINE_RE = re.compile(r"^speed\s+bonus\s*:\s*(.*)$", re.IGNORECASE | re.ASCII)
_INACTIVE_STATUS_RE = re.compile(
    r"\b(?:inactive|not\s+active|deactivated|disabled|off|inaktiv|nicht\s+aktiv|deaktiviert)\b",
    re.IGNORECASE | re.ASCII,
)
_ACTIVE_STATUS_RE = re.compile(r"\b(?:active|aktiv)\b", re.IGNORECASE | re.ASCII)
_FACTOR_RE = re.compile(r"(?:\bx\s*(\d+(?:[.,]\d+)?)\b|\b(\d+(?:[.,]\d+)?)\s*x\b)", re.IGNORECASE | re.ASCII)
_TIER_SHARE_RE = re.compile(r"<\s*(\d+(?:[.,]\d+)?)\s*%", re.ASCII)
_POINTS_LEFT_RE = re.compile(
    r"\[\s*(?:left|noch|übrig|uebrig)\s*[:\-]?\s*([+-]?\d[\d.]*)\s*\]",
    re.IGNORECASE | re.ASCII,
)
_GAME_INT_RE = re.compile(r"\b(\d+(?:\.\d{3})*|\d+)\b", re.ASCII)
_EMPTY_MARKERS: frozenset[str] = frozenset({"", "-", "—", "--", "n/a", "none", "null"})
_BERLIN_DT_FORMATS: tuple[str, ...] = (
    "%Y-%m-%d %H:%M:%S",
    "%d.%m.%Y %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%d.%m.%Y %H:%M",
)


def _berlin_tz() -> tzinfo:
    try:
        return ZoneInfo("Europe/Berlin")
    except ZoneInfoNotFoundError:
        return timezone.utc


def _parse_optional_game_int(raw: str) -> int | None:
    cleaned = raw.strip()
    if cleaned.lower() in _EMPTY_MARKERS:
        return None
    if not re.fullmatch(r"\d+(?:\.\d{3})*|\d+", cleaned):
        return None
    digits = cleaned.replace(".", "")
    if not digits:
        return None
    if len(digits) > MAX_ASCII_INT_DIGITS:
        return MAX_JSON_SAFE_INT
    return cap_json_int(int(digits), limit=MAX_JSON_SAFE_INT)


def _parse_factor(raw: str) -> float | None:
    match = _FACTOR_RE.search(raw)
    if not match:
        return None
    num_s = (match.group(1) or match.group(2) or "").replace(",", ".")
    val = coerce_optional_finite_float(num_s, None)
    return val if (val is not None and val >= 0.0) else None


def _parse_berlin_timestamp(raw: str) -> tuple[str | None, float | None]:
    cleaned = raw.strip()
    if cleaned.lower() in _EMPTY_MARKERS:
        return None, None
    tz = _berlin_tz()
    for fmt in _BERLIN_DT_FORMATS:
        try:
            dt = datetime.strptime(cleaned, fmt)
        except ValueError:
            continue
        try:
            epoch = float(dt.replace(tzinfo=tz).timestamp())
        except (OSError, OverflowError, ValueError):
            return cleaned, None
        return (cleaned, epoch) if math.isfinite(epoch) else (cleaned, None)
    return cleaned, None


def _parse_points_progress(raw: str) -> tuple[int | None, int | None]:
    points_left: int | None = None
    remaining = raw
    m_left = _POINTS_LEFT_RE.search(raw)
    if m_left:
        raw_left = m_left.group(1).strip()
        if raw_left.startswith("-"):
            points_left = 0
        else:
            points_left = _parse_optional_game_int(raw_left.lstrip("+"))
        remaining = raw[: m_left.start()] + " " + raw[m_left.end() :]
    m_goal = _GAME_INT_RE.search(remaining)
    points_goal = _parse_optional_game_int(m_goal.group(1)) if m_goal else None
    return points_goal, points_left


def _parse_active_status(raw: str) -> bool | None:
    m_line = _STATUS_LINE_RE.match(raw.strip())
    tail = m_line.group(1).strip() if m_line else raw.strip()
    if not tail:
        return None
    if _INACTIVE_STATUS_RE.search(tail):
        return False
    if _ACTIVE_STATUS_RE.search(tail):
        return True
    return None


def _find_status_tag(soup: BeautifulSoup) -> Tag | None:
    for tag in soup.find_all(True):
        if isinstance(tag, Tag) and _ON_SHOW_RE.search(attr_str(tag, "onmouseover")):
            return tag
    for tag in soup.find_all(("td", "tr", "div", "span")):
        if not isinstance(tag, Tag):
            continue
        txt = tag_text(tag)
        if txt and len(txt) <= 80 and _STATUS_LINE_RE.match(txt):
            return tag
    return None


def _row_cells(tr: Tag) -> list[str]:
    cells: list[str] = []
    for cell in tr.find_all(("td", "th"), recursive=False):
        if isinstance(cell, Tag):
            txt = tag_text(cell)
            if txt:
                cells.append(txt)
    return cells


def _parse_info_div(
    info_div: Tag,
) -> tuple[
    float | None,
    str | None,
    float | None,
    int | None,
    int | None,
    float | None,
    int | None,
    int | None,
    tuple[SpeedBonusTier, ...],
]:
    active_factor: float | None = None
    active_until_text: str | None = None
    active_until_ts: float | None = None
    spice_first: int | None = None
    spice_own: int | None = None
    current_factor: float | None = None
    points_goal: int | None = None
    points_left: int | None = None
    tiers: list[SpeedBonusTier] = []
    expect_points_row = False

    for tr in info_div.find_all("tr"):
        if not isinstance(tr, Tag):
            continue
        cells = _row_cells(tr)
        if not cells:
            continue
        if len(cells) == 1:
            c0 = cells[0]
            c0_low = c0.lower()
            if "points for next activation" in c0_low:
                expect_points_row = True
                inline_tail = re.sub(r"points\s+for\s+next\s+activation", "", c0, count=1, flags=re.IGNORECASE).strip()
                if inline_tail:
                    pg, pl = _parse_points_progress(inline_tail)
                    if pg is not None or pl is not None:
                        points_goal, points_left = pg, pl
                        expect_points_row = False
            elif expect_points_row:
                points_goal, points_left = _parse_points_progress(c0)
                expect_points_row = False
            continue

        expect_points_row = False
        label_raw, val_raw = cells[0], cells[1]
        label_low = label_raw.strip().rstrip(":").strip().lower()
        if label_low == "active factor":
            active_factor = _parse_factor(val_raw)
        elif label_low == "active until":
            active_until_text, active_until_ts = _parse_berlin_timestamp(val_raw)
        elif label_low == "spice 1st":
            spice_first = _parse_optional_game_int(val_raw)
        elif label_low in ("spice (own account)", "spice (own)") or ("spice" in label_low and "own" in label_low):
            spice_own = _parse_optional_game_int(val_raw)
        elif label_low == "current factor":
            current_factor = _parse_factor(val_raw)
        elif "points for next activation" in label_low:
            points_goal, points_left = _parse_points_progress(val_raw)
        else:
            m_tier = _TIER_SHARE_RE.search(label_raw)
            if m_tier:
                share = coerce_optional_finite_float(m_tier.group(1).replace(",", "."), None)
                fac = _parse_factor(val_raw)
                if share is not None and share > 0.0 and fac is not None and fac > 0.0:
                    tiers.append(SpeedBonusTier(max_spice_share_pct=share, factor=fac))

    return (
        active_factor,
        active_until_text,
        active_until_ts,
        spice_first,
        spice_own,
        current_factor,
        points_goal,
        points_left,
        tuple(tiers),
    )


def parse_speed_bonus(html: object, *, soup: BeautifulSoup | None = None) -> SpeedBonusStatus | None:
    """Parse the header speed-bonus status row and ``#speedup.info`` tooltip from game HTML.

    Returns ``None`` when the speed-bonus block is absent from the page. Missing or
    unparseable fields inside a present block stay ``None`` (or ``()`` for tiers); never raises.
    """
    if not isinstance(html, str) or not html.strip():
        return None
    eff_soup = BeautifulSoup(html, "html.parser") if soup is None else soup
    status_tag = _find_status_tag(eff_soup)
    info_div = eff_soup.find(id="speedup.info")
    if status_tag is None and not isinstance(info_div, Tag):
        return None

    active = _parse_active_status(tag_text(status_tag)) if isinstance(status_tag, Tag) else None
    if not isinstance(info_div, Tag):
        return SpeedBonusStatus(active=active)

    (
        active_factor,
        active_until_text,
        active_until_ts,
        spice_first,
        spice_own,
        current_factor,
        points_goal,
        points_left,
        tiers,
    ) = _parse_info_div(info_div)
    return SpeedBonusStatus(
        active=active,
        active_factor=active_factor,
        active_until_text=active_until_text,
        active_until_ts=active_until_ts,
        spice_first=spice_first,
        spice_own=spice_own,
        current_factor=current_factor,
        points_goal=points_goal,
        points_left=points_left,
        tiers=tiers,
    )


__all__ = ["parse_speed_bonus"]
