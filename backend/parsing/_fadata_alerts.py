"""Balanced JS scanner and defensive enemy-row ``var faData`` alert parser."""

from __future__ import annotations

import re

from bs4 import BeautifulSoup, Tag

from backend.core.coercion import coerce_bounded_int
from backend.core.coords import normalize_coord_triple
from backend.core.hostile_alerts import HARMLESS_ENEMY_MISSIONS, normalize_alert_mission
from backend.core.model import FleetAlert, TutorialStatus
from backend.core.redaction import redact_text
from backend.parsing._common import collapse_ws, format_hms_seconds, tag_text

_FADATA_DECL_RE = re.compile(r"\bvar\s+faData\s*=\s*\[", re.DOTALL)
_COORD_PREFIX_RE = re.compile(r"^\s*\[\s*\d{1,2}:\d{1,3}:\d{1,2}\s*\]\s*")

_ALERT_MISSION_LABELS: dict[str, str] = {
    "ATTACK": "Attack",
    "ALLIANCEATTACK": "Alliance attack",
    "JOINALLIANCEATTACK": "Join alliance attack",
    "PARTICLE": "Particle attack",
    "SPY": "Spy",
    "RECYCLE": "Recycle",
    "SAVE": "Escape flight",
    "TRANSPORT": "Transport",
    "STATION": "Station",
    "COLONIZE": "Colonize",
    "COLONIZE-RK": "Raid-Colony",
    "EVENT": "Event",
}


def unescape_js_string(raw: str) -> str:
    """Decode common JS string escape sequences."""
    return raw.replace(r"\/", "/").replace(r"\"", '"').replace(r"\'", "'").replace(r"\n", "\n").replace(r"\t", " ")


def find_matching_bracket(text: str, start_idx: int, open_ch: str, close_ch: str) -> int:
    """Scan from ``open_ch`` at ``start_idx`` to matching ``close_ch``, respecting JS quotes."""
    if start_idx < 0 or start_idx >= len(text) or text[start_idx] != open_ch:
        return -1
    depth = 0
    quote: str | None = None
    escaped = False
    for idx in range(start_idx, len(text)):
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
        elif ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return idx
    return -1


def extract_fadata_raw_js(html: str) -> str:
    """Extract the full ``var faData = [...];`` snippet from ``internalHome`` HTML, or empty string."""
    if not html:
        return ""
    m = _FADATA_DECL_RE.search(html)
    if not m:
        return ""
    arr_start = m.end() - 1
    arr_end = find_matching_bracket(html, arr_start, "[", "]")
    if arr_end < 0:
        return ""
    tail = ";" if (arr_end + 1 < len(html) and html[arr_end + 1] == ";") else ""
    return html[m.start() : arr_end + 1] + tail


def extract_fadata_array_literal(html: str) -> str:
    """Extract only the ``[...]`` array literal of ``var faData``, handling leading commas and nested quotes."""
    if not html:
        return ""
    m = _FADATA_DECL_RE.search(html)
    if not m:
        return ""
    arr_start = m.end() - 1
    arr_end = find_matching_bracket(html, arr_start, "[", "]")
    if arr_end < 0:
        return ""
    return html[arr_start : arr_end + 1]


def split_js_top_items(array_literal: str) -> list[str]:
    """Split a JS array literal ``[...]`` into trimmed non-empty top-level element strings."""
    s = (array_literal or "").strip()
    if len(s) < 2 or s[0] != "[" or s[-1] != "]":
        return []
    inner = s[1:-1]
    items: list[str] = []
    brace_depth = 0
    bracket_depth = 0
    quote: str | None = None
    escaped = False
    start = 0
    for idx, ch in enumerate(inner):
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
            brace_depth += 1
        elif ch == "}":
            brace_depth = max(0, brace_depth - 1)
        elif ch == "[":
            bracket_depth += 1
        elif ch == "]":
            bracket_depth = max(0, bracket_depth - 1)
        elif ch == "," and brace_depth == 0 and bracket_depth == 0:
            chunk = inner[start:idx].strip()
            if chunk:
                items.append(chunk)
            start = idx + 1
    tail = inner[start:].strip()
    if tail:
        items.append(tail)
    return items


def _read_js_quoted(text: str, pos: int) -> tuple[str, int] | None:
    if pos >= len(text) or text[pos] not in ('"', "'"):
        return None
    q = text[pos]
    buf: list[str] = []
    escaped = False
    for idx in range(pos + 1, len(text)):
        ch = text[idx]
        if escaped:
            buf.append("\\" + ch)
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch == q:
            return unescape_js_string("".join(buf)), idx + 1
        buf.append(ch)
    return None


