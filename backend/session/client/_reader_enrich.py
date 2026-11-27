"""Snapshot page enrichment helpers for buildings, economy, research, shipyard, and planet selection."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
import re

from bs4 import BeautifulSoup, Tag
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import Select

from backend.core.model import normalize_planet_type
from backend.parsing.models import GameState, PlanetState, QueueJob, ResearchOffer, TutorialStatus
from backend.parsing.pages import (
    parse_building_queue,
    parse_building_upgrades,
    parse_buildings_page,
    parse_economy_rates,
    parse_research_page,
    parse_research_queue_timer,
    parse_unit_factory_page,
)
from backend.parsing.tutorial import parse_tutorial_from_home
from backend.session.client._passive_ticker import apply_passive_metal_ticker_impl
from backend.session.client._protocols import is_real_selenium_driver
from backend.session.client._state import ClientSessionState
from backend.session.client.frames import FrameNavigator
from backend.session.limiter import is_server_rate_limit_html

_SELECTED_PLANET_RE: re.Pattern[str] = re.compile(r"newplanet=(\d+)", re.IGNORECASE | re.ASCII)


def _extract_chooser_planet_id(soup: BeautifulSoup) -> int | None:
    box = soup.select_one('table[onmouseover*="planet-chooser"] .chat_background')
    chooser = soup.select_one("#planet-chooser")
    if not isinstance(box, Tag) or not isinstance(chooser, Tag):
        return None
    m_box = re.search(r"(\d{1,2}:\d{1,3}:\d{1,2})", box.get_text(" ", strip=True), re.ASCII)
    if m_box is None:
        return None
    box_coords = m_box.group(1)
    for cell in chooser.select("[onclick]"):
        if not isinstance(cell, Tag):
            continue
        m_cell = re.search(r"(\d{1,2}:\d{1,3}:\d{1,2})", cell.get_text(" ", strip=True), re.ASCII)
        if m_cell is not None and m_cell.group(1) == box_coords:
            match = _SELECTED_PLANET_RE.search(str(cell.get("onclick") or ""))
            if match:
                pid_s = match.group(1)
                return int(pid_s) if (pid_s.isascii() and pid_s.isdigit() and len(pid_s) <= 18) else None
    return None


def extract_selected_planet_id(html: str, url: str = "") -> int | None:
    """Extract the currently selected planet ID from the header `<form name="fselect">` / `<select name="planet">`."""
    if not html or "newplanet=" not in html.lower():
        return None
    soup = BeautifulSoup(html, "html.parser")
    fselect_el = soup.select_one('form[name="fselect"] select[name="planet"]')
    if isinstance(fselect_el, Tag):
        for opt in fselect_el.find_all("option"):
            if not isinstance(opt, Tag) or not opt.has_attr("selected"):
                continue
            val = str(opt.get("value") or "")
            match = _SELECTED_PLANET_RE.search(val)
            if match:
                pid_s = match.group(1)
                return int(pid_s) if (pid_s.isascii() and pid_s.isdigit() and len(pid_s) <= 18) else None
        return _extract_chooser_planet_id(soup)
    chooser_pid = _extract_chooser_planet_id(soup)
    if chooser_pid is not None:
        return chooser_pid
    if "internalfleet" in (url or "").lower():
        return None
    select_el = soup.find("select", attrs={"name": "planet"})
    if not isinstance(select_el, Tag):
        return None
    for opt in select_el.find_all("option"):
        if not isinstance(opt, Tag):
            continue
        val = str(opt.get("value") or "")
        if "action=internalfleet" in val.lower():
            return None
        if opt.has_attr("selected"):
            match = _SELECTED_PLANET_RE.search(val)
            if match:
                pid_s = match.group(1)
                return int(pid_s) if (pid_s.isascii() and pid_s.isdigit() and len(pid_s) <= 18) else None
    return None


def resolve_planet_idx(
    planets: list[PlanetState],
    active_pid: int | None,
    html: str,
    action: str,
    active_idx: int | None,
) -> tuple[int | None, int | None]:
    """Infer active planet ID and index from `<select name="planet">` when still unknown."""
    if active_pid is not None:
        return active_pid, active_idx
    sel_pid = extract_selected_planet_id(html, action)
    if sel_pid is None:
        return active_pid, active_idx
    new_idx = next((i for i, p in enumerate(planets) if p.planet_id == sel_pid), active_idx)
    return sel_pid, new_idx


def apply_passive_metal_ticker(
    planets: list[PlanetState],
    active_idx: int | None,
    b_html: str,
    home_html: str,
    raw_main_html: str,
    main_url: str,
) -> None:
    """Detect Metal production enabled/disabled from `<form id="ress">` ticker on zero extra views."""
    apply_passive_metal_ticker_impl(
        planets,
        active_idx,
        b_html,
        home_html,
        raw_main_html,
        main_url,
        extract_selected_fn=extract_selected_planet_id,
    )


def enrich_buildings(
    state: ClientSessionState,
    frames: FrameNavigator,
    planets: list[PlanetState],
    active_pid: int | None,
    active_idx: int | None,
    main_url: str,
    raw_main_html: str,
    *,
    include_home: bool,
    has_portal_redirect: bool,
    priority: str,
    merged_queues: list[QueueJob],
    tutorial: TutorialStatus | None,
) -> tuple[str, int | None, int | None, list[QueueJob], TutorialStatus | None]:
    """Fetch `internalBuildings` (reusing live DOM when safe) and update planet building offers/queues."""
    if active_idx is None or not planets:
        return "", active_pid, active_idx, merged_queues, tutorial
    can_reuse_b = (
        not include_home
        and is_real_selenium_driver(state.driver)
        and "action=internalBuildings" in main_url
        and "internalbuilditem" not in main_url.lower()
        and bool(raw_main_html.strip())
        and not is_server_rate_limit_html(raw_main_html)
        and not has_portal_redirect
    )
    b_html = raw_main_html if can_reuse_b else frames.navigate_menu("internalBuildings", priority=priority)
    active_pid, active_idx = resolve_planet_idx(planets, active_pid, b_html, "internalBuildings", active_idx)
    if tutorial is None:
        tutorial = parse_tutorial_from_home(b_html)
    b_queues = parse_building_queue(b_html)
    if b_queues:
        merged_queues = [q for q in merged_queues if q.category != "building"] + list(b_queues)
    if active_idx is not None:
        planet = planets[active_idx]
        planets[active_idx] = replace(planet, building_offers=parse_buildings_page(b_html, planet.buildings))
    return b_html, active_pid, active_idx, merged_queues, tutorial


def enrich_economy(
    frames: FrameNavigator,
    planets: list[PlanetState],
    active_pid: int | None,
    active_idx: int | None,
    *,
    priority: str,
    session_state: ClientSessionState | None = None,
) -> tuple[int | None, int | None]:
    """Fetch `internalEconomy` dropdown rates (`resource1`..`resource6`) and building upgrades."""
    if active_idx is None or not planets or normalize_planet_type(planets[active_idx]) in ("asteroid", "raid"):
        return active_pid, active_idx
    e_html = frames.navigate_menu("internalEconomy", priority=priority)
    active_pid, active_idx = resolve_planet_idx(planets, active_pid, e_html, "internalEconomy", active_idx)
    econ_rates = parse_economy_rates(e_html)
    if econ_rates and active_idx is not None:
        planets[active_idx] = replace(planets[active_idx], economy_rates=econ_rates)
    upgrades = parse_building_upgrades(e_html)
    if session_state is not None and upgrades is not None:
        session_state.last_building_upgrades = upgrades
    return active_pid, active_idx


def _pick_research_lab_planet(
    planets: list[PlanetState],
    active_p: PlanetState | None,
    research_planet_id: int | None,
) -> PlanetState | None:
    if research_planet_id is not None:
        matched = next((p for p in planets if int(p.planet_id) == int(research_planet_id)), None)
        if matched is not None and matched.building_level(8) >= 1 and normalize_planet_type(matched) != "raid":
            return matched
        labs = [p for p in planets if normalize_planet_type(p) != "raid" and p.building_level(8) >= 1]
        return max(labs, key=lambda p: (p.building_level(8), -int(p.planet_id))) if labs else None
    if active_p is not None and active_p.building_level(8) >= 1 and normalize_planet_type(active_p) != "raid":
        return active_p
    return None


def _switch_research_header_planet(frames: FrameNavigator, target_pid: int, *, priority: str) -> str | None:
    """Switch active planet on `internalResearch` via header `<select name="planet">` `newPlanet=<id>`."""
    target_re = re.compile(rf"newplanet={int(target_pid)}(?!\d)", re.IGNORECASE | re.ASCII)
    try:
        frames.switch_frame("F_Hauptframe")
        selects = list(
            frames._state.driver.find_elements(
                By.CSS_SELECTOR, 'form[name="fselect"] select[name="planet"], select[name="planet"]'
            )
        )
        for sel_el in selects:
            opts = list(sel_el.find_elements(By.TAG_NAME, "option"))
            chosen_val: str | None = None
            chosen_opt = None
            for opt in opts:
                ov = str(opt.get_attribute("value") or "")
                if target_re.search(ov):
                    chosen_val = ov
                    chosen_opt = opt
                    break
            if chosen_opt is None:
                continue
            frames._state.pace(priority=priority)
            nav_token = frames.mark_frame_navigation("F_Hauptframe")
            if chosen_val is not None:
                try:
                    Select(sel_el).select_by_value(chosen_val)  # type: ignore[arg-type]
                except WebDriverException:
                    chosen_opt.click()
            else:
                chosen_opt.click()
            return frames.wait_frame_ready("F_Hauptframe", expected_action="internalResearch", nav_token=nav_token)
    except WebDriverException:
        return None
    return None


def enrich_research(
    frames: FrameNavigator,
    state: GameState,
    planets: list[PlanetState],
    active_pid: int | None,
    active_idx: int | None,
    *,
    priority: str,
    merged_queues: list[QueueJob],
    tutorial: TutorialStatus | None,
    research_planet_id: int | None = None,
) -> tuple[tuple[ResearchOffer, ...], int | None, int | None, list[QueueJob]]:
    """Fetch `internalResearch` cards on the lab planet when slot is idle or needed by tutorial."""
    active_p = planets[active_idx] if active_idx is not None else None
    research_busy = any(q.category == "research" for q in merged_queues)
    tut_needs_research = bool(tutorial and any(t.category == "research" and not t.completed for t in tutorial.tasks))
    if research_busy and not tut_needs_research:
        return state.research_offers, active_pid, active_idx, merged_queues
    lab_p = _pick_research_lab_planet(planets, active_p, research_planet_id)
    if lab_p is None:
        return state.research_offers, active_pid, active_idx, merged_queues

    r_html = frames.navigate_menu("internalResearch", priority=priority)
    sel_pid = extract_selected_planet_id(r_html, "internalResearch")
    if sel_pid is not None:
        active_pid = sel_pid
        active_idx = next((i for i, p in enumerate(planets) if p.planet_id == sel_pid), active_idx)
    if research_planet_id is not None and active_pid != lab_p.planet_id:
        switched_html = _switch_research_header_planet(frames, lab_p.planet_id, priority=priority)
        if switched_html:
            r_html = switched_html
            new_pid = extract_selected_planet_id(r_html, "internalResearch") or lab_p.planet_id
            active_pid = new_pid
            active_idx = next((i for i, p in enumerate(planets) if p.planet_id == new_pid), active_idx)
    research_offers = parse_research_page(r_html, state.researches)
    active_res = [o for o in research_offers if o.active]
    if active_res:
        r_rem_txt, r_rem_s, r_fin_ts, r_det = parse_research_queue_timer(r_html)
        prev_home_res = next((q for q in merged_queues if q.category == "research"), None)
        if r_fin_ts is None and prev_home_res is not None:
            r_rem_txt = r_rem_txt or prev_home_res.remaining_text
            r_rem_s = prev_home_res.remaining_seconds
            r_fin_ts = prev_home_res.finish_ts
            r_det = r_det or prev_home_res.detail
        res_jobs = [
            QueueJob(
                category="research",
                name=o.name,
                target_level=o.target_level,
                remaining_text=r_rem_txt,
                remaining_seconds=r_rem_s,
                finish_ts=r_fin_ts,
                queue_slot=1,
                detail=r_det or "Researching",
            )
            for o in active_res
        ]
        merged_queues = [q for q in merged_queues if q.category != "research"] + res_jobs
    elif research_offers:
        merged_queues = [q for q in merged_queues if q.category != "research"]
    return research_offers, active_pid, active_idx, merged_queues


def enrich_shipyard(
    frames: FrameNavigator,
    planets: list[PlanetState],
    active_pid: int | None,
    active_idx: int | None,
    *,
    priority: str,
) -> tuple[int | None, int | None]:
    """Fetch `internalWeaponFactory` ship offers when Weapons Factory L1+ exists."""
    active_p = planets[active_idx] if active_idx is not None else None
    if active_p is None or active_p.building_level(9) < 1:
        return active_pid, active_idx
    wf_html = frames.navigate_menu("internalWeaponFactory", priority=priority)
    active_pid, active_idx = resolve_planet_idx(planets, active_pid, wf_html, "internalWeaponFactory", active_idx)
    if active_idx is not None:
        active_p = planets[active_idx]
        ship_offers = parse_unit_factory_page(wf_html, unit_type="ship", owned_counts=active_p.ships)
        planets[active_idx] = replace(planets[active_idx], ship_offers=ship_offers)
    return active_pid, active_idx


def enrich_snapshot_panels(
    session_state: ClientSessionState,
    frames: FrameNavigator,
    state: GameState,
    planets: list[PlanetState],
    active_pid: int | None,
    active_idx: int | None,
    main_url: str,
    raw_main_html: str,
    home_html: str,
    *,
    include_home: bool,
    has_portal_redirect: bool,
    include_buildings: bool,
    include_economy: bool,
    include_research: bool,
    include_shipyard: bool,
    return_home: bool,
    priority: str,
    merged_queues: list[QueueJob],
    tutorial: TutorialStatus | None,
    research_planet_id: int | None,
    enrich_economy_fn: Callable[[list[PlanetState], int | None, int | None, str], tuple[int | None, int | None]],
) -> tuple[str, int | None, int | None, list[QueueJob], TutorialStatus | None, tuple[ResearchOffer, ...]]:
    """Run requested panel enrichments (buildings/economy/research/shipyard) after home context load."""
    b_html = ""
    if include_buildings and planets and active_idx is not None:
        b_html, active_pid, active_idx, merged_queues, tutorial = enrich_buildings(
            session_state,
            frames,
            planets,
            active_pid,
            active_idx,
            main_url,
            raw_main_html,
            include_home=include_home,
            has_portal_redirect=has_portal_redirect,
            priority=priority,
            merged_queues=merged_queues,
            tutorial=tutorial,
        )
        session_state.last_snapshot_fetched_buildings = True
    apply_passive_metal_ticker(planets, active_idx, b_html, home_html, raw_main_html, main_url)
    if include_economy:
        active_pid, active_idx = enrich_economy_fn(planets, active_pid, active_idx, priority)
    research_offers: tuple[ResearchOffer, ...] = state.research_offers
    if include_research:
        research_offers, active_pid, active_idx, merged_queues = enrich_research(
            frames,
            state,
            planets,
            active_pid,
            active_idx,
            priority=priority,
            merged_queues=merged_queues,
            tutorial=tutorial,
            research_planet_id=research_planet_id,
        )
        session_state.last_snapshot_fetched_research = True
    if include_shipyard:
        active_pid, active_idx = enrich_shipyard(frames, planets, active_pid, active_idx, priority=priority)
        session_state.last_snapshot_fetched_shipyard = True
    if return_home and (include_buildings or include_research or include_shipyard or include_economy):
        frames.navigate_menu("internalHome", priority=priority)
    return b_html, active_pid, active_idx, merged_queues, tutorial, research_offers
