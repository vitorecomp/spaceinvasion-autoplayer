"""Parsers for ``internalFleet`` / ``internalSendFleet`` slot status, mission blocks, and station specs."""

from __future__ import annotations

from collections.abc import Mapping
import json
import re

from bs4 import BeautifulSoup

from backend.core.bash_arrivals import BASH_RESET_SKEW_BUFFER_SECONDS
from backend.core.coercion import coerce_int, fmt_compact_int, parse_game_int, safe_key
from backend.core.coords import normalize_coords
from backend.core.target_blocks import cant_be_attacked_block_seconds
from backend.parsing._common import collapse_ws, tag_text
from backend.parsing.models import SHIP_SLUG_BY_KEY

_FLEET_SHIPS_ASSIGN_RE = re.compile(r"\bSI_TPL\.fleetShips\s*=\s*\{", re.ASCII)
_FLEET_SHIPS_JS_ENTRY_RE = re.compile(
    r"(?:^|[{,])\s*(?:\"([A-Za-z0-9_\[\]-]+)\"|'([A-Za-z0-9_\[\]-]+)'|([A-Za-z0-9_]+))\s*:\s*(?:\"([0-9][0-9.,]*)\"|'([0-9][0-9.,]*)'|([0-9][0-9.,]*))(?=\s*[,}])",
    re.ASCII,
)
_SHIP_INPUT_NUM_RE = re.compile(r"^(?:ship_|ship\[?|s)(\d{1,3})\]?$", re.IGNORECASE | re.ASCII)
_GAME_COUNT_TEXT_RE = re.compile(r"^\s*\d[\d.,]*\s*$", re.ASCII)

_MISSION_FORBIDDEN_PATTERNS: dict[str, re.Pattern[str]] = {
    "ATTACK": re.compile(
        r"\b(?:Attack\s*\(\s*forbidden\s*\)|Angriff\s*\(\s*verboten\s*\))\s*:\s*([^<\r\n]+)",
        re.IGNORECASE,
    ),
    "SPY": re.compile(
        r"\b(?:(?:Spying|Espionage|Spy)\s*\(\s*forbidden\s*\)|Spionage\s*\(\s*verboten\s*\))\s*:\s*([^<\r\n]+)",
        re.IGNORECASE,
    ),
    "RECYCLE": re.compile(
        r"\b(?:(?:Recycl(?:e|ing)|Harvest|Rubble(?:\s+field)?|Debris(?:\s+field)?)\s*\(\s*forbidden\s*\)|(?:Abbau|Recycl(?:e|ing)|Tr[üu]mmerfeld)\s*\(\s*verboten\s*\))\s*:\s*([^<\r\n]+)",
        re.IGNORECASE,
    ),
    "ESCAPE": re.compile(
        r"\b(?:(?:Escape(?:\s+flight)?|Save)\s*\(\s*forbidden\s*\)|Flucht(?:flug)?\s*\(\s*verboten\s*\))\s*:\s*([^<\r\n]+)",
        re.IGNORECASE,
    ),
    "COLONIZE": re.compile(
        r"\b(?:(?:Colonize|Colonisation|Colonization)\s*\(\s*forbidden\s*\)|Kolonisierung\s*\(\s*verboten\s*\))\s*:\s*([^<\r\n]+)",
        re.IGNORECASE,
    ),
    "COLONIZE-RK": re.compile(
        r"\b(?:(?:Raid(?:\s*-\s*|\s+)Colon(?:y|ize|isation|ization)|Colonize|Colonisation|Colonization)\s*\(\s*forbidden\s*\)|(?:Raid(?:\s*-\s*|\s+)?Kolonie|Kolonisierung)\s*\(\s*verboten\s*\))\s*:\s*([^<\r\n]+)",
        re.IGNORECASE,
    ),
    "STATION": re.compile(
        r"\b(?:(?:Station(?:ing)?|Deploy(?:ment)?)\s*\(\s*forbidden\s*\)|Stationier(?:en|ung)\s*\(\s*verboten\s*\))\s*:\s*([^<\r\n]+)",
        re.IGNORECASE,
    ),
    "TRANSPORT": re.compile(
        r"\b(?:Transport\s*\(\s*forbidden\s*\)|Transport(?:ieren)?\s*\(\s*verboten\s*\))\s*:\s*([^<\r\n]+)",
        re.IGNORECASE,
    ),
}
_STATION_SHIP_TOKEN_RE = re.compile(r"\b(\d{1,9})\s*x\s*(s\d{1,3})\b", re.IGNORECASE | re.ASCII)
_BASH_RESET_TIMER_RE = re.compile(r"(?:Reset\s+in|Zur[üu]cksetzen\s+in)\s+(\d{1,3}):(\d{2}):(\d{2})", re.IGNORECASE)
_PLAYER_PROTECTION_BLOCK_RE = re.compile(
    r"(?:"
    r"this\s+(?:user|player)\s+can(?:'t|\s*not)\s+be\s+(?:attacked|spied)"
    r"|(?:user|player)\s+can(?:'t|\s*not)\s+be\s+(?:attacked|spied)"
    r"|dieser\s+spieler\s+kann\s+nicht\s+(?:angegriffen|ausspioniert)\s+werden"
    r"|spieler\s+kann\s+nicht\s+(?:angegriffen|ausspioniert)\s+werden"
    r"|target\s+is\s+in\s+(?:vacation\s+mode|urlaubsmodus|newbie\s+protection|noob\s+protection)"
    r"|player\s+is\s+in\s+(?:vacation\s+mode|urlaubsmodus|newbie\s+protection|noob\s+protection)"
    r"|(?:out\s+of|outside)\s+(?:your\s+)?attack\s*zone(?:\s+range)?"
    r"|au[ßs]erhalb\s+(?:deiner\s+|ihrer\s+)?angriffszone"
    r")!?",
    re.IGNORECASE,
)
_FLEET_SLOT_STATUS_RE = re.compile(
    r"(?:Fleet\s+bases|Flottenst(?:ü|ue)tzpunkte)\s*\(\s*"
    r"(?:available|verf(?:ü|ue)gbar)\s*:\s*(\d+)\s*,\s*"
    r"(?:filled|besetzt|belegt)\s*:\s*(\d+)\s*\)",
    re.IGNORECASE,
)
_PROTECTION_COOLDOWN_TOKENS: tuple[str, ...] = (
    "vacation",
    "urlaub",
    "urlaubsmodus",
    "newbie",
    "noob",
    "spectral",
    "attackzone",
    "attack zone",
    "angriffszone",
    "zone",
    "strong",
    "weak",
    "can't be attacked",
    "cannot be attacked",
)


