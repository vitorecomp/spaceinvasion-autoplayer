"""Explicit shared session state injected into all `backend.session.client` collaborators."""

from __future__ import annotations

from collections.abc import Callable, Iterator
import contextlib
from dataclasses import dataclass, field
import threading
import time

from backend.core.hostile_fast import is_p0_escape_fast_active
from backend.session.client._protocols import ClientFacadeHooks, WebDriverLike, attach_driver_ipc_timing
from backend.session.limiter import PageViewLimiter, RateLimitError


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
    last_home_advent_status: object | None = None
    last_header_gifts: dict[str, int] | None = None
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
    shell_verify_ttl_s: float = 0.0
    last_shell_verified_mono: float = -1e9
    last_shell_limiter_gen: int = -1
    last_ensure_in_game_cached: bool = False
    last_hauptframe_action: str = ""
    last_hauptframe_mono: float = -1e9
    hooks: ClientFacadeHooks | None = None

    def __post_init__(self) -> None:
        attach_driver_ipc_timing(self.driver)

    def current_limiter_recovery_gen(self) -> int:
        """Return `PageViewLimiter.recovery_generation()` when backed by a live limiter, else `-1`."""
        lim = self.page_limiter
        if isinstance(lim, PageViewLimiter) and not type(lim).__module__.startswith("unittest.mock"):
            return int(lim.recovery_generation())
        return -1

    def mark_shell_healthy(self, now_mono: float, *, recovery_gen: int | None = None, cached: bool = False) -> None:
        """Record a successful live game-shell / frame verification timestamp."""
        self.last_shell_verified_mono = float(now_mono)
        self.last_shell_limiter_gen = self.current_limiter_recovery_gen() if recovery_gen is None else int(recovery_gen)
        self.last_ensure_in_game_cached = bool(cached)

    def invalidate_shell_health(self) -> None:
        """Clear shell and active-frame caches so the next navigation re-probes live Chrome frames."""
        self.last_shell_verified_mono = -1e9
        self.last_shell_limiter_gen = -1
        self.last_ensure_in_game_cached = False
        self.last_hauptframe_action = ""
        self.last_hauptframe_mono = -1e9

    def is_shell_recently_verified(self, now_mono: float, *, recovery_gen: int | None = None) -> bool:
        """Return True when the reused driver's game shell was verified cleanly within `shell_verify_ttl_s`."""
        if self.shell_verify_ttl_s <= 0.0 or self.last_shell_verified_mono <= -1e8:
            return False
        age = float(now_mono) - self.last_shell_verified_mono
        if age < 0.0 or age > self.shell_verify_ttl_s:
            return False
        eff_gen = self.current_limiter_recovery_gen() if recovery_gen is None else int(recovery_gen)
        return eff_gen == self.last_shell_limiter_gen

    def mark_hauptframe_action(self, action: str, now_mono: float) -> None:
        """Record the last known action loaded into `F_Hauptframe`."""
        cleaned = str(action or "").strip()
        if cleaned:
            self.last_hauptframe_action = cleaned
            self.last_hauptframe_mono = float(now_mono)

    def clear_hauptframe_action(self) -> None:
        """Forget the cached `F_Hauptframe` action marker before navigation."""
        self.last_hauptframe_action = ""
        self.last_hauptframe_mono = -1e9

    def is_recent_other_hauptframe_action(self, menu_action: str, now_mono: float) -> bool:
        """Return True when pooled `F_Hauptframe` was recently left on a different known action."""
        if self.shell_verify_ttl_s <= 0.0 or not self.last_hauptframe_action or self.last_hauptframe_mono <= -1e8:
            return False
        age = float(now_mono) - self.last_hauptframe_mono
        if age < 0.0 or age > self.shell_verify_ttl_s:
            return False
        return self.last_hauptframe_action.lower() != str(menu_action or "").strip().lower()

    def note_frame_navigation_outcome(self, *, ok: bool, action: str, now_mono: float) -> None:
        """Update cached frame action markers cleanly without extending top-shell verification TTL."""
        if ok:
            self.mark_hauptframe_action(action, now_mono)
        else:
            self.invalidate_shell_health()

    @contextlib.contextmanager
    def track_frame_nav(self, action: str, clock_fn: object = None) -> Iterator[None]:
        """Track a `F_Hauptframe` navigation operation, updating shell/frame caches on completion."""
        self.clear_hauptframe_action()
        ok = False
        try:
            yield
            ok = True
        finally:
            import backend.session.client as client_pkg

            now_m = float(client_pkg.time.monotonic()) if clock_fn is None else float(clock_fn())  # type: ignore[operator]
            self.note_frame_navigation_outcome(ok=ok, action=action, now_mono=now_m)

    def reset_snapshot_fetch_flags(self) -> None:
        """Reset per-snapshot fetch tracking before collecting a live empire snapshot."""
        self.last_snapshot_short_circuited_for_hostile = False
        self.last_snapshot_fetched_buildings = False
        self.last_snapshot_fetched_research = False
        self.last_snapshot_fetched_shipyard = False
        self.last_economy_stacking_reading = None
        self.last_home_advent_status = None
        self.last_header_gifts = None

    def pace(self, *, priority: str = "normal", cost: int = 1, max_wait: float | None = None) -> float:
        p0_fast = is_p0_escape_fast_active()
        eff_max = self.max_limiter_wait
        if max_wait is not None:
            bounded = max(0.0, float(max_wait))
            eff_max = bounded if eff_max is None else min(float(eff_max), bounded)
        return self.page_limiter.acquire(
            cost=cost,
            priority="P0" if p0_fast else priority,
            delay_range=(0.0, 0.0) if p0_fast else self.min_nav_delay_override,
            max_wait=eff_max,
        )

    def pace_within_deadline(
        self,
        *,
        priority: str = "normal",
        deadline_mono: float | None = None,
        now_fn: Callable[[], float] | None = None,
    ) -> bool:
        """Pace one request only while `deadline_mono` has positive budget; return False if expired."""
        if deadline_mono is None:
            self.pace(priority=priority)
            return True
        clk = time.monotonic if now_fn is None else now_fn
        rem = float(deadline_mono) - clk()
        if rem <= 0.0:
            return False
        try:
            waited = float(self.pace(priority=priority, max_wait=rem))
        except RateLimitError as exc:
            if exc.server_throttle or self.page_limiter.rate_limit_remaining() > 0.0:
                raise
            return False
        return True if waited <= 0.0 else (clk() < float(deadline_mono))
