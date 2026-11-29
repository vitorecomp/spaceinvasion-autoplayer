"""Auxiliary parsers for Interdimensional Transmitter yield multiplier, gift pool, and expiry."""

from __future__ import annotations

from datetime import datetime, timezone
import re
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup, Tag

from backend.core.coercion import cap_json_int, coerce_int
from backend.core.transmitter_hold import TRANSMITTER_SEPARATE_GIFT_POOL_ENABLED, parse_transmitter_multiplier
from backend.parsing._common import attr_str, tag_text
from backend.parsing.models import JsonObject

_BERLIN_TZ = ZoneInfo("Europe/Berlin")
_IDT_SRC_ID_RE = re.compile(r"\bidtSrc=(\d+)", re.IGNORECASE | re.ASCII)
_IDT_GIFT_JS_RE = re.compile(r"\b(?:_giftSpins|_bonusSpins|_freeGames)\s*=\s*(\d+)", re.ASCII)
_INT_TOKEN_RE = re.compile(r"\b(\d+)\b", re.ASCII)
_HISTORY_HDR_TOKENS: tuple[str, ...] = ("winning", "gewinn", "free activation", "freidreh")
_EXPIRY_LINE_RE = re.compile(
    r"(?:expir\w*|valid\s*(?:until|thru|through)|ablauf\w*|g[uü]ltig\s*bis|ends?)\s*[:=-]?\s*"
    r"(?:(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}(?::\d{2})?)(?:\s*(UTC|CET|CEST|Z))?"
    r"|(\d{2})\.(\d{2})\.(\d{4})[ ,]+(\d{2}:\d{2}(?::\d{2})?)(?:\s*(UTC|CET|CEST|Z))?)",
    re.IGNORECASE | re.ASCII,
)


_IGNORED_CHROME_IDS: frozenset[str] = frozenset(
    {"speedup.info", "resBar", "acc-overview", "newMsg", "msg.info.container", "planet-chooser"}
)


def _is_history_table(tbl: Tag) -> bool:
    first_tr = tbl.find("tr")
    if not isinstance(first_tr, Tag):
        return False
    hdr = tag_text(first_tr).lower()
    return any(tok in hdr for tok in _HISTORY_HDR_TOKENS)


def _is_ignored_chrome(cur: Tag) -> bool:
    if cur.name == "table" and _is_history_table(cur):
        return True
    if attr_str(cur, "id") in _IGNORED_CHROME_IDS:
        return True
    cls_raw = cur.get("class")
    cls_list = cls_raw if isinstance(cls_raw, list) else str(cls_raw or "").split()
    return "header-wrapper" in cls_list


def extract_visible_text_excluding_history(soup: BeautifulSoup, *, exclude_buttons: bool = False) -> str:
    """Return non-script visible text excluding page-header chrome and the past-wins history table."""
    chunks: list[str] = []
    root = soup.body if isinstance(soup.body, Tag) else soup
    for node in root.descendants:
        if isinstance(node, Tag):
            continue
        if node.parent is not None and getattr(node.parent, "name", None) in ("script", "style"):
            continue
        ignored = False
        cur = node.parent
        while isinstance(cur, Tag):
            if _is_ignored_chrome(cur):
                ignored = True
                break
            if exclude_buttons and (cur.name == "button" or "idt-srcpick" in str(cur.get("class") or "")):
                ignored = True
                break
            cur = cur.parent if isinstance(cur.parent, Tag) else None
        if ignored:
            continue
        txt = str(node).strip()
        if txt:
            chunks.append(txt)
    return " ".join(chunks)


_HISTORY_DATE_RE = re.compile(
    r"(?:(\d{4}-\d{2}-\d{2})(?:[T ](\d{2}:\d{2}(?::\d{2})?)(?:\s*(UTC|Z))?)?"
    r"|(\d{2})\.(\d{2})\.(\d{4})(?:[ ,]+(\d{2}:\d{2}(?::\d{2})?)(?:\s*(UTC|Z))?)?)",
    re.IGNORECASE | re.ASCII,
)
_ENERGY_RESERVES_RE = re.compile(r"(?:energy\s*reserves?|energiereserven?)\s*:\s*(\d+)", re.IGNORECASE)


