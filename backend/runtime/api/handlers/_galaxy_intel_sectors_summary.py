"""Scanned-sectors configuration snapshot and summary builder for `galaxy_intel`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from backend.runtime.api.handlers._bridge_proto import BridgeApiFacade
from backend.runtime.bridge._helpers import safe_api_float, safe_api_int


@dataclass(frozen=True)
class SectorConfigSnapshot:
    sweep_pages: int
    refresh_cfg: int
    explore_cfg: bool
    scan_all_cfg: bool
    saved_pages: int
    saved_refresh: int
    saved_explore: bool
    saved_all: bool
    sweep_interval: int
    allow_scan: bool
    home_sweeps_per_day: int
    saved_home_sweeps_per_day: int
    home_min_page_delay_seconds: float
    saved_home_min_page_delay_seconds: float
    home_block_size: int
    saved_home_block_size: int
    home_block_interval_minutes: float
    saved_home_block_interval_minutes: float
    strategic_budget: int
    saved_strategic_budget: int
    strategic_min_interval_minutes: int
    saved_strategic_min_interval_minutes: int
    strategic_min_spacia: int
    saved_strategic_min_spacia: int


def resolve_sector_config(
    bridge: BridgeApiFacade,
    *,
    preview_refresh_pct: int | None,
    preview_sweep_pages: int | None,
    preview_all_galaxies: bool | None,
    preview_strategic_budget: int | None,
    preview_min_interval_minutes: int | None,
    preview_min_spacia: int | None,
    preview_home_sweeps_per_day: int | None,
) -> SectorConfigSnapshot:
    """Resolve effective vs saved scanner configuration values for `scanned_sectors`."""
    cfg = bridge.ctx.strategy_config
    saved_pages = max(1, min(400, safe_api_int(cfg.galaxy_sweep_pages, 100)))
    saved_refresh = max(0, min(100, safe_api_int(cfg.galaxy_scan_refresh_pct, 0)))
    saved_explore = bool(cfg.galaxy_scan_explore_first)
    saved_all = bool(cfg.galaxy_scan_all_galaxies)
    saved_home_runs = max(0, min(24, safe_api_int(cfg.home_galaxy_sweeps_per_day, 2)))
    saved_home_delay = round(max(0.0, min(60.0, safe_api_float(cfg.home_galaxy_min_page_delay_seconds, 0.15))), 3)
    saved_home_blk = max(1, min(400, safe_api_int(cfg.home_galaxy_block_size, 50)))
    saved_home_blk_iv = round(max(0.0, min(1440.0, safe_api_float(cfg.home_galaxy_block_interval_minutes, 5.0))), 3)
    saved_strat_budget = max(0, min(400, safe_api_int(cfg.strategic_sweep_budget, 50)))
    saved_strat_iv = max(5, min(1440, safe_api_int(cfg.strategic_sweep_min_interval_minutes, 60)))
    saved_strat_spacia = max(1, min(16, safe_api_int(cfg.strategic_sweep_min_spacia, 1)))
    refresh_cfg = preview_refresh_pct if preview_refresh_pct is not None else saved_refresh
    return SectorConfigSnapshot(
        sweep_pages=preview_sweep_pages if preview_sweep_pages is not None else saved_pages,
        refresh_cfg=refresh_cfg,
        explore_cfg=(refresh_cfg < 100) if preview_refresh_pct is not None else saved_explore,
        scan_all_cfg=preview_all_galaxies if preview_all_galaxies is not None else saved_all,
        saved_pages=saved_pages,
        saved_refresh=saved_refresh,
        saved_explore=saved_explore,
        saved_all=saved_all,
        sweep_interval=safe_api_int(cfg.galaxy_sweep_interval_seconds, 270),
        allow_scan=bool(cfg.allow_galaxy_scan),
        home_sweeps_per_day=(
            preview_home_sweeps_per_day if preview_home_sweeps_per_day is not None else saved_home_runs
        ),
        saved_home_sweeps_per_day=saved_home_runs,
        home_min_page_delay_seconds=saved_home_delay,
        saved_home_min_page_delay_seconds=saved_home_delay,
        home_block_size=saved_home_blk,
        saved_home_block_size=saved_home_blk,
        home_block_interval_minutes=saved_home_blk_iv,
        saved_home_block_interval_minutes=saved_home_blk_iv,
        strategic_budget=preview_strategic_budget if preview_strategic_budget is not None else saved_strat_budget,
        saved_strategic_budget=saved_strat_budget,
        strategic_min_interval_minutes=(
            preview_min_interval_minutes if preview_min_interval_minutes is not None else saved_strat_iv
        ),
        saved_strategic_min_interval_minutes=saved_strat_iv,
        strategic_min_spacia=preview_min_spacia if preview_min_spacia is not None else saved_strat_spacia,
        saved_strategic_min_spacia=saved_strat_spacia,
    )


def _build_scanner_modes_fields(
    *,
    snap: SectorConfigSnapshot,
    sweep_summary: Mapping[str, object],
    strategic_plan: Mapping[str, object],
    home_galaxy: int,
    uni_tot: int,
) -> dict[str, object]:
    return {
        "home_galaxy": home_galaxy,
        "home_galaxy_sweeps_per_day": snap.home_sweeps_per_day,
        "saved_home_galaxy_sweeps_per_day": snap.saved_home_sweeps_per_day,
        "home_galaxy_min_page_delay_seconds": snap.home_min_page_delay_seconds,
        "saved_home_galaxy_min_page_delay_seconds": snap.saved_home_min_page_delay_seconds,
        "home_galaxy_block_size": snap.home_block_size,
        "saved_home_galaxy_block_size": snap.saved_home_block_size,
        "home_galaxy_block_interval_minutes": snap.home_block_interval_minutes,
        "saved_home_galaxy_block_interval_minutes": snap.saved_home_block_interval_minutes,
        "home_cursor_system": safe_api_int(sweep_summary.get("home_cursor_system"), 1),
        "home_pages_done": safe_api_int(sweep_summary.get("home_pages_done"), 0),
        "home_manual_active": bool(sweep_summary.get("home_manual_active", False)),
        "last_home_sweep_ts": safe_api_float(sweep_summary.get("last_home_sweep_ts"), 0.0),
        "next_home_sweep_due_ts": safe_api_float(sweep_summary.get("next_home_sweep_due_ts"), 0.0),
        "strategic_sweep_budget": snap.strategic_budget,
        "saved_strategic_sweep_budget": snap.saved_strategic_budget,
        "strategic_sweep_min_interval_minutes": snap.strategic_min_interval_minutes,
        "saved_strategic_sweep_min_interval_minutes": snap.saved_strategic_min_interval_minutes,
        "strategic_sweep_min_spacia": snap.strategic_min_spacia,
        "saved_strategic_min_spacia": snap.saved_strategic_min_spacia,
        "strategic_eligible_count": safe_api_int(strategic_plan.get("eligible_count"), 0),
        "strategic_due_count": safe_api_int(strategic_plan.get("due_count"), 0),
        "last_strategic_sweep_ts": safe_api_float(sweep_summary.get("last_strategic_sweep_ts"), 0.0),
        "next_strategic_sweep_due_ts": safe_api_float(sweep_summary.get("next_strategic_sweep_due_ts"), 0.0),
        "universe_cursor_galaxy": safe_api_int(sweep_summary.get("universe_cursor_galaxy"), 1),
        "universe_cursor_system": safe_api_int(sweep_summary.get("universe_cursor_system"), 1),
        "universe_pages_done": safe_api_int(sweep_summary.get("universe_pages_done"), 0),
        "universe_total_pages": safe_api_int(sweep_summary.get("universe_total_pages"), uni_tot),
        "universe_manual_active": bool(sweep_summary.get("universe_manual_active", False)),
        "next_universe_sweep_due_ts": safe_api_float(sweep_summary.get("next_universe_sweep_due_ts"), 0.0),
    }


def build_sectors_summary(
    *,
    rows_out: Sequence[Mapping[str, object]],
    total_scanned_all: int,
    intel: Mapping[str, object],
    sweep_summary: Mapping[str, object],
    smart_plan: Mapping[str, object] | None,
    strategic_plan: Mapping[str, object],
    home_galaxy: int,
    is_preview: bool,
    scan_queue: Sequence[Mapping[str, object]],
    queue_gals: Sequence[int],
    max_g: int,
    snap: SectorConfigSnapshot,
) -> dict[str, object]:
    """Assemble the `summary` block of `scanned_sectors`."""
    eff_refresh = snap.refresh_cfg if snap.refresh_cfg > 0 else (0 if snap.explore_cfg else 100)
    saved_eff_refresh = snap.saved_refresh if snap.saved_refresh > 0 else (0 if snap.saved_explore else 100)
    planned_refresh = int(round(snap.sweep_pages * (eff_refresh / 100.0)))
    scanned_rows = [r for r in rows_out if r["scanned"]]
    total_occ = sum(safe_api_int(r.get("occupied_count"), 0) for r in scanned_rows)
    fallback_exp = safe_api_int(sweep_summary.get("universe_explored_systems"), 0)
    uni_exp = max(total_scanned_all, safe_api_int(intel.get("universe_explored_systems"), fallback_exp))
    uni_tot = max(1, safe_api_int(intel.get("universe_total_systems"), max_g * 400))
    q_disc = sum(1 for q in scan_queue if q.get("phase") == "exploratory")
    q_ref = len(scan_queue) - q_disc
    scope_src: Mapping[str, object] = smart_plan if (is_preview and isinstance(smart_plan, Mapping)) else sweep_summary
    stale_1h = sum(
        1
        for r in scanned_rows
        if r.get("age_seconds") is not None and safe_api_float(r.get("age_seconds"), 0.0) >= 3600.0
    )
    return {
        "scanned_sectors": len(scanned_rows),
        "unscanned_sectors_in_view": len(rows_out) - len(scanned_rows),
        "unscanned_total_all_galaxies": max(0, uni_tot - uni_exp),
        "total_scanned_all_galaxies": total_scanned_all,
        "explored_systems": safe_api_int(scope_src.get("explored_systems"), total_scanned_all),
        "unscanned_systems": safe_api_int(scope_src.get("unscanned_systems"), 0),
        "total_systems": safe_api_int(scope_src.get("total_systems"), len(queue_gals) * 400),
        "coverage_pct": round(safe_api_float(scope_src.get("coverage_pct"), 0.0), 2),
        "universe_explored_systems": uni_exp,
        "universe_total_systems": uni_tot,
        "universe_coverage_pct": round(min(100.0, (uni_exp / uni_tot) * 100.0), 2),
        "total_occupied": total_occ,
        "avg_occupied": round(total_occ / len(scanned_rows), 1) if scanned_rows else 0.0,
        "total_free": sum(safe_api_int(r.get("free_count"), 0) for r in scanned_rows),
        "total_prime_free": sum(safe_api_int(r.get("prime_colony_free_count"), 0) for r in scanned_rows),
        "total_debris_fields": sum(safe_api_int(r.get("debris_count"), 0) for r in scanned_rows),
        "sectors_with_debris": sum(1 for r in scanned_rows if safe_api_int(r.get("debris_count"), 0) > 0),
        "total_targets": sum(safe_api_int(r.get("target_count"), 0) for r in scanned_rows),
        "total_spacia": sum(safe_api_int(r.get("spacia_count"), 0) for r in scanned_rows),
        "total_inactives": sum(safe_api_int(r.get("inactive_count"), 0) for r in scanned_rows),
        "stale_over_1h_count": stale_1h,
        "total_raids": sum(safe_api_int(r.get("direct_raid_count"), 0) for r in scanned_rows),
        "sweep_pages": snap.sweep_pages,
        "sweep_interval_seconds": snap.sweep_interval,
        "allow_galaxy_scan": snap.allow_scan,
        "explore_first": snap.explore_cfg,
        "scan_all_galaxies": snap.scan_all_cfg,
        "refresh_pct": snap.refresh_cfg,
        "discovery_pct": 100 - snap.refresh_cfg,
        "effective_refresh_pct": eff_refresh,
        "effective_discovery_pct": 100 - eff_refresh,
        "saved_refresh_pct": saved_eff_refresh,
        "saved_sweep_pages": snap.saved_pages,
        "saved_scan_all_galaxies": snap.saved_all,
        "planned_refresh_pages": planned_refresh,
        "planned_discovery_pages": max(0, snap.sweep_pages - planned_refresh),
        "next_batch_refresh_count": q_ref,
        "next_batch_discovery_count": q_disc,
        "queue_count": len(scan_queue),
        "queue_discovery_count": q_disc,
        "queue_refresh_count": q_ref,
        "queue_galaxies": list(queue_gals),
        "scan_phase": str(scope_src.get("scan_phase") or scope_src.get("phase") or "exploratory"),
        **_build_scanner_modes_fields(
            snap=snap,
            sweep_summary=sweep_summary,
            strategic_plan=strategic_plan,
            home_galaxy=home_galaxy,
            uni_tot=uni_tot,
        ),
    }
