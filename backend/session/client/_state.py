"""Explicit shared session state injected into all `backend.session.client` collaborators."""

from __future__ import annotations

from dataclasses import dataclass, field
import threading

from backend.core.hostile_fast import is_p0_escape_fast_active
from backend.session.client._protocols import ClientFacadeHooks, WebDriverLike
from backend.session.limiter import PageViewLimiter


@dataclass
class ClientSessionState:
    """Mutable state shared by `FrameNavigator`, `GalaxyNavigator`, `MessageInboxOps`, and `StateSnapshotReader`."""

    driver: WebDriverLike
    detach_on_close: bool
    page_limiter: PageViewLimiter
    min_nav_delay_override: tuple[float, float] | None
    min_nav_delay: tuple[float, float]
    timeout: float
    max_limiter_wait: float | None
    last_galaxy_coords: tuple[int, int] | None = None
    last_galaxy_max_galaxies: int | None = None
    last_galaxy_max_system: int | None = None
    last_galaxy_nav_method: str = ""
    last_galaxy_step_clicks: int = 0
    last_snapshot_observed_active_planet: bool = True
    last_snapshot_observed_home: bool = True
    last_snapshot_short_circuited_for_hostile: bool = False
    last_snapshot_fetched_buildings: bool = False
    last_snapshot_fetched_research: bool = False
    last_snapshot_fetched_shipyard: bool = False
    last_home_daily_bonus_present: bool | None = None
    last_home_daily_bonus_info: dict[str, object] | None = None
    last_observed_urplasma_balance: int | None = None
    last_observed_urplasma_source: str | None = None
    last_tutorial_escape_capture: dict[str, object] | None = None
    last_building_upgrades: dict[int, dict[str, object]] | None = None
    last_economy_stacking_reading: dict[str, object] | None = None
    last_message_ui_warnings: tuple[str, ...] = ()
    last_expand_fetch_count: int = 0
    last_expand_attempted_server_msg_ids: tuple[str, ...] = ()
    last_expand_failed_server_msg_ids: tuple[str, ...] = ()
    last_delete_single_clicks: int = 0
    last_deleted_server_msg_ids: tuple[str, ...] = ()
    main_window_handle: str = ""
    driver_lock: threading.RLock = field(default_factory=threading.RLock)
    dom_healthy_epoch: int = 0
    reset_frame_on_close: bool = True
    hooks: ClientFacadeHooks | None = None

    def reset_snapshot_fetch_flags(self) -> None:
        """Reset per-snapshot fetch tracking before collecting a live empire snapshot."""
        self.last_snapshot_short_circuited_for_hostile = False
        self.last_snapshot_fetched_buildings = False
        self.last_snapshot_fetched_research = False
        self.last_snapshot_fetched_shipyard = False
        self.last_economy_stacking_reading = None

    def pace(self, *, priority: str = "normal", cost: int = 1) -> float:
        p0_fast = is_p0_escape_fast_active()
        return self.page_limiter.acquire(
            cost=cost,
            priority="P0" if p0_fast else priority,
            delay_range=(0.0, 0.0) if p0_fast else self.min_nav_delay_override,
            max_wait=self.max_limiter_wait,
        )
