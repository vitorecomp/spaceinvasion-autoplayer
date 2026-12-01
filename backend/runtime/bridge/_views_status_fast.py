"""Lock-free, zero-DB `/bot_status` assembly from published snapshots plus live in-memory overlays."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
import threading
import time
from weakref import WeakKeyDictionary

from backend.core.catalog.json_sanitize import PreSanitizedJsonDict
from backend.core.config import StrategyConfig
from backend.core.hostile_alerts import pick_escape_destination, plan_ready_escape_targets
from backend.core.model import GameState
from backend.planner.starbase_program import summarize_starbases
from backend.runtime.bridge._advent_state import get_advent_calendar_mem_status, has_advent_mem_status
from backend.runtime.bridge._alien_status import get_alien_mem_status, has_alien_mem_status
from backend.runtime.bridge._browser_restart_status import build_browser_restart_status
from backend.runtime.bridge._christmas_state import get_christmas_event_mem_status, has_christmas_mem_status
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._escape_fuel_runtime import plan_hostile_escape_preview
from backend.runtime.bridge._gate_probation import build_bot_control_probation_fields
from backend.runtime.bridge._helpers import safe_api_int, sanitize_json_dict
from backend.runtime.bridge._hostile_lifecycle import (
    is_enemy_spy_watch_active,
    resolve_seconds_since_last_valid_home_observation,
)
from backend.runtime.bridge._inbox_sweep import get_inbox_sweep_status
from backend.runtime.bridge._lifecycle_gates import sync_gate_resuming_state
from backend.runtime.bridge._planet_switch_hold import build_bot_control_planet_switch_fields
from backend.runtime.bridge._space_pass import get_space_pass_mem_status, has_space_pass_mem_status
from backend.runtime.bridge._sweep_format import sweep_value_decision_for_ctx
from backend.runtime.bridge.merchant_status import get_merchant_mem_status, has_merchant_mem_status
from backend.runtime.bridge.operator_alerts import evaluate_operator_alerts, get_operator_alerts_status
from backend.runtime.bridge.specialization import get_specialization_mem_status
from backend.runtime.bridge.teleporter_status import get_teleporter_mem_status

_EPHEMERAL_BOT_CONTROL_KEYS: tuple[str, ...] = (
    "resuming_from_gate",
    "resuming_started_ts",
    "resuming_until_ts",
    "post_gate_fast_resume_done",
    "login_blocked",
    "login_message",
    "universe_mismatch_blocked",
)
_EPHEMERAL_PLANET_SWITCH_KEYS: tuple[str, ...] = (
    "planet_switch_hold",
    "planet_switch_blocked",
    "planet_switch_hold_until_ts",
    "planet_switch_hold_until_utc_hhmm",
    "planet_switch_hold_remaining_seconds",
    "planet_switch_hold_message",
)

_META_LOCK = threading.Lock()
_BOT_STATUS_PUBLISHED_AT: WeakKeyDictionary[BridgeContext, float] = WeakKeyDictionary()
_BOT_STATUS_MEM_META: WeakKeyDictionary[BridgeContext, tuple[int, float, int]] = WeakKeyDictionary()
_CFG_DICT_CACHE: WeakKeyDictionary[BridgeContext, tuple[StrategyConfig, dict[str, object]]] = WeakKeyDictionary()
_STARBASES_CACHE: WeakKeyDictionary[
    BridgeContext, tuple[GameState | None, StrategyConfig, Mapping[str, object] | None, object]
] = WeakKeyDictionary()


def _active_ai_summary(ctx: BridgeContext) -> Mapping[str, object] | None:
    cached_ai = ctx.active_ai_cache
    raw_sum = cached_ai.get("summary") if isinstance(cached_ai, Mapping) else None
    return raw_sum if isinstance(raw_sum, Mapping) else None


def record_bot_status_mem_build(ctx: BridgeContext, payload: PreSanitizedJsonDict) -> int:
    """Record a fresh `build_bot_control_payload_locked` build with a monotonic sequence number."""
    snap = ctx.snapshot_publisher.current()
    snap_gen = snap.generation if snap is not None else 0
    now_ts = time.time()
    ai_sum = _active_ai_summary(ctx)
    ctx.last_bot_control_payload = payload
    with _META_LOCK:
        prev_meta = _BOT_STATUS_MEM_META.get(ctx)
        next_seq = (prev_meta[0] + 1) if prev_meta is not None else 1
        _BOT_STATUS_MEM_META[ctx] = (next_seq, now_ts, snap_gen)
        if "starbases" in payload:
            _STARBASES_CACHE[ctx] = (ctx.last_state, ctx.strategy_config, ai_sum, payload["starbases"])
        prev_ts = _BOT_STATUS_PUBLISHED_AT.get(ctx)
        if prev_ts is None or now_ts >= prev_ts:
            _BOT_STATUS_PUBLISHED_AT[ctx] = now_ts
        return next_seq


def current_bot_status_seq(ctx: BridgeContext) -> int:
    """Return latest monotonic sequence number recorded for `ctx`'s `bot_control` builds."""
    with _META_LOCK:
        meta = _BOT_STATUS_MEM_META.get(ctx)
        return meta[0] if meta is not None else 0


