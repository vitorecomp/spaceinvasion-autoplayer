"""HTML parsers for SpaceInvasion Classic Alien Wave pages (`internalAlien*`)."""

from __future__ import annotations

import json
import math
import re

from bs4 import BeautifulSoup, Tag

from backend.core.coercion import parse_game_int
from backend.core.redaction import redact_text
from backend.parsing.alien_scanner import catalog_ship_info as _catalog_ship_info
from backend.parsing.alien_scanner import parse_alien_assembled_extras, parse_alien_start_strength
from backend.parsing.models import AlienShipOption, AlienWavePage

_UNASSEMBLED_PHRASES: tuple[str, ...] = (
    "haven't compose",
    "have not compose",
    "not composed",
    "put together a fleet",
    "setup your fleet",
    "need to setup your fleet",
)

_WAVE_WINDOW_RE = re.compile(r"\b(\d{4}[-.]\d{2}[-.]\d{2}\s*(?:=>|->)\s*\d{4}[-.]\d{2}[-.]\d{2})\b")
_TIME_LEFT_LABELED_RE = re.compile(
    r"(?:time\s+)?left\s*:\s*(\d{1,3}:\d{2}:\d{2}(?::\d{2})?)",
    re.IGNORECASE,
)
_TIME_LEFT_BARE_RE = re.compile(r"\b(\d{2}:\d{2}:\d{2}:\d{2})\b")
_AVAILABLE_POWER_RE = re.compile(
    r"available\s*(?:\([^)]*\)\s*)?(?:fleet\s+strength|power)[^:]*:\s*([0-9][0-9.,]*)",
    re.IGNORECASE,
)
_CURRENT_STRENGTH_RE = re.compile(
    r"(?:current\s+)?fleet\s+strength(?:\s*\(current\))?[^:]*:\s*([0-9][0-9.,]*)",
    re.IGNORECASE,
)
_HIDDEN_STYLE_RE = re.compile(r"(?:display\s*:\s*none|visibility\s*:\s*hidden)", re.IGNORECASE)
_JS_FLOAT_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)?$")
_SI_TPL_MYPOWER_RE = re.compile(r"\bmypower\s*:\s*([0-9]+(?:\.[0-9]+)?)")
_SI_TPL_SHIP_ENTRY_RE = re.compile(r"\[\s*(\d+)\s*,\s*\{([^}]*)\}\s*\]")
_SHIP_INPUT_ID_RE = re.compile(r"^ship-?(\d+)$", re.IGNORECASE)
_SETSHIP_CALL_RE = re.compile(r"app\.setShip\(\s*(\d+)\s*,\s*([0-9][0-9.,]*)\s*\)", re.IGNORECASE)
_ROW_TEXT_ALPHA_RE = re.compile(r"[A-Za-z][A-Za-z0-9 _-]{1,50}")


def _strip_non_main_nodes(soup: BeautifulSoup, *, keep_hidden: bool = False) -> Tag | BeautifulSoup:
    """Decompose chrome/non-visible nodes and return the main content root."""
    for tag_name in ("script", "style", "noscript"):
        for node in soup.find_all(tag_name):
            node.decompose()
    for chrome_sel in (".header-wrapper", ".teaser-outer", "#acc-overview", "#planet-overview"):
        for node in soup.select(chrome_sel):
            node.decompose()
    if not keep_hidden:
        for node in list(soup.find_all(True)):
            if not isinstance(node, Tag) or node.attrs is None:
                continue
            style_attr = node.get("style")
            if node.has_attr("hidden") or (isinstance(style_attr, str) and _HIDDEN_STYLE_RE.search(style_attr)):
                node.decompose()
    for selector in (".page-content", "#page-content", "main"):
        match = soup.select_one(selector)
        if isinstance(match, Tag):
            return match
    return soup.body if isinstance(soup.body, Tag) else soup


def extract_visible_main_text(html: str, *, max_chars: int = 6000) -> str:
    """Extract normalized, redacted visible text from main content, truncated to `max_chars`."""
    if not isinstance(html, str) or not html.strip():
        return ""
    soup = BeautifulSoup(html, "html.parser")
    root = _strip_non_main_nodes(soup, keep_hidden=False)
    raw_text = root.get_text("\n", strip=True)
    lines: list[str] = []
    for raw_line in raw_text.splitlines():
        cleaned = re.sub(r"[ \t\r\f\v]+", " ", raw_line).strip()
        if cleaned:
            lines.append(cleaned)
    joined = redact_text("\n".join(lines))
    return joined[: max(0, max_chars)]


