"""Thin `GameBrowserClient` facade composing explicit browser session collaborators."""

from __future__ import annotations

from collections.abc import Callable
import logging

from backend.core.coercion import fmt_compact_int, safe_key
from backend.core.page_purpose import RANK_PAGE_KIND, note_requested_page, page_purpose
from backend.parsing.models import GameState
from backend.session.auth import SpaceInvasionAuthError
from backend.session.browser import (
    DEFAULT_DEBUG_HOST,
    DEFAULT_DEBUG_PORT,
    attach_chrome_driver,
    close_or_detach_driver,
    is_debug_port_open,
)
from backend.session.client._alien_nav import open_alien_page_impl
from backend.session.client._compat import ClientCompatMixin
from backend.session.client._frames_inspect import MenuRefreshSnapshot, PageFramesSnapshot, refresh_menu_frame_impl
from backend.session.client._frames_linked import open_internal_fleet_impl
from backend.session.client._inventory_activate import InventoryActivateResult, activate_bonus_inventory_item_impl
from backend.session.client._inventory_inspect import (
    INVENTORY_WAIT_TIMEOUT_SECONDS,
    open_economy_bonus_inventory_tab_impl,
)
from backend.session.client._missions_cleanup import MissionPageCleanupResult, cleanup_and_verify_mission_page_impl
from backend.session.client._protocols import (
    ARROW_NAV_MAX_DISTANCE,
    SELENIUM_NAV_ERRORS,
    WebDriverLike,
    close_driver_via_cdp,
    safe_bounded_float,
    safe_positive_timeout,
)
from backend.session.client._shop_claim import ShopFreeClaimResult, claim_free_shop_offer_impl
from backend.session.client._state import ClientSessionState
from backend.session.client._synth_upgrade import SynthUpgradeResult, upgrade_synth_tiers_impl
from backend.session.client._toplist_nav import open_toplist_page_impl
from backend.session.client._universe_missions import (
    MISSIONS_WAIT_TIMEOUT_SECONDS,
    MissionCardClickResult,
    click_universe_mission_card_impl,
    open_universe_missions_tab_impl,
)
from backend.session.client.frames import FrameNavigator
from backend.session.client.galaxy import GalaxyNavigator
from backend.session.client.guards import PageGuardChecker
from backend.session.client.messages import MessageInboxOps
from backend.session.client.reader import StateSnapshotReader
from backend.session.limiter import PageViewLimiter

_LOGGER = logging.getLogger(__name__)


def _resolve_default_page_limiter() -> PageViewLimiter:
    import backend.session.client as client_pkg

    return client_pkg._DEFAULT_PAGE_VIEW_LIMITER


