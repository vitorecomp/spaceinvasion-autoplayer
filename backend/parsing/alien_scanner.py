"""HTML parsers for `internalAlienScan` Black Holes and assembled `internalAlien` wave summary."""

from __future__ import annotations

import re

from bs4 import BeautifulSoup, Tag

from backend.core.catalog import SHIP_SLUG_BY_KEY, SHIPS
from backend.core.coercion import parse_game_int
from backend.parsing.models import AlienAssembledShipRow, AlienScannerHole

_HOLE_ID_RE = re.compile(r"^hole-(\d+)$", re.IGNORECASE)
_HOLE_LEVEL_CLS_RE = re.compile(r"^bh-bg-l(\d+)$", re.IGNORECASE)
_GALAXY_MAP_VIEW_RE = re.compile(r"openGalaxyMapView\(\s*(\d+)\s*,\s*(\d+)\s*\)", re.IGNORECASE)
_BRACKET_COORDS_RE = re.compile(r"\[?\s*(\d{1,3})\s*:\s*(\d{1,4})\s*\]?")
_SHIP_COUNT_RE = re.compile(r"^\s*([0-9][0-9.,]*)\s*x\b", re.IGNORECASE)
_INLINE_SHIP_RE = re.compile(
    r"([0-9][0-9.,]*)\s*x\s+([A-Za-z][A-Za-z0-9 _-]*?)(?=\s*(?:,|;|\n|\d+\s*x\b|$))",
    re.IGNORECASE,
)
_INLINE_SPICE_RE = re.compile(r"([0-9][0-9.,]*)\s*spice\b", re.IGNORECASE)
_INLINE_NUM_BEFORE_EMBLEM_RE = re.compile(r"([0-9][0-9.,]*)\s*(?:emblem(?:\.png)?\b)", re.IGNORECASE)
_SLASH_PAIR_RE = re.compile(r"([0-9][0-9.,]*)\s*/\s*([0-9][0-9.,]*)")
_DETAIL_SHIP_ID_RE = re.compile(r"[?&]id=(\d+)\b", re.IGNORECASE)
_START_STRENGTH_RE = re.compile(r"fleet\s+strength\s*\(\s*start\s*\)\s*[^:]*:\s*([0-9][0-9.,]*)", re.IGNORECASE)


def _ship_name_to_id_map() -> dict[str, int]:
    mapping: dict[str, int] = {}
    for key, slug in SHIP_SLUG_BY_KEY.items():
        if not (key.startswith("s") and key[1:].isdigit()):
            continue
        sid = int(key[1:])
        entry = SHIPS.get(slug)
        if isinstance(entry, dict):
            name = str(entry.get("name") or "").strip().lower()
            if name:
                mapping[name] = sid
    return mapping


_NAME_TO_SHIP_ID: dict[str, int] = _ship_name_to_id_map()


def catalog_ship_info(ship_id: int) -> tuple[str, int]:
    """Return `(name, attack_power)` from the catalog for `ship_id`, with safe fallback."""
    slug = SHIP_SLUG_BY_KEY.get(f"s{ship_id}", "")
    entry = SHIPS.get(slug)
    if not isinstance(entry, dict):
        return (f"Ship {ship_id}", 0)
    raw_name = entry.get("name")
    name = str(raw_name) if isinstance(raw_name, str) and raw_name else f"Ship {ship_id}"
    stats = entry.get("stats")
    power = parse_game_int(stats.get("attack", 0)) if isinstance(stats, dict) else 0
    return (name, power)


def _clean_text(raw: str) -> str:
    return " ".join(raw.replace("\xa0", " ").split())


def _parse_hole_coords(container: Tag) -> tuple[int, int]:
    for node in container.find_all(True):
        if not isinstance(node, Tag):
            continue
        for attr_val in (node.get("href"), node.get("onclick")):
            if not isinstance(attr_val, str):
                continue
            map_m = _GALAXY_MAP_VIEW_RE.search(attr_val)
            if map_m is not None:
                return (int(map_m.group(1)), int(map_m.group(2)))
    for link in container.find_all("a"):
        if not isinstance(link, Tag):
            continue
        txt_m = _BRACKET_COORDS_RE.search(link.get_text(" ", strip=True))
        if txt_m is not None:
            return (int(txt_m.group(1)), int(txt_m.group(2)))
    fallback_m = _BRACKET_COORDS_RE.search(container.get_text(" ", strip=True))
    if fallback_m is not None:
        return (int(fallback_m.group(1)), int(fallback_m.group(2)))
    return (0, 0)


