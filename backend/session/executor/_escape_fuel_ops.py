"""Escape live-docked ship selection, planetary Spice pad-floor guards, and fuel-shortfall abort enrichment."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace

from bs4 import BeautifulSoup

from backend.core import catalog
from backend.core.coords import extract_coords_from_text, normalize_coords
from backend.core.escape_fuel import (
    compute_planet_escape_fuel_floor,
    estimate_escape_fuel_spice,
    resolve_escape_fuel_settings,
)
from backend.core.model import PlannedAction
from backend.core.transport_hulls import transport_hulls_available
from backend.parsing import parse_header_resources
from backend.parsing.fleet_page import parse_internal_fleet_docked_ships
from backend.parsing.models import GameState, PlanetState, Resources
from backend.session.executor._cargo_spec import select_transport_ships
from backend.session.executor._fleet_step2_escape import EscapeCargoPlan, parse_step2_escape_fuel
from backend.session.executor._types import ExecutionResult

_FUEL_ERR_MARKERS: tuple[str, ...] = (
    "not enough fuel",
    "insufficient fuel",
    "insufficient spice",
    "not enough spice",
    "not enough deuterium",
    "nicht genug treibstoff",
    "zu wenig treibstoff",
    "zu wenig spice",
)


def resolve_live_escape_ships(
    fleet_html: str,
    fallback_ships: Mapping[str, int],
    *,
    all_docked_on_dispatch: bool = False,
    save_solar_cells: bool = False,
) -> dict[str, int]:
    """Resolve live docked ships on ``internalFleet`` for P0 escapes when count metadata is present."""
    clean_fallback = {str(k): int(v) for k, v in fallback_ships.items() if int(v) > 0}
    if not all_docked_on_dispatch:
        return clean_fallback
    live_docked = parse_internal_fleet_docked_ships(fleet_html)
    if live_docked is None:
        return clean_fallback
    return {k: v for k, v in live_docked.items() if v > 0 and (save_solar_cells or k != "s9")}


def sync_eff_ships_out(out: dict[str, int] | None, ships: Mapping[str, int]) -> None:
    """Sync the caller-owned ``eff_ships_out`` dictionary to ``ships`` in place."""
    if out is not None:
        out.clear()
        out.update({str(k): int(v) for k, v in ships.items() if int(v) > 0})


def refresh_step1_live_ships(
    fleet_html: str,
    cur_ships: dict[str, int],
    *,
    all_docked_on_dispatch: bool,
    eff_ships_out: dict[str, int] | None,
) -> dict[str, int]:
    """Re-resolve docked ships from a freshly reloaded Step 1 page and sync ``eff_ships_out``."""
    if isinstance(fleet_html, str) and fleet_html.strip():
        cur_ships = resolve_live_escape_ships(fleet_html, cur_ships, all_docked_on_dispatch=all_docked_on_dispatch)
        sync_eff_ships_out(eff_ships_out, cur_ships)
    return cur_ships


def apply_transport_pad_floor(
    state: GameState,
    origin: PlanetState,
    action: PlannedAction,
    req_cargo: Resources,
    safe_cargo: Resources,
    ships_to_send: dict[str, int],
    *,
    cfg_floor: int,
    lookahead_min: int,
    fuel_reserve: int,
    miner_spec: int,
    reason_s: str,
) -> tuple[Resources, dict[str, int], ExecutionResult | None]:
    """Clamp transport Spice below the origin planet's 1.5x escape-fuel pad floor."""
    pad_floor = compute_planet_escape_fuel_floor(
        state,
        origin,
        exclude_ships=ships_to_send,
        configured_floor_override=cfg_floor,
        lookahead_minutes_override=lookahead_min,
    ).floor_spice
    clamped_spice = min(max(0, req_cargo.spice), max(0, origin.resources.spice - pad_floor))
    if clamped_spice == safe_cargo.spice:
        return safe_cargo, ships_to_send, None
    next_cargo = Resources(
        pig_iron=safe_cargo.pig_iron,
        metal=safe_cargo.metal,
        kryptonite=safe_cargo.kryptonite,
        spice=clamped_spice,
    )
    total_units = next_cargo.pig_iron + next_cargo.metal + next_cargo.kryptonite + next_cargo.spice
    if total_units <= 0:
        err = ExecutionResult(
            executed=False,
            dry_run=False,
            action=action,
            message=(
                f"Aborted: insufficient surplus resources on [{origin.coords}] to transport "
                f"(must retain {catalog.fmt_compact_int(pad_floor)} Spice escape fuel floor)."
            ),
        )
        return next_cargo, ships_to_send, err
    if not (reason_s.startswith("Hub convoy:") or "[Explicit hulls:" in reason_s):
        reselected = select_transport_ships(
            transport_hulls_available(origin.ships), total_units + fuel_reserve, miner_spec_level=miner_spec
        )
        if reselected:
            ships_to_send = reselected
    return next_cargo, ships_to_send, None