class GameBrowserClient(ClientCompatMixin):
    """Read-only / player-like browser client operating inside the 3-iframe game shell."""

    def __init__(
        self,
        driver: WebDriverLike,
        *,
        detach_on_close: bool = True,
        min_nav_delay: tuple[float, float] | None = None,
        timeout: float = 20.0,
        page_limiter: PageViewLimiter | None = None,
        limiter: PageViewLimiter | None = None,
        max_limiter_wait: float | None = None,
    ) -> None:
        resolved_limiter = page_limiter or limiter or _resolve_default_page_limiter()
        resolved_delay = min_nav_delay if min_nav_delay is not None else resolved_limiter.min_delay_range
        resolved_timeout = safe_positive_timeout(timeout, 20.0, min_val=0.05, max_val=300.0)
        resolved_max_wait = (
            None
            if max_limiter_wait is None
            else safe_bounded_float(max_limiter_wait, 60.0, min_val=0.0, max_val=3600.0)
        )
        self.page_limiter: PageViewLimiter = resolved_limiter
        self._state = ClientSessionState(
            driver=driver,
            detach_on_close=detach_on_close,
            page_limiter=resolved_limiter,
            min_nav_delay_override=min_nav_delay,
            min_nav_delay=resolved_delay,
            timeout=resolved_timeout,
            max_limiter_wait=resolved_max_wait,
            hooks=self,
        )
        self._guards = PageGuardChecker(self._state)
        self._frames = FrameNavigator(self._state, self._guards)
        self._galaxy = GalaxyNavigator(self._state, self._frames, self._guards)
        self._messages = MessageInboxOps(self._state, self._frames, self._guards)
        self._reader = StateSnapshotReader(self._state, self._frames, self._guards)

    @property
    def driver(self) -> WebDriverLike:
        return self._state.driver

    @driver.setter
    def driver(self, value: WebDriverLike) -> None:
        self._state.driver = value

    @property
    def detach_on_close(self) -> bool:
        return self._state.detach_on_close

    @detach_on_close.setter
    def detach_on_close(self, value: bool) -> None:
        self._state.detach_on_close = value

    @property
    def min_nav_delay(self) -> tuple[float, float]:
        return self._state.min_nav_delay

    @min_nav_delay.setter
    def min_nav_delay(self, value: tuple[float, float]) -> None:
        self._state.min_nav_delay = value

    @property
    def timeout(self) -> float:
        return self._state.timeout

    @timeout.setter
    def timeout(self, value: float) -> None:
        self._state.timeout = value

    @property
    def max_limiter_wait(self) -> float | None:
        return self._state.max_limiter_wait

    @max_limiter_wait.setter
    def max_limiter_wait(self, value: float | None) -> None:
        self._state.max_limiter_wait = value

    @property
    def last_galaxy_coords(self) -> tuple[int, int] | None:
        return self._state.last_galaxy_coords

    @last_galaxy_coords.setter
    def last_galaxy_coords(self, value: tuple[int, int] | None) -> None:
        self._state.last_galaxy_coords = value

    @property
    def last_galaxy_max_galaxies(self) -> int | None:
        return self._state.last_galaxy_max_galaxies

    @last_galaxy_max_galaxies.setter
    def last_galaxy_max_galaxies(self, value: int | None) -> None:
        self._state.last_galaxy_max_galaxies = value

    @property
    def last_galaxy_max_system(self) -> int | None:
        return self._state.last_galaxy_max_system

    @last_galaxy_max_system.setter
    def last_galaxy_max_system(self, value: int | None) -> None:
        self._state.last_galaxy_max_system = value

    @classmethod
    def attach(
        cls,
        port: int = DEFAULT_DEBUG_PORT,
        host: str = DEFAULT_DEBUG_HOST,
        timeout: float = 20.0,
        *,
        page_limiter: PageViewLimiter | None = None,
        max_limiter_wait: float | None = None,
    ) -> GameBrowserClient:
        """Attach to an already-open Chrome session inside the game."""
        if not is_debug_port_open(port, host):
            port_s = fmt_compact_int(port) if (isinstance(port, int) and not isinstance(port, bool)) else safe_key(port)
            raise SpaceInvasionAuthError(
                f"No Chrome debug session is listening on {host}:{port_s}. "
                f"Start Chrome with `python3 login.py --debug-port {port_s} --detach`."
            )
        driver = attach_chrome_driver(port=port, timeout=timeout, host=host)
        return cls(
            driver, detach_on_close=True, timeout=timeout, page_limiter=page_limiter, max_limiter_wait=max_limiter_wait
        )

    def __enter__(self) -> GameBrowserClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self._state.reset_frame_on_close:
            try:
                self._state.driver.switch_to.default_content()
            except SELENIUM_NAV_ERRORS as exc:
                _LOGGER.debug("switch_to.default_content failed during close: %s", exc)
        close_or_detach_driver(self._state.driver, keep_running=self._state.detach_on_close)

    def close_browser_via_cdp(self) -> bool:
        """Ask Chromium to flush its profile and shut down cleanly via DevTools `Browser.close`."""
        return close_driver_via_cdp(self._state.driver, self._state.driver_lock, _LOGGER)

    def ensure_in_game(self, *, priority: str = "normal", force: bool = False) -> None:
        note_requested_page("internalHome", overwrite=False)
        self._guards.ensure_in_game(priority=priority, force=force, refresh_planets_fn=self.read_planets_overview)

    def navigate_menu(self, action: str, *, priority: str = "normal") -> str:
        return self._frames.navigate_menu(action, priority=priority, open_galaxy_fn=self.open_galaxy)

    def open_internal_fleet(self, planet_id: int | None = None, *, priority: str = "normal") -> str:
        return open_internal_fleet_impl(self._state, self._frames, planet_id, priority=priority)

    def open_toplist_page(
        self,
        place: int = 0,
        *,
        point_type: str = "1",
        player_type: str = "1",
        priority: str = "normal",
        force_get: bool = False,
    ) -> str:
        """Open `internalToplist` via menu click (`place=0, pointType=1`) or ordinary GET URL navigation."""
        kw = {"place": place, "point_type": point_type, "player_type": player_type, "priority": priority}
        return open_toplist_page_impl(self._state, self._frames, **kw, force_get=force_get)  # type: ignore[arg-type]

    def open_universe_missions_tab(self, *, timeout_seconds: float = MISSIONS_WAIT_TIMEOUT_SECONDS) -> str:
        """Click `Missions` tab on `internalUniverse` once and wait for `#uni-quests`."""
        s, g, sf = self._state, self._guards, self._switch_frame
        return open_universe_missions_tab_impl(s, g, switch_frame_fn=sf, timeout_seconds=timeout_seconds)

    def open_universe_mission_card(self, card_title: str, before_html: str) -> MissionCardClickResult:
        """Click one verified daily card once and return post-click HTML + alert."""
        s, g = self._state, self._guards
        return click_universe_mission_card_impl(
            s, g, switch_frame_fn=self._switch_frame, card_title=card_title, before_html=before_html
        )

    def cleanup_universe_mission_page(
        self, *, preferred_planet_id: int | None = None, menu_action: str = "internalUniverse"
    ) -> MissionPageCleanupResult:
        """Close dialog or reload frame by menu click, then verify planet switching works."""
        return cleanup_and_verify_mission_page_impl(
            self._state,
            self._frames,
            navigate_menu_fn=self.navigate_menu,
            preferred_planet_id=preferred_planet_id,
            menu_action=menu_action,
        )

    def cleanup_shop_offer_page(self, *, preferred_planet_id: int | None = None) -> MissionPageCleanupResult:
        """Close dialog or reload `internalShop` by menu click, then verify planet switching."""
        return self.cleanup_universe_mission_page(preferred_planet_id=preferred_planet_id, menu_action="internalShop")

    def open_economy_bonus_inventory_tab(self, *, timeout_seconds: float = INVENTORY_WAIT_TIMEOUT_SECONDS) -> str:
        """Click `Bonus Inventory` tab on `internalEconomy` once and wait for `#setting-multi`."""
        s, g, sf = self._state, self._guards, self._switch_frame
        return open_economy_bonus_inventory_tab_impl(s, g, switch_frame_fn=sf, timeout_seconds=timeout_seconds)

    def cleanup_economy_inventory_page(self, *, preferred_planet_id: int | None = None) -> MissionPageCleanupResult:
        """Reload `internalEconomy` by menu click and verify `#planet-chooser` planet switching."""
        return self.cleanup_universe_mission_page(
            preferred_planet_id=preferred_planet_id, menu_action="internalEconomy"
        )

    def activate_bonus_inventory_item(self, *, item: str, dry_run: bool = True) -> InventoryActivateResult:
        """Inspect or safely activate one named item on `internalEconomy` Bonus Inventory."""
        s, g, f = self._state, self._guards, self._frames
        return activate_bonus_inventory_item_impl(
            s, g, f, navigate_menu_fn=self.navigate_menu, item=item, dry_run=dry_run
        )

    def claim_free_shop_offer(self, *, item: str, dry_run: bool = True) -> ShopFreeClaimResult:
        """Inspect or claim one strictly free offer on `internalShop` Offers tab."""
        s, g, f = self._state, self._guards, self._frames
        return claim_free_shop_offer_impl(s, g, f, navigate_menu_fn=self.navigate_menu, item=item, dry_run=dry_run)

    def upgrade_synth_tiers(
        self, *, max_tiers: int = 30, dry_run: bool = True, open_page: bool = True
    ) -> SynthUpgradeResult:
        """Open `internalSynth` Upgrades tab, inspect guards, and optionally purchase affordable tiers."""
        s, g, f, nav = self._state, self._guards, self._frames, self.navigate_menu
        return upgrade_synth_tiers_impl(s, g, f, nav, max_tiers=max_tiers, dry_run=dry_run, open_page=open_page)

    def open_galaxy_with_coords(
        self,
        *,
        galaxy: int | None = None,
        system: int | None = None,
        priority: str = "interactive",
    ) -> tuple[str, int, int]:
        with page_purpose("galaxy", rank=RANK_PAGE_KIND):
            return self._galaxy.open_galaxy_with_coords(galaxy=galaxy, system=system, priority=priority)

    def open_galaxy(
        self, *, galaxy: int | None = None, system: int | None = None, priority: str = "interactive"
    ) -> str:
        with page_purpose("galaxy", rank=RANK_PAGE_KIND):
            return self._galaxy.open_galaxy(galaxy=galaxy, system=system, priority=priority)

    def step_galaxy_system(
        self,
        *,
        galaxy: int,
        system: int,
        pace: bool = False,
        priority: str = "normal",
        max_arrow_distance: int = ARROW_NAV_MAX_DISTANCE,
        on_intermediate_page: Callable[[str, int, int], None] | None = None,
        _allow_full_load: bool = True,
    ) -> tuple[str, int, int]:
        with page_purpose("galaxy", rank=RANK_PAGE_KIND):
            return self._galaxy.step_galaxy_system_impl(
                galaxy=galaxy,
                system=system,
                pace=pace,
                priority=priority,
                max_arrow_distance=max_arrow_distance,
                on_intermediate_page=on_intermediate_page,
                _allow_full_load=_allow_full_load,
            )

    def dispatch_galaxy_spy(
        self,
        *,
        galaxy: int,
        system: int,
        position: int,
        quantity: int = 1,
        is_asteroid: bool = False,
        priority: str = "interactive",
    ) -> dict[str, object]:
        with page_purpose("galaxy", rank=RANK_PAGE_KIND):
            return self._galaxy.dispatch_galaxy_spy(
                galaxy=galaxy,
                system=system,
                position=position,
                quantity=quantity,
                is_asteroid=is_asteroid,
                priority=priority,
            )

    def open_messages(self, msg_type: str = "spio", *, priority: str = "interactive") -> str:
        note_requested_page(f"internalMessages:{msg_type}")
        with page_purpose("messages", rank=RANK_PAGE_KIND):
            return self._messages.open_messages(msg_type, priority=priority)

    def open_building_detail(self, building_id: int, *, priority: str = "interactive") -> str:
        return self._frames.open_building_detail(building_id, priority=priority)

    def open_alien_page(self, action: str = "internalAlien", *, priority: str = "interactive") -> str:
        with page_purpose("alien", rank=RANK_PAGE_KIND):
            return open_alien_page_impl(self._state, self._frames, action, priority=priority)

    def read_planets_overview(self, *, refresh: bool = False, priority: str = "normal") -> GameState:
        with page_purpose("state", rank=RANK_PAGE_KIND):
            return self._reader.read_planets_overview_impl(refresh=refresh, priority=priority)

    def read_menu_status(self) -> tuple[dict[str, int], int | None, int | None]:
        return self._reader.read_menu_status_impl()

    def read_full_snapshot(
        self,
        *,
        include_buildings: bool = True,
        include_research: bool = True,
        include_shipyard: bool = True,
        include_economy: bool = False,
        include_home: bool = True,
        return_home: bool = True,
        priority: str = "normal",
        research_planet_id: int | None = None,
    ) -> GameState:
        with page_purpose("state", rank=RANK_PAGE_KIND):
            return self._reader.read_full_snapshot(
                include_buildings=include_buildings,
                include_research=include_research,
                include_shipyard=include_shipyard,
                include_economy=include_economy,
                include_home=include_home,
                return_home=return_home,
                priority=priority,
                ensure_in_game_fn=self.ensure_in_game,
                research_planet_id=research_planet_id,
            )

    def page_source_safe(self) -> str:
        note_requested_page("current_frame", overwrite=False)
        return self._frames.page_source_safe()

    def read_page_frames(self, *, frame: str | None = None, include_html: bool = False) -> PageFramesSnapshot:
        """Return frame summaries (and optional HTML) while leaving frame focus unchanged."""
        return self._frames.read_page_frames(frame=frame, include_html=include_html)

    def refresh_menu_frame(self, *, priority: str = "interactive") -> MenuRefreshSnapshot:
        """Reload only the `Navi` menu frame once under page purpose `menu`."""
        with page_purpose("menu", rank=RANK_PAGE_KIND):
            return refresh_menu_frame_impl(self._state, self._guards, priority=priority)