def _parse_hole_level_class(container: Tag) -> int | None:
    raw_cls = container.get("class")
    tokens = [str(c) for c in raw_cls] if isinstance(raw_cls, list) else str(raw_cls or "").split()
    for tok in tokens:
        lvl_m = _HOLE_LEVEL_CLS_RE.match(tok.strip())
        if lvl_m is not None:
            return int(lvl_m.group(1))
    return None


def _parse_ships_box(box: Tag) -> tuple[dict[str, int], dict[int, int]]:
    required_ships: dict[str, int] = {}
    required_ids: dict[int, int] = {}
    trs = [tr for tr in box.find_all("tr") if isinstance(tr, Tag)]
    for tr in trs:
        cells = [td for td in tr.find_all("td") if isinstance(td, Tag)]
        row_txt = _clean_text(tr.get_text(" ", strip=True))
        if not row_txt or "no ships" in row_txt.lower():
            continue
        if len(cells) >= 2:
            cnt_txt = _clean_text(cells[0].get_text(" ", strip=True))
            name_txt = _clean_text(cells[1].get_text(" ", strip=True))
            cnt_m = _SHIP_COUNT_RE.match(cnt_txt)
            if cnt_m and name_txt:
                count = parse_game_int(cnt_m.group(1))
                if count > 0:
                    required_ships[name_txt] = required_ships.get(name_txt, 0) + count
                    sid = _NAME_TO_SHIP_ID.get(name_txt.lower())
                    if sid is not None:
                        required_ids[sid] = required_ids.get(sid, 0) + count
                continue
        inline_m = re.match(r"([0-9][0-9.,]*)\s*x\s+(.+)$", row_txt, re.IGNORECASE)
        if inline_m:
            count = parse_game_int(inline_m.group(1))
            name_txt = inline_m.group(2).strip()
            if count > 0 and name_txt:
                required_ships[name_txt] = required_ships.get(name_txt, 0) + count
                sid = _NAME_TO_SHIP_ID.get(name_txt.lower())
                if sid is not None:
                    required_ids[sid] = required_ids.get(sid, 0) + count
    if not trs:
        hdr = box.select_one(".header")
        if isinstance(hdr, Tag):
            hdr.extract()
        body_txt = _clean_text(box.get_text(" ", strip=True))
        if body_txt and "no ships" not in body_txt.lower():
            for inline_m in _INLINE_SHIP_RE.finditer(body_txt):
                count = parse_game_int(inline_m.group(1))
                name_txt = inline_m.group(2).strip()
                if count > 0 and name_txt:
                    required_ships[name_txt] = required_ships.get(name_txt, 0) + count
                    sid = _NAME_TO_SHIP_ID.get(name_txt.lower())
                    if sid is not None:
                        required_ids[sid] = required_ids.get(sid, 0) + count
    return (required_ships, required_ids)


def _infer_other_reward_label(tr: Tag, idx: int) -> str:
    img = tr.find("img")
    if isinstance(img, Tag):
        alt = _clean_text(str(img.get("alt") or img.get("title") or ""))
        if alt:
            return alt
        src = str(img.get("src") or "").rsplit("/", 1)[-1].split("?", 1)[0].split(".", 1)[0]
        if src:
            return src
    for span in tr.find_all("span"):
        if not isinstance(span, Tag):
            continue
        cls = span.get("class")
        tokens = [str(c) for c in cls] if isinstance(cls, list) else str(cls or "").split()
        if "mentor_star" in tokens:
            return "mentor_star"
        if tokens:
            return tokens[0]
    return f"other_{idx}"


