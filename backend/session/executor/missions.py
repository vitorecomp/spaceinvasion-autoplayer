"""Fleet mission execution collaborator (`SCAN_GALAXY`, `ESCAPE_FLIGHT`, `ATTACK`, `SPY`, `RECYCLE`, `COLONIZE`, `TRANSPORT`, `STATION`)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace

from backend.core import catalog
from backend.core.colony_escape_reserve import reserved_s3_for_planet
from backend.core.coords import normalize_coords
from backend.core.hostile_fast import is_p0_escape_action, p0_escape_fast_scope
from backend.core.model import PlannedAction, is_raid_colony_action
from backend.core.raid_ships import parse_raid_fleet_note
from backend.core.save_cargo import parse_save_reserve_note
from backend.core.standing_save import (
    is_standing_save_reason,
    normalize_speed_pct,
    parse_escape_ships_note,
    parse_escape_speed_note,
)
from backend.parsing.models import GalaxySlot, GameState
from backend.session.executor._fleet_step1 import (
    BuildUpdatedStateFn,
    NavigateAndSelectFn,
    SelectPlanetFn,
)
from backend.session.executor._missions_event_flight import execute_event_flight as execute_event_flight_impl
from backend.session.executor._missions_galaxy import scan_galaxy_system
from backend.session.executor._missions_helpers import (
    compute_transport_cargo_and_ships,
    find_origin_planet,
    resolve_colonize_ships_and_cargo,
    resolve_own_origin_and_dest,
    resolve_station_ships,
    select_attack_ships,
    select_escape_ships,
)
from backend.session.executor._missions_quick_spy import try_quick_galaxy_spy
from backend.session.executor._protocols import (
    BrowserClientLike,
    ExecutorContext,
    PlannedActionLike,
)
from backend.session.executor._types import ExecutionResult, safe_str
from backend.session.executor.fleet_dispatch import FleetMissionDispatcher, coerce_action


class MissionRunner:
    """Executes all Galaxy scan and fleet mission actions using `FleetMissionDispatcher`."""

    def __init__(
        self,
        ctx: ExecutorContext,
        dispatcher: FleetMissionDispatcher,
        *,
        navigate_and_select_fn: NavigateAndSelectFn,
        select_planet_fn: SelectPlanetFn | None = None,
        build_updated_state_fn: BuildUpdatedStateFn,
    ) -> None:
        self._ctx = ctx
        self._dispatcher = dispatcher
        self._navigate_and_select_fn = navigate_and_select_fn
        self._select_planet_fn = select_planet_fn
        self._build_updated_state_fn = build_updated_state_fn
        self.last_galaxy_slots: list[GalaxySlot] = []

    def execute_scan_galaxy(
        self,
        client: BrowserClientLike,
        state: GameState,
        action: PlannedAction | PlannedActionLike,
    ) -> ExecutionResult:
        """Scan the requested Galaxy `[GG:SSS]` system without consuming hourly mutation budget."""
        _ = state
        act = coerce_action(action)
        result, slots = scan_galaxy_system(client, act)
        self.last_galaxy_slots = slots
        return result

    def execute_escape_flight(
        self,
        client: BrowserClientLike,
        state: GameState,
        action: PlannedAction | PlannedActionLike,
        *,
        active_planet_confirmed: bool = True,
        ships: Mapping[str, int] | None = None,
        speed_pct: int | None = None,
        pack_cargo: bool | None = None,
    ) -> ExecutionResult:
        """Dispatch an `ESCAPE` fleetsave flight (requested ship subset or all mobile hulls, optional speed)."""
        act = coerce_action(action)
        planet = find_origin_planet(state, act.planet_id)
        wanted = ships if ships is not None else (parse_escape_ships_note(act.reason) or None)
        is_standing = is_standing_save_reason(act.reason)
        is_tutorial = "tutorial" in safe_str(act.reason).lower()
        all_docked_on_dispatch = (
            str(act.priority or "").strip().upper() == "P0"
            and ships is None
            and wanted is None
            and not is_standing
            and not is_tutorial
        )
        ships_to_send = select_escape_ships(planet, act, wanted=wanted)
        if not ships_to_send and not all_docked_on_dispatch:
            return ExecutionResult(
                executed=False,
                dry_run=False,
                action=act,
                message=f"Aborted: no stationed mobile ships on [{safe_str(act.planet_coords)}].",
            )
        eff_speed = normalize_speed_pct(speed_pct) if speed_pct is not None else parse_escape_speed_note(act.reason)
        eff_pack = bool(pack_cargo) if pack_cargo is not None else (not is_standing)
        surplus_reserve = parse_save_reserve_note(act.reason) if not eff_pack else None
        p0_fast = is_p0_escape_action(act) and (not self._ctx.dry_run)
        with p0_escape_fast_scope(p0_fast):
            return self._dispatcher.dispatch_fleet_mission(
                client,
                state,
                act,
                ships_to_send=ships_to_send,
                mission_kind="ESCAPE",
                active_planet_confirmed=active_planet_confirmed,
                dry_run=bool(self._ctx.dry_run),
                speed_pct=eff_speed,
                pack_escape_cargo=eff_pack,
                surplus_reserve=surplus_reserve,
                all_docked_on_dispatch=all_docked_on_dispatch,
            )

    def execute_attack(
        self,
        client: BrowserClientLike,
        state: GameState,
        action: PlannedAction | PlannedActionLike,
        *,
        active_planet_confirmed: bool = True,
    ) -> ExecutionResult:
        """Dispatch an `ATTACK` fleet: the hulls its `[Fleet: ...]` note names, or every docked raid hull."""
        act = coerce_action(action)
        planet = find_origin_planet(state, act.planet_id)
        resv_s3 = reserved_s3_for_planet(state, self._ctx, planet.planet_id) if planet is not None else 0
        ships_to_send = select_attack_ships(
            planet,
            parse_raid_fleet_note(act.reason),
            allow_starbases=bool(self._ctx.starbases_fly_missions),
            reserved_s3=resv_s3,
        )
        if not ships_to_send:
            return ExecutionResult(
                executed=False,
                dry_run=False,
                action=act,
                message=f"Aborted: no stationed combat or transport ships on [{safe_str(act.planet_coords)}].",
            )
        return self._dispatcher.dispatch_fleet_mission(
            client,
            state,
            act,
            ships_to_send=ships_to_send,
            mission_kind="ATTACK",
            active_planet_confirmed=active_planet_confirmed,
        )

    def execute_spy(
        self,
        client: BrowserClientLike,
        state: GameState,
        action: PlannedAction | PlannedActionLike,
        *,
        active_planet_confirmed: bool = True,
    ) -> ExecutionResult:
        """Dispatch espionage probes (`s10`), preferring visible 2D Galaxy quick-spy."""
        act = coerce_action(action)
        planet = find_origin_planet(state, act.planet_id)
        avail = catalog.cap_json_int(catalog.safe_int(planet.ships.get("s10", 0), 0)) if planet is not None else 0
        if avail <= 0:
            return ExecutionResult(
                executed=False,
                dry_run=False,
                action=act,
                message=f"Aborted: no spy probes (s10) stationed on [{safe_str(act.planet_coords)}].",
            )
        probe_count = min(avail, max(1, catalog.cap_json_int(catalog.safe_int(act.target_level, 1))))
        if bool(self._ctx.spy_via_galaxy_bar):
            q_res, q_slots = try_quick_galaxy_spy(
                self._ctx,
                client,
                state,
                act,
                probe_count=probe_count,
                active_planet_confirmed=active_planet_confirmed,
                navigate_and_select_fn=self._navigate_and_select_fn,
                build_updated_state_fn=self._build_updated_state_fn,
            )
            if q_slots is not None:
                self.last_galaxy_slots = q_slots
            if q_res is not None:
                return q_res
        return self._dispatcher.dispatch_fleet_mission(
            client,
            state,
            act,
            ships_to_send={"s10": probe_count},
            mission_kind="SPY",
            active_planet_confirmed=active_planet_confirmed,
        )

    def execute_recycle(
        self,
        client: BrowserClientLike,
        state: GameState,
        action: PlannedAction | PlannedActionLike,
        *,
        active_planet_confirmed: bool = True,
    ) -> ExecutionResult:
        """Dispatch stationed recyclers (`s11`) to harvest a target debris/rubble field."""
        act = coerce_action(action)
        planet = find_origin_planet(state, act.planet_id)
        avail = catalog.cap_json_int(catalog.safe_int(planet.ships.get("s11", 0), 0)) if planet is not None else 0
        if avail <= 0:
            return ExecutionResult(
                executed=False,
                dry_run=False,
                action=act,
                message=f"Aborted: no recyclers (s11) stationed on [{safe_str(act.planet_coords)}].",
            )
        req_qty = catalog.safe_optional_int(act.target_level, None)
        rec_count = min(avail, max(1, catalog.cap_json_int(req_qty))) if req_qty is not None else avail
        return self._dispatcher.dispatch_fleet_mission(
            client,
            state,
            act,
            ships_to_send={"s11": rec_count},
            mission_kind="RECYCLE",
            active_planet_confirmed=active_planet_confirmed,
        )

    def execute_colonize(
        self,
        client: BrowserClientLike,
        state: GameState,
        action: PlannedAction | PlannedActionLike,
        *,
        active_planet_confirmed: bool = True,
        inspect: bool = False,
    ) -> ExecutionResult:
        """Dispatch `s8: 1` (plus optional escort ships & starter cargo) for normal or `[RK]` colonization."""
        act = coerce_action(action)
        eff_dry = bool(inspect or act.kind == "COLONIZE_INSPECT" or self._ctx.dry_run)
        planet = find_origin_planet(state, act.planet_id)
        ships_to_send, req_cargo, guard_err = resolve_colonize_ships_and_cargo(state, planet, act, dry_run=eff_dry)
        if guard_err is not None:
            return guard_err
        mission_kind = "COLONIZE-RK" if is_raid_colony_action(act) else "COLONIZE"
        return self._dispatcher.dispatch_fleet_mission(
            client,
            state,
            act,
            ships_to_send=ships_to_send,
            mission_kind=mission_kind,
            active_planet_confirmed=active_planet_confirmed,
            cargo_resources=req_cargo,
            dry_run=eff_dry,
        )

    def execute_transport(
        self,
        client: BrowserClientLike,
        state: GameState,
        action: PlannedAction | PlannedActionLike,
        *,
        active_planet_confirmed: bool = True,
    ) -> ExecutionResult:
        """Dispatch an inter-planet resource Transport strictly between two owned planets."""
        act = coerce_action(action)
        origin, dest, guard_err = resolve_own_origin_and_dest(state, act, mission_label="Transport")
        if guard_err is not None or origin is None or dest is None:
            return guard_err or ExecutionResult(executed=False, dry_run=False, action=act, message="Aborted.")
        safe_cargo, ships_to_send, cargo_err = compute_transport_cargo_and_ships(
            state,
            origin,
            act,
            reserved_s3=reserved_s3_for_planet(state, self._ctx, origin.planet_id),
            cfg=self._ctx,
        )
        if cargo_err is not None or safe_cargo is None:
            return cargo_err or ExecutionResult(executed=False, dry_run=False, action=act, message="Aborted.")
        norm_act = replace(
            act,
            target_id=dest.planet_id,
            target_name=f"Transport -> {normalize_coords(dest.coords)} ({dest.name})",
        )
        return self._dispatcher.dispatch_fleet_mission(
            client,
            state,
            norm_act,
            ships_to_send=ships_to_send,
            mission_kind="TRANSPORT",
            active_planet_confirmed=active_planet_confirmed,
            cargo_resources=safe_cargo,
        )

    def execute_station(
        self,
        client: BrowserClientLike,
        state: GameState,
        action: PlannedAction | PlannedActionLike,
        *,
        active_planet_confirmed: bool = True,
    ) -> ExecutionResult:
        """Dispatch a one-way Station (ship deployment) strictly between two owned non-raid planets."""
        act = coerce_action(action)
        origin, dest, guard_err = resolve_own_origin_and_dest(state, act, mission_label="Station")
        if guard_err is not None or origin is None or dest is None:
            return guard_err or ExecutionResult(executed=False, dry_run=False, action=act, message="Aborted.")
        ships_to_send, ship_err = resolve_station_ships(
            origin,
            dest,
            act,
            reserved_s3=reserved_s3_for_planet(state, self._ctx, origin.planet_id),
        )
        if ship_err is not None:
            return ship_err
        norm_act = replace(
            act,
            target_id=dest.planet_id,
            target_name=f"Station -> {normalize_coords(dest.coords)} ({dest.name})",
        )
        return self._dispatcher.dispatch_fleet_mission(
            client,
            state,
            norm_act,
            ships_to_send=ships_to_send,
            mission_kind="STATION",
            active_planet_confirmed=active_planet_confirmed,
        )

    def execute_event_flight(
        self,
        client: BrowserClientLike,
        state: GameState,
        action: PlannedAction | PlannedActionLike,
        *,
        active_planet_confirmed: bool = True,
    ) -> ExecutionResult:
        """Dispatch a 2D Galaxy `#flight-event` (Santa / Treasure Hunt) flight with `s10` Spy probes."""
        act = coerce_action(action)
        result, slots = execute_event_flight_impl(
            self._ctx,
            client,
            state,
            act,
            active_planet_confirmed=active_planet_confirmed,
            navigate_and_select_fn=self._navigate_and_select_fn,
            build_updated_state_fn=self._build_updated_state_fn,
        )
        if slots:
            self.last_galaxy_slots = slots
        return result


__all__ = ["MissionRunner"]