def _parse_time_left_seconds(text: str) -> int | None:
    """Convert `dd:hh:mm:ss` or `hh:mm:ss` into seconds, returning `None` if invalid."""
    if not text:
        return None
    parts = text.strip().split(":")
    if len(parts) not in (3, 4) or not all(p.isascii() and p.isdigit() for p in parts):
        return None
    nums = [int(p) for p in parts]
    if len(nums) == 4:
        days, hours, minutes, seconds = nums
        return days * 86400 + hours * 3600 + minutes * 60 + seconds
    hours, minutes, seconds = nums
    return hours * 3600 + minutes * 60 + seconds


def _extract_si_tpl_alien_block(html: str) -> str:
    """Extract the `SI_TPL.alien = {...}` JS object literal substring if present."""
    marker = re.search(r"SI_TPL\.alien\s*=\s*\{", html)
    if marker is None:
        return ""
    start = marker.end() - 1
    depth = 0
    in_quote = ""
    escaped = False
    for idx in range(start, len(html)):
        ch = html[idx]
        if in_quote:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_quote:
                in_quote = ""
            continue
        if ch in ('"', "'"):
            in_quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return html[start : idx + 1]
    return html[start:]


def _parse_js_float(raw: str) -> float:
    cleaned = raw.strip()
    if not _JS_FLOAT_RE.fullmatch(cleaned):
        return 0.0
    val = float(cleaned)
    return val if math.isfinite(val) and val >= 0.0 else 0.0


def _parse_plain_js_int(raw: object) -> int:
    if isinstance(raw, bool):
        return 0
    if isinstance(raw, int):
        return max(0, raw)
    if isinstance(raw, float):
        return max(0, int(raw)) if math.isfinite(raw) else 0
    if isinstance(raw, str):
        cleaned = raw.strip()
        if cleaned.isascii() and cleaned.isdigit():
            return int(cleaned)
    return 0


def _parse_si_tpl_alien(html: str) -> tuple[float, dict[int, dict[str, int]]]:
    """Parse `(mypower, {ship_id: {'s', 'a', 'p', 'min'}})` from `SI_TPL.alien`."""
    block = _extract_si_tpl_alien_block(html)
    if not block:
        return (0.0, {})
    power_match = _SI_TPL_MYPOWER_RE.search(block)
    mypower = _parse_js_float(power_match.group(1)) if power_match else 0.0
    ship_map: dict[int, dict[str, int]] = {}
    ships_section = re.search(r"\bships\s*:\s*\[(.*)", block, re.DOTALL)
    scan_text = ships_section.group(1) if ships_section else block
    for entry_match in _SI_TPL_SHIP_ENTRY_RE.finditer(scan_text):
        sid = int(entry_match.group(1))
        body = entry_match.group(2)
        parsed_obj: dict[str, int] = {}
        try:
            loaded = json.loads("{" + body + "}")
            if isinstance(loaded, dict):
                for key in ("s", "a", "p", "min"):
                    parsed_obj[key] = _parse_plain_js_int(loaded.get(key, 0))
        except json.JSONDecodeError:
            for key in ("s", "a", "p", "min"):
                key_m = re.search(rf"""["']?{key}["']?\s*:\s*([0-9]+)""", body)
                parsed_obj[key] = int(key_m.group(1)) if key_m else 0
        ship_map[sid] = parsed_obj
    return (mypower, ship_map)


def _find_ship_row_container(inp: Tag) -> Tag | None:
    """Return nearest row container holding `inp` and no other `ship-*` inputs."""
    parent = inp.parent
    while isinstance(parent, Tag):
        if parent.name in ("form", "body", "html"):
            return None
        row_inputs = [
            tag
            for tag in parent.find_all("input")
            if isinstance(tag, Tag) and (_SHIP_INPUT_ID_RE.match(str(tag.get("id") or tag.get("name") or "")))
        ]
        if len(row_inputs) > 1:
            return None
        if parent.name in ("tr", "li", "div", "p"):
            text_val = parent.get_text(" ", strip=True)
            if any(ch.isalpha() for ch in text_val):
                return parent
        parent = parent.parent
    return None


