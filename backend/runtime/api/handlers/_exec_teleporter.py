"""Guarded operator `teleporter_inspect` and `teleporter_jump` API command handlers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import re

from backend.core import catalog as game_data
from backend.core.model import PlannedAction, Resources
from backend.parsing import format_station_ships_spec, parse_station_ships_spec
from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.api.handlers._browser_session import BrowserCommandSession, run_browser_command
from backend.runtime.api.registry import CommandRegistry
from backend.runtime.api.validation import ApiRequestError, FieldBounds
from backend.runtime.bridge._helpers import parse_command_int, sanitize_json_dict

_VALID_CARGO_KEYS: frozenset[str] = frozenset({"pig_iron", "metal", "kryptonite", "spice"})
_SHIP_NUM_RE = re.compile(r"^s?(\d{1,3})$", re.ASCII)


@dataclass(frozen=True)
class TeleporterInspectParams:
    """Parameters for `teleporter_inspect`."""

    planet_id: int | None = field(
        default=None,
        metadata={
            "bounds": FieldBounds(
                min_val=1,
                max_val=2**63 - 1,
                description="Planet ID to inspect (`internalDetail&type=building&id=18`); defaults to active planet.",
            )
        },
    )
    activate: bool = False
    include_economy: bool = False
    dry_run: bool = True


@dataclass(frozen=True)
class TeleporterJumpParams:
    """Parameters for `teleporter_jump` (single jump, dry_run defaults to true)."""

    from_planet_id: int = field(
        metadata={"bounds": FieldBounds(min_val=1, max_val=2**63 - 1, description="Origin planet ID.")}
    )
    to_planet_id: int = field(
        metadata={"bounds": FieldBounds(min_val=1, max_val=2**63 - 1, description="Destination planet ID.")}
    )
    ships: object = None
    cargo: object = None
    activate_missing: bool = False
    dry_run: bool = True


def _validate_jump_ships(raw_ships: object) -> dict[str, int]:
    clean: dict[str, int] = {}
    if isinstance(raw_ships, Mapping):
        for raw_k, raw_v in raw_ships.items():
            k_norm = str(raw_k or "").strip().lower()
            m_num = _SHIP_NUM_RE.fullmatch(k_norm)
            if m_num:
                skey = f"s{int(m_num.group(1))}"
            else:
                unit = game_data.resolve_unit("ships", k_norm)
                u_slug = unit.get("slug") if isinstance(unit, Mapping) else None
                skey = next((k for k, v in game_data.SHIP_SLUG_BY_KEY.items() if v == u_slug), "")
            if skey not in game_data.SHIP_SLUG_BY_KEY:
                raise ApiRequestError(f"Unknown ship key {raw_k!r} in 'ships'.", field="ships")
            if skey == game_data.SOLAR_CELL_KEY:
                raise ApiRequestError("Orbital solar cells ('s9') cannot be teleported.", field="ships")
            cnt = parse_command_int(f"ships.{skey}", raw_v, min_val=0, max_val=game_data.MAX_JSON_SAFE_INT) or 0
            if cnt > 0:
                clean[skey] = clean.get(skey, 0) + cnt
    elif isinstance(raw_ships, str) and raw_ships.strip():
        parsed = parse_station_ships_spec(raw_ships)
        if not parsed:
            raise ApiRequestError("'teleporter_jump' field 'ships' could not be parsed.", field="ships")
        for skey, cnt in parsed.items():
            if skey not in game_data.SHIP_SLUG_BY_KEY or skey == game_data.SOLAR_CELL_KEY:
                raise ApiRequestError(f"Unsupported ship {skey!r} in 'ships'.", field="ships")
            if cnt > 0:
                clean[skey] = cnt
    else:
        raise ApiRequestError("'teleporter_jump' requires a non-empty 'ships' dictionary or spec.", field="ships")
    if not clean:
        raise ApiRequestError("'teleporter_jump' requires at least one ship with count > 0.", field="ships")
    return clean


def _validate_jump_cargo(raw_cargo: object) -> Resources:
    if raw_cargo is None:
        return Resources()
    if not isinstance(raw_cargo, Mapping):
        raise ApiRequestError("'teleporter_jump' field 'cargo' must be a resource dictionary.", field="cargo")
    vals: dict[str, int] = {k: 0 for k in _VALID_CARGO_KEYS}
    for raw_k, raw_v in raw_cargo.items():
        k_s = str(raw_k or "").strip().lower()
        if k_s not in _VALID_CARGO_KEYS:
            raise ApiRequestError(f"Unknown cargo resource {raw_k!r} in 'cargo'.", field="cargo")
        amt = parse_command_int(f"cargo.{k_s}", raw_v, min_val=0, max_val=game_data.MAX_JSON_SAFE_INT)
        vals[k_s] = amt if amt is not None else 0
    return Resources(
        pig_iron=vals["pig_iron"],
        metal=vals["metal"],
        kryptonite=vals["kryptonite"],
        spice=vals["spice"],
    )


def _cmd_teleporter_inspect(bridge: BrowserBridgeFacade, params: TeleporterInspectParams) -> dict[str, object]:
    def _run(session: BrowserCommandSession) -> dict[str, object]:
        state = session.cached_or_fetch(
            include_buildings=False, include_research=False, include_shipyard=False, include_home=False
        )
        planet = bridge.ctx.resolve_planet(state, params.planet_id)
        planned = PlannedAction(
            priority="P2",
            kind="TELEPORTER_INSPECT",
            planet_id=planet.planet_id,
            planet_coords=planet.coords,
            target_id=1 if params.activate else 0,
            target_name=f"Teleporter inspect [{planet.coords}]",
            target_level=1 if params.include_economy else 0,
            reason=f"Operator teleporter_inspect [{planet.coords}] (activate={params.activate})",
            executable_now=True,
        )
        live_client = session.get_client()
        out = bridge.execute_and_summarize_browser(
            "teleporter_inspect", live_client, state, planned, dry_run=params.dry_run
        )
        if bridge.ctx.db is not None or out.get("teleporter") is not None:
            bridge.publish_snapshot()
        return sanitize_json_dict(out)

    return run_browser_command(
        bridge,
        "teleporter_inspect",
        {"planet_id": params.planet_id, "activate": params.activate, "dry_run": params.dry_run, "refresh": False},
        _run,
    )


def _cmd_teleporter_jump(bridge: BrowserBridgeFacade, params: TeleporterJumpParams) -> dict[str, object]:
    if params.from_planet_id == params.to_planet_id:
        raise ApiRequestError(
            "'teleporter_jump' requires different 'from_planet_id' and 'to_planet_id'.", field="to_planet_id"
        )
    clean_ships = _validate_jump_ships(params.ships)
    cargo = _validate_jump_cargo(params.cargo)
    ships_spec = format_station_ships_spec(clean_ships)

    def _run(session: BrowserCommandSession) -> dict[str, object]:
        state = session.cached_or_fetch(
            include_buildings=False, include_research=False, include_shipyard=False, include_home=False
        )
        src = bridge.ctx.resolve_planet(state, params.from_planet_id)
        dst = bridge.ctx.resolve_planet(state, params.to_planet_id)
        planned = PlannedAction(
            priority="P2",
            kind="TELEPORTER_JUMP",
            planet_id=src.planet_id,
            planet_coords=src.coords,
            target_id=dst.planet_id,
            target_name=f"Teleporter [{dst.coords}] {ships_spec}",
            target_level=1 if params.activate_missing else 0,
            cost=cargo,
            reason=f"Operator teleporter_jump [{src.coords}] -> [{dst.coords}] ({ships_spec})",
            executable_now=True,
        )
        live_client = session.get_client()
        out = bridge.execute_and_summarize_browser(
            "teleporter_jump", live_client, state, planned, dry_run=params.dry_run
        )
        bridge.publish_snapshot()
        return sanitize_json_dict(out)

    return run_browser_command(
        bridge,
        "teleporter_jump",
        {
            "from_planet_id": params.from_planet_id,
            "to_planet_id": params.to_planet_id,
            "dry_run": params.dry_run,
            "refresh": False,
        },
        _run,
    )


def register_teleporter_handlers(registry: CommandRegistry[BrowserBridgeFacade]) -> None:
    """Register guarded operator `teleporter_inspect` and `teleporter_jump` commands."""
    registry.command(
        "teleporter_inspect",
        needs_browser=True,
        mutates=True,
        summary="Inspect Teleporter (b18) status, redacted DOM HTML, or activate a >=50k free portal (dry_run defaults to true).",
        params=TeleporterInspectParams,
    )(_cmd_teleporter_inspect)
    registry.command(
        "teleporter_jump",
        needs_browser=True,
        mutates=True,
        summary="Dry-run or execute one Teleporter fleet jump between two portals (dry_run defaults to true).",
        params=TeleporterJumpParams,
    )(_cmd_teleporter_jump)


__all__ = ["TeleporterInspectParams", "TeleporterJumpParams", "register_teleporter_handlers"]
