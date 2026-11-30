"""Pure validation, DOM activation click, and Step-2 dry-run inspection helpers for `_teleporter`."""

from __future__ import annotations

from collections.abc import Mapping
import time

from bs4 import BeautifulSoup
from selenium.common.exceptions import (
    ElementClickInterceptedException,
    NoAlertPresentException,
    NoSuchElementException,
    StaleElementReferenceException,
    UnexpectedAlertPresentException,
    WebDriverException,
)
from selenium.webdriver.common.by import By

from backend.core import catalog
from backend.core.model import PlanetState, Resources, is_asteroid_planet
from backend.core.redaction import redact_sensitive, redact_text
from backend.core.teleporter_status import TELEPORTER_ACTIVATION_PARTICLES
from backend.parsing.fleet_page import parse_send_fleet_mission_block
from backend.parsing.models import GameState
from backend.parsing.teleporter import TeleporterCandidate, TeleporterPageData, parse_teleporter_detail
from backend.session.client._protocols import WebElementLike
from backend.session.executor._cargo_spec import fleet_cargo_capacity
from backend.session.executor._dom import timed_nav_safe_click
from backend.session.executor._fleet_errors import pick_send_fleet_form_css
from backend.session.executor._fleet_radio import collect_available_mission_radio_values, match_mission_radio
from backend.session.executor._fleet_step1 import pace_and_mark_nav
from backend.session.executor._fleet_step2 import _TRANSPORT_INPUT_CANDIDATES
from backend.session.executor._planet_nav import navigate_and_select_planet_impl
from backend.session.executor._protocols import BrowserClientLike, ExecutorContext
from backend.session.executor._types import call_with_interactive_priority

_DOM_ERRS = (
    NoSuchElementException,
    StaleElementReferenceException,
    ElementClickInterceptedException,
    UnexpectedAlertPresentException,
    WebDriverException,
)


def read_planet_teleporter_detail(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    state: GameState,
    planet: PlanetState,
    *,
    include_economy: bool = False,
) -> tuple[TeleporterPageData | None, str, str, str]:
    """Select `planet`, open `internalDetail&type=building&id=18`, and return `(parsed, buildings_html, econ_html, err)`."""
    b_html = navigate_and_select_planet_impl(
        ctx,
        client,
        state,
        "internalBuildings",
        planet.planet_id,
        active_planet_confirmed=False,
    )
    if not b_html and len(state.planets) > 1 and state.active_planet_id != planet.planet_id:
        return None, "", "", f"Aborted: failed to select planet {planet.planet_id} [{planet.coords}]."
    raw_detail = call_with_interactive_priority(client.open_building_detail, 18)
    detail_html = raw_detail if isinstance(raw_detail, str) else ""
    econ_html = ""
    if include_economy:
        raw_econ = call_with_interactive_priority(client.navigate_menu, "internalEconomy")
        econ_html = raw_econ if isinstance(raw_econ, str) else ""
    parsed = parse_teleporter_detail(
        detail_html,
        economy_html=econ_html,
        buildings_level_hint=planet.building_level(18),
    )
    return parsed, redact_text(b_html)[:8_000], redact_text(econ_html)[:8_000], ""


def evaluate_activation_safety(parsed: TeleporterPageData) -> tuple[TeleporterCandidate | None, str | None]:
    """Return `(safe_candidate, None)` or `(None, refusal_reason)` ensuring >=50k particles and zero Urplasma."""
    if parsed.level < 1:
        return None, "Refused: Teleporter (b18) is not built on this planet."
    if parsed.portal_active is True:
        return None, "Skipped: teleporter portal is already active."
    act_cands = [c for c in parsed.candidates if c.activation_like]
    if any(c.urplasma_risk for c in act_cands) and not any(not c.urplasma_risk for c in act_cands):
        return None, "Refused: teleporter activation shows Urplasma price/icon or paid markers."
    free_cands = [c for c in act_cands if not c.urplasma_risk]
    if not free_cands:
        if parsed.urplasma_detected:
            return None, "Refused: teleporter page shows Urplasma markers and no safe free activation control."
        return None, "Refused: no safe free teleporter activation control found on internalDetail&id=18."
    if parsed.particles_current is None or parsed.particles_current < TELEPORTER_ACTIVATION_PARTICLES:
        cur_s = str(parsed.particles_current) if parsed.particles_current is not None else "unknown"
        return (
            None,
            f"Refused: teleporter has {cur_s} particles (< {TELEPORTER_ACTIVATION_PARTICLES} required for free activation).",
        )
    if len(free_cands) > 1:
        return None, "Refused: multiple ambiguous free activation controls found on internalDetail&id=18."
    cand = free_cands[0]
    if parsed.urplasma_detected and (cand.href or cand.action):
        blob = f"{cand.href or ''} {cand.action or ''} {cand.text}".lower()
        if "urplasma" in blob or "premium" in blob or "buy" in blob:
            return None, "Refused: selected activation control mentions Urplasma."
    return cand, None


