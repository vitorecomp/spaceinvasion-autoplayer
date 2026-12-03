"""`@command("event_flight")` handler for 2D Galaxy `#flight-event` (Santa / Treasure Hunt)."""

from __future__ import annotations

from dataclasses import dataclass, replace
import re

from backend.core.coords import normalize_coords
from backend.core.flight_math import estimate_fleet_flight_seconds
from backend.core.hostile_alerts import resolve_hostile_locked_planet_ids
from backend.core.model import GameState, PlanetState, PlannedAction, normalize_planet_type
from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.api.handlers._browser_session import BrowserCommandSession, run_browser_command
from backend.runtime.api.handlers._exec_fleet_helpers import aborted_action_response, apply_command_provenance
from backend.runtime.api.registry import CommandRegistry
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge._helpers import parse_command_int, safe_api_int


@dataclass(frozen=True)
class EventFlightParams:
    """Parameters for `event_flight`."""

    target_coords: object = None
    quantity: object = 1
    planet_id: object = None
    reason: object = None
    priority: object = None
    manual_queue_id: object = None
    dry_run: bool = False
    refresh: bool = False


def _select_event_flight_origin(
    bridge: BrowserBridgeFacade,
    state: GameState,
    pid: int | None,
    *,
    target_coords: str,
    qty: int,
) -> PlanetState:
    if pid is not None:
        return bridge.ctx.resolve_planet(state, pid)
    candidates = [
        p for p in state.planets if normalize_planet_type(p) != "raid" and safe_api_int(p.ships.get("s10", 0), 0) >= qty
    ]
    if not candidates:
        return bridge.ctx.resolve_planet(state, None)

    def _flight_key(p: PlanetState) -> tuple[float, int]:
        orig = normalize_coords(p.coords or "")
        fl_s = (
            estimate_fleet_flight_seconds(
                orig, target_coords, {"s10": qty}, researches=state.researches, round_trip=True
            )
            if orig
            else 0.0
        )
        return (float(fl_s) if fl_s > 0.0 else 1e12, int(p.planet_id))

    return min(candidates, key=_flight_key)


def _cmd_event_flight(bridge: BrowserBridgeFacade, params: EventFlightParams) -> dict[str, object]:
    def _run(session: BrowserCommandSession) -> dict[str, object]:
        if not isinstance(params.target_coords, str):
            raise ApiRequestError("'event_flight' command requires 'target_coords' formatted as GG:SSS:PP.")
        target_coords = params.target_coords.strip()
        if not re.fullmatch(r"\d{1,2}:\d{1,3}:\d{1,2}", target_coords, re.ASCII):
            raise ApiRequestError("'event_flight' command requires 'target_coords' formatted as GG:SSS:PP.")
        norm_target = normalize_coords(target_coords)
        qty = parse_command_int("quantity", params.quantity, min_val=1, max_val=9)
        assert qty is not None
        pid = parse_command_int("planet_id", params.planet_id, allow_none=True, min_val=1, max_val=2**63 - 1)
        state = session.resolve_fleet_command_state(pid, is_spy=True)
        planet = _select_event_flight_origin(bridge, state, pid, target_coords=norm_target, qty=qty)
        prio = "P1" if bool(bridge.ctx.strategy_config.full_events_mode) else "P2"
        if any(normalize_coords(p.coords) == norm_target for p in state.planets):
            planned_own = PlannedAction(
                priority=prio,
                kind="EVENT_FLIGHT",
                planet_id=planet.planet_id,
                planet_coords=planet.coords,
                target_id=10,
                target_level=qty,
                target_name=f"{norm_target} (Event Planet)",
                reason="Own colony safety check",
                executable_now=False,
            )
            return aborted_action_response(
                bridge,
                cmd="event_flight",
                dry_run=params.dry_run,
                message=f"Aborted: {norm_target} is one of your own planets.",
                planned=planned_own,
                state=state,
            )

        planned = apply_command_provenance(
            PlannedAction(
                priority=prio,
                kind="EVENT_FLIGHT",
                planet_id=planet.planet_id,
                planet_coords=planet.coords,
                target_id=10,
                target_level=qty,
                target_name=f"{norm_target} (Event Planet)",
                reason="API event_flight command",
                executable_now=True,
            ),
            cmd="event_flight",
            reason=params.reason,
            priority=params.priority,
            manual_queue_id=params.manual_queue_id,
        )
        if not params.dry_run:
            avail_s10 = safe_api_int(planet.ships.get("s10", 0), 0)
            if avail_s10 < qty:
                return aborted_action_response(
                    bridge,
                    cmd="event_flight",
                    dry_run=False,
                    validated=True,
                    message=f"Aborted: insufficient spy probes (s10) on [{planet.coords}] ({avail_s10} < {qty}).",
                    planned=replace(planned, executable_now=False),
                    state=state,
                )
            if planet.planet_id in resolve_hostile_locked_planet_ids(state):
                return aborted_action_response(
                    bridge,
                    cmd="event_flight",
                    dry_run=False,
                    validated=True,
                    message=f"Aborted: origin [{planet.coords}] is locked by an active hostile attack alert.",
                    planned=replace(planned, executable_now=False),
                    state=state,
                )
        return bridge.execute_and_summarize_browser(
            "event_flight", session.exec_client(planned), state, planned, dry_run=params.dry_run
        )

    return run_browser_command(bridge, "event_flight", {"dry_run": params.dry_run, "refresh": params.refresh}, _run)


def register_event_flight_handlers(registry: CommandRegistry[BrowserBridgeFacade]) -> None:
    """Register the `event_flight` command."""
    registry.command(
        "event_flight",
        needs_browser=True,
        mutates=True,
        summary="Dispatch spy probe(s) via 2D Galaxy #flight-event (Santa / Treasure Hunt) to an event planet.",
        params=EventFlightParams,
    )(_cmd_event_flight)


__all__ = ["EventFlightParams", "register_event_flight_handlers"]
