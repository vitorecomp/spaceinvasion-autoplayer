"""Pure HTML parser for the SpaceInvasion Classic Synth network (`action=internalSynth`).

Extracts `nodes`, `items`, `skills`, `points`, and `res` from the inline `SI_TPL.synth = { ... }`
JavaScript literal. Returns `None` on odd or missing data without raising exceptions.
"""

from __future__ import annotations

from collections.abc import Mapping
import json
import math
import re

from backend.core.synth import (
    SynthItem,
    SynthNode,
    SynthPoints,
    SynthSkill,
    SynthState,
)

_SYNTH_ASSIGN_RE = re.compile(r"\bSI_TPL\.synth\s*=\s*\{", re.ASCII)
_TARGET_KEYS: frozenset[str] = frozenset({"nodes", "items", "skills", "points", "res"})
_IDENT_CHAR_RE = re.compile(r"[A-Za-z0-9_$]", re.ASCII)
_JSON_DECODER = json.JSONDecoder()


def _skip_js_string(text: str, start: int) -> int | None:
    """Advance past a single- or double-quoted JS string starting at `start`."""
    quote = text[start]
    i = start + 1
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == quote:
            return i + 1
        i += 1
    return None


def _extract_balanced_braces(text: str, open_idx: int) -> str | None:
    """Return the `{ ... }` slice starting at `open_idx`, respecting JS string quotes."""
    n = len(text)
    if open_idx < 0 or open_idx >= n or text[open_idx] != "{":
        return None
    depth = 0
    i = open_idx
    while i < n:
        ch = text[i]
        if ch in ("'", '"'):
            nxt = _skip_js_string(text, i)
            if nxt is None:
                return None
            i = nxt
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[open_idx : i + 1]
        i += 1
    return None


def _skip_js_value(text: str, pos: int) -> int | None:
    """Skip one JS expression value up to the next top-level `,` or `}`."""
    n = len(text)
    depth = 0
    i = pos
    while i < n:
        ch = text[i]
        if ch in ("'", '"'):
            nxt = _skip_js_string(text, i)
            if nxt is None:
                return None
            i = nxt
            continue
        if ch in "{[(":
            depth += 1
        elif ch in "}])":
            if depth == 0:
                return i
            depth -= 1
        elif ch == "," and depth == 0:
            return i
        i += 1
    return None


def _read_js_key(text: str, pos: int) -> tuple[str, int] | None:
    """Read an identifier or quoted key at `pos`, returning `(key, next_pos)`."""
    n = len(text)
    if pos >= n:
        return None
    ch = text[pos]
    if ch in ("'", '"'):
        end = _skip_js_string(text, pos)
        if end is None:
            return None
        return text[pos + 1 : end - 1], end
    start = pos
    while pos < n and _IDENT_CHAR_RE.match(text[pos]) is not None:
        pos += 1
    if pos == start:
        return None
    return text[start:pos], pos


def _extract_synth_blocks(obj_src: str) -> dict[str, object] | None:
    """Scan top-level `SI_TPL.synth` keys and JSON-decode `nodes`, `items`, `skills`, `points`, `res`."""
    n = len(obj_src)
    if n < 2 or obj_src[0] != "{" or obj_src[-1] != "}":
        return None
    out: dict[str, object] = {}
    i = 1
    limit = n - 1
    while i < limit:
        while i < limit and obj_src[i] in " \t\r\n,":
            i += 1
        if i >= limit:
            break
        key_res = _read_js_key(obj_src, i)
        if key_res is None:
            return None
        key, i = key_res
        while i < limit and obj_src[i] in " \t\r\n":
            i += 1
        if i >= limit or obj_src[i] != ":":
            return None
        i += 1
        while i < limit and obj_src[i] in " \t\r\n":
            i += 1
        if i >= limit:
            return None
        if key in _TARGET_KEYS:
            try:
                val, end_pos = _JSON_DECODER.raw_decode(obj_src, i)
            except (json.JSONDecodeError, ValueError, RecursionError):
                return None
            out[key] = val
            i = end_pos
        else:
            nxt = _skip_js_value(obj_src, i)
            if nxt is None:
                return None
            i = nxt
    return out


def _strict_int(raw: object) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float):
        return int(raw) if (math.isfinite(raw) and raw.is_integer()) else None
    if isinstance(raw, str):
        s = raw.strip()
        if s and s.isascii():
            neg = s.startswith("-")
            digits = s[1:] if neg else s
            if digits.isdigit() and len(digits) <= 18:
                return int(s)
    return None


def _strict_float(raw: object) -> float | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if math.isfinite(val) else None
    if isinstance(raw, str):
        s = raw.strip()
        if not s or not s.isascii():
            return None
        try:
            val = float(s)
        except ValueError:
            return None
        return val if math.isfinite(val) else None
    return None


def _parse_int_list(raw: object) -> tuple[int, ...] | None:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        return None
    out: list[int] = []
    for item in raw:
        iv = _strict_int(item)
        if iv is None:
            return None
        out.append(iv)
    return tuple(out)


