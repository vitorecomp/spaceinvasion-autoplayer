"""AI-Planner execution helpers: inline/subprocess dispatch, CO bootstrap, solar sync, and telemetry."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
import time

from backend.core.catalog.solar_power import SolarConfigLike, resolve_solar_params
from backend.core.config import StrategyConfig
from backend.core.model import GameState
from backend.planner import ai as ai_mod
from backend.planner import config_optimizer as co_mod
from backend.planner.ai._payback import extract_prev_starbase_prices
from backend.planner.config_optimizer._solar_co import SOLAR_OPT_PARAM_KEYS
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import safe_api_float, safe_api_int
from backend.runtime.bridge._helpers_sig import supports_kwarg
from backend.runtime.bridge._ledgers_universe import effective_max_planets
from backend.runtime.bridge._planner_jobs_lifecycle import ensure_planner_not_closed
from backend.runtime.bridge._planner_jobs_persist import (
    persist_ai_planner_result,
    persist_config_optimizer_result,
)
from backend.runtime.bridge._planner_jobs_state import get_active_ai_planner
from backend.runtime.bridge._planner_proc import run_ai_in_subprocess


def sync_solar_params(target: dict[str, object], cfg: object) -> None:
    """Apply configured solar-cell optimizer knobs onto parameter dict `target`."""
    if not isinstance(cfg, SolarConfigLike):
        return
    solar = resolve_solar_params(cfg)
    if solar.mode == "off":
        for key in SOLAR_OPT_PARAM_KEYS:
            target.pop(key, None)
        return
    target["solar_cells_mode"] = solar.mode
    target["solar_cells_trial_planet_id"] = solar.trial_planet_id
    target["solar_vs_fusion_cost_ratio"] = solar.vs_fusion_cost_ratio
    target["solar_cells_max_per_planet"] = solar.max_per_planet


def build_bootstrap_co_params(
    ctx: BridgeContext,
    *,
    reserved_floors: Mapping[str, Mapping[str, int]],
    custom_names: Mapping[str, str],
    cfg: StrategyConfig,
    base_params: Mapping[str, object],
) -> dict[str, object]:
    """Build capped Config Optimizer parameters used when AI-Planner auto-bootstraps CO."""
    co_params: dict[str, object] = dict(co_mod.DEFAULT_CONFIG_OPTIMIZER_PARAMS)
    co_params["max_planets"] = effective_max_planets(ctx, cfg=cfg)
    sync_solar_params(co_params, cfg)
    co_params["ai_slot_saturation_enabled"] = bool(cfg.ai_slot_saturation_enabled)
    co_params["pad_generic_colonies"] = bool(base_params.get("pad_generic_colonies", False))
    co_params["reserved_floors_by_planet"] = reserved_floors
    co_params["planet_names"] = dict(custom_names)
    co_params["custom_planet_names"] = dict(custom_names)
    co_params["catalogue_grid_size"] = min(safe_api_int(co_params.get("catalogue_grid_size", 25000), 25000), 4000)
    co_params["ga_population_size"] = min(safe_api_int(co_params.get("ga_population_size", 200), 200), 32)
    co_params["ga_generations"] = min(safe_api_int(co_params.get("ga_generations", 150), 150), 24)
    return co_params


def bootstrap_config_optimizer_for_ai(
    ctx: BridgeContext,
    display_state: GameState,
    *,
    uni_max: Mapping[str, int],
    reserved_floors: Mapping[str, Mapping[str, int]],
    custom_names: Mapping[str, str],
    cfg: StrategyConfig,
    base_params: Mapping[str, object],
    progress_cb: Callable[[str, float], None] | None = None,
    persist_co_fn: Callable[..., int] = persist_config_optimizer_result,
) -> tuple[int, dict[str, object]]:
    """Run quick inline Config Optimizer bootstrap when AI-Planner lacks an active target."""
    co_params = build_bootstrap_co_params(
        ctx, reserved_floors=reserved_floors, custom_names=custom_names, cfg=cfg, base_params=base_params
    )
    co_state = display_state
    co_rs = dict(co_state.raid_stats) if isinstance(co_state.raid_stats, Mapping) else {}
    if "config_payback" not in co_rs:
        co_rs["config_payback"] = {
            "planner_valuation": str(cfg.planner_valuation),
            "payback_window_days": float(cfg.payback_window_days),
            "colony_escape_reserved_slots": int(cfg.colony_escape_reserved_slots),
            "prev_starbase_prices": extract_prev_starbase_prices(get_active_ai_planner(ctx)),
        }
        co_state = replace(co_state, raid_stats=co_rs)
    t_co = time.monotonic()
    if progress_cb is not None:
        co_res = co_mod.run_config_optimizer(
            co_state, universe_research_max=uni_max, params=co_params, progress_cb=progress_cb
        )
    else:
        co_res = co_mod.run_config_optimizer(co_state, universe_research_max=uni_max, params=co_params)
    co_elapsed = round((time.monotonic() - t_co) * 1000.0, 2)
    run_id = persist_co_fn(
        ctx,
        co_res,
        params=co_params,
        reserved_floors=reserved_floors,
        trigger_source="auto_for_ai_planner",
        elapsed_ms=co_elapsed,
    )
    return run_id, dict(co_res)


def compute_ai_telemetry(
    display_state: GameState,
    raid_rows: Sequence[Mapping[str, object]],
    message_rows: Sequence[Mapping[str, object]],
    realized_loot: Mapping[str, object] | None,
) -> Mapping[str, object]:
    """Compute attack telemetry payload for inline AI-Planner runs."""
    if realized_loot is not None:
        raw_hl = realized_loot.get("hourly_loot")
        hl_map = dict(raw_hl) if isinstance(raw_hl, Mapping) else None
        raw_rh = realized_loot.get("raid_hourly_loot")
        raw_ch = realized_loot.get("recycle_hourly_loot")
        raw_hb = realized_loot.get("history_buckets")
        hb_list = [dict(b) for b in raw_hb if isinstance(b, Mapping)] if isinstance(raw_hb, Sequence) else None
        return ai_mod.compute_attack_telemetry(
            raid_rows,
            message_rows,
            state=display_state,
            realized_hourly_loot=hl_map,
            realized_missions_per_hour=safe_api_float(realized_loot.get("missions_per_hour"), 0.0),
            realized_raid_hourly_loot=dict(raw_rh) if isinstance(raw_rh, Mapping) else None,
            realized_recycle_hourly_loot=dict(raw_ch) if isinstance(raw_ch, Mapping) else None,
            realized_history_buckets=hb_list,
            realized_window_hours=safe_api_float(realized_loot.get("window_hours"), 24.0),
        )
    return ai_mod.compute_attack_telemetry(raid_rows, message_rows, state=display_state)


def run_ai_inline(
    ctx: BridgeContext,
    *,
    job_id: str = "",
    display_state: GameState,
    target_config: Mapping[str, object] | None,
    config_run_id: int | None,
    uni_max: Mapping[str, int],
    reserved_floors: Mapping[str, Mapping[str, int]],
    custom_names: Mapping[str, str],
    cfg: StrategyConfig,
    base_params: Mapping[str, object],
    persisted_params: Mapping[str, object],
    raid_rows: Sequence[Mapping[str, object]],
    message_rows: Sequence[Mapping[str, object]],
    realized_loot: Mapping[str, object] | None,
    trigger_source: str,
    started_mono: float,
    progress_cb: Callable[[str, float], None],
    bootstrap_fn: Callable[..., tuple[int, dict[str, object]]] = bootstrap_config_optimizer_for_ai,
) -> tuple[int, Mapping[str, object], float]:
    """Run AI-Planner inline on the calling thread and persist to DB/memory."""
    _ = job_id
    eff_target, eff_co_run_id = target_config, config_run_id
    if eff_target is None:
        progress_cb("config_optimizer_bootstrap", 5.0)
        eff_co_run_id, eff_target = bootstrap_fn(
            ctx,
            display_state,
            uni_max=uni_max,
            reserved_floors=reserved_floors,
            custom_names=custom_names,
            cfg=cfg,
            base_params=base_params,
            progress_cb=lambda _p, _pct: ensure_planner_not_closed(ctx),
        )
        ensure_planner_not_closed(ctx)
    progress_cb("attack_telemetry", 10.0)
    telemetry = compute_ai_telemetry(display_state, raid_rows, message_rows, realized_loot)
    ai_kw: dict[str, object] = {"attack_telemetry": telemetry, "params": base_params, "progress_cb": progress_cb}
    if supports_kwarg(ai_mod.run_ai_planner, "starbase_config"):
        ai_kw["starbase_config"] = cfg
    res = ai_mod.run_ai_planner(display_state, eff_target, **ai_kw)  # type: ignore[arg-type]
    ensure_planner_not_closed(ctx)
    elapsed_ms = round((time.monotonic() - started_mono) * 1000.0, 2)
    run_id = persist_ai_planner_result(
        ctx,
        res,
        config_run_id=eff_co_run_id,
        params=persisted_params,
        trigger_source=str(trigger_source or "manual"),
        elapsed_ms=elapsed_ms,
        on_publish_snapshot=None,
    )
    return run_id, res, elapsed_ms


def run_ai_subprocess(
    ctx: BridgeContext,
    *,
    job_id: str,
    display_state: GameState,
    target_config: Mapping[str, object] | None,
    config_run_id: int | None,
    uni_max: Mapping[str, int],
    reserved_floors: Mapping[str, Mapping[str, int]],
    custom_names: Mapping[str, str],
    cfg: StrategyConfig,
    base_params: Mapping[str, object],
    persisted_params: Mapping[str, object],
    raid_rows: Sequence[Mapping[str, object]],
    message_rows: Sequence[Mapping[str, object]],
    realized_loot: Mapping[str, object] | None,
    trigger_source: str,
    started_mono: float,
    progress_cb: Callable[[str, float], None],
    bootstrap_fn: Callable[..., tuple[int, dict[str, object]]] | None = None,
) -> tuple[int, Mapping[str, object] | None, float]:
    """Run AI-Planner in a spawned subprocess with optional CO bootstrap."""
    _ = bootstrap_fn
    bootstrap_params = (
        build_bootstrap_co_params(
            ctx,
            reserved_floors=reserved_floors,
            custom_names=custom_names,
            cfg=cfg,
            base_params=base_params,
        )
        if target_config is None
        else None
    )
    return run_ai_in_subprocess(
        ctx,
        job_id=job_id,
        display_state=display_state,
        target_config=target_config,
        config_run_id=config_run_id,
        bootstrap_co_params=bootstrap_params,
        uni_max=uni_max,
        reserved_floors=reserved_floors,
        cfg=cfg,
        base_params=base_params,
        persisted_params=persisted_params,
        raid_rows=raid_rows,
        message_rows=message_rows,
        realized_loot=realized_loot,
        trigger_source=str(trigger_source or "manual"),
        started_mono=started_mono,
        progress_cb=progress_cb,
    )
