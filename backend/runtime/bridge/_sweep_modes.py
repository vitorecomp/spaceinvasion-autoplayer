"""3-Mode Galaxy Scanner (`home`, `strategic`, `universe`) planning & worker due helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.combat.scanner import (
    VALID_SWEEP_MODES,
    build_universe_serpentine_targets,
    select_strategic_spacia_sectors,
    serpentine_index_of,
)
from backend.core.model import GameState
from backend.core.quiet_hours import is_quiet_hours_utc
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._gate_probation import is_ctx_gate_probation_active
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_float, safe_api_int
from backend.runtime.bridge._intel_sectors import (
    call_get_galaxy_sector_intel,
    get_scanned_systems_for_ctx,
    max_galaxies_for_ctx,
)
from backend.runtime.bridge._sweep_format import (
    check_sweep_view_price_deferral,
    count_scanned_in_galaxy,
    make_coverage_plan,
    make_sample_targets,
    sweep_debris_backlog_status_for_ctx,
)
from backend.runtime.bridge._sweep_guards import is_auto_sweep_gate_view_braked
from backend.runtime.bridge._sweep_need import (
    has_overdue_strategic_sweep_locked,
    has_stale_home_systems_locked,
    is_post_gate_sweep_hold_active,
    resolve_home_sweep_targets_locked,
    resolve_strategic_sweep_budget,
)
from backend.runtime.bridge._sweep_smart import store_smart_sweep_summary_for_ctx
from backend.runtime.bridge._sweep_stage0 import (
    build_inactive_stage0_sweep_targets,
)
from backend.runtime.bridge._sweep_stage0 import (
    query_stage0_inactive_refresh_plan_for_ctx as query_stage0_inactive_refresh_plan_for_ctx,
)
from backend.runtime.bridge._sweep_stage0 import (
    resolve_ctx_home_galaxy as resolve_ctx_home_galaxy,
)


def normalize_sweep_mode(raw_mode: object) -> str | None:
    """Normalize an optional sweep mode (`home` | `strategic` | `universe`), or `None`."""
    if raw_mode is None:
        return None
    txt = str(raw_mode).strip().lower()
    if not txt:
        return None
    if txt in VALID_SWEEP_MODES:
        return txt
    raise ValueError(f"Unsupported galaxy sweep mode {txt!r}; expected one of {VALID_SWEEP_MODES}.")


def query_strategic_plan_for_ctx(
    ctx: BridgeContext,
    *,
    now_ts: float,
    budget_override: int | None = None,
    min_interval_minutes_override: int | None = None,
    min_spacia_override: int | None = None,
    sector_intel_override: Mapping[str, object] | None = None,
    scanned_systems_override: Mapping[str, float] | None = None,
    state_override: GameState | None = None,
    raid_targets_override: Sequence[Mapping[str, object]] | None = None,
) -> dict[str, object]:
    """Build the Strategic Spacia sector selection plan for `ctx`."""
    cfg = ctx.strategy_config
    max_g = max_galaxies_for_ctx(ctx)
    home_gal = resolve_ctx_home_galaxy(ctx, state_override=state_override)
    budget = max(
        0,
        min(
            400,
            int(budget_override) if budget_override is not None else safe_api_int(cfg.strategic_sweep_budget, 50),
        ),
    )
    min_iv_min = max(
        5,
        min(
            1440,
            int(min_interval_minutes_override)
            if min_interval_minutes_override is not None
            else safe_api_int(cfg.strategic_sweep_min_interval_minutes, 60),
        ),
    )
    min_spacia = max(
        1,
        min(
            16,
            int(min_spacia_override)
            if min_spacia_override is not None
            else safe_api_int(cfg.strategic_sweep_min_spacia, 2),
        ),
    )
    intel: Mapping[str, object] | None = sector_intel_override
    if intel is None and ctx.db is not None:
        try:
            intel = call_get_galaxy_sector_intel(ctx.db, galaxies=None, now_ts=now_ts, max_galaxies=max_g)
        except BRIDGE_RUNTIME_ERRORS:
            intel = None
    scanned = scanned_systems_override if scanned_systems_override is not None else get_scanned_systems_for_ctx(ctx)
    if raid_targets_override is None:
        from backend.runtime.bridge._boot_warmup import ensure_boot_decision_caches_ready

        ensure_boot_decision_caches_ready(ctx)
    raids = (
        raid_targets_override
        if raid_targets_override is not None
        else [r for r in (ctx.raid_targets or ()) if isinstance(r, Mapping)]
    )
    plan = select_strategic_spacia_sectors(
        home_galaxy=home_gal,
        sector_intel=intel,
        scanned_systems=scanned,
        raid_targets=raids,
        budget=budget,
        min_interval_seconds=float(min_iv_min) * 60.0,
        min_spacia=min_spacia,
        current_cursor=ctx.last_galaxy_browser_coords,
        max_galaxies=max_g,
        now_ts=now_ts,
    )
    home_exp, uni_exp = count_scanned_in_galaxy(scanned, home_gal, max_g=max_g)
    if isinstance(intel, Mapping) and intel.get("universe_explored_systems") is not None:
        uni_exp = max(uni_exp, safe_api_int(intel.get("universe_explored_systems"), 0))
    uni_tot = max_g * 400
    plan["explored_systems"] = home_exp
    plan["unscanned_systems"] = max(0, 400 - home_exp)
    plan["total_systems"] = 400
    plan["coverage_pct"] = round((home_exp / 400.0) * 100.0, 2)
    plan["universe_explored_systems"] = uni_exp
    plan["universe_total_systems"] = uni_tot
    plan["universe_coverage_pct"] = round(min(100.0, (uni_exp / uni_tot) * 100.0), 2)
    return dict(plan)


def _build_home_sweep_targets(
    ctx: BridgeContext,
    sw_state: Mapping[str, object],
    *,
    galaxy: int | None,
    start_system: int | None,
    pages: int | None,
    reset_cursor: bool,
    is_manual: bool,
    overdue_only: bool,
    sweep_started_ts: float,
    max_g: int,
    home_gal: int,
    home_exp: int,
    uni_exp: int,
    uni_tot: int,
) -> tuple[list[tuple[int, int]], str, str, bool, dict[str, object], dict[str, object]]:
    eff_gal = max(1, min(max_g, int(galaxy))) if galaxy is not None else home_gal
    if start_system is not None:
        eff_start = max(1, min(400, int(start_system)))
    elif reset_cursor or pages is not None:
        eff_start = 1
    else:
        saved_hgal = safe_api_int(sw_state.get("home_galaxy"), eff_gal)
        saved_hcur = safe_api_int(sw_state.get("home_cursor_system"), 1)
        eff_start = max(1, min(400, saved_hcur)) if saved_hgal == eff_gal else 1
    targets = resolve_home_sweep_targets_locked(
        ctx,
        eff_gal=eff_gal,
        eff_start=eff_start,
        pages=pages,
        is_manual=is_manual,
        now_ts=sweep_started_ts,
        overdue_only=overdue_only,
    )
    plan_d = make_coverage_plan(
        phase="home_galaxy",
        galaxies=[eff_gal],
        home_exp=home_exp,
        uni_exp=uni_exp,
        uni_tot=uni_tot,
        exp_cnt=max(0, 400 - home_exp),
        ref_cnt=home_exp,
        samples=make_sample_targets(targets, "home_galaxy", f"Homeworld galaxy G{eff_gal} need-based sweep"),
    )
    summary = store_smart_sweep_summary_for_ctx(ctx, plan_d, selection_mode="home", now_ts=sweep_started_ts)
    return targets, "home", "home_galaxy", True, plan_d, summary


def _build_universe_sweep_targets(
    ctx: BridgeContext,
    sw_state: Mapping[str, object],
    *,
    galaxy: int | None,
    start_system: int | None,
    pages: int | None,
    reset_cursor: bool,
    sweep_started_ts: float,
    max_g: int,
    home_exp: int,
    uni_exp: int,
    uni_tot: int,
    block_sz: int,
) -> tuple[list[tuple[int, int]], str, str, bool, dict[str, object], dict[str, object]]:
    saved_done = safe_api_int(sw_state.get("universe_pages_done"), 0)
    if reset_cursor or (saved_done >= uni_tot and galaxy is None and start_system is None):
        u_gal, u_sys = 1, 1
    else:
        u_gal = (
            max(1, min(max_g, int(galaxy)))
            if galaxy is not None
            else safe_api_int(sw_state.get("universe_cursor_galaxy"), 1)
        )
        u_sys = (
            max(1, min(400, int(start_system)))
            if start_system is not None
            else safe_api_int(sw_state.get("universe_cursor_system"), 1)
        )
    eff_uni_pages = pages if pages is not None else block_sz
    targets = build_universe_serpentine_targets(
        start_galaxy=u_gal, start_system=u_sys, max_pages=eff_uni_pages, max_galaxies=max_g
    )
    plan_u = make_coverage_plan(
        phase="universe_serpentine",
        galaxies=list(range(1, max_g + 1)),
        home_exp=home_exp,
        uni_exp=uni_exp,
        uni_tot=uni_tot,
        exp_cnt=len(targets),
        ref_cnt=0,
        samples=make_sample_targets(targets, "universe_serpentine", "Full universe serpentine arrow walk"),
    )
    plan_u["universe_start_index"] = serpentine_index_of(u_gal, u_sys, max_galaxies=max_g)
    summary = store_smart_sweep_summary_for_ctx(ctx, plan_u, selection_mode="universe", now_ts=sweep_started_ts)
    return targets, "universe", "universe_serpentine", True, plan_u, summary


def build_mode_sweep_targets_locked(
    ctx: BridgeContext,
    sw_state: Mapping[str, object],
    *,
    mode: str,
    pages: int | None,
    galaxy: int | None,
    start_system: int | None,
    reset_cursor: bool,
    sweep_started_ts: float,
    is_manual: bool = False,
    overdue_only: bool = False,
) -> tuple[list[tuple[int, int]], str, str, bool, dict[str, object], dict[str, object]]:
    """Return `(targets, selection_mode, scan_phase, pure_arrows, plan_dict, summary_dict)`."""
    max_g = max_galaxies_for_ctx(ctx)
    home_gal = resolve_ctx_home_galaxy(ctx)
    home_exp, uni_exp = count_scanned_in_galaxy(get_scanned_systems_for_ctx(ctx), home_gal, max_g=max_g)
    uni_tot = max_g * 400
    block_sz = max(1, min(400, safe_api_int(ctx.strategy_config.home_galaxy_block_size, 50)))

    if mode == "home":
        return _build_home_sweep_targets(
            ctx,
            sw_state,
            galaxy=galaxy,
            start_system=start_system,
            pages=pages,
            reset_cursor=reset_cursor,
            is_manual=is_manual,
            overdue_only=overdue_only,
            sweep_started_ts=sweep_started_ts,
            max_g=max_g,
            home_gal=home_gal,
            home_exp=home_exp,
            uni_exp=uni_exp,
            uni_tot=uni_tot,
        )

    if mode == "inactive_stage0":
        return build_inactive_stage0_sweep_targets(ctx, sweep_started_ts=sweep_started_ts, pages=pages, max_g=max_g)

    if mode == "strategic":
        strat_budget = resolve_strategic_sweep_budget(ctx, pages=pages, is_manual=is_manual)
        plan_st = query_strategic_plan_for_ctx(ctx, now_ts=sweep_started_ts, budget_override=strat_budget)
        raw_sel = plan_st.get("selected_sectors")
        sel_seq = raw_sel if isinstance(raw_sel, Sequence) and not isinstance(raw_sel, (str, bytes)) else ()
        targets = [
            (safe_api_int(it.get("galaxy"), 0), safe_api_int(it.get("system"), 0))
            for it in sel_seq
            if isinstance(it, Mapping)
            and 1 <= safe_api_int(it.get("galaxy"), 0) <= max_g
            and 1 <= safe_api_int(it.get("system"), 0) <= 400
        ]
        summary = store_smart_sweep_summary_for_ctx(ctx, plan_st, selection_mode="strategic", now_ts=sweep_started_ts)
        return targets, "strategic", "strategic_spacia", False, plan_st, summary

    return _build_universe_sweep_targets(
        ctx,
        sw_state,
        galaxy=galaxy,
        start_system=start_system,
        pages=pages,
        reset_cursor=reset_cursor,
        sweep_started_ts=sweep_started_ts,
        max_g=max_g,
        home_exp=home_exp,
        uni_exp=uni_exp,
        uni_tot=uni_tot,
        block_sz=block_sz,
    )


def pick_due_worker_sweep_mode_locked(
    ctx: BridgeContext,
    sw_state: Mapping[str, object],
    *,
    now_ts: float,
    overdue_only: bool = False,
) -> str | None:
    """Return `'universe'`, `'home'`, `'strategic'`, or `None` for the background sweep worker."""
    cfg = ctx.strategy_config
    if bool(sw_state.get("universe_manual_active")):
        return "universe" if now_ts >= safe_api_float(sw_state.get("next_universe_sweep_due_ts"), 0.0) else None
    if bool(sw_state.get("home_manual_active")):
        return "home" if now_ts >= safe_api_float(sw_state.get("next_home_sweep_due_ts"), 0.0) else None
    if not bool(cfg.allow_galaxy_scan):
        return None
    held, _rem = is_post_gate_sweep_hold_active(ctx, now_ts=now_ts)
    if (
        held
        or is_ctx_gate_probation_active(ctx, now_ts=now_ts)
        or is_quiet_hours_utc(cfg.operator_quiet_hours_utc, now_ts=now_ts)
    ):
        return None
    braked, _views = is_auto_sweep_gate_view_braked(ctx)
    if braked:
        return None
    if bool(sweep_debris_backlog_status_for_ctx(ctx).get("paused")):
        return None
    vp_deferred, _vp_reason = check_sweep_view_price_deferral(ctx, now_ts=now_ts)
    if vp_deferred:
        return None

    if str(cfg.inactive_raid_stage or "off").strip().lower() == "stage0":
        next_s0_due = safe_api_float(sw_state.get("next_inactive_refresh_due_ts"), 0.0)
        if now_ts >= next_s0_due:
            s0_plan = query_stage0_inactive_refresh_plan_for_ctx(ctx, now_ts=now_ts)
            if safe_api_int(s0_plan.get("refresh_count"), 0) > 0:
                return "inactive_stage0"

    next_home_due = safe_api_float(sw_state.get("next_home_sweep_due_ts"), 0.0)
    if now_ts >= next_home_due and has_stale_home_systems_locked(
        ctx, galaxy=resolve_ctx_home_galaxy(ctx), now_ts=now_ts, overdue_only=overdue_only
    ):
        return "home"

    block_iv_s = max(0.0, min(86400.0, safe_api_float(cfg.home_galaxy_block_interval_minutes, 5.0) * 60.0))
    last_done_ts = safe_api_float(sw_state.get("last_sweep_completed_ts"), 0.0)
    if block_iv_s > 0.0 and last_done_ts > 0.0 and (now_ts - last_done_ts) < block_iv_s:
        return None

    budget = max(0, min(400, safe_api_int(cfg.strategic_sweep_budget, 50)))
    if budget <= 0:
        return None
    if overdue_only and not has_overdue_strategic_sweep_locked(ctx, sw_state, now_ts=now_ts):
        return None
    min_iv_s = max(300.0, float(safe_api_int(cfg.strategic_sweep_min_interval_minutes, 60)) * 60.0)
    next_strat_due = safe_api_float(sw_state.get("next_strategic_sweep_due_ts"), 0.0)
    last_strat_ts = safe_api_float(sw_state.get("last_strategic_sweep_ts"), 0.0)
    if now_ts < next_strat_due or (last_strat_ts > 0.0 and (now_ts - last_strat_ts) < min_iv_s):
        return None
    plan_st = query_strategic_plan_for_ctx(ctx, now_ts=now_ts, budget_override=budget)
    if safe_api_int(plan_st.get("due_count"), 0) > 0:
        return "strategic"
    return None
