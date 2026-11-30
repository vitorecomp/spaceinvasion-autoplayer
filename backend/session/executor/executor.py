"""Thin `ActionExecutor` facade wiring explicit `exec_ops` collaborators via constructors."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import random

from backend.core.model import PlannedAction
from backend.core.page_timing import flush_active_page_load
from backend.parsing.models import GalaxySlot, GameState, Resources
from backend.session.executor._alien_attack import execute_alien_attack_impl
from backend.session.executor._alien_setup import execute_alien_wave_setup_impl
from backend.session.executor._building_upgrade import BuildingUpgradeOps
from backend.session.executor._compat import ExecutorCompatMixin
from backend.session.executor._merchant import execute_merchant_trade_impl
from backend.session.executor._protocols import (
    BrowserClientLike,
    ExecutorContext,
    PlannedActionLike,
    _exec_monotonic,
    _exec_sleep,
    coerce_planned_action,
)
from backend.session.executor._space_pass import SpacePassOps
from backend.session.executor._teleporter import execute_teleporter_action_impl
from backend.session.executor._types import (
    SUPPORTED_EXECUTOR_KINDS,
    TARGET_ID_REQUIRED_KINDS,
    ExecutionResult,
    format_dry_run_suffix,
    is_dry_inspect_dispatch,
    safe_str,
)
from backend.session.executor.build import BuildOps
from backend.session.executor.colony import ColonyOps
from backend.session.executor.fleet_dispatch import FleetMissionDispatcher
from backend.session.executor.fleet_recall import execute_recall_fleet
from backend.session.executor.missions import MissionRunner
from backend.session.executor.planet_select import PlanetSelector
from backend.session.executor.settings_sync import SettingsSyncOps
from backend.session.executor.specialization import execute_specialization_spend
from backend.session.executor.synth import SynthOps
from backend.session.executor.transmitter import TransmitterOps
from backend.session.limiter import PageViewLimiter


class ActionExecutor(ExecutorCompatMixin):
    """Executes approved `PlannedAction` items via explicit `executor` collaborators."""

    def __init__(
        self,
        *,
        dry_run: bool = True,
        max_actions_per_hour: int = 30,
        enforce_hourly_cap: bool = True,
        action_delay_range: tuple[float, float] = (0.4, 0.9),
        allow_fleetsave: bool = False,
        allow_raids: bool = False,
        allow_colonize: bool = False,
        allow_transport: bool = False,
        allow_transmitter: bool = True,
        allow_free_building_upgrades: bool = False,
        allow_synth_nodes: bool = False,
        starbases_fly_missions: bool = False,
        spy_via_galaxy_bar: bool = False,
        fleet_direct_planet_open: bool = True,
        colony_escape_reserve_max_per_planet: int = 25,
        page_limiter: PageViewLimiter | None = None,
        max_limiter_wait: float | None = None,
        clock: Callable[[], float] = _exec_monotonic,
        sleeper: Callable[[float], None] = _exec_sleep,
        rng: Callable[[float, float], float] = random.uniform,
    ) -> None:
        self._ctx = ExecutorContext(
            dry_run=dry_run,
            max_actions_per_hour=max_actions_per_hour,
            enforce_hourly_cap=enforce_hourly_cap,
            action_delay_range=action_delay_range,
            starbases_fly_missions=starbases_fly_missions,
            spy_via_galaxy_bar=spy_via_galaxy_bar,
            fleet_direct_planet_open=fleet_direct_planet_open,
            colony_escape_reserve_max_per_planet=max(0, int(colony_escape_reserve_max_per_planet)),
            page_limiter=page_limiter,
            max_limiter_wait=max_limiter_wait,
            clock=clock,
            sleeper=sleeper,
            rng=rng,
        )
        self.allow_fleetsave, self.allow_raids, self.allow_colonize = allow_fleetsave, allow_raids, allow_colonize
        self.allow_transport, self.allow_transmitter = allow_transport, allow_transmitter
        self.allow_free_building_upgrades, self.allow_synth_nodes = allow_free_building_upgrades, allow_synth_nodes

        self._selector = PlanetSelector(self._ctx, nav_hook=self._nav_hook)
        self._build_ops = BuildOps(self._ctx, self._selector)
        self._building_upgrade_ops = BuildingUpgradeOps(self._ctx, self._selector)
        self._fleet_dispatcher = FleetMissionDispatcher(
            self._ctx,
            navigate_and_select_fn=self._nav_hook,
            select_planet_fn=self._select_hook,
            build_updated_state_fn=self._build_state_hook,
        )
        self._missions = MissionRunner(
            self._ctx,
            self._fleet_dispatcher,
            navigate_and_select_fn=self._nav_hook,
            select_planet_fn=self._select_hook,
            build_updated_state_fn=self._build_state_hook,
        )
        self._transmitter_ops = TransmitterOps(self._ctx, self._selector)
        self._synth_ops = SynthOps(self._ctx)
        self._space_pass_ops = SpacePassOps(self._ctx, self._selector)
        self._colony_ops = ColonyOps(self._ctx, self._selector)
        self._settings_sync = SettingsSyncOps(self._ctx, self._selector)

    def _nav_hook(
        self,
        client: BrowserClientLike,
        state: GameState,
        menu_action: str,
        planet_id: int,
        *,
        active_planet_confirmed: bool = True,
    ) -> str:
        return self._navigate_and_select_planet(
            client, state, menu_action, planet_id, active_planet_confirmed=active_planet_confirmed
        )

    def _select_hook(
        self,
        client: BrowserClientLike,
        planet_id: int,
        *,
        html: str = "",
        require_confirm: bool = False,
    ) -> tuple[bool, str | None]:
        return self._select_planet_if_needed(client, planet_id, html=html, require_confirm=require_confirm)

    def _build_state_hook(
        self,
        client: BrowserClientLike,
        prev_state: GameState | None,
        action: PlannedAction | PlannedActionLike,
        updated_overview: object,
        *,
        page_html: str = "",
        is_home: bool = False,
        is_fleet: bool = False,
        include_buildings: bool = False,
        include_research: bool = False,
        include_shipyard: bool = False,
    ) -> GameState | None:
        return self._build_updated_state(
            client,
            prev_state,
            action,
            updated_overview,
            page_html=page_html,
            is_home=is_home,
            is_fleet=is_fleet,
            include_buildings=include_buildings,
            include_research=include_research,
            include_shipyard=include_shipyard,
        )

    @property
    def page_limiter(self) -> PageViewLimiter | None:
        return self._ctx.page_limiter

    @page_limiter.setter
    def page_limiter(self, value: PageViewLimiter | None) -> None:
        self._ctx.page_limiter = value

    @property
    def dry_run(self) -> bool:
        return self._ctx.dry_run

    @dry_run.setter
    def dry_run(self, value: bool) -> None:
        self._ctx.dry_run = bool(value)

    @property
    def max_actions_per_hour(self) -> int:
        return self._ctx.max_actions_per_hour

    @max_actions_per_hour.setter
    def max_actions_per_hour(self, value: int) -> None:
        self._ctx.max_actions_per_hour = value

    @property
    def enforce_hourly_cap(self) -> bool:
        return self._ctx.enforce_hourly_cap

    @enforce_hourly_cap.setter
    def enforce_hourly_cap(self, value: bool) -> None:
        self._ctx.enforce_hourly_cap = bool(value)

    @property
    def action_delay_range(self) -> tuple[float, float]:
        return self._ctx.action_delay_range

    @action_delay_range.setter
    def action_delay_range(self, value: tuple[float, float]) -> None:
        self._ctx.action_delay_range = value

    @property
    def max_limiter_wait(self) -> float | None:
        return self._ctx.max_limiter_wait

    @max_limiter_wait.setter
    def max_limiter_wait(self, value: float | None) -> None:
        self._ctx.max_limiter_wait = value

    @property
    def last_economy_rates(self) -> dict[int, dict[str, int]]:
        return self._selector.last_economy_rates

    @property
    def last_building_upgrades(self) -> dict[int, dict[str, object]] | None:
        return self._building_upgrade_ops.last_building_upgrades or self._selector.last_building_upgrades

    @property
    def last_building_upgrade_info(self) -> dict[str, object] | None:
        return self._building_upgrade_ops.last_building_upgrade_info

    @property
    def last_galaxy_slots(self) -> list[GalaxySlot]:
        return self._missions.last_galaxy_slots

    @last_galaxy_slots.setter
    def last_galaxy_slots(self, value: list[GalaxySlot]) -> None:
        self._missions.last_galaxy_slots = list(value)

    @property
    def last_transmitter_info(self) -> dict[str, object] | None:
        return self._transmitter_ops.last_transmitter_info

    @property
    def last_synth_info(self) -> dict[str, object] | None:
        return self._synth_ops.last_synth_info

    @property
    def last_observed_active_planet_id(self) -> int | None:
        return self._ctx.observed_active_planet_id

    @property
    def last_observed_active_planet_confirmed(self) -> bool | None:
        return self._ctx.observed_active_planet_confirmed

    def remaining_hourly_budget(self) -> int:
        return self._ctx.remaining_hourly_budget()

    def _skip(self, action: PlannedAction, message: str, *, dry: bool) -> ExecutionResult:
        return ExecutionResult(executed=False, dry_run=dry, action=action, message=message)

    def _check_pre_dispatch_guards(
        self, action: PlannedAction, state: GameState, *, has_client: bool = False
    ) -> ExecutionResult | None:
        if not action.executable_now:
            return self._skip(action, "Skipped: action is not currently executable.", dry=self.dry_run)
        if action.kind not in SUPPORTED_EXECUTOR_KINDS:
            return self._skip(action, f"Skipped: unsupported live action kind {action.kind}.", dry=self.dry_run)
        if action.kind in TARGET_ID_REQUIRED_KINDS and action.target_id is None:
            return self._skip(action, f"Skipped: {action.kind} action missing target_id.", dry=self.dry_run)
        if self.dry_run and not is_dry_inspect_dispatch(self.dry_run, action, state, has_client=has_client):
            suffix = format_dry_run_suffix(action)
            msg = (
                f"[DRY-RUN] Would execute {action.kind}: "
                f"{safe_str(action.target_name)}{suffix} on [{safe_str(action.planet_coords)}]."
            )
            return self._skip(action, msg, dry=True)
        perm_guards: dict[str, tuple[bool, str]] = {
            "ESCAPE_FLIGHT": (self.allow_fleetsave, "allow_fleetsave=true"),
            "RECALL_FLEET": (self.allow_fleetsave, "allow_fleetsave=true"),
            "COLONIZE": (self.allow_colonize, "allow_colonize=true"),
            "TRANSPORT": (self.allow_transport, "allow_transport=true"),
            "STATION": (self.allow_transport, "allow_transport=true"),
            "ABANDON_COLONY": (self.allow_colonize, "allow_colonize=true"),
            "ATTACK": (self.allow_raids, "allow_raids=true"),
            "ACTIVATE_TRANSMITTER": (self.allow_transmitter, "allow_transmitter=true"),
            "ACTIVATE_BUILDING_UPGRADE": (self.allow_free_building_upgrades, "allow_free_building_upgrades=true"),
            "SYNTH_PLACE_NODES": (self.allow_synth_nodes, "allow_synth_nodes=true"),
        }
        if not self.dry_run and action.kind in perm_guards:
            allowed, flag_txt = perm_guards[action.kind]
            if not allowed:
                return self._skip(action, f"Guarded: live {action.kind} requires {flag_txt} in config.", dry=False)
        if (
            self.enforce_hourly_cap
            and action.kind != "SCAN_GALAXY"
            and not is_dry_inspect_dispatch(self.dry_run, action, state, has_client=has_client)
            and self.remaining_hourly_budget() <= 0
        ):
            return self._skip(action, "Paused: hourly action rate cap reached.", dry=False)
        return None

    def execute_action(
        self,
        client: BrowserClientLike | None,
        state: GameState,
        action: PlannedActionLike,
        *,
        active_planet_confirmed: bool = True,
    ) -> ExecutionResult:
        """Execute one approved action with rate, permission, and active-planet guards."""
        self._ctx.reset_observed_planet()
        act = coerce_planned_action(action)
        guarded = self._check_pre_dispatch_guards(act, state, has_client=client is not None)
        if guarded is not None:
            return guarded
        if client is None:
            raise RuntimeError("Live action execution requires an active GameBrowserClient.")

        kind = act.kind
        if kind == "CLAIM_TUTORIAL":
            res = self._build_ops.execute_claim_tutorial(client, act, state=state)
        elif kind == "ACTIVATE_TRANSMITTER":
            res = self._transmitter_ops.execute_activate_transmitter(client, state, act, dry_run=self.dry_run)
        elif kind == "ACTIVATE_BUILDING_UPGRADE":
            res = self._building_upgrade_ops.execute_activate_building_upgrade(client, state, act)
        elif kind == "SYNTH_PLACE_NODES":
            res = self._synth_ops.execute_place_nodes(client, state, act, dry_run=self.dry_run)
        elif kind == "SPACE_PASS_CLAIM":
            res = self._space_pass_ops.execute_space_pass_claim(client, state, act, dry_run=self.dry_run)
        elif kind == "SPECIALIZATION_SPEND":
            res = execute_specialization_spend(self._ctx, client, state, act, dry_run=self.dry_run)
        elif kind == "MERCHANT_TRADE":
            res = execute_merchant_trade_impl(self._ctx, self._selector, client, state, act, dry_run=self.dry_run)
        elif kind in ("TELEPORTER_INSPECT", "TELEPORTER_JUMP"):
            res = execute_teleporter_action_impl(
                self._ctx, self._fleet_dispatcher, client, state, act, dry_run=self.dry_run
            )
        elif kind == "BUILD":
            res = self._build_ops.execute_build(client, state, act)
        elif kind == "DEMOLISH_BUILDING":
            res = self._build_ops.execute_demolish_building(client, state, act)
        elif kind == "ABANDON_COLONY":
            res = self._colony_ops.execute_abandon_colony(client, state, act)
        elif kind == "RESEARCH":
            res = self._build_ops.execute_research(client, state, act)
        elif kind == "CANCEL_RESEARCH":
            res = self._build_ops.execute_cancel_research(client, state, act, dry_run=self.dry_run)
        elif kind == "ALIEN_WAVE_SETUP":
            res = execute_alien_wave_setup_impl(self._ctx, client, state, act, dry_run=self.dry_run)
        elif kind in ("ALIEN_ATTACK", "ALIEN_PROBE"):
            is_p = kind == "ALIEN_PROBE"
            res = execute_alien_attack_impl(self._ctx, client, state, act, dry_run=is_p or self.dry_run, probe=is_p)
        elif kind == "BUILD_SHIP":
            res = self._build_ops.execute_build_ship(client, state, act)
        elif kind == "THROTTLE_BUILDING":
            res = self._build_ops.execute_throttle_building(client, state, act)
        elif kind == "SCAN_GALAXY":
            res = self._missions.execute_scan_galaxy(client, state, act)
        elif kind == "SPY":
            res = self._missions.execute_spy(client, state, act, active_planet_confirmed=active_planet_confirmed)
        elif kind == "RECYCLE":
            res = self._missions.execute_recycle(client, state, act, active_planet_confirmed=active_planet_confirmed)
        elif kind in ("COLONIZE", "COLONIZE_INSPECT"):
            res = self._missions.execute_colonize(client, state, act, active_planet_confirmed=active_planet_confirmed)
        elif kind == "TRANSPORT":
            res = self._missions.execute_transport(client, state, act, active_planet_confirmed=active_planet_confirmed)
        elif kind == "STATION":
            res = self._missions.execute_station(client, state, act, active_planet_confirmed=active_planet_confirmed)
        elif kind == "ATTACK":
            res = self._missions.execute_attack(client, state, act, active_planet_confirmed=active_planet_confirmed)
        elif kind == "RECALL_FLEET":
            res = execute_recall_fleet(self._ctx, client, state, act, dry_run=self.dry_run)
        else:
            res = self._missions.execute_escape_flight(
                client, state, act, active_planet_confirmed=active_planet_confirmed
            )
        flush_active_page_load()
        return self._ctx.attach_observed_planet(res)

    def _dispatch_fleet_mission(
        self,
        client: BrowserClientLike,
        state: GameState,
        action: PlannedActionLike,
        *,
        ships_to_send: Mapping[str, int],
        mission_kind: str,
        active_planet_confirmed: bool = True,
        cargo_resources: Resources | None = None,
    ) -> ExecutionResult:
        return self._fleet_dispatcher.dispatch_fleet_mission(
            client,
            state,
            action,
            ships_to_send=ships_to_send,
            mission_kind=mission_kind,
            active_planet_confirmed=active_planet_confirmed,
            cargo_resources=cargo_resources,
        )

    def sync_planet_names_in_game(
        self, client: BrowserClientLike, state: GameState, target_names: Mapping[int, str]
    ) -> dict[str, object]:
        """Update owned planet names in SpaceInvasion Classic via `internalSettings` (never touches delete buttons)."""
        return self._settings_sync.sync_planet_names_in_game(client, state, target_names)
