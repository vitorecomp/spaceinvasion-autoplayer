"""Guarded single-jump executor (`TELEPORTER_JUMP`) for `backend.session.executor`."""

from __future__ import annotations

from collections.abc import Mapping

from backend.core import catalog
from backend.core.model import GameState, PlanetState, PlannedAction, Resources
from backend.core.teleporter_status import format_teleporter_jump_cargo_summary
from backend.parsing import parse_station_ships_spec
from backend.parsing.teleporter import TeleporterPageData, teleporter_page_to_dict
from backend.session.executor._planet_nav import navigate_and_select_planet_impl
from backend.session.executor._protocols import BrowserClientLike, ExecutorContext
from backend.session.executor._teleporter_helpers import (
    inspect_step2_teleport_form,
    obs_entry_from_parsed,
    read_planet_teleporter_detail,
    validate_teleporter_jump_request,
)
from backend.session.executor._teleporter_jump_steps import (
    build_post_jump_details,
    ensure_live_portal_ready,
    navigate_to_teleport_step2,
    portal_readiness_error,
)
from backend.session.executor._types import ExecutionResult
from backend.session.executor.fleet_dispatch import FleetMissionDispatcher, to_parsing_resources


def _dry_run_teleporter_jump(
    ctx: ExecutorContext,
    fleet_dispatcher: FleetMissionDispatcher,
    client: BrowserClientLike,
    state: GameState,
    action: PlannedAction,
    *,
    src: PlanetState,
    dst: PlanetState,
    clean_ships: Mapping[str, int],
    src_before: TeleporterPageData,
    dst_before: TeleporterPageData,
    activate_missing: bool,
    cargo_dict: dict[str, int],
    base_details: dict[str, object],
) -> ExecutionResult:
    readiness_errs = [
        e
        for e in (
            portal_readiness_error(src, src_before, role="origin", activate_missing=activate_missing),
            portal_readiness_error(dst, dst_before, role="destination", activate_missing=activate_missing),
        )
        if e is not None
    ]
    send_html, nav_err = navigate_to_teleport_step2(
        ctx,
        fleet_dispatcher,
        client,
        state,
        action,
        src=src,
        dst=dst,
        clean_ships=clean_ships,
        base_details=base_details,
    )
    if nav_err is not None or send_html is None:
        return nav_err or ExecutionResult(False, True, action, "Aborted navigating to Step 2.", details=base_details)
    step2_diag = inspect_step2_teleport_form(client, send_html=send_html)
    diag_details = {**base_details, **step2_diag, "readiness_warnings": readiness_errs}
    val_ok = (
        (not readiness_errs)
        and bool(step2_diag.get("teleport_radio_found"))
        and (step2_diag.get("step2_block") is None)
    )
    first_err = (
        readiness_errs[0]
        if readiness_errs
        else (
            str(step2_diag["step2_block"])
            if step2_diag.get("step2_block") is not None
            else (
                None
                if step2_diag.get("teleport_radio_found")
                else "Teleport mission radio not found on internalSendFleet."
            )
        )
    )
    cargo_txt = format_teleporter_jump_cargo_summary(cargo_dict)
    msg = (
        f"[DRY-RUN] Teleporter jump [{src.coords}] -> [{dst.coords}] ready "
        f"(radio={step2_diag.get('teleport_radio_found')}, cargo={cargo_txt})."
        if val_ok
        else f"[DRY-RUN] Teleporter jump [{src.coords}] -> [{dst.coords}] blocked: {first_err}"
    )
    return ExecutionResult(False, True, action, msg, validated=val_ok, validation_error=first_err, details=diag_details)


