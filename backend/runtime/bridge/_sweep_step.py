"""Per-page galaxy sweep browser stepping, pacing, XHR budgeting, and page loop helpers."""

from __future__ import annotations

from collections.abc import Callable
import random
import time

from backend.combat.scanner import serpentine_coord_at, serpentine_index_of
from backend.core.coords import ARROW_NAV_MAX_DISTANCE
from backend.core.model import GameState, count_allocated_normal_planets
from backend.core.page_timing import flush_active_page_load
from backend.parsing import extract_galaxy_system_coords, parse_galaxy_system_html
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._fresh_login import fetch_sweep_step_with_guards
from backend.runtime.bridge._helpers_sig import call_with_optional_priority, supports_kwarg
from backend.runtime.bridge._intel_messages import extract_client_current_url, is_real_client_method
from backend.runtime.bridge._intel_sectors import max_galaxies_for_ctx
from backend.runtime.bridge._ledgers_plan_eval import bind_bridge_bounded_wait_sink
from backend.runtime.bridge._ledgers_universe import effective_max_planets
from backend.runtime.bridge._lock_hold_meter import browser_lock_context
from backend.runtime.bridge._sweep_format import compute_inter_page_wait
from backend.runtime.bridge._sweep_plan import SweepBatchPlan, SweepRunCounters
from backend.runtime.bridge._sweep_smart import update_live_smart_summary_for_sector
from backend.runtime.bridge._sweep_step_guards import SweepClientHolder, check_pre_step_abort_locked
from backend.runtime.bridge.intel_sync import IntelSyncService
from backend.runtime.bridge.lifecycle import BridgeLifecycleService
from backend.runtime.bridge.state_cache import StateCacheService
from backend.session.client import GameBrowserClient


def record_sweep_page_locked(
    ctx: BridgeContext,
    intel_sync: IntelSyncService,
    counters: SweepRunCounters,
    batch: SweepBatchPlan,
    page_html: str,
    page_gal: int,
    page_sys: int,
    *,
    collect_col_flag: bool,
    count_as_planned: bool,
) -> None:
    """Parse and persist one scanned galaxy system page and advance sweep counters."""
    ctx.sweep_xhr_timestamps.append(time.monotonic())
    ctx.last_galaxy_browser_coords = (page_gal, page_sys)
    counters.prev_browser_coords = (page_gal, page_sys)
    slots = parse_galaxy_system_html(page_html, galaxy=page_gal, system=page_sys)
    intel_sync.persist_galaxy_scan(page_gal, page_sys, slots)
    intel_sync.persist_galaxy_slots(slots, refresh_targets=False)
    counters.total_pages_loaded += 1
    if count_as_planned:
        counters.pages_scanned += 1
    if batch.sweep_mode == "home" and batch.is_chunked_cycle:
        ctx.galaxy_sweep_mem["home_pages_done"] = 0 if page_sys >= 400 else max(0, int(page_sys))
        ctx.galaxy_sweep_mem["home_cursor_system"] = 1 if page_sys >= 400 else max(1, int(page_sys) + 1)
    elif batch.sweep_mode == "universe":
        max_g = max_galaxies_for_ctx(ctx)
        tot_uni = max_g * 400
        done_idx = min(tot_uni, serpentine_index_of(page_gal, page_sys, max_galaxies=max_g) + 1)
        nxt = (1, 1) if done_idx >= tot_uni else serpentine_coord_at(done_idx, max_galaxies=max_g)
        counters.universe_pages_done, counters.universe_next_coords = done_idx, nxt
        ctx.galaxy_sweep_mem["universe_pages_done"] = done_idx
        ctx.galaxy_sweep_mem["universe_cursor_galaxy"], ctx.galaxy_sweep_mem["universe_cursor_system"] = nxt
    counters.players_found += sum(1 for s in slots if s.status_color in ("yellow", "light_red") or s.is_spacia)
    counters.debris_found += sum(1 for s in slots if s.has_debris)
    if collect_col_flag:
        counters.colonies_found += sum(1 for s in slots if s.status_color == "free")
    update_live_smart_summary_for_sector(
        ctx, f"{page_gal:02d}:{page_sys:03d}", page_gal, batch.known_scanned_keys, batch.scan_gal_set
    )


