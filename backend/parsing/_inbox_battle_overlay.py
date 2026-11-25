"""Rendered `#battle-overlay` DOM parser for SpaceInvasion's native `battleSummary.js` hover card."""

from __future__ import annotations

import re

from bs4 import BeautifulSoup, Tag

from backend.core.coercion import parse_game_int
from backend.parsing._common import attr_str, tag_text

BattleFields = tuple[int, str, str, str, int, int, dict[str, int], float, int, int]

_BSUM_RES_KEY_BY_LABEL: tuple[tuple[str, str], ...] = (
    ("pig iron", "pig_iron"),
    ("roheisen", "pig_iron"),
    ("pigiron", "pig_iron"),
    ("metal", "metal"),
    ("metall", "metal"),
    ("kryptonite", "kryptonite"),
    ("kryptonit", "kryptonite"),
    ("spice", "spice"),
)


def _spice_eq_from_loot(loot: dict[str, int]) -> float:
    return round(
        loot.get("pig_iron", 0) / 10.0
        + loot.get("metal", 0) / 10.0
        + loot.get("kryptonite", 0) / 5.0
        + float(loot.get("spice", 0)),
        2,
    )


def _bsum_res_key_from_span(span: Tag) -> str | None:
    img = span.find("img")
    blob_parts = [tag_text(span)]
    if isinstance(img, Tag):
        blob_parts.extend([attr_str(img, "alt"), attr_str(img, "title"), attr_str(img, "src")])
    blob = " ".join(blob_parts).lower()
    for token, key in _BSUM_RES_KEY_BY_LABEL:
        if token in blob:
            return key
    return None


def _parse_bsum_resource_row(row_el: Tag) -> tuple[dict[str, int], int]:
    vals = {"pig_iron": 0, "metal": 0, "kryptonite": 0, "spice": 0}
    spice_eq = 0
    spans = [s for s in row_el.select(".bsum__res") if isinstance(s, Tag)]
    for span in spans:
        b_tag = span.find("b")
        num = parse_game_int(tag_text(b_tag) if isinstance(b_tag, Tag) else tag_text(span))
        if "bsum__res--spice" in (span.get("class") or ()):
            spice_eq = max(0, num)
            continue
        rk = _bsum_res_key_from_span(span)
        if rk is not None:
            vals[rk] = max(0, num)
    if not spans:
        for img in row_el.find_all("img"):
            if not isinstance(img, Tag):
                continue
            blob = " ".join([attr_str(img, "alt"), attr_str(img, "title"), attr_str(img, "src")]).lower()
            rk = next((key for tok, key in _BSUM_RES_KEY_BY_LABEL if tok in blob), None)
            nxt_b = img.find_next_sibling("b")
            if rk is not None and isinstance(nxt_b, Tag):
                vals[rk] = max(0, parse_game_int(tag_text(nxt_b)))
    return vals, spice_eq


def merge_battle_overlay_dom(block_html: str, fields: BattleFields) -> tuple[BattleFields, bool]:
    """Extract structured battle fields from SpaceInvasion's rendered `#battle-overlay` DOM."""
    if "bsum__head" not in block_html and "bsum__side" not in block_html:
        return fields, False
    soup = BeautifulSoup(block_html, "html.parser")
    if soup.select_one(".bsum__head") is None and soup.select_one(".bsum__side") is None:
        return fields, False
    (
        rounds,
        outcome,
        attacker_name,
        defender_name,
        attacker_lost,
        defender_lost,
        loot_dict,
        loot_spice_eq,
        debris_pig,
        debris_met,
    ) = fields
    has_any_debris = (debris_pig + debris_met) > 0

    head = soup.select_one(".bsum__head")
    if isinstance(head, Tag):
        head_low = tag_text(head).lower()
        if any(tok in head_low for tok in ("defender wins", "verteidiger gewinnt")):
            outcome = "loss"
        elif any(tok in head_low for tok in ("attacker wins", "angreifer gewinnt")):
            outcome = "win"
        elif any(tok in head_low for tok in ("draw", "unentschieden")):
            outcome = "draw"
        rnd_el = head.select_one(".bsum__rounds")
        m_rnd = re.search(r"(\d{1,3})", tag_text(rnd_el) if isinstance(rnd_el, Tag) else head_low)
        if m_rnd:
            rounds = int(m_rnd.group(1))

    side_a = soup.select_one(".bsum__side--a")
    if isinstance(side_a, Tag):
        nm_a = side_a.select_one(".bsum__name")
        if isinstance(nm_a, Tag) and tag_text(nm_a):
            attacker_name = tag_text(nm_a)[:120]
        lost_a = side_a.select_one(".bsum__lost b")
        if isinstance(lost_a, Tag):
            attacker_lost = max(0, parse_game_int(tag_text(lost_a)))

    side_d = soup.select_one(".bsum__side--d")
    if isinstance(side_d, Tag):
        nm_d = side_d.select_one(".bsum__name")
        if isinstance(nm_d, Tag) and tag_text(nm_d):
            defender_name = tag_text(nm_d)[:120]
        lost_d = side_d.select_one(".bsum__lost b")
        if isinstance(lost_d, Tag):
            defender_lost = max(0, parse_game_int(tag_text(lost_d)))

    for row_el in soup.select(".bsum__row"):
        if not isinstance(row_el, Tag):
            continue
        classes = row_el.get("class") or ()
        k_el = row_el.select_one(".bsum__k")
        k_txt = tag_text(k_el).lower() if isinstance(k_el, Tag) else ""
        if "bsum__row--loot" in classes or any(tok in k_txt for tok in ("loot", "beute", "plunder")):
            parsed_loot, sp_tot = _parse_bsum_resource_row(row_el)
            loot_dict = parsed_loot
            loot_spice_eq = _spice_eq_from_loot(loot_dict)
            if loot_spice_eq <= 0.0 and sp_tot > 0:
                loot_spice_eq = float(sp_tot)
        elif any(tok in k_txt for tok in ("debris", "rubble", "trümmer", "truemmer")):
            parsed_deb, deb_sp = _parse_bsum_resource_row(row_el)
            debris_pig = parsed_deb["pig_iron"]
            debris_met = parsed_deb["metal"]
            has_any_debris = any(v > 0 for v in parsed_deb.values()) or deb_sp > 0

    return (
        (
            rounds,
            outcome,
            attacker_name,
            defender_name,
            attacker_lost,
            defender_lost,
            loot_dict,
            loot_spice_eq,
            debris_pig,
            debris_met,
        ),
        has_any_debris,
    )
