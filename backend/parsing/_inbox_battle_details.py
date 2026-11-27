"""Detailed battle-report name/coords/loot-unknown parsing and strict defender-role classification."""

from __future__ import annotations

from collections.abc import Collection, Mapping
import html as html_lib
import json
import re

from backend.core.coords import normalize_coord_triple
from backend.parsing._common import SPY_BRACKETED_COORDS_RE
from backend.parsing._inbox_battle_units import (
    extract_battle_unit_losses_and_self_flags,
    resolve_battle_unit_key,
)
from backend.parsing.models import InboxMessage

_SUBJECT_COORDS_RE = re.compile(
    r"(?:Battle|Combat|Kampf|Schlacht)[^\n\[\]]{0,40}\[(\d{1,2}:\d{1,3}:\d{1,2})\]",
    re.IGNORECASE | re.ASCII,
)
_AGAINST_RE = re.compile(
    r"\b(?:Attacker|Angreifer)\s+([^\[\]\n]+?)\s*\[(\d{1,2}:\d{1,3}:\d{1,2})\]\s+"
    r"(?:against|vs\.?|gegen)\s+(?:Defender|Verteidiger)\s+([^\[\]\n.]+?)\s*\[(\d{1,2}:\d{1,3}:\d{1,2})\]",
    re.IGNORECASE,
)
_SIDE_INLINE_RE: dict[str, re.Pattern[str]] = {
    "attacker": re.compile(
        r"\b(?:Attacker|Angreifer)\s*:\s*([^|\n()\[\]]+?)(?:\s*\[(\d{1,2}:\d{1,3}:\d{1,2})\])?"
        r"(?=\s*(?:\(|\[|\||,|;|\.|\bDefender\b|\bVerteidiger\b|\bPlundered\b|\bErbeutet\b|\bLoot|\bRound|\bWinner\b|\bLost\b|$))",
        re.IGNORECASE,
    ),
    "defender": re.compile(
        r"\b(?:Defender|Verteidiger)\s*:\s*([^|\n()\[\]]+?)(?:\s*\[(\d{1,2}:\d{1,3}:\d{1,2})\])?"
        r"(?=\s*(?:\(|\[|\||,|;|\.|\bAttacker\b|\bAngreifer\b|\bPlundered\b|\bErbeutet\b|\bLoot|\bRound|\bWinner\b|\bLost\b|\bDestroyed\b|$))",
        re.IGNORECASE,
    ),
}
_AGAINST_NO_COORDS_RE = re.compile(
    r"\b(?:Attacker|Angreifer)\s+([A-Za-z0-9_.\- ]{1,48}?)\s+"
    r"(?:against|vs\.?|gegen)\s+(?:Defender|Verteidiger)\s+([A-Za-z0-9_.\- ]{1,48}?)(?=\s*(?:\.|,|;|$|\n))",
    re.IGNORECASE,
)
_LOOT_TOKEN_RE = re.compile(r"\b(?:plundered|plunder|erbeutet|beute|looted|loot|stolen)\b", re.IGNORECASE | re.ASCII)
_ZERO_LOOT_RE = re.compile(
    r"(?:(?:plundered|plunder|erbeutet|beute|looted|loot|stolen)[^.\n]{0,40}\b0\b|"
    r"\b(?:no\s+(?:loot|resources\s+plundered)|nothing\s+plundered|nichts\s+erbeutet)\b)",
    re.IGNORECASE | re.ASCII,
)
_UNKNOWN_LOOT_RE = re.compile(
    r"(?:plundered|plunder|erbeutet|beute|looted|loot|stolen)[^.\n]{0,40}(?:\?\?\?|\bunknown\b|\bn/a\b|\bunparseable\b)",
    re.IGNORECASE | re.ASCII,
)


def extract_battle_names_and_coords(
    block_html: str,
    body_for_parse: str,
    fallback_coords: str,
) -> tuple[str, str, str, str, str]:
    """Return `(target_coords, attacker_name, defender_name, attacker_coords, defender_coords)`."""
    _ = block_html
    att_name, def_name, att_coords, def_coords = "", "", "", ""
    m_ag = _AGAINST_RE.search(body_for_parse)
    if m_ag:
        att_name = m_ag.group(1).strip(" :|-")[:120]
        att_coords = normalize_coord_triple(m_ag.group(2))
        def_name = m_ag.group(3).strip(" :|-")[:120]
        def_coords = normalize_coord_triple(m_ag.group(4))
    else:
        m_nc = _AGAINST_NO_COORDS_RE.search(body_for_parse)
        if m_nc:
            att_name = m_nc.group(1).strip(" :|-")[:120]
            def_name = m_nc.group(2).strip(" :|-")[:120]

    for side, pat in _SIDE_INLINE_RE.items():
        m_s = pat.search(body_for_parse)
        if not m_s:
            continue
        nm = m_s.group(1).strip(" :|-")[:120]
        crd = normalize_coord_triple(m_s.group(2) or "") if m_s.group(2) else ""
        if side == "attacker":
            if nm and not att_name:
                att_name = nm
            if crd and not att_coords:
                att_coords = crd
        else:
            if nm and not def_name:
                def_name = nm
            if crd and not def_coords:
                def_coords = crd

    m_subj = _SUBJECT_COORDS_RE.search(body_for_parse)
    subj_coords = normalize_coord_triple(m_subj.group(1)) if m_subj else ""
    target_coords = def_coords or subj_coords or normalize_coord_triple(fallback_coords)
    if not target_coords:
        for m_br in SPY_BRACKETED_COORDS_RE.finditer(body_for_parse):
            cand = normalize_coord_triple(f"{m_br.group(1)}:{m_br.group(2)}:{m_br.group(3)}")
            if cand and cand != att_coords:
                target_coords = cand
                break
    return target_coords, att_name, def_name, att_coords, def_coords


