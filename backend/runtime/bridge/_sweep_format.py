"""Pure formatting, coverage summary, and inter-page pacing helpers for galaxy sweeps."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import random
import re
import time

from backend.combat.sweep_value import (
    AUTO_SWEEP_GATE_VIEW_BRAKE,
    RUBBLE_OFF_MIN_AGE_MINUTES,
    evaluate_debris_backlog_coverage,
    evaluate_sweep_age_floor,
)
from backend.core.page_cost import should_defer_sweep_by_view_price
from backend.core.quiet_hours import is_quiet_hours_utc
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._gate_hygiene import post_gate_sweep_cooldown_remaining
from backend.runtime.bridge._gate_page_floor import resolve_galaxy_views_since_gate
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_float, safe_api_int, sanitize_json_dict
from backend.runtime.bridge._lifecycle_gates import get_last_gate_cleared_ts

_GAL_SYS_RE = re.compile(r"(\d{1,2})\s*:\s*(\d{1,3})", re.ASCII)


def count_scanned_in_galaxy(
    scanned_sys: Mapping[str, float], gal: int, *, max_g: int, max_s: int = 400
) -> tuple[int, int]:
    """Return `(home_galaxy_scanned, universe_scanned)` distinct sector counts."""
    eff_s = max(1, int(max_s))
    gal_set: set[int] = set()
    uni_set: set[tuple[int, int]] = set()
    for raw_k, raw_v in scanned_sys.items():
        if safe_api_float(raw_v, 0.0) <= 0.0:
            continue
        match = _GAL_SYS_RE.search(str(raw_k))
        if not match:
            continue
        gi, si = int(match.group(1)), int(match.group(2))
        if 1 <= gi <= max_g and 1 <= si <= eff_s:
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
    max_s: int = 400,
) -> dict[str, object]:
    """Assemble standard coverage summary dict for `home` or `universe` sweep plans."""
    eff_s = max(1, int(max_s))
    return {
        "phase": phase,
        "scan_phase": phase,
        "galaxies": galaxies,
        "explored_systems": home_exp,
        "unscanned_systems": max(0, eff_s - home_exp),
        "total_systems": eff_s,
        "coverage_pct": round((home_exp / float(eff_s)) * 100.0, 2),
        "universe_explored_systems": uni_exp,
        "universe_total_systems": uni_tot,
        "universe_coverage_pct": round(min(100.0, (uni_exp / float(max(1, uni_tot))) * 100.0), 2),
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


def sweep_debris_backlog_status_for_ctx(ctx: BridgeContext) -> dict[str, object]:
    """Evaluate empire known unharvested debris coverage vs `2.5` days of Recycler capacity."""
    deb_map = ctx.galaxy_debris_amounts
    if not deb_map and ctx.db is not None:
        try:
            deb_map = ctx.db.get_galaxy_debris_amounts()
        except BRIDGE_RUNTIME_ERRORS:
            deb_map = {}
    raids = (
        ctx.last_state.raid_targets
        if (ctx.last_state is not None and ctx.last_state.raid_targets)
        else ctx.raid_targets
    )
    return evaluate_debris_backlog_coverage(
        ctx.last_state,
        galaxy_debris_amounts=deb_map,
        raid_targets=raids,
    )


def sweep_value_decision_for_ctx(ctx: BridgeContext, *, now_ts: float | None = None) -> dict[str, object]:
    """Build operator-facing live `sweep-value` status and pause reason for `/bot_status` and logs."""
    eff_now = float(now_ts) if now_ts is not None else time.time()
    cfg = ctx.strategy_config
    cleared_ts = get_last_gate_cleared_ts(ctx)
    prob_rem = post_gate_sweep_cooldown_remaining(ctx, last_gate_cleared_ts=cleared_ts, now_ts=eff_now)
    quiet_active = is_quiet_hours_utc(cfg.operator_quiet_hours_utc, now_ts=eff_now)
    views_since = resolve_galaxy_views_since_gate(ctx, last_cleared_ts=cleared_ts)
    gate_braked = views_since >= AUTO_SWEEP_GATE_VIEW_BRAKE
    backlog = sweep_debris_backlog_status_for_ctx(ctx)
    backlog_paused = bool(backlog.get("paused"))
    backlog_days = float(safe_api_float(backlog.get("backlog_days"), 0.0))
    threshold_days = float(safe_api_float(backlog.get("threshold_days"), 2.5))
    total_s11 = safe_api_int(backlog.get("total_recyclers"), 0)
    daily_cap = safe_api_int(backlog.get("daily_capacity_res"), 0)
    known_res = safe_api_int(backlog.get("known_debris_res"), 0)
    fields = safe_api_int(backlog.get("field_count"), 0)

    src = sweep_view_price_source(ctx)
    age_info = evaluate_sweep_age_floor(src, cfg, now_ts=eff_now)
    rubble_on = bool(age_info.get("rubble_event_active"))
    floor_min = safe_api_int(age_info.get("floor_minutes"), RUBBLE_OFF_MIN_AGE_MINUTES)
    eff_max_age_min = max(floor_min, safe_api_int(age_info.get("effective_max_age_minutes"), floor_min))
    vp_deferred, vp_reason = check_sweep_view_price_deferral(ctx, now_ts=eff_now)

    if not bool(cfg.allow_galaxy_scan):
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

    paused = (
        not bool(cfg.allow_galaxy_scan)
        or prob_rem > 0.0
        or quiet_active
        or gate_braked
        or backlog_paused
        or vp_deferred
    )
    return sanitize_json_dict(
        {
            "decision": decision,
            "paused": paused,
            "allow_galaxy_scan": bool(cfg.allow_galaxy_scan),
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
    )


__all__ = [
    "base_galaxy_block_max_age_minutes",
    "check_sweep_view_price_deferral",
    "compute_inter_page_wait",
    "count_scanned_in_galaxy",
    "make_coverage_plan",
    "make_sample_targets",
    "scaled_sweep_max_age_seconds",
    "sweep_debris_backlog_status_for_ctx",
    "sweep_skip_payload",
    "sweep_value_decision_for_ctx",
    "sweep_view_price_source",
]
