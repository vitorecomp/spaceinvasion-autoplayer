"""Galaxy sweep orchestration, background worker, preemption, and cursor management."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import threading
import time

from backend.combat.scanner import serpentine_index_of
from backend.core.model import GameState
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import safe_api_float, safe_api_int, sanitize_json_dict
from backend.runtime.bridge._intel_sectors import max_galaxies_for_ctx
from backend.runtime.bridge._lock_hold_meter import browser_lock_context
from backend.runtime.bridge._sweep_finalize import run_galaxy_sweep_workflow
from backend.runtime.bridge._sweep_modes import normalize_sweep_mode, resolve_ctx_home_galaxy
from backend.runtime.bridge._sweep_need import has_ready_p0_or_p1_action_for_ctx
from backend.runtime.bridge._sweep_smart import (
    has_urgent_p0_escape_flight_for_ctx,
    merge_smart_sweep_summary_for_ctx,
    plan_smart_galaxy_sweep_for_ctx,
    refresh_smart_sweep_summary_for_ctx,
    store_smart_sweep_summary_for_ctx,
)
from backend.runtime.bridge._sweep_worker import (
    launch_background_galaxy_sweep,
    run_galaxy_sweep_worker_loop,
)
from backend.runtime.bridge.intel_sync import IntelSyncService
from backend.runtime.bridge.lifecycle import BridgeLifecycleService
from backend.runtime.bridge.state_cache import StateCacheService


class GalaxySweepService:
    """Owns smart 2-phase galaxy scanning, background worker loop, preemption, and cursor state."""

    def __init__(
        self,
        ctx: BridgeContext,
        state_cache: StateCacheService,
        intel_sync: IntelSyncService,
        lifecycle: BridgeLifecycleService,
    ) -> None:
        self._ctx = ctx
        self._state_cache = state_cache
        self._intel_sync = intel_sync
        self._lifecycle = lifecycle
        self._on_has_urgent_p0_escape: Callable[[], tuple[bool, str]] | None = None
        self._on_has_ready_p0_or_p1: Callable[[], tuple[bool, str]] | None = None
        self._on_publish_snapshot: Callable[[], None] | None = None

    def bind_hooks(
        self,
        *,
        on_has_urgent_p0_escape: Callable[[], tuple[bool, str]] | None = None,
        on_has_ready_p0_or_p1: Callable[[], tuple[bool, str]] | None = None,
        on_publish_snapshot: Callable[[], None] | None = None,
    ) -> None:
        """Bind optional post-construction collaborator callbacks explicitly."""
        if on_has_urgent_p0_escape is not None:
            self._on_has_urgent_p0_escape = on_has_urgent_p0_escape
        if on_has_ready_p0_or_p1 is not None:
            self._on_has_ready_p0_or_p1 = on_has_ready_p0_or_p1
        if on_publish_snapshot is not None:
            self._on_publish_snapshot = on_publish_snapshot

    def is_galaxy_scan_blocking_locked(self) -> bool:
        """Return True when an active galaxy sweep blocks non-emergency browser actions."""
        return bool(self._ctx.sweep_in_progress and self._ctx.strategy_config.galaxy_scan_block_other_actions)

    @staticmethod
    def galaxy_scan_busy_error_message() -> str:
        """Return canonical error message surfaced when galaxy scanning blocks an action."""
        return "Galaxy scan in progress — wait for scan to finish, or Pause / disable Galaxy Scan first."

    def has_urgent_p0_escape_flight_locked(self) -> tuple[bool, str]:
        """Return `(True, reason)` when an emergency P0 Escape Flight must preempt sweeps."""
        if self._on_has_urgent_p0_escape is not None:
            return self._on_has_urgent_p0_escape()
        return has_urgent_p0_escape_flight_for_ctx(self._ctx)

    def has_ready_p0_or_p1_action_locked(self) -> tuple[bool, str]:
        """Return `(True, reason)` when any executable P0 or P1 action must defer automatic sweeps."""
        if self._on_has_ready_p0_or_p1 is not None:
            return self._on_has_ready_p0_or_p1()
        return has_ready_p0_or_p1_action_for_ctx(self._ctx)

    def sweep_views_last_60s(self) -> int:
        """Return the number of galaxy sweep XHR steps recorded within the last 60 seconds."""
        cutoff = time.monotonic() - 60.0
        ts_q = self._ctx.sweep_xhr_timestamps
        while ts_q and ts_q[0] <= cutoff:
            ts_q.popleft()
        return len(ts_q)

    def _apply_sweep_timing_fields(self, st: dict[str, object], *, include_blocking: bool) -> dict[str, object]:
        cfg = self._ctx.strategy_config
        st["click_delay_seconds"] = round(
            max(0.2, min(60.0, safe_api_float(cfg.galaxy_scan_click_delay_seconds, 1.5))), 3
        )
        st["click_jitter_seconds"] = round(
            max(0.0, min(30.0, safe_api_float(cfg.galaxy_scan_click_jitter_seconds, 0.6))), 3
        )
        st["in_progress"] = bool(self._ctx.sweep_in_progress)
        st.setdefault("home_galaxy", resolve_ctx_home_galaxy(self._ctx))
        st.setdefault("home_cursor_system", 1)
        st.setdefault("home_pages_done", 0)
        st.setdefault("home_cycle_started_ts", 0.0)
        st.setdefault("home_manual_active", False)
        st.setdefault("universe_cursor_galaxy", 1)
        st.setdefault("universe_cursor_system", 1)
        st.setdefault("universe_pages_done", 0)
        st.setdefault("universe_total_pages", max_galaxies_for_ctx(self._ctx) * 400)
        st.setdefault("universe_manual_active", False)
        st.setdefault("next_universe_sweep_due_ts", 0.0)
        if include_blocking:
            st["blocking_other_actions"] = bool(self.is_galaxy_scan_blocking_locked())
        return st

    def get_galaxy_sweep_state_locked(
        self,
        *,
        now_ts: float | None = None,
        include_smart: bool = True,
    ) -> dict[str, object]:
        """Return persisted/in-memory galaxy sweep telemetry merged with smart coverage metrics."""
        ctx = self._ctx
        eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
        if ctx.db is not None:
            st: dict[str, object] = dict(ctx.db.get_galaxy_sweep_state(now_ts=eff_now))
        else:
            st = dict(ctx.galaxy_sweep_mem)
            st["due"] = eff_now >= safe_api_float(st.get("next_sweep_due_ts"), 0.0)
        self._apply_sweep_timing_fields(st, include_blocking=True)
        if include_smart:
            refresh_smart_sweep_summary_for_ctx(ctx, st, now_ts=eff_now)
        return merge_smart_sweep_summary_for_ctx(ctx, st)

    def save_galaxy_sweep_state_locked(
        self,
        updates: Mapping[str, object],
        *,
        ts: float | None = None,
    ) -> dict[str, object]:
        """Persist galaxy sweep cursor/counter updates and return normalized state."""
        ctx = self._ctx
        eff_now = round(safe_api_float(ts, time.time()) if ts is not None else time.time(), 3)
        if ctx.db is not None:
            st: dict[str, object] = dict(ctx.db.save_galaxy_sweep_state(updates, ts=eff_now))
        else:
            for key, val in updates.items():
                if key != "due":
                    ctx.galaxy_sweep_mem[str(key)] = val
            st = dict(ctx.galaxy_sweep_mem)
            st["due"] = eff_now >= safe_api_float(st.get("next_sweep_due_ts"), 0.0)
        self._apply_sweep_timing_fields(st, include_blocking=False)
        return merge_smart_sweep_summary_for_ctx(ctx, st)

    def reset_galaxy_sweep_cursor_locked(
        self,
        *,
        galaxy: int = 1,
        system: int = 1,
        mode: str | None = None,
    ) -> dict[str, object]:
        """Reset sweep cursor (legacy or `mode='universe'`) to `(galaxy, system)`."""
        ctx = self._ctx
        max_g = max_galaxies_for_ctx(ctx)
        eff_gal = max(1, min(max_g, safe_api_int(galaxy, 1)))
        eff_sys = max(1, min(400, safe_api_int(system, 1)))
        eff_mode = normalize_sweep_mode(mode)
        ctx.last_galaxy_browser_coords = None
        ctx.smart_sweep_summary_ts = 0.0
        if eff_mode == "universe":
            done_idx = serpentine_index_of(eff_gal, eff_sys, max_galaxies=max_g)
            upd: dict[str, object] = {
                "universe_cursor_galaxy": eff_gal,
                "universe_cursor_system": eff_sys,
                "universe_pages_done": done_idx,
                "universe_total_pages": max_g * 400,
                "universe_manual_active": False,
                "next_universe_sweep_due_ts": 0.0,
            }
        elif eff_mode == "home":
            upd = {
                "home_cursor_system": eff_sys,
                "home_pages_done": max(0, eff_sys - 1),
                "home_cycle_started_ts": 0.0,
                "home_manual_active": False,
                "next_home_sweep_due_ts": 0.0,
            }
        else:
            upd = {"cursor_galaxy": eff_gal, "cursor_system": eff_sys, "next_sweep_due_ts": 0.0}
        updated = self.save_galaxy_sweep_state_locked(upd)
        ctx.invalidate_dashboard_cache()
        if self._on_publish_snapshot is not None:
            self._on_publish_snapshot()
        return sanitize_json_dict(updated)

    def plan_smart_galaxy_sweep_locked(
        self,
        *,
        batch_size: int,
        galaxies: Sequence[int],
        collect_colonies: bool,
        now_ts: float,
        sector_intel_override: Mapping[str, object] | None = None,
        explore_first_override: bool | None = None,
        refresh_pct_override: int | None = None,
        scanned_systems_override: Mapping[str, float] | None = None,
        state_override: GameState | None = None,
        raid_targets_override: Sequence[Mapping[str, object]] | None = None,
        current_cursor: tuple[int, int] | None = None,
    ) -> dict[str, object] | None:
        """Select the next smart galaxy sweep batch using DB sector intel."""
        sw_st = self.get_galaxy_sweep_state_locked(now_ts=now_ts, include_smart=False)
        return plan_smart_galaxy_sweep_for_ctx(
            self._ctx,
            sw_st,
            batch_size=batch_size,
            galaxies=galaxies,
            collect_colonies=collect_colonies,
            now_ts=now_ts,
            sector_intel_override=sector_intel_override,
            explore_first_override=explore_first_override,
            refresh_pct_override=refresh_pct_override,
            scanned_systems_override=scanned_systems_override,
            state_override=state_override,
            raid_targets_override=raid_targets_override,
            current_cursor=current_cursor,
        )

    def store_smart_sweep_summary_locked(
        self,
        plan: Mapping[str, object] | None,
        *,
        selection_mode: str,
        now_ts: float,
        sample_targets: Sequence[Mapping[str, object]] | None = None,
    ) -> dict[str, object]:
        """Persist computed smart sweep summary into `ctx.smart_sweep_summary`."""
        return store_smart_sweep_summary_for_ctx(
            self._ctx, plan, selection_mode=selection_mode, now_ts=now_ts, sample_targets=sample_targets
        )

    def preempt_galaxy_sweep_if_running(
        self,
        reason: str = "Preempted by P0 emergency Escape Flight.",
        *,
        wait_timeout: float = 3.0,
    ) -> bool:
        """Signal an in-progress sweep to abort immediately and wait up to `wait_timeout` seconds."""
        ctx = self._ctx
        if not ctx.sweep_in_progress:
            return False
        ctx.sweep_preempt_reason = reason
        ctx.sweep_preempt_event.set()
        ctx.sweep_wake_event.set()
        if threading.current_thread() is not ctx.sweep_thread:
            ctx.sweep_done_event.wait(timeout=max(0.1, float(wait_timeout)))
        return True

    def abort_auto_galaxy_sweep_if_disabled(self) -> None:
        """Immediately preempt any active AUTOMATIC sweep when `allow_galaxy_scan` becomes False."""
        ctx = self._ctx
        if bool(ctx.strategy_config.allow_galaxy_scan):
            return
        ctx.sweep_wake_event.set()
        ctx.smart_sweep_summary_ts = 0.0
        if ctx.sweep_in_progress and not ctx.sweep_is_manual:
            ctx.sweep_preempt_reason = "Galaxy scans suspended via operator UI."
            ctx.sweep_preempt_event.set()

    def stop_galaxy_sweep_now(self) -> dict[str, object]:
        """Explicitly stop any in-progress galaxy sweep or pending manual multi-block cycle."""
        was_running = self.preempt_galaxy_sweep_if_running("Galaxy sweep stopped by operator.", wait_timeout=3.0)
        with browser_lock_context("galaxy_sweep_stop"), self._ctx.lock:
            cur_st = self.get_galaxy_sweep_state_locked(include_smart=False)
            had_manual_cycle = bool(cur_st.get("home_manual_active")) or bool(cur_st.get("universe_manual_active"))
            if had_manual_cycle:
                sw_state = self.save_galaxy_sweep_state_locked(
                    {"home_manual_active": False, "universe_manual_active": False}
                )
            else:
                sw_state = cur_st
        was_stopped = was_running or had_manual_cycle
        if self._on_publish_snapshot is not None:
            self._on_publish_snapshot()
        return sanitize_json_dict(
            {
                "ok": True,
                "command": "galaxy_sweep",
                "stopped": was_stopped,
                "in_progress": bool(self._ctx.sweep_in_progress),
                "galaxy_sweep": sw_state,
                "message": "Stopped active galaxy sweep." if was_stopped else "No galaxy sweep is currently running.",
            }
        )

    def start_galaxy_sweep_background(
        self,
        *,
        manual: bool = False,
        mode: str | None = None,
        reset_cursor: bool = False,
        pages: int | None = None,
        start_galaxy: int | None = None,
        start_system: int | None = None,
    ) -> dict[str, object]:
        """Launch a background galaxy sweep thread (manual or automatic) without blocking HTTP callers."""
        return launch_background_galaxy_sweep(
            self._ctx,
            manual=manual,
            mode=mode,
            reset_cursor=reset_cursor,
            pages=pages,
            start_galaxy=start_galaxy,
            start_system=start_system,
            get_state_fn=self.get_galaxy_sweep_state_locked,
            run_sweep_fn=self.run_galaxy_sweep,
        )

    def run_galaxy_sweep(
        self,
        *,
        mode: str | None = None,
        reset_cursor: bool = False,
        pages: int | None = None,
        galaxy: int | None = None,
        start_system: int | None = None,
        delay_range: tuple[float, float] | None = None,
        dry_run: bool = False,
        priority: str = "normal",
        automatic: bool = False,
        manual: bool | None = None,
    ) -> dict[str, object]:
        """Scan solar systems in `home`, `strategic`, `universe`, or custom mode."""
        return run_galaxy_sweep_workflow(
            self._ctx,
            self._state_cache,
            self._intel_sync,
            self._lifecycle,
            mode=mode,
            reset_cursor=reset_cursor,
            pages=pages,
            galaxy=galaxy,
            start_system=start_system,
            delay_range=delay_range,
            dry_run=dry_run,
            priority=priority,
            automatic=automatic,
            manual=manual,
            get_state_fn=self.get_galaxy_sweep_state_locked,
            save_state_fn=lambda upd, ts: self.save_galaxy_sweep_state_locked(upd, ts=ts),
            sweep_views_fn=self.sweep_views_last_60s,
            has_p0_escape_fn=self.has_urgent_p0_escape_flight_locked,
            has_p0_p1_ready_fn=self.has_ready_p0_or_p1_action_locked,
            on_publish_snapshot=self._on_publish_snapshot,
        )

    def _galaxy_sweep_worker_loop(self) -> None:
        run_galaxy_sweep_worker_loop(
            self._ctx,
            get_state_fn=self.get_galaxy_sweep_state_locked,
            has_p0_escape_fn=self.has_urgent_p0_escape_flight_locked,
            has_p0_p1_ready_fn=self.has_ready_p0_or_p1_action_locked,
            run_sweep_fn=self.run_galaxy_sweep,
        )

    def start_galaxy_sweep_worker(self) -> None:
        """Start the background periodic galaxy sweep worker thread."""
        ctx = self._ctx
        if ctx.sweep_thread is not None and ctx.sweep_thread.is_alive():
            return
        ctx.sweep_stop_event.clear()
        worker = threading.Thread(target=self._galaxy_sweep_worker_loop, name="galaxy-sweep-worker", daemon=True)
        ctx.sweep_thread = worker
        worker.start()

    def stop_galaxy_sweep_worker(self, *, join_timeout_s: float = 1.0) -> None:
        """Signal and join the background galaxy sweep worker if active."""
        ctx = self._ctx
        ctx.sweep_stop_event.set()
        ctx.sweep_preempt_event.set()
        ctx.sweep_wake_event.set()
        worker = ctx.sweep_thread
        if worker is not None and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=max(0.05, float(join_timeout_s)))
        ctx.sweep_thread = None
