"""Galaxy sweep mode completion state updates and action-history logging helpers."""

from __future__ import annotations

from collections.abc import Mapping

from backend.core.model import PlannedAction
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import safe_api_float, safe_api_int
from backend.runtime.bridge._intel_sectors import max_galaxies_for_ctx
from backend.runtime.bridge._sweep_need import apply_auto_home_completion_updates
from backend.runtime.bridge._sweep_plan import SweepBatchPlan, SweepRunCounters
from backend.runtime.bridge.operator_alerts import notify_action_executed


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
    """Persist one completed `SCAN_GALAXY` action-history record and emit operator alert."""
    if ctx.db is None or counters.pages_scanned <= 0:
        return
    ap_log = ctx.last_state.active_planet() if ctx.last_state is not None else None
    reason_by_mode = {
        "home": f"Current Galaxy Sweep (G{batch.cur_gal} block {counters.pages_scanned} sys, coverage {cov_txt})",
        "strategic": f"Strategic Sector Sweep (out-of-galaxy Spacia refresh, {counters.pages_scanned} sectors)",
        "universe": f"Full Universe Scan (serpentine arrows, {counters.universe_pages_done or counters.pages_scanned} done)",
        "inactive_stage0": f"Stage-0 Targeted Inactive Refresh (G{batch.cur_gal} {counters.pages_scanned} systems)",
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


def apply_mode_sweep_completion_updates(
    ctx: BridgeContext,
    updates: dict[str, object],
    cur_prev: Mapping[str, object],
    *,
    sweep_mode: str,
    start_sys: int,
    planned_count: int,
    pages_scanned: int,
    is_chunked_cycle: bool,
    is_manual_run: bool,
    universe_next_coords: tuple[int, int] | None,
    universe_pages_done: int | None,
    sweep_started_ts: float,
    now_done: float,
    aborted_reason: str | None,
    next_cursor_sys: int | None = None,
) -> None:
    """Populate mode-specific block cursors, inter-block cooldowns, and daily schedules in `updates`."""
    cfg = ctx.strategy_config
    block_iv_s = max(0.0, min(86400.0, safe_api_float(cfg.home_galaxy_block_interval_minutes, 5.0) * 60.0))
    ab_low = (aborted_reason or "").lower()
    hard_stop = bool(aborted_reason) and (
        "anti-bot" in ab_low or "stopped by operator" in ab_low or "shutdown" in ab_low
    )
    if sweep_mode == "home":
        if is_chunked_cycle and not is_manual_run and not bool(cur_prev.get("home_manual_active")):
            eff_next = (
                next_cursor_sys
                if next_cursor_sys is not None
                else (max(1, int(start_sys)) + max(0, int(pages_scanned)))
            )
            apply_auto_home_completion_updates(
                ctx,
                updates,
                next_cursor_sys=eff_next,
                pages_scanned=pages_scanned,
                now_done=now_done,
                aborted_reason=aborted_reason,
            )
            return
        runs_day = max(0, min(24, safe_api_int(cfg.home_galaxy_sweeps_per_day, 2)))
        if not is_chunked_cycle:
            if pages_scanned > 0:
                updates["last_home_sweep_ts"] = now_done
            if runs_day > 0:
                partial = bool(aborted_reason) and pages_scanned < planned_count
                updates["next_home_sweep_due_ts"] = round(
                    (now_done + 120.0) if partial else (sweep_started_ts + (86400.0 / float(runs_day))), 3
                )
            return
        eff_start = max(1, min(400, int(start_sys)))
        prev_start = safe_api_float(cur_prev.get("home_cycle_started_ts"), 0.0)
        cycle_start = sweep_started_ts if (eff_start <= 1 or prev_start <= 0.0) else prev_start
        next_sys = eff_start + max(0, int(pages_scanned))
        if next_sys > 400:
            updates["home_cursor_system"], updates["home_pages_done"] = 1, 0
            updates["home_cycle_started_ts"], updates["home_manual_active"] = 0.0, False
            updates["last_home_sweep_ts"] = now_done
            updates["next_home_sweep_due_ts"] = (
                round(max(now_done + max(60.0, block_iv_s), cycle_start + (86400.0 / float(runs_day))), 3)
                if runs_day > 0
                else 0.0
            )
            return
        updates["home_cursor_system"], updates["home_pages_done"] = next_sys, next_sys - 1
        updates["home_cycle_started_ts"] = cycle_start
        updates["home_manual_active"] = (
            False if hard_stop else bool(is_manual_run or cur_prev.get("home_manual_active"))
        )
        updates["next_home_sweep_due_ts"] = round(
            now_done + (max(120.0, block_iv_s) if aborted_reason else block_iv_s), 3
        )
        return
    if sweep_mode == "inactive_stage0" and pages_scanned > 0:
        updates["last_inactive_refresh_sweep_ts"] = now_done
        updates["next_inactive_refresh_due_ts"] = round(now_done + max(300.0, block_iv_s), 3)
        return
    if sweep_mode == "strategic" and pages_scanned > 0:
        min_iv_s = max(300.0, float(safe_api_int(cfg.strategic_sweep_min_interval_minutes, 60)) * 60.0)
        updates["last_strategic_sweep_ts"] = now_done
        updates["next_strategic_sweep_due_ts"] = round(now_done + min_iv_s, 3)
        return
    if sweep_mode == "universe":
        if universe_next_coords is not None:
            updates["universe_cursor_galaxy"], updates["universe_cursor_system"] = universe_next_coords
        if universe_pages_done is not None:
            updates["universe_pages_done"] = universe_pages_done
        tot_uni = max_galaxies_for_ctx(ctx) * 400
        done_u = safe_api_int(universe_pages_done, safe_api_int(cur_prev.get("universe_pages_done"), 0))
        if (not is_chunked_cycle) or hard_stop or done_u >= tot_uni:
            updates["universe_manual_active"], updates["next_universe_sweep_due_ts"] = False, 0.0
        else:
            updates["universe_manual_active"] = bool(is_manual_run or cur_prev.get("universe_manual_active"))
            updates["next_universe_sweep_due_ts"] = round(
                now_done + (max(120.0, block_iv_s) if aborted_reason else block_iv_s), 3
            )


__all__ = ["apply_mode_sweep_completion_updates", "record_sweep_action_log"]
