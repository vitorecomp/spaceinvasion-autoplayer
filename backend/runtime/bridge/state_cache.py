"""Snapshot reading, state caching, economy rate merging, and raid-target enrichment collaborator."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import time

from backend.core.model import GameState
from backend.core.page_purpose import command_context
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._context_init import BridgeConstants
from backend.runtime.bridge._gate_hygiene import PostGateSyncPermit, post_gate_sync_scope
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, GalaxyScanInProgressError, sanitize_json_dict
from backend.runtime.bridge._helpers_sig import call_with_optional_priority, supports_kwarg
from backend.runtime.bridge._hostile_battle_events import has_due_hostile_battle_sync
from backend.runtime.bridge._hostile_lifecycle import resolve_bridge_now_wall
from backend.runtime.bridge._hostile_watch import (
    maybe_record_client_tutorial_capture,
    read_client_snapshot_flags,
    read_client_snapshot_meta,
    record_hostile_watch_and_alerts,
    update_home_freshness_after_record,
)
from backend.runtime.bridge._state_freshness import should_fetch_home_page, should_fetch_safety_research
from backend.runtime.bridge._state_helpers import (
    build_universe_research_max,
    commit_recorded_state_metadata,
    merge_economy_rates_for_ctx,
    refresh_raid_targets_for_ctx,
    resolve_state_read_plan,
    run_post_snapshot_syncs,
    run_post_state_record_syncs,
    sync_observed_active_planet_for_ctx,
)
from backend.runtime.bridge._state_offers import (
    carry_forward_prev_queues_and_metadata,
    enrich_raid_target_rows,
    merge_cached_offers_into_state,
)
from backend.runtime.bridge.lifecycle import BridgeLifecycleService
from backend.runtime.bridge.planet_names import PlanetNameService
from backend.runtime.bridge.universe_guard import raise_if_automation_blocked, verify_or_stamp_live_universe
from backend.runtime.logs import append_crash_debug_log
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client import GameBrowserClient, RateLimitError

_STATE_FETCH_ERRORS: tuple[type[Exception], ...] = (SpaceInvasionAuthError, *BRIDGE_RUNTIME_ERRORS)


class StateCacheService:
    """Owns live browser snapshot reads, state merging, raid target enrichment, and state recording."""

    def __init__(self, ctx: BridgeContext, names: PlanetNameService, lifecycle: BridgeLifecycleService) -> None:
        self._ctx = ctx
        self._names = names
        self._lifecycle = lifecycle
        self._on_note_daily_bonus: Callable[[bool], None] | None = None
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

    def bind_hooks(
        self,
        *,
        on_note_daily_bonus: Callable[[bool], None] | None = None,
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
        if bonus_seen is not None and self._on_note_daily_bonus is not None:
            self._on_note_daily_bonus(bonus_seen)
        if isinstance(bu_seen, Mapping) and bu_seen and self._on_note_building_upgrades is not None:
            self._on_note_building_upgrades(bu_seen)
        maybe_record_client_tutorial_capture(self._ctx, tut_cap)
        run_post_snapshot_syncs(self._ctx, client, raw_snap, priority=priority)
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
        res = call_with_optional_priority(client.open_galaxy, galaxy=galaxy, system=system, priority=priority)
        return str(res or "")

    def merge_cached_offers(self, state: GameState) -> GameState:
        """Carry forward cached offers from the previous state into `state`."""
        return merge_cached_offers_into_state(self._ctx.last_state, state)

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
        ctx = self._ctx
        was_recorded = state is ctx.last_recorded_state_obj
        merged = self.merge_economy_rates(state)
        ctx.last_state = merged
        if was_recorded:
            ctx.last_recorded_state_obj = merged
        return merged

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
        self._lifecycle.sync_speed_bonus_alarm_locked(merged)
        record_hostile_watch_and_alerts(ctx, merged, fetched_home=fetched_home, now_ts=now_wall)
        ctx.snapshot_dirty = True
        return merged

    def _serialize_enriched_state(self, state: GameState, *, sweep_in_progress: bool = False) -> dict[str, object]:
        custom_names = self._names.get_custom_planet_names_locked()
        enriched = self._on_attach_raid_stats(state) if self._on_attach_raid_stats is not None else state
        serialized = self._names.serialize_state_with_custom_names(enriched, custom_names=custom_names)
        serialized["custom_planet_names"] = custom_names
        if sweep_in_progress:
            serialized["sweep_in_progress"] = True
        return sanitize_json_dict(serialized)

    def get_state(self, *, include_buildings: bool = True) -> dict[str, object]:
        """Return fresh or cached game state (acquiring browser lock only when a live refresh is needed)."""
        ctx = self._ctx
        with ctx.lock:
            raise_if_automation_blocked(ctx)
            if ctx.bot_control.get("login_blocked"):
                raise SpaceInvasionAuthError(
                    str(ctx.bot_control.get("login_message") or "Log in / join universe in the browser, then Resume.")
                )
            ctx.raise_if_rate_limited()
            if self._on_is_galaxy_scan_blocking is not None and self._on_is_galaxy_scan_blocking():
                if ctx.last_state is not None:
                    return self._serialize_enriched_state(
                        self.refresh_cached_economy(ctx.last_state), sweep_in_progress=True
                    )
                busy_fn = self._on_galaxy_scan_busy_msg
                raise GalaxyScanInProgressError(busy_fn() if busy_fn is not None else "Galaxy scan in progress.")
            if ctx.last_state is None:
                ctx.active_planet_confirmed, ctx.last_home_fetched, ctx.last_home_at = False, False, None
            now = time.monotonic()
            safety_lab_pid = should_fetch_safety_research(ctx, now_mono=now) if include_buildings else None
            if (
                ctx.last_state is not None
                and (now - ctx.last_snapshot_at) <= BridgeConstants.SNAPSHOT_CACHE_TTL_S
                and (not include_buildings or ctx.last_buildings_fetched)
                and safety_lab_pid is None
                and (self.is_home_fresh(now) or ctx.last_state is not ctx.last_recorded_state_obj)
                and not has_due_hostile_battle_sync(ctx)
            ):
                return self._serialize_enriched_state(self.refresh_cached_economy(ctx.last_state))

            eff_buildings, eff_home, need_research, need_shipyard, fast_resume, permit = resolve_state_read_plan(
                ctx, include_buildings=include_buildings, now=now
            )
            merged = self._fetch_live_state_locked(
                include_buildings=eff_buildings,
                include_home=eff_home,
                need_research=need_research,
                need_shipyard=need_shipyard,
                fast_resume=fast_resume,
                post_gate_permit=permit,
                research_planet_id=safety_lab_pid if need_research else None,
            )
            state_resp = self._serialize_enriched_state(merged)
        if self._on_maybe_trigger_ai_drift_replan is not None:
            self._on_maybe_trigger_ai_drift_replan()
        return state_resp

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
        ctx = self._ctx
        permit = post_gate_permit or PostGateSyncPermit()
        with command_context("get_state", overwrite=False), post_gate_sync_scope(permit):
            try:
                with ctx.client_factory(ctx.debug_port) as client:
                    state = self.read_snapshot(
                        client,
                        include_buildings=include_buildings,
                        include_research=need_research,
                        include_shipyard=need_shipyard,
                        include_home=include_home,
                        return_home=False,
                        priority="normal",
                        research_planet_id=research_planet_id,
                    )
                    obs_active, obs_home = read_client_snapshot_flags(client)
                    merged = self.record_state(
                        state,
                        fetched_buildings=include_buildings,
                        fetched_research=need_research,
                        fetched_shipyard=need_shipyard,
                        fetched_home=bool(include_home and obs_home),
                        observed_active_planet=obs_active,
                    )
                    return run_post_state_record_syncs(
                        ctx,
                        client,
                        merged,
                        fast_resume=fast_resume,
                        include_buildings=include_buildings,
                        need_research=need_research,
                        need_shipyard=need_shipyard,
                        sync_spio_fn=self._on_sync_spio_if_unread,
                        record_state_fn=self.record_state,
                        post_gate_permit=permit,
                        persist_runtime_fn=self._lifecycle.persist_runtime_state,
                    )
            except RateLimitError as exc:
                ctx.record_server_rate_limit(exc)
                if ctx.log_dir is not None:
                    append_crash_debug_log(component="api_server.get_state", event="rate_limit", error=exc)
                raise
            except AntiBotChallengeError as exc:
                self._lifecycle.record_antibot_pause(exc)
                if self._on_publish_snapshot is not None:
                    self._on_publish_snapshot()
                if ctx.log_dir is not None:
                    append_crash_debug_log(component="api_server.get_state", event="antibot_challenge", error=exc)
                raise
            except _STATE_FETCH_ERRORS as exc:
                if ctx.log_dir is not None and not isinstance(exc, (ApiRequestError, GalaxyScanInProgressError)):
                    append_crash_debug_log(component="api_server.get_state", event="state_error", error=exc)
                raise

    def get_universe_research_max_locked(self, state: GameState | None = None) -> list[dict[str, object]]:
        """Return universe-wide max observed research levels merged with own levels."""
        return build_universe_research_max(self._ctx, state=state)