def parse_station_ships_spec(text: str) -> dict[str, int]:
    """Extract ``{ship_key: qty}`` pairs from a formatted ``STATION`` label."""
    out: dict[str, int] = {}
    for match in _STATION_SHIP_TOKEN_RE.finditer(str(text or "")):
        qty = max(0, coerce_int(match.group(1), 0))
        skey = match.group(2).lower()
        if qty > 0 and skey in SHIP_SLUG_BY_KEY and skey != "s9":
            out[skey] = out.get(skey, 0) + qty
    return out


def format_station_ships_spec(ships: Mapping[str, int]) -> str:
    """Format ``{ship_key: qty}`` into canonical ``Nx s11, Mx s4`` order."""
    parts = [
        f"{fmt_compact_int(int(qty))}x {skey}"
        for skey, qty in sorted(
            ships.items(),
            key=lambda kv: (int(kv[0][1:]) if kv[0].startswith("s") and kv[0][1:].isdigit() else 999, kv[0]),
        )
        if int(qty) > 0 and skey in SHIP_SLUG_BY_KEY and skey != "s9"
    ]
    return ", ".join(parts)


def parse_bash_reset_seconds(text: str) -> float | None:
    """Parse `Reset in HH:MM:SS` into exact server reset seconds plus a tiny clock-skew guard."""
    if not text:
        return None
    m_reset = _BASH_RESET_TIMER_RE.search(text)
    if m_reset is None:
        return None
    hh, mm, ss = int(m_reset.group(1)), int(m_reset.group(2)), int(m_reset.group(3))
    raw_s = float(hh * 3600 + mm * 60 + ss)
    return min(7 * 86400.0, raw_s + BASH_RESET_SKEW_BUFFER_SECONDS)


