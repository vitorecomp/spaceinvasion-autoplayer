"""Step helpers (portal readiness/activation, Step-2 navigation, post-jump details) for `_teleporter_jump`."""

from __future__ import annotations

from collections.abc import Mapping
import time

from backend.core.model import GameState, PlanetState, PlannedAction
from backend.core.teleporter_status import TELEPORTER_ACTIVATION_PARTICLES, format_teleporter_jump_cargo_summary
from backend.parsing.teleporter import TeleporterPageData, parse_teleporter_detail, teleporter_page_to_dict
from backend.session.executor._fleet_step1 import ensure_fleet_origin_planet, submit_step1_form
from backend.session.executor._planet_nav import navigate_and_select_planet_impl
from backend.session.executor._protocols import BrowserClientLike, ExecutorContext
from backend.session.executor._teleporter_helpers import (
    click_teleporter_activation,
    evaluate_activation_safety,
    obs_entry_from_parsed,
    read_planet_teleporter_detail,
)
from backend.session.executor._types import ExecutionResult
from backend.session.executor.fleet_dispatch import FleetMissionDispatcher


def portal_readiness_error(
    planet: PlanetState,
    parsed: TeleporterPageData,
    *,
    role: str,
    activate_missing: bool,
) -> str | None:
    """Return refusal message when a portal is inactive or not safely activatable."""
    if parsed.portal_active is True:
        return None
    if parsed.portal_active is False:
        if not activate_missing:
            return f"Refused: {role} portal on [{planet.coords}] is inactive (pass activate_missing=true to activate)."
        _cand, refusal = evaluate_activation_safety(parsed)
        return f"Refused ({role} [{planet.coords}]): {refusal}" if refusal is not None else None
    if parsed.particles_current is not None and parsed.particles_current < TELEPORTER_ACTIVATION_PARTICLES:
        return (
            f"Refused: {role} portal on [{planet.coords}] has {parsed.particles_current} particles "
            f"(< {TELEPORTER_ACTIVATION_PARTICLES} required)."
        )
    if not activate_missing:
        return f"Refused: {role} portal state on [{planet.coords}] is unconfirmed inactive/active."
    _cand, refusal = evaluate_activation_safety(parsed)
    return f"Refused ({role} [{planet.coords}]): {refusal}" if refusal is not None else None


def ensure_live_portal_ready(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    state: GameState,
    planet: PlanetState,
    parsed: TeleporterPageData,
    *,
    role: str,
    activate_missing: bool,
) -> tuple[TeleporterPageData, str | None]:
    """Confirm active portal or perform one free >=50k activation when `activate_missing=True`."""
    if parsed.portal_active is True:
        return parsed, None
    err = portal_readiness_error(planet, parsed, role=role, activate_missing=activate_missing)
    if err is not None:
        return parsed, err
    fresh, _, _, read_err = read_planet_teleporter_detail(ctx, client, state, planet, include_economy=False)
    if read_err or fresh is None:
        return parsed, read_err or f"Aborted: could not re-read {role} portal on [{planet.coords}]."
    if fresh.portal_active is True:
        return fresh, None
    cand, refusal = evaluate_activation_safety(fresh)
    if cand is None:
        return fresh, f"Refused ({role} [{planet.coords}]): {refusal}"
    clicked, _ct, after_html = click_teleporter_activation(ctx, client, cand)
    if not clicked:
        return fresh, after_html
    return parse_teleporter_detail(after_html, buildings_level_hint=planet.building_level(18)), None


