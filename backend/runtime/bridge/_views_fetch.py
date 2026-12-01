"""Live Chrome snapshot fetch helper for `DashboardViewService` (`refresh=True`)."""

from __future__ import annotations

import time

from selenium.common.exceptions import WebDriverException

from backend.core.model import GameState
from backend.core.page_purpose import command_context
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._driver_pool import run_with_pooled_driver_retry
from backend.runtime.bridge._gate_hygiene import (
    consume_post_gate_tick_sync,
    post_gate_sync_scope,
    resolve_dashboard_sync_plan,
)
from backend.runtime.bridge._hostile_watch import read_client_snapshot_flags
from backend.runtime.bridge._intel_messages import extract_client_current_url
from backend.runtime.bridge._lifecycle_gates import (
    can_use_fast_resume_planets_only,
    is_post_gate_fast_resume,
    note_live_state_for_gate_resume,
)
from backend.runtime.bridge._runtime_stats_flush import flush_runtime_stats, page_timing_scope
from backend.runtime.bridge.lifecycle import BridgeLifecycleService
from backend.runtime.bridge.state_cache import StateCacheService
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.browser import is_fatal_driver_error
from backend.session.client import RateLimitError


def read_connection_meta(ctx: BridgeContext) -> tuple[bool, bool, object]:
    """Read `(port_open, in_game, current_url)` flags for `ctx` cleanly."""
    port_open = ctx.is_browser_port_open()
    rate_rem = ctx.page_limiter.rate_limit_remaining()
    cap_blocked = bool(ctx.bot_control.get("captcha_blocked")) or bool(ctx.bot_control.get("login_blocked"))
    in_game = (
        port_open and not cap_blocked and (ctx.last_state is not None or rate_rem > 0.0 or bool(ctx.sweep_in_progress))
    )
    return port_open, in_game, ctx.last_url


def fetch_live_dashboard_snapshot_locked(
    ctx: BridgeContext,
    state_cache: StateCacheService,
    lifecycle: BridgeLifecycleService,
    *,
    sweep_blocking: bool,
) -> tuple[bool, bool, object, bool]:
    """Fetch a live browser snapshot under `ctx.tracked_browser_lock`; return connection state."""
    port_open, in_game, current_url = read_connection_meta(ctx)
    cap_blocked = bool(ctx.bot_control.get("captcha_blocked")) or bool(ctx.bot_control.get("login_blocked"))
    can_probe = port_open and not cap_blocked and not sweep_blocking and ctx.page_limiter.rate_limit_remaining() <= 0.0
    if can_probe and not ctx.browser_restart.in_progress:
        fast_resume = is_post_gate_fast_resume(ctx)
        if fast_resume and ctx.last_state is not None and (time.monotonic() - ctx.last_snapshot_at) <= 60.0:
            return port_open, True, current_url, sweep_blocking
        eff_inc = not (fast_resume and can_use_fast_resume_planets_only(ctx))
        inc_r, inc_s, permit = resolve_dashboard_sync_plan(ctx, fast_resume=fast_resume)
        with command_context("dashboard", overwrite=False), post_gate_sync_scope(permit):

            def _read_browser_once() -> tuple[GameState, bool, bool, object]:
                with ctx.client_factory(ctx.debug_port) as client:
                    snap_read = state_cache.read_snapshot(
                        client,
                        include_buildings=eff_inc,
                        include_research=inc_r,
                        include_shipyard=inc_s,
                        include_home=eff_inc,
                        return_home=False,
                        priority="normal",
                    )
                    obs_a, obs_h = read_client_snapshot_flags(client)
                    cur_u = extract_client_current_url(client)
                    return snap_read, obs_a, obs_h, cur_u

            try:
                with page_timing_scope(ctx):
                    snap, obs_active, obs_home, cur_u = run_with_pooled_driver_retry(
                        ctx, _read_browser_once, retry_enabled=True
                    )
            except RateLimitError as exc:
                ctx.record_server_rate_limit(exc)
                in_game = port_open
            except AntiBotChallengeError as exc:
                lifecycle.record_antibot_pause(exc)
                in_game = False
            except SpaceInvasionAuthError:
                in_game = False
            except WebDriverException as wd_exc:
                if not is_fatal_driver_error(wd_exc):
                    raise
                in_game = False
            else:
                state_cache.record_state(
                    snap,
                    fetched_buildings=eff_inc,
                    fetched_research=inc_r,
                    fetched_shipyard=inc_s,
                    fetched_home=bool(eff_inc and obs_home),
                    observed_active_planet=obs_active,
                )
                with ctx.state_lock:
                    cleared_resume = note_live_state_for_gate_resume(ctx)
                if not fast_resume and permit.active:
                    consume_post_gate_tick_sync(ctx, permit)
                    lifecycle.persist_runtime_state()
                elif cleared_resume:
                    lifecycle.persist_runtime_state()
                ctx.last_url = str(cur_u) if cur_u else None
                current_url, in_game = cur_u, True
            finally:
                flush_runtime_stats(ctx)
    return port_open, in_game, current_url, sweep_blocking