def parse_transmitter_date_ts(date_str: object) -> float | None:
    """Parse a transmitter history timestamp (`Europe/Berlin` default) into a UTC epoch float."""
    raw = str(date_str or "").strip()
    if not raw or raw == "---":
        return None
    m = _HISTORY_DATE_RE.search(raw)
    if m is None:
        return None
    if m.group(1):
        iso_d, iso_t, tz_tok = m.group(1), m.group(2), (m.group(3) or "").upper()
    elif m.group(4) and m.group(5) and m.group(6):
        iso_d, iso_t, tz_tok = f"{m.group(6)}-{m.group(5)}-{m.group(4)}", m.group(7), (m.group(8) or "").upper()
    else:
        return None
    time_s = iso_t or "00:00:00"
    fmt = "%Y-%m-%d %H:%M:%S" if len(time_s) == 8 else "%Y-%m-%d %H:%M"
    try:
        dt = datetime.strptime(f"{iso_d} {time_s}", fmt)
    except ValueError:
        return None
    tz = timezone.utc if tz_tok in ("UTC", "Z") else _BERLIN_TZ
    return round(dt.replace(tzinfo=tz).timestamp(), 3)


def parse_transmitter_date_day(date_str: object) -> str:
    """Parse a transmitter history timestamp into a `YYYY-MM-DD` server-day key, or `""`."""
    raw = str(date_str or "").strip()
    if not raw or raw == "---":
        return ""
    m = _HISTORY_DATE_RE.search(raw)
    if m is None:
        return ""
    if m.group(1):
        iso_d, iso_t, tz_tok = m.group(1), m.group(2), (m.group(3) or "").upper()
    elif m.group(4) and m.group(5) and m.group(6):
        iso_d = f"{m.group(6)}-{m.group(5)}-{m.group(4)}"
        iso_t, tz_tok = m.group(7), (m.group(8) or "").upper()
    else:
        return ""
    if tz_tok in ("UTC", "Z") and iso_t:
        fmt = "%Y-%m-%d %H:%M:%S" if len(iso_t) == 8 else "%Y-%m-%d %H:%M"
        try:
            dt_utc = datetime.strptime(f"{iso_d} {iso_t}", fmt).replace(tzinfo=timezone.utc)
            return dt_utc.astimezone(_BERLIN_TZ).strftime("%Y-%m-%d")
        except ValueError:
            return iso_d
    return iso_d


def parse_transmitter_history_rows(html: object) -> list[tuple[str, float, str, str, bool]]:
    """Return `(server_ts_str, row_ts_utc, day_key, reward_text, is_free)` from the win table."""
    raw_html = str(html or "").strip()
    if not raw_html:
        return []
    soup = BeautifulSoup(raw_html, "html.parser")
    out: list[tuple[str, float, str, str, bool]] = []
    tbl_root = soup.select_one('[data-idt-teil="unten"]') or soup
    for tbl in tbl_root.find_all("table"):
        if not isinstance(tbl, Tag):
            continue
        rows = [tr for tr in tbl.find_all("tr") if isinstance(tr, Tag)]
        if len(rows) < 2 or not any(tok in tag_text(rows[0]).lower() for tok in _HISTORY_HDR_TOKENS):
            continue
        for tr in rows[1:]:
            cells = [tag_text(td) for td in tr.find_all("td") if isinstance(td, Tag)]
            if len(cells) >= 2 and cells[0] and cells[0] != "---" and cells[1] and cells[1] != "---":
                ts_str = cells[0][:64].strip()
                row_ts = parse_transmitter_date_ts(ts_str)
                if row_ts is None:
                    continue
                day_k = parse_transmitter_date_day(ts_str)
                rew = cells[1][:160].strip()
                free_tok = cells[3].strip().lower() if len(cells) >= 4 else "x"
                is_free = free_tok not in ("-", "0", "false", "no", "nein", "")
                out.append((ts_str, row_ts, day_k, rew, is_free))
        if out:
            break
    return out