def _parse_nodes(raw: object) -> tuple[tuple[SynthNode, ...], int] | None:
    if not isinstance(raw, list) or not raw:
        return None
    nodes: list[SynthNode] = []
    seen_ids: set[int] = set()
    root_id: int | None = None
    for entry in raw:
        if not isinstance(entry, Mapping):
            return None
        nid = _strict_int(entry.get("id"))
        name = entry.get("name")
        if nid is None or nid < 0 or nid in seen_ids or not isinstance(name, str) or not name.strip():
            return None
        parents = _parse_int_list(entry.get("parent"))
        children = _parse_int_list(entry.get("children"))
        raw_grade = entry.get("grade", 0)
        grade = _strict_int(raw_grade)
        if parents is None or children is None or grade is None or grade < 0:
            return None
        seen_ids.add(nid)
        clean_name = name.strip()
        if root_id is None and clean_name.lower() == "root":
            root_id = nid
        nodes.append(SynthNode(id=nid, name=clean_name, parent=parents, children=children, grade=grade))
    if root_id is None:
        root_id = 0 if 0 in seen_ids else None
    if root_id is None:
        return None
    return tuple(nodes), root_id


def _parse_items(raw: object) -> dict[str, SynthItem] | None:
    if not isinstance(raw, Mapping):
        return None
    items: dict[str, SynthItem] = {}
    for key, val in raw.items():
        if not isinstance(key, str) or not key.strip() or not isinstance(val, Mapping):
            return None
        descr_raw = val.get("descr", "")
        cat_raw = val.get("category", "")
        if not isinstance(descr_raw, str) or not isinstance(cat_raw, str):
            return None
        upg_raw = val.get("upgrade")
        upg_map: dict[str, float] = {}
        if upg_raw is not None:
            if not isinstance(upg_raw, Mapping):
                return None
            for tk, tv in upg_raw.items():
                fv = _strict_float(tv)
                if not isinstance(tk, str) or fv is None:
                    return None
                upg_map[tk] = fv
        rule_raw = val.get("rule")
        if rule_raw is not None and not isinstance(rule_raw, Mapping):
            return None
        items[key.strip()] = SynthItem(
            name=key.strip(),
            descr=descr_raw,
            category=cat_raw,
            upgrade=upg_map,
            rule=dict(rule_raw) if isinstance(rule_raw, Mapping) else {},
        )
    return items


def _parse_skills(raw: object) -> tuple[SynthSkill, ...] | None:
    if not isinstance(raw, list):
        return None
    skills: list[SynthSkill] = []
    for row in raw:
        if not isinstance(row, list) or len(row) < 2:
            return None
        nid = _strict_int(row[0])
        is_on_raw = row[1]
        if isinstance(is_on_raw, bool):
            is_on = is_on_raw
        else:
            is_on_int = _strict_int(is_on_raw)
            if is_on_int not in (0, 1):
                return None
            is_on = is_on_int == 1
        grade = _strict_int(row[2]) if len(row) >= 3 and row[2] is not None else 0
        if nid is None or nid < 0 or grade is None or grade < 0 or grade > 5:
            return None
        skills.append(SynthSkill(node_id=nid, is_on=is_on, grade=grade))
    return tuple(skills)


def _parse_points(raw: object) -> SynthPoints | None:
    if not isinstance(raw, Mapping):
        return None
    pts = _strict_int(raw.get("points"))
    used = _strict_int(raw.get("used"))
    free = _strict_int(raw.get("free"))
    # `free` goes negative when points are taken away (e.g. an Assistant pack ends): the game keeps the
    # nodes saved and switches off the newest ones. Keep the sign; totals must be non-negative and a
    # negative `free` must be exactly the shortfall `points - used`.
    if pts is None or used is None or free is None or pts < 0 or used < 0:
        return None
    if free < 0 and free != pts - used:
        return None
    deleted_raw = raw.get("deleted", False)
    if not isinstance(deleted_raw, bool):
        return None
    del_left = _strict_int(raw.get("deleteLeft", 0))
    if del_left is None or del_left < 0:
        return None
    extras: dict[str, int] = {}
    for field_key in ("premium", "vacation", "virulent", "array", "synth"):
        fv = _strict_int(raw.get(field_key, 0))
        extras[field_key] = max(0, fv) if fv is not None else 0
    return SynthPoints(
        points=pts,
        used=used,
        free=free,
        deleted=deleted_raw,
        delete_left=del_left,
        premium=extras["premium"],
        vacation=extras["vacation"],
        virulent=extras["virulent"],
        array=extras["array"],
        synth=extras["synth"],
    )


def _parse_energy(raw: object) -> int | None:
    if not isinstance(raw, list) or not raw:
        return None
    val = _strict_int(raw[0])
    if val is None or val < 0:
        return None
    return val


def parse_synth_page(html: object) -> SynthState | None:
    """Parse `SI_TPL.synth` from `action=internalSynth` HTML into a typed `SynthState`.

    Returns `None` for missing, truncated, or malformed data; never raises.
    """
    if not isinstance(html, str) or "SI_TPL.synth" not in html:
        return None
    match = _SYNTH_ASSIGN_RE.search(html)
    if match is None:
        return None
    obj_src = _extract_balanced_braces(html, match.end() - 1)
    if obj_src is None:
        return None
    blocks = _extract_synth_blocks(obj_src)
    if blocks is None or not _TARGET_KEYS.issubset(blocks.keys()):
        return None
    nodes_res = _parse_nodes(blocks["nodes"])
    items = _parse_items(blocks["items"])
    skills = _parse_skills(blocks["skills"])
    points = _parse_points(blocks["points"])
    energy = _parse_energy(blocks["res"])
    if nodes_res is None or items is None or skills is None or points is None or energy is None:
        return None
    nodes, root_id = nodes_res
    return SynthState(
        nodes=nodes,
        items=items,
        skills=skills,
        points=points,
        energy=energy,
        root_id=root_id,
    )


__all__ = [
    "SynthItem",
    "SynthNode",
    "SynthPoints",
    "SynthSkill",
    "SynthState",
    "parse_synth_page",
]
