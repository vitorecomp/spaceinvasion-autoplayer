"""Stage-0 targeted home-galaxy inactive system refresh planning helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.combat.scanner import resolve_home_galaxy, select_stage0_inactive_refresh_sectors
from backend.core.model import GameState
from backend.core.page_purpose import PAGE_LEDGER
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, SERVER_BOOT_ID, safe_api_int
from backend.runtime.bridge._intel_sectors import (
    get_scanned_systems_for_ctx,
    max_galaxies_for_ctx,
    owned_sweep_galaxies_for_ctx,
)
from backend.runtime.bridge._sweep_format import count_scanned_in_galaxy
from backend.runtime.bridge._sweep_smart import store_smart_sweep_summary_for_ctx


def resolve_ctx_home_galaxy(ctx: BridgeContext, *, state_override: GameState | None = None) -> int:
    """Resolve the Homeworld galaxy (`1..max_g`) for `ctx`."""
    max_g = max_galaxies_for_ctx(ctx)
    st = state_override if state_override is not None else ctx.last_state
    owned = owned_sweep_galaxies_for_ctx(ctx, state_override=st)
    return resolve_home_galaxy(st, max_galaxies=max_g, default_galaxy=owned[0] if owned else 1)


def query_stage0_inactive_refresh_plan_for_ctx(
    ctx: BridgeContext,
    *,
    now_ts: float,
    budget_override: int | None = None,
    scanned_systems_override: Mapping[str, float] | None = None,
    state_override: GameState | None = None,
    raid_targets_override: Sequence[Mapping[str, object]] | None = None,
) -> dict[str, object]:
    """Build the targeted Stage-0 home-galaxy inactive refresh plan under its daily page cap."""
    cfg = ctx.strategy_config
    max_g = max_galaxies_for_ctx(ctx)
    home_gal = resolve_ctx_home_galaxy(ctx, state_override=state_override)
    daily_cap = (
        400 if bool(cfg.full_boost_enabled) else max(0, min(400, safe_api_int(cfg.inactive_refresh_daily_page_cap, 42)))
    )
    snap = PAGE_LEDGER.snapshot()
    live_boot = SERVER_BOOT_ID
    raw_by_p = snap.get("by_purpose")
    live_by_p = {str(k): float(v) for k, v in raw_by_p.items()} if isinstance(raw_by_p, Mapping) else {}
    used_24h = max(0, int(round(live_by_p.get("inactive_galaxy_refresh", 0.0))))
    if ctx.db is not None:
        try:
            used_24h = max(
                0,
                ctx.db.get_inactive_refresh_pages_24h(
                    now_ts=now_ts,
                    purpose="inactive_galaxy_refresh",
                    live_boot_id=live_boot,
                    live_by_purpose=live_by_p,
                ),
            )
        except AttributeError:
            pass
        except BRIDGE_RUNTIME_ERRORS:
            pass
    rem_cap = max(0, daily_cap - used_24h)
    eff_budget = min(rem_cap, max(0, int(budget_override))) if budget_override is not None else rem_cap
    iv_hours = max(1, min(168, safe_api_int(cfg.inactive_refresh_interval_hours, 12)))
    scanned = scanned_systems_override if scanned_systems_override is not None else get_scanned_systems_for_ctx(ctx)
    stage0_systems: list[dict[str, object]] | None = None
    if raid_targets_override is None and ctx.db is not None:
        try:
            stage0_systems = ctx.db.get_stage0_inactive_systems(home_galaxy=home_gal)
        except AttributeError:
            stage0_systems = None
        except BRIDGE_RUNTIME_ERRORS:
            stage0_systems = None
    if raid_targets_override is None:
        from backend.runtime.bridge._boot_warmup import ensure_boot_decision_caches_ready

        ensure_boot_decision_caches_ready(ctx)
    raids = (
        raid_targets_override
        if raid_targets_override is not None
        else [r for r in (ctx.raid_targets or ()) if isinstance(r, Mapping)]
    )
    plan = select_stage0_inactive_refresh_sectors(
        home_galaxy=home_gal,
        stage0_systems=stage0_systems,
        scanned_systems=scanned,
        raid_targets=raids,
        budget=eff_budget,
        min_interval_seconds=float(iv_hours) * 3600.0,
        current_cursor=ctx.last_galaxy_browser_coords,
        max_galaxies=max_g,
        now_ts=now_ts,
    )
    home_exp, uni_exp = count_scanned_in_galaxy(scanned, home_gal, max_g=max_g)
    uni_tot = max_g * 400
    plan["explored_systems"] = home_exp
    plan["unscanned_systems"] = max(0, 400 - home_exp)
    plan["total_systems"] = 400
    plan["coverage_pct"] = round((home_exp / 400.0) * 100.0, 2)
    plan["universe_explored_systems"] = uni_exp
    plan["universe_total_systems"] = uni_tot
    plan["universe_coverage_pct"] = round(min(100.0, (uni_exp / uni_tot) * 100.0), 2)
    plan["daily_page_cap"] = daily_cap
    plan["pages_used_24h"] = used_24h
    plan["remaining_daily_budget"] = rem_cap
    plan["page_purpose"] = "inactive_galaxy_refresh"
    return dict(plan)


def build_inactive_stage0_sweep_targets(
    ctx: BridgeContext,
    *,
    sweep_started_ts: float,
    pages: int | None,
    max_g: int,
) -> tuple[list[tuple[int, int]], str, str, bool, dict[str, object], dict[str, object]]:
    """Build Stage-0 targeted inactive-refresh sector targets and smart-sweep summary."""
    plan_s0 = query_stage0_inactive_refresh_plan_for_ctx(ctx, now_ts=sweep_started_ts, budget_override=pages)
    raw_sel = plan_s0.get("selected_sectors")
    sel_seq = raw_sel if isinstance(raw_sel, Sequence) and not isinstance(raw_sel, (str, bytes)) else ()
    targets = [
        (safe_api_int(it.get("galaxy"), 0), safe_api_int(it.get("system"), 0))
        for it in sel_seq
        if isinstance(it, Mapping)
        and 1 <= safe_api_int(it.get("galaxy"), 0) <= max_g
        and 1 <= safe_api_int(it.get("system"), 0) <= 400
    ]
    summary = store_smart_sweep_summary_for_ctx(ctx, plan_s0, selection_mode="inactive_stage0", now_ts=sweep_started_ts)
    return targets, "inactive_stage0", "inactive_stage0", False, plan_s0, summary


__all__ = [
    "build_inactive_stage0_sweep_targets",
    "query_stage0_inactive_refresh_plan_for_ctx",
    "resolve_ctx_home_galaxy",
]
