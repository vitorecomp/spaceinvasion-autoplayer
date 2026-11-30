"""Operator-only Alien Wave scan (`alien_scan`) and Black Hole attack (`alien_attack`) API handlers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import time
from typing import Protocol, runtime_checkable

from backend.core.alien_attack import pick_alien_origin_planet
from backend.core.hostile_alerts import effective_non_escape_slots
from backend.core.model import GameState, PlanetState, PlannedAction
from backend.core.standing_save_slots import (
    resolve_standing_save_bridge_now_ts,
    standing_save_relaunch_reserved_slots,
)
from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.api.handlers._browser_session import BrowserCommandSession, run_browser_command
from backend.runtime.api.handlers._exec_alien import _validate_ships_mapping
from backend.runtime.api.handlers._exec_fleet_helpers import aborted_action_response
from backend.runtime.api.registry import CommandRegistry
from backend.runtime.api.validation import ApiRequestError, FieldBounds
from backend.runtime.bridge._alien_status import record_alien_scan_result
from backend.runtime.bridge._context_init import BridgeConstants
from backend.runtime.bridge._helpers import redact_api_payload, safe_api_int, sanitize_json_dict
from backend.runtime.bridge._ledgers_fleet import effective_used_fleet_slots
from backend.session.executor import (
    execute_alien_scan_impl,
    format_alien_attack_spec,
    read_live_origin_fleet_slot_status,
)
from backend.session.executor._protocols import ExecutorContext


@runtime_checkable
class _HasExecCtx(Protocol):
    _ctx: ExecutorContext


@dataclass(frozen=True)
class AlienScanParams:
    """Parameters for `alien_scan` (accepts no required arguments)."""


@dataclass(frozen=True)
class AlienAttackParams:
    """Parameters for `alien_attack`."""

    galaxy: int = field(metadata={"bounds": FieldBounds(min_val=1, description="Target Black Hole galaxy (>= 1)")})
    system: int = field(metadata={"bounds": FieldBounds(min_val=1, description="Target Black Hole system (>= 1)")})
    planet_id: int | None = field(
        default=None,
        metadata={
            "bounds": FieldBounds(
                min_val=1,
                description="Optional origin planet ID; defaults to nearest owned planet with >= 1 free fleet slot",
            )
        },
    )
    ships: dict[str, int] | None = field(
        default=None,
        metadata={
            "bounds": FieldBounds(
                description="Optional explicit mapping of ship id -> ship count; auto-selects when omitted"
            )
        },
    )
    dry_run: bool = True
    probe: bool = False


def _free_fleet_slots_by_pid(bridge: BrowserBridgeFacade, state: GameState) -> dict[int, int]:
    now_mono = time.monotonic()
    cfg = bridge.ctx.strategy_config
    now_save = resolve_standing_save_bridge_now_ts(state)
    col_res = max(0, safe_api_int(cfg.colony_escape_reserved_slots, 1))
    out: dict[int, int] = {}
    for planet in state.planets:
        pid = int(planet.planet_id or 0)
        if pid <= 0:
            continue
        phys_sl = bridge.max_fleet_slots_for_planet_locked(planet)
        max_sl = effective_non_escape_slots(phys_sl, planet, state=state, colony_reserved=col_res)
        save_res = standing_save_relaunch_reserved_slots(
            state, planet, cfg, now_ts=now_save, physical_slots=phys_sl, colony_reserved=col_res
        )
        used_sl = effective_used_fleet_slots(bridge.ctx, state, planet)
        cd_rem = float(bridge.ctx.fleet_slot_cooldown_until.get(pid, 0.0)) - now_mono
        out[pid] = 0 if cd_rem > 0.0 else max(0, max_sl - save_res - used_sl)
    return out


def _resolve_origin_planet(
    bridge: BrowserBridgeFacade,
    state: GameState,
    params: AlienAttackParams,
) -> tuple[PlanetState | None, bool]:
    if not state.planets:
        return (None, False)
    free_by_pid = _free_fleet_slots_by_pid(bridge, state)
    if params.planet_id is not None:
        origin = next((p for p in state.planets if p.planet_id == params.planet_id), None)
        if origin is None:
            raise ApiRequestError(f"Unknown planet_id {params.planet_id}.", field="planet_id")
        return (origin, free_by_pid.get(origin.planet_id, 0) > 0)

    chosen_pid = pick_alien_origin_planet(
        state.planets,
        target_galaxy=params.galaxy,
        target_system=params.system,
        free_slots_by_pid=free_by_pid,
        active_planet_id=state.active_planet_id,
        require_free_slot=True,
    )
    if chosen_pid is not None:
        origin = next((p for p in state.planets if p.planet_id == chosen_pid), None)
        return (origin, True)

    nearest_pid = pick_alien_origin_planet(
        state.planets,
        target_galaxy=params.galaxy,
        target_system=params.system,
        free_slots_by_pid=free_by_pid,
        active_planet_id=state.active_planet_id,
        require_free_slot=False,
    )
    origin = next((p for p in state.planets if p.planet_id == nearest_pid), None) if nearest_pid is not None else None
    return (origin, False)


def _cmd_alien_scan(bridge: BrowserBridgeFacade, _params: AlienScanParams) -> dict[str, object]:
    def _run(session: BrowserCommandSession) -> dict[str, object]:
        live_client = session.get_client()
        raw = execute_alien_scan_impl(live_client)
        record_alien_scan_result(bridge.ctx, raw, navi_has_alien=True)
        redacted = redact_api_payload(raw)
        payload = dict(redacted) if isinstance(redacted, Mapping) else {"result": redacted}
        payload["ok"] = True
        payload["command"] = "alien_scan"
        return sanitize_json_dict(payload)

    return run_browser_command(bridge, "alien_scan", {"dry_run": True, "refresh": False}, _run)


def _cmd_alien_attack(bridge: BrowserBridgeFacade, params: AlienAttackParams) -> dict[str, object]:
    clean_ships = _validate_ships_mapping(params.ships) if params.ships is not None else None
    if clean_ships is not None and sum(clean_ships.values()) <= 0:
        raise ApiRequestError("Parameter 'ships' must specify at least one ship when provided.", field="ships")
    eff_dry_run = True if params.probe else params.dry_run

    def _run(session: BrowserCommandSession) -> dict[str, object]:
        state = session.cached_or_fetch(
            include_buildings=False,
            include_research=False,
            include_shipyard=False,
            include_home=False,
        )
        origin, slot_free = _resolve_origin_planet(bridge, state, params)
        origin_pid = origin.planet_id if origin is not None else (state.active_planet_id or 0)
        origin_coords = origin.coords if origin is not None else ""
        origin_err: str | None = None
        if origin is None:
            origin_err = "Refused: no owned planets found to dispatch alien attack."
        elif not eff_dry_run and not slot_free:
            live_client = session.get_client()
            exec_obj = bridge.ctx.pick_executor(False)
            raw_ctx = exec_obj._ctx if isinstance(exec_obj, _HasExecCtx) else None
            exec_ctx = raw_ctx if isinstance(raw_ctx, ExecutorContext) else ExecutorContext()
            live_slots = read_live_origin_fleet_slot_status(
                exec_ctx,
                live_client,
                state,
                origin,
                active_planet_confirmed=bool(bridge.ctx.active_planet_confirmed),
            )
            if live_slots is not None:
                avail_slots, filled_slots = live_slots
                bridge.record_observed_fleet_slots_locked(origin, avail_slots, filled=filled_slots, state=state)
                if (avail_slots - filled_slots) > 0:
                    bridge.ctx.fleet_slot_cooldown_until.pop(origin.planet_id, None)
                    slot_free = True
            if not slot_free:
                origin_err = f"Refused: origin planet [{origin.coords}] has no free fleet slot."

        planned = PlannedAction(
            priority="P2" if params.probe else "P1",
            kind="ALIEN_PROBE" if params.probe else "ALIEN_ATTACK",
            planet_id=origin_pid,
            planet_coords=origin_coords,
            target_id=None,
            target_name=format_alien_attack_spec(
                galaxy=params.galaxy,
                system=params.system,
                ships=None if params.probe else clean_ships,
            ),
            reason="Operator alien_probe" if params.probe else "Operator alien_attack",
            executable_now=origin_err is None,
        )
        if origin_err is not None:
            out = aborted_action_response(
                bridge,
                cmd="alien_attack",
                dry_run=eff_dry_run,
                validated=False,
                message=origin_err,
                planned=planned,
                state=state,
            )
            out["validation_error"] = origin_err
            out["slot_free"] = False
            out["origin_planet_id"] = origin_pid
            out["origin_coords"] = origin_coords
            out["galaxy"] = params.galaxy
            out["system"] = params.system
            out["probe"] = bool(params.probe)
            return out

        live_client = session.get_client()
        out = bridge.execute_and_summarize_browser("alien_attack", live_client, state, planned, dry_run=eff_dry_run)
        if (
            not eff_dry_run
            and not out.get("executed")
            and any(m in str(out.get("message") or "").lower() for m in BridgeConstants.FLEET_SLOT_BUSY_MARKERS)
        ):
            out["slot_free"] = False
        else:
            out["slot_free"] = bool(slot_free)
        if params.probe:
            out["probe"] = True
        return out

    return run_browser_command(bridge, "alien_attack", {"dry_run": eff_dry_run, "refresh": False}, _run)


def register_alien_attack_handlers(registry: CommandRegistry[BrowserBridgeFacade]) -> None:
    """Register operator-only `alien_scan` and `alien_attack` commands."""
    registry.command(
        "alien_scan",
        needs_browser=True,
        mutates=False,
        summary="Open internalAlien + internalAlienScan and return assembled fleet stats and Black Holes.",
        params=AlienScanParams,
    )(_cmd_alien_scan)
    registry.command(
        "alien_attack",
        needs_browser=True,
        mutates=True,
        summary="Inspect, plan, or launch one guarded Alien Wave Black Hole attack (dry_run defaults to true).",
        params=AlienAttackParams,
    )(_cmd_alien_attack)


__all__ = [
    "AlienAttackParams",
    "AlienScanParams",
    "register_alien_attack_handlers",
]
