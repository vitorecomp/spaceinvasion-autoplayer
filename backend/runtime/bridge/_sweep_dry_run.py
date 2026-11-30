"""Dry-run sweep payload formatting and per-system staleness helpers."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

from backend.core.model import PlannedAction
from backend.runtime.bridge._helpers import safe_api_float, safe_api_int, sanitize_json_dict
from backend.runtime.bridge._intel_sectors import max_galaxies_for_ctx
from backend.runtime.bridge.operator_alerts import notify_action_executed

if TYPE_CHECKING:
    from backend.runtime.bridge._context import BridgeContext
    from backend.runtime.bridge._sweep_plan import SweepBatchPlan, SweepRunCounters


def scanned_ts_for_system(scanned: Mapping[str, float], galaxy: int, system: int) -> float:
    """Return latest scan timestamp in `scanned` for `(galaxy, system)`, or `0.0`."""
    ts_v = safe_api_float(scanned.get(f"{galaxy:02d}:{system:03d}"), 0.0)
    if ts_v <= 0.0:
        ts_v = safe_api_float(scanned.get(f"{galaxy}:{system}"), 0.0)
    return ts_v


def is_system_stale(
    scanned: Mapping[str, float],
    galaxy: int,
    system: int,
    *,
    cutoff_ts: float,
    require_previously_scanned: bool = False,
) -> bool:
    """Return True if `(galaxy, system)` is unscanned or older than `cutoff_ts`."""
    ts_v = scanned_ts_for_system(scanned, galaxy, system)
    if ts_v <= 0.0:
        return not require_previously_scanned
    return ts_v <= cutoff_ts


def build_dry_run_sweep_payload(batch: SweepBatchPlan, dry_state: dict[str, object]) -> dict[str, object]:
    """Build exact dry-run response dictionary for `galaxy_sweep`."""
    if batch.sweep_targets:
        end_gal, end_sys = batch.contiguous_tail if batch.contiguous_tail is not None else batch.sweep_targets[-1]
    else:
        end_gal, end_sys = batch.cur_gal, batch.cur_sys
    planned_pages = len(batch.sweep_targets)
    plan_map = batch.smart_plan or {}
    payload: dict[str, object] = {
        "ok": True,
        "command": "galaxy_sweep",
        "executed": False,
        "dry_run": True,
        "pages_planned": planned_pages,
        "start_galaxy": batch.cur_gal,
        "start_system": batch.cur_sys,
        "end_galaxy": end_gal,
        "end_system": end_sys,
        "selection_mode": batch.selection_mode,
        "scan_phase": batch.scan_phase,
        "explored_systems": batch.smart_summary.get("explored_systems", 0),
        "unscanned_systems": batch.smart_summary.get("unscanned_systems", 0),
        "total_systems": batch.smart_summary.get("total_systems", 0),
        "coverage_pct": batch.smart_summary.get("coverage_pct", 0.0),
        "exploratory_count": safe_api_int(plan_map.get("exploratory_count"), 0)
        if batch.selection_mode != "contiguous"
        else 0,
        "refresh_count": safe_api_int(plan_map.get("refresh_count"), 0) if batch.selection_mode != "contiguous" else 0,
        "sample_targets": batch.smart_summary.get("sample_targets", []),
        "planned_targets": [f"{g:02d}:{s:03d}" for g, s in batch.sweep_targets[:400]],
        "collect_colonies": batch.collect_colonies,
        "allocated_normal_planets": batch.allocated_normal,
        "max_planets": batch.max_planets_cap,
        "click_delay_seconds": batch.cfg_delay_s,
        "click_jitter_seconds": batch.cfg_jitter_s,
        "galaxy_sweep": dry_state,
        "message": (
            f"[DRY-RUN] Would sweep {planned_pages} galaxy pages "
            f"({batch.selection_mode} {batch.scan_phase}, coverage {batch.smart_summary.get('coverage_pct', 0.0)}%) "
            f"starting at [{batch.cur_gal:02d}:{batch.cur_sys:03d}] "
            f"(colonies={'ON' if batch.collect_colonies else 'FULL'})."
        ),
    }
    if batch.sweep_mode:
        payload["mode"] = batch.sweep_mode
    return sanitize_json_dict(payload)


def compute_next_sweep_cursor(
    ctx: BridgeContext,
    batch: SweepBatchPlan,
    counters: SweepRunCounters,
) -> tuple[int, int]:
    """Compute the persisted cursor position after a live sweep finishes or aborts."""
    max_g = max_galaxies_for_ctx(ctx)
    if not batch.sweep_targets:
        return max(1, min(max_g, int(batch.cur_gal))), max(1, min(400, int(batch.cur_sys)))
    if batch.sweep_mode == "universe" and counters.universe_next_coords is not None:
        ug, us = counters.universe_next_coords
        return max(1, min(max_g, int(ug))), max(1, min(400, int(us)))
    if batch.selection_mode == "contiguous":
        if counters.pages_scanned < len(batch.sweep_targets):
            cur_gal, cur_sys = batch.sweep_targets[counters.pages_scanned]
        elif batch.contiguous_tail is not None:
            cur_gal, cur_sys = batch.contiguous_tail
        else:
            cur_gal, cur_sys = batch.sweep_targets[-1]
    elif counters.pages_scanned > 0:
        last_g, last_s = counters.prev_browser_coords or batch.sweep_targets[counters.pages_scanned - 1]
        cur_gal = max(1, min(max_g, int(last_g)))
        cur_sys = 1 if int(last_s) >= 400 else max(1, int(last_s) + 1)
    else:
        cur_gal, cur_sys = batch.sweep_targets[0]
    return max(1, min(max_g, int(cur_gal))), max(1, min(400, int(cur_sys)))


def record_sweep_action_log(
    ctx: BridgeContext,
    batch: SweepBatchPlan,
    counters: SweepRunCounters,
    *,
    cur_gal: int,
    cur_sys: int,
    cov_txt: str,
    msg_summary: str,
) -> None:
    """Persist one `SCAN_GALAXY` action-history row and notification when a live sweep scanned >= 1 page."""
    if ctx.db is None or counters.pages_scanned <= 0:
        return
    ap_log = ctx.last_state.active_planet() if ctx.last_state is not None else None
    reason_by_mode = {
        "home": f"Current Galaxy Sweep (G{batch.cur_gal} block {counters.pages_scanned} sys, coverage {cov_txt})",
        "strategic": f"Strategic Sector Sweep (out-of-galaxy Spacia refresh, {counters.pages_scanned} sectors)",
        "universe": f"Full Universe Scan (serpentine arrows, {counters.universe_pages_done or counters.pages_scanned} done)",
    }
    reason_txt = reason_by_mode.get(
        batch.sweep_mode,
        f"Smart 2-phase galaxy sweep ({batch.scan_phase}, coverage {cov_txt})"
        if batch.selection_mode == "smart"
        else "Periodic randomized 100-page galaxy sweep",
    )
    ctx.db.record_action(
        source="sweep",
        command="galaxy_sweep",
        action=PlannedAction(
            priority="P2",
            kind="SCAN_GALAXY",
            planet_id=ap_log.planet_id if ap_log is not None else 0,
            planet_coords=ap_log.coords if ap_log is not None else "",
            target_name=f"Sweep {counters.pages_scanned} pages -> [{cur_gal:02d}:{cur_sys:03d}]",
            reason=reason_txt,
            executable_now=True,
        ),
        executed=True,
        dry_run=False,
        message=msg_summary,
    )
    notify_action_executed(ctx, action_kind="SCAN_GALAXY")


__all__ = [
    "build_dry_run_sweep_payload",
    "compute_next_sweep_cursor",
    "is_system_stale",
    "record_sweep_action_log",
    "scanned_ts_for_system",
]
