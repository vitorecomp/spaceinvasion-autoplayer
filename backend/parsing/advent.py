"""Pure HTML parsers for the `internalHome` Advent Calendar and header Christmas Event Shop link."""

from __future__ import annotations

from dataclasses import dataclass
import re

from bs4 import BeautifulSoup, Tag

from backend.core.coercion import coerce_bounded_int
from backend.core.redaction import redact_text
from backend.parsing._common import attr_str, is_non_reward_diff_line, safe_text, tag_text

_XMAS_CAL_RE = re.compile(r"xmasCalen(?:de|da)r=(\d{1,2})\b", re.IGNORECASE | re.ASCII)
_EVENT_SHOP_RE = re.compile(r"action=internalEventShop\b", re.IGNORECASE | re.ASCII)
_FORBIDDEN_DOOR_RE = re.compile(
    r"\b(?:urplasma|buy|purchase|spend|pay|price|cost|shop)\b|[€$£]",
    re.IGNORECASE | re.ASCII,
)
_DOOR_LABEL_RE = re.compile(r"^(\d{1,2})$", re.ASCII)
_HIDDEN_STYLE_RE = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden", re.IGNORECASE | re.ASCII)
_RATE_LIMIT_MARKERS: tuple[str, ...] = (
    "too many requests",
    "zu viele anfragen",
    "rate limit",
    "please wait a moment",
)
_DAILY_LOGIN_RE = re.compile(r"senddailylogin\s*\(|getloginbonus\s*=\s*1", re.IGNORECASE | re.ASCII)
_DAILY_HIDE_RE = re.compile(r"hideloginbonus\s*=\s*1", re.IGNORECASE | re.ASCII)
_BANNER_SELECTORS: str = ".success, .info, .notice, .alert, .error, .xmc-reward, .xmc_reward, #bmu-q-overlay"
_STRIP_SELECTORS: tuple[str, ...] = (
    "script",
    "style",
    "#bnews-body",
    "#login-accept",
    ".header-wrapper",
    "#acc-overview",
    "#newMsg",
    ".xmc",
)
_ERROR_REWARD_MARKERS: tuple[str, ...] = (
    "error",
    "fehler",
    "failed",
    "nicht möglich",
    "not available",
    "cannot open",
    "already opened",
    "bereits geöffnet",
    "bereits geoeffnet",
)
_ALREADY_OPENED_MARKERS: tuple[str, ...] = ("already opened", "bereits geöffnet", "bereits geoeffnet")


@dataclass(frozen=True)
class AdventCalendarStatus:
    """Parsed `internalHome` Advent Calendar door availability and overlay flags."""

    calendar_present: bool
    visible_doors: tuple[int, ...] = ()
    openable_doors: tuple[int, ...] = ()
    locked_or_opened_doors: tuple[int, ...] = ()
    daily_login_bonus_present: bool = False
    header_event_shop_present: bool = False


def _tag_or_ancestor_hidden(tag: Tag) -> bool:
    cur: Tag | None = tag
    while cur is not None:
        if cur.has_attr("hidden"):
            return True
        if _HIDDEN_STYLE_RE.search(attr_str(cur, "style")):
            return True
        parent = cur.parent
        cur = parent if isinstance(parent, Tag) else None
    return False


def is_confirmed_advent_home_html(html: object) -> bool:
    """Return True when `html` is a valid logged-in `internalHome` frame rather than auth or rate-limit HTML."""
    raw = safe_text(html) if html is not None else ""
    if not raw.strip():
        return False
    low = raw.lower()
    if "bitmeup-login" in low or "sip-tab-universe" in low:
        return False
    if any(tok in low for tok in _RATE_LIMIT_MARKERS) and "xmascalender" not in low and "xmc" not in low:
        return False
    return any(
        tok in low
        for tok in ("planetid", "internalhome", "xmc", "xmascalender", "xmascalendar", "acc-overview", "page-content")
    )


