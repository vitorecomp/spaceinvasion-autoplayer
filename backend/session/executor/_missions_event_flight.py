"""2D Galaxy `#flight-event` (Santa / Treasure Hunt) mission execution for `MissionRunner`."""

from __future__ import annotations

from collections.abc import Mapping
import contextlib
from dataclasses import replace
import logging
import re
import time
from typing import Protocol, runtime_checkable

from backend.core import catalog
from backend.core.coords import normalize_coords
from backend.core.model import PlannedAction
from backend.parsing.galaxy import parse_galaxy_system_html
from backend.parsing.models import GalaxySlot, GameState, QueueJob
from backend.session.client._galaxy_compact_dom import CompactGalaxyProbe
from backend.session.client._galaxy_spy import preflight_2d_probe_scope
from backend.session.client._protocols import is_real_selenium_driver
from backend.session.executor._fleet_step1 import BuildUpdatedStateFn, NavigateAndSelectFn
from backend.session.executor._missions_helpers import find_origin_planet
from backend.session.executor._missions_quick_spy import (
    _is_non_2d_galaxy_frame,
    overview_for_2d_dispatch_update,
    prepare_planet_for_2d_dispatch,
    read_2d_hauptframe_preflight,
)
from backend.session.executor._planet_state import skip_menu_overlay_scope
from backend.session.executor._protocols import BrowserClientLike, ExecutorContext
from backend.session.executor._types import ExecutionResult, safe_str

_LOGGER = logging.getLogger(__name__)
_TARGET_COORDS_RE = re.compile(r"(\d{1,2}):(\d{1,3}):(\d{1,2})", re.ASCII)


@runtime_checkable
class _EventFlightDispatchClient(Protocol):
    def dispatch_galaxy_event(
        self,
        *,
        galaxy: int,
        system: int,
        position: int,
        quantity: int = 1,
        priority: str = "interactive",
        expected_origin_coords: str = "",
        dry_run: bool = False,
    ) -> Mapping[str, object]: ...


def _build_event_flight_updated_state(
    state: GameState,
    action: PlannedAction,
    updated_state: GameState | None,
    ev_res: Mapping[str, object],
    *,
    t_gal: int,
    t_sys: int,
    t_pos: int,
    qty: int,
) -> GameState | None:
    if updated_state is None:
        return None
    prev_origin = find_origin_planet(state, action.planet_id)
    prev_s10 = catalog.safe_int(prev_origin.ships.get("s10", 0), 0) if prev_origin is not None else 0
    raw_rem = ev_res.get("remaining_probes")
    rem_probes = int(raw_rem) if isinstance(raw_rem, int) and not isinstance(raw_rem, bool) and raw_rem >= 0 else None
    planets_out = list(updated_state.planets)
    for idx, planet in enumerate(planets_out):
        if planet.planet_id != action.planet_id:
            continue
        cur_s10 = catalog.safe_int(planet.ships.get("s10", 0), 0)
        new_s10 = cur_s10
        if rem_probes is not None and (cur_s10 >= prev_s10 or rem_probes < cur_s10):
            new_s10 = max(0, rem_probes)
        elif cur_s10 >= prev_s10 and cur_s10 > 0:
            new_s10 = max(0, cur_s10 - qty)
        if new_s10 != cur_s10:
            new_ships = dict(planet.ships)
            new_ships["s10"] = new_s10
            planets_out[idx] = replace(planet, ships=new_ships)
        break
    orig_coords = normalize_coords(str(action.planet_coords or (prev_origin.coords if prev_origin is not None else "")))
    dest_coords = f"{t_gal:02d}:{t_sys:03d}:{t_pos:02d}"
    label = str(ev_res.get("event_label") or "").strip() or "Santa-Flight"
    synth_job = QueueJob(
        category="fleet",
        name=f"{label} → [{dest_coords}]",
        remaining_text="in transit",
        remaining_seconds=1800.0,
        finish_ts=round(time.time() + 1800.0, 3),
        queue_slot=1,
        detail=f"Outbound · {qty}x s10",
        origin_coords=orig_coords,
    )
    return replace(
        updated_state,
        planets=tuple(planets_out),
        active_queues=tuple(list(updated_state.active_queues or ()) + [synth_job]),
    )


def _parse_slots_from_result(ev_res: Mapping[str, object], *, t_gal: int, t_sys: int) -> list[GalaxySlot]:
    html = str(ev_res.get("html") or "")
    if not html:
        return []
    with contextlib.suppress(ValueError, TypeError, KeyError, AttributeError):
        return list(
            parse_galaxy_system_html(
                html,
                galaxy=catalog.safe_int(ev_res.get("galaxy"), t_gal) or t_gal,
                system=catalog.safe_int(ev_res.get("system"), t_sys) or t_sys,
            )
        )
    return []