def _live_teleporter_jump(
    ctx: ExecutorContext,
    fleet_dispatcher: FleetMissionDispatcher,
    client: BrowserClientLike,
    state: GameState,
    action: PlannedAction,
    *,
    src: PlanetState,
    dst: PlanetState,
    clean_ships: Mapping[str, int],
    cargo: Resources,
    src_before: TeleporterPageData,
    dst_before: TeleporterPageData,
    activate_missing: bool,
    cargo_dict: dict[str, int],
    base_details: dict[str, object],
    obs: dict[str, dict[str, object]],
) -> ExecutionResult:
    src_ready, src_act_err = ensure_live_portal_ready(
        ctx, client, state, src, src_before, role="origin", activate_missing=activate_missing
    )
    if src_act_err is not None:
        return ExecutionResult(
            False, False, action, src_act_err, validated=False, validation_error=src_act_err, details=base_details
        )
    dst_ready, dst_act_err = ensure_live_portal_ready(
        ctx, client, state, dst, dst_before, role="destination", activate_missing=activate_missing
    )
    if dst_act_err is not None:
        return ExecutionResult(
            False, False, action, dst_act_err, validated=False, validation_error=dst_act_err, details=base_details
        )

    obs[str(src.planet_id)] = obs_entry_from_parsed(src, src_ready)
    obs[str(dst.planet_id)] = obs_entry_from_parsed(dst, dst_ready)

    if len(state.planets) > 1:
        navigate_and_select_planet_impl(
            ctx, client, state, "internalBuildings", src.planet_id, active_planet_confirmed=False
        )
    launch_res = fleet_dispatcher.dispatch_fleet_mission(
        client,
        state,
        action,
        ships_to_send=clean_ships,
        mission_kind="TELEPORT",
        active_planet_confirmed=True,
        cargo_resources=to_parsing_resources(cargo),
    )
    if not launch_res.executed:
        return ExecutionResult(
            False,
            False,
            action,
            launch_res.message,
            validated=launch_res.validated,
            validation_error=launch_res.validation_error,
            details=base_details,
        )

    full_details, msg = build_post_jump_details(
        ctx,
        client,
        state,
        src=src,
        dst=dst,
        src_before=src_before,
        dst_before=dst_before,
        cargo_dict=cargo_dict,
        base_details=base_details,
        obs=obs,
    )
    return ExecutionResult(
        True,
        False,
        action,
        msg,
        updated_state=launch_res.updated_state,
        validated=True,
        observed_fleet_slots_available=launch_res.observed_fleet_slots_available,
        observed_fleet_slots_filled=launch_res.observed_fleet_slots_filled,
        details=full_details,
    )


def execute_teleporter_jump_impl(
    ctx: ExecutorContext,
    fleet_dispatcher: FleetMissionDispatcher,
    client: BrowserClientLike,
    state: GameState,
    action: PlannedAction,
    *,
    dry_run: bool = True,
) -> ExecutionResult:
    """Execute or dry-run ONE guarded Teleporter jump between `planet_id` and `target_id`."""
    src = next((p for p in state.planets if int(p.planet_id) == int(action.planet_id)), None)
    dst_pid = catalog.safe_optional_int(action.target_id, None)
    dst = next((p for p in state.planets if dst_pid is not None and int(p.planet_id) == int(dst_pid)), None)
    if src is None or dst is None:
        err = "Aborted: origin or destination planet not found for teleporter jump."
        return ExecutionResult(False, bool(dry_run), action, err, validated=False, validation_error=err)

    ships = parse_station_ships_spec(str(action.target_name or ""))
    cargo = action.cost if isinstance(action.cost, Resources) else Resources()
    activate_missing = catalog.safe_int(action.target_level, 0) > 0

    clean_ships, total_cap, val_err = validate_teleporter_jump_request(
        state, src=src, dst=dst, ships=ships, cargo=cargo
    )
    if val_err is not None:
        return ExecutionResult(False, bool(dry_run), action, val_err, validated=False, validation_error=val_err)

    src_before, _, _, src_err = read_planet_teleporter_detail(ctx, client, state, src)
    if src_err or src_before is None:
        return ExecutionResult(False, bool(dry_run), action, src_err or "Aborted reading origin Teleporter.")
    dst_before, _, _, dst_err = read_planet_teleporter_detail(ctx, client, state, dst)
    if dst_err or dst_before is None:
        return ExecutionResult(False, bool(dry_run), action, dst_err or "Aborted reading destination Teleporter.")

    obs: dict[str, dict[str, object]] = {
        str(src.planet_id): obs_entry_from_parsed(src, src_before),
        str(dst.planet_id): obs_entry_from_parsed(dst, dst_before),
    }
    cargo_dict = {
        "pig_iron": cargo.pig_iron,
        "metal": cargo.metal,
        "kryptonite": cargo.kryptonite,
        "spice": cargo.spice,
    }
    base_details: dict[str, object] = {
        "from_planet_id": src.planet_id,
        "from_coords": src.coords,
        "to_planet_id": dst.planet_id,
        "to_coords": dst.coords,
        "ships": dict(clean_ships),
        "total_capacity": total_cap,
        "cargo_moved": cargo_dict,
        "from_particles_before": src_before.particles_current,
        "to_particles_before": dst_before.particles_current,
        "from_before": teleporter_page_to_dict(src_before),
        "to_before": teleporter_page_to_dict(dst_before),
        "teleporter_observations": obs,
    }
    if dry_run:
        return _dry_run_teleporter_jump(
            ctx,
            fleet_dispatcher,
            client,
            state,
            action,
            src=src,
            dst=dst,
            clean_ships=clean_ships,
            src_before=src_before,
            dst_before=dst_before,
            activate_missing=activate_missing,
            cargo_dict=cargo_dict,
            base_details=base_details,
        )
    return _live_teleporter_jump(
        ctx,
        fleet_dispatcher,
        client,
        state,
        action,
        src=src,
        dst=dst,
        clean_ships=clean_ships,
        cargo=cargo,
        src_before=src_before,
        dst_before=dst_before,
        activate_missing=activate_missing,
        cargo_dict=cargo_dict,
        base_details=base_details,
        obs=obs,
    )
