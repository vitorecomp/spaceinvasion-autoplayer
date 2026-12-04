"""Step 2 (`internalSendFleet`) live Escape (`SAVE`) cargo calculation and safe DOM fill helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import re

from bs4 import BeautifulSoup
from selenium.common.exceptions import WebDriverException

from backend.core import catalog
from backend.core.coercion import parse_game_int
from backend.core.escape_fuel import compute_planet_escape_fuel_floor, resolve_escape_fuel_settings
from backend.core.hostile_alerts import extract_escape_resource_weights, pack_escape_cargo
from backend.core.hostile_fast import is_p0_escape_fast_active
from backend.core.model import PlannedAction
from backend.core.page_timing import timed_deliberate_sleep
from backend.core.save_cargo import pack_save_surplus_cargo, resources_to_dict
from backend.parsing import parse_header_resources
from backend.parsing.models import GameState, PlanetState, Resources
from backend.session.executor._cargo_spec import fleet_cargo_capacity
from backend.session.executor._fleet_errors import log_fleet_diag
from backend.session.executor._protocols import BrowserClientLike, ExecutorContext

_DEFAULT_ESCAPE_FUEL_RESERVE_SPICE: int = 500
_SEND_FLEET_TPL_RE = re.compile(r"SI_TPL\.sendFleet\s*=\s*\{(?P<body>[^;]{0,4000})\}", re.DOTALL)


def _extract_send_fleet_int(send_html: str, key: str) -> int | None:
    if not isinstance(send_html, str) or not send_html:
        return None
    m_tpl = _SEND_FLEET_TPL_RE.search(send_html)
    if not m_tpl:
        return None
    body = m_tpl.group("body")
    m_val = re.search(rf"""["']?{re.escape(key)}["']?\s*:\s*(\d+)""", body, re.ASCII)
    if not m_val:
        return None
    return max(0, catalog.safe_int(m_val.group(1), 0))


def _resolve_origin_planet(state: GameState, planet_id: int) -> PlanetState | None:
    return next((p for p in state.planets if p.planet_id == planet_id), None) or state.active_planet()


def parse_step2_escape_capacity(
    send_html: str,
    send_soup: BeautifulSoup,
    form_css: str,
    ships_to_send: Mapping[str, int],
    *,
    miner_spec_level: int = 0,
) -> int:
    """Resolve fleet cargo capacity from Step 2 DOM/template (`capacity`/`#laderaum`) or ship catalog."""
    cap_inp = send_soup.select_one(f'{form_css} input[name="capacity"]') or send_soup.select_one(
        'input[name="capacity"]'
    )
    if cap_inp is not None:
        raw_val = str(cap_inp.get("value") or "").strip()
        if any(ch.isdigit() for ch in raw_val):
            parsed = max(0, parse_game_int(raw_val))
            if parsed > 0:
                return parsed
    lada = send_soup.select_one("#laderaum")
    if lada is not None:
        txt = lada.get_text(" ", strip=True)
        if any(ch.isdigit() for ch in txt):
            parsed = max(0, parse_game_int(txt))
            if parsed > 0:
                return parsed
    tpl_cap = _extract_send_fleet_int(send_html, "capacity")
    if tpl_cap is not None and tpl_cap > 0:
        return tpl_cap
    return max(0, fleet_cargo_capacity(ships_to_send, miner_spec_level=miner_spec_level))


def parse_step2_escape_fuel(
    send_html: str,
    send_soup: BeautifulSoup,
    *,
    default_reserve_spice: int = _DEFAULT_ESCAPE_FUEL_RESERVE_SPICE,
) -> int:
    """Resolve Spice fuel consumption from Step 2 (`SI_TPL.sendFleet.fuel` or `#verbrauch-DEFAULT`)."""
    tpl_fuel = _extract_send_fleet_int(send_html, "fuel")
    if tpl_fuel is not None:
        return tpl_fuel
    fuel_el = send_soup.select_one("#verbrauch-DEFAULT")
    if fuel_el is not None:
        txt = fuel_el.get_text(" ", strip=True)
        if any(ch.isdigit() for ch in txt):
            return max(0, parse_game_int(txt))
    return max(0, int(default_reserve_spice))


def resolve_escape_step2_cargo(
    state: GameState,
    action: PlannedAction,
    *,
    send_html: str,
    send_soup: BeautifulSoup,
    form_css: str,
    ships_to_send: Mapping[str, int],
    default_fuel_reserve: int = _DEFAULT_ESCAPE_FUEL_RESERVE_SPICE,
) -> Resources:
    """Pack Escape cargo (`Metal -> Kryptonite -> Spice -> Pig iron`) from live Step 2 form state."""
    return plan_escape_step2_cargo(
        state,
        action,
        send_html=send_html,
        send_soup=send_soup,
        form_css=form_css,
        ships_to_send=ships_to_send,
        pack_full=True,
        default_fuel_reserve=default_fuel_reserve,
    ).cargo


@dataclass(frozen=True)
class EscapeCargoPlan:
    """What an Escape flight loads at Step 2, and the live stock / hold / fuel it was packed from."""

    mode: str
    cargo: Resources
    stock: Resources
    capacity: int
    fuel: int
    reserve: Resources | None = None

    def as_details(self) -> dict[str, object]:
        out: dict[str, object] = {
            "mode": self.mode,
            "cargo": resources_to_dict(self.cargo),
            "stock_before": resources_to_dict(self.stock),
            "capacity": int(self.capacity),
            "fuel": int(self.fuel),
        }
        if self.reserve is not None:
            out["reserve"] = resources_to_dict(self.reserve)
        return out


def plan_escape_step2_cargo(
    state: GameState,
    action: PlannedAction,
    *,
    send_html: str,
    send_soup: BeautifulSoup,
    form_css: str,
    ships_to_send: Mapping[str, int],
    pack_full: bool,
    surplus_reserve: Resources | None = None,
    default_fuel_reserve: int = _DEFAULT_ESCAPE_FUEL_RESERVE_SPICE,
) -> EscapeCargoPlan:
    """Plan Escape Step 2 cargo: full P0 packing, standing-save surplus above a reserve, or fuel only."""
    header_res = parse_header_resources(send_html)
    origin = _resolve_origin_planet(state, action.planet_id)
    live_res = header_res if header_res is not None else (origin.resources if origin is not None else Resources())
    miner_spec = catalog.safe_int((state.specs or {}).get("miner", 0), 0)
    cap = parse_step2_escape_capacity(send_html, send_soup, form_css, ships_to_send, miner_spec_level=miner_spec)
    fuel = parse_step2_escape_fuel(send_html, send_soup, default_reserve_spice=default_fuel_reserve)
    cfg_floor, lookahead_min = resolve_escape_fuel_settings(state)
    pad_floor = compute_planet_escape_fuel_floor(
        state,
        origin,
        exclude_ships=ships_to_send,
        configured_floor_override=cfg_floor,
        lookahead_minutes_override=lookahead_min,
    ).floor_spice
    if pack_full:
        packed = pack_escape_cargo(
            live_res,
            cap,
            fuel_reserve_spice=fuel,
            pad_fuel_floor_spice=pad_floor,
            resource_weights=extract_escape_resource_weights(state),
        )
        cargo = Resources(
            pig_iron=packed.pig_iron, metal=packed.metal, kryptonite=packed.kryptonite, spice=packed.spice
        )
        return EscapeCargoPlan("full", cargo, live_res, cap, fuel)
    if surplus_reserve is not None:
        surplus = pack_save_surplus_cargo(
            live_res,
            surplus_reserve,
            cap,
            fuel_spice=fuel,
            pad_fuel_floor_spice=pad_floor,
        )
        cargo = Resources(pig_iron=0, metal=surplus.metal, kryptonite=surplus.kryptonite, spice=surplus.spice)
        return EscapeCargoPlan("surplus", cargo, live_res, cap, fuel, reserve=surplus_reserve)
    return EscapeCargoPlan("fuel_only", Resources(), live_res, cap, fuel)


def fill_escape_step2_cargo(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    *,
    form_css: str,
    tname_s: str,
    cargo_resources: Resources,
    available_inputs: Mapping[str, str],
    fill_fn: Callable[..., tuple[bool, list[str]]],
    send_soup: BeautifulSoup | None = None,
) -> None:
    """Fill present Escape Step 2 cargo inputs on a best-effort basis so ships always launch."""
    if cargo_resources.is_zero() or not available_inputs:
        return
    filtered = Resources(
        pig_iron=cargo_resources.pig_iron if "pig_iron" in available_inputs else 0,
        metal=cargo_resources.metal if "metal" in available_inputs else 0,
        kryptonite=cargo_resources.kryptonite if "kryptonite" in available_inputs else 0,
        spice=cargo_resources.spice if "spice" in available_inputs else 0,
    )
    if filtered.is_zero():
        return
    if not is_p0_escape_fast_active() and ctx.action_delay_range != (0.0, 0.0):
        timed_deliberate_sleep(ctx.sleeper, 0.15, clock_fn=ctx.clock)
    try:
        cargo_ok, seen_inputs = (
            fill_fn(client, form_css, filtered, send_soup=send_soup)
            if send_soup is not None
            else fill_fn(client, form_css, filtered)
        )
    except WebDriverException as exc:
        log_fleet_diag(
            "escape_cargo_fill_error",
            {"target": tname_s, "form_css": form_css, "error": type(exc).__name__},
        )
        return
    if not cargo_ok:
        log_fleet_diag(
            "escape_cargo_inputs_missing",
            {"target": tname_s, "form_css": form_css, "seen_inputs": seen_inputs[:30]},
        )
