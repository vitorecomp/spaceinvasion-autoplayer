"""Clock-bounded hold expiry discovery and stale-plan overlay helpers for published snapshots."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import time

from backend.core.quiet_hours import seconds_until_quiet_window_ends
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._gate_probation import get_ctx_gate_probation_status
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_float
from backend.runtime.bridge._planet_switch_hold_state import active_hold_payload
from backend.runtime.bridge._snapshot_rebuilder import arm_hold_expiry_timer, get_last_full_publish_wall
from backend.runtime.bridge._views_assembly import build_busy_dashboard_overlay
from backend.runtime.bridge.snapshot import PublishedBridgeSnapshot, build_dashboard_delta_response


def compute_earliest_hold_expiry_ts(
    ctx: BridgeContext,
    *,
    now_ts: float | None = None,
    now_mono: float | None = None,
) -> float | None:
    """Return the earliest future UNIX expiry timestamp across active clock-bounded plan holds."""
    eff_now = time.time() if now_ts is None else float(now_ts)
    eff_mono = time.monotonic() if now_mono is None else float(now_mono)
    expiries: list[float] = []

    try:
        prob = get_ctx_gate_probation_status(ctx, now_ts=eff_now, mem_only=True)
        for cand in (prob.until_ts, prob.boot_until_ts):
            if cand is not None and float(cand) > eff_now:
                expiries.append(float(cand))
    except BRIDGE_RUNTIME_ERRORS:
        pass

    try:
        qh_rem = seconds_until_quiet_window_ends(ctx.strategy_config.operator_quiet_hours_utc, now_ts=eff_now)
        if qh_rem is not None and qh_rem > 0.0:
            expiries.append(eff_now + float(qh_rem))
    except BRIDGE_RUNTIME_ERRORS:
        pass

    try:
        psh = active_hold_payload(ctx, now_ts=eff_now)
        if isinstance(psh, Mapping):
            psh_until = safe_api_float(psh.get("until_ts"), 0.0)
            if psh_until > eff_now:
                expiries.append(psh_until)
    except BRIDGE_RUNTIME_ERRORS:
        pass

    try:
        with ctx.state_lock:
            cd_vals = list(ctx.fleet_slot_cooldown_until.values())
        for until_m in cd_vals:
            rem_m = safe_api_float(until_m, 0.0) - eff_mono
            if rem_m > 0.0:
                expiries.append(eff_now + rem_m)
    except BRIDGE_RUNTIME_ERRORS:
        pass

    try:
        rl_rem = float(ctx.rate_limit_remaining())
        if rl_rem > 0.0:
            expiries.append(eff_now + rl_rem)
    except BRIDGE_RUNTIME_ERRORS:
        pass

    return min(expiries) if expiries else None


def resolve_published_plan_age_seconds(
    ctx: BridgeContext,
    snap: PublishedBridgeSnapshot,
    *,
    now_ts: float | None = None,
) -> float:
    """Return non-negative wall-clock age in seconds of the last full published plan snapshot."""
    eff_now = time.time() if now_ts is None else float(now_ts)
    full_pub_wall = get_last_full_publish_wall(ctx)
    ref_ts = full_pub_wall if full_pub_wall > 0.0 else float(snap.published_at)
    return round(max(0.0, eff_now - ref_ts), 1)


def annotate_stale_plan_payload(
    ctx: BridgeContext,
    payload: Mapping[str, object],
    snap: PublishedBridgeSnapshot,
    *,
    now_ts: float | None = None,
) -> dict[str, object]:
    """Return a shallow copy of `payload` annotated with `plan_stale=True` and `plan_age_seconds`."""
    return {
        **dict(payload),
        "plan_stale": True,
        "plan_age_seconds": resolve_published_plan_age_seconds(ctx, snap, now_ts=now_ts),
    }


def arm_ctx_hold_expiry_timer(
    ctx: BridgeContext,
    *,
    on_expiry: Callable[[], object],
    now_ts: float | None = None,
) -> float | None:
    """Arm the per-bridge snapshot hold-expiry timer for the earliest active clock-bounded hold."""
    eff_now = time.time() if now_ts is None else float(now_ts)
    expiry_ts = compute_earliest_hold_expiry_ts(ctx, now_ts=eff_now)
    return arm_hold_expiry_timer(ctx, expiry_wall_ts=expiry_ts, on_expiry=on_expiry, now_ts=eff_now)


def serve_cached_dashboard_if_ready(
    ctx: BridgeContext,
    snap: PublishedBridgeSnapshot | None,
    *,
    is_dirty_fn: Callable[[], bool],
    schedule_rebuild_fn: Callable[[], bool],
    busy_fallback_fn: Callable[[], dict[str, object]],
    wrap_clean_fn: Callable[[PublishedBridgeSnapshot, Mapping[str, object] | None], dict[str, object]],
) -> dict[str, object] | None:
    """Serve busy or cached dashboard snapshot (annotating `plan_stale` if dirty), or None on cold miss."""
    if ctx.lock.locked() or ctx.browser_restart.in_progress or ctx.inflight_browser_waiters > 0:
        dirty_now = snap is not None and is_dirty_fn()
        if dirty_now:
            schedule_rebuild_fn()
        out_busy = busy_fallback_fn()
        return annotate_stale_plan_payload(ctx, out_busy, snap) if (dirty_now and snap is not None) else out_busy
    if snap is not None:
        if is_dirty_fn():
            schedule_rebuild_fn()
            extra: dict[str, object] = {
                "plan_stale": True,
                "plan_age_seconds": resolve_published_plan_age_seconds(ctx, snap),
            }
            return wrap_clean_fn(snap, extra)
        return wrap_clean_fn(snap, None)
    return None


def resolve_busy_dashboard_fallback(
    ctx: BridgeContext,
    cold_build_fn: Callable[[], dict[str, object]],
) -> dict[str, object]:
    """Return lock-free busy `/dashboard` overlay when published, else mark a cold fallback busy."""
    snap = ctx.snapshot_publisher.current()
    base = snap.full_payload if snap is not None else ctx.last_dashboard_payload
    if isinstance(base, Mapping):
        return build_busy_dashboard_overlay(ctx, base)
    cold_res = cold_build_fn()
    cold_res["busy"] = True
    return cold_res


def serve_dashboard_delta_with_staleness(
    ctx: BridgeContext,
    *,
    is_dirty_fn: Callable[[], bool],
    schedule_rebuild_fn: Callable[[], bool],
    publish_fn: Callable[[], PublishedBridgeSnapshot],
    client_section_versions: Mapping[str, str] | None = None,
    since_minute_bucket: int | None = None,
    since_loot_hour: int | None = None,
) -> dict[str, object]:
    """Serve versioned dashboard delta lock-free, annotating `plan_stale` if rebuilding from dirty."""
    snap = ctx.snapshot_publisher.current()
    dirty_now = snap is not None and is_dirty_fn()
    if snap is None:
        snap = publish_fn()
    elif dirty_now:
        schedule_rebuild_fn()
    res = build_dashboard_delta_response(
        snap,
        client_section_versions=client_section_versions,
        since_minute_bucket=since_minute_bucket,
        since_loot_hour=since_loot_hour,
    )
    return annotate_stale_plan_payload(ctx, res, snap) if dirty_now else res


__all__ = [
    "annotate_stale_plan_payload",
    "arm_ctx_hold_expiry_timer",
    "compute_earliest_hold_expiry_ts",
    "resolve_busy_dashboard_fallback",
    "resolve_published_plan_age_seconds",
    "serve_cached_dashboard_if_ready",
    "serve_dashboard_delta_with_staleness",
]