def note_bot_status_published(ctx: BridgeContext, published_at: float | None = None) -> float:
    """Record UNIX timestamp when `ctx`'s published `/bot_status` snapshot was refreshed."""
    ts = time.time() if published_at is None else float(published_at)
    with _META_LOCK:
        prev = _BOT_STATUS_PUBLISHED_AT.get(ctx)
        if prev is None or ts >= prev:
            _BOT_STATUS_PUBLISHED_AT[ctx] = ts
            return ts
        return prev


def get_bot_status_published_at(ctx: BridgeContext) -> float | None:
    """Return last recorded UNIX publish timestamp for `ctx`'s `/bot_status` cache, if any."""
    with _META_LOCK:
        return _BOT_STATUS_PUBLISHED_AT.get(ctx)


def get_sanitized_strategy_config_dict(ctx: BridgeContext) -> dict[str, object]:
    """Return cached sanitized `asdict(ctx.strategy_config)`, recomputing only on config replacement."""
    cfg = ctx.strategy_config
    with _META_LOCK:
        cached = _CFG_DICT_CACHE.get(ctx)
        if cached is not None and cached[0] is cfg:
            return cached[1]
    clean = sanitize_json_dict(asdict(cfg))
    with _META_LOCK:
        _CFG_DICT_CACHE[ctx] = (cfg, clean)
    return clean


def _fleet_slot_cooldowns(ctx: BridgeContext) -> dict[str, float]:
    from backend.runtime.bridge._views_health import get_fleet_slot_cooldowns_for_ctx

    return get_fleet_slot_cooldowns_for_ctx(ctx)


def has_urgent_p0_escape_for_status(ctx: BridgeContext, manual_queue: object) -> bool:
    """Evaluate `p0_escape_flight_ready` for `/bot_status` in memory (0 DB reads; decisions stay fresh)."""
    if not ctx.strategy_config.allow_fleetsave:
        return False
    st = ctx.last_state
    if st is not None and st.fleet_alerts:
        now = time.time()
        targets, _ = plan_ready_escape_targets(st, now_ts=now, first_seen_map=ctx.hostile_watch_first_rem)
        for planet, _alert, launch_now in targets:
            if not launch_now:
                continue
            other_coords = pick_escape_destination(st, planet, prefer_hub=False)
            if plan_hostile_escape_preview(
                st, planet, ctx.strategy_config, now_ts=now, dest_coords=other_coords
            ).feasible:
                return True
    if isinstance(manual_queue, Sequence) and not isinstance(manual_queue, (str, bytes)):
        for item in manual_queue:
            if (
                isinstance(item, Mapping)
                and str(item.get("priority") or "").strip().upper() == "P0"
                and str(item.get("kind") or "").strip().upper() == "ESCAPE_FLIGHT"
            ):
                return True
    return False


def _metal_production_map(ctx: BridgeContext) -> dict[str, bool]:
    return {
        str(pid): safe_api_int(rates.get("resource2", 100), 100) > 0
        for pid, rates in list(ctx.economy_rates.items())
        if isinstance(rates, Mapping)
    }


def _resolve_published_base(ctx: BridgeContext) -> tuple[Mapping[str, object] | None, float | None, bool]:
    """Return `(base_mapping, published_at, pre_sanitized)` preferring the freshest published snapshot."""
    snap = ctx.snapshot_publisher.current()
    mem_base = ctx.last_bot_control_payload
    with _META_LOCK:
        mem_meta = _BOT_STATUS_MEM_META.get(ctx)
        mem_ts_fallback = _BOT_STATUS_PUBLISHED_AT.get(ctx)
    if snap is not None and snap.bot_control:
        if isinstance(mem_base, Mapping) and mem_meta is not None and mem_meta[0] > snap.bot_control_seq:
            return mem_base, mem_meta[1], isinstance(mem_base, PreSanitizedJsonDict)
        return snap.bot_control, snap.effective_bot_control_published_at, True
    if isinstance(mem_base, Mapping):
        mem_ts = mem_meta[1] if mem_meta is not None else mem_ts_fallback
        return mem_base, mem_ts, isinstance(mem_base, PreSanitizedJsonDict)
    return None, None, False