def _extract_js_string_field(obj_str: str, key: str) -> str:
    pat = re.compile(rf"""(?:^|[,{{\s])["']?{re.escape(key)}["']?\s*:\s*""", re.ASCII)
    m = pat.search(obj_str)
    if not m:
        return ""
    pos = m.end()
    parts: list[str] = []
    while pos < len(obj_str):
        while pos < len(obj_str) and obj_str[pos].isspace():
            pos += 1
        tok = _read_js_quoted(obj_str, pos)
        if tok is None:
            break
        parts.append(tok[0])
        pos = tok[1]
        while pos < len(obj_str) and obj_str[pos].isspace():
            pos += 1
        if pos < len(obj_str) and obj_str[pos] == "+":
            pos += 1
            continue
        break
    return "".join(parts).strip()


def _extract_js_rows_literal(sec_str: str) -> str:
    m = re.search(r"""(?:^|[,\{\s])["']?rows["']?\s*:\s*\[""", sec_str, re.ASCII)
    if not m:
        return ""
    arr_start = m.end() - 1
    arr_end = find_matching_bracket(sec_str, arr_start, "[", "]")
    return sec_str[arr_start : arr_end + 1] if arr_end >= 0 else ""


def _parse_user_field(row_str: str) -> tuple[int | None, str]:
    m = re.search(r"""(?:^|[,\{\s])["']?user["']?\s*:\s*""", row_str, re.ASCII)
    if not m:
        return None, ""
    pos = m.end()
    while pos < len(row_str) and row_str[pos].isspace():
        pos += 1
    if pos >= len(row_str):
        return None, ""
    if row_str[pos] == "[":
        arr_end = find_matching_bracket(row_str, pos, "[", "]")
        if arr_end >= 0:
            elems = split_js_top_items(row_str[pos : arr_end + 1])
            uid: int | None = None
            uname = ""
            for el in elems:
                tok = _read_js_quoted(el.strip(), 0)
                if tok is not None:
                    if not uname:
                        uname = tok[0].strip()
                elif el.strip().isdigit():
                    uid = coerce_bounded_int(el.strip(), 0) or None
            return uid, uname[:120]
    tok = _read_js_quoted(row_str, pos)
    if tok is not None:
        return None, tok[0].strip()[:120]
    if row_str[pos] == "{":
        obj_end = find_matching_bracket(row_str, pos, "{", "}")
        if obj_end >= 0:
            sub = row_str[pos : obj_end + 1]
            m_id = re.search(r"""["']?id["']?\s*:\s*(\d+)""", sub, re.ASCII)
            uid = (coerce_bounded_int(m_id.group(1), 0) or None) if m_id else None
            uname = _extract_js_string_field(sub, "name") or _extract_js_string_field(sub, "user")
            return uid, uname[:120]
    return None, ""


def _clean_place_name(raw_place: str, coords: str) -> str:
    cleaned = _COORD_PREFIX_RE.sub("", str(raw_place or "")).strip()
    if not cleaned and raw_place and not coords:
        return collapse_ws(raw_place)[:100]
    return collapse_ws(cleaned)[:100]


def _format_ships_from_tt(tt_raw: str) -> str:
    if not tt_raw:
        return ""
    first_section = re.split(r"<hr\s*/?>", tt_raw, maxsplit=1, flags=re.IGNORECASE)[0]
    parts = [
        tag_text(BeautifulSoup(chunk, "html.parser"))
        for chunk in re.split(r"<br\s*/?>", first_section, flags=re.IGNORECASE)
    ]
    return ", ".join(p for p in parts if p)[:180]