def _dom_element_urplasma_safe(el: WebElementLike) -> bool:
    parts = [
        str(el.get_attribute("class") or ""),
        str(el.get_attribute("href") or ""),
        str(el.get_attribute("onclick") or ""),
        str(el.get_attribute("value") or ""),
        str(el.get_attribute("title") or ""),
        str(el.text or ""),
    ]
    joined = " ".join(parts).lower()
    if any(tok in joined for tok in ("urplasma", "premium", "buy", "kaufen", "shop")):
        return False
    try:
        for child in el.find_elements(By.CSS_SELECTOR, "img, span"):
            c_blob = (
                f"{child.get_attribute('src') or ''} {child.get_attribute('alt') or ''} "
                f"{child.get_attribute('class') or ''}"
            ).lower()
            if "urplasma" in c_blob or "premium" in c_blob:
                return False
    except _DOM_ERRS:
        return False
    return True


def click_teleporter_activation(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    cand: TeleporterCandidate,
) -> tuple[bool, str | None, str]:
    """Click the pre-validated non-Urplasma activation candidate on the live Teleporter detail frame."""
    try:
        client._switch_frame("F_Hauptframe")
        target_el: WebElementLike | None = None
        if cand.kind == "form":
            forms = list(client.driver.find_elements(By.TAG_NAME, "form"))
            for form in forms:
                fid = str(form.get_attribute("id") or form.get_attribute("name") or "")
                fact = str(form.get_attribute("action") or "")
                if (cand.form_id and fid == cand.form_id) or (cand.action and cand.action in redact_text(fact)):
                    btns = list(
                        form.find_elements(By.CSS_SELECTOR, 'input[type="submit"], button[type="submit"], button')
                    )
                    if btns:
                        target_el = btns[0]
                        break
        elif cand.kind == "link":
            for anchor in client.driver.find_elements(By.TAG_NAME, "a"):
                a_href = redact_text(str(anchor.get_attribute("href") or ""))
                a_on = redact_text(str(anchor.get_attribute("onclick") or ""))
                a_txt = " ".join(str(anchor.text or "").split())
                if (
                    (cand.href and cand.href == a_href)
                    or (cand.onclick and cand.onclick == a_on)
                    or (cand.text and cand.text == a_txt)
                ):
                    target_el = anchor
                    break
        else:
            for btn in client.driver.find_elements(
                By.CSS_SELECTOR, "button, input[type='button'], input[type='submit']"
            ):
                b_on = redact_text(str(btn.get_attribute("onclick") or ""))
                b_txt = " ".join(str(btn.text or btn.get_attribute("value") or "").split())
                if (cand.onclick and cand.onclick == b_on) or (cand.text and cand.text == b_txt):
                    target_el = btn
                    break
        if target_el is None:
            return False, None, "Aborted: activation element not found in live DOM."
        if not _dom_element_urplasma_safe(target_el):
            return False, None, "Refused: live DOM activation element contains Urplasma markers."
        nav_tok = pace_and_mark_nav(ctx, client, page_kind="internalSendFleet")
        timed_nav_safe_click(client, target_el, page_kind="internalSendFleet", clock_fn=ctx.clock)
        confirm_text: str | None = None
        try:
            alert = client.driver.switch_to.alert
            confirm_text = redact_text(str(alert.text or ""))
            alert.accept()
        except NoAlertPresentException:
            pass
        ctx.executed_timestamps.append(ctx.clock())
        after_html = client._wait_frame_ready("F_Hauptframe", nav_token=nav_tok)
        return True, confirm_text, str(after_html or "")
    except _DOM_ERRS as exc:
        return False, None, f"Aborted: teleporter activation click failed ({type(exc).__name__})."