def _extract_dom_ships(root: Tag | BeautifulSoup) -> tuple[list[int], dict[int, tuple[str, int, int]]]:
    """Extract ordered IDs and `{ship_id: (name, available, selected)}` from DOM inputs."""
    order: list[int] = []
    dom_map: dict[int, tuple[str, int, int]] = {}
    search_root: Tag | BeautifulSoup = root.select_one("form#fleet-create") or root
    for inp in search_root.find_all("input"):
        if not isinstance(inp, Tag):
            continue
        raw_key = str(inp.get("id") or inp.get("name") or "").strip()
        key_match = _SHIP_INPUT_ID_RE.match(raw_key)
        if key_match is None:
            continue
        ship_id = int(key_match.group(1))
        selected = parse_game_int(inp.get("value", "0"))
        row = _find_ship_row_container(inp)
        catalog_name, _ = _catalog_ship_info(ship_id)
        name = catalog_name
        available = 0
        if row is not None:
            row_text = row.get_text(" ", strip=True)
            if catalog_name.lower() not in row_text.lower():
                alpha_m = _ROW_TEXT_ALPHA_RE.search(row_text)
                if alpha_m is not None:
                    candidate = alpha_m.group(0).strip()
                    if candidate and candidate.lower() not in ("ship", "dmg", "damage"):
                        name = candidate
            for link in row.find_all("a"):
                if not isinstance(link, Tag):
                    continue
                href = str(link.get("href") or "")
                call_m = _SETSHIP_CALL_RE.search(href)
                if call_m is not None and int(call_m.group(1)) == ship_id:
                    available = parse_game_int(call_m.group(2))
                    break
            if available == 0:
                slash_m = re.search(r"/\s*([0-9][0-9.,]*)", row_text)
                if slash_m is not None:
                    available = parse_game_int(slash_m.group(1))
        if ship_id not in dom_map:
            order.append(ship_id)
            dom_map[ship_id] = (name, available, selected)
    return (order, dom_map)


def _merge_ships(
    tpl_ships: dict[int, dict[str, int]],
    dom_order: list[int],
    dom_map: dict[int, tuple[str, int, int]],
) -> tuple[AlienShipOption, ...]:
    """Combine `SI_TPL.alien` ship metadata with DOM row names and values."""
    ordered_ids = list(tpl_ships.keys())
    for sid in dom_order:
        if sid not in tpl_ships:
            ordered_ids.append(sid)
    result: list[AlienShipOption] = []
    for sid in ordered_ids:
        tpl_row = tpl_ships.get(sid, {})
        catalog_name, catalog_power = _catalog_ship_info(sid)
        dom_row = dom_map.get(sid)
        name = dom_row[0] if dom_row is not None else catalog_name
        available = tpl_row["a"] if "a" in tpl_row else (dom_row[1] if dom_row is not None else 0)
        selected = tpl_row["s"] if "s" in tpl_row else (dom_row[2] if dom_row is not None else 0)
        power_per_ship = tpl_row["p"] if "p" in tpl_row else catalog_power
        min_count = tpl_row.get("min", 0)
        result.append(
            AlienShipOption(
                ship_id=sid,
                name=name,
                available=max(0, available),
                power_per_ship=max(0, power_per_ship),
                selected=max(0, selected),
                min_count=max(0, min_count),
            )
        )
    return tuple(result)


def _has_unassembled_signal(root: Tag | BeautifulSoup, main_text: str) -> bool:
    lowered_text = main_text.lower()
    return (isinstance(root, Tag) and root.select_one("form#fleet-create") is not None) or any(
        phrase in lowered_text for phrase in _UNASSEMBLED_PHRASES
    )


def _detect_fleet_assembled(html: str, root: Tag | BeautifulSoup, main_text: str) -> bool:
    """Infer whether an alien wave fleet is already assembled from HTML & text signals."""
    if _has_unassembled_signal(root, main_text):
        return False
    lowered_text = main_text.lower()
    labeled_m = _TIME_LEFT_LABELED_RE.search(main_text)
    counter_el = root.select_one("#counter-wave")
    has_alien_signal = (
        bool(_WAVE_WINDOW_RE.search(main_text))
        or (labeled_m is not None and _parse_time_left_seconds(labeled_m.group(1)) is not None)
        or (isinstance(counter_el, Tag) and _parse_time_left_seconds(counter_el.get_text(strip=True)) is not None)
        or "attack wave" in lowered_text
        or "internalalien" in html.lower()
        or "black hole" in lowered_text
        or bool(re.search(r"\balien\b", lowered_text))
    )
    return has_alien_signal or (
        "fleet" in lowered_text and any(w in lowered_text for w in ("assembled", "composed", "ready", "active"))
    )