def _parse_enemy_row(row_str: str, *, ref_now: float) -> FleetAlert:
    m_id = re.search(r"""["']?id["']?\s*:\s*(\d+)""", row_str, re.ASCII)
    row_id = (coerce_bounded_int(m_id.group(1), 0) or None) if m_id else None

    m_t = re.search(r"""["']?t["']?\s*:\s*(\d+)""", row_str, re.ASCII)
    rem_s: float | None = float(coerce_bounded_int(m_t.group(1), 0)) if m_t else None
    arrival_ts = round(ref_now + rem_s, 3) if (rem_s is not None and ref_now > 0.0) else None

    raw_a = _extract_js_string_field(row_str, "a")
    mission = normalize_alert_mission(raw_a)
    hostile = mission not in HARMLESS_ENEMY_MISSIONS

    dest_raw = _extract_js_string_field(row_str, "dest")
    start_raw = _extract_js_string_field(row_str, "start")
    target_coords = normalize_coord_triple(dest_raw, strict_bounds=False)
    origin_coords = normalize_coord_triple(start_raw, strict_bounds=False)
    target_name = _clean_place_name(dest_raw, target_coords)
    origin_name = _clean_place_name(start_raw, origin_coords)
    attacker_id, attacker = _parse_user_field(row_str)
    ships_detail = _format_ships_from_tt(_extract_js_string_field(row_str, "tt"))

    mission_lbl = _ALERT_MISSION_LABELS.get(mission, mission.title())
    dest_lbl = f"[{target_coords}]" if target_coords else (target_name or "unknown destination")
    who_lbl = f" by {attacker}" if attacker else ""
    eta_lbl = f" in {format_hms_seconds(rem_s)}" if rem_s is not None else ""
    ships_lbl = f" ({ships_detail})" if ships_detail else ""
    summary = f"Enemy {mission_lbl}{who_lbl} -> {dest_lbl}{eta_lbl}{ships_lbl}"
    if not (raw_a or target_coords or attacker or rem_s is not None or ships_detail):
        summary = "Enemy fleet activity detected (unparsable faData row)"

    return FleetAlert(
        mission=mission,
        hostile=hostile,
        summary=summary[:280],
        target_coords=target_coords,
        target_name=target_name,
        origin_coords=origin_coords,
        origin_name=origin_name,
        attacker=attacker,
        attacker_id=attacker_id,
        remaining_seconds=rem_s,
        arrival_ts=arrival_ts,
        ships_detail=ships_detail,
        row_id=row_id,
        source="fadata",
    )


def parse_home_fadata_alerts(html: str, *, ref_now: float = 0.0) -> list[FleetAlert]:
    """Defensively parse the ``enemy`` group of ``var faData`` into ``FleetAlert`` records."""
    arr_lit = extract_fadata_array_literal(html)
    if not arr_lit:
        return []
    alerts: list[FleetAlert] = []
    for sec_str in split_js_top_items(arr_lit):
        sec_type = _extract_js_string_field(sec_str, "type").strip().lower()
        sec_title = _extract_js_string_field(sec_str, "title").strip().lower()
        is_enemy = sec_type in ("enemy", "feind") or any(tok in sec_title for tok in ("enemy", "feind"))
        if not is_enemy:
            continue
        rows_lit = _extract_js_rows_literal(sec_str)
        if not rows_lit:
            if re.search(r"""["']?rows["']?\s*:\s*[^\[\],\s\}]""", sec_str, re.ASCII):
                alerts.append(_parse_enemy_row(sec_str, ref_now=ref_now))
            continue
        for row_str in split_js_top_items(rows_lit):
            if not row_str.strip():
                continue
            alerts.append(_parse_enemy_row(row_str, ref_now=ref_now))
    return alerts


def build_tutorial_escape_capture(
    home_html: str,
    tutorial: TutorialStatus | None,
    *,
    origin_coords: str = "",
    soup: BeautifulSoup | None = None,
) -> dict[str, object] | None:
    """Capture redacted `internalHome` HTML and `var faData` while the tutorial escape step is open."""
    if not isinstance(home_html, str) or not home_html.strip() or tutorial is None or tutorial.can_complete:
        return None
    escape_open = any(
        (not t.completed) and any(tok in str(t.description or "").lower() for tok in ("escape", "flucht", "fleetsave"))
        for t in (tutorial.tasks or ())
    )
    div_txt = ""
    if not escape_open:
        eff_soup = BeautifulSoup(home_html, "html.parser") if soup is None else soup
        tut_div = eff_soup.find(id="tutorial.text")
        if isinstance(tut_div, Tag):
            div_txt = collapse_ws(tag_text(tut_div))
            if any(tok in div_txt.lower() for tok in ("escape", "flucht", "fleetsave")):
                escape_open = True
    if not escape_open:
        return None
    fadata_raw = extract_fadata_raw_js(home_html)
    task_txt = "; ".join(str(t.description or "") for t in (tutorial.tasks or ()) if t.description) or div_txt
    return {
        "step": int(tutorial.step),
        "total_steps": int(tutorial.total_steps),
        "origin_coords": str(origin_coords or ""),
        "task_text": redact_text(task_txt)[:240],
        "tasks": [str(t.description or "") for t in (tutorial.tasks or ())],
        "fadata_js": redact_text(fadata_raw),
        "home_html": redact_text(home_html),
    }