def navigate_to_teleport_step2(
    ctx: ExecutorContext,
    fleet_dispatcher: FleetMissionDispatcher,
    client: BrowserClientLike,
    state: GameState,
    action: PlannedAction,
    *,
    src: PlanetState,
    dst: PlanetState,
    clean_ships: Mapping[str, int],
    base_details: dict[str, object],
) -> tuple[str | None, ExecutionResult | None]:
    """Select `src` origin, fill Step 1 to `dst`, and return Step 2 HTML (`internalSendFleet`)."""
    m_parts = [int(p.strip()) for p in str(dst.coords).split(":")]
    if len(m_parts) != 3:
        err = f"Aborted: invalid destination coordinates {dst.coords!r}."
        return None, ExecutionResult(
            False, True, action, err, validated=False, validation_error=err, details=base_details
        )
    t_gal, t_sys, t_pos = m_parts
    if len(state.planets) > 1:
        navigate_and_select_planet_impl(
            ctx, client, state, "internalBuildings", src.planet_id, active_planet_confirmed=False
        )
    fleet_html, did_force, origin_abort = ensure_fleet_origin_planet(
        ctx,
        client,
        state,
        action,
        navigate_and_select_fn=fleet_dispatcher._navigate_and_select_fn,
        active_planet_confirmed=True,
    )
    if origin_abort is not None:
        return None, ExecutionResult(
            False,
            True,
            action,
            origin_abort.message,
            validated=False,
            validation_error=origin_abort.message,
            details=base_details,
        )
    nav_tok1, _slots, step1_abort = submit_step1_form(
        ctx,
        client,
        state,
        action,
        fleet_html=fleet_html,
        did_force_reconfirm=did_force,
        ships_to_send=clean_ships,
        t_gal=t_gal,
        t_sys=t_sys,
        t_pos=t_pos,
        is_asteroid=False,
        mission_kind="TELEPORT",
        coords_s=str(src.coords),
        navigate_and_select_fn=fleet_dispatcher._navigate_and_select_fn,
        build_updated_state_fn=fleet_dispatcher._build_updated_state_fn,
    )
    if step1_abort is not None:
        return None, ExecutionResult(
            False,
            True,
            action,
            step1_abort.message,
            validated=False,
            validation_error=step1_abort.message,
            details=base_details,
        )
    return client._wait_frame_ready("F_Hauptframe", expected_action="internalSendFleet", nav_token=nav_tok1), None


def build_post_jump_details(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    state: GameState,
    *,
    src: PlanetState,
    dst: PlanetState,
    src_before: TeleporterPageData,
    dst_before: TeleporterPageData,
    cargo_dict: dict[str, int],
    base_details: dict[str, object],
    obs: dict[str, dict[str, object]],
) -> tuple[dict[str, object], str]:
    """Read post-jump Teleporter particle counts on both planets and build jump audit payload."""
    now_jump = time.time()
    src_after, _, _, _ = read_planet_teleporter_detail(ctx, client, state, src)
    dst_after, _, _, _ = read_planet_teleporter_detail(ctx, client, state, dst)
    src_p_after = src_after.particles_current if src_after is not None else None
    dst_p_after = dst_after.particles_current if dst_after is not None else None
    if src_after is not None:
        obs[str(src.planet_id)] = obs_entry_from_parsed(src, src_after)
    if dst_after is not None:
        obs[str(dst.planet_id)] = obs_entry_from_parsed(dst, dst_after)
    deltas: dict[str, dict[str, object]] = {
        str(src.planet_id): {
            "planet_id": src.planet_id,
            "coords": str(src.coords),
            "name": str(src.name),
            "level": max(1, src.building_level(18)),
            "particles_before": src_before.particles_current,
            "particles_after": src_p_after,
            "particles_max": (src_after.particles_max if src_after is not None else None) or src_before.particles_max,
            "ts": now_jump,
        },
        str(dst.planet_id): {
            "planet_id": dst.planet_id,
            "coords": str(dst.coords),
            "name": str(dst.name),
            "level": max(1, dst.building_level(18)),
            "particles_before": dst_before.particles_current,
            "particles_after": dst_p_after,
            "particles_max": (dst_after.particles_max if dst_after is not None else None) or dst_before.particles_max,
            "ts": now_jump,
        },
    }
    full_details = {
        **base_details,
        "from_particles_after": src_p_after,
        "to_particles_after": dst_p_after,
        "from_after": teleporter_page_to_dict(src_after) if src_after is not None else None,
        "to_after": teleporter_page_to_dict(dst_after) if dst_after is not None else None,
        "teleporter_jump_deltas": deltas,
        "teleporter_observations": obs,
    }
    msg = (
        f"Teleported from [{src.coords}] -> [{dst.coords}] "
        f"(cargo={format_teleporter_jump_cargo_summary(cargo_dict)}; "
        f"particles {src.coords}: {src_before.particles_current}->{src_p_after}, "
        f"{dst.coords}: {dst_before.particles_current}->{dst_p_after})."
    )
    return full_details, msg