def parse_send_fleet_mission_block(
    html: str,
    mission_kind: str,
) -> tuple[str, float, bool] | None:
    """Parse mission-specific ``(forbidden)``, player-protection, or bash-protection banners."""
    if not isinstance(html, str) or not html.strip():
        return None
    mk = safe_key(mission_kind).strip().upper()
    pat = _MISSION_FORBIDDEN_PATTERNS.get(mk)
    if pat is None:
        return None

    soup = BeautifulSoup(html, "html.parser")
    lines = [
        collapse_ws(raw_ln).strip()
        for raw_ln in soup.get_text("\n", strip=True).splitlines()
        if raw_ln and raw_ln.strip()
    ]
    joined_lines = "\n".join(lines)
    m_forb = pat.search(joined_lines)
    if m_forb is None and mk in ("ATTACK", "SPY"):
        m_prot = _PLAYER_PROTECTION_BLOCK_RE.search(joined_lines)
        if m_prot is not None:
            prot_msg = collapse_ws(m_prot.group(0)).strip()[:240]
            return (prot_msg, cant_be_attacked_block_seconds(prot_msg), False)
    if m_forb is None and mk == "RECYCLE":
        low_all = joined_lines.lower()
        for phrase in ("no rubble field", "no debris field", "kein trümmerfeld", "kein truemmerfeld"):
            if phrase in low_all:
                return (f"Recycle (forbidden): {phrase}", 1800.0, False)
    if m_forb is None:
        return None

    full_match = collapse_ws(m_forb.group(0)).strip()
    m_reset = _BASH_RESET_TIMER_RE.search(joined_lines)
    reset_seconds = parse_bash_reset_seconds(joined_lines)
    reset_label = ""
    if m_reset is not None:
        hh, mm, ss = int(m_reset.group(1)), int(m_reset.group(2)), int(m_reset.group(3))
        reset_label = f"{hh:02d}:{mm:02d}:{ss:02d}"

    low_match = full_match.lower()
    low_page = joined_lines.lower()
    is_bash = mk == "ATTACK" and (
        "bash" in low_match
        or "too often" in low_match
        or "zu oft" in low_match
        or ("attack-bash-regulations" in low_page and m_reset is not None)
    )
    if reset_seconds is not None and reset_seconds > 0.0:
        cooldown_s = reset_seconds
    elif is_bash:
        cooldown_s = 86400.0
    elif any(tok in low_match for tok in _PROTECTION_COOLDOWN_TOKENS):
        cooldown_s = cant_be_attacked_block_seconds(full_match)
    elif mk == "RECYCLE":
        cooldown_s = 1800.0
    else:
        cooldown_s = 3600.0

    reason_out = f"{full_match} (Reset in {reset_label})" if reset_label else full_match
    return (reason_out[:240], cooldown_s, is_bash)


def parse_internal_fleet_slot_status(html: str) -> tuple[int, int] | None:
    """Parse ``Fleet bases (available: N, filled: M)`` from ``internalFleet`` HTML."""
    if not html:
        return None
    soup = BeautifulSoup(html, "html.parser")
    match = _FLEET_SLOT_STATUS_RE.search(tag_text(soup))
    if not match:
        return None
    avail = coerce_int(match.group(1), -1)
    filled = coerce_int(match.group(2), -1)
    return (avail, filled) if (avail >= 0 and filled >= 0) else None


def extract_internal_fleet_planet_coords(html: str) -> str:
    """Extract active planet coordinates (``GG:SSS:PP``) from ``internalFleet`` header/filter."""
    if not html:
        return ""
    soup = BeautifulSoup(html, "html.parser")
    p_el = soup.select_one("#planet-coords")
    if p_el is not None:
        m_pc = re.search(r"(\d{1,2}:\d{1,3}:\d{1,2})", p_el.get_text(" ", strip=True), re.ASCII)
        if m_pc:
            return normalize_coords(m_pc.group(1))
    m_only = re.search(
        r"(?:Only\s+flights\s+from\s+here|Nur\s+Fl(?:ü|ue)ge\s+von\s+hier)\s*:\s*[^\[\n]{0,80}\[\s*(\d{1,2}:\d{1,3}:\d{1,2})\s*\]",
        tag_text(soup),
        re.IGNORECASE,
    )
    if m_only:
        return normalize_coords(m_only.group(1))
    chooser_el = soup.select_one('table[onmouseover*="planet-chooser"] .chat_background')
    if chooser_el is not None:
        m_ch = re.search(r"(\d{1,2}:\d{1,3}:\d{1,2})", tag_text(chooser_el), re.ASCII)
        if m_ch:
            return normalize_coords(m_ch.group(1))
    fselect_opt = soup.select_one('form[name="fselect"] select[name="planet"] option[selected]')
    if fselect_opt is not None:
        m_fs = re.search(r"\[\s*(\d{1,2}:\d{1,3}:\d{1,2})\s*\]", tag_text(fselect_opt), re.ASCII)
        if m_fs:
            return normalize_coords(m_fs.group(1))
    return ""