def _abort(
    action: PlannedAction,
    message: str,
    *,
    validation_error: str,
    validated: bool = False,
    details: dict[str, object] | None = None,
) -> ExecutionResult:
    return ExecutionResult(
        executed=False,
        dry_run=False,
        action=action,
        message=message,
        validated=validated,
        validation_error=validation_error,
        details=details,
    )


def _validate_and_prepare_event_flight(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    state: GameState,
    action: PlannedAction,
    *,
    active_planet_confirmed: bool,
    navigate_and_select_fn: NavigateAndSelectFn,
) -> tuple[
    tuple[int, int, int, str, int, str, CompactGalaxyProbe | None, str] | None,
    ExecutionResult | None,
]:
    tname_s, reason_s = safe_str(action.target_name), safe_str(action.reason)
    m_coords = _TARGET_COORDS_RE.search(tname_s) or _TARGET_COORDS_RE.search(reason_s)
    if m_coords is None:
        return None, _abort(
            action,
            f"Aborted: EVENT_FLIGHT missing target coordinates in [{tname_s}].",
            validation_error="missing_target_coords",
        )
    t_gal, t_sys, t_pos = int(m_coords.group(1)), int(m_coords.group(2)), int(m_coords.group(3))
    target_coords = f"{t_gal:02d}:{t_sys:03d}:{t_pos:02d}"
    qty = max(1, min(9, catalog.safe_int(action.target_level, 1)))
    origin = find_origin_planet(state, action.planet_id)
    avail_s10 = catalog.safe_int(origin.ships.get("s10", 0), 0) if origin is not None else 0
    if origin is not None and avail_s10 < qty:
        return None, _abort(
            action,
            f"Aborted: insufficient s10 spy probes on [{safe_str(action.planet_coords)}] ({avail_s10} < {qty}).",
            validation_error="insufficient_s10",
            details={"target_coords": target_coords, "available_s10": avail_s10, "quantity": qty},
        )
    is_bare_mock = "unittest.mock" in type(client).__module__ and "dispatch_galaxy_event" not in vars(client)
    if not isinstance(client, _EventFlightDispatchClient) or is_bare_mock:
        return None, _abort(
            action,
            "Aborted: browser client does not support 2D Galaxy #flight-event dispatch.",
            validation_error="event_flight_unsupported",
            details={"target_coords": target_coords},
        )
    cur_url, cur_html, cur_probe = read_2d_hauptframe_preflight(client)
    if _is_non_2d_galaxy_frame(cur_url, cur_html):
        return None, _abort(
            action,
            "Aborted: current Galaxy view is non-2D; #flight-event requires 2D Galaxy Bar.",
            validation_error="non_2d_galaxy",
            details={"target_coords": target_coords},
        )
    stayed_on_planet, abort_res = prepare_planet_for_2d_dispatch(
        ctx,
        client,
        state,
        action,
        cur_html=cur_html,
        active_planet_confirmed=active_planet_confirmed,
        navigate_and_select_fn=navigate_and_select_fn,
    )
    if abort_res is not None:
        return None, abort_res
    expected_orig = normalize_coords(str(action.planet_coords or (origin.coords if origin is not None else "")))
    return (
        t_gal,
        t_sys,
        t_pos,
        target_coords,
        qty,
        expected_orig,
        cur_probe if stayed_on_planet else None,
        cur_html if stayed_on_planet else "",
    ), None