def parse_advent_calendar(html: object) -> AdventCalendarStatus:
    """Parse Advent Calendar openable/visible doors and overlays directly from `internalHome` HTML."""
    raw = safe_text(html) if html is not None else ""
    if not raw.strip():
        return AdventCalendarStatus(calendar_present=False)

    soup = BeautifulSoup(raw, "html.parser")
    openable: set[int] = set()
    for el in soup.find_all(True):
        if not isinstance(el, Tag):
            continue
        onclick = attr_str(el, "onclick")
        href = attr_str(el, "href")
        combined = f"{onclick} {href}".strip()
        if not combined:
            continue
        m = _XMAS_CAL_RE.search(combined)
        if not m:
            continue
        if _tag_or_ancestor_hidden(el):
            continue
        txt = tag_text(el)
        if _FORBIDDEN_DOOR_RE.search(f"{combined} {txt}"):
            continue
        door = coerce_bounded_int(m.group(1), 0)
        if 1 <= door <= 24:
            openable.add(door)

    xmc_nodes = soup.select(".xmc, .xmasCalendar")
    visible: set[int] = set(openable)
    for xmc in xmc_nodes:
        if not isinstance(xmc, Tag):
            continue
        for child in xmc.find_all("div", recursive=False):
            if not isinstance(child, Tag) or _tag_or_ancestor_hidden(child):
                continue
            txt = tag_text(child)
            m_lbl = _DOOR_LABEL_RE.fullmatch(txt)
            if m_lbl:
                num = coerce_bounded_int(m_lbl.group(1), 0)
                if 1 <= num <= 24:
                    visible.add(num)

    low = raw.lower()
    cal_present = bool(
        xmc_nodes or openable or "christmas calendar" in low or "adventskalender" in low or "xmascalendar" in low
    )

    daily_present = False
    for el in soup.find_all(True):
        if not isinstance(el, Tag):
            continue
        combined = f"{attr_str(el, 'onclick')} {attr_str(el, 'href')}"
        if _DAILY_HIDE_RE.search(combined):
            continue
        if _DAILY_LOGIN_RE.search(combined) and not _tag_or_ancestor_hidden(el):
            daily_present = True
            break

    event_shop_present = False
    for el in soup.find_all(True):
        if not isinstance(el, Tag):
            continue
        combined = f"{attr_str(el, 'onclick')} {attr_str(el, 'href')}"
        if _EVENT_SHOP_RE.search(combined) and not _tag_or_ancestor_hidden(el):
            event_shop_present = True
            break

    openable_t = tuple(sorted(openable))
    visible_t = tuple(sorted(visible))
    locked_t = tuple(d for d in visible_t if d not in openable)
    return AdventCalendarStatus(
        calendar_present=cal_present,
        visible_doors=visible_t,
        openable_doors=openable_t,
        locked_or_opened_doors=locked_t,
        daily_login_bonus_present=daily_present,
        header_event_shop_present=event_shop_present,
    )


def advent_calendar_to_dict(status: AdventCalendarStatus) -> dict[str, object]:
    """Serialize `AdventCalendarStatus` into plain JSON-safe primitives."""
    return {
        "calendar_present": bool(status.calendar_present),
        "visible_doors": list(status.visible_doors),
        "openable_doors": list(status.openable_doors),
        "locked_or_opened_doors": list(status.locked_or_opened_doors),
        "daily_login_bonus_present": bool(status.daily_login_bonus_present),
        "header_event_shop_present": bool(status.header_event_shop_present),
    }


def _clean_home_lines(html: str) -> list[str]:
    if not html.strip():
        return []
    soup = BeautifulSoup(html, "html.parser")
    for sel in _STRIP_SELECTORS:
        for node in soup.select(sel):
            node.decompose()
    raw_txt = soup.get_text("\n", strip=True)
    out: list[str] = []
    for line in raw_txt.splitlines():
        norm = " ".join(line.split())
        if not is_non_reward_diff_line(norm):
            out.append(norm)
    return out


def extract_advent_reward_text(before_html: object, after_html: object, *, door: int) -> str:
    """Extract sanitized Advent door confirmation/reward message from `after_html` vs `before_html`."""
    after_s = safe_text(after_html) if after_html is not None else ""
    before_s = safe_text(before_html) if before_html is not None else ""
    if not after_s.strip():
        return ""

    after_soup = BeautifulSoup(after_s, "html.parser")
    for sel in ("#bnews-body", "#login-accept"):
        for node in after_soup.select(sel):
            node.decompose()
    for banner in after_soup.select(_BANNER_SELECTORS):
        if not isinstance(banner, Tag) or _tag_or_ancestor_hidden(banner):
            continue
        txt = tag_text(banner)
        if txt:
            return redact_text(txt)[:280]

    before_lines = set(_clean_home_lines(before_s))
    added = [ln for ln in _clean_home_lines(after_s) if ln not in before_lines]
    if added:
        joined = " | ".join(added[:4])
        return redact_text(joined)[:280]
    return f"Advent Calendar door {door} opened"


def is_advent_reward_error(reward_text: str) -> tuple[bool, bool]:
    """Return `(is_error, is_already_opened)` classification for extracted confirmation text."""
    low = (reward_text or "").strip().lower()
    if not low:
        return False, False
    already = any(tok in low for tok in _ALREADY_OPENED_MARKERS)
    err = already or any(tok in low for tok in _ERROR_REWARD_MARKERS)
    return err, already


__all__ = [
    "AdventCalendarStatus",
    "advent_calendar_to_dict",
    "extract_advent_reward_text",
    "is_advent_reward_error",
    "is_confirmed_advent_home_html",
    "parse_advent_calendar",
]