def _fill_missing_published_sections(ctx: BridgeContext, merged: dict[str, object]) -> None:
    """Keep `starbases` aligned with `(last_state, strategy_config, active_ai)` and backfill missing sections."""
    st = ctx.last_state
    cfg = ctx.strategy_config
    ai_sum = _active_ai_summary(ctx)
    with _META_LOCK:
        cached_sb = _STARBASES_CACHE.get(ctx)
    if cached_sb is not None and cached_sb[0] is st and cached_sb[1] is cfg and cached_sb[2] is ai_sum:
        if "starbases" not in merged:
            merged["starbases"] = cached_sb[3]
    elif "starbases" not in merged or cached_sb is not None:
        sb = sanitize_json_dict({"v": summarize_starbases(st, cfg, ai_planner_summary=ai_sum)})["v"]
        with _META_LOCK:
            _STARBASES_CACHE[ctx] = (st, cfg, ai_sum, sb)
        merged["starbases"] = sb
    for key, fn in (
        ("advent_calendar", get_advent_calendar_mem_status),
        ("christmas_event", get_christmas_event_mem_status),
        ("space_pass_status", get_space_pass_mem_status),
        ("specialization", get_specialization_mem_status),
        ("alien_status", get_alien_mem_status),
        ("merchant_status", get_merchant_mem_status),
        ("teleporter", get_teleporter_mem_status),
    ):
        if key not in merged:
            merged[key] = sanitize_json_dict({"v": fn(ctx)})["v"]


def _build_live_overlay(
    ctx: BridgeContext,
    *,
    is_busy: bool,
    bot_ctrl_snap: Mapping[str, object],
    sw_active: bool,
    sw_blocking: bool,
    base_mq: object,
    published_at: float | None,
) -> dict[str, object]:
    age_s = (
        round(max(0.0, time.time() - published_at), 3) if (published_at is not None and published_at > 0.0) else None
    )
    overlay: dict[str, object] = {
        "ok": True,
        **bot_ctrl_snap,
        "galaxy_sweep_in_progress": sw_active,
        "galaxy_scan_blocking": sw_blocking,
        "browser_restart_in_progress": bool(ctx.browser_restart.in_progress),
        "browser_restart": build_browser_restart_status(ctx, mem_only=True, use_cached_inputs=True),
        "inbox_sweep": get_inbox_sweep_status(ctx, mem_only=True),
        "p0_escape_flight_ready": has_urgent_p0_escape_for_status(ctx, base_mq),
        "enemy_spy_watch_active": bool(is_enemy_spy_watch_active(ctx)),
        "seconds_since_last_valid_home_observation": resolve_seconds_since_last_valid_home_observation(ctx),
        **build_bot_control_probation_fields(ctx, mem_only=True),
        **build_bot_control_planet_switch_fields(ctx),
        "metal_overflow_paused_planets": sorted(int(pid) for pid in list(ctx.metal_overflow_paused_planets)),
        "fleet_slot_cooldowns": _fleet_slot_cooldowns(ctx),
        "economy_sync_timestamps": dict(ctx.economy_sync_timestamps),
        "metal_production_by_planet": _metal_production_map(ctx),
        "sweep_value": sweep_value_decision_for_ctx(ctx, mem_only=True, use_cached_inputs=True, sanitize=False),
        "operator_alerts": get_operator_alerts_status(ctx),
        "novnc_url": ctx.novnc_url,
        "status_snapshot_age_seconds": age_s,
    }
    if has_advent_mem_status(ctx):
        overlay["advent_calendar"] = get_advent_calendar_mem_status(ctx, sanitize=False)
    if has_christmas_mem_status(ctx):
        overlay["christmas_event"] = get_christmas_event_mem_status(ctx, sanitize=False)
    if has_alien_mem_status(ctx):
        overlay["alien_status"] = get_alien_mem_status(ctx)
    if has_merchant_mem_status(ctx):
        overlay["merchant_status"] = get_merchant_mem_status(ctx)
    if has_space_pass_mem_status(ctx):
        overlay["space_pass_status"] = get_space_pass_mem_status(ctx)
    if is_busy:
        overlay["busy"] = True
    return overlay


