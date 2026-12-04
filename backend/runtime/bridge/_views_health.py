"""Lock-free `/health` and `/bot_status` payload builders and `ViewHooks` contract."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
import math
import time

from selenium.common.exceptions import WebDriverException

from backend.core.catalog.json_sanitize import PreSanitizedJsonDict
from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlannedAction
from backend.core.page_purpose import command_context
from backend.planner.starbase_program import summarize_starbases
from backend.runtime.bridge._advent_state import get_advent_calendar_status
from backend.runtime.bridge._alien_status import get_alien_status
from backend.runtime.bridge._christmas_state import get_christmas_event_status
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._driver_pool import run_with_pooled_driver_retry
from backend.runtime.bridge._gate_probation import build_bot_control_probation_fields
from backend.runtime.bridge._gold_shop_state import get_gold_shop_status
from backend.runtime.bridge._helpers import safe_api_int, sanitize_json_dict
from backend.runtime.bridge._hostile_lifecycle import (
    is_enemy_spy_watch_active,
    resolve_seconds_since_last_valid_home_observation,
)
from backend.runtime.bridge._inbox_sweep import get_inbox_sweep_status
from backend.runtime.bridge._intel_messages import extract_client_current_url
from backend.runtime.bridge._intel_sectors import get_scanned_systems_for_ctx
from backend.runtime.bridge._lifecycle_gates import sync_gate_resuming_state
from backend.runtime.bridge._planet_switch_hold import build_bot_control_planet_switch_fields
from backend.runtime.bridge._runtime_stats_flush import flush_runtime_stats, page_timing_scope
from backend.runtime.bridge._space_pass import get_space_pass_status
from backend.runtime.bridge._sweep_format import sweep_value_decision_for_ctx
from backend.runtime.bridge._sweep_smart import has_urgent_p0_escape_flight_for_ctx
from backend.runtime.bridge._views_status_fast import (
    build_bot_control_busy_fallback as build_bot_control_busy_fallback,
)
from backend.runtime.bridge._views_status_fast import record_bot_status_mem_build
from backend.runtime.bridge.browser_restart import build_browser_restart_status
from backend.runtime.bridge.lifecycle import BridgeLifecycleService
from backend.runtime.bridge.merchant_status import get_merchant_public_status
from backend.runtime.bridge.operator_alerts import get_operator_alerts_status
from backend.runtime.bridge.specialization import get_specialization_planner_status
from backend.runtime.bridge.teleporter_status import get_teleporter_status
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.browser import is_fatal_driver_error
from backend.session.client import RateLimitError
from backend.session.client._protocols import invalidate_client_shell_cache


@dataclass
class ViewHooks:
    """Explicit collaborator callbacks bound into `DashboardViewService`."""

    on_plan_with_summary: Callable[..., tuple[list[PlannedAction], dict[str, object] | None]] | None = None
    on_serialize_action: Callable[..., dict[str, object]] | None = None
    on_get_co_building_goals: Callable[[], dict[str, object] | None] | None = None
    on_get_active_ai_planner: Callable[[], dict[str, object] | None] | None = None
    on_evaluate_ai_gate: Callable[..., dict[str, object]] | None = None
    on_get_planner_jobs_status: Callable[..., dict[str, object]] | None = None
    on_get_transmitter_status: Callable[[], dict[str, object]] | None = None
    on_get_building_upgrade_status: Callable[[], dict[str, object]] | None = None
    on_get_game_statistics: Callable[[], dict[str, object] | None] | None = None
    on_get_synth_status: Callable[[], dict[str, object]] | None = None
    on_get_galaxy_sweep_state: Callable[[], dict[str, object]] | None = None
    on_is_galaxy_scan_blocking: Callable[[], bool] | None = None
    on_has_urgent_p0_escape: Callable[[], tuple[bool, str]] | None = None
    on_get_scanned_systems: Callable[[], dict[str, float]] | None = None
    on_get_throttle_cooldowns: Callable[[], dict[int, float]] | None = None
    on_get_furnace_toggles_24h: Callable[[], dict[int, int]] | None = None
    on_get_fleet_slot_cooldowns: Callable[[], dict[str, float]] | None = None
    on_get_hourly_production_history: Callable[..., list[dict[str, object]]] | None = None
    on_get_loot_recycle_hourly: Callable[..., dict[str, object]] | None = None
    on_build_building_resource_requests: (
        Callable[[GameState | None, list[PlannedAction], Mapping[int, dict[str, object]]], list[dict[str, object]]]
        | None
    ) = None
    on_attach_raid_stats: Callable[[GameState], GameState] | None = None
    on_get_raid_stats_cached: Callable[..., dict[str, object]] | None = None
    on_record_hourly_production: Callable[[GameState], dict[str, object]] | None = None
    on_maybe_trigger_ai_drift_replan: Callable[[], str | None] | None = None


def _remaining_hourly_actions(ctx: BridgeContext) -> int:
    try:
        return int(ctx.live_executor.remaining_hourly_budget())
    except AttributeError:
        return safe_api_int(ctx.strategy_config.max_actions_per_hour, 60)


def get_fleet_slot_cooldowns_for_ctx(ctx: BridgeContext) -> dict[str, float]:
    """Return active per-planet fleet slot cooldowns in seconds and prune expired entries."""
    now_m = time.monotonic()
    active: dict[str, float] = {}
    expired: list[int] = []
    for pid, until_m in list(ctx.fleet_slot_cooldown_until.items()):
        if not isinstance(until_m, (int, float)) or not math.isfinite(until_m):
            expired.append(pid)
            continue
        rem = float(until_m) - now_m
        if rem > 0.0:
            active[str(int(pid))] = round(rem, 2)
        else:
            expired.append(pid)
    for pid in expired:
        ctx.fleet_slot_cooldown_until.pop(pid, None)
    return active


def _base_health_fields(
    ctx: BridgeContext,
    *,
    port_open: bool,
    in_game: bool,
    rate_rem: float,
    current_url: object,
    sweep_active: bool,
    bot_control: dict[str, object],
    db_backend: Mapping[str, object] | None = None,
) -> dict[str, object]:
    return {
        "ok": port_open,
        "debug_host": ctx.debug_host,
        "debug_port": ctx.debug_port,
        "debug_port_open": port_open,
        "novnc_url": ctx.novnc_url,
        "in_game": in_game,
        "rate_limited": rate_rem > 0.0,
        "retry_after": round(rate_rem, 1),
        "page_views_last_60s": ctx.page_limiter.views_last_60s(),
        "page_view_limit_per_minute": ctx.page_limiter.max_views_per_minute,
        "rate_limit_hits": ctx.page_limiter.rate_limit_hits,
        "url": current_url if current_url else None,
        "action_batch_interval_seconds": ctx.strategy_config.action_batch_interval_seconds,
        "remaining_hourly_actions": _remaining_hourly_actions(ctx),
        "galaxy_sweep_in_progress": sweep_active,
        "bot_control": bot_control,
        "db_backend": dict(db_backend)
        if isinstance(db_backend, Mapping)
        else ctx.build_db_backend_status(include_ping=False),
    }


def build_health_payload_lock_free(
    ctx: BridgeContext,
    *,
    include_busy_if_locked: bool = True,
) -> PreSanitizedJsonDict:
    """Build `/health` lock-free matching `140_get_health.json` keys without acquiring `ctx.lock`."""
    sync_gate_resuming_state(ctx)
    snap = ctx.snapshot_publisher.current()
    busy = bool(ctx.lock.locked() or ctx.inflight_browser_waiters > 0)
    port_open = ctx.is_browser_port_open()
    rate_rem = ctx.page_limiter.rate_limit_remaining()
    bot_ctrl_snap = dict(ctx.bot_control)
    cap_blocked = bool(bot_ctrl_snap.get("captcha_blocked")) or bool(bot_ctrl_snap.get("login_blocked"))
    sweep_active = bool(ctx.sweep_in_progress)
    snap_in_game = bool(snap.health.get("in_game", False)) if snap is not None else False
    in_game = (
        port_open and not cap_blocked and (ctx.last_state is not None or rate_rem > 0.0 or sweep_active or snap_in_game)
    )
    current_url: object = ctx.last_url or (snap.health.get("url") if snap is not None else None)
    snap_db_backend = snap.health.get("db_backend") if snap is not None else None
    payload = _base_health_fields(
        ctx,
        port_open=port_open,
        in_game=in_game,
        rate_rem=rate_rem,
        current_url=current_url,
        sweep_active=sweep_active,
        bot_control=bot_ctrl_snap,
        db_backend=snap_db_backend if isinstance(snap_db_backend, Mapping) else None,
    )
    payload["browser_restart_in_progress"] = bool(ctx.browser_restart.in_progress)
    if include_busy_if_locked and (busy or ctx.browser_restart.in_progress):
        payload["busy"] = True
    return PreSanitizedJsonDict(sanitize_json_dict(payload))


def probe_health_with_client_locked(
    ctx: BridgeContext,
    lifecycle: BridgeLifecycleService,
) -> tuple[PreSanitizedJsonDict, bool]:
    """Probe Chrome `ensure_in_game()` under `ctx.lock` when idle and build `/health` payload."""
    sync_gate_resuming_state(ctx)
    port_open = ctx.is_browser_port_open()
    rate_rem = ctx.page_limiter.rate_limit_remaining()
    cap_blocked = bool(ctx.bot_control.get("captcha_blocked")) or bool(ctx.bot_control.get("login_blocked"))
    sweep_active = bool(ctx.sweep_in_progress)
    in_game = False
    antibot_hit = False
    current_url: object = ctx.last_url
    if port_open:
        if cap_blocked:
            in_game = False
        elif rate_rem > 0.0 or sweep_active:
            in_game = True
        else:

            def _probe_health() -> tuple[bool, object]:
                with ctx.client_factory(ctx.debug_port) as client:
                    invalidate_client_shell_cache(client)
                    client.ensure_in_game()
                    url_now = extract_client_current_url(client)
                    if url_now:
                        ctx.last_url = url_now
                        return True, url_now
                    return True, current_url

            with command_context("health", overwrite=False):
                try:
                    with page_timing_scope(ctx):
                        in_game, current_url = run_with_pooled_driver_retry(ctx, _probe_health, retry_enabled=True)
                except RateLimitError as exc:
                    ctx.record_server_rate_limit(exc)
                    in_game = True
                except AntiBotChallengeError as exc:
                    lifecycle.record_antibot_pause(exc)
                    in_game = False
                    antibot_hit = True
                except SpaceInvasionAuthError:
                    in_game = False
                except WebDriverException as wd_exc:
                    if not is_fatal_driver_error(wd_exc):
                        raise
                    in_game = False
                finally:
                    flush_runtime_stats(ctx)
    payload = _base_health_fields(
        ctx,
        port_open=port_open,
        in_game=in_game,
        rate_rem=ctx.page_limiter.rate_limit_remaining(),
        current_url=current_url,
        sweep_active=sweep_active,
        bot_control=dict(ctx.bot_control),
    )
    return PreSanitizedJsonDict(sanitize_json_dict(payload)), antibot_hit


def build_dashboard_embedded_health(
    ctx: BridgeContext,
    *,
    port_open: bool,
    in_game: bool,
    current_url: object,
) -> dict[str, object]:
    """Build the 13-key embedded `health` dict matching `141_get_dashboard.json`."""
    rate_rem = ctx.page_limiter.rate_limit_remaining()
    return {
        "ok": port_open,
        "debug_port": ctx.debug_port,
        "debug_port_open": port_open,
        "in_game": in_game,
        "rate_limited": rate_rem > 0.0,
        "retry_after": round(rate_rem, 1),
        "page_views_last_60s": ctx.page_limiter.views_last_60s(),
        "page_view_limit_per_minute": ctx.page_limiter.max_views_per_minute,
        "rate_limit_hits": ctx.page_limiter.rate_limit_hits,
        "url": current_url if current_url else None,
        "novnc_url": ctx.novnc_url,
        "action_batch_interval_seconds": ctx.strategy_config.action_batch_interval_seconds,
        "remaining_hourly_actions": _remaining_hourly_actions(ctx),
    }


def _resolve_sweep_blocking(ctx: BridgeContext, hooks: ViewHooks) -> bool:
    if hooks.on_is_galaxy_scan_blocking is not None:
        return bool(hooks.on_is_galaxy_scan_blocking())
    return bool(ctx.sweep_in_progress and ctx.strategy_config.galaxy_scan_block_other_actions)


def _resolve_throttle_cooldowns(ctx: BridgeContext, hooks: ViewHooks) -> dict[int, float]:
    if hooks.on_get_throttle_cooldowns is not None:
        return hooks.on_get_throttle_cooldowns()
    if ctx.db is not None:
        return dict(ctx.db.get_last_throttle_timestamps())
    return dict(ctx.throttle_timestamps)


def _or_call[T](hook: Callable[[], T] | None, fallback: Callable[[], T]) -> T:
    return hook() if hook is not None else fallback()


def _hook_dict(hook: Callable[[], dict[str, object]] | None, fallback: Mapping[str, object]) -> dict[str, object]:
    return hook() if hook is not None else dict(fallback)


def build_bot_control_payload_locked(
    ctx: BridgeContext,
    hooks: ViewHooks,
    *,
    latch_if_blocked: bool = False,
) -> PreSanitizedJsonDict:
    """Build the complete `/bot_status` payload under `ctx.state_lock` (never `ctx.lock`)."""
    sync_gate_resuming_state(ctx)
    metal_prod = {
        str(pid): safe_api_int(rates.get("resource2", 100), 100) > 0
        for pid, rates in list(ctx.economy_rates.items())
        if isinstance(rates, Mapping)
    }
    p0_ready, _ = _or_call(hooks.on_has_urgent_p0_escape, lambda: has_urgent_p0_escape_flight_for_ctx(ctx))
    scanned_sys = _or_call(hooks.on_get_scanned_systems, lambda: get_scanned_systems_for_ctx(ctx))
    fleet_cds = _or_call(hooks.on_get_fleet_slot_cooldowns, lambda: get_fleet_slot_cooldowns_for_ctx(ctx))
    tm_status = _hook_dict(hooks.on_get_transmitter_status, ctx.transmitter_state_mem)
    bu_status = _hook_dict(hooks.on_get_building_upgrade_status, ctx.building_upgrade_state_mem)
    synth_status = _hook_dict(hooks.on_get_synth_status, ctx.synth_state_mem)
    sw_state = _hook_dict(hooks.on_get_galaxy_sweep_state, ctx.galaxy_sweep_mem)
    manual_queue = ctx.db.get_manual_queue(status="pending", limit=200) if ctx.db is not None else []
    ai_rec = hooks.on_get_active_ai_planner() if hooks.on_get_active_ai_planner is not None else ctx.active_ai_cache
    raw_ai_sum = ai_rec.get("summary") if isinstance(ai_rec, Mapping) else None
    ai_sum = raw_ai_sum if isinstance(raw_ai_sum, Mapping) else None
    payload = PreSanitizedJsonDict(
        sanitize_json_dict(
            {
                "ok": True,
                **dict(ctx.bot_control),
                "galaxy_sweep_in_progress": bool(ctx.sweep_in_progress),
                "galaxy_scan_blocking": _resolve_sweep_blocking(ctx, hooks),
                "browser_restart_in_progress": bool(ctx.browser_restart.in_progress),
                "browser_restart": build_browser_restart_status(ctx, latch_if_blocked=latch_if_blocked),
                "inbox_sweep": get_inbox_sweep_status(ctx),
                "advent_calendar": get_advent_calendar_status(ctx),
                "christmas_event": get_christmas_event_status(ctx),
                "gold_shop": get_gold_shop_status(ctx),
                "p0_escape_flight_ready": bool(p0_ready),
                "enemy_spy_watch_active": bool(is_enemy_spy_watch_active(ctx)),
                "seconds_since_last_valid_home_observation": resolve_seconds_since_last_valid_home_observation(ctx),
                **build_bot_control_probation_fields(ctx),
                **build_bot_control_planet_switch_fields(ctx),
                "scanned_systems": scanned_sys,
                "throttle_cooldowns": _resolve_throttle_cooldowns(ctx, hooks),
                "metal_overflow_paused_planets": sorted(int(pid) for pid in list(ctx.metal_overflow_paused_planets)),
                "fleet_slot_cooldowns": fleet_cds,
                "economy_sync_timestamps": dict(ctx.economy_sync_timestamps),
                "metal_production_by_planet": metal_prod,
                "manual_queue": manual_queue,
                "transmitter_status": tm_status,
                "building_upgrades": bu_status,
                "synth_status": synth_status,
                "space_pass_status": get_space_pass_status(ctx),
                "specialization": get_specialization_planner_status(ctx),
                "galaxy_sweep": sw_state,
                "sweep_value": sweep_value_decision_for_ctx(ctx, sanitize=False),
                "starbases": summarize_starbases(ctx.last_state, ctx.strategy_config, ai_planner_summary=ai_sum),
                "alien_status": get_alien_status(ctx),
                "merchant_status": get_merchant_public_status(ctx),
                "teleporter": get_teleporter_status(ctx),
                "operator_alerts": get_operator_alerts_status(ctx),
                "novnc_url": ctx.novnc_url,
                "strategy_config": asdict(ctx.strategy_config),
                "status_snapshot_age_seconds": 0.0,
            }
        )
    )
    record_bot_status_mem_build(ctx, payload)
    return payload


def build_bot_status_poll_payload_locked(ctx: BridgeContext, hooks: ViewHooks) -> PreSanitizedJsonDict:
    """Build cold `/bot_status` poll payload under `ctx.state_lock` with hold latching enabled."""
    return build_bot_control_payload_locked(ctx, hooks, latch_if_blocked=True)


def default_evaluate_ai_gate(ctx: BridgeContext, state: GameState | None, cfg: StrategyConfig) -> dict[str, object]:
    """Fallback AI planner gate evaluation matching `evaluate_ai_planner_gate`."""
    from backend.runtime.bridge._planner_jobs_telemetry import evaluate_ai_planner_gate

    return evaluate_ai_planner_gate(ctx, state, cfg=cfg)
