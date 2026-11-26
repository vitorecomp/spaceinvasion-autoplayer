"""Validation, allowance guard, and action-builder helpers for `colonize` (normal and `[RK]` raid)."""

from __future__ import annotations

from collections.abc import Mapping
import re

from backend.combat.specs import raid_colony_allowance_from_internal_specs
from backend.core import catalog as game_data
from backend.core.model import (
    GameState,
    PlanetState,
    PlannedAction,
    Resources,
    extract_in_flight_raid_colonize_coords,
    normalize_planet_type,
)
from backend.parsing import format_station_ships_spec, parse_station_ships_spec
from backend.parsing.models import SHIP_SLUG_BY_KEY
from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge._helpers import parse_command_int, safe_api_int
from backend.runtime.bridge.specialization import load_specialization_meta

_CARGO_RES_KEYS: frozenset[str] = frozenset({"pig_iron", "metal", "kryptonite", "spice"})


def parse_colonize_escort_ships(raw_ships: object) -> dict[str, int]:
    """Parse optional escort ships (combined with `s8: 1`), rejecting `s9` and unknown/invalid keys."""
    if raw_ships is None:
        return {}
    escorts: dict[str, int] = {}
    if isinstance(raw_ships, Mapping):
        for raw_sk, raw_cnt in raw_ships.items():
            sk_norm = game_data.safe_key(raw_sk).strip().lower()
            if not re.fullmatch(r"s\d{1,3}", sk_norm, re.ASCII) or sk_norm not in SHIP_SLUG_BY_KEY or sk_norm == "s9":
                raise ApiRequestError(
                    f"'colonize' field 'ships' contains unsupported ship key {raw_sk!r}.",
                    field="ships",
                )
            cnt_val = (
                parse_command_int(f"ships.{sk_norm}", raw_cnt, min_val=0, max_val=game_data.MAX_JSON_SAFE_INT) or 0
            )
            if sk_norm == "s8":
                if cnt_val not in (0, 1):
                    raise ApiRequestError(
                        "'colonize' sends exactly 1 Colony ship (s8); omit 's8' or pass 1.",
                        field="ships",
                    )
                continue
            if cnt_val > 0:
                escorts[sk_norm] = cnt_val
        return escorts
    if isinstance(raw_ships, str):
        cleaned = raw_ships.strip()
        if not cleaned:
            return {}
        parsed = parse_station_ships_spec(cleaned)
        if not parsed:
            raise ApiRequestError(
                "'colonize' field 'ships' string must contain valid ship counts (e.g. '20x s3').",
                field="ships",
            )
        if parsed.get("s8", 0) not in (0, 1):
            raise ApiRequestError(
                "'colonize' sends exactly 1 Colony ship (s8); omit 's8' or pass 1.",
                field="ships",
            )
        return {k: v for k, v in parsed.items() if k not in ("s8", "s9") and v > 0}
    raise ApiRequestError(
        "'colonize' field 'ships' must be a ship-count mapping (e.g. {'s3': 20}) or string spec.",
        field="ships",
    )


def parse_colonize_cargo(raw_cargo: object) -> Resources:
    """Parse optional starter cargo resources (`pig_iron`, `metal`, `kryptonite`, `spice`)."""
    if raw_cargo is None:
        return Resources()
    if not isinstance(raw_cargo, Mapping):
        raise ApiRequestError(
            "'colonize' field 'cargo' must be an object with pig_iron/metal/kryptonite/spice.",
            field="cargo",
        )
    unknown = [str(k) for k in raw_cargo if str(k) not in _CARGO_RES_KEYS]
    if unknown:
        raise ApiRequestError(
            f"'colonize' field 'cargo' contains unknown key(s): {', '.join(unknown)}.",
            field="cargo",
        )
    return Resources(
        pig_iron=parse_command_int(
            "cargo.pig_iron", raw_cargo.get("pig_iron", 0), min_val=0, max_val=game_data.MAX_JSON_SAFE_INT
        )
        or 0,
        metal=parse_command_int(
            "cargo.metal", raw_cargo.get("metal", 0), min_val=0, max_val=game_data.MAX_JSON_SAFE_INT
        )
        or 0,
        kryptonite=parse_command_int(
            "cargo.kryptonite", raw_cargo.get("kryptonite", 0), min_val=0, max_val=game_data.MAX_JSON_SAFE_INT
        )
        or 0,
        spice=parse_command_int(
            "cargo.spice", raw_cargo.get("spice", 0), min_val=0, max_val=game_data.MAX_JSON_SAFE_INT
        )
        or 0,
    )


