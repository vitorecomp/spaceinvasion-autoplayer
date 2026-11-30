"""Pure parser and pagination URL helpers for SpaceInvasion Classic ``action=internalToplist``."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import re

from bs4 import BeautifulSoup, Tag

from backend.core.coercion import INT64_MAX, cap_json_int, parse_game_int
from backend.parsing._common import attr_opt_str, collapse_ws, tag_text

_CHANGE_BASE_RE = re.compile(
    r"function\s+change\s*\([^)]*\)\s*\{[^}]*location\.href\s*=\s*['\"]([^'\"]+)['\"]",
    re.IGNORECASE,
)
_QUERY_PARAM_RE = re.compile(r"(?:^|[?&])([A-Za-z0-9_]+)=([^&#'\"]+)")
_RANK_HEADER_TOKENS = frozenset({"rank", "rang", "platz"})
_NAME_HEADER_TOKENS = frozenset({"name", "player", "spieler"})
_ALLIANCE_HEADER_TOKENS = frozenset({"alliance", "allianz", "ally"})
_POINTS_HEADER_TOKENS = frozenset({"points", "punkte"})


@dataclass(frozen=True)
class ToplistEntry:
    """One ranked player row parsed from ``action=internalToplist``."""

    rank: int
    name: str
    alliance: str
    points: int


@dataclass(frozen=True)
class ToplistPage:
    """Parsed ``action=internalToplist`` page rows and pagination metadata."""

    point_type: str
    player_type: str
    place: int
    place_options: tuple[int, ...]
    entries: tuple[ToplistEntry, ...]


def _parse_change_defaults(html: str) -> tuple[str, str]:
    """Extract ``(playerType, pointType)`` defaults from ``function change(value, type)`` if present."""
    match = _CHANGE_BASE_RE.search(html or "")
    if not match:
        return "1", "1"
    raw_url = match.group(1)
    player_type = "1"
    point_type = "1"
    for key, val in _QUERY_PARAM_RE.findall(raw_url):
        kl = key.lower()
        clean_v = val.strip()
        if not clean_v or clean_v.startswith("<"):
            continue
        if kl == "playertype":
            player_type = clean_v
        elif kl == "pointtype":
            point_type = clean_v
    return player_type, point_type


def _selected_option_value(select_tag: Tag | None, default: str = "") -> str:
    if select_tag is None:
        return default
    for opt in select_tag.find_all("option"):
        if opt.has_attr("selected"):
            val = attr_opt_str(opt, "value")
            return val.strip() if val is not None else tag_text(opt)
    first = select_tag.find("option")
    if first is not None:
        val = attr_opt_str(first, "value")
        return val.strip() if val is not None else tag_text(first)
    return default


def _parse_place_options(select_tag: Tag | None) -> tuple[int, ...]:
    if select_tag is None:
        return ()
    seen: set[int] = set()
    opts: list[int] = []
    for opt in select_tag.find_all("option"):
        raw = (attr_opt_str(opt, "value") or "").strip()
        if not raw or not (raw.isascii() and raw.isdigit()):
            continue
        val = int(raw)
        if val not in seen:
            seen.add(val)
            opts.append(val)
    return tuple(sorted(opts))


def _table_direct_rows(table: Tag) -> list[Tag]:
    rows: list[Tag] = []
    thead = table.find("thead", recursive=False)
    if isinstance(thead, Tag):
        rows.extend(thead.find_all("tr", recursive=False))
    rows.extend(table.find_all("tr", recursive=False))
    tbody = table.find("tbody", recursive=False)
    if isinstance(tbody, Tag):
        rows.extend(tbody.find_all("tr", recursive=False))
    return rows


def _find_toplist_table(soup: BeautifulSoup) -> tuple[Tag | None, dict[str, int]]:
    col_defaults = {"rank": 1, "name": 2, "alliance": 3, "points": 4}
    for tbl in soup.find_all("table"):
        rows = _table_direct_rows(tbl)
        if not rows:
            continue
        first_headers = [tag_text(th).lower() for th in rows[0].find_all(["th", "td"], recursive=False)]
        if not first_headers:
            continue
        has_rank = any(tok in hdr for hdr in first_headers for tok in _RANK_HEADER_TOKENS)
        has_pts = any(tok in hdr for hdr in first_headers for tok in _POINTS_HEADER_TOKENS)
        if not (has_rank and has_pts):
            continue
        col_map = dict(col_defaults)
        for idx, hdr in enumerate(first_headers):
            if any(tok in hdr for tok in _RANK_HEADER_TOKENS):
                col_map["rank"] = idx
            elif any(tok in hdr for tok in _NAME_HEADER_TOKENS):
                col_map["name"] = idx
            elif any(tok in hdr for tok in _ALLIANCE_HEADER_TOKENS):
                col_map["alliance"] = idx
            elif any(tok in hdr for tok in _POINTS_HEADER_TOKENS):
                col_map["points"] = idx
        return tbl, col_map
    return None, col_defaults


def _extract_player_name(cell: Tag) -> str:
    link = cell.select_one(".usercell a.usercell-link") or cell.select_one("a.usercell-link")
    if isinstance(link, Tag):
        txt = collapse_ws(link.get_text(" ", strip=True))
        if txt:
            return txt
    uc = cell.select_one(".usercell")
    if isinstance(uc, Tag):
        txt = collapse_ws(uc.get_text(" ", strip=True))
        if txt:
            return txt
    parts: list[str] = []
    for child in cell.children:
        if isinstance(child, Tag) and "usercell-actions" in (child.get("class") or []):
            continue
        txt = child.get_text(" ", strip=True) if isinstance(child, Tag) else str(child)
        if txt.strip():
            parts.append(txt)
    return collapse_ws(" ".join(parts))


def _extract_alliance(cell: Tag) -> str:
    link = cell.find("a")
    raw = link.get_text(" ", strip=True) if isinstance(link, Tag) else cell.get_text(" ", strip=True)
    cleaned = collapse_ws(raw)
    return "" if cleaned in ("", "-", "—") else cleaned


def parse_toplist_html(html: str) -> ToplistPage:
    """Parse player rows, active filters, and ``place`` pagination from ``action=internalToplist`` HTML."""
    raw_html = html if isinstance(html, str) else ""
    if not raw_html.strip():
        return ToplistPage(point_type="1", player_type="1", place=0, place_options=(), entries=())

    player_default, point_default = _parse_change_defaults(raw_html)
    soup = BeautifulSoup(raw_html, "html.parser")
    sel_point = soup.find("select", attrs={"name": "pointType"})
    sel_place = soup.find("select", attrs={"name": "place"})

    point_type = _selected_option_value(sel_point if isinstance(sel_point, Tag) else None, default=point_default)
    place_raw = _selected_option_value(sel_place if isinstance(sel_place, Tag) else None, default="0")
    place = parse_game_int(place_raw) if any(ch.isdigit() for ch in place_raw) else 0
    place_options = _parse_place_options(sel_place if isinstance(sel_place, Tag) else None)

    table, col_map = _find_toplist_table(soup)
    if table is None:
        return ToplistPage(
            point_type=point_type or "1",
            player_type=player_default,
            place=place,
            place_options=place_options,
            entries=(),
        )

    rows = _table_direct_rows(table)
    min_cols = max(col_map.values()) + 1
    seen_ranks: set[int] = set()
    parsed: list[ToplistEntry] = []
    for row in rows:
        tds = row.find_all("td", recursive=False)
        if len(tds) < min_cols:
            continue
        rank_raw = tag_text(tds[col_map["rank"]])
        if not any(ch.isdigit() for ch in rank_raw):
            continue
        rank_val = parse_game_int(rank_raw)
        if rank_val <= 0 or rank_val in seen_ranks:
            continue
        name_val = _extract_player_name(tds[col_map["name"]])
        if not name_val:
            continue
        alliance_val = _extract_alliance(tds[col_map["alliance"]])
        pts_raw = tag_text(tds[col_map["points"]])
        if not any(ch.isdigit() for ch in pts_raw):
            continue
        points_val = cap_json_int(parse_game_int(pts_raw), limit=INT64_MAX)
        seen_ranks.add(rank_val)
        parsed.append(ToplistEntry(rank=rank_val, name=name_val, alliance=alliance_val, points=points_val))

    parsed.sort(key=lambda item: item.rank)
    if parsed and place <= 0 and place_options and parsed[0].rank > 1:
        place = ((parsed[0].rank - 1) // 100) * 100
    return ToplistPage(
        point_type=point_type or "1",
        player_type=player_default,
        place=max(0, int(place)),
        place_options=place_options,
        entries=tuple(parsed),
    )


def resolve_toplist_place_for_rank(
    own_rank: int | None,
    place_options: Sequence[int] = (),
) -> int | None:
    """Return the ``place`` query offset holding ``own_rank`` when beyond page 1 (``> 100``)."""
    if own_rank is None or isinstance(own_rank, bool) or own_rank <= 100:
        return None
    target_place = ((int(own_rank) - 1) // 100) * 100
    if target_place <= 0:
        return None
    opts = sorted({int(opt) for opt in place_options if not isinstance(opt, bool) and int(opt) >= 0})
    if not opts:
        return target_place
    if target_place in opts:
        return target_place
    # Ignore truncated universes that literally only expose page 1 (<100 players).
    if opts == [0]:
        return None
    below = [opt for opt in opts if opt > 0 and opt <= int(own_rank) - 1]
    if below and target_place <= opts[-1]:
        return below[-1]
    return target_place


def build_toplist_page_query(
    place: int,
    *,
    point_type: str = "1",
    player_type: str = "1",
    base_html: str = "",
) -> str:
    """Return the plain GET query string used by ``internalToplist`` ``change(value, 'place')``."""
    eff_player, eff_point = _parse_change_defaults(base_html) if base_html else ("1", "1")
    clean_player = collapse_ws(str(player_type or eff_player or "1"))
    clean_point = collapse_ws(str(point_type or eff_point or "1"))
    clean_place = max(0, int(place))
    if not (clean_player.isascii() and clean_player.isalnum()):
        clean_player = "1"
    if not (clean_point.isascii() and clean_point.isalnum()):
        clean_point = "1"
    return f"action=internalToplist&playerType={clean_player}&pointType={clean_point}&place={clean_place}"


def extract_toplist_selected_point_type(html: str) -> str | None:
    """Return explicitly ``selected`` ``select[name='pointType']`` option value, or ``None``."""
    raw_html = html if isinstance(html, str) else ""
    if not raw_html.strip():
        return None
    soup = BeautifulSoup(raw_html, "html.parser")
    sel_point = soup.find("select", attrs={"name": "pointType"})
    if not isinstance(sel_point, Tag):
        return None
    for opt in sel_point.find_all("option"):
        if opt.has_attr("selected"):
            val = (attr_opt_str(opt, "value") or "").strip()
            return val or None
    return None


__all__ = [
    "ToplistEntry",
    "ToplistPage",
    "build_toplist_page_query",
    "extract_toplist_selected_point_type",
    "parse_toplist_html",
    "resolve_toplist_place_for_rank",
]