def validate_teleporter_jump_request(
    state: GameState,
    *,
    src: PlanetState,
    dst: PlanetState,
    ships: Mapping[str, int],
    cargo: Resources,
) -> tuple[dict[str, int], int, str | None]:
    """Validate asteroid, b18>=1, ship availability, and cargo-capacity limits prior to navigation."""
    if int(src.planet_id) == int(dst.planet_id):
        return {}, 0, "Refused: origin and destination planets must differ."
    if is_asteroid_planet(src) or is_asteroid_planet(dst):
        return {}, 0, "Refused: Teleporter cannot jump from or to an asteroid."
    if src.building_level(18) < 1 or dst.building_level(18) < 1:
        return {}, 0, "Refused: both origin and destination planets must have Teleporter (b18 >= 1)."

    clean_ships: dict[str, int] = {}
    for sk, cnt in ships.items():
        if cnt <= 0:
            continue
        if sk == "s9":
            return {}, 0, "Refused: orbital solar cells (s9) cannot teleport."
        avail = int(src.ships.get(sk, 0))
        if avail < cnt:
            return {}, 0, f"Refused: insufficient {sk} on [{src.coords}] (have {avail}, requested {cnt})."
        clean_ships[sk] = int(cnt)
    if not clean_ships:
        return {}, 0, "Refused: ships map must include at least one positive ship count."

    specs = state.specs if isinstance(state.specs, Mapping) else {}
    miner_spec = int(specs.get("miner", 0)) if isinstance(specs.get("miner", 0), int) else 0
    total_capacity = fleet_cargo_capacity(clean_ships, miner_spec_level=miner_spec)
    total_cargo = cargo.pig_iron + cargo.metal + cargo.kryptonite + cargo.spice
    if total_cargo > total_capacity:
        return (
            {},
            total_capacity,
            f"Refused: cargo ({catalog.fmt_compact_int(total_cargo, grouped=True)}) exceeds ship capacity "
            f"({catalog.fmt_compact_int(total_capacity, grouped=True)}).",
        )
    if not src.resources.can_afford(cargo):
        return {}, total_capacity, f"Refused: insufficient local stock on [{src.coords}] for requested cargo."
    return clean_ships, total_capacity, None


def inspect_step2_teleport_form(
    client: BrowserClientLike,
    *,
    send_html: str,
) -> dict[str, object]:
    """Parse Step 2 `internalSendFleet` for Teleport mission radio & cargo fields without launching."""
    send_soup = BeautifulSoup(send_html or "", "html.parser")
    form_css = pick_send_fleet_form_css(send_soup)
    client._switch_frame("F_Hauptframe")
    try:
        radios = list(client.driver.find_elements(By.CSS_SELECTOR, f'{form_css} input[type="radio"]'))
    except _DOM_ERRS:
        radios = []
    matched = match_mission_radio(send_soup, form_css, radios, "TELEPORT")
    avail = collect_available_mission_radio_values(send_soup)
    step1_block = parse_send_fleet_mission_block(send_html, "TELEPORT")
    cargo_inputs: dict[str, str] = {}
    for res_key, candidates in _TRANSPORT_INPUT_CANDIDATES.items():
        for cand in candidates:
            el = send_soup.select_one(f'{form_css} input[name="{cand}"]')
            if el is not None:
                cargo_inputs[res_key] = cand
                break
    return {
        "form_css": form_css,
        "teleport_radio_found": matched is not None,
        "teleport_radio_val": str(matched.get_attribute("value") or "") if matched is not None else None,
        "teleport_radio_id": str(matched.get_attribute("id") or "") if matched is not None else None,
        "available_missions": avail,
        "step2_block": step1_block[0] if step1_block is not None else None,
        "cargo_inputs_found": cargo_inputs,
        "step2_html": str(redact_sensitive(send_html))[:16_000],
        "page_text": redact_text(" ".join(send_soup.get_text(" ", strip=True).split()))[:3_000],
    }


def obs_entry_from_parsed(planet: PlanetState, parsed: TeleporterPageData) -> dict[str, object]:
    """Build persistence-ready observation payload for `teleporter_status` recording."""
    return {
        "planet_id": int(planet.planet_id),
        "coords": str(planet.coords or ""),
        "name": str(planet.name or ""),
        "level": max(int(parsed.level), int(planet.building_level(18))),
        "particles_current": parsed.particles_current,
        "particles_max": parsed.particles_max,
        "portal_active": parsed.portal_active,
        "portal_countdown_seconds": parsed.portal_countdown_seconds,
        "portal_countdown_text": parsed.portal_countdown_text,
        "charge_rate_text": parsed.charge_rate_text,
        "surplus_energy": parsed.surplus_energy,
        "urplasma_detected": parsed.urplasma_detected,
        "observed_ts": time.time(),
    }


def select_planet_for_teleporter_sync(
    client: BrowserClientLike,
    planet_count: int,
    active_planet_id: int | None,
    planet_id: int,
    *,
    priority: str = "normal",
) -> bool:
    """Switch active planet via `internalBuildings` dropdown when syncing Teleporter details."""
    if planet_count <= 1 or (active_planet_id is not None and int(active_planet_id) == planet_id):
        return True
    from backend.session.client._protocols import call_with_optional_priority
    from backend.session.executor._planet_nav import select_planet_if_needed_impl

    tmp_ctx = ExecutorContext()
    pace_fn = call_with_optional_priority
    pace_fn(client.ensure_in_game, priority=priority)
    raw_nav = pace_fn(client.navigate_menu, "internalBuildings", priority=priority)
    nav_html = raw_nav if isinstance(raw_nav, str) else ""
    switched, _ = select_planet_if_needed_impl(tmp_ctx, client, planet_id, html=nav_html)
    return switched or (tmp_ctx.observed_active_planet_id == planet_id)
