"""Guarded `recall_fleet` API command handler (`dry_run=True` default)."""

from __future__ import annotations

from dataclasses import dataclass
import math
import re

from backend.core.coords import normalize_coords
from backend.core.escape_recall import (
    ESCAPE_RECALL_MIN_REMAINING_SECONDS,
    format_recall_fleet_reason,
)
from backend.core.model import PlannedAction
from backend.core.standing_save import normalize_escape_ships
from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.api.handlers._browser_session import BrowserCommandSession, run_browser_command
from backend.runtime.api.registry import CommandRegistry
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge._helpers import parse_command_int

_COORDS_RE = re.compile(r"^\d{1,2}:\d{1,3}:\d{1,2}$", re.ASCII)


@dataclass(frozen=True)
class RecallFleetParams:
    """Parameters for `recall_fleet`."""

    flight_id: object = None
    expected_mission: object = "Escape flight"
    expected_origin: object = None
    expected_dest: object = None
    expected_ships: object = None
    min_remaining_seconds: object = ESCAPE_RECALL_MIN_REMAINING_SECONDS
    alert_key: object = None
    launched_ts: object = None
    planet_id: object = None
    dry_run: bool = True
    refresh: bool = False


def _parse_optional_coords(field: str, raw: object) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ApiRequestError(f"'recall_fleet' field '{field}' must be a GG:SSS:PP coordinate string.")
    txt = raw.strip()
    if not txt:
        return ""
    if not _COORDS_RE.fullmatch(txt):
        raise ApiRequestError(f"'recall_fleet' field '{field}' must be formatted as GG:SSS:PP.")
    return normalize_coords(txt)


def _parse_flight_id(raw: object) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bool):
        raise ApiRequestError("'recall_fleet' field 'flight_id' must be a numeric flight ID.")
    if isinstance(raw, int):
        if raw <= 0:
            raise ApiRequestError("'recall_fleet' field 'flight_id' must be a positive integer.")
        return str(raw)
    if isinstance(raw, str):
        txt = raw.strip()
        if not txt:
            return ""
        if not txt.isdigit() or len(txt) > 20:
            raise ApiRequestError("'recall_fleet' field 'flight_id' must contain only digits.")
        return txt
    raise ApiRequestError("'recall_fleet' field 'flight_id' must be a numeric string or positive integer.")


def _parse_nonneg_float(field: str, raw: object, *, default: float) -> float:
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ApiRequestError(f"'recall_fleet' field '{field}' must be a finite number.")
    val = float(raw)
    if not math.isfinite(val) or val < 0.0:
        raise ApiRequestError(f"'recall_fleet' field '{field}' must be a non-negative finite number.")
    return val


def _cmd_recall_fleet(bridge: BrowserBridgeFacade, params: RecallFleetParams) -> dict[str, object]:
    def _run(session: BrowserCommandSession) -> dict[str, object]:
        fid = _parse_flight_id(params.flight_id)
        if params.expected_mission is not None and not isinstance(params.expected_mission, str):
            raise ApiRequestError("'recall_fleet' field 'expected_mission' must be a string.")
        exp_mission = (
            params.expected_mission.strip()
            if isinstance(params.expected_mission, str) and params.expected_mission.strip()
            else "Escape flight"
        )
        exp_origin = _parse_optional_coords("expected_origin", params.expected_origin)
        exp_dest = _parse_optional_coords("expected_dest", params.expected_dest)
        exp_ships: dict[str, int] | None = None
        if params.expected_ships is not None:
            try:
                exp_ships = normalize_escape_ships(params.expected_ships)
            except ValueError as exc:
                raise ApiRequestError(f"'recall_fleet' field 'expected_ships' invalid: {exc}") from exc
        min_rem = _parse_nonneg_float(
            "min_remaining_seconds",
            params.min_remaining_seconds,
            default=ESCAPE_RECALL_MIN_REMAINING_SECONDS,
        )
        if not fid and not (exp_origin and exp_dest and exp_ships):
            raise ApiRequestError(
                "'recall_fleet' requires 'flight_id' or all of 'expected_origin', 'expected_dest', and 'expected_ships'."
            )
        if params.alert_key is not None and not isinstance(params.alert_key, str):
            raise ApiRequestError("'recall_fleet' field 'alert_key' must be a string.")
        alert_key = params.alert_key.strip() if isinstance(params.alert_key, str) else ""
        launched_ts = _parse_nonneg_float("launched_ts", params.launched_ts, default=0.0)
        pid = parse_command_int("planet_id", params.planet_id, allow_none=True, min_val=1, max_val=2**63 - 1)

        state = session.cached_or_fetch(
            include_buildings=False,
            include_research=False,
            include_shipyard=False,
            include_home=False,
        )
        planet = None
        if pid is not None:
            planet = bridge.ctx.resolve_planet(state, pid)
        elif exp_origin:
            planet = next((p for p in state.planets if normalize_coords(p.coords) == exp_origin), None)
        if planet is None:
            planet = bridge.ctx.resolve_planet(state, None)

        reason = format_recall_fleet_reason(
            flight_id=fid,
            origin_coords=exp_origin,
            dest_coords=exp_dest,
            ships=exp_ships,
            alert_key=alert_key,
            launched_ts=launched_ts,
            expected_mission=exp_mission,
            min_remaining_seconds=min_rem,
            prefix="API recall_fleet command",
        )
        target_label = f"Recall {exp_mission}" + (f" -> {exp_dest}" if exp_dest else "") + (f" (#{fid})" if fid else "")
        planned = PlannedAction(
            priority="P1",
            kind="RECALL_FLEET",
            planet_id=planet.planet_id,
            planet_coords=exp_origin or planet.coords,
            target_id=int(fid) if fid.isdigit() else None,
            target_level=sum(exp_ships.values()) if exp_ships else None,
            target_name=target_label,
            reason=reason,
            executable_now=bool(params.dry_run or bridge.ctx.strategy_config.allow_fleetsave),
        )
        live_client = session.get_client() if params.dry_run else session.exec_client(planned)
        return bridge.execute_and_summarize_browser(
            "recall_fleet",
            live_client,
            state,
            planned,
            dry_run=params.dry_run,
            return_home=False,
        )

    return run_browser_command(bridge, "recall_fleet", {"dry_run": params.dry_run, "refresh": params.refresh}, _run)


def register_fleet_recall_handlers(registry: CommandRegistry[BrowserBridgeFacade]) -> None:
    """Register the guarded `recall_fleet` command."""
    registry.command(
        "recall_fleet",
        needs_browser=True,
        mutates=True,
        summary="Verify one outbound fleet row on internalFleet and click its Recall button (dry_run=True default).",
        params=RecallFleetParams,
    )(_cmd_recall_fleet)


__all__ = ["RecallFleetParams", "register_fleet_recall_handlers"]