def parse_transmitter_history_entries(html: object) -> list[tuple[str, str, int | None]]:
    """Return `(day_key, reward_text, multiplier)` tuples from the winning-history table."""
    return [
        (day_k, rew, parse_transmitter_multiplier(rew))
        for _ts_s, _ts, day_k, rew, _free in parse_transmitter_history_rows(html)
    ]


def parse_transmitter_history(soup: BeautifulSoup) -> tuple[str, str]:
    """Return `(latest_date, latest_reward)` from the transmitter winning-history table."""
    for tbl in soup.find_all("table"):
        if not isinstance(tbl, Tag):
            continue
        rows = [tr for tr in tbl.find_all("tr") if isinstance(tr, Tag)]
        if len(rows) < 2:
            continue
        hdr_txt = tag_text(rows[0]).lower()
        if not any(tok in hdr_txt for tok in _HISTORY_HDR_TOKENS):
            continue
        for tr in rows[1:]:
            cells = [tag_text(td) for td in tr.find_all("td") if isinstance(td, Tag)]
            if len(cells) >= 2 and cells[0] and cells[0] != "---" and cells[1] and cells[1] != "---":
                return cells[0][:64], cells[1][:160]
    return "", ""


def empty_transmitter_result() -> JsonObject:
    """Return default empty dictionary matching `parse_transmitter_page` schema."""
    return {
        "has_form": False,
        "free_spins": 0,
        "charges": 0,
        "energy_reserves": 0,
        "gift_spins": 0,
        "gift_src_id": None,
        "gift_src_href": None,
        "idt_src": 1,
        "play_count": 1,
        "auto_add_spin": False,
        "has_urplasma_cost": False,
        "button_label": "",
        "free_src_href": None,
        "needs_src_switch_to_free": False,
        "can_activate_free": False,
        "yield_multiplier": 1,
        "expiry_ts": None,
        "latest_reward": "",
        "latest_date": "",
    }


def extract_primary_tab_spins(soup: BeautifulSoup) -> int | None:
    """Read free-charge count from an `idtSrc=1` tab anchor if present."""
    for anchor in soup.select("a.idt-srcpick__opt[href], a[href*='idtSrc=1']"):
        if not isinstance(anchor, Tag):
            continue
        href = attr_str(anchor, "href").strip()
        if "idtSrc=1" not in href:
            continue
        m_cnt = _INT_TOKEN_RE.search(tag_text(anchor).lower())
        if m_cnt:
            return cap_json_int(max(0, coerce_int(m_cnt.group(1), 0)))
    return None


def parse_transmitter_k_frei_spins(soup: BeautifulSoup) -> int | None:
    """Read live charge count from `[data-idt-teil="k-frei"]` if present (`v=1665` AJAX DOM)."""
    el = soup.select_one('[data-idt-teil="k-frei"]')
    if not isinstance(el, Tag):
        return None
    m_cnt = _INT_TOKEN_RE.search(tag_text(el))
    return cap_json_int(max(0, coerce_int(m_cnt.group(1), 0))) if m_cnt else None


def parse_transmitter_energy_reserves(soup: BeautifulSoup) -> int:
    """Read energy-reserve count from `[data-idt-teil="k-res"]` or visible page text."""
    el = soup.select_one('[data-idt-teil="k-res"]')
    if isinstance(el, Tag):
        m_cnt = _INT_TOKEN_RE.search(tag_text(el))
        if m_cnt:
            return cap_json_int(max(0, coerce_int(m_cnt.group(1), 0)))
    vis = extract_visible_text_excluding_history(soup, exclude_buttons=True)
    m_res = _ENERGY_RESERVES_RE.search(vis)
    return cap_json_int(max(0, coerce_int(m_res.group(1), 0))) if m_res else 0


def parse_visible_transmitter_multiplier(soup: BeautifulSoup) -> int:
    """Return active yield multiplier (`>= 2`, else `1`) from `.idt-mach-badge` or visible page text."""
    badge = soup.select_one(".idt-mach-badge")
    if isinstance(badge, Tag):
        b_mult = parse_transmitter_multiplier(tag_text(badge))
        if b_mult is not None and b_mult >= 2:
            return b_mult
    vis = extract_visible_text_excluding_history(soup, exclude_buttons=True)
    mult = parse_transmitter_multiplier(vis)
    return mult if mult is not None and mult >= 2 else 1


