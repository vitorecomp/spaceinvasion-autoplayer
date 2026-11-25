"""Pure formatting, coverage summary, and inter-page pacing helpers for galaxy sweeps."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import random
import re
import time

from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import safe_api_float, sanitize_json_dict

_GAL_SYS_RE = re.compile(r"(\d{1,2})\s*:\s*(\d{1,3})", re.ASCII)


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


__all__ = [
    "compute_inter_page_wait",
    "count_scanned_in_galaxy",
    "make_coverage_plan",
    "make_sample_targets",
    "sweep_skip_payload",
]