def _parse_rewards_box(box: Tag) -> tuple[int, int, dict[str, int]]:
    spice = 0
    emblems = 0
    other: dict[str, int] = {}
    trs = [tr for tr in box.find_all("tr") if isinstance(tr, Tag)]
    for idx, tr in enumerate(trs):
        cells = [td for td in tr.find_all("td") if isinstance(td, Tag)]
        if not cells:
            continue
        row_txt = _clean_text(tr.get_text(" ", strip=True))
        amt = parse_game_int(cells[0].get_text(" ", strip=True))
        if amt <= 0:
            continue
        if "spice" in row_txt.lower():
            spice += amt
            continue
        imgs = [img for img in tr.find_all("img") if isinstance(img, Tag)]
        if any("emblem" in str(img.get("src") or img.get("alt") or "").lower() for img in imgs):
            emblems += amt
            continue
        label = _infer_other_reward_label(tr, idx)
        other[label] = other.get(label, 0) + amt
    if not trs:
        hdr = box.select_one(".header")
        if isinstance(hdr, Tag):
            hdr.extract()
        body_txt = _clean_text(box.get_text(" ", strip=True))
        sp_m = _INLINE_SPICE_RE.search(body_txt)
        if sp_m:
            spice = max(0, parse_game_int(sp_m.group(1)))
        em_m = _INLINE_NUM_BEFORE_EMBLEM_RE.search(body_txt)
        if em_m:
            emblems = max(0, parse_game_int(em_m.group(1)))
        if emblems == 0:
            for img in box.find_all("img"):
                if not isinstance(img, Tag):
                    continue
                if "emblem" in str(img.get("src") or img.get("alt") or "").lower():
                    prev_m = re.search(r"([0-9][0-9.,]*)\s*$", _clean_text(str(img.previous_sibling or "")))
                    if prev_m:
                        emblems += max(0, parse_game_int(prev_m.group(1)))
        for span in box.find_all("span"):
            if not isinstance(span, Tag):
                continue
            cls = span.get("class")
            tokens = [str(c) for c in cls] if isinstance(cls, list) else str(cls or "").split()
            if "mentor_star" in tokens:
                sib_txt = _clean_text(str(span.next_sibling or ""))
                val = parse_game_int(sib_txt)
                if val > 0:
                    other["mentor_star"] = val
    return (spice, emblems, other)


def parse_alien_scanner(html: str) -> tuple[AlienScannerHole, ...]:
    """Parse Black Hole targets from `internalAlienScan` HTML without ever raising."""
    if not isinstance(html, str) or not html.strip():
        return ()
    soup = BeautifulSoup(html, "html.parser")
    holes: list[AlienScannerHole] = []
    for container in soup.select("div.bh-container"):
        if not isinstance(container, Tag):
            continue
        id_m = _HOLE_ID_RE.match(str(container.get("id") or "").strip())
        hole_id = int(id_m.group(1)) if id_m else 0
        galaxy, system = _parse_hole_coords(container)
        if hole_id <= 0 and galaxy <= 0 and system <= 0:
            continue
        level_class = _parse_hole_level_class(container)

        req_power = 0
        req_ships: dict[str, int] = {}
        req_ship_ids: dict[int, int] = {}
        reward_spice = 0
        reward_emblems = 0
        other_rewards: dict[str, int] = {}

        for box in container.select("div.bh-container-normal"):
            if not isinstance(box, Tag):
                continue
            hdr_el = box.select_one(".header")
            hdr = _clean_text(hdr_el.get_text(" ", strip=True)).lower() if isinstance(hdr_el, Tag) else ""
            if hdr.startswith("attack"):
                if isinstance(hdr_el, Tag):
                    hdr_el.extract()
                req_power = parse_game_int(box.get_text(" ", strip=True))
            elif hdr.startswith("ships"):
                req_ships, req_ship_ids = _parse_ships_box(box)
            elif hdr.startswith("rewards"):
                reward_spice, reward_emblems, other_rewards = _parse_rewards_box(box)

        holes.append(
            AlienScannerHole(
                hole_id=hole_id,
                galaxy=galaxy,
                system=system,
                level_class=level_class,
                required_power=max(0, req_power),
                required_ships=req_ships,
                required_ship_ids=req_ship_ids,
                reward_spice=max(0, reward_spice),
                reward_emblems=max(0, reward_emblems),
                other_rewards=other_rewards,
            )
        )
    return tuple(holes)


def _parse_labeled_counters(
    soup: BeautifulSoup,
) -> tuple[int | None, int | None, int | None, int | None, int | None, int | None]:
    attacks_used: int | None = None
    attacks_max: int | None = None
    emblems_looted: int | None = None
    emblems_max: int | None = None
    spice_looted: int | None = None
    spice_limit: int | None = None

    for tr in soup.find_all("tr"):
        if not isinstance(tr, Tag):
            continue
        cells = [td for td in tr.find_all("td", recursive=False) if isinstance(td, Tag)]
        if len(cells) >= 2 and cells[0].find("table") is None:
            label_low = _clean_text(cells[0].get_text(" ", strip=True)).lower()
            val_text = _clean_text(" ".join(td.get_text(" ", strip=True) for td in cells[1:]))
        elif len(cells) == 1 and tr.find("tr") is None:
            label_low = _clean_text(cells[0].get_text(" ", strip=True)).lower()
            val_text = label_low
        else:
            continue

        pair_m = _SLASH_PAIR_RE.search(val_text)
        if pair_m is None:
            continue
        pair = (parse_game_int(pair_m.group(1)), parse_game_int(pair_m.group(2)))
        if "attacks:" in label_low and attacks_used is None:
            attacks_used, attacks_max = pair
        elif "emblems looted:" in label_low and emblems_looted is None:
            emblems_looted, emblems_max = pair
        elif "spice looted:" in label_low and spice_looted is None:
            spice_looted, spice_limit = pair
    return (attacks_used, attacks_max, emblems_looted, emblems_max, spice_looted, spice_limit)