def _extract_strength_metrics(
    root: Tag | BeautifulSoup,
    main_text: str,
    tpl_power: float,
    ships: tuple[AlienShipOption, ...],
) -> tuple[float, int, str | None, str | None]:
    """Extract `(mypower, current_strength, current_strength_text, available_strength_text)`."""
    avail_m = _AVAILABLE_POWER_RE.search(main_text)
    available_strength_text = avail_m.group(1).strip() if avail_m else None

    mypower = float(tpl_power)
    if mypower <= 0.0 and available_strength_text is not None:
        mypower = float(parse_game_int(available_strength_text))

    current_strength_text: str | None = None
    fleet_dmg_el = root.select_one("#fleet-dmg")
    if isinstance(fleet_dmg_el, Tag):
        raw_dmg = " ".join(fleet_dmg_el.get_text(" ", strip=True).split())
        if raw_dmg:
            current_strength_text = raw_dmg
        current_strength = parse_game_int(raw_dmg)
    else:
        matched_cur: str | None = None
        for sm in _CURRENT_STRENGTH_RE.finditer(main_text):
            prefix = main_text[max(0, sm.start() - 25) : sm.start()].lower()
            if "available" not in prefix and "(start)" not in sm.group(0).lower():
                matched_cur = sm.group(1).strip()
                break
        if matched_cur is not None:
            current_strength_text = matched_cur
            current_strength = parse_game_int(matched_cur)
        else:
            current_strength = sum(opt.selected * opt.power_per_ship for opt in ships)
    return (max(0.0, mypower), max(0, current_strength), current_strength_text, available_strength_text)


def parse_alien_page(html: str) -> AlienWavePage:
    """Parse `action=internalAlien` HTML in both pre-setup and post-setup states."""
    if not isinstance(html, str) or not html.strip():
        return AlienWavePage(fleet_assembled=False)
    soup = BeautifulSoup(html, "html.parser")
    tpl_power, tpl_ships = _parse_si_tpl_alien(html)
    root = _strip_non_main_nodes(soup, keep_hidden=True)
    main_text = root.get_text(" ", strip=True)

    window_m = _WAVE_WINDOW_RE.search(main_text)
    wave_window = re.sub(r"\s+", " ", window_m.group(1)).strip() if window_m else ""

    counter_el = root.select_one("#counter-wave")
    time_left = counter_el.get_text(strip=True) if isinstance(counter_el, Tag) else ""
    if not time_left:
        m_tl = _TIME_LEFT_LABELED_RE.search(main_text) or _TIME_LEFT_BARE_RE.search(main_text)
        time_left = m_tl.group(1).strip() if m_tl else ""
    time_left_seconds = _parse_time_left_seconds(time_left)

    dom_order, dom_map = _extract_dom_ships(root)
    ships = _merge_ships(tpl_ships, dom_order, dom_map)
    mypower, current_strength, cur_text, avail_text = _extract_strength_metrics(root, main_text, tpl_power, ships)

    unassembled_explicit = _has_unassembled_signal(root, main_text)
    assembled = False if unassembled_explicit else _detect_fleet_assembled(html, root, main_text)
    page_text = extract_visible_main_text(html, max_chars=6000) if assembled else ""
    att_u, att_m, emb_u, emb_m, sp_u, sp_m, assm_ships = (
        parse_alien_assembled_extras(html) if assembled else (None, None, None, None, None, None, ())
    )
    return AlienWavePage(
        fleet_assembled=assembled,
        wave_window=wave_window,
        time_left=time_left,
        time_left_seconds=time_left_seconds,
        mypower=mypower,
        current_fleet_strength=current_strength,
        current_fleet_strength_text=cur_text,
        available_fleet_strength_text=avail_text,
        ships=ships,
        page_text=page_text,
        attacks_used=att_u,
        attacks_max=att_m,
        emblems_looted=emb_u,
        emblems_max=emb_m,
        spice_looted=sp_u,
        spice_limit=sp_m,
        assembled_ships=assm_ships,
        start_fleet_strength=parse_alien_start_strength(html),
        unassembled_explicit=unassembled_explicit,
    )


__all__ = ["AlienShipOption", "AlienWavePage", "extract_visible_main_text", "parse_alien_page"]
