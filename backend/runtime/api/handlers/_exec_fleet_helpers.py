"""Shared fleet safety helpers and `abandon_colony` API handler."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
import re

from backend.core import catalog as game_data
from backend.core.coords import normalize_coords
from backend.core.model import GameState, PlannedAction, is_undersized_fresh_colony
from backend.core.target_blocks import is_cant_be_attacked_reason, is_target_cant_attack_blocked
from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.api.handlers._browser_session import BrowserCommandSession, run_browser_command
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge._exec_preflight_hygiene import check_target_points_and_az_abort_msg
from backend.runtime.bridge._helpers import (
    bounded_api_str,
    parse_command_int,
    safe_api_float,
    safe_api_int,
    sanitize_json_dict,
)
from backend.runtime.bridge._raid_risk import resolve_effective_target_block


@dataclass(frozen=True)
class AbandonColonyParams:
    """Parameters for `abandon_colony`."""

    planet_id: object = None
    target_coords: object = None
    min_colony_fields: object = None
    dry_run: bool = False
    refresh: bool = False


def aborted_action_response(
    bridge: BrowserBridgeFacade,
    *,
    cmd: str,
    dry_run: bool,
    message: str,
    planned: PlannedAction,
    state: GameState,
    validated: bool | None = None,
) -> dict[str, object]:
    """Build a canonical non-executed aborted fleet response payload."""
    out: dict[str, object] = {
        "ok": True,
        "command": cmd,
        "executed": False,
        "dry_run": dry_run,
        "message": message,
        "action": bridge.serialize_action(planned, state),
        "next_action": None,
    }
    if validated is not None:
        out["validated"] = validated
    return sanitize_json_dict(out)


def check_target_protection_cooldown(
    bridge: BrowserBridgeFacade,
    *,
    cmd: str,
    state: GameState,
    planned: PlannedAction,
    norm_target: str,
    dry_run: bool,
    target_row: Mapping[str, object] | None,
    eff_slot: Mapping[str, object] | None,
    now_s: float,
    default_is_spacia: bool = False,
    skip_if_bash: bool = False,
) -> dict[str, object] | None:
    """Return an abort response if `norm_target` is under protection or scan-gated `"can't be attacked"` block."""
    ctx = bridge.ctx
    blocked_until, block_reason = resolve_effective_target_block(
        ctx, kind=cmd, norm_target=norm_target, target_row=target_row
    )
    last_blocked_ts = safe_api_float((target_row or {}).get("last_blocked_ts", 0.0))
    if skip_if_bash and "bash" in block_reason.lower():
        return None
    slot_meta = eff_slot if eff_slot is not None else target_row
    eff_scan_ts = max(
        safe_api_float((target_row or {}).get("last_scanned_ts", 0.0)),
        safe_api_float((eff_slot or {}).get("last_scanned_ts", 0.0)),
    )
    if not is_target_cant_attack_blocked(
        blocked_until_ts=blocked_until,
        block_reason=block_reason,
        last_blocked_ts=last_blocked_ts,
        last_scanned_ts=eff_scan_ts,
        status_color=(slot_meta or {}).get("status_color", ""),
        owner=(slot_meta or {}).get("owner", ""),
        is_spacia=(slot_meta or {}).get("is_spacia", default_is_spacia),
        now_ts=now_s,
    ):
        return None
    if is_cant_be_attacked_reason(block_reason):
        abort_msg = f"Aborted: target {norm_target} is blocked ('can't be attacked') until a newer galaxy scan shows an attackable owner."
    else:
        rem_cd = max(0.0, blocked_until - now_s)
        abort_msg = f"Aborted: target {norm_target} is on protection cooldown ({rem_cd:.0f}s remaining)."
    return aborted_action_response(
        bridge,
        cmd=cmd,
        dry_run=dry_run,
        validated=True,
        message=abort_msg,
        planned=replace(planned, executable_now=False),
        state=state,
    )


def lookup_target_slot_and_row(
    bridge: BrowserBridgeFacade,
    norm_target: str,
) -> tuple[Mapping[str, object] | None, Mapping[str, object] | None]:
    """Look up the cached spy target row and freshest galaxy slot for `norm_target`."""
    ctx = bridge.ctx
    target_row: Mapping[str, object] | None = next(
        (
            r
            for r in (ctx.raid_targets or ())
            if normalize_coords(str(r.get("coords") or r.get("target_coords") or "")) == norm_target
        ),
        None,
    )
    if target_row is None and ctx.db is not None:
        found = ctx.db.get_spy_target_by_coords(norm_target)
        if isinstance(found, Mapping):
            # A row read straight from the database carries no block for a lost battle or a hidden defence.
            target_row = next(iter(bridge.state_cache.enrich_raid_targets([found])), found)
    gs_slot: Mapping[str, object] | None = None
    if ctx.db is not None:
        m_gsp = re.match(r"^(\d+):(\d+):(\d+)$", norm_target)
        if m_gsp:
            sys_slots = ctx.db.get_galaxy_slots(galaxy=int(m_gsp.group(1)), system=int(m_gsp.group(2)), limit=20)
            gs_slot = next(
                (
                    s
                    for s in sys_slots
                    if isinstance(s, Mapping) and normalize_coords(str(s.get("coords") or "")) == norm_target
                ),
                None,
            )
    eff_slot = (
        gs_slot
        if (
            gs_slot is not None
            and safe_api_float(gs_slot.get("last_scanned_ts", 0.0))
            >= safe_api_float((target_row or {}).get("last_scanned_ts", 0.0))
        )
        else target_row
    )
    return target_row, eff_slot


def check_attack_slot_status(
    bridge: BrowserBridgeFacade,
    *,
    state: GameState,
    planned: PlannedAction,
    norm_target: str,
    dry_run: bool,
    target_row: Mapping[str, object] | None,
    eff_slot: Mapping[str, object] | None,
) -> tuple[dict[str, object] | None, bool, bool]:
    """Validate galaxy-slot/row ownership and protection state for `attack`; returns `(abort_resp, is_inactive, is_spacia)`."""
    meta = eff_slot or target_row or {}
    is_inactive = bool(meta.get("is_inactive", False))
    is_spacia = bool(meta.get("is_spacia", False))
    status_color = game_data.safe_key(meta.get("status_color") or "").strip().lower()
    atk_owner = game_data.safe_key(meta.get("owner") or "").strip()
    atk_pname = game_data.safe_key(meta.get("planet_name") or meta.get("name") or "").strip()
    if status_color == "yellow":
        is_inactive = True
    if eff_slot is not None and (
        (status_color == "free" and not is_spacia) or (not is_spacia and not atk_owner and not atk_pname)
    ):
        return (
            aborted_action_response(
                bridge,
                cmd="attack",
                dry_run=dry_run,
                message=f"Aborted: target {norm_target} is uninhabited/ownerless and cannot be attacked.",
                planned=replace(planned, executable_now=False),
                state=state,
            ),
            is_inactive,
            is_spacia,
        )
    if status_color in ("blue", "green", "white", "purple", "dark_red") and not is_spacia:
        return (
            aborted_action_response(
                bridge,
                cmd="attack",
                dry_run=dry_run,
                message=f"Aborted: target {norm_target} is protected ({status_color}).",
                planned=planned,
                state=state,
            ),
            is_inactive,
            is_spacia,
        )
    if (
        status_color == "light_red"
        and not is_inactive
        and not is_spacia
        and not bridge.ctx.strategy_config.allow_pvp_in_az
    ):
        return (
            aborted_action_response(
                bridge,
                cmd="attack",
                dry_run=dry_run,
                message=f"Aborted: target {norm_target} is an active player and allow_pvp_in_az=false.",
                planned=planned,
                state=state,
            ),
            is_inactive,
            is_spacia,
        )
    az_abort = check_target_points_and_az_abort_msg(
        state,
        kind="ATTACK",
        norm_target=norm_target,
        target_row=target_row,
        eff_slot=eff_slot,
        default_is_spacia=is_spacia,
        known_slot=eff_slot is not None and eff_slot is not target_row,
    )
    if az_abort is not None:
        return (
            aborted_action_response(
                bridge,
                cmd="attack",
                dry_run=dry_run,
                validated=True,
                message=az_abort,
                planned=replace(planned, executable_now=False),
                state=state,
            ),
            is_inactive,
            is_spacia,
        )
    return None, is_inactive, is_spacia


def cmd_abandon_colony(bridge: BrowserBridgeFacade, params: AbandonColonyParams) -> dict[str, object]:
    """Handle `abandon_colony` command."""

    def _run(session: BrowserCommandSession) -> dict[str, object]:
        pid = parse_command_int("planet_id", params.planet_id, allow_none=True, min_val=1, max_val=2**63 - 1)
        norm_tc = (
            normalize_coords(params.target_coords.strip())
            if isinstance(params.target_coords, str)
            and re.fullmatch(r"\d{1,2}:\d{1,3}:\d{1,2}", params.target_coords.strip(), re.ASCII)
            else ""
        )
        if pid is None and not norm_tc:
            raise ApiRequestError("'abandon_colony' command requires 'planet_id' or 'target_coords'.")
        min_col_f = parse_command_int(
            "min_colony_fields", params.min_colony_fields, allow_none=True, min_val=50, max_val=1000
        ) or max(50, safe_api_int(bridge.ctx.strategy_config.min_colony_fields, 300))
        state = session.cached_or_fetch(
            include_buildings=False, include_research=False, include_shipyard=False, include_home=False
        )
        if pid is not None:
            planet = bridge.ctx.resolve_planet(state, pid)
        else:
            p_found = next((p for p in state.planets if normalize_coords(p.coords) == norm_tc), None)
            if p_found is None:
                raise ApiRequestError(f"Unknown colony coordinates {norm_tc}.")
            planet = p_found
        safe_ab = is_undersized_fresh_colony(planet, state, min_col_f)
        planned = PlannedAction(
            priority="P1",
            kind="ABANDON_COLONY",
            planet_id=planet.planet_id,
            planet_coords=planet.coords,
            target_level=min_col_f,
            target_name=f"Delete colony {planet.coords} ({planet.fields_max}/{min_col_f} fields)",
            reason=(
                f"Delete undersized colony {planet.coords} ({planet.fields_max} < {min_col_f} fields)"
                if safe_ab
                else f"Safety check blocked deleting {planet.coords} ({planet.fields_used}/{planet.fields_max} fields)"
            ),
            executable_now=True,
        )
        if not params.dry_run and not bridge.ctx.live_executor.allow_colonize:
            return bridge.execute_and_summarize_browser(
                "abandon_colony", session.exec_client(planned), state, planned, dry_run=params.dry_run
            )
        if not safe_ab:
            return aborted_action_response(
                bridge,
                cmd="abandon_colony",
                dry_run=params.dry_run,
                message=(
                    f"Aborted safety check: refusing to delete [{planet.coords}] "
                    f"({planet.fields_used}/{planet.fields_max} fields) — Homeworld, developed, "
                    f"stationed fleet/defense, or >= {min_col_f} fields."
                ),
                planned=replace(planned, executable_now=False),
                state=state,
            )
        res_ab = bridge.execute_and_summarize_browser(
            "abandon_colony", session.exec_client(planned), state, planned, dry_run=params.dry_run
        )
        if res_ab.get("executed"):
            ctx = bridge.ctx
            ctx.last_buildings_fetched = False
            ctx.last_shipyard_sync_at = 0.0
            ctx.last_shipyard_sync_sig = None
            ctx.economy_rates.pop(planet.planet_id, None)
            ctx.economy_sync_timestamps.pop(planet.planet_id, None)
            ctx.throttle_timestamps.pop(planet.planet_id, None)
            if ctx.metal_overflow_paused_planets.pop(planet.planet_id, None) is not None:
                bridge.lifecycle.persist_runtime_state()
            ctx.fleet_slot_cooldown_until.pop(planet.planet_id, None)
            ctx.invalidate_dashboard_cache()
            bridge.publish_snapshot()
        return res_ab

    return run_browser_command(bridge, "abandon_colony", {"dry_run": params.dry_run, "refresh": params.refresh}, _run)


def resolve_escape_target_coords(
    raw_target_coords: object,
    raw_target_name: object,
    planet_coords: object,
) -> str:
    """Resolve and normalize escape destination coordinates from request fields or origin slot wrap."""
    tc_str = raw_target_coords.strip() if isinstance(raw_target_coords, str) else ""
    tn_str = raw_target_name.strip() if isinstance(raw_target_name, str) else ""
    if tc_str:
        m_tc = re.search(r"(\d{1,2}):(\d{1,3}):(\d{1,2})", tc_str, re.ASCII)
        if not m_tc:
            raise ApiRequestError("'escape_flight' field 'target_coords' must contain GG:SSS:PP.")
        return normalize_coords(m_tc.group(0))
    if tn_str:
        m_tn = re.search(r"(\d{1,2}):(\d{1,3}):(\d{1,2})", tn_str, re.ASCII)
        if m_tn:
            return normalize_coords(m_tn.group(0))
    m_origin = re.search(r"(\d{1,2}):(\d{1,3}):(\d{1,2})", str(planet_coords or ""), re.ASCII)
    if m_origin:
        return f"{int(m_origin.group(1)):02d}:{int(m_origin.group(2)):03d}:{(int(m_origin.group(3)) % 16) + 1:02d}"
    return "01:001:02"


def apply_command_provenance(
    planned: PlannedAction,
    *,
    cmd: str,
    reason: object = None,
    priority: object = None,
    manual_queue_id: object = None,
) -> PlannedAction:
    """Apply optional `reason`, `priority`, and `manual_queue_id` from a fleet command payload."""
    if reason is not None and not isinstance(reason, str):
        raise ApiRequestError(f"'{cmd}' field 'reason' must be a string.")
    raw_reason = reason.strip() if isinstance(reason, str) else ""
    eff_reason = bounded_api_str(raw_reason, default=planned.reason) if raw_reason else planned.reason
    eff_priority = planned.priority
    if priority is not None:
        if not isinstance(priority, str) or priority.strip().upper() not in ("P0", "P1", "P2", "P3"):
            raise ApiRequestError(f"'{cmd}' field 'priority' must be one of P0, P1, P2, P3.")
        eff_priority = priority.strip().upper()
    mq_id = parse_command_int("manual_queue_id", manual_queue_id, allow_none=True, min_val=1, max_val=2**63 - 1)
    return replace(
        planned,
        priority=eff_priority,
        reason=eff_reason,
        manual_queue_id=planned.manual_queue_id if mq_id is None else mq_id,
    )