def clamp_transport_step2_spice(
    state: GameState,
    act: PlannedAction,
    *,
    send_html: str,
    send_soup: BeautifulSoup,
    ships_to_send: Mapping[str, int],
    cargo: Resources | None,
    coords_s: str,
) -> tuple[Resources | None, ExecutionResult | None]:
    """Guard live Step 2 ``TRANSPORT`` Spice against breaching the origin escape-fuel pad floor."""
    if cargo is None or cargo.spice <= 0:
        return cargo, None
    hdr_res = parse_header_resources(send_html)
    origin = next((p for p in (state.planets or ()) if p.planet_id == act.planet_id), None) or state.active_planet()
    if hdr_res is None and (origin is None or origin.resources.spice <= 0):
        return cargo, None
    live_spice = max(
        0, int(hdr_res.spice if hdr_res is not None else (origin.resources.spice if origin is not None else 0))
    )
    step2_fuel = parse_step2_escape_fuel(send_html, send_soup, default_reserve_spice=0)
    cfg_floor, lookahead_min = resolve_escape_fuel_settings(state)
    pad_floor = compute_planet_escape_fuel_floor(
        state,
        origin,
        exclude_ships=ships_to_send,
        configured_floor_override=cfg_floor,
        lookahead_minutes_override=lookahead_min,
    ).floor_spice
    allowed_spice = max(0, live_spice - step2_fuel - pad_floor)
    if cargo.spice <= allowed_spice:
        return cargo, None
    eff_cargo = replace(cargo, spice=allowed_spice)
    if eff_cargo.is_zero():
        msg = (
            f"Aborted: Transport from [{coords_s}] would breach escape fuel pad floor "
            f"({catalog.fmt_compact_int(pad_floor)} Spice)."
        )
        return None, ExecutionResult(executed=False, dry_run=False, action=act, message=msg)
    return eff_cargo, None


def attach_escape_cargo_details(res: ExecutionResult, plan: EscapeCargoPlan | None) -> ExecutionResult:
    """Record what an Escape flight loaded (or would load) and the live stock it was packed from."""
    if plan is None:
        return res
    return replace(res, details={**(res.details or {}), "escape_cargo": plan.as_details()})


def resolve_step2_effective_cargo(
    state: GameState,
    act: PlannedAction,
    *,
    mission_kind: str,
    send_html: str,
    send_soup: BeautifulSoup,
    ships_to_send: Mapping[str, int],
    cargo: Resources | None,
    coords_s: str,
    esc_plan: EscapeCargoPlan | None,
) -> tuple[Resources | None, ExecutionResult | None]:
    """Compute final Step 2 cargo for Escape flights or pad-floor-clamped Transport flights."""
    if mission_kind == "TRANSPORT":
        return clamp_transport_step2_spice(
            state,
            act,
            send_html=send_html,
            send_soup=send_soup,
            ships_to_send=ships_to_send,
            cargo=cargo,
            coords_s=coords_s,
        )
    return (esc_plan.cargo if esc_plan is not None else cargo), None