def detect_battle_loot_unknown(
    body_for_parse: str,
    *,
    outcome: str,
    loot_dict: Mapping[str, int],
    loot_spice_eq: float,
    bj: Mapping[object, object] | None,
    has_bsum_dom: bool,
    json_parse_error: bool,
) -> bool:
    """Return True when stolen resource amounts could not be parsed cleanly from the report."""
    if _UNKNOWN_LOOT_RE.search(body_for_parse):
        return True
    if any(int(v) > 0 for v in loot_dict.values()) or float(loot_spice_eq) > 0.0:
        return False
    if isinstance(bj, Mapping) and bj.get("ok") and ("stolen" in bj or "stolenSpice" in bj):
        return False
    if outcome in ("loss", "draw"):
        return False
    if _ZERO_LOOT_RE.search(body_for_parse):
        return False
    if has_bsum_dom and not json_parse_error:
        return False
    if json_parse_error:
        return True
    # Attacker win without structured loot / zero-loot token, or stub with no parsed outcome/loot.
    if _LOOT_TOKEN_RE.search(body_for_parse):
        return not bool(re.search(r"\b0\b", body_for_parse))
    return True


def _parse_raw_battle_json(html_text: str) -> Mapping[object, object] | None:
    if not html_text:
        return None
    m_bj = re.search(r"data-battle-json\s*=\s*(['\"])(.*?)\1", html_text, re.IGNORECASE | re.DOTALL)
    if not m_bj:
        return None
    try:
        loaded = json.loads(html_lib.unescape(m_bj.group(2)))
    except (ValueError, TypeError):
        return None
    return loaded if isinstance(loaded, Mapping) else None


def classify_battle_report_defender_role(
    msg: InboxMessage,
    *,
    own_coords: Collection[str],
    own_nick: str,
    raw_html: str = "",
) -> tuple[bool, str]:
    """Return `(is_own_defense, defense_coords)` rejecting our own raids unconditionally."""
    if msg.category != "battle_report":
        return False, ""
    nick_low = str(own_nick or "").strip().lower()
    excl = {nc for c in own_coords if (nc := normalize_coord_triple(c))}
    parsed = msg.parsed_data if isinstance(msg.parsed_data, Mapping) else {}
    body_blob = f"{msg.subject} {msg.body_text}"
    t_crd, ext_att, ext_def, ext_att_c, ext_def_c = extract_battle_names_and_coords(
        raw_html or msg.raw_html or "",
        body_blob,
        msg.coords or "",
    )
    att_name = str(parsed.get("attacker") or ext_att or "").strip().lower()
    def_name = str(parsed.get("defender") or ext_def or "").strip().lower()
    att_self = bool(parsed.get("attacker_self"))
    def_self = bool(parsed.get("defender_self"))
    bj = _parse_raw_battle_json(raw_html or msg.raw_html or "")
    if isinstance(bj, Mapping) and bj.get("ok"):
        att_obj = bj.get("attacker")
        def_obj = bj.get("defender")
        if isinstance(att_obj, Mapping):
            att_self = att_self or bool(att_obj.get("self"))
            if not att_name and att_obj.get("name"):
                att_name = str(att_obj.get("name")).strip().lower()
        if isinstance(def_obj, Mapping):
            def_self = def_self or bool(def_obj.get("self"))
            if not def_name and def_obj.get("name"):
                def_name = str(def_obj.get("name")).strip().lower()

    # Strict own-raid veto: if we are attacker (and not defender), or another named player is defender -> NEVER defense.
    if att_self and not def_self:
        return False, ""
    if nick_low:
        if att_name == nick_low and def_name != nick_low:
            return False, ""
        if def_name and def_name != nick_low:
            return False, ""

    att_coords = normalize_coord_triple(str(parsed.get("attacker_coords") or ext_att_c or ""))
    cand_coords = [
        normalize_coord_triple(str(parsed.get("defender_coords") or "")),
        normalize_coord_triple(ext_def_c),
        normalize_coord_triple(msg.coords or ""),
        normalize_coord_triple(str(parsed.get("coords") or "")),
        normalize_coord_triple(t_crd),
    ]
    def_coords = ""
    if excl:
        for cand in cand_coords:
            if cand and cand in excl and (cand != att_coords or cand == normalize_coord_triple(ext_def_c)):
                def_coords = cand
                break
        if not def_coords:
            for m_br in SPY_BRACKETED_COORDS_RE.finditer(body_blob):
                cand = normalize_coord_triple(f"{m_br.group(1)}:{m_br.group(2)}:{m_br.group(3)}")
                if cand in excl and cand != att_coords:
                    def_coords = cand
                    break
    if not def_coords:
        def_coords = next((c for c in cand_coords if c), "")

    is_def = bool(def_self or (nick_low and def_name == nick_low) or (def_coords and def_coords in excl))
    return (True, def_coords) if is_def else (False, "")


__all__ = [
    "classify_battle_report_defender_role",
    "detect_battle_loot_unknown",
    "extract_battle_names_and_coords",
    "extract_battle_unit_losses_and_self_flags",
    "resolve_battle_unit_key",
]
