"""Pure formatting, coverage summary, and inter-page pacing helpers for galaxy sweeps."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import random
import re
import threading
import time
from weakref import WeakKeyDictionary

from backend.combat.sweep_value import (
    AUTO_SWEEP_GATE_VIEW_BRAKE,
    RUBBLE_OFF_MIN_AGE_MINUTES,
    SWEEP_DEBRIS_BACKLOG_MAX_AGE_SECONDS,
    evaluate_debris_backlog_coverage,
    evaluate_sweep_age_floor,
)
from backend.core.config import StrategyConfig
from backend.core.page_cost import should_defer_sweep_by_view_price
from backend.core.quiet_hours import is_quiet_hours_utc
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._gate_hygiene import post_gate_sweep_cooldown_remaining
from backend.runtime.bridge._gate_page_floor import resolve_galaxy_views_since_gate
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_float, safe_api_int, sanitize_json_dict
from backend.runtime.bridge._intel_sectors import owned_sweep_galaxies_for_ctx
from backend.runtime.bridge._lifecycle_gates import get_last_gate_cleared_ts

_GAL_SYS_RE = re.compile(r"(\d{1,2})\s*:\s*(\d{1,3})", re.ASCII)
_SWEEP_VALUE_TTL_SECONDS: float = 15.0
_BACKLOG_CACHE_LOCK = threading.Lock()
_SWEEP_BACKLOG_CACHE: WeakKeyDictionary[
    BridgeContext, tuple[tuple[object, ...], dict[str, dict[str, int]], dict[str, object]]
] = WeakKeyDictionary()
_SWEEP_VALUE_CACHE_LOCK = threading.Lock()
_SWEEP_VALUE_CACHE: WeakKeyDictionary[
    BridgeContext,
    tuple[tuple[object, ...], StrategyConfig, dict[str, dict[str, int]], float, float, dict[str, object]],
] = WeakKeyDictionary()


def invalidate_sweep_value_cache(ctx: BridgeContext) -> None:
    """Clear the short-TTL cached `sweep-value` decision for `ctx` (e.g. after sweep progress)."""
    with _SWEEP_VALUE_CACHE_LOCK:
        _SWEEP_VALUE_CACHE.pop(ctx, None)


def _copy_debris_map(deb_map: Mapping[str, Mapping[str, int]]) -> dict[str, dict[str, int]]:
    return {str(k): dict(v) for k, v in deb_map.items() if isinstance(v, Mapping)}


def count_scanned_in_galaxy(scanned_sys: Mapping[str, float], gal: int, *, max_g: int) -> tuple[int, int]:
    """Return `(home_galaxy_scanned, universe_scanned)` distinct sector counts."""
    gal_set: set[int] = set()
    uni_set: set[tuple[int, int]] = set()
    for raw_k, raw_v in scanned_sys.items():
        if safe_api_float(raw_v, 0.0) <= 0.0:
            continue
        match = _GAL_SYS_RE.search(str(raw_k))
        if not match:
            continue
        gi, si = int(match.group(1)), int(match.group(2))
        if 1 <= gi <= max_g and 1 <= si <= 400:
            uni_set.add((gi, si))
            if gi == gal:
                gal_set.add(si)
    return len(gal_set), len(uni_set)


def make_sample_targets(targets: Sequence[tuple[int, int]], phase: str, reason: str) -> list[dict[str, object]]:
    """Build up to 5 UI preview rows for a mode sweep target list."""
    return [
        {
            "sector": f"{g:02d}:{s:03d}",
            "galaxy": g,
            "system": s,
            "phase": phase,
            "score": 0.0,
            "distance": 0,
            "direct_raid_count": 0,
            "owner_affinity_raid_count": 0,
            "reason": reason,
        }
        for g, s in targets[:5]
    ]


def make_coverage_plan(
    *,
    phase: str,
    galaxies: list[int],
    home_exp: int,
    uni_exp: int,
    uni_tot: int,
    exp_cnt: int,
    ref_cnt: int,
    samples: list[dict[str, object]],
) -> dict[str, object]:
    """Assemble standard coverage summary dict for `home` or `universe` sweep plans."""
    return {
        "phase": phase,
        "scan_phase": phase,
        "galaxies": galaxies,
        "explored_systems": home_exp,
        "unscanned_systems": max(0, 400 - home_exp),
        "total_systems": 400,
        "coverage_pct": round((home_exp / 400.0) * 100.0, 2),
        "universe_explored_systems": uni_exp,
        "universe_total_systems": uni_tot,
        "universe_coverage_pct": round(min(100.0, (uni_exp / uni_tot) * 100.0), 2),
        "exploratory_count": exp_cnt,
        "refresh_count": ref_cnt,
        "sample_targets": samples,
    }


def sweep_skip_payload(dry_run: bool, message: str, sw: dict[str, object], **extra: object) -> dict[str, object]:
    """Build standardized non-executed `galaxy_sweep` skip response."""
    return sanitize_json_dict(
        {
            "ok": True,
            "command": "galaxy_sweep",
            "executed": False,
            "dry_run": dry_run,
            "message": message,
            "galaxy_sweep": sw,
            **extra,
        }
    )


def compute_inter_page_wait(
    ctx: BridgeContext,
    *,
    pure_arrows: bool,
    sweep_mode: str,
    delay_range: tuple[float, float] | None,
    lo_d: float,
    hi_d: float,
    prev_step_mono: float | None,
) -> float:
    """Compute human-like inter-page pacing delay for a galaxy sweep step."""
    if delay_range is not None:
        return random.uniform(lo_d, hi_d)
    if pure_arrows or sweep_mode == "home":
        min_d = max(0.0, min(60.0, safe_api_float(ctx.strategy_config.home_galaxy_min_page_delay_seconds, 0.15)))
        elapsed = (time.monotonic() - prev_step_mono) if prev_step_mono is not None else min_d
        return max(0.0, min_d - elapsed)
    base_d = max(0.2, min(60.0, safe_api_float(ctx.strategy_config.galaxy_scan_click_delay_seconds, 1.5)))
    jit = max(0.0, min(30.0, safe_api_float(ctx.strategy_config.galaxy_scan_click_jitter_seconds, 0.6)))
    return max(0.2, base_d + (random.uniform(-jit, jit) if jit > 0.0 else 0.0))


def sweep_view_price_source(ctx: BridgeContext) -> object | None:
    """Return `BridgeContext` state (when carrying `raid_stats`) or cached `raid_stats_cache`."""
    if ctx.last_state is not None and isinstance(ctx.last_state.raid_stats, Mapping) and ctx.last_state.raid_stats:
        return ctx.last_state
    if isinstance(ctx.raid_stats_cache, Mapping) and ctx.raid_stats_cache:
        return ctx.raid_stats_cache
    return ctx.last_state


def base_galaxy_block_max_age_minutes(ctx: BridgeContext, default_minutes: int = RUBBLE_OFF_MIN_AGE_MINUTES) -> int:
    """Return effective self-tuning base floor in minutes (`4320` RubbleOFF, `720` RubbleON)."""
    _ = default_minutes
    info = evaluate_sweep_age_floor(sweep_view_price_source(ctx), ctx.strategy_config)
    return max(60, safe_api_int(info.get("floor_minutes"), RUBBLE_OFF_MIN_AGE_MINUTES))


def scaled_sweep_max_age_seconds(
    ctx: BridgeContext,
    *,
    default_minutes: int = RUBBLE_OFF_MIN_AGE_MINUTES,
    now_ts: float | None = None,
) -> float:
    """Return effective sweep staleness threshold in seconds from Rubblefields state & `view_price_res(h)`."""
    _ = default_minutes
    info = evaluate_sweep_age_floor(sweep_view_price_source(ctx), ctx.strategy_config, now_ts=now_ts)
    return float(safe_api_float(info.get("effective_max_age_seconds"), float(RUBBLE_OFF_MIN_AGE_MINUTES * 60)))


def check_sweep_view_price_deferral(
    ctx: BridgeContext,
    *,
    default_minutes: int = RUBBLE_OFF_MIN_AGE_MINUTES,
    now_ts: float | None = None,
) -> tuple[bool, str]:
    """Return `(True, reason)` when `400 * view_price_res(h)` exceeds newly discovered sweep value."""
    _ = default_minutes
    if bool(ctx.strategy_config.full_boost_enabled):
        return False, ""
    src = sweep_view_price_source(ctx)
    info = evaluate_sweep_age_floor(src, ctx.strategy_config, now_ts=now_ts)
    floor_mins = max(60, safe_api_int(info.get("floor_minutes"), RUBBLE_OFF_MIN_AGE_MINUTES))
    return should_defer_sweep_by_view_price(
        src,
        ctx.strategy_config,
        block_systems=400,
        base_max_age_minutes=floor_mins,
        now_ts=now_ts,
    )


def sweep_debris_backlog_status_for_ctx(
    ctx: BridgeContext,
    *,
    mem_only: bool = False,
    use_cached_inputs: bool = False,
    now_ts: float | None = None,
) -> dict[str, object]:
    """Evaluate empire known unharvested debris coverage vs `2.5` days of Recycler capacity."""
    eff_now = float(now_ts) if now_ts is not None else time.time()
    deb_map = ctx.galaxy_debris_amounts
    if not deb_map and not mem_only and ctx.db is not None:
        try:
            deb_map = ctx.db.get_galaxy_debris_amounts()
        except BRIDGE_RUNTIME_ERRORS:
            deb_map = {}
    state = ctx.last_state
    raids = state.raid_targets if (state is not None and state.raid_targets) else ctx.raid_targets
    allowed_gals = tuple(owned_sweep_galaxies_for_ctx(ctx))
    cache_key: tuple[object, ...] = (
        id(state),
        float(state.timestamp) if state is not None else 0.0,
        id(raids),
        len(raids),
        allowed_gals,
        int(eff_now // 300.0),
    )
    if use_cached_inputs:
        with _BACKLOG_CACHE_LOCK:
            cached = _SWEEP_BACKLOG_CACHE.get(ctx)
        if cached is not None and cached[0] == cache_key and cached[1] == deb_map:
            return dict(cached[2])
    res = evaluate_debris_backlog_coverage(
        state,
        galaxy_debris_amounts=deb_map,
        raid_targets=raids,
        now_ts=eff_now,
        max_age_seconds=SWEEP_DEBRIS_BACKLOG_MAX_AGE_SECONDS,
        allowed_galaxies=allowed_gals,
    )
    with _BACKLOG_CACHE_LOCK:
        _SWEEP_BACKLOG_CACHE[ctx] = (cache_key, _copy_debris_map(deb_map), dict(res))
    return res


def _compute_sweep_value_raw(
    ctx: BridgeContext,
    eff_now: float,
    mem_only: bool,
    use_cached_inputs: bool,
    cleared_ts: float,
    prob_rem: float,
    quiet_active: bool,
    age_info: tuple[bool, int, int],
    vp_info: tuple[bool, str],
) -> dict[str, object]:
    cfg = ctx.strategy_config
    boost = bool(cfg.full_boost_enabled)
    rubble_on, floor_min, eff_max_age_min = age_info
    vp_deferred, vp_reason = vp_info
    views_since = resolve_galaxy_views_since_gate(ctx, last_cleared_ts=cleared_ts, mem_only=mem_only)
    gate_braked = (not boost) and views_since >= AUTO_SWEEP_GATE_VIEW_BRAKE
    backlog = sweep_debris_backlog_status_for_ctx(
        ctx, mem_only=mem_only, use_cached_inputs=use_cached_inputs, now_ts=eff_now
    )
    backlog_paused = bool(backlog.get("paused"))
    backlog_days = float(safe_api_float(backlog.get("backlog_days"), 0.0))
    threshold_days = float(safe_api_float(backlog.get("threshold_days"), 2.5))
    total_s11, daily_cap = (
        safe_api_int(backlog.get("total_recyclers"), 0),
        safe_api_int(backlog.get("daily_capacity_res"), 0),
    )
    known_res, fields = safe_api_int(backlog.get("known_debris_res"), 0), safe_api_int(backlog.get("field_count"), 0)
    allow_scan = bool(cfg.allow_galaxy_scan)
    if not allow_scan:
        decision = "disabled: allow_galaxy_scan=false"
    elif prob_rem > 0.0:
        decision = f"paused: post-gate probation ({round(prob_rem)}s remaining)"
    elif quiet_active:
        decision = "paused: quiet hours (UTC)"
    elif gate_braked:
        decision = f"paused: gate brake ({views_since}/{AUTO_SWEEP_GATE_VIEW_BRAKE} galaxy views since gate)"
    elif backlog_paused:
        decision = (
            f"paused: backlog covers {backlog_days:.2f}d of Recycler capacity "
            f"({known_res:,} res across {fields} fields >= {threshold_days:.1f}d of {total_s11} s11 at {daily_cap:,}/d)"
        )
    elif vp_deferred:
        decision = f"paused: {vp_reason}"
    else:
        decision = f"active: nearest-first (>={eff_max_age_min}m floor, {backlog_days:.2f}d backlog, {views_since}/{AUTO_SWEEP_GATE_VIEW_BRAKE} views)"
    paused = (not allow_scan) or prob_rem > 0.0 or quiet_active or gate_braked or backlog_paused or vp_deferred
    return {
        "decision": decision,
        "paused": paused,
        "allow_galaxy_scan": allow_scan,
        "backlog_paused": backlog_paused,
        "backlog_days": round(backlog_days, 2),
        "threshold_days": round(threshold_days, 2),
        "known_debris_res": known_res,
        "field_count": fields,
        "total_recyclers": total_s11,
        "daily_capacity_res": daily_cap,
        "galaxy_views_since_gate": views_since,
        "gate_view_brake": AUTO_SWEEP_GATE_VIEW_BRAKE,
        "gate_view_braked": gate_braked,
        "rubble_event_active": rubble_on,
        "floor_minutes": floor_min,
        "effective_max_age_minutes": eff_max_age_min,
        "quiet_hours_active": quiet_active,
        "post_gate_probation_remaining_s": round(prob_rem, 1),
        "view_price_deferred": vp_deferred,
    }


def sweep_value_decision_for_ctx(
    ctx: BridgeContext,
    *,
    now_ts: float | None = None,
    mem_only: bool = False,
    use_cached_inputs: bool = False,
    sanitize: bool = True,
) -> dict[str, object]:
    """Build operator-facing live `sweep-value` status and pause reason for `/bot_status` and logs."""
    eff_now, mono_now = (float(now_ts) if now_ts is not None else time.time()), time.monotonic()
    cfg = ctx.strategy_config
    boost = bool(cfg.full_boost_enabled)
    cleared_ts = get_last_gate_cleared_ts(ctx)
    prob_rem = post_gate_sweep_cooldown_remaining(ctx, last_gate_cleared_ts=cleared_ts, now_ts=eff_now)
    quiet_active = (not boost) and is_quiet_hours_utc(cfg.operator_quiet_hours_utc, now_ts=eff_now)
    src = sweep_view_price_source(ctx)
    age_raw = evaluate_sweep_age_floor(src, cfg, now_ts=eff_now)
    floor_min = safe_api_int(age_raw.get("floor_minutes"), RUBBLE_OFF_MIN_AGE_MINUTES)
    age_info = (
        bool(age_raw.get("rubble_event_active")),
        floor_min,
        max(floor_min, safe_api_int(age_raw.get("effective_max_age_minutes"), floor_min)),
    )
    vp_info = (
        (False, "")
        if boost
        else should_defer_sweep_by_view_price(
            src, cfg, block_systems=400, base_max_age_minutes=max(60, floor_min), now_ts=eff_now
        )
    )
    st = ctx.last_state
    mem_views = resolve_galaxy_views_since_gate(ctx, last_cleared_ts=cleared_ts, mem_only=True)
    cache_key: tuple[object, ...] = (
        bool(mem_only),
        bool(use_cached_inputs),
        cleared_ts,
        quiet_active,
        round(prob_rem, 1) if prob_rem > 0.0 else 0.0,
        mem_views,
        age_info,
        vp_info,
        id(st),
        float(st.timestamp) if st is not None else 0.0,
        len(ctx.scanned_systems),
        len(ctx.raid_targets),
        ctx.db_total_changes_token() if not mem_only else None,
    )
    deb_cur = ctx.galaxy_debris_amounts
    with _SWEEP_VALUE_CACHE_LOCK:
        cached = _SWEEP_VALUE_CACHE.get(ctx)
    if (
        cached is not None
        and cached[0] == cache_key
        and cached[1] == cfg
        and cached[2] == deb_cur
        and 0.0 <= (eff_now - cached[3]) < _SWEEP_VALUE_TTL_SECONDS
        and 0.0 <= (mono_now - cached[4]) < _SWEEP_VALUE_TTL_SECONDS
    ):
        return sanitize_json_dict(cached[5]) if sanitize else dict(cached[5])
    raw_out = _compute_sweep_value_raw(
        ctx, eff_now, mem_only, use_cached_inputs, cleared_ts, prob_rem, quiet_active, age_info, vp_info
    )
    with _SWEEP_VALUE_CACHE_LOCK:
        _SWEEP_VALUE_CACHE[ctx] = (cache_key, cfg, _copy_debris_map(deb_cur), eff_now, mono_now, dict(raw_out))
    return sanitize_json_dict(raw_out) if sanitize else raw_out


__all__ = [
    "base_galaxy_block_max_age_minutes",
    "check_sweep_view_price_deferral",
    "compute_inter_page_wait",
    "count_scanned_in_galaxy",
    "invalidate_sweep_value_cache",
    "make_coverage_plan",
    "make_sample_targets",
    "scaled_sweep_max_age_seconds",
    "sweep_debris_backlog_status_for_ctx",
    "sweep_skip_payload",
    "sweep_value_decision_for_ctx",
    "sweep_view_price_source",
]