def fetch_sweep_page_with_client(
    ctx: BridgeContext,
    client: GameBrowserClient,
    *,
    step_idx: int,
    cur_gal: int,
    cur_sys: int,
    priority: str,
    pure_arrows: bool = False,
    on_intermediate: Callable[[str, int, int], None],
    max_arrow_distance: int | None = None,
) -> tuple[str, int, int, bool]:
    """Navigate `client` to `(cur_gal, cur_sys)` and return `(html, actual_gal, actual_sys, used_arrow)`."""
    if step_idx == 0:
        call_with_optional_priority(
            client.ensure_in_game, priority="interactive" if priority == "interactive" else "normal"
        )
        url_now = extract_client_current_url(client)
        if url_now:
            ctx.last_url = url_now
    if is_real_client_method(client, "step_galaxy_system"):
        step_kwargs: dict[str, object] = {"galaxy": cur_gal, "system": cur_sys, "pace": False, "priority": priority}
        if supports_kwarg(client.step_galaxy_system, "on_intermediate_page"):
            step_kwargs["on_intermediate_page"] = on_intermediate
        if max_arrow_distance is not None and supports_kwarg(client.step_galaxy_system, "max_arrow_distance"):
            step_kwargs["max_arrow_distance"] = max(1, int(max_arrow_distance))
        elif pure_arrows and step_idx > 0 and supports_kwarg(client.step_galaxy_system, "max_arrow_distance"):
            step_kwargs["max_arrow_distance"] = 400
        html, actual_gal, actual_sys = client.step_galaxy_system(**step_kwargs)  # type: ignore[arg-type]
        try:
            nav_method = str(client.last_galaxy_nav_method or "")
        except AttributeError:
            nav_method = ""
        return html, actual_gal, actual_sys, nav_method == "arrow"
    if is_real_client_method(client, "open_galaxy_with_coords"):
        html, actual_gal, actual_sys = client.open_galaxy_with_coords(galaxy=cur_gal, system=cur_sys, priority=priority)
        return html, actual_gal, actual_sys, False
    html = StateCacheService.open_galaxy(client, galaxy=cur_gal, system=cur_sys, priority=priority)
    actual_gal, actual_sys = extract_galaxy_system_coords(html, default=(cur_gal, cur_sys))
    return html, actual_gal, actual_sys, False


def wait_sweep_pacing(
    ctx: BridgeContext,
    duration_s: float,
    *,
    enforce_scan_toggle: bool,
    priority: str,
) -> bool:
    """Sleep for `duration_s` while waking immediately on stop, preemption, pause, or disable."""
    flush_active_page_load()
    rem = max(0.0, float(duration_s))
    if rem <= 0.0:
        return False
    if (
        ctx.sweep_stop_event.is_set()
        or ctx.sweep_preempt_event.is_set()
        or bool(ctx.bot_control.get("captcha_blocked"))
        or (bool(ctx.bot_control.get("paused")) and priority != "interactive")
        or (enforce_scan_toggle and not bool(ctx.strategy_config.allow_galaxy_scan))
    ):
        return True
    stop_ev = ctx.sweep_stop_event
    if "wait" in vars(stop_ev):
        return bool(stop_ev.wait(rem))
    if ctx.sweep_wake_event.wait(rem):
        return True
    return bool(stop_ev.is_set())


def wait_for_xhr_budget(
    ctx: BridgeContext,
    *,
    prev_coords: tuple[int, int] | None,
    cur_gal: int,
    cur_sys: int,
    enforce_scan_toggle: bool,
    priority: str,
    pure_arrows: bool = False,
    sweep_views_fn: Callable[[], int],
) -> None:
    """Wait until the 60-second page-view + sweep-XHR budget allows the next sector request."""
    needed_xhr = 1
    if prev_coords is not None and prev_coords[0] == cur_gal and 1 <= prev_coords[1] <= 400 and 1 <= cur_sys <= 400:
        delta_est = abs(cur_sys - prev_coords[1])
        circ_est = min(delta_est, 400 - delta_est)
        if 1 <= circ_est < ARROW_NAV_MAX_DISTANCE:
            needed_xhr = circ_est
    budget_deadline = time.monotonic() + 75.0
    while not ctx.sweep_stop_event.is_set() and time.monotonic() < budget_deadline:
        if (
            ctx.sweep_preempt_event.is_set()
            or bool(ctx.bot_control.get("captcha_blocked"))
            or (bool(ctx.bot_control.get("paused")) and priority != "interactive")
            or (enforce_scan_toggle and not bool(ctx.strategy_config.allow_galaxy_scan))
        ):
            break
        rem_rl = ctx.rate_limit_remaining()
        total_60s = max(ctx.page_limiter.views_last_60s(), sweep_views_fn())
        sweep_cap = max(6, int(ctx.page_limiter.max_views_per_minute))
        if rem_rl <= 0.0 and (pure_arrows or (total_60s + needed_xhr) <= sweep_cap):
            break
        sleep_s = max(1.0, min(5.0, rem_rl if rem_rl > 0.0 else random.uniform(1.1, 2.2)))
        if wait_sweep_pacing(ctx, sleep_s, enforce_scan_toggle=enforce_scan_toggle, priority=priority):
            break


