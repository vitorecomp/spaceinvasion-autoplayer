"""Two-step fleet dispatch collaborator (`internalFleet` -> `internalSendFleet` -> `internalSendFleetFinish`)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
import re

from bs4 import BeautifulSoup

from backend.core.model import PlannedAction
from backend.core.model import Resources as ModelResources
from backend.parsing.models import GameState, Resources
from backend.session.executor._escape_fuel_ops import (
    attach_escape_cargo_details,
    enrich_escape_or_fuel_abort,
    resolve_live_escape_ships,
    resolve_step2_effective_cargo,
)
from backend.session.executor._fleet_errors import (
    extract_fleet_server_error,
    extract_mission_forbidden_reason,
    is_unattackable_target_html,
    pick_send_fleet_form_css,
)
from backend.session.executor._fleet_p0_step2 import maybe_wait_complete_step2_html
from backend.session.executor._fleet_radio import match_mission_radio
from backend.session.executor._fleet_step1 import (
    BuildUpdatedStateFn,
    NavigateAndSelectFn,
    SelectPlanetFn,
    ensure_fleet_origin_planet,
    submit_step1_form,
)
from backend.session.executor._fleet_step2 import submit_step2_launch
from backend.session.executor._fleet_step2_checks import check_step1_response_blocks
from backend.session.executor._fleet_step2_confirm import finalize_step2_confirm
from backend.session.executor._fleet_step2_escape import EscapeCargoPlan, plan_escape_step2_cargo
from backend.session.executor._fleet_step2_inspect import inspect_step2_mission_form
from backend.session.executor._protocols import (
    BrowserClientLike,
    ExecutorContext,
    PlannedActionLike,
    coerce_planned_action,
)
from backend.session.executor._types import ExecutionResult, safe_str

_TARGET_COORDS_RE = re.compile(r"(\d{1,2}):(\d{1,3}):(\d{1,2})", re.ASCII)
_ASTEROID_MARKER_RE = re.compile(r"\[\s*a\s*\]|\basteroid\b", re.IGNORECASE)


def coerce_action(action: PlannedAction | PlannedActionLike) -> PlannedAction:
    """Return a canonical `core.model.PlannedAction` from either canonical or legacy actions."""
    return action if isinstance(action, PlannedAction) else coerce_planned_action(action)


def to_parsing_resources(res: Resources | ModelResources | None) -> Resources | None:
    """Normalize either `parsing.models.Resources` or `core.model.Resources` into `parsing.models.Resources`."""
    if res is None:
        return None
    if isinstance(res, Resources):
        return res
    return Resources(
        pig_iron=res.pig_iron,
        metal=res.metal,
        kryptonite=res.kryptonite,
        spice=res.spice,
    )


def _has_step2_form(soup: BeautifulSoup) -> bool:
    return (
        soup.select_one('input[type="radio"]') is not None
        or soup.select_one('form[action*="internalSendFleetFinish"]') is not None
    )


def _prepare_step2_html(
    client: BrowserClientLike,
    act: PlannedAction,
    *,
    nav_token1: str | None,
    mission_kind: str,
    tname_s: str,
    ships_to_send: Mapping[str, int],
) -> tuple[str, BeautifulSoup, str, ExecutionResult | None]:
    send_html = client._wait_frame_ready("F_Hauptframe", expected_action="internalSendFleet", nav_token=nav_token1)
    send_soup = BeautifulSoup(send_html or "", "html.parser")
    block_res = check_step1_response_blocks(
        send_html, send_soup, action=act, mission_kind=mission_kind, tname_s=tname_s, ships_to_send=ships_to_send
    )
    form_css = pick_send_fleet_form_css(send_soup)
    send_html, send_soup = maybe_wait_complete_step2_html(
        client, send_html, send_soup, form_css, mission_kind=mission_kind, step1_blocked=block_res is not None
    )
    if block_res is None:
        form_css = pick_send_fleet_form_css(send_soup)
        block_res = check_step1_response_blocks(
            send_html, send_soup, action=act, mission_kind=mission_kind, tname_s=tname_s, ships_to_send=ships_to_send
        )
    return send_html, send_soup, form_css, block_res


class FleetMissionDispatcher:
    """Executes the two-step SpaceInvasion fleet dispatch flow with explicit collaborator injection."""

    def __init__(
        self,
        ctx: ExecutorContext,
        *,
        navigate_and_select_fn: NavigateAndSelectFn,
        select_planet_fn: SelectPlanetFn | None = None,
        build_updated_state_fn: BuildUpdatedStateFn,
    ) -> None:
        self._ctx = ctx
        self._navigate_and_select_fn = navigate_and_select_fn
        self._select_planet_fn = select_planet_fn
        self._build_updated_state_fn = build_updated_state_fn

    def _launch_and_confirm_step2(
        self,
        client: BrowserClientLike,
        state: GameState,
        act: PlannedAction,
        *,
        send_html: str,
        send_soup: BeautifulSoup,
        form_css: str,
        mission_kind: str,
        ships_to_send: Mapping[str, int],
        tname_s: str,
        coords_s: str,
        t_gal: int,
        t_sys: int,
        t_pos: int,
        eff_cargo: Resources | None,
        slot_status: tuple[int, int] | None,
        speed_pct: int | None,
        esc_plan: EscapeCargoPlan | None,
    ) -> ExecutionResult:
        nav_token2, step2_abort = submit_step2_launch(
            self._ctx,
            client,
            action=act,
            send_html=send_html,
            send_soup=send_soup,
            form_css=form_css,
            mission_kind=mission_kind,
            tname_s=tname_s,
            cargo_resources=eff_cargo,
            speed_pct=speed_pct,
        )
        if step2_abort is not None:
            return enrich_escape_or_fuel_abort(
                step2_abort,
                state=state,
                action=act,
                mission_kind=mission_kind,
                ships_to_send=ships_to_send,
                page_html=send_html,
                send_html=send_html,
                send_soup=send_soup,
            )
        confirm_html = client._wait_frame_ready("F_Hauptframe", nav_token=nav_token2)
        final_res = finalize_step2_confirm(
            self._ctx,
            client,
            state,
            act,
            build_updated_state_fn=self._build_updated_state_fn,
            confirm_html=confirm_html,
            ships_to_send=ships_to_send,
            mission_kind=mission_kind,
            tname_s=tname_s,
            coords_s=coords_s,
            t_gal=t_gal,
            t_sys=t_sys,
            t_pos=t_pos,
            eff_cargo=eff_cargo,
            slot_status=slot_status,
            speed_pct=speed_pct,
            send_html=send_html,
            send_soup=send_soup,
        )
        return attach_escape_cargo_details(final_res, esc_plan) if final_res.executed else final_res

    def _run_step2_and_confirm(
        self,
        client: BrowserClientLike,
        state: GameState,
        act: PlannedAction,
        *,
        nav_token1: str | None,
        slot_status: tuple[int, int] | None,
        ships_to_send: Mapping[str, int],
        mission_kind: str,
        tname_s: str,
        coords_s: str,
        t_gal: int,
        t_sys: int,
        t_pos: int,
        cargo: Resources | None,
        dry_run: bool = False,
        speed_pct: int | None = None,
        pack_escape_cargo: bool = True,
        surplus_reserve: Resources | None = None,
    ) -> ExecutionResult:
        send_html, send_soup, form_css, step1_block_res = _prepare_step2_html(
            client, act, nav_token1=nav_token1, mission_kind=mission_kind, tname_s=tname_s, ships_to_send=ships_to_send
        )
        esc_plan = (
            plan_escape_step2_cargo(
                state,
                act,
                send_html=send_html,
                send_soup=send_soup,
                form_css=form_css,
                ships_to_send=ships_to_send,
                pack_full=pack_escape_cargo,
                surplus_reserve=surplus_reserve,
            )
            if mission_kind == "ESCAPE"
            else None
        )
        if dry_run and (step1_block_res is None or _has_step2_form(send_soup)):
            insp = inspect_step2_mission_form(
                client,
                action=act,
                send_html=send_html,
                send_soup=send_soup,
                form_css=form_css,
                mission_kind=mission_kind,
                ships_to_send=ships_to_send,
                coords_s=coords_s,
                target_coords=f"{t_gal:02d}:{t_sys:03d}:{t_pos:02d}",
                cargo_resources=cargo,
                speed_pct=speed_pct,
            )
            return attach_escape_cargo_details(insp, esc_plan) if surplus_reserve is not None else insp
        if step1_block_res is not None:
            blocked_res = replace(step1_block_res, dry_run=dry_run) if dry_run else step1_block_res
            return enrich_escape_or_fuel_abort(
                blocked_res,
                state=state,
                action=act,
                mission_kind=mission_kind,
                ships_to_send=ships_to_send,
                page_html=send_html,
                send_html=send_html,
                send_soup=send_soup,
            )
        eff_cargo, tr_abort = resolve_step2_effective_cargo(
            state,
            act,
            mission_kind=mission_kind,
            send_html=send_html,
            send_soup=send_soup,
            ships_to_send=ships_to_send,
            cargo=cargo,
            coords_s=coords_s,
            esc_plan=esc_plan,
        )
        if tr_abort is not None:
            return tr_abort
        return self._launch_and_confirm_step2(
            client,
            state,
            act,
            send_html=send_html,
            send_soup=send_soup,
            form_css=form_css,
            mission_kind=mission_kind,
            ships_to_send=ships_to_send,
            tname_s=tname_s,
            coords_s=coords_s,
            t_gal=t_gal,
            t_sys=t_sys,
            t_pos=t_pos,
            eff_cargo=eff_cargo,
            slot_status=slot_status,
            speed_pct=speed_pct,
            esc_plan=esc_plan,
        )

    def dispatch_fleet_mission(
        self,
        client: BrowserClientLike,
        state: GameState,
        action: PlannedAction | PlannedActionLike,
        *,
        ships_to_send: Mapping[str, int],
        mission_kind: str,
        active_planet_confirmed: bool = True,
        cargo_resources: Resources | ModelResources | None = None,
        dry_run: bool = False,
        speed_pct: int | None = None,
        pack_escape_cargo: bool = True,
        surplus_reserve: Resources | ModelResources | None = None,
        all_docked_on_dispatch: bool = False,
    ) -> ExecutionResult:
        """Dispatch a fleet mission through `internalFleet` Step 1 and `internalSendFleet` Step 2."""
        act = coerce_action(action)
        tname_s = safe_str(act.target_name)
        reason_s = safe_str(act.reason)
        coords_s = safe_str(act.planet_coords)
        m = _TARGET_COORDS_RE.search(tname_s)
        if not m:
            bad_tname = None if act.target_name is None else tname_s
            return ExecutionResult(
                executed=False,
                dry_run=False,
                action=act,
                message=f"Aborted: could not parse target coordinates from {bad_tname!r}.",
            )
        t_gal, t_sys, t_pos = int(m.group(1)), int(m.group(2)), int(m.group(3))
        is_asteroid = bool(_ASTEROID_MARKER_RE.search(f"{tname_s} {reason_s}"))
        cargo = to_parsing_resources(cargo_resources)

        fleet_html, did_force_reconfirm, origin_abort = ensure_fleet_origin_planet(
            self._ctx,
            client,
            state,
            act,
            navigate_and_select_fn=self._navigate_and_select_fn,
            active_planet_confirmed=active_planet_confirmed,
        )
        if origin_abort is not None:
            return origin_abort

        eff_ships: dict[str, int] = resolve_live_escape_ships(
            fleet_html,
            ships_to_send,
            all_docked_on_dispatch=all_docked_on_dispatch,
        )
        nav_token1, slot_status, step1_abort = submit_step1_form(
            self._ctx,
            client,
            state,
            act,
            fleet_html=fleet_html,
            did_force_reconfirm=did_force_reconfirm,
            ships_to_send=eff_ships,
            t_gal=t_gal,
            t_sys=t_sys,
            t_pos=t_pos,
            is_asteroid=is_asteroid,
            mission_kind=mission_kind,
            coords_s=coords_s,
            navigate_and_select_fn=self._navigate_and_select_fn,
            build_updated_state_fn=self._build_updated_state_fn,
            all_docked_on_dispatch=all_docked_on_dispatch,
            eff_ships_out=eff_ships,
        )
        if step1_abort is not None:
            return enrich_escape_or_fuel_abort(
                step1_abort,
                state=state,
                action=act,
                mission_kind=mission_kind,
                ships_to_send=eff_ships,
                page_html=fleet_html,
            )

        return self._run_step2_and_confirm(
            client,
            state,
            act,
            nav_token1=nav_token1,
            slot_status=slot_status,
            ships_to_send=eff_ships,
            mission_kind=mission_kind,
            tname_s=tname_s,
            coords_s=coords_s,
            t_gal=t_gal,
            t_sys=t_sys,
            t_pos=t_pos,
            cargo=cargo,
            dry_run=dry_run,
            speed_pct=speed_pct,
            pack_escape_cargo=pack_escape_cargo,
            surplus_reserve=to_parsing_resources(surplus_reserve),
        )


__all__ = [
    "FleetMissionDispatcher",
    "coerce_action",
    "extract_fleet_server_error",
    "extract_mission_forbidden_reason",
    "is_unattackable_target_html",
    "match_mission_radio",
    "pick_send_fleet_form_css",
    "to_parsing_resources",
]
