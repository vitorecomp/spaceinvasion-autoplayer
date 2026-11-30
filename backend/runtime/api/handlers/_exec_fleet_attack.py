"""Attack and emergency escape_flight API handlers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
import re
import time

from backend.combat.simulator import simulate_raid_outcome
from backend.combat.specs import BASE_ACTIVE_ATTACKS_24H, plunder_percent_for_specs, spacia_attack_limit_for_specs
from backend.core import catalog as game_data
from backend.core.colony_escape_reserve import reserved_s3_for_planet
from backend.core.coords import normalize_coords
from backend.core.hostile_fast import is_urgent_hostile_escape_command
from backend.core.model import GameState, PlannedAction, Resources
from backend.core.raid_ships import format_raid_fleet_note
from backend.core.standing_save import (
    STANDING_SAVE_MARKER,
    format_escape_ships_note,
    format_escape_speed_note,
    is_standing_save_reason,
    normalize_escape_ships,
    normalize_speed_pct,
)
from backend.parsing import SpyReport
from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.api.handlers._browser_session import BrowserCommandSession, run_browser_command
from backend.runtime.api.handlers._exec_fleet_helpers import (
    aborted_action_response,
    apply_command_provenance,
    check_attack_slot_status,
    check_target_protection_cooldown,
    lookup_target_slot_and_row,
    resolve_escape_target_coords,
)
from backend.runtime.api.registry import CommandRegistry
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge._helpers import bounded_api_str, parse_command_int, safe_api_int
from backend.runtime.bridge._helpers_sig import is_commander_automation_request
from backend.runtime.bridge._lock_hold_meter import note_active_browser_lock_meta
from backend.runtime.bridge._planet_switch_hold_state import has_pending_manual_p0_escape
from backend.runtime.bridge._raid_risk import select_safe_raid_fleet_for_dispatch


@dataclass(frozen=True)
class AttackParams:
    """Parameters for `attack`."""

    target_coords: object = None
    planet_id: object = None
    reason: object = None
    priority: object = None
    manual_queue_id: object = None
    dry_run: bool = False
    refresh: bool = False


@dataclass(frozen=True)
class EscapeFlightParams:
    """Parameters for `escape_flight`."""

    planet_id: object = None
    target_coords: object = None
    target_name: object = None
    reason: object = None
    ships: object = None
    speed_pct: object = None
    pack_cargo: bool = True
    dry_run: bool = False
    refresh: bool = False


def _check_attack_bash_and_cooldown(
    bridge: BrowserBridgeFacade,
    *,
    state: GameState,
    planned: PlannedAction,
    norm_target: str,
    dry_run: bool,
    target_row: Mapping[str, object] | None,
    eff_slot: Mapping[str, object] | None,
    is_inactive: bool,
    is_spacia: bool,
) -> dict[str, object] | None:
    ctx = bridge.ctx
    now_s = time.time()
    cd_abort = check_target_protection_cooldown(
        bridge,
        cmd="attack",
        state=state,
        planned=planned,
        norm_target=norm_target,
        dry_run=dry_run,
        target_row=target_row,
        eff_slot=eff_slot,
        now_s=now_s,
        default_is_spacia=is_spacia,
        skip_if_bash=True,
    )
    if cd_abort is not None:
        return cd_abort
    spacia_limit = spacia_attack_limit_for_specs(state.specs)
    limit_24h = spacia_limit if is_spacia else BASE_ACTIVE_ATTACKS_24H
    if ctx.db is not None:
        own_coords = {normalize_coords(p.coords) for p in state.planets if p.coords}
        bash = ctx.db.load_bash_tracker(
            spacia_max_24h=spacia_limit,
            active_queues=state.active_queues,
            own_coords=own_coords,
        )
        if not bash.can_attack(norm_target, is_inactive=is_inactive, is_spacia=is_spacia, timestamp=now_s):
            until_cd = bash.next_slot_opens_ts(
                norm_target, is_inactive=is_inactive, is_spacia=is_spacia, timestamp=now_s
            )
            rem_cd = max(0.0, until_cd - now_s) if until_cd > 0.0 else 0.0
            cd_note = f" ({rem_cd:.0f}s cooldown remaining)" if rem_cd > 0.0 else ""
            return aborted_action_response(
                bridge,
                cmd="attack",
                dry_run=dry_run,
                message=f"Aborted: BashTracker {limit_24h}/24h limit reached for {norm_target}{cd_note}.",
                planned=planned,
                state=state,
            )
    elif norm_target in ctx.target_blocks:
        mem_until, mem_reason = ctx.target_blocks[norm_target]
        rem_cd = mem_until - now_s
        if rem_cd > 0.0 and "bash" in str(mem_reason).lower():
            return aborted_action_response(
                bridge,
                cmd="attack",
                dry_run=dry_run,
                message=f"Aborted: BashTracker {limit_24h}/24h limit reached for {norm_target} ({rem_cd:.0f}s cooldown remaining).",
                planned=planned,
                state=state,
            )
    return None


def _target_report(target_row: Mapping[str, object] | None, norm_target: str, is_spacia: bool) -> SpyReport | None:
    """Build the spy report of a target from its stored row; `None` when nothing is known about it."""
    if target_row is None:
        return None
    raw_res = target_row.get("resources")
    res_d: Mapping[object, object] = raw_res if isinstance(raw_res, Mapping) else {}
    rep_res = Resources(
        pig_iron=max(0, safe_api_int(res_d.get("pig_iron", 0), 0)),
        metal=max(0, safe_api_int(res_d.get("metal", 0), 0)),
        kryptonite=max(0, safe_api_int(res_d.get("kryptonite", 0), 0)),
        spice=max(0, safe_api_int(res_d.get("spice", 0), 0)),
    )
    raw_fleet = target_row.get("fleet")
    rep_fleet = (
        {game_data.safe_key(k): cnt for k, v in raw_fleet.items() if (cnt := max(0, safe_api_int(v, 0))) > 0}
        if isinstance(raw_fleet, Mapping)
        else {}
    )
    raw_def = target_row.get("defense")
    rep_def = (
        {game_data.safe_key(k): cnt for k, v in raw_def.items() if (cnt := max(0, safe_api_int(v, 0))) > 0}
        if isinstance(raw_def, Mapping)
        else {}
    )
    if not (bool(target_row.get("has_spy_intel")) or not rep_res.is_zero() or rep_fleet or rep_def):
        return None
    return SpyReport(
        target_coords=norm_target,
        owner=game_data.safe_key(target_row.get("owner") or ""),
        resources=rep_res,
        fleet=rep_fleet,
        defense=rep_def,
        dug_in=bool(target_row.get("dug_in", False)),
        is_spacia=is_spacia,
    )


def _check_attack_combat_safety(
    bridge: BrowserBridgeFacade,
    *,
    state: GameState,
    planned: PlannedAction,
    dry_run: bool,
    report: SpyReport | None,
    fleet: Mapping[str, int],
) -> dict[str, object] | None:
    if report is None or not fleet:
        return None
    sim = simulate_raid_outcome(
        fleet,
        report,
        attacker_researches=state.researches,
        safety_margin=bridge.ctx.strategy_config.combat_safety_margin,
        plunder_percent=plunder_percent_for_specs(state.specs),
    )
    if not sim.safe_to_attack:
        msg = f"Aborted: combat safety check failed ({sim.reason})."
        return aborted_action_response(bridge, cmd="attack", dry_run=dry_run, message=msg, planned=planned, state=state)
    return None


def _cmd_attack(bridge: BrowserBridgeFacade, params: AttackParams) -> dict[str, object]:
    def _run(session: BrowserCommandSession) -> dict[str, object]:
        if not isinstance(params.target_coords, str):
            raise ApiRequestError("'attack' command requires 'target_coords' formatted as GG:SSS:PP.")
        target_coords = params.target_coords.strip()
        if not re.fullmatch(r"\d{1,2}:\d{1,3}:\d{1,2}", target_coords, re.ASCII):
            raise ApiRequestError("'attack' command requires 'target_coords' formatted as GG:SSS:PP.")
        norm_target = normalize_coords(target_coords)
        pid = parse_command_int("planet_id", params.planet_id, allow_none=True, min_val=1, max_val=2**63 - 1)
        state = session.resolve_fleet_command_state(pid, is_spy=False)
        planet = bridge.ctx.resolve_planet(state, pid)
        planned = apply_command_provenance(
            PlannedAction(
                priority="P2",
                kind="ATTACK",
                planet_id=planet.planet_id,
                planet_coords=planet.coords,
                target_name=norm_target,
                reason="API attack command",
                executable_now=True,
            ),
            cmd="attack",
            reason=params.reason,
            priority=params.priority,
            manual_queue_id=params.manual_queue_id,
        )
        if not params.dry_run and not bridge.ctx.live_executor.allow_raids:
            return bridge.execute_and_summarize_browser(
                "attack", session.exec_client(planned), state, planned, dry_run=params.dry_run
            )
        if any(normalize_coords(p.coords) == norm_target for p in state.planets):
            return aborted_action_response(
                bridge,
                cmd="attack",
                dry_run=params.dry_run,
                message=f"Aborted: {norm_target} is one of your own planets.",
                planned=planned,
                state=state,
            )
        target_row, eff_slot = lookup_target_slot_and_row(bridge, norm_target)
        status_abort, is_inactive, is_spacia = check_attack_slot_status(
            bridge,
            state=state,
            planned=planned,
            norm_target=norm_target,
            dry_run=params.dry_run,
            target_row=target_row,
            eff_slot=eff_slot,
        )
        if status_abort is not None:
            return status_abort
        bash_abort = _check_attack_bash_and_cooldown(
            bridge,
            state=state,
            planned=planned,
            norm_target=norm_target,
            dry_run=params.dry_run,
            target_row=target_row,
            eff_slot=eff_slot,
            is_inactive=is_inactive,
            is_spacia=is_spacia,
        )
        if bash_abort is not None:
            return bash_abort
        # The fleet is chosen again from the hulls docked now, so a raid never waits for hulls that left.
        plunder_pct = plunder_percent_for_specs(state.specs)
        report = _target_report(target_row, norm_target, is_spacia)
        resv_s3 = reserved_s3_for_planet(state, bridge.ctx.strategy_config, planet.planet_id)
        slot_color = game_data.safe_key((eff_slot or target_row or {}).get("status_color") or "").strip().lower()
        fleet_abort, fleet = select_safe_raid_fleet_for_dispatch(
            bridge.ctx,
            state=state,
            planet_coords=planet.coords,
            planet_ships=planet.ships,
            reserved_s3=resv_s3,
            norm_target=norm_target,
            target_row=target_row,
            report=report,
            is_inactive=is_inactive,
            is_spacia=is_spacia,
            status_color=slot_color,
            is_automated=is_commander_automation_request(),
            plunder_percent=plunder_pct,
        )
        if fleet_abort is not None:
            return aborted_action_response(
                bridge, cmd="attack", dry_run=params.dry_run, message=fleet_abort, planned=planned, state=state
            )
        base_atk_reason = re.sub(r"\s*\[Fleet: [^\]]*\]", "", planned.reason).strip()
        planned = replace(planned, reason=f"{base_atk_reason} {format_raid_fleet_note(fleet)}".strip())
        sim_abort = _check_attack_combat_safety(
            bridge, state=state, planned=planned, dry_run=params.dry_run, report=report, fleet=fleet
        )
        if sim_abort is not None:
            return sim_abort
        return bridge.execute_and_summarize_browser(
            "attack", session.exec_client(planned), state, planned, dry_run=params.dry_run
        )

    return run_browser_command(bridge, "attack", {"dry_run": params.dry_run, "refresh": params.refresh}, _run)


def _cmd_escape_flight(bridge: BrowserBridgeFacade, params: EscapeFlightParams) -> dict[str, object]:
    def _run(session: BrowserCommandSession) -> dict[str, object]:
        pid = parse_command_int("planet_id", params.planet_id, allow_none=True, min_val=1, max_val=2**63 - 1)
        for field_n, val_f in (
            ("target_coords", params.target_coords),
            ("target_name", params.target_name),
            ("reason", params.reason),
        ):
            if val_f is not None and not isinstance(val_f, str):
                raise ApiRequestError(f"'escape_flight' field '{field_n}' must be a string.")
        urgent_pre = (not params.dry_run) and (
            is_urgent_hostile_escape_command(bridge.ctx.last_state, pid, reason=params.reason)
            or has_pending_manual_p0_escape(bridge.ctx, pid)
        )
        if urgent_pre:
            note_active_browser_lock_meta(bridge.ctx, priority="P0")
        state = session.resolve_fleet_command_state(pid, is_spy=False, allow_warm_hostile=urgent_pre)
        planet = bridge.ctx.resolve_planet(state, pid)
        t_coords = resolve_escape_target_coords(params.target_coords, params.target_name, planet.coords)
        esc_reason = (
            bounded_api_str(params.reason.strip(), default="API escape_flight command")
            if isinstance(params.reason, str) and params.reason.strip()
            else "API escape_flight command"
        )
        req_ships: dict[str, int] | None = None
        if params.ships is not None:
            try:
                req_ships = normalize_escape_ships(params.ships)
            except ValueError as exc:
                raise ApiRequestError(f"'escape_flight' field 'ships' invalid: {exc}") from exc
        req_speed: int | None = None
        if params.speed_pct is not None:
            try:
                req_speed = normalize_speed_pct(params.speed_pct)
            except ValueError as exc:
                raise ApiRequestError(f"'escape_flight' field 'speed_pct' invalid: {exc}") from exc
        if not params.pack_cargo and not is_standing_save_reason(esc_reason):
            esc_reason = f"{esc_reason} {STANDING_SAVE_MARKER}".strip()
        if req_ships and "[ships:" not in esc_reason.lower():
            esc_reason = f"{esc_reason} {format_escape_ships_note(req_ships)}".strip()
        if req_speed is not None and "[speed:" not in esc_reason.lower():
            esc_reason = f"{esc_reason} {format_escape_speed_note(req_speed)}".strip()
        is_standing = (not params.pack_cargo) or is_standing_save_reason(esc_reason)
        has_explicit_reason = isinstance(params.reason, str) and bool(params.reason.strip())
        urgent_exec = (not params.dry_run) and (
            (
                has_explicit_reason
                and not is_standing
                and is_urgent_hostile_escape_command(state, planet.planet_id, reason=esc_reason)
            )
            or has_pending_manual_p0_escape(bridge.ctx, planet.planet_id)
        )
        planned = PlannedAction(
            priority="P0" if urgent_exec else ("P1" if is_standing else "P2"),
            kind="ESCAPE_FLIGHT",
            planet_id=planet.planet_id,
            planet_coords=planet.coords,
            target_name=f"Save -> {t_coords}",
            target_level=req_speed,
            reason=esc_reason,
            executable_now=bool(params.dry_run or bridge.ctx.strategy_config.allow_fleetsave),
        )
        live_client = session.get_client() if params.dry_run else session.exec_client(planned)
        if urgent_exec:
            note_active_browser_lock_meta(bridge.ctx, priority="P0")
        return bridge.execute_and_summarize_browser(
            "escape_flight",
            live_client,
            state,
            planned,
            dry_run=params.dry_run,
            return_home=False if urgent_exec else (not params.dry_run),
        )

    return run_browser_command(bridge, "escape_flight", {"dry_run": params.dry_run, "refresh": params.refresh}, _run)


def register_fleet_combat_handlers(registry: CommandRegistry[BrowserBridgeFacade]) -> None:
    """Register `attack` and `escape_flight` commands."""
    registry.command(
        "attack",
        needs_browser=True,
        mutates=True,
        summary="Dispatch an attack fleet after protection, bash, and 1:1 combat safety checks.",
        params=AttackParams,
    )(_cmd_attack)
    registry.command(
        "escape_flight",
        needs_browser=True,
        mutates=True,
        summary="Dispatch an invisible Escape Flight to save fleet and resources.",
        params=EscapeFlightParams,
    )(_cmd_escape_flight)