def assemble_bot_status_fast(
    ctx: BridgeContext,
    *,
    is_busy: bool,
    base: Mapping[str, object] | None,
    published_at: float | None,
    base_pre_sanitized: bool = True,
) -> PreSanitizedJsonDict:
    """Merge already-sanitized published snapshot with exact-once sanitized live in-memory fields."""
    bot_ctrl_snap = dict(ctx.bot_control)
    sw_active = bool(ctx.sweep_in_progress)
    sw_blocking = bool(sw_active and ctx.strategy_config.galaxy_scan_block_other_actions)
    base_mq = base.get("manual_queue") if isinstance(base, Mapping) else None
    live_overlay = _build_live_overlay(
        ctx,
        is_busy=is_busy,
        bot_ctrl_snap=bot_ctrl_snap,
        sw_active=sw_active,
        sw_blocking=sw_blocking,
        base_mq=base_mq,
        published_at=published_at,
    )
    cfg_dict = get_sanitized_strategy_config_dict(ctx)

    if isinstance(base, Mapping):
        clean_overlay = sanitize_json_dict(live_overlay)
        merged = PreSanitizedJsonDict(base if base_pre_sanitized else sanitize_json_dict(base))
        for ek in _EPHEMERAL_BOT_CONTROL_KEYS:
            if ek not in bot_ctrl_snap:
                merged.pop(ek, None)
        for pk in _EPHEMERAL_PLANET_SWITCH_KEYS:
            if pk not in clean_overlay:
                merged.pop(pk, None)
        if not is_busy:
            merged.pop("busy", None)
        merged.update(clean_overlay)
        merged["strategy_config"] = cfg_dict
        raw_sw = merged.get("galaxy_sweep")
        if isinstance(raw_sw, Mapping):
            if (
                bool(raw_sw.get("in_progress")) != sw_active
                or bool(raw_sw.get("blocking_other_actions")) != sw_blocking
            ):
                sw_copy = dict(raw_sw)
                sw_copy["in_progress"] = sw_active
                sw_copy["blocking_other_actions"] = sw_blocking
                merged["galaxy_sweep"] = sw_copy
        else:
            merged["galaxy_sweep"] = {"in_progress": sw_active, "blocking_other_actions": sw_blocking}
        _fill_missing_published_sections(ctx, merged)
        return merged

    cold_payload = sanitize_json_dict(
        {
            **live_overlay,
            "scanned_systems": dict(ctx.scanned_systems),
            "throttle_cooldowns": dict(ctx.throttle_timestamps),
            "manual_queue": [],
            "transmitter_status": dict(ctx.transmitter_state_mem),
            "building_upgrades": dict(ctx.building_upgrade_state_mem),
            "synth_status": dict(ctx.synth_state_mem),
            "advent_calendar": get_advent_calendar_mem_status(ctx, sanitize=False),
            "christmas_event": get_christmas_event_mem_status(ctx, sanitize=False),
            "space_pass_status": get_space_pass_mem_status(ctx),
            "specialization": get_specialization_mem_status(ctx),
            "alien_status": get_alien_mem_status(ctx),
            "merchant_status": get_merchant_mem_status(ctx),
            "teleporter": get_teleporter_mem_status(ctx),
            "galaxy_sweep": {"in_progress": sw_active, "blocking_other_actions": sw_blocking},
        }
    )
    cold_payload["strategy_config"] = cfg_dict
    return PreSanitizedJsonDict(cold_payload)


def build_bot_control_busy_fallback(ctx: BridgeContext) -> PreSanitizedJsonDict:
    """Serve `/bot_status` lock-free from published snapshot/cache with `busy=True`."""
    sync_gate_resuming_state(ctx)
    base, published_at, pre_sanitized = _resolve_published_base(ctx)
    return assemble_bot_status_fast(
        ctx,
        is_busy=True,
        base=base,
        published_at=published_at,
        base_pre_sanitized=pre_sanitized,
    )


def serve_bot_status_fast(
    ctx: BridgeContext,
    build_cold_locked_fn: Callable[[], PreSanitizedJsonDict],
) -> PreSanitizedJsonDict:
    """Serve `/bot_status` lock-free with 0 DB reads from published snapshot + live overlay."""
    evaluate_operator_alerts(ctx)
    sync_gate_resuming_state(ctx)

    state_lock_busy = False
    if not (ctx.lock.locked() or ctx.browser_restart.in_progress):
        if ctx.state_lock.acquire(blocking=False):
            ctx.state_lock.release()
        else:
            state_lock_busy = True
    is_busy = bool(
        ctx.lock.locked() or ctx.browser_restart.in_progress or ctx.inflight_browser_waiters > 0 or state_lock_busy
    )

    base, published_at, pre_sanitized = _resolve_published_base(ctx)
    if base is None and not is_busy:
        if ctx.state_lock.acquire(blocking=False):
            try:
                built = build_cold_locked_fn()
            finally:
                ctx.state_lock.release()
            return built
        is_busy = True

    return assemble_bot_status_fast(
        ctx,
        is_busy=is_busy,
        base=base,
        published_at=published_at,
        base_pre_sanitized=pre_sanitized,
    )


__all__ = [
    "assemble_bot_status_fast",
    "build_bot_control_busy_fallback",
    "current_bot_status_seq",
    "get_bot_status_published_at",
    "get_sanitized_strategy_config_dict",
    "has_urgent_p0_escape_for_status",
    "note_bot_status_published",
    "record_bot_status_mem_build",
    "serve_bot_status_fast",
]