def compute_next_sweep_cursor(
    ctx: BridgeContext,
    batch: SweepBatchPlan,
    counters: SweepRunCounters,
) -> tuple[int, int]:
    """Compute the persisted cursor position after a live sweep finishes or aborts."""
    max_g = max_galaxies_for_ctx(ctx)
    if not batch.sweep_targets:
        return max(1, min(max_g, int(batch.cur_gal))), max(1, min(400, int(batch.cur_sys)))
    if batch.sweep_mode == "universe" and counters.universe_next_coords is not None:
        ug, us = counters.universe_next_coords
        return max(1, min(max_g, int(ug))), max(1, min(400, int(us)))
    if batch.selection_mode == "contiguous":
        if counters.pages_scanned < len(batch.sweep_targets):
            cur_gal, cur_sys = batch.sweep_targets[counters.pages_scanned]
        elif batch.contiguous_tail is not None:
            cur_gal, cur_sys = batch.contiguous_tail
        else:
            cur_gal, cur_sys = batch.sweep_targets[-1]
    elif counters.pages_scanned > 0:
        last_g, last_s = counters.prev_browser_coords or batch.sweep_targets[counters.pages_scanned - 1]
        cur_gal = max(1, min(max_g, int(last_g)))
        cur_sys = 1 if int(last_s) >= 400 else max(1, int(last_s) + 1)
    else:
        cur_gal, cur_sys = batch.sweep_targets[0]
    return max(1, min(max_g, int(cur_gal))), max(1, min(400, int(cur_sys)))


def execute_single_sweep_step(
    ctx: BridgeContext,
    intel_sync: IntelSyncService,
    lifecycle: BridgeLifecycleService,
    batch: SweepBatchPlan,
    counters: SweepRunCounters,
    *,
    client_holder: SweepClientHolder | None = None,
    step_idx: int,
    cur_gal: int,
    cur_sys: int,
    priority: str,
    is_manual: bool,
    enforce_scan_toggle: bool | None = None,
    has_p0_escape_fn: Callable[[], tuple[bool, str]],
    has_p0_p1_ready_fn: Callable[[], tuple[bool, str]] | None = None,
    on_publish_snapshot: Callable[[], None] | None,
    record_state_fn: Callable[..., GameState] | None = None,
) -> str | None:
    """Acquire `ctx.lock`, check abort invariants, fetch one sector page, and record slots."""
    eff_toggle = (not is_manual) if enforce_scan_toggle is None else enforce_scan_toggle
    with browser_lock_context("galaxy_sweep"), ctx.lock:
        pre_abort = check_pre_step_abort_locked(
            ctx,
            lifecycle,
            client_holder=client_holder,
            record_state_fn=record_state_fn,
            priority=priority,
            is_manual=is_manual,
            eff_toggle=eff_toggle,
            sweep_mode=batch.sweep_mode,
            has_p0_escape_fn=has_p0_escape_fn,
            has_p0_p1_ready_fn=has_p0_p1_ready_fn,
            on_publish_snapshot=on_publish_snapshot,
        )
        if pre_abort is not None:
            return pre_abort
        if batch.max_total_pages is not None and counters.total_pages_loaded >= batch.max_total_pages:
            return f"Stage-0 inactive refresh reached daily page cap ({batch.max_total_pages}p)."
        ctx.raise_if_rate_limited()
        collect_colonies = bool(count_allocated_normal_planets(ctx.last_state) < effective_max_planets(ctx))
        arrow_cap: int | None = None
        if batch.max_total_pages is not None:
            rem_pages = max(1, batch.max_total_pages - counters.total_pages_loaded)
            arrow_cap = rem_pages if batch.pure_arrows else min(ARROW_NAV_MAX_DISTANCE, rem_pages)

        def _on_inter(inter_html: str, ig: int, isys: int) -> None:
            record_sweep_page_locked(
                ctx,
                intel_sync,
                counters,
                batch,
                inter_html,
                ig,
                isys,
                collect_col_flag=collect_colonies,
                count_as_planned=False,
            )

        with bind_bridge_bounded_wait_sink(ctx, command="galaxy_sweep"):
            fetched = fetch_sweep_step_with_guards(
                ctx,
                lifecycle,
                counters,
                pure_arrows=batch.pure_arrows,
                open_client_cm=(
                    client_holder.acquire_locked
                    if client_holder is not None
                    else lambda: ctx.client_factory(ctx.debug_port)
                ),
                close_holder_fn=client_holder.close if client_holder is not None else None,
                fetch_page_fn=fetch_sweep_page_with_client,
                observe_bounds_fn=intel_sync.observe_galaxy_universe_bounds_locked,
                step_idx=step_idx,
                cur_gal=cur_gal,
                cur_sys=cur_sys,
                priority=priority,
                on_intermediate=_on_inter,
                on_publish_snapshot=on_publish_snapshot,
                max_arrow_distance=arrow_cap,
            )
        if isinstance(fetched, str):
            return fetched
        html, actual_gal, actual_sys, eff_max_g = fetched

        record_sweep_page_locked(
            ctx,
            intel_sync,
            counters,
            batch,
            html,
            actual_gal,
            actual_sys,
            collect_col_flag=collect_colonies,
            count_as_planned=True,
        )
        if cur_gal > eff_max_g:
            return f"Observed universe maxGalaxies={eff_max_g} (target galaxy {cur_gal} out of bounds); re-anchoring sweep."
    return None