def _direct_table_rows(table: Tag) -> list[Tag]:
    rows = [tr for tr in table.find_all("tr", recursive=False) if isinstance(tr, Tag)]
    if rows:
        return rows
    tbody = table.find("tbody", recursive=False)
    if isinstance(tbody, Tag):
        return [tr for tr in tbody.find_all("tr", recursive=False) if isinstance(tr, Tag)]
    return []


def _parse_start_fleets_table(soup: BeautifulSoup) -> tuple[AlienAssembledShipRow, ...]:
    for table in soup.find_all("table"):
        if not isinstance(table, Tag):
            continue
        rows = _direct_table_rows(table)
        if len(rows) < 2 or rows[0].find("table") is not None:
            continue
        hdr_txt = _clean_text(rows[0].get_text(" ", strip=True)).lower()
        if "remaining fleets" not in hdr_txt or "start-fleets" not in hdr_txt:
            continue
        assembled_rows: list[AlienAssembledShipRow] = []
        for tr in rows[1:]:
            if tr.find("table") is not None:
                continue
            cells = [td for td in tr.find_all("td", recursive=False) if isinstance(td, Tag)]
            if len(cells) < 2:
                continue
            name = _clean_text(cells[0].get_text(" ", strip=True))
            if not name:
                img = cells[0].find("img")
                name = _clean_text(str(img.get("alt") or "")) if isinstance(img, Tag) else ""
            if not name:
                continue
            sid = _NAME_TO_SHIP_ID.get(name.lower(), 0)
            link = cells[0].find("a")
            if isinstance(link, Tag):
                id_m = _DETAIL_SHIP_ID_RE.search(str(link.get("href") or ""))
                if id_m is not None:
                    sid = int(id_m.group(1))
            rest_txt = _clean_text(" ".join(td.get_text(" ", strip=True) for td in cells[1:]))
            pair_m = _SLASH_PAIR_RE.search(rest_txt)
            if pair_m is None:
                continue
            assembled_rows.append(
                AlienAssembledShipRow(
                    ship_id=sid,
                    name=name,
                    remaining=parse_game_int(pair_m.group(1)),
                    start=parse_game_int(pair_m.group(2)),
                )
            )
        if assembled_rows:
            return tuple(assembled_rows)
    return ()


def parse_alien_assembled_extras(
    html: str,
) -> tuple[int | None, int | None, int | None, int | None, int | None, int | None, tuple[AlienAssembledShipRow, ...]]:
    """Extract assembled `internalAlien` attack/emblem/spice counters and `Start-Fleets` rows."""
    if not isinstance(html, str) or not html.strip():
        return (None, None, None, None, None, None, ())
    soup = BeautifulSoup(html, "html.parser")
    for tip in soup.select("#alien-spice-limit-info"):
        tip.decompose()
    att_u, att_m, emb_l, emb_m, sp_l, sp_m = _parse_labeled_counters(soup)
    return (att_u, att_m, emb_l, emb_m, sp_l, sp_m, _parse_start_fleets_table(soup))


def parse_alien_start_strength(html: str) -> int | None:
    """Extract `fleet strength (start): <num>` from assembled `internalAlien` HTML."""
    if not isinstance(html, str) or not html.strip():
        return None
    soup = BeautifulSoup(html, "html.parser")
    for tag_name in ("script", "style", "noscript"):
        for node in soup.find_all(tag_name):
            node.decompose()
    text = _clean_text(soup.get_text(" ", strip=True))
    m = _START_STRENGTH_RE.search(text)
    if m is None:
        return None
    return max(0, parse_game_int(m.group(1)))


__all__ = ["parse_alien_assembled_extras", "parse_alien_scanner", "parse_alien_start_strength"]
