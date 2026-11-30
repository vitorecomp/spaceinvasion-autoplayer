"""Snapshot reading, state caching, economy rate merging, and raid-target enrichment collaborator."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import time

from backend.core.hostile_fast import has_active_hostile_attack
from backend.core.model import GameState
from backend.core.page_timing import flush_active_page_load
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._gate_hygiene import PostGateSyncPermit
from backend.runtime.bridge._helpers import GalaxyScanInProgressError
from backend.runtime.bridge._helpers_sig import call_with_optional_priority, supports_kwarg
from backend.runtime.bridge._hostile_lifecycle import resolve_bridge_now_wall
from backend.runtime.bridge._hostile_watch import (
    maybe_record_client_tutorial_capture,
    read_client_snapshot_meta,
    record_hostile_watch_and_alerts,
    update_home_freshness_after_record,
)
from backend.runtime.bridge._lock_hold_meter import browser_lock_context
from backend.runtime.bridge._lock_timing import (
    note_state_read_end,
    note_state_read_plan,
    note_state_read_start,
    timed_state_phase,
)
from backend.runtime.bridge._p0_deferred_persist import flush_p0_deferred_if_eager, flush_p0_deferred_persist
from backend.runtime.bridge._restart_priority import raise_if_get_state_uncached_hold, raise_if_restart_priority_hold
from backend.runtime.bridge._runtime_stats_flush import record_first_browser_call_for_ctx, track_get_state_timing
from backend.runtime.bridge._snapshot_rebuilder import mark_snapshot_dirty_for
from backend.runtime.bridge._stacking_check import maybe_record_client_stacking_reading
from backend.runtime.bridge._state_fast_cache import build_fast_serialized_state, get_state_lock_scopes
from backend.runtime.bridge._state_freshness import should_fetch_expired_research, should_fetch_home_page
from backend.runtime.bridge._state_helpers import (
    build_universe_research_max,
    commit_recorded_state_metadata,
    merge_economy_rates_for_ctx,
    notify_snapshot_client_hooks,
    refresh_raid_targets_for_ctx,
    resolve_get_state_cache_hit,
    resolve_state_read_plan,
    run_post_snapshot_syncs,
    sync_observed_active_planet_for_ctx,
)
from backend.runtime.bridge._state_offers import (
    carry_forward_prev_queues_and_metadata,
    enrich_raid_target_rows,
    merge_cached_offers_into_state,
    refresh_cached_economy_for_ctx,
)
from backend.runtime.bridge._tick_sync_budget import run_live_state_fetch_locked
from backend.runtime.bridge.lifecycle import BridgeLifecycleService
from backend.runtime.bridge.planet_names import PlanetNameService
from backend.runtime.bridge.universe_guard import raise_if_automation_blocked, verify_or_stamp_live_universe
from backend.runtime.bridge.urplasma_status import sync_urplasma_client_balance, sync_urplasma_from_snapshot
from backend.session.auth import SpaceInvasionAuthError
from backend.session.client import GameBrowserClient


class StateCacheService:
    """Owns live browser snapshot reads, state merging, raid target enrichment, and state recording."""

    def __init__(self, ctx: BridgeContext, names: PlanetNameService, lifecycle: BridgeLifecycleService) -> None:
        self._ctx = ctx
        self._names = names
        self._lifecycle = lifecycle
        self._on_note_daily_bonus: Callable[..., object] | None = None
        self._on_note_building_upgrades: (
            Callable[[Mapping[str, object] | Mapping[int, dict[str, object]]], None] | None
        ) = None
        self._on_capture_outbound_transports: Callable[[GameState], None] | None = None
        self._on_record_hourly_production: Callable[[GameState], None] | None = None
        self._on_record_new_colonies: Callable[[GameState | None, GameState], None] | None = None
        self._on_record_adaptive_idle_if_due: Callable[[GameState, float], None] | None = None
        self._on_sync_spio_if_unread: Callable[[GameBrowserClient, GameState, str], int] | None = None
        self._on_attach_raid_stats: Callable[[GameState], GameState] | None = None
        self._on_is_galaxy_scan_blocking: Callable[[], bool] | None = None
        self._on_galaxy_scan_busy_msg: Callable[[], str] | None = None
        self._on_maybe_trigger_ai_drift_replan: Callable[[], str | None] | None = None
        self._on_publish_snapshot: Callable[[], None] | None = None
        self._on_refresh_bot_status: Callable[[], None] | None = None

    def bind_hooks(
        self,
        *,
        on_note_daily_bonus: Callable[..., object] | None = None,
        on_note_building_upgrades: Callable[[Mapping[str, object] | Mapping[int, dict[str, object]]], None]
        | None = None,
        on_capture_outbound_transports: Callable[[GameState], None] | None = None,
        on_record_hourly_production: Callable[[GameState], None] | None = None,
        on_record_new_colonies: Callable[[GameState | None, GameState], None] | None = None,
        on_record_adaptive_idle_if_due: Callable[[GameState, float], None] | None = None,
        on_sync_spio_if_unread: Callable[[GameBrowserClient, GameState, str], int] | None = None,
        on_attach_raid_stats: Callable[[GameState], GameState] | None = None,
        on_is_galaxy_scan_blocking: Callable[[], bool] | None = None,
        on_galaxy_scan_busy_msg: Callable[[], str] | None = None,
        on_maybe_trigger_ai_drift_replan: Callable[[], str | None] | None = None,
        on_publish_snapshot: Callable[[], None] | None = None,
        on_refresh_bot_status: Callable[[], None] | None = None,
    ) -> None:
        """Wire post-record and read-time collaborator hooks explicitly."""
        self._on_note_daily_bonus = on_note_daily_bonus or self._on_note_daily_bonus
        self._on_note_building_upgrades = on_note_building_upgrades or self._on_note_building_upgrades
        self._on_capture_outbound_transports = on_capture_outbound_transports or self._on_capture_outbound_transports
        self._on_record_hourly_production = on_record_hourly_production or self._on_record_hourly_production
        self._on_record_new_colonies = on_record_new_colonies or self._on_record_new_colonies
        self._on_record_adaptive_idle_if_due = on_record_adaptive_idle_if_due or self._on_record_adaptive_idle_if_due
        self._on_sync_spio_if_unread = on_sync_spio_if_unread or self._on_sync_spio_if_unread
        self._on_attach_raid_stats = on_attach_raid_stats or self._on_attach_raid_stats
        self._on_is_galaxy_scan_blocking = on_is_galaxy_scan_blocking or self._on_is_galaxy_scan_blocking
        self._on_galaxy_scan_busy_msg = on_galaxy_scan_busy_msg or self._on_galaxy_scan_busy_msg
        self._on_maybe_trigger_ai_drift_replan = (
            on_maybe_trigger_ai_drift_replan or self._on_maybe_trigger_ai_drift_replan
        )
        self._on_publish_snapshot = on_publish_snapshot or self._on_publish_snapshot
        self._on_refresh_bot_status = on_refresh_bot_status or self._on_refresh_bot_status

    def read_snapshot(
        self,
        client: GameBrowserClient,
        *,
        include_buildings: bool = True,
        include_research: bool = True,
        include_shipyard: bool = True,
        include_home: bool = True,
        return_home: bool = False,
        priority: str = "normal",
        research_planet_id: int | None = None,
    ) -> GameState:
        """Read a live game snapshot via `client.read_full_snapshot` and track daily bonus sight."""
        fn = client.read_full_snapshot
        extra: dict[str, object] = {}
        if not include_home and supports_kwarg(fn, "include_home"):
            extra["include_home"] = False
        if research_planet_id is not None and supports_kwarg(fn, "research_planet_id"):
            extra["research_planet_id"] = research_planet_id
        with timed_state_phase("read_snapshot_s"):
            raw_snap = call_with_optional_priority(
                fn,
                include_buildings=include_buildings,
                include_research=include_research,
                include_shipyard=include_shipyard,
                return_home=return_home,
                priority=priority,
                **extra,
            )
            if not isinstance(raw_snap, GameState):
                raise TypeError(f"Expected GameState from read_full_snapshot, got {type(raw_snap).__name__}")
            verify_or_stamp_live_universe(self._ctx, raw_snap)
            bonus_seen, bu_seen, tut_cap, _obs = read_client_snapshot_meta(client)
            notify_snapshot_client_hooks(
                client,
                bonus_seen=bonus_seen,
                bu_seen=bu_seen,
                on_note_daily_bonus=self._on_note_daily_bonus,
                on_note_building_upgrades=self._on_note_building_upgrades,
            )
            maybe_record_client_tutorial_capture(self._ctx, tut_cap)
            maybe_record_client_stacking_reading(self._ctx, client, state=raw_snap)
            sync_urplasma_client_balance(self._ctx, client)
        with timed_state_phase("post_syncs_s"):
            run_post_snapshot_syncs(self._ctx, client, raw_snap, priority=priority)
        flush_active_page_load()
        return raw_snap

    @staticmethod
    def open_galaxy(
        client: GameBrowserClient,
        *,
        galaxy: int | None = None,
        system: int | None = None,
        priority: str = "interactive",
    ) -> str:
        """Open a galaxy page through `client.open_galaxy` with optional priority forwarding."""
        return str(
            call_with_optional_priority(client.open_galaxy, galaxy=galaxy, system=system, priority=priority) or ""
        )

    def merge_cached_offers(self, state: GameState) -> GameState:
        """Carry forward cached offers from the previous state into `state`."""
        return merge_cached_offers_into_state(
            self._ctx.last_state, state, now_ts=resolve_bridge_now_wall(self._ctx, state)
        )

    def enrich_raid_targets(self, rows: Sequence[Mapping[str, object]]) -> tuple[dict[str, object], ...]:
        """Enrich raid target rows with combat stats and active target blocks."""
        return enrich_raid_target_rows(self._ctx, rows)

    def refresh_raid_targets_locked(
        self,
        *,
        limit: int | None = None,
        debris_limit: int = 200,
        state_override: GameState | None = None,
    ) -> tuple[dict[str, object], ...]:
        """Load, enrich, and rank reachable raid/spy/debris/colony targets."""
        return refresh_raid_targets_for_ctx(
            self._ctx, limit=limit, debris_limit=debris_limit, state_override=state_override
        )

    def merge_economy_rates(self, state: GameState) -> GameState:
        """Merge cached and executor-observed economy rates and raid targets onto `state`."""
        return merge_economy_rates_for_ctx(self._ctx, state)

    def sync_observed_active_planet_state(
        self,
        fallback_state: GameState,
        *,
        obs_pid: int | None,
        obs_confirmed: bool | None,
    ) -> None:
        """Sync `active_planet_id` and confirmation flags after an action observes the browser planet."""
        sync_observed_active_planet_for_ctx(self._ctx, fallback_state, obs_pid=obs_pid, obs_confirmed=obs_confirmed)

    def refresh_cached_economy(self, state: GameState) -> GameState:
        """Refresh economy rates onto a cached state while preserving `last_recorded_state_obj` identity."""
        return refresh_cached_economy_for_ctx(self._ctx, state, self.merge_economy_rates)

    def is_home_fresh(self, now_mono: float) -> bool:
        """Return True when cached `internalHome` is still within its freshness window."""
        ctx = self._ctx
        if ctx.last_state is None:
            return False
        if not should_fetch_home_page(ctx, now_mono=now_mono):
            return True
        return ctx.last_state is not ctx.last_recorded_state_obj and ctx.last_state.tutorial is not None

    def record_state(
        self,
        state: GameState,
        *,
        fetched_buildings: bool = False,
        fetched_research: bool = False,
        fetched_shipyard: bool = False,
        fetched_home: bool = False,
        observed_active_planet: bool = False,
        update_snapshot_ts: bool = True,
    ) -> GameState:
        """Merge, stamp, persist, and publish a newly read `GameState`."""
        ctx = self._ctx
        flush_p0_deferred_if_eager(ctx)
        verify_or_stamp_live_universe(ctx, state)
        prev = ctx.last_state
        if prev is None:
            ctx.last_home_fetched, ctx.last_home_at, ctx.active_planet_confirmed = False, None, False
        state = carry_forward_prev_queues_and_metadata(
            prev,
            state,
            fetched_buildings=fetched_buildings,
            fetched_research=fetched_research,
            fetched_home=fetched_home,
            observed_active_planet=observed_active_planet,
            ctx=ctx,
        )
        now = time.monotonic()
        update_home_freshness_after_record(
            ctx,
            state,
            prev=prev,
            now_mono=now,
            fetched_buildings=fetched_buildings,
            fetched_shipyard=fetched_shipyard,
            fetched_home=fetched_home,
            observed_active_planet=observed_active_planet,
            update_snapshot_ts=update_snapshot_ts,
        )
        merged = self.merge_economy_rates(self.merge_cached_offers(state))
        if self._on_capture_outbound_transports is not None:
            self._on_capture_outbound_transports(merged)
        if self._on_record_hourly_production is not None:
            self._on_record_hourly_production(merged)
        if self._on_record_new_colonies is not None:
            self._on_record_new_colonies(prev, merged)
        now_wall = resolve_bridge_now_wall(ctx, merged)
        sync_urplasma_from_snapshot(ctx, merged, ts=now_wall)
        if self._on_record_adaptive_idle_if_due is not None:
            self._on_record_adaptive_idle_if_due(merged, now_wall)
        commit_recorded_state_metadata(
            ctx,
            prev,
            merged,
            now=now,
            fetched_buildings=fetched_buildings,
            fetched_research=fetched_research,
            fetched_shipyard=fetched_shipyard,
            update_snapshot_ts=update_snapshot_ts,
            persist_runtime_fn=self._lifecycle.persist_runtime_state,
        )
        self._lifecycle.sync_periodic_notifications_locked(merged, now_ts=now_wall)
        record_hostile_watch_and_alerts(ctx, merged, fetched_home=fetched_home, now_ts=now_wall)
        ctx.snapshot_dirty = True
        mark_snapshot_dirty_for(ctx)
        return merged

    def _serialize_enriched_state(self, state: GameState, *, sweep_in_progress: bool = False) -> dict[str, object]:
        with timed_state_phase("serialize_s"):
            return build_fast_serialized_state(
                self._ctx,
                raw_state=state,
                custom_names=self._names.get_custom_planet_names_locked(),
                sweep_in_progress=sweep_in_progress,
                attach_raid_stats_fn=self._on_attach_raid_stats,
                apply_names_fn=self._names.apply_custom_planet_names_to_state,
            )

    def get_state(self, *, include_buildings: bool = True) -> dict[str, object]:
        """Return fresh or cached game state (acquiring browser lock only when a live refresh is needed)."""
        ctx = self._ctx
        flush_p0_deferred_persist(ctx)
        raise_if_get_state_uncached_hold(
            ctx, include_buildings, self._on_is_galaxy_scan_blocking, self.is_home_fresh, resolve_get_state_cache_hit
        )
        note_state_read_start(ctx.page_limiter, include_buildings=include_buildings)
        with track_get_state_timing(ctx):
            try:
                with get_state_lock_scopes(ctx), browser_lock_context("get_state"), ctx.tracked_browser_lock:
                    raise_if_automation_blocked(ctx)
                    if ctx.bot_control.get("login_blocked"):
                        fallback = "Log in / join universe in the browser, then Resume."
                        raise SpaceInvasionAuthError(str(ctx.bot_control.get("login_message") or fallback))
                    ctx.raise_if_rate_limited()
                    if self._on_is_galaxy_scan_blocking is not None and self._on_is_galaxy_scan_blocking():
                        if ctx.last_state is not None:
                            return self._serialize_enriched_state(
                                self.refresh_cached_economy(ctx.last_state), sweep_in_progress=True
                            )
                        msg_fn = self._on_galaxy_scan_busy_msg
                        raise GalaxyScanInProgressError(msg_fn() if msg_fn is not None else "Galaxy scan in progress.")
                    if ctx.last_state is None:
                        ctx.active_planet_confirmed, ctx.last_home_fetched, ctx.last_home_at = False, False, None
                    now = time.monotonic()
                    can_hit, safety_lab_pid = resolve_get_state_cache_hit(
                        ctx, include_buildings=include_buildings, now=now, home_fresh=self.is_home_fresh(now)
                    )
                    if can_hit and ctx.last_state is not None:
                        return self._serialize_enriched_state(self.refresh_cached_economy(ctx.last_state))
                    raise_if_restart_priority_hold(ctx, cmd_name="get_state", latch_if_blocked=False)
                    eff_buildings, eff_home, need_research, need_shipyard, fast_resume, permit = (
                        resolve_state_read_plan(ctx, include_buildings=include_buildings, now=now)
                    )
                    note_state_read_plan(
                        cache_hit=False,
                        include_buildings=eff_buildings,
                        need_research=need_research,
                        need_shipyard=need_shipyard,
                        include_home=eff_home,
                    )
                    expired_lab_pid = should_fetch_expired_research(ctx, now_mono=now) if need_research else None
                    eff_research_pid = safety_lab_pid if safety_lab_pid is not None else expired_lab_pid
                    merged = self._fetch_live_state_locked(
                        include_buildings=eff_buildings,
                        include_home=eff_home,
                        need_research=need_research,
                        need_shipyard=need_shipyard,
                        fast_resume=fast_resume,
                        post_gate_permit=permit,
                        research_planet_id=eff_research_pid if need_research else None,
                    )
                    state_resp = self._serialize_enriched_state(merged)
                if self._on_maybe_trigger_ai_drift_replan is not None and not has_active_hostile_attack(merged):
                    self._on_maybe_trigger_ai_drift_replan()
                return state_resp
            finally:
                note_state_read_end(ctx.page_limiter)

    def _fetch_live_state_locked(
        self,
        *,
        include_buildings: bool,
        include_home: bool = True,
        need_research: bool,
        need_shipyard: bool,
        fast_resume: bool = False,
        post_gate_permit: PostGateSyncPermit | None = None,
        research_planet_id: int | None = None,
    ) -> GameState:
        record_first_browser_call_for_ctx(self._ctx, command_fallback="get_state")
        return run_live_state_fetch_locked(
            self._ctx,
            include_buildings=include_buildings,
            include_home=include_home,
            need_research=need_research,
            need_shipyard=need_shipyard,
            fast_resume=fast_resume,
            post_gate_permit=post_gate_permit,
            research_planet_id=research_planet_id,
            read_snapshot_fn=self.read_snapshot,
            sync_spio_fn=self._on_sync_spio_if_unread,
            record_state_fn=self.record_state,
            persist_runtime_fn=self._lifecycle.persist_runtime_state,
            on_antibot_pause=self._lifecycle.record_antibot_pause,
            on_publish_snapshot=self._on_publish_snapshot,
        )

    def get_universe_research_max_locked(self, state: GameState | None = None) -> list[dict[str, object]]:
        """Return universe-wide max observed research levels merged with own levels."""
        return build_universe_research_max(self._ctx, state=state)
