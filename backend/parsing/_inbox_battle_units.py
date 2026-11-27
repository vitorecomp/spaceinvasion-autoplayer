"""Battle-report lost unit (ship/defense) parsing helpers for ``_inbox_battle_details``."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import re

from bs4 import BeautifulSoup, Tag

from backend.core import catalog as game_data
from backend.core.coercion import parse_game_int
from backend.parsing._common import tag_text
from backend.parsing._spy_aliases import (
    _GERMAN_DEFENSE_ALIASES,
    _GERMAN_SHIP_ALIASES,
    parse_embedded_unit_val,
)
from backend.parsing.models import DEFENSE_SLUG_BY_KEY, SHIP_SLUG_BY_KEY

_LOSS_MARKER_RE = re.compile(
    r"\b(?:lost|losses|destroyed|verloren|verluste|zerstört|zerstoert)\b",
    re.IGNORECASE,
)
_SECTION_ATT_RE = re.compile(r"\b(?:Attacker|Angreifer)\b", re.IGNORECASE)
_SECTION_DEF_RE = re.compile(r"\b(?:Defender|Our|Verteidiger|Eigene)\b", re.IGNORECASE)


def _build_unit_alias_table() -> tuple[tuple[str, str, str], ...]:
    """Return sorted `(alias_lower, category, unit_key)` longest-first for deterministic matching."""
    seen: dict[str, tuple[str, str]] = {}

    def _reg(alias: str, cat: str, key: str) -> None:
        clean = " ".join(alias.strip().lower().split())
        if clean and clean not in seen:
            seen[clean] = (cat, key)

    for skey, slug in SHIP_SLUG_BY_KEY.items():
        _reg(skey, "ship", skey)
        _reg(slug, "ship", skey)
        _reg(slug.replace("-", " "), "ship", skey)
        info = game_data.SHIPS.get(slug)
        if isinstance(info, Mapping) and info.get("name"):
            nm = str(info["name"])
            _reg(nm, "ship", skey)
            _reg(nm + "s", "ship", skey)
        for de_nm in _GERMAN_SHIP_ALIASES.get(skey, ()):
            _reg(de_nm, "ship", skey)

    for dkey, slug in DEFENSE_SLUG_BY_KEY.items():
        _reg(dkey, "defense", dkey)
        _reg(slug, "defense", dkey)
        _reg(slug.replace("-", " "), "defense", dkey)
        info = game_data.DEFENSES.get(slug)
        if isinstance(info, Mapping) and info.get("name"):
            nm = str(info["name"])
            _reg(nm, "defense", dkey)
            _reg(nm + "s", "defense", dkey)
        for de_nm in _GERMAN_DEFENSE_ALIASES.get(dkey, ()):
            _reg(de_nm, "defense", dkey)
    _reg("laser turret", "defense", "d2")
    _reg("laser turrets", "defense", "d2")

    entries = [(alias, cat, key) for alias, (cat, key) in seen.items()]
    entries.sort(key=lambda item: (-len(item[0]), item[0]))
    return tuple(entries)


_UNIT_ALIASES: tuple[tuple[str, str, str], ...] = _build_unit_alias_table()
_ALIAS_TO_KIND: dict[str, tuple[str, str]] = {alias: (cat, key) for alias, cat, key in _UNIT_ALIASES}


def resolve_battle_unit_key(raw_label: object) -> tuple[str, str] | None:
    """Resolve a ship/defense label or key (`s1`/`Small transport`/`d2`) to `(kind, canonical_key)`."""
    clean = " ".join(str(raw_label or "").strip().lower().split())
    if not clean:
        return None
    if clean in _ALIAS_TO_KIND:
        return _ALIAS_TO_KIND[clean]
    if clean.endswith("s") and clean[:-1] in _ALIAS_TO_KIND:
        return _ALIAS_TO_KIND[clean[:-1]]
    for alias, cat, key in _UNIT_ALIASES:
        if len(alias) >= 4 and re.search(rf"\b{re.escape(alias)}\b", clean, re.IGNORECASE):
            return cat, key
    return None


def _add_unit_count(ships_out: dict[str, int], def_out: dict[str, int], raw_label: object, val: int) -> None:
    if val <= 0:
        return
    resolved = resolve_battle_unit_key(raw_label)
    if resolved is None:
        return
    kind, key = resolved
    target = ships_out if kind == "ship" else def_out
    target[key] = max(0, target.get(key, 0) + int(val))


def _extract_json_side_units(
    side_obj: Mapping[object, object], ships_out: dict[str, int], def_out: dict[str, int]
) -> None:
    for container_key in ("lost_ships", "ships_lost", "lost_defense", "defense_lost", "units_lost", "losses"):
        raw = side_obj.get(container_key)
        if isinstance(raw, Mapping):
            for k, v in raw.items():
                _add_unit_count(ships_out, def_out, k, parse_embedded_unit_val(v))
        elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            for item in raw:
                if isinstance(item, Mapping):
                    ukey = item.get("key") or item.get("slug") or item.get("name") or item.get("unit")
                    _add_unit_count(
                        ships_out,
                        def_out,
                        ukey,
                        parse_embedded_unit_val(item.get("lost", item.get("count", item.get("v")))),
                    )

    for container_key in ("ships", "defense"):
        raw = side_obj.get(container_key)
        if not isinstance(raw, Mapping):
            continue
        for k, entry in raw.items():
            if not isinstance(entry, Mapping):
                continue
            if entry.get("lost") is not None or entry.get("destroyed") is not None:
                val = parse_embedded_unit_val(entry.get("lost", entry.get("destroyed")))
                _add_unit_count(ships_out, def_out, k, val)
            elif entry.get("start") is not None and entry.get("end") is not None:
                diff = parse_embedded_unit_val(entry.get("start")) - parse_embedded_unit_val(entry.get("end"))
                _add_unit_count(ships_out, def_out, k, max(0, diff))


def _extract_text_losses_in_segment(segment: str, ships_out: dict[str, int], def_out: dict[str, int]) -> None:
    if not segment or not _LOSS_MARKER_RE.search(segment):
        return
    for alias, cat, key in _UNIT_ALIASES:
        if len(alias) < 4:
            continue
        rx_after = re.compile(
            rf"\b{re.escape(alias)}\b\s*(?::|-|=|\()\s*(?:-|\blost\b\s*:?)?\s*([0-9][0-9.]*)", re.IGNORECASE
        )
        rx_before = re.compile(rf"([0-9][0-9.]*)\s*(?:x|×)?\s*\b{re.escape(alias)}\b", re.IGNORECASE)
        qty = 0
        m1 = rx_after.search(segment)
        if m1:
            qty = parse_game_int(m1.group(1))
        else:
            m2 = rx_before.search(segment)
            if m2:
                qty = parse_game_int(m2.group(1))
        if qty > 0:
            target = ships_out if cat == "ship" else def_out
            if key not in target:
                target[key] = qty


def _extract_table_losses(block_html: str) -> tuple[dict[str, int], dict[str, int], dict[str, int], dict[str, int]]:
    d_ships: dict[str, int] = {}
    d_def: dict[str, int] = {}
    a_ships: dict[str, int] = {}
    a_def: dict[str, int] = {}
    if "<tr" not in block_html.lower() and "<table" not in block_html.lower():
        return d_ships, d_def, a_ships, a_def
    soup = BeautifulSoup(block_html, "html.parser")
    current_side = ""
    lost_col: int | None = None
    start_col: int | None = None
    end_col: int | None = None
    for tag in soup.find_all(["h1", "h2", "h3", "h4", "th", "tr", "div"]):
        if not isinstance(tag, Tag):
            continue
        if tag.name in ("h1", "h2", "h3", "h4", "div"):
            cls_s = " ".join(str(c).lower() for c in (tag.get("class") or ()))
            if "bsum__side--d" in cls_s:
                current_side = "defender"
                continue
            if "bsum__side--a" in cls_s:
                current_side = "attacker"
                continue
            txt_s = tag_text(tag)
            if len(txt_s) <= 80:
                if _SECTION_DEF_RE.search(txt_s) and not _SECTION_ATT_RE.search(txt_s):
                    current_side = "defender"
                elif _SECTION_ATT_RE.search(txt_s) and not _SECTION_DEF_RE.search(txt_s):
                    current_side = "attacker"
            continue
        if tag.name != "tr":
            continue
        cells = tag.find_all(["th", "td"], recursive=False)
        if not cells:
            continue
        cell_txts = [tag_text(c).strip() for c in cells]
        low_row = " | ".join(cell_txts).lower()
        if all(c.name == "th" for c in cells) or (
            resolve_battle_unit_key(cell_txts[0]) is None
            and any(tok in low_row for tok in ("lost", "verloren", "destroyed", "zerstört", "remaining", "start"))
        ):
            if _SECTION_DEF_RE.search(low_row) and not _SECTION_ATT_RE.search(low_row):
                current_side = "defender"
            elif _SECTION_ATT_RE.search(low_row) and not _SECTION_DEF_RE.search(low_row):
                current_side = "attacker"
            lost_col = start_col = end_col = None
            for idx, htxt in enumerate(cell_txts):
                hl = htxt.lower()
                if any(tok in hl for tok in ("lost", "verloren", "destroyed", "zerstört", "zerstoert")):
                    lost_col = idx
                elif any(tok in hl for tok in ("start", "before", "anzahl", "total")):
                    start_col = idx
                elif any(tok in hl for tok in ("end", "after", "rest", "remaining", "survived")):
                    end_col = idx
            continue
        resolved = resolve_battle_unit_key(cell_txts[0])
        if resolved is None or current_side not in ("attacker", "defender"):
            continue
        qty = 0
        if lost_col is not None and lost_col < len(cell_txts):
            qty = parse_game_int(cell_txts[lost_col])
        elif start_col is not None and end_col is not None and max(start_col, end_col) < len(cell_txts):
            qty = max(0, parse_game_int(cell_txts[start_col]) - parse_game_int(cell_txts[end_col]))
        elif len(cell_txts) >= 2 and any(_LOSS_MARKER_RE.search(ct) for ct in cell_txts[1:]):
            for ct in cell_txts[1:]:
                if _LOSS_MARKER_RE.search(ct):
                    m_q = re.search(r"([0-9][0-9.]*)", ct)
                    if m_q:
                        qty = parse_game_int(m_q.group(1))
                        break
        if qty > 0:
            if current_side == "defender":
                _add_unit_count(d_ships, d_def, resolved[1], qty)
            else:
                _add_unit_count(a_ships, a_def, resolved[1], qty)
    return d_ships, d_def, a_ships, a_def


def extract_battle_unit_losses_and_self_flags(
    block_html: str,
    body_for_parse: str,
    bj: Mapping[object, object] | None = None,
) -> dict[str, object]:
    """Extract lost ship/defense unit counts and side ownership flags."""
    def_ships: dict[str, int] = {}
    def_defense: dict[str, int] = {}
    att_ships: dict[str, int] = {}
    att_defense: dict[str, int] = {}
    att_self = False
    def_self = False

    if isinstance(bj, Mapping) and bj.get("ok"):
        att_obj = bj.get("attacker")
        def_obj = bj.get("defender")
        if isinstance(att_obj, Mapping):
            att_self = bool(att_obj.get("self"))
            _extract_json_side_units(att_obj, att_ships, att_defense)
        if isinstance(def_obj, Mapping):
            def_self = bool(def_obj.get("self"))
            _extract_json_side_units(def_obj, def_ships, def_defense)

    td_s, td_d, ta_s, ta_d = _extract_table_losses(block_html)
    for k, v in td_s.items():
        def_ships.setdefault(k, v)
    for k, v in td_d.items():
        def_defense.setdefault(k, v)
    for k, v in ta_s.items():
        att_ships.setdefault(k, v)
    for k, v in ta_d.items():
        att_defense.setdefault(k, v)

    # Extract explicit side-labeled loss clauses from plain text only when HTML tables didn't populate that side.
    if not (td_s or td_d):
        def_clause_re = re.compile(
            r"(?:\bDefender\b|\bVerteidiger\b|\bOur\b|\bEigene\b)[^\n;.]{0,40}?"
            r"(?:losses|lost|destroyed|verluste|verloren|zerstört|zerstoert)\s*:?\s*"
            r"(.+?)(?=(?:\bAttacker\b|\bAngreifer\b|\bPlundered\b|\bErbeutet\b|\bDebris\b|\bLoot\b|\n|\||$))",
            re.IGNORECASE,
        )
        for m_dc in def_clause_re.finditer(body_for_parse):
            _extract_text_losses_in_segment(f"lost: {m_dc.group(1)}", def_ships, def_defense)

    if not (ta_s or ta_d):
        att_clause_re = re.compile(
            r"(?:\bAttacker\b|\bAngreifer\b)[^\n;.]{0,40}?"
            r"(?:losses|lost|destroyed|verluste|verloren|zerstört|zerstoert)\s*:?\s*"
            r"(.+?)(?=(?:\bDefender\b|\bVerteidiger\b|\bOur\b|\bEigene\b|\bPlundered\b|\bErbeutet\b|\bDebris\b|\bLoot\b|\n|\||$))",
            re.IGNORECASE,
        )
        for m_ac in att_clause_re.finditer(body_for_parse):
            _extract_text_losses_in_segment(f"lost: {m_ac.group(1)}", att_ships, att_defense)

    return {
        "attacker_self": att_self,
        "defender_self": def_self,
        "defender_lost_ships": def_ships,
        "defender_lost_defense": def_defense,
        "attacker_lost_ships": att_ships,
        "attacker_lost_defense": att_defense,
    }


__all__ = [
    "extract_battle_unit_losses_and_self_flags",
    "resolve_battle_unit_key",
]
