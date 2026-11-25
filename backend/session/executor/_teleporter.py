"""Guarded operator execution collaborators for `teleporter_inspect` and dispatch wrapper."""

from __future__ import annotations

from backend.core import catalog
from backend.core.model import GameState, PlannedAction, is_asteroid_planet
from backend.parsing.teleporter import parse_teleporter_detail, teleporter_page_to_dict
from backend.session.executor._protocols import BrowserClientLike, ExecutorContext
from backend.session.executor._teleporter_helpers import (
    click_teleporter_activation,
    evaluate_activation_safety,
    obs_entry_from_parsed,
    read_planet_teleporter_detail,
)
from backend.session.executor._teleporter_jump import execute_teleporter_jump_impl
from backend.session.executor._types import ExecutionResult
from backend.session.executor.fleet_dispatch import FleetMissionDispatcher


def execute_teleporter_inspect_impl(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    state: GameState,
    action: PlannedAction,
    *,
    dry_run: bool = True,
) -> ExecutionResult:
    """Inspect `internalDetail&type=building&id=18` (+ optional free non-Urplasma activation)."""
    activate = catalog.safe_int(action.target_id, 0) > 0
    include_economy = catalog.safe_int(action.target_level, 0) > 0
    planet = (
        next((p for p in state.planets if int(p.planet_id) == int(action.planet_id)), None) or state.active_planet()
    )
    if planet is None:
        return ExecutionResult(False, bool(dry_run), action, "Aborted: target planet not found.")
    if is_asteroid_planet(planet):
        msg = f"Refused: Teleporter cannot exist on asteroid [{planet.coords}]."
        return ExecutionResult(False, bool(dry_run), action, msg, validated=False, validation_error=msg)

    parsed, b_html, econ_html, read_err = read_planet_teleporter_detail(
        ctx, client, state, planet, include_economy=include_economy
    )
    if read_err or parsed is None:
        return ExecutionResult(False, bool(dry_run), action, read_err or "Aborted: failed to read teleporter page.")

    obs: dict[str, dict[str, object]] = {str(planet.planet_id): obs_entry_from_parsed(planet, parsed)}
    free_cand, refusal = evaluate_activation_safety(parsed)
    details: dict[str, object] = {
        "planet_id": planet.planet_id,
        "coords": planet.coords,
        "name": planet.name,
        **teleporter_page_to_dict(parsed),
        "buildings_html": b_html,
        "economy_html": econ_html,
        "activation_refusal_reason": refusal,
        "free_activation_candidate": (
            {"kind": free_cand.kind, "text": free_cand.text, "href": free_cand.href, "action": free_cand.action}
            if free_cand is not None
            else None
        ),
        "activated": False,
        "teleporter_observations": obs,
    }

    if not activate:
        msg = f"Inspected Teleporter L{parsed.level} on [{planet.coords}] (particles={parsed.particles_current})."
        return ExecutionResult(False, bool(dry_run), action, msg, validated=True, details=details)

    if parsed.portal_active is True:
        msg = f"Portal on [{planet.coords}] is already active; no click performed."
        return ExecutionResult(False, bool(dry_run), action, msg, validated=True, details=details)

    if free_cand is None:
        err = refusal or "Refused: Teleporter activation blocked by safety guard."
        return ExecutionResult(
            False, bool(dry_run), action, err, validated=False, validation_error=err, details=details
        )

    if dry_run:
        msg = (
            f"[DRY-RUN] Would activate Teleporter L{parsed.level} on [{planet.coords}] "
            f"using free control {free_cand.text!r} (particles={parsed.particles_current})."
        )
        return ExecutionResult(False, True, action, msg, validated=True, details=details)

    clicked, confirm_text, after_raw = click_teleporter_activation(ctx, client, free_cand)
    if not clicked:
        return ExecutionResult(
            False, False, action, after_raw, validated=False, validation_error=after_raw, details=details
        )

    after_parsed = parse_teleporter_detail(after_raw, buildings_level_hint=planet.building_level(18))
    if not after_parsed.html:
        after_detail, _, _, _ = read_planet_teleporter_detail(ctx, client, state, planet, include_economy=False)
        if after_detail is not None:
            after_parsed = after_detail
    details["activated"] = True
    details["confirm_text"] = confirm_text
    details["after_parsed"] = teleporter_page_to_dict(after_parsed)
    obs[str(planet.planet_id)] = obs_entry_from_parsed(planet, after_parsed)
    msg = (
        f"Activated Teleporter on [{planet.coords}] "
        f"(particles {parsed.particles_current} -> {after_parsed.particles_current})."
    )
    return ExecutionResult(True, False, action, msg, validated=True, details=details)


def execute_teleporter_action_impl(
    ctx: ExecutorContext,
    fleet_dispatcher: FleetMissionDispatcher,
    client: BrowserClientLike,
    state: GameState,
    action: PlannedAction,
    *,
    dry_run: bool = True,
) -> ExecutionResult:
    """Dispatch `TELEPORTER_INSPECT` or `TELEPORTER_JUMP` to its guarded handler."""
    if action.kind == "TELEPORTER_INSPECT":
        return execute_teleporter_inspect_impl(ctx, client, state, action, dry_run=dry_run)
    return execute_teleporter_jump_impl(ctx, fleet_dispatcher, client, state, action, dry_run=dry_run)
