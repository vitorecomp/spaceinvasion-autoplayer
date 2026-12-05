"""Precomputed ship/origin tables and exact-parity fast evaluator for stale target re-spy scoring."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import math
from typing import TYPE_CHECKING

from backend.combat._loot_split import available_loot_tuple, compute_quarter_pass_loot
from backend.combat.flight import (
    MAX_RAID_OUTBOUND_SECONDS,
    estimate_resource_per_hour,
    fleet_effective_speed,
    normalize_coords,
)
from backend.combat.raid_fleet import _RATE_CEILING
from backend.combat.simulator import CombatReport, unit_combat_score
from backend.combat.spacia_cadence import extract_spacia_refill_map, spacia_multi_attack_supported
from backend.core.config import StrategyConfig
from backend.core.coords import extract_coords_parts, flight_time_factor_parts
from backend.core.flight_math import FLIGHT_SECONDS_SCALE
from backend.core.model import GameState
from backend.core.page_cost import should_hold_attack_candidate
from backend.core.raid_ships import RAID_CARGO_HULL_KEYS
from backend.planner.heuristics._common import _safe_strategy_int
from backend.planner.heuristics._fleet_context import _FleetContext, _TargetSlot
from backend.planner.heuristics._fleet_raid_prep import (
    _SQRT_3000,
    _DockedPoolMeta,
    _RaidShipTable,
    _spice_eq_tuple,
    build_docked_pool,
)
from backend.planner.heuristics._fleet_raid_rules import is_stage0_enabled, is_stage0_yellow_target
from backend.planner.heuristics._fleet_respy_math import (
    build_unweighted_ship_table,
    estimate_fuel_parts,
    fleet_stats_local,
    min_flight_times_from_parts,
    s10_rt_seconds_fast,
)

if TYPE_CHECKING:
    from backend.planner.heuristics._fleet_spy_respy import _SpyContextMeta


@dataclass(frozen=True)
class _RespyOriginMeta:
    coords: str
    coords_parts: tuple[int, int, int] | None
    norm_parts: tuple[int, int, int] | None
    norm_ok: bool
    pool: _DockedPoolMeta
    s3_cnt: int


@dataclass(frozen=True)
class _RespyFastTables:
    """Precomputed per-plan ship/origin/probe speed tables shared across all spy/respy candidates."""

    ship_table: _RaidShipTable
    attack_origin_metas: tuple[_RespyOriginMeta, ...]
    raid_origin_parts: tuple[tuple[int, int, int] | None, ...]
    ref_raid_sqrt_speed: float
    probe_origin_parts: tuple[int, int, int] | None
    s10_sqrt_speed: float
    miner_spec: int = 0


@dataclass(frozen=True)
class _RespyTargetPrep:
    norm_coords: str
    stage0_yellow: bool
    is_spacia: bool
    status_color: str
    avail: tuple[int, int, int, int]
    loot: int
    def_ship: float
    def_turret: float
    capped: bool
    attacks_24h: int
    capped_need: int
    eff_threshold: float
    slot_parts: tuple[int, int, int] | None
    dest_norm_parts: tuple[int, int, int] | None
    dest_norm_ok: bool
    needs_post_battle_probe: bool = False
    spacia_refill: Mapping[str, float] | None = None


def build_respy_fast_tables(
    state: GameState,
    cfg: StrategyConfig,
    *,
    attack_origins: Sequence[tuple[str, Mapping[str, int]]],
    raid_origins: Sequence[str],
    ref_raid_ships: Mapping[str, int],
    probe_coords: str,
    plunder_pct: int,
    safety_margin: float,
) -> _RespyFastTables:
    """Build per-plan ship, attack-origin, raid-origin, and probe speed tables once."""
    allow_sb = bool(getattr(cfg, "starbases_fly_missions", False))
    specs = getattr(state, "specs", None)
    tbl = build_unweighted_ship_table(
        state.researches, plunder_pct=plunder_pct, safety_margin=safety_margin, allow_starbases=allow_sb, specs=specs
    )
    origin_metas: list[_RespyOriginMeta] = []
    for orig_coords, avail_ships in attack_origins:
        norm_c = normalize_coords(orig_coords)
        origin_metas.append(
            _RespyOriginMeta(
                coords=orig_coords,
                coords_parts=extract_coords_parts(orig_coords),
                norm_parts=extract_coords_parts(norm_c) if norm_c else None,
                norm_ok=bool(norm_c),
                pool=build_docked_pool(avail_ships, tbl),
                s3_cnt=max(0, _safe_strategy_int(avail_ships.get("s3", 0), 0)),
            )
        )
    raid_parts = tuple(extract_coords_parts(normalize_coords(c)) for c in raid_origins if str(c or "").strip())
    ref_spd = fleet_effective_speed(ref_raid_ships, state.researches, specs=specs)
    return _RespyFastTables(
        ship_table=tbl,
        attack_origin_metas=tuple(origin_metas),
        raid_origin_parts=raid_parts,
        ref_raid_sqrt_speed=math.sqrt(ref_spd if ref_spd > 0.0 else 3000.0),
        probe_origin_parts=extract_coords_parts(probe_coords) if probe_coords else None,
        s10_sqrt_speed=tbl.sqrt_speed["s10"],
        miner_spec=_safe_strategy_int((getattr(state, "specs", None) or {}).get("miner", 0), 0),
    )


def _select_cargo_fleet_unweighted(
    pool: _DockedPoolMeta, loot: int, factor: float, tbl: _RaidShipTable, *, inact_sqrt: float = 1.0
) -> dict[str, int]:
    fastest_first = pool.fastest_cargo_keys
    if not fastest_first:
        return {}
    best: dict[str, int] = {}
    best_per_second = 0.0
    best_cap = 0
    for count in range(1, len(fastest_first) + 1):
        full_fleet: dict[str, int] = {}
        left, full_cap, slow_spd, slow_sqrt = loot, 0, 0.0, _SQRT_3000
        for key in fastest_first[:count]:
            if left <= 0 or (room := tbl.cargo[key]) <= 0:
                continue
            qty = min(pool.cargo[key], -(-left // room))
            full_fleet[key] = qty
            left -= qty * room
            full_cap += qty * room
            if qty > 0 and (spd := tbl.speed[key]) > 0.0 and (slow_spd == 0.0 or spd < slow_spd):
                slow_spd, slow_sqrt = spd, tbl.sqrt_speed[key]
        seconds = round(max(1.0, 2.0 * (FLIGHT_SECONDS_SCALE * factor / (slow_sqrt * inact_sqrt))), 2)
        per_s = float(min(loot, min(full_cap, _RATE_CEILING))) / max(1.0, seconds)
        if per_s > best_per_second * (1.0 + 1e-9) or (
            best and abs(per_s - best_per_second) <= best_per_second * 1e-9 and full_cap < best_cap
        ):
            best, best_per_second, best_cap = full_fleet, per_s, full_cap
        if left <= 0:
            break
    return {key: best[key] for key in RAID_CARGO_HULL_KEYS if key in best}


def _prep_respy_target(
    slot: _TargetSlot,
    report: CombatReport,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    meta: _SpyContextMeta,
    tbl: _RaidShipTable,
    *,
    spied_ts: float = 0.0,
) -> _RespyTargetPrep | None:
    nc, is_sp, col = slot.coords, slot.is_spacia, slot.status_color
    s0_on = is_stage0_enabled(cfg) and not ctx.tutorial_fight_pending
    s0_y = is_stage0_yellow_target(
        is_spacia=is_sp,
        status_color=col,
        coords=nc,
        cfg=cfg,
        home_galaxy=meta.home_galaxy,
        tutorial_fight_pending=ctx.tutorial_fight_pending,
    )
    if s0_on and not is_sp and col == "yellow" and (not s0_y or report.fleet or report.defense):
        return None
    is_inact, is_sp_eff = col == "yellow", bool(is_sp or report.is_spacia)
    if not (is_inact or is_sp_eff) and not (cfg.allow_pvp_in_az and col == "light_red"):
        return None
    if not ctx.bash_tracker.can_attack(nc, is_inactive=is_inact, is_spacia=is_sp_eff, timestamp=ctx.ref_now):
        return None
    avail = available_loot_tuple(report.resources, plunder_percent=tbl.plunder_pct)
    loot = avail[0] + avail[1] + avail[2] + avail[3]
    if meta.min_loot > 0.0 and all(v < 10**290 for v in avail) and _spice_eq_tuple(avail) < meta.min_loot:
        return None
    eff_th = (
        meta.page_cost_threshold
        if meta.page_cost_threshold > 0.0
        else (meta.page_price_res if (s0_y and meta.page_cost_enabled) else 0.0)
    )
    if (
        should_hold_attack_candidate(
            expected_loot=loot,
            page_threshold=eff_th,
            view_price_res=meta.view_price_res,
            is_spacia=is_sp,
            status_color=col,
            fuel_cost=0.0,
        )
        > 0.0
    ):
        return None
    capped = is_sp or (col != "yellow")
    atk_24h = ctx.bash_tracker.attacks_last_24h(nc, timestamp=ctx.ref_now) if capped else 0
    spacia_refill = extract_spacia_refill_map(ctx.stats_sources) if is_sp else None
    latest_atk_ts = max((r.launched_ts for r in ctx.own_raids.get(nc, ())), default=0.0) if is_sp else 0.0
    needs_probe = bool(
        is_sp and atk_24h == 1 and latest_atk_ts > spied_ts and (spacia_refill is None or nc not in spacia_refill)
    )
    dn = normalize_coords(nc)
    return _RespyTargetPrep(
        norm_coords=nc,
        stage0_yellow=s0_y,
        is_spacia=is_sp,
        status_color=col,
        avail=avail,
        loot=loot,
        def_ship=unit_combat_score("ships", report.fleet)[0] if report.fleet else 0.0,
        def_turret=0.0 if (report.dug_in or not report.defense) else unit_combat_score("defense", report.defense)[0],
        capped=capped,
        attacks_24h=atk_24h,
        capped_need=min(loot, max(0, meta.capped_floor)),
        eff_threshold=eff_th,
        slot_parts=extract_coords_parts(nc),
        dest_norm_parts=extract_coords_parts(dn) if dn else None,
        dest_norm_ok=bool(dn),
        needs_post_battle_probe=needs_probe,
        spacia_refill=spacia_refill,
    )


def _pick_respy_ships(
    om: _RespyOriginMeta,
    prep: _RespyTargetPrep,
    factor: float,
    tbl: _RaidShipTable,
    using_all: bool,
    hulls_def: float,
    *,
    inact_sqrt: float = 1.0,
) -> tuple[dict[str, int], float, int, float, float] | None:
    """Select hull mix and combat/speed/cargo totals for a fast respy origin."""
    if prep.stage0_yellow:
        s3_cap = tbl.cargo["s3"]
        qty = om.s3_cnt if prep.loot <= 0 else (min(om.s3_cnt, -(-prep.loot // s3_cap)) if s3_cap > 0 else 0)
        if qty <= 0:
            return None
        return {"s3": qty}, qty * tbl.power["s3"], qty * s3_cap, tbl.sqrt_speed["s3"], 0.0
    if using_all:
        p0 = om.pool
        return p0.hulls, p0.hulls_atk_power, p0.hulls_cap, p0.hulls_sqrt_speed, hulls_def
    ships = _select_cargo_fleet_unweighted(om.pool, prep.loot, factor, tbl, inact_sqrt=inact_sqrt)
    if not ships:
        return None
    atk_p, stl_p, cap, slow_sqrt = fleet_stats_local(ships, tbl)
    return ships, atk_p, cap, slow_sqrt, prep.def_ship + max(0.0, prep.def_turret - stl_p * 0.5)


def _eval_respy_origin(
    om: _RespyOriginMeta,
    factor: float,
    prep: _RespyTargetPrep,
    best_rph: float | None,
    tbl: _RaidShipTable,
    ctx: _FleetContext,
    meta: _SpyContextMeta,
    miner_spec: int,
    respy_competes_fn: Callable[[_FleetContext, _SpyContextMeta, str, Mapping[str, int], float], bool],
) -> float | None:
    s3_cap, s3_sqrt = tbl.cargo["s3"], tbl.sqrt_speed["s3"]
    if prep.stage0_yellow:
        if om.s3_cnt <= 0:
            return None
        fast_sqrt, max_cap, using_all, hulls_def = s3_sqrt, om.s3_cnt * s3_cap, False, 0.0
    else:
        pool = om.pool
        hulls_def = prep.def_ship + max(0.0, prep.def_turret - pool.hulls_stealth * 0.5)
        using_all = prep.loot <= 0 or hulls_def > 0.0
        if (using_all and not pool.hulls) or (not using_all and not pool.cargo):
            return None
        fast_sqrt, max_cap = (pool.hulls_sqrt_speed if using_all else pool.fastest_cargo_sqrt), pool.hulls_cap
    inact_m = tbl.inactive_sqrt_mult if (prep.status_color == "yellow" and not prep.is_spacia) else 1.0
    if round(max(1.0, FLIGHT_SECONDS_SCALE * factor / (fast_sqrt * inact_m)), 2) > MAX_RAID_OUTBOUND_SECONDS + 1e-6:
        return None
    max_rph = estimate_resource_per_hour(
        min(prep.loot, max_cap), round(max(1.0, 2.0 * (FLIGHT_SECONDS_SCALE * factor / (fast_sqrt * inact_m))), 2)
    )
    if (meta.min_rph > 0.0 and max_rph < meta.min_rph - 1e-6) or (best_rph is not None and max_rph <= best_rph):
        return None
    picked = _pick_respy_ships(om, prep, factor, tbl, using_all, hulls_def, inact_sqrt=inact_m)
    if picked is None:
        return None
    ships, atk_p, cap, slow_sqrt, def_p = picked
    if round(max(1.0, FLIGHT_SECONDS_SCALE * factor / (slow_sqrt * inact_m)), 2) > MAX_RAID_OUTBOUND_SECONDS + 1e-6:
        return None
    ratio = (atk_p / def_p) if def_p > 0.0 else (999.0 if atk_p > 0.0 else 0.0)
    if not (atk_p > 0.0 and cap > 0 and ratio >= tbl.safety_margin):
        return None
    loot_t = compute_quarter_pass_loot(prep.avail, cap)
    if _spice_eq_tuple(loot_t) < meta.min_loot or (prep.capped and cap < prep.capped_need and prep.attacks_24h > 0):
        return None
    total_res = loot_t[0] + loot_t[1] + loot_t[2] + loot_t[3]
    fuel = estimate_fuel_parts(ships, om.norm_parts, om.norm_ok, prep.dest_norm_parts, prep.dest_norm_ok, tbl)
    if (
        should_hold_attack_candidate(
            expected_loot=total_res,
            page_threshold=prep.eff_threshold,
            view_price_res=meta.view_price_res,
            is_spacia=prep.is_spacia,
            status_color=prep.status_color,
            fuel_cost=float(fuel),
        )
        > 0.0
    ):
        return None
    rt_s = round(max(1.0, 2.0 * (FLIGHT_SECONDS_SCALE * factor / (slow_sqrt * inact_m))), 2)
    if (
        prep.is_spacia
        and not meta.full_events_mode
        and not prep.needs_post_battle_probe
        and not spacia_multi_attack_supported(
            is_spacia=True,
            attacks_24h=prep.attacks_24h,
            target_coords=prep.norm_coords,
            spacia_refill_rph=prep.spacia_refill,
            ref_plunder_pct=tbl.plunder_pct,
            flight_s=rt_s,
            ships=ships,
            origin_coords=om.coords,
            researches=ctx.state.researches,
            page_cost_res=meta.view_price_res,
            rph_floor=meta.min_rph,
            miner_spec_level=miner_spec,
        )
    ):
        return None
    rph = estimate_resource_per_hour(total_res, rt_s)
    if meta.min_rph > 0.0 and rph < meta.min_rph - 1e-6:
        return None
    if (
        not prep.stage0_yellow
        and not (meta.full_events_mode and prep.is_spacia)
        and meta.recycle_floor_48h > 0.0
        and rph < meta.recycle_floor_48h - 1e-6
        and respy_competes_fn(ctx, meta, om.coords, ships, rph)
    ):
        return None
    return rph


def best_respy_rph_fast(
    slot: _TargetSlot,
    report: CombatReport,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    meta: _SpyContextMeta,
    fast_tables: _RespyFastTables,
    *,
    respy_competes_fn: Callable[[_FleetContext, _SpyContextMeta, str, Mapping[str, int], float], bool],
    spied_ts: float = 0.0,
) -> float | None:
    """Exact-parity fast evaluator for `_best_respy_rph_for_report` using precomputed tables & RPH bounds."""
    tbl = fast_tables.ship_table
    prep = _prep_respy_target(slot, report, cfg, ctx, meta, tbl, spied_ts=spied_ts)
    if prep is None:
        return None
    scored_origins = sorted(
        ((flight_time_factor_parts(om.coords_parts, prep.slot_parts), om) for om in fast_tables.attack_origin_metas),
        key=lambda item: item[0],
    )
    best_rph: float | None = None
    for factor, om in scored_origins:
        rph = _eval_respy_origin(om, factor, prep, best_rph, tbl, ctx, meta, fast_tables.miner_spec, respy_competes_fn)
        if rph is not None:
            best_rph = rph if best_rph is None else max(best_rph, rph)
    return best_rph


__all__ = [
    "_RespyFastTables",
    "_RespyOriginMeta",
    "best_respy_rph_fast",
    "build_respy_fast_tables",
    "min_flight_times_from_parts",
    "s10_rt_seconds_fast",
]
