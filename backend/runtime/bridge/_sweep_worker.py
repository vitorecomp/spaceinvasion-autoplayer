"""Background galaxy sweep worker loop and one-shot background launch helper."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import logging
import random
import threading
import time

from backend.core.event_rules import resolve_rubblefields_event_state
from backend.core.quiet_hours import is_quiet_hours_utc
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._event_planet_hunt import (
    is_event_planet_hunt_active,
    is_event_planet_hunt_debris_bypass,
)
from backend.runtime.bridge._event_planets import count_ready_event_planets_for_ctx
from backend.runtime.bridge._gate_probation import is_ctx_gate_probation_active
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_float, safe_api_int, sanitize_json_dict
from backend.runtime.bridge._lock_hold_meter import browser_lock_context
from backend.runtime.bridge._planet_switch_hold import is_planet_switch_hold_active
from backend.runtime.bridge._restart_priority import should_defer_auto_sweep_worker
from backend.runtime.bridge._shutdown import is_shutting_down, raise_if_shutting_down
from backend.runtime.bridge._sweep_format import (
    check_sweep_view_price_deferral,
    invalidate_sweep_value_cache,
    sweep_debris_backlog_status_for_ctx,
    sweep_value_decision_for_ctx,
    sweep_view_price_source,
)
from backend.runtime.bridge._sweep_guards import is_auto_sweep_gate_view_braked
from backend.runtime.bridge._sweep_modes import (
    normalize_sweep_mode,
    query_stage0_inactive_refresh_plan_for_ctx,
    query_strategic_plan_for_ctx,
    resolve_ctx_home_galaxy,
)
from backend.runtime.bridge._sweep_need import (
    check_auto_sweep_blocked_locked,
    has_overdue_strategic_sweep_locked,
    has_stale_home_systems_locked,
    is_post_gate_sweep_hold_active,
)
from backend.runtime.bridge._targeted_spacia_guard import (
    has_open_hostile_alert_for_ctx,
    targeted_spacia_views_remaining,
)
from backend.runtime.bridge.operator_alerts import evaluate_operator_alerts
from backend.runtime.logs import append_crash_debug_log

_LOGGER = logging.getLogger(__name__)
_TUT_SCAN_MILESTONE_WORDS: tuple[str, ...] = ("fight", "attack", "combat", "battle", "spy", "espionage")


def _tutorial_fleet_scan_pending(ctx: BridgeContext) -> bool:
    st = ctx.last_state
    tut = st.tutorial if st is not None else None
    if tut is None or tut.can_complete:
        return False
    for task in tut.tasks or ():
        if task.completed or str(task.category or "").strip().lower() != "milestone":
            continue
        desc_l = str(task.description or "").strip().lower()
        if desc_l and any(word in desc_l for word in _TUT_SCAN_MILESTONE_WORDS):
            return True
    return False


def pick_due_worker_sweep_mode_locked(
    ctx: BridgeContext,
    sw_state: Mapping[str, object],
    *,
    now_ts: float,
    overdue_only: bool = False,
) -> str | None:
    """Return `'universe'`, `'home'`, `'inactive_stage0'`, `'strategic'`, or `None`."""
    cfg = ctx.strategy_config
    if bool(sw_state.get("universe_manual_active")):
        return "universe" if now_ts >= safe_api_float(sw_state.get("next_universe_sweep_due_ts"), 0.0) else None
    if bool(sw_state.get("home_manual_active")):
        return "home" if now_ts >= safe_api_float(sw_state.get("next_home_sweep_due_ts"), 0.0) else None
    if not bool(cfg.allow_galaxy_scan):
        return None
    boost = bool(cfg.full_boost_enabled)
    if has_open_hostile_alert_for_ctx(ctx, now_ts=now_ts)[0]:
        return None
    if not boost:
        held, _rem = is_post_gate_sweep_hold_active(ctx, now_ts=now_ts)
        if (
            held
            or is_ctx_gate_probation_active(ctx, now_ts=now_ts)
            or is_quiet_hours_utc(cfg.operator_quiet_hours_utc, now_ts=now_ts)
            or is_auto_sweep_gate_view_braked(ctx)[0]
        ):
            return None
    full_events = bool(cfg.full_events_mode)
    ev_src = sweep_view_price_source(ctx) if full_events else {}
    ev_planet_hunt = is_event_planet_hunt_active(ctx, now_ts=now_ts)
    ready_ev_planets = count_ready_event_planets_for_ctx(ctx, now_ts=now_ts) if ev_planet_hunt else 0
    if not full_events and not overdue_only and str(cfg.inactive_raid_stage or "off").strip().lower() == "stage0":
        next_s0_due = safe_api_float(sw_state.get("next_inactive_refresh_due_ts"), 0.0)
        if now_ts >= next_s0_due:
            s0_plan = query_stage0_inactive_refresh_plan_for_ctx(ctx, now_ts=now_ts)
            if safe_api_int(s0_plan.get("refresh_count"), 0) > 0:
                return "inactive_stage0"

    def _home_due() -> str | None:
        home_runs_day = max(0, min(24, safe_api_int(cfg.home_galaxy_sweeps_per_day, 2)))
        next_home_due = safe_api_float(sw_state.get("next_home_sweep_due_ts"), 0.0)
        bypass_debris_pause = is_event_planet_hunt_debris_bypass(ctx, now_ts=now_ts)
        if (
            home_runs_day > 0
            and now_ts >= next_home_due
            and (bypass_debris_pause or not bool(sweep_debris_backlog_status_for_ctx(ctx).get("paused")))
            and (boost or not check_sweep_view_price_deferral(ctx, now_ts=now_ts)[0])
            and has_stale_home_systems_locked(
                ctx, galaxy=resolve_ctx_home_galaxy(ctx), now_ts=now_ts, overdue_only=overdue_only
            )
        ):
            return "home"
        return None

    def _strategic_due() -> str | None:
        block_iv_s = (
            0.0 if boost else max(0.0, min(86400.0, safe_api_float(cfg.home_galaxy_block_interval_minutes, 5.0) * 60.0))
        )
        last_done_ts = safe_api_float(sw_state.get("last_sweep_completed_ts"), 0.0)
        if block_iv_s > 0.0 and last_done_ts > 0.0 and (now_ts - last_done_ts) < block_iv_s:
            return None
        budget = max(0, min(400, safe_api_int(cfg.strategic_sweep_budget, 50)))
        rem_t = targeted_spacia_views_remaining(ctx, now_ts=now_ts)[0]
        if (
            budget <= 0
            or rem_t <= 0
            or (overdue_only and not has_overdue_strategic_sweep_locked(ctx, sw_state, now_ts=now_ts))
        ):
            return None
        min_iv_s = (
            60.0 if boost else max(300.0, float(safe_api_int(cfg.strategic_sweep_min_interval_minutes, 60)) * 60.0)
        )
        next_strat_due = safe_api_float(sw_state.get("next_strategic_sweep_due_ts"), 0.0)
        last_strat_ts = safe_api_float(sw_state.get("last_strategic_sweep_ts"), 0.0)
        if (not boost and now_ts < next_strat_due) or (last_strat_ts > 0.0 and (now_ts - last_strat_ts) < min_iv_s):
            return None
        plan_st = query_strategic_plan_for_ctx(ctx, now_ts=now_ts, budget_override=min(budget, rem_t))
        return "strategic" if safe_api_int(plan_st.get("due_count"), 0) > 0 else None

    if full_events:
        is_rubble_week = bool(resolve_rubblefields_event_state(ev_src, cfg, now_ts=now_ts).get("event_active"))
        need_home_for_ev_planets = ev_planet_hunt and ready_ev_planets == 0
        if not is_rubble_week and not need_home_for_ev_planets:
            return _strategic_due() or _home_due()
    return _home_due() or _strategic_due()


def launch_background_galaxy_sweep(
    ctx: BridgeContext,
    *,
    manual: bool,
    mode: str | None = None,
    reset_cursor: bool = False,
    pages: int | None,
    start_galaxy: int | None,
    start_system: int | None,
    get_state_fn: Callable[..., dict[str, object]],
    run_sweep_fn: Callable[..., dict[str, object]],
) -> dict[str, object]:
    """Start an asynchronous galaxy sweep thread when neither CAPTCHA nor another sweep blocks it."""
    raise_if_shutting_down(ctx, label="galaxy_sweep")
    eff_mode = normalize_sweep_mode(mode)
    if ctx.browser_restart.in_progress:
        return sanitize_json_dict(
            {
                "ok": True,
                "command": "galaxy_sweep",
                "started": False,
                "executed": False,
                "browser_restart_in_progress": True,
                "message": "Deferred galaxy sweep — browser restart in progress.",
                "galaxy_sweep": get_state_fn(include_smart=False),
            }
        )
    if ctx.bot_control.get("captcha_blocked"):
        return sanitize_json_dict(
            {
                "ok": True,
                "command": "galaxy_sweep",
                "started": False,
                "executed": False,
                "captcha_blocked": True,
                "message": "Paused for CAPTCHA — confirm solved in UI before sweeping galaxy.",
                "galaxy_sweep": get_state_fn(include_smart=False),
            }
        )
    if ctx.sweep_in_progress:
        return sanitize_json_dict(
            {
                "ok": True,
                "command": "galaxy_sweep",
                "started": False,
                "executed": False,
                "in_progress": True,
                "message": "Galaxy sweep is already in progress.",
                "galaxy_sweep": get_state_fn(include_smart=False),
            }
        )

    def _bg_runner() -> None:
        try:
            run_sweep_fn(
                mode=eff_mode,
                reset_cursor=reset_cursor,
                pages=pages,
                galaxy=start_galaxy,
                start_system=start_system,
                dry_run=False,
                priority="interactive" if manual else "normal",
                automatic=not manual,
                manual=manual,
            )
        except BRIDGE_RUNTIME_ERRORS as exc:
            _LOGGER.warning("Background galaxy sweep failed", exc_info=True)
            if ctx.log_dir is not None:
                append_crash_debug_log(component="api_server.galaxy_sweep_bg", event="sweep_error", error=exc)

    worker = threading.Thread(
        target=_bg_runner, name="galaxy-sweep-manual" if manual else "galaxy-sweep-bg", daemon=True
    )
    worker.start()
    mode_labels = {
        "home": "Current Galaxy Sweep (1-400 arrows)",
        "strategic": "Strategic Sector Sweep (Spacia refresh)",
        "universe": "Full Universe Scan (serpentine arrows)",
    }
    label = mode_labels.get(eff_mode or "", "galaxy sweep")
    return sanitize_json_dict(
        {
            "ok": True,
            "command": "galaxy_sweep",
            "started": True,
            "mode": eff_mode or "",
            "manual": bool(manual),
            "in_progress": True,
            "galaxy_sweep": get_state_fn(include_smart=False),
            "message": f"Started {label} in background." if manual else f"Started automatic {label}.",
        }
    )


def choose_worker_sweep_mode_locked(
    ctx: BridgeContext,
    sw: Mapping[str, object],
    *,
    now_ts: float,
    manual_home: bool,
    manual_uni: bool,
    has_p0_p1_ready_fn: Callable[[], tuple[bool, str]] | None,
) -> tuple[str | None, bool, bool]:
    """Select an unblocked worker sweep mode and return `(chosen_mode, is_manual_cycle, should_backoff)`."""
    is_manual_any = manual_home or manual_uni
    ready_state = has_p0_p1_ready_fn() if (not is_manual_any and has_p0_p1_ready_fn is not None) else (False, "")
    ready_fn = (lambda: ready_state) if has_p0_p1_ready_fn is not None else None
    cand_mode = pick_due_worker_sweep_mode_locked(
        ctx, sw, now_ts=now_ts, overdue_only=(not is_manual_any) and bool(ready_state[0])
    )
    if cand_mode is None:
        return None, False, True
    cand_manual = (cand_mode == "home" and manual_home) or (cand_mode == "universe" and manual_uni)
    auto_blocked, _, _ = check_auto_sweep_blocked_locked(
        ctx,
        is_manual=cand_manual,
        now_ts=now_ts,
        has_p0_p1_ready_fn=ready_fn,
        sweep_mode=cand_mode,
        sw_state=sw,
    )
    if auto_blocked:
        return None, False, False
    return cand_mode, cand_manual, False


def _is_worker_precheck_blocked(ctx: BridgeContext) -> bool:
    """Return True when cheap in-memory guards block worker sweep polling before `ctx.lock`."""
    bc = ctx.bot_control
    return (
        bool(bc.get("paused"))
        or bool(bc.get("captcha_blocked"))
        or bool(bc.get("login_blocked"))
        or bc.get("mode_override") == "dry-run"
        or is_planet_switch_hold_active(ctx)
        or ctx.rate_limit_remaining() > 0.0
    )


def run_galaxy_sweep_worker_loop(
    ctx: BridgeContext,
    *,
    get_state_fn: Callable[..., dict[str, object]],
    has_p0_escape_fn: Callable[[], tuple[bool, str]],
    has_p0_p1_ready_fn: Callable[[], tuple[bool, str]] | None = None,
    run_sweep_fn: Callable[..., dict[str, object]],
) -> None:
    """Periodic daemon loop triggering Type 1 (`home`) and Type 2 (`strategic`) sweeps when due."""
    if ctx.sweep_stop_event.wait(random.uniform(4.0, 12.0)):
        return
    next_idle_probe_mono = 0.0
    last_logged_decision = ""
    while not ctx.sweep_stop_event.is_set() and not is_shutting_down(ctx):
        evaluate_operator_alerts(ctx)
        chosen_mode: str | None = None
        is_manual_cycle = False
        mono_now = time.monotonic()
        if (
            mono_now >= next_idle_probe_mono
            and not ctx.browser_restart.in_progress
            and not should_defer_auto_sweep_worker(ctx)
            and not _is_worker_precheck_blocked(ctx)
        ):
            now_ts = time.time()
            sw = get_state_fn(now_ts=now_ts, include_smart=False)
            manual_home = bool(sw.get("home_manual_active"))
            manual_uni = bool(sw.get("universe_manual_active"))
            is_manual_any = manual_home or manual_uni
            cmd_idle_ok = (mono_now - ctx.last_live_command_mono) >= 3.0
            if is_manual_any or cmd_idle_ok:
                tut_scan_hold = _tutorial_fleet_scan_pending(ctx) and not is_manual_any
                scan_permitted = (bool(ctx.strategy_config.allow_galaxy_scan) and not tut_scan_hold) or is_manual_any
                if not is_manual_any:
                    sv_decision = str(sweep_value_decision_for_ctx(ctx, now_ts=now_ts).get("decision") or "")
                    if sv_decision and sv_decision != last_logged_decision:
                        last_logged_decision = sv_decision
                        _LOGGER.info("sweep-value %s", sv_decision)
                if (
                    scan_permitted
                    and (is_manual_any or not ctx.lock.locked())
                    and not has_p0_escape_fn()[0]
                    and ctx.is_browser_port_open()
                ):
                    with browser_lock_context("galaxy_sweep_poll"), ctx.lock:
                        now_ts = time.time()
                        lock_mono = time.monotonic()
                        lock_idle_ok = is_manual_any or ((lock_mono - ctx.last_live_command_mono) >= 3.0)
                        lock_scan_ok = is_manual_any or (
                            bool(ctx.strategy_config.allow_galaxy_scan) and not _tutorial_fleet_scan_pending(ctx)
                        )
                        if (
                            lock_scan_ok
                            and not _is_worker_precheck_blocked(ctx)
                            and not should_defer_auto_sweep_worker(ctx)
                            and not has_p0_escape_fn()[0]
                            and lock_idle_ok
                        ):
                            chosen_mode, is_manual_cycle, should_backoff = choose_worker_sweep_mode_locked(
                                ctx,
                                sw,
                                now_ts=now_ts,
                                manual_home=manual_home,
                                manual_uni=manual_uni,
                                has_p0_p1_ready_fn=has_p0_p1_ready_fn,
                            )
                            if should_backoff:
                                pending_block = is_manual_any or bool(sw.get("home_pages_done"))
                                next_idle_probe_mono = lock_mono + (4.0 if pending_block else 20.0)
                            elif chosen_mode is None:
                                next_idle_probe_mono = lock_mono + 4.0
        if chosen_mode is not None:
            next_idle_probe_mono = 0.0
            try:
                run_sweep_fn(
                    mode=chosen_mode,
                    priority="normal",
                    automatic=not is_manual_cycle,
                    manual=is_manual_cycle,
                )
            except BRIDGE_RUNTIME_ERRORS as exc:
                _LOGGER.warning("Automatic galaxy sweep (%s) failed", chosen_mode, exc_info=True)
                if ctx.log_dir is not None:
                    append_crash_debug_log(component="api_server.galaxy_sweep_worker", event="sweep_error", error=exc)
            finally:
                invalidate_sweep_value_cache(ctx)
        if ctx.sweep_stop_event.wait(random.uniform(2.0, 5.0)):
            break