def enrich_escape_or_fuel_abort(
    res: ExecutionResult,
    *,
    state: GameState,
    action: PlannedAction,
    mission_kind: str,
    ships_to_send: Mapping[str, int],
    page_html: str = "",
    send_html: str = "",
    send_soup: BeautifulSoup | None = None,
) -> ExecutionResult:
    """Attach live dispatched ship counts and exact Spice shortfall details to Escape/fuel aborts."""
    if res.executed or res.dry_run:
        return res
    details = dict(res.details or {})
    clean_ships = {str(k): int(v) for k, v in ships_to_send.items() if int(v) > 0}
    if mission_kind == "ESCAPE" and clean_ships and "ships" not in details:
        details["ships"] = clean_ships

    err_txt = f"{res.validation_error or ''} {res.message or ''}".lower()
    is_fuel_err = any(tok in err_txt for tok in _FUEL_ERR_MARKERS) or (
        "not enough" in err_txt and any(u in err_txt for u in ("fuel", "spice", "deuterium", "treibstoff"))
    )
    new_msg = res.message
    if is_fuel_err:
        origin = next((p for p in (state.planets or ()) if int(p.planet_id) == int(action.planet_id)), None)
        if origin is None:
            origin = state.active_planet()
        hdr_res = parse_header_resources(send_html) if send_html else None
        if hdr_res is None and page_html:
            hdr_res = parse_header_resources(page_html)
        have_spice = (
            max(0, int(hdr_res.spice))
            if hdr_res is not None
            else (max(0, int(origin.resources.spice)) if origin is not None else 0)
        )
        live_fuel = 0
        if send_html:
            eff_soup = send_soup if send_soup is not None else BeautifulSoup(send_html, "html.parser")
            live_fuel = parse_step2_escape_fuel(send_html, eff_soup, default_reserve_spice=0)
        if live_fuel <= 0 and page_html:
            live_fuel = parse_step2_escape_fuel(
                page_html, BeautifulSoup(page_html, "html.parser"), default_reserve_spice=0
            )
        orig_c = normalize_coords(str(action.planet_coords or (origin.coords if origin is not None else "") or ""))
        dest_c = normalize_coords(extract_coords_from_text(str(action.target_name or "")) or "") or orig_c
        est_fuel = estimate_escape_fuel_spice(
            clean_ships, origin_coords=orig_c, dest_coords=dest_c, researches=state.researches
        )
        need_fuel = live_fuel if live_fuel > 0 else est_fuel
        missing_spice = max(0, need_fuel - have_spice) if need_fuel > 0 else 0
        if need_fuel > 0 and "missing " not in new_msg.lower():
            base_msg = new_msg.rstrip().rstrip(".")
            if missing_spice > 0:
                new_msg = (
                    f"{base_msg} — missing {catalog.fmt_compact_int(missing_spice)} Spice "
                    f"(need {catalog.fmt_compact_int(need_fuel)}, have {catalog.fmt_compact_int(have_spice)})."
                )
            else:
                new_msg = (
                    f"{base_msg} (estimated need {catalog.fmt_compact_int(need_fuel)}, "
                    f"have {catalog.fmt_compact_int(have_spice)} Spice)."
                )
        if need_fuel > 0:
            details["fuel_shortfall"] = {
                "missing_spice": missing_spice,
                "need_fuel": need_fuel,
                "have_spice": have_spice,
                "planet_id": int(action.planet_id),
                "planet_coords": orig_c,
            }

    if new_msg == res.message and details == (res.details or {}):
        return res
    return replace(res, message=new_msg, details=details if details else res.details)


__all__ = [
    "apply_transport_pad_floor",
    "attach_escape_cargo_details",
    "clamp_transport_step2_spice",
    "enrich_escape_or_fuel_abort",
    "refresh_step1_live_ships",
    "resolve_live_escape_ships",
    "resolve_step2_effective_cargo",
    "sync_eff_ships_out",
]