def parse_transmitter_gift_pool(soup: BeautifulSoup, raw_html: str) -> tuple[int, int | None, str | None]:
    """Detect separate non-Urplasma gift-spin source tab or JS variable on `internalTransmitter`."""
    for anchor in soup.select("a.idt-srcpick__opt[href], a[href*='idtSrc=']"):
        if not isinstance(anchor, Tag):
            continue
        href = attr_str(anchor, "href").strip()
        m_src = _IDT_SRC_ID_RE.search(href)
        if not m_src:
            continue
        src_id = coerce_int(m_src.group(1), 0)
        if src_id in (0, 1, 3):
            continue
        lbl = tag_text(anchor).lower()
        if "urplasma" in lbl:
            continue
        m_cnt = _INT_TOKEN_RE.search(lbl)
        cnt = cap_json_int(max(0, coerce_int(m_cnt.group(1), 0))) if m_cnt else 0
        if cnt > 0 or any(tok in lbl for tok in ("gift", "bonus", "geschenk", "free", "freidreh")):
            return cnt, src_id, href
    m_js = _IDT_GIFT_JS_RE.search(raw_html or "")
    if m_js:
        return cap_json_int(max(0, coerce_int(m_js.group(1), 0))), None, None
    return 0, None, None


def parse_transmitter_expiry_ts(text: str) -> float | None:
    """Parse an explicit expiry/end timestamp from visible non-history page text (`None` if absent)."""
    m = _EXPIRY_LINE_RE.search(text or "")
    if m is None:
        return None
    if m.group(1) and m.group(2):
        iso_d, iso_t, tz_tok = m.group(1), m.group(2), (m.group(3) or "").upper()
    elif m.group(4) and m.group(5) and m.group(6) and m.group(7):
        iso_d = f"{m.group(6)}-{m.group(5)}-{m.group(4)}"
        iso_t = m.group(7)
        tz_tok = (m.group(8) or "").upper()
    else:
        return None
    fmt = "%Y-%m-%d %H:%M:%S" if len(iso_t) == 8 else "%Y-%m-%d %H:%M"
    try:
        dt = datetime.strptime(f"{iso_d} {iso_t}", fmt)
    except ValueError:
        return None
    tz = timezone.utc if tz_tok in ("UTC", "Z") else _BERLIN_TZ
    return dt.replace(tzinfo=tz).timestamp()


def resolve_transmitter_pool_flags(
    soup: BeautifulSoup,
    *,
    has_form: bool,
    idt_src: int,
    free_spins: int,
    gift_spins: int,
    gift_src_id: int | None,
    free_src_href: str | None,
    gift_src_href: str | None,
) -> tuple[int, bool, bool]:
    """Resolve spendable free spin total, allowed source status, and switch-needed flag."""
    primary_tab = extract_primary_tab_spins(soup)
    if not TRANSMITTER_SEPARATE_GIFT_POOL_ENABLED:
        total = free_spins
        allowed = idt_src == 1
        need_sw = bool(has_form and total >= 1 and idt_src != 1 and free_src_href is not None)
        return total, allowed, need_sw
    if gift_src_id is not None:
        primary_spins = free_spins if idt_src == 1 else (primary_tab if primary_tab is not None else 0)
        total = primary_spins + gift_spins
    else:
        primary_spins = free_spins if idt_src == 1 else (primary_tab if primary_tab is not None else free_spins)
        total = max(free_spins, gift_spins)
    allowed = idt_src == 1 or (gift_src_id is not None and idt_src == gift_src_id)
    need_sw = bool(
        has_form
        and total >= 1
        and (
            (idt_src != 1 and primary_spins >= 1 and free_src_href is not None)
            or (not allowed and ((free_src_href is not None and primary_spins >= 1) or gift_src_href is not None))
        )
    )
    return total, allowed, need_sw
