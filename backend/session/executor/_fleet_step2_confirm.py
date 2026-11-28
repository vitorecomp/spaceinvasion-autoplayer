"""Step 2 (`internalSendFleetFinish`) confirm verification, state update, and flight metadata finalizer."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace

from bs4 import BeautifulSoup

from backend.core.coords import normalize_coords
from backend.core.model import PlannedAction
from backend.parsing.fleet_actions import find_newly_dispatched_escape_flight_id
from backend.parsing.models import GameState, Resources
from backend.session.executor._escape_fuel_ops import enrich_escape_or_fuel_abort
from backend.session.executor._fleet_step1 import BuildUpdatedStateFn
from backend.session.executor._fleet_step2_checks import build_dispatch_success_result, check_confirm_response_blocks
from backend.session.executor._planet_state import read_overview_from_action_page
from backend.session.executor._protocols import BrowserClientLike, ExecutorContext
from backend.session.executor._types import ExecutionResult


def finalize_step2_confirm(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    state: GameState,
    act: PlannedAction,
    *,
    build_updated_state_fn: BuildUpdatedStateFn,
    confirm_html: str,
    ships_to_send: Mapping[str, int],
    mission_kind: str,
    tname_s: str,
    coords_s: str,
    t_gal: int,
    t_sys: int,
    t_pos: int,
    eff_cargo: Resources | None,
    slot_status: tuple[int, int] | None,
    speed_pct: int | None,
    send_html: str = "",
    send_soup: BeautifulSoup | None = None,
) -> ExecutionResult:
    """Validate Step 2 finish HTML, update cached state, and attach speed/escape flight details."""
    confirm_abort = check_confirm_response_blocks(
        confirm_html,
        action=act,
        mission_kind=mission_kind,
        tname_s=tname_s,
        ships_to_send=ships_to_send,
    )
    if confirm_abort is not None:
        return enrich_escape_or_fuel_abort(
            confirm_abort,
            state=state,
            action=act,
            mission_kind=mission_kind,
            ships_to_send=ships_to_send,
            page_html=confirm_html,
            send_html=send_html,
            send_soup=send_soup,
        )

    ctx.executed_timestamps.append(ctx.clock())
    confirm_str = confirm_html if isinstance(confirm_html, str) else ""
    updated = read_overview_from_action_page(
        client,
        state,
        act.planet_id,
        confirm_str,
        deduct_ships=ships_to_send,
    )
    updated_state = build_updated_state_fn(client, state, act, updated, page_html=confirm_str, is_fleet=True)
    res = build_dispatch_success_result(
        action=act,
        updated_state=updated_state,
        ships_to_send=ships_to_send,
        mission_kind=mission_kind,
        t_gal=t_gal,
        t_sys=t_sys,
        t_pos=t_pos,
        coords_s=coords_s,
        cargo_resources=eff_cargo,
        slot_status=slot_status,
    )
    det = dict(res.details or {})
    if speed_pct is not None:
        det["speed_pct"] = int(speed_pct)
    if mission_kind == "ESCAPE":
        orig_c = normalize_coords(coords_s) or coords_s
        dest_c = f"{t_gal:02d}:{t_sys:03d}:{t_pos:02d}"
        det["origin_coords"] = orig_c
        det["dest_coords"] = dest_c
        det["ships"] = {str(k): int(v) for k, v in ships_to_send.items() if int(v) > 0}
        fid = find_newly_dispatched_escape_flight_id(
            confirm_str,
            origin_coords=orig_c,
            dest_coords=dest_c,
            ships=ships_to_send,
        )
        if fid:
            det["flight_id"] = fid
    if det:
        res = replace(res, details=det)
    return res


__all__ = ["finalize_step2_confirm"]