def select_colonize_origin_planet(
    bridge: BrowserBridgeFacade,
    state: GameState,
    pid: int | None,
    escort_ships: Mapping[str, int],
) -> PlanetState:
    """Pick origin planet: explicit `pid`, else non-raid planet holding `s8` + escorts, else any `s8` planet."""
    if pid is not None:
        return bridge.ctx.resolve_planet(state, pid)

    def _has_s8_and_escorts(planet: PlanetState) -> bool:
        if safe_api_int(planet.ships.get("s8", 0)) <= 0:
            return False
        return all(safe_api_int(planet.ships.get(sk, 0)) >= qty for sk, qty in escort_ships.items())

    col_p = (
        next((p for p in state.planets if normalize_planet_type(p) != "raid" and _has_s8_and_escorts(p)), None)
        or next(
            (p for p in state.planets if normalize_planet_type(p) != "raid" and safe_api_int(p.ships.get("s8", 0)) > 0),
            None,
        )
        or next((p for p in state.planets if safe_api_int(p.ships.get("s8", 0)) > 0), None)
    )
    return col_p or bridge.ctx.resolve_planet(state, None)


def check_raid_colony_allowance_error(bridge: BrowserBridgeFacade, state: GameState) -> str | None:
    """Return an abort message if the Fleeter raid-colony allowance from `internalSpecs` is unknown or used up."""
    spec_meta = load_specialization_meta(bridge.ctx)
    allowance = raid_colony_allowance_from_internal_specs(spec_meta)
    if allowance is None:
        return (
            "Aborted: raid-colony allowance is unknown because internalSpecs has not been read yet "
            "(run specialization_status first)."
        )
    owned_raid = sum(1 for p in state.planets if normalize_planet_type(p) == "raid")
    inflight_raid = len(extract_in_flight_raid_colonize_coords(state))
    used_raid = owned_raid + inflight_raid
    if used_raid >= allowance:
        return (
            f"Aborted: raid-colony allowance is used up ({used_raid}/{allowance}; "
            f"owned={owned_raid}, in_flight={inflight_raid})."
        )
    return None


def build_colonize_planned_action(
    planet: PlanetState,
    norm_target: str,
    *,
    raid_colony: bool,
    inspect: bool,
    escort_ships: Mapping[str, int],
    cargo_res: Resources,
) -> PlannedAction:
    """Construct the canonical `COLONIZE` or `COLONIZE_INSPECT` `PlannedAction`."""
    escort_spec = format_station_ships_spec(escort_ships) if escort_ships else ""
    if raid_colony:
        tname = f"Raid-Colony -> {norm_target}" + (f" [{escort_spec}]" if escort_spec else "")
        base_rsn = "API raid-colony inspect" if inspect else "API raid-colony command"
        reason = f"{base_rsn} [COLONIZE-RK]" + (f" [Escort: {escort_spec}]" if escort_spec else "")
    else:
        tname = f"Colonize -> {norm_target}" + (f" [{escort_spec}]" if escort_spec else "")
        base_rsn = "API colonize inspect" if inspect else "API colonize command"
        reason = f"{base_rsn} [Escort: {escort_spec}]" if escort_spec else base_rsn
    return PlannedAction(
        priority="P2",
        kind="COLONIZE_INSPECT" if inspect else "COLONIZE",
        planet_id=planet.planet_id,
        planet_coords=planet.coords,
        target_id=8,
        target_level=1,
        target_name=tname,
        cost=cargo_res,
        reason=reason,
        executable_now=True,
    )


__all__ = [
    "build_colonize_planned_action",
    "check_raid_colony_allowance_error",
    "parse_colonize_cargo",
    "parse_colonize_escort_ships",
    "select_colonize_origin_planet",
]
