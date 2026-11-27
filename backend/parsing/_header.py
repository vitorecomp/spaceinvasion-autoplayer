"""SpaceInvasion Classic page-header resource and per-folder unread-counter parsers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
import math
import re

from bs4 import BeautifulSoup, Tag

from backend.core.coercion import coerce_int, parse_game_int
from backend.core.model import (
    BuildingOffer,
    GameState,
    PlanetState,
    QueueJob,
    ResearchOffer,
    Resources,
    TutorialStatus,
    UnitOffer,
)
from backend.parsing._common import tag_text
from backend.parsing._inbox_classify import extract_message_folder_links
from backend.parsing.pages import (
    build_active_research_queue_jobs,
    parse_building_queue,
    parse_buildings_page,
    parse_research_page,
    parse_running_research_row,
    parse_unit_factory_page,
)
from backend.parsing.tutorial import parse_tutorial_from_home

_EMPTY_BUILD_QUEUE_RE = re.compile(r"construction\s+queue\s*\(\s*0\b", re.IGNORECASE)

_JS_HEADER_RESS_RE = re.compile(
    r"(?:^|[;,\s(])(?:var\s+|let\s+|const\s+)?ress\s*=\s*\[([^\]]+)\]",
    re.IGNORECASE,
)
_UNREAD_BANNER_RE = re.compile(
    r"(?:You\s+have|Du\s+hast)\s+(?:<[^>]+>\s*)*(\d+)(?:\s*<[^>]+>)*\s+(?:unread\s+Messages?|ungelesene\s+Nachrichten?)",
    re.IGNORECASE,
)
_URPLASMA_IDT_TEXT_RE = re.compile(r"\burplasma\b[^\d]{0,12}(\d+(?:[.,]\d{3})*|\d+)", re.IGNORECASE | re.ASCII)
_URPLASMA_LABEL_RE = re.compile(
    r"\bUrplasma(?:\s+balance)?\s*[:\-]\s*(\d+(?:[.,]\d{3})*|\d+)", re.IGNORECASE | re.ASCII
)
_URPLASMA_JS_RE = re.compile(r"\b(?:var\s+|let\s+|const\s+)?urplasma\s*[:=]\s*(\d+)\b", re.IGNORECASE | re.ASCII)
_URPLASMA_COST_HINTS: tuple[str, ...] = ("activate for", "aktivieren", "cost", "required", "buy", "kaufen", "booster")
_HEADER_RESS_IDS: tuple[tuple[str, str], ...] = (
    ("roheisen", "pig_iron"),
    ("metall", "metal"),
    ("kryptonit", "kryptonite"),
    ("spice", "spice"),
)
_HEADER_UNREAD_HINTS: tuple[str, ...] = (
    "msg-spio",
    "msg-battle",
    "msg-fleet",
    "msg-normal",
    "msg-alliance",
    "msg-admin",
    "internalmessages",
    "unread message",
    "ungelesene nachricht",
)


def _parse_js_ress_array(html: str) -> Resources | None:
    match = _JS_HEADER_RESS_RE.search(html)
    if not match:
        return None
    parts = [p.strip().strip("'\"") for p in match.group(1).split(",")]
    if len(parts) < 4:
        return None
    vals: list[int] = []
    for raw in parts[:4]:
        try:
            fval = float(raw)
        except ValueError:
            return None
        if not math.isfinite(fval) or fval < 0.0:
            return None
        vals.append(int(fval))
    return Resources(pig_iron=vals[0], metal=vals[1], kryptonite=vals[2], spice=vals[3])


def parse_header_resources(html: str) -> Resources | None:
    """Extract live planet resource balances from a SpaceInvasion page header if present.

    Supports both the standard inline JS ticker array (`var ress = [pig, metal, kryp, spice]`)
    and non-input `<form id="ress">` text spans (`#roheisen`, `#metall`, `#kryptonit`, `#spice`).
    Ignores hidden per-second ticker `<input>` rate fields.
    """
    if not isinstance(html, str) or not html:
        return None
    js_res = _parse_js_ress_array(html)
    if js_res is not None:
        return js_res
    low = html.lower()
    if "roheisen" not in low or "metall" not in low or "kryptonit" not in low or "spice" not in low:
        return None
    soup = BeautifulSoup(html, "html.parser")
    ress_form = soup.find("form", id="ress")
    scope: Tag | BeautifulSoup = ress_form if isinstance(ress_form, Tag) else soup
    parsed: dict[str, int] = {}
    for elem_id, key in _HEADER_RESS_IDS:
        node = scope.find(id=elem_id)
        if not isinstance(node, Tag) or node.name == "input":
            return None
        txt = tag_text(node)
        if not txt or not any(ch.isdigit() for ch in txt):
            return None
        val = parse_game_int(txt)
        if val < 0:
            return None
        parsed[key] = val
    return Resources(
        pig_iron=parsed["pig_iron"],
        metal=parsed["metal"],
        kryptonite=parsed["kryptonite"],
        spice=parsed["spice"],
    )


def parse_header_unread_counts(html: str) -> dict[str, int]:
    """Extract per-folder unread message counts and banner total from a SpaceInvasion page header."""
    if not isinstance(html, str) or not html:
        return {}
    low = html.lower()
    if not any(hint in low for hint in _HEADER_UNREAD_HINTS):
        return {}
    counts: dict[str, int] = {}
    for ftype, _href, unread, _total in extract_message_folder_links(html):
        ft = (ftype or "").strip().lower()
        if ft:
            counts[ft] = max(0, int(unread))
    banner_match = _UNREAD_BANNER_RE.search(html)
    banner_val = max(0, parse_game_int(banner_match.group(1))) if banner_match else 0
    if banner_val > 0:
        counts["total"] = max(counts.get("total", 0), banner_val)
    elif counts:
        counts["total"] = sum(v for k, v in counts.items() if k != "total" and v > 0)
    return counts


def parse_header_urplasma_balance(html: str) -> int | None:
    """Extract Uni Urplasma balance from an already-loaded SpaceInvasion page (`internalTransmitter` or header/nav)."""
    if not isinstance(html, str) or "urplasma" not in html.lower():
        return None
    m_js = _URPLASMA_JS_RE.search(html)
    if m_js:
        val = parse_game_int(m_js.group(1))
        if val >= 0:
            return val
    soup = BeautifulSoup(html, "html.parser")
    for anchor in soup.select('a.idt-srcpick__opt[href*="idtSrc=3"], a[href*="idtSrc=3"]'):
        if isinstance(anchor, Tag):
            m_idt = _URPLASMA_IDT_TEXT_RE.search(tag_text(anchor))
            if m_idt:
                return max(0, parse_game_int(m_idt.group(1)))
    for node in soup.select("#urplasma, #urplasma-balance, .urplasma-balance, [data-urplasma]"):
        if not isinstance(node, Tag) or node.find_parent("form", id="tradeForm") is not None:
            continue
        raw_attr = node.get("data-urplasma")
        raw_txt = str(raw_attr) if isinstance(raw_attr, str) and raw_attr.strip().isdigit() else tag_text(node)
        m_lbl = re.search(r"(\d+(?:[.,]\d{3})*|\d+)", raw_txt, re.ASCII)
        if m_lbl:
            return max(0, parse_game_int(m_lbl.group(1)))
    for container in soup.find_all(["div", "span", "td", "p", "a"]):
        if not isinstance(container, Tag):
            continue
        if container.find_parent("form", id="tradeForm") is not None or container.find_parent("button") is not None:
            continue
        txt = tag_text(container)
        low_t = txt.lower()
        if "urplasma" not in low_t or len(txt) > 96 or any(tok in low_t for tok in _URPLASMA_COST_HINTS):
            continue
        m_bal = _URPLASMA_LABEL_RE.search(txt)
        if m_bal:
            return max(0, parse_game_int(m_bal.group(1)))
    return None


def apply_header_overlay_to_state(
    base: GameState,
    planet_id: int,
    header_res: Resources,
    *,
    deduct_ships: Mapping[str, int] | None = None,
) -> GameState:
    """Return `base` with `planet_id` resources replaced by `header_res` and optional dispatched ships deducted."""
    updated_planets: list[PlanetState] = []
    for p in base.planets:
        if p.planet_id == planet_id:
            new_ships = dict(p.ships)
            if deduct_ships:
                for sk, qty in deduct_ships.items():
                    if qty > 0 and sk in new_ships:
                        new_ships[sk] = max(0, coerce_int(new_ships[sk], 0) - int(qty))
            updated_planets.append(replace(p, resources=header_res, ships=new_ships))
        else:
            updated_planets.append(p)
    return replace(base, planets=tuple(updated_planets))


def apply_offers_overlay(
    planet: PlanetState | None,
    researches: Mapping[str, int] | None = None,
    *,
    building_offers: Sequence[BuildingOffer] | None = None,
    research_offers: Sequence[ResearchOffer] | None = None,
    ship_offers: Sequence[UnitOffer] | None = None,
    demolished_building_id: int | None = None,
) -> tuple[PlanetState | None, dict[str, int] | None]:
    """Sync live levels and ship counts parsed from action confirmation pages onto cached state."""
    out_planet = planet
    if out_planet is not None and building_offers:
        merged_b = dict(out_planet.buildings)
        for bo in building_offers:
            bkey = f"b{bo.building_id}"
            if bo.current_level > coerce_int(merged_b.get(bkey, 0), 0) or (
                demolished_building_id is not None and bo.building_id == demolished_building_id
            ):
                merged_b[bkey] = bo.current_level
        out_planet = replace(out_planet, buildings=merged_b, building_offers=tuple(building_offers))
    if out_planet is not None and ship_offers:
        merged_s = dict(out_planet.ships)
        for so in ship_offers:
            skey = f"s{so.unit_id}"
            if so.owned > 0:
                merged_s[skey] = so.owned
            elif skey in merged_s and so.owned == 0:
                merged_s.pop(skey, None)
        out_planet = replace(out_planet, ships=merged_s, ship_offers=tuple(ship_offers))
    out_res: dict[str, int] | None = None
    if researches is not None and research_offers:
        out_res = dict(researches)
        for ro in research_offers:
            if ro.current_level > coerce_int(out_res.get(ro.research_key, 0), 0):
                out_res[ro.research_key] = ro.current_level
    return out_planet, out_res


def apply_page_header_overlay_to_planets(
    planets: list[PlanetState],
    active_idx: int | None,
    unread: dict[str, int],
    page_html: str,
) -> None:
    """Apply header unread counts and active-planet header resources from `page_html` in-place."""
    if not page_html:
        return
    for hkey, hval in parse_header_unread_counts(page_html).items():
        unread[hkey] = max(unread.get("total", 0), hval) if hkey == "total" else hval
    hdr_res = parse_header_resources(page_html)
    if hdr_res is not None and active_idx is not None:
        planets[active_idx] = replace(planets[active_idx], resources=hdr_res)


def apply_action_page_offers_and_queues(
    planets: list[PlanetState],
    active_idx: int | None,
    updated_overview: GameState,
    *,
    action_kind: str,
    action_target_id: int | None,
    page_html: str,
    merged_queues: list[QueueJob],
    include_buildings: bool,
    include_research: bool,
    include_shipyard: bool,
    tutorial: TutorialStatus | None,
    research_offers: tuple[ResearchOffer, ...],
) -> tuple[GameState, list[QueueJob], TutorialStatus | None, tuple[ResearchOffer, ...]]:
    """Parse confirmation-page offers/queues and overlay updated levels and ship counts onto state."""
    if include_buildings and page_html and active_idx is not None:
        parsed_tut = parse_tutorial_from_home(page_html)
        if parsed_tut is not None:
            tutorial = parsed_tut
        b_queues = parse_building_queue(page_html)
        if b_queues:
            merged_queues = [q for q in merged_queues if q.category != "building"] + list(b_queues)
        elif _EMPTY_BUILD_QUEUE_RE.search(page_html):
            merged_queues = [q for q in merged_queues if q.category != "building"]
        planet = planets[active_idx]
        b_offers = parse_buildings_page(page_html, planet.buildings)
        dem_id = action_target_id if action_kind == "DEMOLISH_BUILDING" else None
        ov_p, _ = apply_offers_overlay(planet, building_offers=b_offers, demolished_building_id=dem_id)
        planets[active_idx] = ov_p if ov_p is not None else replace(planet, building_offers=b_offers)
    if include_research and page_html:
        parsed_offers = parse_research_page(page_html, updated_overview.researches)
        research_offers = parsed_offers
        _, ov_res = apply_offers_overlay(None, updated_overview.researches, research_offers=parsed_offers)
        if ov_res is not None:
            updated_overview = replace(updated_overview, researches=ov_res)
        active_res = [o for o in parsed_offers if o.active]
        if active_res:
            res_jobs = build_active_research_queue_jobs(page_html, active_res, merged_queues)
            merged_queues = [q for q in merged_queues if q.category != "research"] + res_jobs
        elif parsed_offers or (action_kind == "CANCEL_RESEARCH" and parse_running_research_row(page_html) is None):
            merged_queues = [q for q in merged_queues if q.category != "research"]
    if include_shipyard and page_html and active_idx is not None:
        planet = planets[active_idx]
        ship_offers = parse_unit_factory_page(page_html, unit_type="ship", owned_counts=planet.ships)
        ov_p, _ = apply_offers_overlay(planet, ship_offers=ship_offers)
        planets[active_idx] = ov_p if ov_p is not None else replace(planet, ship_offers=ship_offers)
    return updated_overview, merged_queues, tutorial, research_offers


__all__ = [
    "apply_action_page_offers_and_queues",
    "apply_header_overlay_to_state",
    "apply_offers_overlay",
    "apply_page_header_overlay_to_planets",
    "parse_header_resources",
    "parse_header_unread_counts",
    "parse_header_urplasma_balance",
]
