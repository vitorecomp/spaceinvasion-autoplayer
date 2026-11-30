"""Scanned-sectors orchestrator for `galaxy_intel`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.combat.scanner import score_galaxy_scan_sectors
from backend.core.coords import normalize_coords
from backend.core.model import GameState, count_allocated_normal_planets
from backend.runtime.api.handlers._bridge_proto import BridgeApiFacade
from backend.runtime.api.handlers._galaxy_intel_helpers import (
    max_galaxies_for_ctx,
    own_sweep_coords,
    owned_sweep_galaxies,
    parse_origin_gsp,
    plan_smart_sweep_locked,
    store_smart_sweep_summary_locked,
    sweep_target_galaxies,
)
from backend.runtime.api.handlers._galaxy_intel_sector_rows import (
    aggregate_galaxy_stats,
    build_scan_queue,
    collect_sector_rows,
)
from backend.runtime.api.handlers._galaxy_intel_sectors_summary import (
    SectorConfigSnapshot,
    build_sectors_summary,
    resolve_sector_config,
)
from backend.runtime.bridge._boot_warmup import ensure_boot_decision_caches_ready
from backend.runtime.bridge._helpers import safe_api_float, sanitize_json_dict
from backend.runtime.bridge._ledgers_universe import effective_max_planets
from backend.runtime.bridge._sweep_modes import query_strategic_plan_for_ctx, resolve_ctx_home_galaxy


def _resolve_origin_coords(state_snap: GameState | None, req_pid: int | None) -> str:
    if state_snap is None:
        return ""
    orig_p = next((p for p in state_snap.planets if p.planet_id == req_pid), None) if req_pid is not None else None
    orig_p = orig_p or state_snap.active_planet() or (state_snap.planets[0] if state_snap.planets else None)
    return normalize_coords(orig_p.coords) if orig_p is not None and orig_p.coords else ""


def _score_sectors_map(
    bridge: BridgeApiFacade,
    *,
    score_gals: Sequence[int],
    state_snap: GameState | None,
    origin_coords: str,
    intel: Mapping[str, object],
    scanned_snap: Mapping[str, float],
    raid_snap: Sequence[Mapping[str, object]],
    collect_colonies: bool,
    now_ts: float,
) -> dict[str, Mapping[str, object]]:
    if not score_gals:
        return {}
    cfg = bridge.ctx.strategy_config
    raid_st = state_snap.raid_stats if state_snap is not None and isinstance(state_snap.raid_stats, Mapping) else None
    scored = score_galaxy_scan_sectors(
        own_coords=own_sweep_coords(state_snap) or ([origin_coords] if origin_coords else ()),
        sector_intel=intel,
        galaxies=score_gals,
        scanned_systems=scanned_snap,
        raid_targets=raid_snap,
        raid_stats=raid_st,
        explore_first=False,
        near_weight=max(0.0, min(20.0, safe_api_float(cfg.galaxy_scan_near_weight, 2.0))),
        attack_weight=max(0.0, min(20.0, safe_api_float(cfg.galaxy_scan_attack_weight, 3.0))),
        collect_colonies=collect_colonies,
        now_ts=now_ts,
    )
    return {str(sc.get("sector") or ""): sc for sc in scored if sc.get("sector")}


def _load_sector_intel_locked(
    bridge: BridgeApiFacade,
    *,
    snap: SectorConfigSnapshot,
    is_preview: bool,
    now_ts: float,
) -> tuple[
    int,
    Mapping[str, object],
    Mapping[str, object],
    list[int],
    list[int],
    list[int],
    bool,
    dict[str, object] | None,
    dict[str, object],
]:
    ctx = bridge.ctx
    state_snap, db_snap = ctx.last_state, ctx.db
    raid_snap = [r for r in ctx.raid_targets if isinstance(r, Mapping)]
    scanned_snap = dict(ctx.scanned_systems)
    max_g = max_galaxies_for_ctx(ctx)
    raw_intel = db_snap.get_galaxy_sector_intel(galaxies=None, now_ts=now_ts, max_galaxies=max_g) if db_snap else None
    intel: Mapping[str, object] = raw_intel if isinstance(raw_intel, Mapping) else {}
    raw_sec = intel.get("sectors")
    sectors_map: Mapping[str, object] = raw_sec if isinstance(raw_sec, Mapping) else {}
    all_gals = list(range(1, max_g + 1))
    owned_gals = owned_sweep_galaxies(ctx, state_snap)
    queue_gals = sweep_target_galaxies(
        ctx,
        refresh_pct_override=snap.refresh_cfg,
        all_galaxies_override=snap.scan_all_cfg,
        state=state_snap,
        scanned_systems=scanned_snap,
    )
    collect_colonies = count_allocated_normal_planets(state_snap) < effective_max_planets(ctx)
    smart_plan = plan_smart_sweep_locked(
        bridge,
        batch_size=snap.sweep_pages,
        galaxies=queue_gals,
        collect_colonies=collect_colonies,
        now_ts=now_ts,
        sector_intel=intel or None,
        explore_first=snap.explore_cfg,
        refresh_pct=snap.refresh_cfg,
        scanned_systems=scanned_snap,
        state=state_snap,
        raid_targets=raid_snap,
    )
    if smart_plan is not None and not is_preview:
        store_smart_sweep_summary_locked(ctx, smart_plan, selection_mode="smart", now_ts=now_ts)
    sweep_summary = bridge.get_galaxy_sweep_state_locked()
    return max_g, intel, sectors_map, all_gals, owned_gals, queue_gals, collect_colonies, smart_plan, sweep_summary


def _assemble_sectors_tables_locked(
    bridge: BridgeApiFacade,
    *,
    gal_filter: int | None,
    include_unscanned: bool,
    limit: int,
    origin_coords: str,
    orig_gs: tuple[int, int] | None,
    snap: SectorConfigSnapshot,
    use_strat_q: bool,
    is_preview: bool,
    now_ts: float,
) -> tuple[
    list[int],
    set[int],
    list[dict[str, object]],
    list[dict[str, object]],
    list[dict[str, object]],
    list[dict[str, object]],
    dict[str, object],
]:
    ctx = bridge.ctx
    state_snap = ctx.last_state
    raid_snap = [r for r in ctx.raid_targets if isinstance(r, Mapping)]
    scanned_snap = dict(ctx.scanned_systems)
    max_g, intel, sectors_map, all_gals, owned_gals, queue_gals, collect_colonies, smart_plan, sweep_summary = (
        _load_sector_intel_locked(bridge, snap=snap, is_preview=is_preview, now_ts=now_ts)
    )
    home_gal = resolve_ctx_home_galaxy(ctx, state_override=state_snap)
    strat_plan = query_strategic_plan_for_ctx(
        ctx,
        now_ts=now_ts,
        budget_override=snap.strategic_budget,
        min_interval_minutes_override=snap.strategic_min_interval_minutes,
        min_spacia_override=snap.strategic_min_spacia,
        sector_intel_override=intel or None,
        scanned_systems_override=scanned_snap,
        state_override=state_snap,
        raid_targets_override=raid_snap,
    )
    strat_queue, strat_q_by_sec, strat_q_by_gal = build_scan_queue(
        strat_plan, sectors_map, all_gals, orig_gs, max_g=max_g, now_ts=now_ts
    )
    if use_strat_q:
        scan_queue, queue_by_sec, queued_by_gal = strat_queue, strat_q_by_sec, strat_q_by_gal
        eff_queue_gals = [g for g in all_gals if g != home_gal]
        active_plan: Mapping[str, object] | None = strat_plan
    else:
        scan_queue, queue_by_sec, queued_by_gal = build_scan_queue(
            smart_plan, sectors_map, all_gals, orig_gs, max_g=max_g, now_ts=now_ts
        )
        eff_queue_gals, active_plan = queue_gals, smart_plan
    galaxy_stats, scanned_by_key, scanned_gals = aggregate_galaxy_stats(
        sectors_map, all_gals, set(owned_gals), set(eff_queue_gals), queued_by_gal, max_g
    )
    score_gals = (
        [gal_filter]
        if (gal_filter and gal_filter > 0)
        else (all_gals if include_unscanned else sorted(scanned_gals | set(eff_queue_gals)))
    )
    score_by_sec = _score_sectors_map(
        bridge,
        score_gals=score_gals,
        state_snap=state_snap,
        origin_coords=origin_coords,
        intel=intel,
        scanned_snap=scanned_snap,
        raid_snap=raid_snap,
        collect_colonies=collect_colonies,
        now_ts=now_ts,
    )
    rows_out = collect_sector_rows(
        gal_filter=gal_filter,
        include_unscanned=include_unscanned,
        limit=limit,
        all_galaxies=all_gals,
        max_g=max_g,
        scanned_by_key=scanned_by_key,
        score_by_sector=score_by_sec,
        queue_by_sector=queue_by_sec,
        orig_gs=orig_gs,
        now_ts=now_ts,
    )
    summary_out = build_sectors_summary(
        rows_out=rows_out,
        total_scanned_all=len(scanned_by_key),
        intel=intel,
        sweep_summary=sweep_summary,
        smart_plan=active_plan,
        strategic_plan=strat_plan,
        home_galaxy=home_gal,
        is_preview=is_preview,
        scan_queue=scan_queue,
        queue_gals=eff_queue_gals,
        max_g=max_g,
        snap=snap,
    )
    return all_gals, scanned_gals, galaxy_stats, scan_queue, strat_queue, rows_out, summary_out


def build_scanned_sectors_response(
    bridge: BridgeApiFacade,
    *,
    gal_filter: int | None,
    include_unscanned: bool,
    limit: int,
    req_pid: int | None,
    preview_refresh_pct: int | None,
    preview_sweep_pages: int | None,
    preview_all_galaxies: bool | None,
    queue_mode: str | None = None,
    preview_strategic_budget: int | None = None,
    preview_min_interval_minutes: int | None = None,
    preview_min_spacia: int | None = None,
    preview_home_sweeps_per_day: int | None = None,
    now_ts: float,
) -> dict[str, object]:
    """Assemble the complete `scanned_sectors` telemetry and smart/strategic queue payload."""
    has_strat_preview = any(
        x is not None
        for x in (
            preview_strategic_budget,
            preview_min_interval_minutes,
            preview_min_spacia,
            preview_home_sweeps_per_day,
        )
    )
    is_preview = (
        has_strat_preview
        or preview_refresh_pct is not None
        or preview_sweep_pages is not None
        or preview_all_galaxies is not None
    )
    use_strat_q = has_strat_preview or str(queue_mode or "").strip().lower() == "strategic"
    ensure_boot_decision_caches_ready(bridge.ctx)
    with bridge.ctx.intel_read_lock:
        origin_coords = _resolve_origin_coords(bridge.ctx.last_state, req_pid)
        orig_gsp = parse_origin_gsp(origin_coords)
        orig_gs = (orig_gsp[0], orig_gsp[1]) if orig_gsp is not None else None
        snap = resolve_sector_config(
            bridge,
            preview_refresh_pct=preview_refresh_pct,
            preview_sweep_pages=preview_sweep_pages,
            preview_all_galaxies=preview_all_galaxies,
            preview_strategic_budget=preview_strategic_budget,
            preview_min_interval_minutes=preview_min_interval_minutes,
            preview_min_spacia=preview_min_spacia,
            preview_home_sweeps_per_day=preview_home_sweeps_per_day,
        )
        all_gals, scanned_gals, galaxy_stats, scan_queue, strat_queue, rows_out, summary_out = (
            _assemble_sectors_tables_locked(
                bridge,
                gal_filter=gal_filter,
                include_unscanned=include_unscanned,
                limit=limit,
                origin_coords=origin_coords,
                orig_gs=orig_gs,
                snap=snap,
                use_strat_q=use_strat_q,
                is_preview=is_preview,
                now_ts=now_ts,
            )
        )
    return sanitize_json_dict(
        {
            "ok": True,
            "command": "scanned_sectors",
            "preview": is_preview,
            "origin_coords": origin_coords,
            "galaxy_filter": gal_filter or 0,
            "include_unscanned": include_unscanned,
            "galaxies_available": all_gals,
            "galaxies_with_scans": sorted(scanned_gals),
            "galaxy_stats": galaxy_stats,
            "scan_queue": scan_queue,
            "strategic_queue": strat_queue,
            "summary": summary_out,
            "sectors": rows_out[:limit],
        }
    )