def run_sweep_pages_loop(
    ctx: BridgeContext,
    intel_sync: IntelSyncService,
    lifecycle: BridgeLifecycleService,
    batch: SweepBatchPlan,
    counters: SweepRunCounters,
    *,
    delay_range: tuple[float, float] | None,
    priority: str,
    is_manual: bool,
    enforce_scan_toggle: bool | None = None,
    sweep_views_fn: Callable[[], int],
    has_p0_escape_fn: Callable[[], tuple[bool, str]],
    has_p0_p1_ready_fn: Callable[[], tuple[bool, str]] | None = None,
    on_publish_snapshot: Callable[[], None] | None,
    record_state_fn: Callable[..., GameState] | None = None,
) -> str | None:
    """Iterate planned sweep targets with randomized pacing, XHR throttling, and abort guards."""
    eff_toggle = (not is_manual) if enforce_scan_toggle is None else enforce_scan_toggle
    lo_d = max(0.0, float(min(delay_range[0], delay_range[1]))) if delay_range is not None else 0.0
    hi_d = max(lo_d, float(max(delay_range[0], delay_range[1]))) if delay_range is not None else 0.0
    has_pacing = (delay_range is None) or (hi_d > 0.0)
    prev_step_mono: float | None = None
    holder = SweepClientHolder(ctx)
    try:
        for step_idx, (cur_gal, cur_sys) in enumerate(batch.sweep_targets):
            if batch.max_total_pages is not None and counters.total_pages_loaded >= batch.max_total_pages:
                return f"Stage-0 inactive refresh reached daily page cap ({batch.max_total_pages}p)."
            if ctx.sweep_stop_event.is_set():
                return "Sweep stopped on shutdown."
            if ctx.sweep_preempt_event.is_set():
                return str(ctx.sweep_preempt_reason or "Preempted by P0 emergency Escape Flight.")
            if eff_toggle and not bool(ctx.strategy_config.allow_galaxy_scan):
                return "Galaxy scans suspended via operator UI."
            if step_idx > 0 and has_pacing:
                wait_jitter = compute_inter_page_wait(
                    ctx,
                    pure_arrows=batch.pure_arrows,
                    sweep_mode=batch.sweep_mode,
                    delay_range=delay_range,
                    lo_d=lo_d,
                    hi_d=hi_d,
                    prev_step_mono=prev_step_mono,
                )
                if wait_jitter > 0.0 and wait_sweep_pacing(
                    ctx, wait_jitter, enforce_scan_toggle=eff_toggle, priority=priority
                ):
                    if ctx.sweep_stop_event.is_set():
                        return "Sweep stopped on shutdown."
            if has_pacing:
                wait_for_xhr_budget(
                    ctx,
                    prev_coords=counters.prev_browser_coords,
                    cur_gal=cur_gal,
                    cur_sys=cur_sys,
                    enforce_scan_toggle=eff_toggle,
                    priority=priority,
                    pure_arrows=batch.pure_arrows,
                    sweep_views_fn=sweep_views_fn,
                )
            prev_step_mono = time.monotonic()
            abort = execute_single_sweep_step(
                ctx,
                intel_sync,
                lifecycle,
                batch,
                counters,
                client_holder=holder,
                step_idx=step_idx,
                cur_gal=cur_gal,
                cur_sys=cur_sys,
                priority=priority,
                is_manual=is_manual,
                enforce_scan_toggle=eff_toggle,
                has_p0_escape_fn=has_p0_escape_fn,
                has_p0_p1_ready_fn=has_p0_p1_ready_fn,
                on_publish_snapshot=on_publish_snapshot,
                record_state_fn=record_state_fn,
            )
            if abort is not None:
                return abort
        return None
    finally:
        holder.close()
