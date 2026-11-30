"""Lightweight dashboard cache-key and envelope-refresh helpers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict
import json
import time

from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._gate_probation import build_bot_control_probation_fields
from backend.runtime.bridge._helpers import sanitize_finite_json, sanitize_json_dict
from backend.runtime.bridge._helpers_sig import dashboard_state_sig, freeze_sig_tree
from backend.runtime.bridge._views_health import build_dashboard_embedded_health
from backend.runtime.bridge._views_telemetry import count_active_builders
from backend.runtime.bridge.browser_restart import build_browser_restart_status
from backend.runtime.bridge.planet_names import PlanetNameService


def build_fast_dashboard_cache_key(
    ctx: BridgeContext,
    names: PlanetNameService,
    *,
    port_open: bool,
    in_game: bool,
    rate_limited: bool,
) -> tuple[object, ...]:
    """Build a lightweight memoization key for repeated `dashboard(refresh=False)` reads."""
    with ctx.planner_jobs_lock:
        jobs_sig = (
            ctx.ai_planner_job.get("status"),
            ctx.ai_planner_job.get("run_id"),
            ctx.config_opt_job.get("status"),
            ctx.config_opt_job.get("run_id"),
        )
    now_mono, now_wall = time.monotonic(), time.time()
    return (
        ctx.db_total_changes_token(),
        dashboard_state_sig(ctx.last_state, ctx.last_state, ctx.rank_samples),
        freeze_sig_tree(asdict(ctx.strategy_config)),
        tuple(sorted(names.get_custom_planet_names_locked().items())),
        freeze_sig_tree(dict(ctx.bot_control)),
        bool(ctx.sweep_in_progress),
        port_open,
        in_game,
        rate_limited,
        ctx.last_url,
        ctx.dash_cache_state_ref is not None,
        int(now_wall // 3600),
        jobs_sig,
        len(ctx.scanned_systems),
        sum(1 for ts in list(ctx.fleet_slot_cooldown_until.values()) if ts > now_mono),
        sum(1 for u, _ in list(ctx.target_blocks.values()) if u > now_wall),
        len(ctx.metal_overflow_paused_planets),
        freeze_sig_tree(ctx.game_statistics_mem),
        bool(ctx.browser_restart.in_progress),
        ctx.browser_restart.last_attempt_ts,
        ctx.browser_restart.last_standing_save_launch_ts,
    )


def refresh_cached_dashboard_envelope(
    ctx: BridgeContext, cached_json: str, *, port_open: bool, in_game: bool
) -> dict[str, object]:
    """Return a fresh mutation-isolated copy of a memoized dashboard payload with live health/clock fields."""
    loaded = json.loads(cached_json)
    out: dict[str, object] = dict(loaded) if isinstance(loaded, Mapping) else {}
    out["health"] = sanitize_json_dict(
        build_dashboard_embedded_health(ctx, port_open=port_open, in_game=in_game, current_url=ctx.last_url)
    )
    out["bot_control"] = sanitize_finite_json({**dict(ctx.bot_control), **build_bot_control_probation_fields(ctx)})
    out["browser_restart"] = sanitize_finite_json(
        build_browser_restart_status(ctx, mem_only=bool(ctx.lock.locked()), latch_if_blocked=False)
    )
    if isinstance((raw_prod := out.get("current_hourly_production")), Mapping):
        now_ts = time.time()
        prod = dict(raw_prod)
        prod["minute_bucket"] = int(now_ts // 60) * 60
        prod["recorded_at"] = round(now_ts, 3)
        prod["active_builders"] = count_active_builders(ctx.last_state, now_ts=now_ts)
        out["current_hourly_production"] = prod
    ctx.last_dashboard_payload = out
    return out
