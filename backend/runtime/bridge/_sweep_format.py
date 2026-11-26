"""Pure formatting, coverage summary, and inter-page pacing helpers for galaxy sweeps."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import random
import re
import time

from backend.core.page_cost import evaluate_sweep_view_price_cadence, should_defer_sweep_by_view_price
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import safe_api_float, safe_api_int, sanitize_json_dict

_GAL_SYS_RE = re.compile(r"(\d{1,2})\s*:\s*(\d{1,3})", re.ASCII)


def count_scanned_in_galaxy(
    scanned_sys: Mapping[str, float],
    gal: int,
    *,
    max_g: int,
    systems_per_galaxy: int = 400,
) -> tuple[int, int]:
    """Return `(home_galaxy_scanned, universe_scanned)` distinct sector counts."""
    n_sys = max(1, int(systems_per_galaxy))
    gal_set: set[int] = set()
    uni_set: set[tuple[int, int]] = set()
    for raw_k, raw_v in scanned_sys.items():
        if safe_api_float(raw_v, 0.0) <= 0.0:
            continue
        match = _GAL_SYS_RE.search(str(raw_k))
        if not match:
            continue
        gi, si = int(match.group(1)), int(match.group(2))
        if 1 <= gi <= max_g and 1 <= si <= n_sys:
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
    systems_per_galaxy: int = 400,
) -> dict[str, object]:
    """Assemble standard coverage summary dict for `home` or `universe` sweep plans."""
    n_sys = max(1, int(systems_per_galaxy))
    return {
        "phase": phase,
        "scan_phase": phase,
        "galaxies": galaxies,
        "explored_systems": home_exp,
        "unscanned_systems": max(0, n_sys - home_exp),
        "total_systems": n_sys,
        "coverage_pct": round((home_exp / float(n_sys)) * 100.0, 2),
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


def base_galaxy_block_max_age_minutes(ctx: BridgeContext, default_minutes: int = 4320) -> int:
    """Clamp configured `galaxy_block_max_age_minutes` inside `[5, 10080]`."""
    return max(5, min(10080, safe_api_int(ctx.strategy_config.galaxy_block_max_age_minutes, default_minutes)))


def scaled_sweep_max_age_seconds(
    ctx: BridgeContext,
    *,
    default_minutes: int = 4320,
    now_ts: float | None = None,
) -> float:
    """Return effective sweep staleness threshold in seconds, scaled dynamically by `view_price_res(h)`."""
    from backend.runtime.bridge._intel_sectors import systems_per_galaxy_for_ctx

    n_sys = systems_per_galaxy_for_ctx(ctx)
    base_mins = base_galaxy_block_max_age_minutes(ctx, default_minutes=default_minutes)
    cadence = evaluate_sweep_view_price_cadence(
        sweep_view_price_source(ctx),
        ctx.strategy_config,
        block_systems=n_sys,
        base_max_age_minutes=base_mins,
        now_ts=now_ts,
    )
    eff_mins = max(base_mins, safe_api_int(cadence.get("scaled_max_age_minutes"), base_mins))
    return float(eff_mins) * 60.0


def check_sweep_view_price_deferral(
    ctx: BridgeContext,
    *,
    default_minutes: int = 4320,
    now_ts: float | None = None,
) -> tuple[bool, str]:
    """Return `(True, reason)` when `systems_per_galaxy * view_price_res(h)` exceeds expected loot."""
    from backend.runtime.bridge._intel_sectors import systems_per_galaxy_for_ctx

    return should_defer_sweep_by_view_price(
        sweep_view_price_source(ctx),
        ctx.strategy_config,
        block_systems=systems_per_galaxy_for_ctx(ctx),
        base_max_age_minutes=base_galaxy_block_max_age_minutes(ctx, default_minutes=default_minutes),
        now_ts=now_ts,
    )


__all__ = [
    "base_galaxy_block_max_age_minutes",
    "check_sweep_view_price_deferral",
    "compute_inter_page_wait",
    "count_scanned_in_galaxy",
    "make_coverage_plan",
    "make_sample_targets",
    "scaled_sweep_max_age_seconds",
    "sweep_skip_payload",
    "sweep_view_price_source",
]