def _normalize_ship_token(raw_key: object) -> str | None:
    txt = str(raw_key or "").strip()
    if m := _SHIP_INPUT_NUM_RE.fullmatch(txt):
        return f"s{int(m.group(1))}"
    if txt.isascii() and txt.isdigit():
        return f"s{int(txt)}"
    return None


def _extract_balanced_brace_object(text: str, open_idx: int, *, max_len: int = 16_384) -> str | None:
    if open_idx < 0 or open_idx >= len(text) or text[open_idx] != "{":
        return None
    depth = 0
    quote: str | None = None
    escaped = False
    limit = min(len(text), open_idx + max_len)
    for idx in range(open_idx, limit):
        ch = text[idx]
        if quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            continue
        if ch in ('"', "'"):
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[open_idx : idx + 1]
    return None


def _parse_fleet_ships_tpl_obj(raw_obj: str) -> dict[str, int] | None:
    try:
        loaded = json.loads(raw_obj)
    except ValueError:
        loaded = None
    if isinstance(loaded, Mapping):
        parsed: dict[str, int] = {}
        for rk, rv in loaded.items():
            skey = _normalize_ship_token(rk)
            if skey is None:
                continue
            qty = max(0, coerce_int(rv, 0))
            if qty > 0:
                parsed[skey] = parsed.get(skey, 0) + qty
        return parsed
    stripped = raw_obj.strip()
    if stripped in ("{}", "{ }"):
        return {}
    js_parsed: dict[str, int] = {}
    matched = False
    for m_ent in _FLEET_SHIPS_JS_ENTRY_RE.finditer(stripped):
        raw_k = m_ent.group(1) or m_ent.group(2) or m_ent.group(3)
        if not raw_k:
            continue
        matched = True
        skey = _normalize_ship_token(raw_k)
        if skey is None:
            continue
        raw_v = m_ent.group(4) or m_ent.group(5) or m_ent.group(6)
        qty = max(0, parse_game_int(raw_v))
        if qty > 0:
            js_parsed[skey] = js_parsed.get(skey, 0) + qty
    return js_parsed if matched else None


def parse_internal_fleet_docked_ships(html: str) -> dict[str, int] | None:
    """Parse live docked ship counts (`{'s1': 6, 's16': 74, ...}`) from `internalFleet` HTML.

    Prefers `SI_TPL.fleetShips`, then falls back to `<table>` row counts adjacent to `ship_<N>`
    inputs. Returns `None` when the HTML carries no count metadata at all (e.g. minimal mock DOMs),
    or a dict (possibly `{}`) when counts were explicitly present.
    """
    if not html:
        return None
    if m_tpl := _FLEET_SHIPS_ASSIGN_RE.search(html):
        if (raw_obj := _extract_balanced_brace_object(html, m_tpl.end() - 1)) is not None:
            if (parsed := _parse_fleet_ships_tpl_obj(raw_obj)) is not None:
                return parsed

    soup = BeautifulSoup(html, "html.parser")
    table_counts: dict[str, int] = {}
    saw_explicit = False
    for inp in soup.select("input"):
        skey = _normalize_ship_token(inp.get("name"))
        if skey is None:
            continue
        row = inp.find_parent("tr")
        if row is not None:
            cells = row.find_all("td", recursive=False) or row.find_all("td")
            if cells:
                lead_txt = cells[0].get_text(" ", strip=True)
                if _GAME_COUNT_TEXT_RE.fullmatch(lead_txt):
                    saw_explicit = True
                    qty = max(0, parse_game_int(lead_txt))
                    if qty > 0:
                        table_counts[skey] = table_counts.get(skey, 0) + qty
                    continue
        for attr in ("data-max", "data-count", "data-available"):
            raw_attr = inp.get(attr)
            if raw_attr is not None and _GAME_COUNT_TEXT_RE.fullmatch(str(raw_attr)):
                saw_explicit = True
                qty = max(0, parse_game_int(str(raw_attr)))
                if qty > 0:
                    table_counts[skey] = table_counts.get(skey, 0) + qty
                break
    return table_counts if saw_explicit else None