def _finalize_event_flight_result(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    state: GameState,
    action: PlannedAction,
    ev_res: Mapping[str, object],
    *,
    t_gal: int,
    t_sys: int,
    t_pos: int,
    target_coords: str,
    qty: int,
    build_updated_state_fn: BuildUpdatedStateFn,
) -> tuple[ExecutionResult, list[GalaxySlot]]:
    slots = _parse_slots_from_result(ev_res, t_gal=t_gal, t_sys=t_sys)
    raw_max, raw_used = ev_res.get("slots_max"), ev_res.get("slots_used")
    obs_avail = int(raw_max) if isinstance(raw_max, int) and not isinstance(raw_max, bool) and raw_max >= 0 else None
    obs_filled = (
        int(raw_used) if isinstance(raw_used, int) and not isinstance(raw_used, bool) and raw_used >= 0 else None
    )
    details: dict[str, object] = {
        "target_coords": target_coords,
        "quantity": qty,
        "target_gone": bool(ev_res.get("target_gone", False)),
        "target_still_event_planet": bool(
            ev_res.get("target_still_event_planet", not ev_res.get("target_gone", False))
        ),
        "event_label": str(ev_res.get("event_label") or ""),
        "confirmation_reason": str(ev_res.get("confirmation_reason") or ""),
        "remaining_probes": ev_res.get("remaining_probes"),
        "error": str(ev_res.get("error") or ""),
        "slots_count": len(slots),
    }
    if ev_res.get("started"):
        ctx.executed_timestamps.append(ctx.clock())
        updated = overview_for_2d_dispatch_update(client, state, action.planet_id)
        with skip_menu_overlay_scope(True):
            merged_state = build_updated_state_fn(client, state, action, updated, is_fleet=True)
        updated_state = _build_event_flight_updated_state(
            state,
            action,
            merged_state,
            ev_res,
            t_gal=t_gal,
            t_sys=t_sys,
            t_pos=t_pos,
            qty=qty,
        )
        label = str(details["event_label"] or "Santa/Event flight")
        return (
            ExecutionResult(
                executed=True,
                dry_run=False,
                action=action,
                message=(
                    f"Dispatched {label} ({qty}x s10) via 2D Galaxy #flight-event to "
                    f"[{target_coords}] from [{safe_str(action.planet_coords)}]."
                ),
                updated_state=updated_state,
                observed_fleet_slots_available=obs_avail,
                observed_fleet_slots_filled=obs_filled,
                details=details,
            ),
            slots,
        )
    err_txt = str(ev_res.get("error") or "").strip() or "2D Galaxy #flight-event dispatch failed"
    return (
        ExecutionResult(
            executed=False,
            dry_run=False,
            action=action,
            message=f"Aborted: {err_txt}.",
            validated=not bool(ev_res.get("target_gone", False)),
            validation_error=err_txt,
            observed_fleet_slots_available=obs_avail,
            observed_fleet_slots_filled=obs_filled,
            details=details,
        ),
        slots,
    )


def _log_outer_event_flight_slow(
    driver: object,
    target_coords: str,
    times: tuple[float, float, float, float],
    *,
    started: bool,
) -> None:
    if not is_real_selenium_driver(driver):
        return
    t0, t_prep, t_disp, t_fin = times
    total_s = t_fin - t0
    if total_s < 4.0:
        return
    log_fn = _LOGGER.warning if total_s >= 8.0 else _LOGGER.info
    log_fn(
        "execute_event_flight.slow target=%s total_ms=%d prep_ms=%d dispatch_ms=%d finalize_ms=%d started=%s",
        target_coords,
        round(total_s * 1000),
        round((t_prep - t0) * 1000),
        round((t_disp - t_prep) * 1000),
        round((t_fin - t_disp) * 1000),
        started,
    )


def execute_event_flight(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    state: GameState,
    action: PlannedAction,
    *,
    active_planet_confirmed: bool,
    navigate_and_select_fn: NavigateAndSelectFn,
    build_updated_state_fn: BuildUpdatedStateFn,
) -> tuple[ExecutionResult, list[GalaxySlot]]:
    """Execute one `EVENT_FLIGHT` via 2D Galaxy `#flight-event` and return `(result, parsed_slots)`."""
    t0 = time.monotonic()
    prepared, abort_res = _validate_and_prepare_event_flight(
        ctx,
        client,
        state,
        action,
        active_planet_confirmed=active_planet_confirmed,
        navigate_and_select_fn=navigate_and_select_fn,
    )
    if abort_res is not None or prepared is None:
        return abort_res or _abort(action, "Aborted.", validation_error="invalid"), []
    t_prep = time.monotonic()
    t_gal, t_sys, t_pos, target_coords, qty, expected_orig, cur_probe, cur_html = prepared
    with preflight_2d_probe_scope(client.driver, cur_probe, cur_html):
        ev_res = client.dispatch_galaxy_event(
            galaxy=t_gal,
            system=t_sys,
            position=t_pos,
            quantity=qty,
            priority="interactive",
            expected_origin_coords=expected_orig,
            dry_run=False,
        )
    t_disp = time.monotonic()
    if not isinstance(ev_res, Mapping):
        return (
            _abort(
                action,
                "Aborted: invalid response from 2D Galaxy #flight-event dispatch.",
                validation_error="invalid_response",
                details={"target_coords": target_coords},
            ),
            [],
        )
    out = _finalize_event_flight_result(
        ctx,
        client,
        state,
        action,
        ev_res,
        t_gal=t_gal,
        t_sys=t_sys,
        t_pos=t_pos,
        target_coords=target_coords,
        qty=qty,
        build_updated_state_fn=build_updated_state_fn,
    )
    _log_outer_event_flight_slow(
        client.driver, target_coords, (t0, t_prep, t_disp, time.monotonic()), started=bool(out[0].executed)
    )
    return out


__all__ = ["execute_event_flight"]
